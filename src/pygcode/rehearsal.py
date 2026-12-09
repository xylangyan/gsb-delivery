"""
Offline G-code rehearsal engine.

Runs G-code entirely on the local machine (no hardware I/O) on top of the
standard :class:`Machine <pygcode.machine.Machine>`, adding:

- a :class:`WorkpieceTicket` (work-coordinate origin + a closed interval per
  axis) that constrains the *entire* motion of every block,
- true motion geometry, including sampled arcs (G2/G3) across the active
  plane (G17/G18/G19), helical/non-planar axis motion within an arc block,
  and both absolute (G90) and incremental (G91) positioning,
- rejection with rollback: a block that leaves the ticket is never adopted
  (its position, modes and extrema are discarded) while the real out-of-range
  witness is retained in the audit history, and an accepted branch keeps its
  own state,
- named checkpoints, branches and reopenable versions.

All coordinates used for ticket checks and range envelopes are work
coordinates (machine coordinates translated through the active coordinate
system and G92 offset), so the same ticket stays correct regardless of which
G54-G59.3 system or work origin is active.
"""
from copy import copy, deepcopy
from math import atan2, cos, hypot, pi, sin

from .machine import Machine, Position
from .line import Line
from .gcodes import (
    GCodeMotion,
    GCodeArcMove,
    GCodeArcMoveCW,
    GCodeAbsoluteArcDistanceMode,
)
from .exceptions import GCodeParameterError


# Active plane -> (first axis, second axis) ordered so that
# first_axis x second_axis == plane normal (right-handed, like X x Y = Z).
PLANE_AXES = {
    'Z': ('X', 'Y'),  # G17 XY plane, normal Z
    'Y': ('Z', 'X'),  # G18 ZX plane, normal Y
    'X': ('Y', 'Z'),  # G19 YZ plane, normal X
}

# Arc center offset word corresponding to each machine axis.
AXIS_IJK = {'X': 'I', 'Y': 'J', 'Z': 'K'}

# Radius mismatch tolerance for IJK arcs (fraction of the radius, floored).
RADIUS_TOLERANCE = 1e-6


class WorkpieceTicket(object):
    """
    External workpiece ticket.

    :param origin: work-coordinate position of the ticket's origin (dict or
        Position, defaults to all zeros).
    :param limits: mapping of axis letter to a closed ``(low, high)`` interval,
        expressed relative to ``origin``.
    """

    def __init__(self, limits=None, origin=None, axes='XYZ'):
        self.axes = set(axes)
        if isinstance(origin, Position):
            self.origin = copy(origin)
        else:
            self.origin = Position(axes=axes, **(origin or {}))

        self.limits = {}
        self._effective = {}
        for (axis, interval) in (limits or {}).items():
            if axis not in self.axes:
                raise GCodeParameterError(
                    "ticket limit on undefined axis '%s'" % axis
                )
            (low, high) = float(interval[0]), float(interval[1])
            if low > high:
                raise GCodeParameterError(
                    "ticket interval for axis '%s' is inverted: %r" % (axis, interval)
                )
            self.limits[axis] = (low, high)
            origin_value = getattr(self.origin, axis)
            self._effective[axis] = (origin_value + low, origin_value + high)

    def __copy__(self):
        return self.__class__(
            limits=dict((a, pair) for (a, pair) in self.limits.items()),
            origin=copy(self.origin),
            axes=set(self.axes),
        )

    def violations(self, position):
        """
        Return a list of violation dicts for a work-coordinate position.
        An empty list means the position is inside every closed interval.
        """
        found = []
        for (axis, (low, high)) in self._effective.items():
            value = getattr(position, axis)
            if not (low <= value <= high):
                found.append({
                    'axis': axis,
                    'value': value,
                    'low': low,
                    'high': high,
                })
        return found

    def __repr__(self):
        intervals = ' '.join(
            "%s[%.6g, %.6g]" % (axis, low, high)
            for (axis, (low, high)) in sorted(self._effective.items())
        )
        return "<WorkpieceTicket: %s>" % intervals


class BlockRecord(object):
    """Audit-trail entry for one processed block (accepted or rejected)."""

    def __init__(self, sequence, raw_text):
        self.sequence = sequence
        self.raw_text = raw_text
        self.accepted = None
        self.motion = None
        self.plane = None
        self.distance_mode = None
        self.arc_ijk_distance_mode = None
        self.coord_sys = None
        self.start = None
        self.end = None
        self.samples = []
        self.violations = []
        self.mode_before = None
        self.mode_after = None

    @property
    def rejected(self):
        return self.accepted is False

    def as_dict(self):
        def position_dict(pos):
            return None if pos is None else pos.values

        return {
            'sequence': self.sequence,
            'block': self.raw_text,
            'accepted': self.accepted,
            'motion': self.motion,
            'plane': self.plane,
            'distance_mode': self.distance_mode,
            'arc_ijk_distance_mode': self.arc_ijk_distance_mode,
            'coord_sys': self.coord_sys,
            'start': position_dict(self.start),
            'end': position_dict(self.end),
            'samples': [p.values for p in self.samples],
            'violations': self.violations,
            'mode_before': self.mode_before,
            'mode_after': self.mode_after,
        }

    def __copy__(self):
        clone = self.__class__(self.sequence, self.raw_text)
        clone.accepted = self.accepted
        clone.motion = self.motion
        clone.plane = self.plane
        clone.distance_mode = self.distance_mode
        clone.arc_ijk_distance_mode = self.arc_ijk_distance_mode
        clone.coord_sys = self.coord_sys
        clone.start = copy(self.start)
        clone.end = copy(self.end)
        clone.samples = [copy(point) for point in self.samples]
        clone.violations = deepcopy(self.violations)
        clone.mode_before = self.mode_before
        clone.mode_after = self.mode_after
        return clone

    def __repr__(self):
        status = 'accepted' if self.accepted else 'rejected'
        return "<BlockRecord #%i %s: %r>" % (
            self.sequence, status, self.raw_text
        )


class Checkpoint(object):
    """An immutable, reopenable version of a rehearsal machine's state."""

    def __init__(self, name, sequence, machine, range_min, range_max, parent=None):
        self.name = name
        self.sequence = sequence
        self.machine = copy(machine)
        self.range_min = copy(range_min)
        self.range_max = copy(range_max)
        self.parent = parent
        self.children = []

    def __copy__(self):
        clone = self.__class__(
            self.name, self.sequence, self.machine,
            self.range_min, self.range_max, parent=self.parent,
        )
        clone.children = list(self.children)
        return clone

    def __repr__(self):
        return "<Checkpoint %r @#%i>" % (self.name, self.sequence)


class RehearsalMachine(Machine):
    """
    Machine with offline workpiece-ticket enforcement and version history.
    """

    def __init__(self, ticket=None, arc_segments=64):
        super(RehearsalMachine, self).__init__()
        self.ticket = ticket
        self.arc_segments = arc_segments

        # Append-only audit history (accepted and rejected blocks).
        self.history = []
        self._sequence = 0

        # Work-coordinate envelope across accepted motion only
        # (the starting position counts as traversed space).
        self.range_min_work = copy(self.pos)
        self.range_max_work = copy(self.pos)

        # Named, reopenable versions.
        self.checkpoints = {}

        # Internal: when set, every move_to() landing is recorded here.
        self._move_capture = None

    def move_to(self, rapid=False, **coords):
        super(RehearsalMachine, self).move_to(rapid=rapid, **coords)
        if self._move_capture is not None:
            self._move_capture.append(copy(self.pos))

    def __copy__(self):
        clone = super(RehearsalMachine, self).__copy__()
        clone.ticket = copy(self.ticket)
        clone.arc_segments = self.arc_segments
        clone.history = [copy(record) for record in self.history]
        clone._sequence = self._sequence
        clone.range_min_work = copy(self.range_min_work)
        clone.range_max_work = copy(self.range_max_work)
        clone.checkpoints = dict(
            (name, copy(checkpoint))
            for (name, checkpoint) in self.checkpoints.items()
        )
        return clone

    # ---------------------------- ticket / range ----------------------------
    def set_ticket(self, ticket):
        self.ticket = ticket

    def _note_range(self, position):
        self.range_min_work = self.Position.min(self.range_min_work, position)
        self.range_max_work = self.Position.max(self.range_max_work, position)

    def _check_samples(self, samples):
        """
        Check sampled work-coordinate positions against the ticket.
        :return: list of witness dicts (empty means fully inside).
        """
        if self.ticket is None:
            return []
        witnesses = []
        for (index, position) in enumerate(samples):
            axis_violations = self.ticket.violations(position)
            if axis_violations:
                witnesses.append({
                    'sample_index': index,
                    'position': position.values,
                    'violations': axis_violations,
                })
        return witnesses

    # ------------------------------- arc math -------------------------------
    def _arc_samples(self, arc_gcode, start_work, end_work):
        """
        Sample an arc block's true path in work coordinates.

        Plane axes follow a circle centred on the IJK point; every other axis
        (the plane normal, plus any non-planar machine axes) interpolates
        linearly from start to end across the block.
        """
        plane = self.mode.plane_selection
        if plane is None or plane.normal_axis not in PLANE_AXES:
            raise GCodeParameterError(
                "arc on unsupported plane: %r" % plane
            )
        if 'R' in arc_gcode.params:
            raise GCodeParameterError(
                "R-form arcs are not supported by rehearsal; use IJK: %r" % arc_gcode
            )

        (axis_u, axis_v) = PLANE_AXES[plane.normal_axis]

        center_u_word = arc_gcode.params.get(AXIS_IJK[axis_u])
        center_v_word = arc_gcode.params.get(AXIS_IJK[axis_v])
        offset_u = 0.0 if center_u_word is None else center_u_word.value
        offset_v = 0.0 if center_v_word is None else center_v_word.value

        if isinstance(self.mode.arc_ijk_distance, GCodeAbsoluteArcDistanceMode):
            center_u, center_v = offset_u, offset_v
        else:  # G91.1: IJK is relative to the arc start
            center_u = getattr(start_work, axis_u) + offset_u
            center_v = getattr(start_work, axis_v) + offset_v

        start_u = getattr(start_work, axis_u)
        start_v = getattr(start_work, axis_v)
        end_u = getattr(end_work, axis_u)
        end_v = getattr(end_work, axis_v)

        radius_start = hypot(start_u - center_u, start_v - center_v)
        radius_end = hypot(end_u - center_u, end_v - center_v)
        tolerance = RADIUS_TOLERANCE * max(1.0, radius_start)
        if abs(radius_start - radius_end) > tolerance:
            raise GCodeParameterError(
                "arc radii to start (%.6g) and end (%.6g) differ: %r"
                % (radius_start, radius_end, arc_gcode)
            )
        radius = radius_start
        if radius <= RADIUS_TOLERANCE:
            raise GCodeParameterError(
                "arc has zero radius (center coincides with the start): %r" % arc_gcode
            )

        angle_start = atan2(start_v - center_v, start_u - center_u)
        angle_end = atan2(end_v - center_v, end_u - center_u)
        planar_closed = (
            abs(start_u - end_u) <= tolerance and abs(start_v - end_v) <= tolerance
        )
        if isinstance(arc_gcode, GCodeArcMoveCW):
            sweep = -((angle_start - angle_end) % (2 * pi))
            if planar_closed:
                sweep = -2 * pi
        else:  # G3 counter-clockwise
            sweep = (angle_end - angle_start) % (2 * pi)
            if planar_closed:
                sweep = 2 * pi

        linear_axes = [
            axis for axis in self.axes
            if axis not in (axis_u, axis_v)
        ]
        segments = max(1, int(self.arc_segments))
        samples = []
        for index in range(segments + 1):
            if index == segments:
                samples.append(copy(end_work))  # exact endpoint
                continue
            t = float(index) / segments
            angle = angle_start + sweep * t
            point = copy(start_work)
            setattr(point, axis_u, center_u + radius * cos(angle))
            setattr(point, axis_v, center_v + radius * sin(angle))
            for axis in linear_axes:
                start_value = getattr(start_work, axis)
                end_value = getattr(end_work, axis)
                setattr(point, axis, start_value + (end_value - start_value) * t)
            samples.append(point)
        return samples

    # ------------------------------ processing ------------------------------
    def _snapshot(self):
        return (
            copy(self.mode),
            copy(self.state),
            copy(self.abs_pos),
            copy(self.abs_range_min),
            copy(self.abs_range_max),
            copy(self.range_min_work),
            copy(self.range_max_work),
        )

    def _restore(self, snapshot):
        (
            self.mode,
            self.state,
            self.abs_pos,
            self.abs_range_min,
            self.abs_range_max,
            self.range_min_work,
            self.range_max_work,
        ) = snapshot

    def process_str(self, block_str):
        """
        Rehearse one block of g-code text.
        :return: :class:`BlockRecord`, or ``None`` for empty/comment-only lines.
        """
        line = Line(block_str)
        if not line.block:
            return None
        return self.process_block(line.block)

    def process_block(self, block):
        self._sequence += 1
        record = BlockRecord(self._sequence, block.text)
        record.mode_before = str(self.mode)
        record.coord_sys = self.state.cur_coord_sys

        gcodes = self.block_modal_gcodes(block)
        arc_gcodes = [g for g in gcodes if isinstance(g, GCodeArcMove)]
        if len(arc_gcodes) > 1:
            raise GCodeParameterError("multiple arc motions in one block: %r" % block)
        arc_gcode = arc_gcodes[0] if arc_gcodes else None

        snapshot = self._snapshot()
        start_work = copy(self.pos)
        record.start = copy(start_work)

        try:
            if arc_gcode is not None:
                record.motion = str(arc_gcode.word)
                # Apply every other code in the block first (plane, distance
                # mode, feed, spindle, ...), then the arc motion itself.
                for gcode in gcodes:
                    if gcode is arc_gcode:
                        continue
                    gcode.process(self)
                # Adopt mode and final endpoint exactly as the base machine does.
                arc_gcode.process(self)
                end_work = copy(self.pos)
                samples = self._arc_samples(arc_gcode, start_work, end_work)
            else:
                motion_gcodes = [g for g in gcodes if isinstance(g, GCodeMotion)]
                if motion_gcodes:
                    record.motion = str(motion_gcodes[-1].word)
                # Capture every move landing (linear, rapid, canned-cycle
                # loops) so fixed cycles cannot hide an intermediate overrun.
                self._move_capture = []
                for gcode in gcodes:
                    gcode.process(self)
                captured = self._move_capture
                self._move_capture = None
                end_work = copy(self.pos)
                samples = [copy(start_work)] + captured
                if not samples or samples[-1] != end_work:
                    samples.append(copy(end_work))
                # Collapse adjacent identical landings (e.g. zero-motion blocks).
                deduped = [samples[0]]
                for point in samples[1:]:
                    if point != deduped[-1]:
                        deduped.append(point)
                samples = deduped
        except Exception:
            self._move_capture = None
            self._restore(snapshot)
            raise

        # Effective modes for the block's motion (after same-block G17/G18,
        # G90/G91, ... codes have been applied).
        record.plane = str(self.mode.plane_selection)
        record.distance_mode = str(self.mode.distance)
        record.arc_ijk_distance_mode = str(self.mode.arc_ijk_distance)

        record.samples = samples
        record.end = copy(end_work)
        witnesses = self._check_samples(samples)

        if witnesses:
            # Reject: keep the true out-of-range witness, adopt nothing.
            self._restore(snapshot)
            record.accepted = False
            record.violations = witnesses
            record.mode_after = record.mode_before
            record.end = None
            record.samples = samples  # planned path retained for review
        else:
            record.accepted = True
            record.mode_after = str(self.mode)
            for point in samples:
                self._note_range(point)

        self.history.append(record)
        return record

    def run_program(self, program):
        """Rehearse a multi-line program (string or iterable of lines)."""
        if isinstance(program, str):
            lines = program.splitlines()
        else:
            lines = list(program)
        records = []
        for line in lines:
            record = self.process_str(line)
            if record is not None:
                records.append(record)
        return records

    # ------------------------- checkpoints / branches ------------------------
    def checkpoint(self, name, parent=None):
        """Store the current active state under ``name`` (a reopenable version)."""
        checkpoint = Checkpoint(
            name,
            self._sequence,
            self,
            self.range_min_work,
            self.range_max_work,
            parent=parent,
        )
        self.checkpoints[name] = checkpoint
        if parent is not None and parent in self.checkpoints:
            self.checkpoints[parent].children.append(name)
        return checkpoint

    def restore(self, name):
        """Reopen a stored version; the append-only audit history is retained."""
        checkpoint = self.checkpoints[name]
        self.mode = copy(checkpoint.machine.mode)
        self.state = copy(checkpoint.machine.state)
        self.abs_pos = copy(checkpoint.machine.abs_pos)
        self.abs_range_min = copy(checkpoint.machine.abs_range_min)
        self.abs_range_max = copy(checkpoint.machine.abs_range_max)
        self.range_min_work = copy(checkpoint.range_min)
        self.range_max_work = copy(checkpoint.range_max)
        # Sequence numbers stay monotonic across restores so records never
        # collide; the reopened state itself comes from the checkpoint.
        return checkpoint

    def branch(self, name=None, from_checkpoint=None):
        """
        Return an independent copy (a branch). Extra residency in the copy only
        reflects its own active state and later changes.
        """
        clone = copy(self)
        if from_checkpoint is not None:
            clone.restore(from_checkpoint)
        if name is not None:
            clone.checkpoint(name, parent=from_checkpoint)
        return clone

    # -------------------------------- review --------------------------------
    @property
    def rejected_records(self):
        return [record for record in self.history if record.rejected]

    @property
    def accepted_records(self):
        return [record for record in self.history if record.accepted]
