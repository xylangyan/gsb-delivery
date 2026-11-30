"""Hoop-change segmentation for partially completed embroidery designs.

The source pattern is a pyembroidery pattern whose stitch list carries the
original needle order.  The front half has already been sewn on hoop A; the
remaining work is emitted for hoop B without ever recording a physical
needle penetration twice and without turning a real stitch into an empty
jump or vice versa.

Segment membership is driven by the *original stitch index*, not by whether
a coordinate happens to fall inside the old hoop rectangle.  A pending
stitch that geometrically returns inside the old hoop (a small leaf that
runs outside and back) must still be sewn by the new hoop; deleting it by
coordinate would either drop a real needle point or force an extra stitch
when the gap is re-encoded.

Only empty jumps (``JUMP``) are used to reposition after the frame change;
their target may be adjusted, every real needle drop keeps its original
order and coordinates.
"""

import io
import json
import os

from pyembroidery import (
    COLOR_BREAK,
    COLOR_CHANGE,
    END,
    JUMP,
    NO_COMMAND,
    STITCH,
    STOP,
    TRIM,
    COMMAND_MASK,
    EmbPattern,
)

PENETRATION_COMMANDS = frozenset((STITCH,))
MOVE_COMMANDS = frozenset((JUMP,))
CARRIED_CONTROL = frozenset((TRIM, STOP, COLOR_CHANGE, COLOR_BREAK, END))

GRID_TOLERANCE = 1e-6


class Grid:
    """Coordinate grid a machine can actually represent.

    Native stitch formats (DST, EXP, JEF, ...) store integer 1/10 mm units,
    so the default step is 1 pattern unit.  A coarser step models machines
    whose minimum increment is larger and the half-unit boundary case.
    """

    def __init__(self, step=1.0, origin_x=0.0, origin_y=0.0):
        if step <= 0:
            raise ValueError("grid step must be positive")
        self.step = float(step)
        self.origin_x = float(origin_x)
        self.origin_y = float(origin_y)

    def quantize(self, x, y):
        qx = self.origin_x + self.step * round(
            (float(x) - self.origin_x) / self.step
        )
        qy = self.origin_y + self.step * round(
            (float(y) - self.origin_y) / self.step
        )
        return qx, qy

    def residual(self, x, y):
        qx, qy = self.quantize(x, y)
        return float(x) - qx, float(y) - qy

    def on_grid(self, x, y, tolerance=GRID_TOLERANCE):
        rx, ry = self.residual(x, y)
        return abs(rx) <= tolerance and abs(ry) <= tolerance

    def as_dict(self):
        return {
            "step": self.step,
            "origin_x": self.origin_x,
            "origin_y": self.origin_y,
        }


class Hoop:
    """One mounted hoop configuration.

    ``local_rect`` is the usable area in frame-local coordinates
    ``(xmin, ymin, xmax, ymax)``.  A mount datum is the global coordinate of
    the frame-local origin, so a mounted global rectangle is
    ``local_rect + datum``.  ``allowed_datums`` are the station-permitted
    mounting positions; exactly one is selected for each segment.
    """

    def __init__(self, name, output_format, local_rect, allowed_datums,
                 grid=None):
        self.name = name
        self.output_format = output_format.lower().lstrip(".")
        self.local_rect = tuple(float(v) for v in local_rect)
        self.allowed_datums = [
            (float(dx), float(dy)) for dx, dy in allowed_datums
        ]
        self.grid = grid if grid is not None else Grid()

    def mounted_rect(self, datum):
        xmin, ymin, xmax, ymax = self.local_rect
        dx, dy = datum
        return xmin + dx, ymin + dy, xmax + dx, ymax + dy

    def mounted_rects(self):
        for datum in self.allowed_datums:
            yield datum, self.mounted_rect(datum)

    def contains(self, point, rect):
        x, y = float(point[0]), float(point[1])
        xmin, ymin, xmax, ymax = rect
        return (
            xmin - GRID_TOLERANCE <= x <= xmax + GRID_TOLERANCE
            and ymin - GRID_TOLERANCE <= y <= ymax + GRID_TOLERANCE
        )


class SpliceConflict(Exception):
    """No legal continuation exists inside the allowed mount positions."""

    def __init__(self, message, conflicts):
        super().__init__(message)
        self.conflicts = conflicts


def is_penetration(command):
    return (command & COMMAND_MASK) in PENETRATION_COMMANDS


def is_move(command):
    return (command & COMMAND_MASK) in MOVE_COMMANDS


def command_name(command):
    names = {
        STITCH: "STITCH",
        JUMP: "JUMP",
        TRIM: "TRIM",
        STOP: "STOP",
        END: "END",
        COLOR_CHANGE: "COLOR_CHANGE",
        COLOR_BREAK: "COLOR_BREAK",
        NO_COMMAND: "NO_COMMAND",
    }
    return names.get(command & COMMAND_MASK, "UNKNOWN")


def _point(stitch):
    return float(stitch[0]), float(stitch[1])


def evaluate_datum(hoop, datum, points):
    """Return per-point feasibility for one mount position."""
    rect = hoop.mounted_rect(datum)
    rows = []
    for source_index, stitch in points:
        x, y = _point(stitch)
        rx, ry = hoop.grid.residual(x, y)
        rows.append(
            {
                "source_index": source_index,
                "x": x,
                "y": y,
                "inside_rect": hoop.contains((x, y), rect),
                "on_grid": hoop.grid.on_grid(x, y),
                "grid_residual": [rx, ry],
            }
        )
    return rect, rows


def select_datum(hoop, points):
    """Pick the single datum whose rect and grid hold every given point.

    Returns ``(datum, rect, rows)`` or ``(None, None, diagnostics)`` where
    diagnostics explain every datum that failed, ordered with the least-bad
    mount first so the conflict report can name the smallest re-sew range.
    """
    if not points:
        datum = hoop.allowed_datums[0]
        return datum, hoop.mounted_rect(datum), []

    diagnostics = []
    for datum in hoop.allowed_datums:
        rect, rows = evaluate_datum(hoop, datum, points)
        failing = [
            row for row in rows
            if not (row["inside_rect"] and row["on_grid"])
        ]
        diagnostics.append(
            {
                "hoop": hoop.name,
                "datum": list(datum),
                "rect": list(rect),
                "failing_points": failing,
            }
        )
        if not failing:
            return datum, rect, rows
    diagnostics.sort(key=lambda diag: len(diag["failing_points"]))
    return None, None, diagnostics


def contiguous_ranges(indices):
    """Collapse failing indices into minimal contiguous ranges to re-sew."""
    if not indices:
        return []
    indices = sorted(indices)
    ranges = []
    start = previous = indices[0]
    for index in indices[1:]:
        if index == previous + 1:
            previous = index
            continue
        ranges.append([start, previous])
        start = previous = index
    ranges.append([start, previous])
    return ranges


def choose_anchor(stitches, completed_up_to, hoop, datum, rect):
    """Find an already-completed point the new hoop can reposition to.

    The anchor is a real completed point inside the new hoop's mounted
    rect.  Because the join position may be adjusted and the repositioning
    is an empty jump with no needle drop, the emitted target is snapped to
    the hoop grid; the original completed coordinate stays in the ledger.
    Earlier completed points are tried first so no pending stitch is reused.
    """
    candidates = []
    for index in range(completed_up_to, -1, -1):
        stitch = stitches[index]
        if not is_penetration(stitch[2]):
            continue
        x, y = _point(stitch)
        rx, ry = hoop.grid.residual(x, y)
        inside = hoop.contains((x, y), rect)
        on_grid = hoop.grid.on_grid(x, y)
        candidates.append(
            {
                "source_index": index,
                "x": x,
                "y": y,
                "inside_rect": inside,
                "on_grid": on_grid,
                "grid_residual": [rx, ry],
            }
        )
        if inside:
            target_x, target_y = hoop.grid.quantize(x, y)
            if not hoop.contains((target_x, target_y), rect):
                continue
            return index, (x, y), (target_x, target_y), candidates
    return None, None, None, candidates


def local_coordinates(pattern, datum):
    """Copy a segment expressed in frame-local coordinates."""
    dx, dy = datum
    local = EmbPattern()
    for stitch in pattern.stitches:
        local.add_stitch_absolute(
            stitch[2], stitch[0] - dx, stitch[1] - dy
        )
    local.threadlist.extend(pattern.threadlist)
    local.extras.update(pattern.extras)
    return local


def split_design(source_pattern, old_hoop, new_hoop, completed_up_to):
    """Plan and emit the two hoop segments.

    Returns ``(segments, ledger)`` where ``segments`` maps hoop name to an
    EmbPattern in global coordinates.  Raises :class:`SpliceConflict` with
    full diagnostics (including minimal ranges to re-sew) when the allowed
    mount positions and grids cannot represent the continuation.
    """
    stitches = source_pattern.stitches
    if completed_up_to < 0 or completed_up_to >= len(stitches):
        raise ValueError("completed_up_to is outside the stitch list")

    front_points = [
        (i, stitch)
        for i, stitch in enumerate(stitches[: completed_up_to + 1])
        if is_penetration(stitch[2])
    ]
    back_points = [
        (i, stitch)
        for i, stitch in enumerate(stitches)
        if i > completed_up_to
        and (is_penetration(stitch[2]) or is_move(stitch[2]))
    ]

    conflicts = []

    old_datum, old_rect, old_diag = select_datum(old_hoop, front_points)
    if old_datum is None:
        conflicts.append(
            {
                "kind": "front_hoop_infeasible",
                "diagnostics": old_diag,
            }
        )

    # A new-hoop datum is usable only when every pending needle point fits
    # AND a completed anchor can be reached by an empty jump inside the same
    # mounted rectangle.  Both conditions must hold on the same datum.
    new_datum = None
    new_rect = None
    new_diag = []
    anchor_index = None
    anchor_point = None
    anchor_target = None
    anchor_candidates = []
    anchor_failure = None
    for datum in new_hoop.allowed_datums:
        rect, rows = evaluate_datum(new_hoop, datum, back_points)
        point_failures = [
            row for row in rows
            if not (row["inside_rect"] and row["on_grid"])
        ]
        diag = {
            "hoop": new_hoop.name,
            "datum": list(datum),
            "rect": list(rect),
            "failing_points": point_failures,
        }
        if point_failures:
            diag["anchor_checked"] = False
            new_diag.append(diag)
            continue

        candidate_index, original, target, candidates = choose_anchor(
            stitches, completed_up_to, new_hoop, datum, rect
        )
        if candidate_index is None:
            diag["anchor_checked"] = True
            diag["anchor_failure"] = "no completed point inside rect"
            diag["anchor_candidates"] = candidates
            new_diag.append(diag)
            if anchor_failure is None:
                anchor_failure = {
                    "kind": "no_shared_anchor",
                    "datum": list(datum),
                    "rect": list(rect),
                    "completed_up_to_index": completed_up_to,
                    "candidates": candidates,
                }
            continue

        new_datum, new_rect = datum, rect
        anchor_index = candidate_index
        anchor_point = original
        anchor_target = target
        anchor_candidates = candidates
        break

    if new_datum is None:
        failing_rows = [
            row
            for datum_diag in new_diag
            for row in datum_diag["failing_points"]
        ]
        if failing_rows:
            failing_indices = sorted(
                {row["source_index"] for row in failing_rows}
            )
            # Only real needle drops force a physical re-sew; an off-range
            # empty jump can be retargeted and is reported separately.
            resew_indices = sorted(
                {
                    row["source_index"]
                    for row in failing_rows
                    if is_penetration(
                        stitches[row["source_index"]][2]
                    )
                }
            )
            jump_indices = sorted(
                set(failing_indices) - set(resew_indices)
            )
            conflicts.append(
                {
                    "kind": "back_hoop_infeasible",
                    "diagnostics": new_diag,
                    "conflict_stitch_indices": failing_indices,
                    "conflict_jump_indices": jump_indices,
                    "minimal_resew_ranges":
                        contiguous_ranges(resew_indices),
                }
            )
        elif anchor_failure is not None:
            # Every needle point fit but no datum had a reachable anchor.
            conflicts.append(anchor_failure)

    if conflicts:
        raise SpliceConflict(
            "design cannot continue within the permitted hoop positions "
            "and machine grids",
            conflicts,
        )

    front_segment, front_ledger = _build_front(
        source_pattern, old_hoop, old_datum, old_rect, completed_up_to
    )
    back_segment, back_ledger, splice = _build_back(
        source_pattern,
        new_hoop,
        new_datum,
        new_rect,
        completed_up_to,
        anchor_index,
        anchor_point,
        anchor_target,
    )

    ledger = {
        "source_command_count": len(stitches),
        "completed_up_to_index": completed_up_to,
        "hoops": [
            _hoop_record(old_hoop, old_datum, old_rect),
            _hoop_record(new_hoop, new_datum, new_rect),
        ],
        "splice": splice,
        "anchor_candidates": anchor_candidates,
        "emissions": front_ledger + back_ledger,
        "conflicts": [],
    }
    _assert_single_penetration(ledger)
    segments = {old_hoop.name: front_segment, new_hoop.name: back_segment}
    return segments, ledger


def _hoop_record(hoop, datum, rect):
    return {
        "name": hoop.name,
        "format": hoop.output_format,
        "local_rect": list(hoop.local_rect),
        "allowed_datums": [list(d) for d in hoop.allowed_datums],
        "selected_datum": list(datum),
        "global_rect": list(rect),
        "grid": hoop.grid.as_dict(),
    }


def _build_front(pattern, hoop, datum, rect, completed_up_to):
    segment = EmbPattern()
    segment.threadlist.extend(pattern.threadlist)
    ledger_rows = []
    for index, stitch in enumerate(pattern.stitches[: completed_up_to + 1]):
        command = stitch[2] & COMMAND_MASK
        x, y = _point(stitch)
        if is_penetration(command):
            segment.add_stitch_absolute(STITCH, x, y)
            ledger_rows.append(_row(index, hoop.name, STITCH, x, y, True))
        elif is_move(command):
            segment.add_stitch_absolute(JUMP, x, y)
            ledger_rows.append(
                _row(index, hoop.name, JUMP, x, y, False, "empty_move")
            )
        elif command in CARRIED_CONTROL:
            segment.add_stitch_absolute(command, x, y)
            ledger_rows.append(
                _row(index, hoop.name, command, x, y, False, "control")
            )
    return segment, ledger_rows


def _build_back(pattern, hoop, datum, rect, completed_up_to,
                anchor_index, anchor_point, anchor_target):
    segment = EmbPattern()
    segment.threadlist.extend(pattern.threadlist)
    ledger_rows = []

    # Re-hoop positioning: trim and an empty jump to a completed anchor.
    # The jump target may be snapped onto the hoop grid (no needle drop);
    # the original completed coordinate is preserved in the splice record.
    ox, oy = anchor_point
    ax, ay = anchor_target
    segment.add_command(TRIM, ax, ay)
    segment.add_stitch_absolute(JUMP, ax, ay)
    ledger_rows.append(
        _row(
            anchor_index,
            hoop.name,
            JUMP,
            ax,
            ay,
            False,
            "splice_anchor_already_completed",
        )
    )

    splice = {
        "anchor_source_index": anchor_index,
        "anchor_original_global_point": [ox, oy],
        "anchor_emitted_global_point": [ax, ay],
        "anchor_adjusted": [ax - ox, ay - oy],
        "first_pending_index": completed_up_to + 1,
        "datum": list(datum),
    }

    for index in range(completed_up_to + 1, len(pattern.stitches)):
        stitch = pattern.stitches[index]
        command = stitch[2] & COMMAND_MASK
        x, y = _point(stitch)
        if is_penetration(command):
            # Index-based membership: even a point geometrically inside the
            # old hoop is sewn here because it was not physically completed.
            segment.add_stitch_absolute(STITCH, x, y)
            ledger_rows.append(_row(index, hoop.name, STITCH, x, y, True))
        elif is_move(command):
            segment.add_stitch_absolute(JUMP, x, y)
            ledger_rows.append(
                _row(index, hoop.name, JUMP, x, y, False, "empty_move")
            )
        elif command in CARRIED_CONTROL:
            segment.add_stitch_absolute(command, x, y)
            ledger_rows.append(
                _row(index, hoop.name, command, x, y, False, "control")
            )
    return segment, ledger_rows, splice


def _row(source_index, hoop_name, command, x, y, penetration, reason=""):
    return {
        "source_index": source_index,
        "hoop": hoop_name,
        "emitted_command": command_name(command),
        "global_x": x,
        "global_y": y,
        "penetration": penetration,
        "reason": reason,
    }


def _assert_single_penetration(ledger):
    seen = {}
    for row in ledger["emissions"]:
        if not row["penetration"]:
            continue
        index = row["source_index"]
        if index in seen:
            raise SpliceConflict(
                "source stitch %d penetrated twice" % index,
                ledger["conflicts"],
            )
        seen[index] = row["hoop"]


def write_segments(segments, hoops, ledger, outdir, prefix="segment"):
    """Write machine files plus CSV and JSON for each segment, and the ledger."""
    os.makedirs(outdir, exist_ok=True)
    written = []
    for hoop in hoops:
        datum = _selected_datum(ledger, hoop.name)
        local = local_coordinates(segments[hoop.name], datum)
        for suffix in (hoop.output_format, "csv", "json"):
            path = os.path.join(
                outdir, "%s_%s.%s" % (prefix, hoop.name, suffix)
            )
            EmbPattern.static_write(local, path)
            written.append(path)

    ledger_path = os.path.join(outdir, "stitch_ledger.json")
    with open(ledger_path, "w", encoding="utf-8") as stream:
        json.dump(ledger, stream, indent=2, ensure_ascii=False)
    written.append(ledger_path)
    return written, ledger_path


def _selected_datum(ledger, hoop_name):
    for hoop in ledger["hoops"]:
        if hoop["name"] == hoop_name:
            return tuple(hoop["selected_datum"])
    raise KeyError(hoop_name)


def _format_io(suffix):
    for file_type in EmbPattern.supported_formats():
        if file_type["extension"] == suffix:
            return file_type["reader"], file_type["writer"]
    raise ValueError("unsupported format %s" % suffix)


def verify_round_trip(segments, hoops, ledger):
    """Encode each segment with the real writer and read it straight back.

    Checks grid alignment and mounted-rect containment on the bytes a
    machine actually receives.  Duplicate sewing is judged by original
    stitch index in the ledger (the same coordinate may legitimately be
    visited twice by different indices, e.g. a leaf returning inside the
    old hoop); identical coordinates shared across hoops are listed as
    overlap points, not errors, unless the same source index is repeated.
    """
    report = {"ok": True, "errors": [], "warnings": [], "per_hoop": {}}
    penetrated_points = {}
    index_owner = {}
    for hoop in hoops:
        datum = _selected_datum(ledger, hoop.name)
        rect = tuple(
            hoop_record(ledger, hoop.name)["global_rect"]
        )
        local = local_coordinates(segments[hoop.name], datum)
        reader, writer = _format_io(hoop.output_format)

        buffer = io.BytesIO()
        EmbPattern.write_embroidery(writer, local, buffer)
        buffer.seek(0)
        reread = EmbPattern()
        EmbPattern.read_embroidery(reader, buffer, None, reread)

        stitch_count = 0
        for stitch in reread.stitches:
            command = stitch[2] & COMMAND_MASK
            global_x = stitch[0] + datum[0]
            global_y = stitch[1] + datum[1]
            if not hoop.grid.on_grid(global_x, global_y):
                report["ok"] = False
                report["errors"].append(
                    "%s: off-grid point (%.3f, %.3f)"
                    % (hoop.name, global_x, global_y)
                )
            if not hoop.contains((global_x, global_y), rect):
                report["ok"] = False
                report["errors"].append(
                    "%s: point outside usable rect (%.3f, %.3f)"
                    % (hoop.name, global_x, global_y)
                )
            if command in PENETRATION_COMMANDS:
                stitch_count += 1
                key = (round(global_x, 6), round(global_y, 6))
                if key in penetrated_points:
                    report["warnings"].append(
                        "overlap coordinate %s present on %s and %s "
                        "(allowed when source indices differ)"
                        % (key, penetrated_points[key], hoop.name)
                    )
                penetrated_points[key] = hoop.name
        report["per_hoop"][hoop.name] = {
            "reread_penetrations": stitch_count,
            "reread_commands": len(reread.stitches),
        }

    for row in ledger["emissions"]:
        if not row["penetration"]:
            continue
        index = row["source_index"]
        if index in index_owner and index_owner[index] != row["hoop"]:
            report["ok"] = False
            report["errors"].append(
                "source stitch %d sewn on both %s and %s"
                % (index, index_owner[index], row["hoop"])
            )
        index_owner[index] = row["hoop"]
    return report


def hoop_record(ledger, hoop_name):
    for hoop in ledger["hoops"]:
        if hoop["name"] == hoop_name:
            return hoop
    raise KeyError(hoop_name)


def ledger_dataframe_rows(ledger):
    """Flat rows suitable for a reviewer's spreadsheet or diff."""
    return [
        {
            "source_index": row["source_index"],
            "hoop": row["hoop"],
            "emitted_command": row["emitted_command"],
            "global_x": row["global_x"],
            "global_y": row["global_y"],
            "penetration": row["penetration"],
            "reason": row["reason"],
        }
        for row in ledger["emissions"]
    ]
