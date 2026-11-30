"""Offline segmented thread-usage accounting.

A design is split on the factory floor into consecutive program segments
(片段). Each segment reports the original pyembroidery commands it executed,
keyed by their original command number, and may re-send a small number of
overlapping commands. The same original command can therefore arrive more
than once and is only counted once.

The reports are merged back into original command order and the thread
consumed by each material slot is measured:

* two needle stitches only form one thread line when they share a slot and
  no verified trim (TRIM / COLOR_BREAK) sits between them; thread changes
  (COLOR_CHANGE / NEEDLE_SET) move the running slot to the slot registered
  by the station;
* a line is only confirmed when every original command in its span was
  reported and no command in the span carries conflicting evidence;
* a missing or conflicting original command merely puts the affected line
  and its original command positions up for verification -- confirmed
  lengths before and after it still go on the books;
* each machine picks a straight ("direct") length or a broken ("routed")
  length following the intermediate JUMP moves.

The first-needle slot and the slot reached by every thread change are
registered by the station and are never inferred from thread colors.
"""

import math

from .EmbConstant import (
    COLOR_BREAK,
    COLOR_CHANGE,
    JUMP,
    NEEDLE_SET,
    TRIM,
    COMMAND_MASK,
)

SEGMENT_MEASURE_DIRECT = "direct"
SEGMENT_MEASURE_ROUTED = "routed"

_MEASURES = (SEGMENT_MEASURE_DIRECT, SEGMENT_MEASURE_ROUTED)

# STITCH, SEW_TO, NEEDLE_AT: the commands that actually put the needle down.
_STITCH_COMMANDS = frozenset((0x00, 0xB0, 0xB1))
_CHANGE_COMMANDS = frozenset((COLOR_CHANGE, NEEDLE_SET))
_BREAK_COMMANDS = frozenset((TRIM, COLOR_BREAK))

__all__ = (
    "SegmentThreadAccountant",
    "SegmentThreadEstimate",
    "estimate_segment_thread",
    "SEGMENT_MEASURE_DIRECT",
    "SEGMENT_MEASURE_ROUTED",
)


class SegmentThreadEstimate(object):
    """Measured thread usage for one spool of one design.

    confirmed_length
        ``{measure: length}`` of the fully verified lines under both
        measurement modes.
    slot_lengths
        ``{slot: {measure: length}}`` of confirmed length booked per
        material slot (spool).
    lines
        One entry per needle-to-needle thread line with its start/end
        original command numbers, slot, adopted moves, lengths and any
        original command positions still awaiting verification.
    pending_commands
        Sorted original command positions that are missing or were reported
        with conflicting evidence.
    conflicts
        Mapping from a conflicting original command number to every record
        supplied for it.
    """

    def __init__(self, measure):
        self.measure = measure
        self.confirmed_length = {
            SEGMENT_MEASURE_DIRECT: 0.0,
            SEGMENT_MEASURE_ROUTED: 0.0,
        }
        self.slot_lengths = {}
        self.lines = []
        self.pending_commands = []
        self.conflicts = {}

    @property
    def length(self):
        """Confirmed length under the measurement mode requested."""
        return self.confirmed_length[self.measure]

    def get_slot_length(self, slot, measure=None):
        """Confirmed length booked against one material slot (spool)."""
        if measure is None:
            measure = self.measure
        return self.slot_lengths.get(slot, {}).get(measure, 0.0)

    @property
    def pending_segments(self):
        """Pending positions grouped into consecutive original ranges."""
        ranges = []
        for position in self.pending_commands:
            if ranges and position == ranges[-1][1] + 1:
                ranges[-1][1] = position
            else:
                ranges.append([position, position])
        return [tuple(r) for r in ranges]

    def get_confirmed_length(self, measure=None):
        if measure is None:
            measure = self.measure
        return self.confirmed_length[measure]


class _Command(object):
    __slots__ = ("number", "x", "y", "command", "slot", "records")

    def __init__(self, number, x, y, command, slot):
        self.number = number
        self.x = x
        self.y = y
        self.command = command
        self.slot = slot
        self.records = [(x, y, command, slot)]

    def add_record(self, x, y, command, slot):
        record = (x, y, command, slot)
        if record not in self.records:
            self.records.append(record)

    @property
    def conflicting(self):
        return len(self.records) > 1


class SegmentThreadAccountant(object):
    """Reassembles segment reports and measures thread usage offline.

    segments
        Iterable of segments; each segment is an iterable of records
        ``(original_number, x, y, command)`` carrying already-verified
        original command numbers. Overlapping identical records merge,
        differing records become conflicts.
    initial_slot
        Material slot threaded on the first needle, registered by station.
    change_slots
        Mapping from a thread change's original command number to the slot
        actually reached by that change, registered by station.
    """

    def __init__(self, segments=None, initial_slot=None, change_slots=None):
        self._commands = {}
        self._initial_slot = initial_slot
        self._change_slots = dict(change_slots) if change_slots else {}
        if segments is not None:
            for segment in segments:
                self.add_segment(segment)

    def add_segment(self, segment):
        """Merge one program segment's verified original commands."""
        for record in segment:
            try:
                number, x, y, command = record
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "segment commands must be (number, x, y, command) records"
                ) from error
            self.record_command(number, x, y, command)

    def record_command(self, number, x, y, command):
        """Record one original command; the same number is counted once."""
        command &= COMMAND_MASK
        slot = self._change_slots.get(number) if command in _CHANGE_COMMANDS \
            else None
        existing = self._commands.get(number)
        if existing is None:
            self._commands[number] = _Command(number, x, y, command, slot)
        else:
            existing.add_record(x, y, command, slot)

    def register_initial_slot(self, slot):
        """Register (or replace) the material slot on the first needle."""
        self._initial_slot = slot

    def register_change_slot(self, number, slot):
        """Register the slot actually reached by one thread change."""
        self._change_slots[number] = slot
        merged = self._commands.get(number)
        if merged is not None and merged.command in _CHANGE_COMMANDS:
            merged.slot = slot

    def estimate(self, measure=SEGMENT_MEASURE_DIRECT):
        """Build the :class:`SegmentThreadEstimate` for the merged design."""
        if measure not in _MEASURES:
            raise ValueError(
                "measure must be SEGMENT_MEASURE_DIRECT or "
                "SEGMENT_MEASURE_ROUTED"
            )
        ordered = [self._commands[number]
                   for number in sorted(self._commands)]
        conflicts = {merged.number for merged in ordered
                     if merged.conflicting}

        estimate = SegmentThreadEstimate(measure)
        estimate.conflicts = {
            number: [tuple(record) for record
                     in self._commands[number].records]
            for number in sorted(conflicts)
        }
        estimate.pending_commands = self._missing_positions(ordered,
                                                            conflicts)

        current_slot = self._initial_slot
        line_start = None
        last_stitch = None
        for merged in ordered:
            command = merged.command
            if command in _STITCH_COMMANDS:
                merged.slot = current_slot
                if last_stitch is None or last_stitch.slot != current_slot:
                    self._finish_line(line_start, last_stitch, estimate)
                    line_start = merged
                    last_stitch = merged
                    continue
                broken, edge_pending = self._edge_status(last_stitch, merged)
                if broken:
                    self._finish_line(line_start, last_stitch, estimate)
                    line_start = merged
                elif edge_pending:
                    # The crossing line cannot be recognized yet; close the
                    # clean run before it and list the crossing as pending.
                    self._finish_line(line_start, last_stitch, estimate)
                    self._append_pending_line(last_stitch, merged,
                                              edge_pending, estimate)
                    line_start = merged
                last_stitch = merged
                continue

            if merged.conflicting:
                # An unverified break/change must not split or re-slot
                # anything; the spanning line is held for verification.
                continue
            if command in _CHANGE_COMMANDS:
                self._finish_line(line_start, last_stitch, estimate)
                line_start = None
                last_stitch = None
                current_slot = merged.slot
            elif command in _BREAK_COMMANDS:
                self._finish_line(line_start, last_stitch, estimate)
                line_start = None
                last_stitch = None
            # Other commands (STOP, END, matrix, sequence breaks, ...) leave
            # the open line and its travel position untouched.

        self._finish_line(line_start, last_stitch, estimate)

        for recorded_line in estimate.lines:
            if not recorded_line["verified"]:
                continue
            for mode in _MEASURES:
                line_length = recorded_line["lengths"][mode]
                estimate.confirmed_length[mode] += line_length
                slot_totals = estimate.slot_lengths.setdefault(
                    recorded_line["slot"],
                    {SEGMENT_MEASURE_DIRECT: 0.0,
                     SEGMENT_MEASURE_ROUTED: 0.0})
                slot_totals[mode] += line_length
        return estimate

    def _edge_status(self, previous, stitch):
        """Return (trim_broken, pending_positions) for one stitch edge."""
        pending = []
        if stitch.conflicting:
            pending.append(stitch.number)
        for number in range(previous.number + 1, stitch.number):
            between = self._commands.get(number)
            if between is None or between.conflicting:
                pending.append(number)
            elif between.command in _BREAK_COMMANDS:
                return True, []
        return False, pending

    def _append_pending_line(self, start, end, pending, estimate):
        estimate.lines.append({
            "start_command": start.number,
            "end_command": end.number,
            "slot": start.slot,
            "verified": False,
            "pending_commands": pending,
            "moves": [],
            "move_points": [],
            "lengths": {
                SEGMENT_MEASURE_DIRECT: _distance(
                    start.x, start.y, end.x, end.y),
                SEGMENT_MEASURE_ROUTED: _distance(
                    start.x, start.y, end.x, end.y),
            },
        })

    def _finish_line(self, line_start, last_stitch, estimate):
        if line_start is None or last_stitch is None:
            return
        if line_start.number == last_stitch.number:
            return  # A lone needle consumes no thread.
        start = line_start
        end = last_stitch
        pending = [number for number in range(start.number, end.number + 1)
                   if number not in self._commands
                   or self._commands[number].conflicting]
        path = [start]
        for number in range(start.number + 1, end.number):
            between = self._commands.get(number)
            if between is not None and between.command == JUMP:
                path.append(between)
        path.append(end)
        direct = _distance(start.x, start.y, end.x, end.y)
        routed = 0.0
        for point, following in zip(path, path[1:]):
            routed += _distance(point.x, point.y, following.x, following.y)
        estimate.lines.append({
            "start_command": start.number,
            "end_command": end.number,
            "slot": start.slot,
            "verified": not pending,
            "pending_commands": pending,
            "moves": [point.number for point in path[1:-1]],
            "move_points": [(point.x, point.y) for point in path[1:-1]],
            "lengths": {
                SEGMENT_MEASURE_DIRECT: direct,
                SEGMENT_MEASURE_ROUTED: routed,
            },
        })

    def _missing_positions(self, ordered, conflicts):
        missing = set(conflicts)
        if not ordered:
            return sorted(missing)
        expected = ordered[0].number
        for merged in ordered:
            if merged.number > expected:
                missing.update(range(expected, merged.number))
            expected = merged.number + 1
        return sorted(missing)


def _distance(x0, y0, x1, y1):
    return math.hypot(x1 - x0, y1 - y0)


def estimate_segment_thread(segments, initial_slot=None, change_slots=None,
                            measure=SEGMENT_MEASURE_DIRECT):
    """Convenience wrapper returning one :class:`SegmentThreadEstimate`."""
    accountant = SegmentThreadAccountant(
        segments, initial_slot=initial_slot, change_slots=change_slots)
    return accountant.estimate(measure)
