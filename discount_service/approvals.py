"""Apply approval forms to a workbook version.

An approval carries corrections (range -> value) and optional keep-merged
constraints (groups of cells that must stay inside one merged region). The
approval scope is the bounding box of the corrected ranges plus every merge
touching them; everything outside the scope is preserved byte-for-byte in
effect. Inside the scope the layout is rebuilt so the number of cells that
actually store a value is minimal: one stored anchor per merge, one stored
cell per independent plain cell.
"""

import io
from collections import defaultdict
from functools import lru_cache

from openpyxl import load_workbook

from .model import (
    bounding_box,
    cells_in_range,
    parse_cell,
    parse_range,
    range_ref,
    ranges_intersect,
)
from .workbook import read_cells


class ApprovalRejected(Exception):
    """The approval cannot become a compliant version; nothing is published."""


def parse_approval(payload):
    corrections = {}
    for rng_ref, value in (payload.get("corrections") or {}).items():
        rng = parse_range(rng_ref)
        for row, col in cells_in_range(*rng):
            corrections[(row, col)] = value
    keep_merged = []
    for group in payload.get("keep_merged") or []:
        cells = [parse_cell(ref) for ref in group]
        if len(cells) < 2:
            raise ApprovalRejected("keep_merged group needs at least two cells: %r" % (group,))
        keep_merged.append(cells)
    if not corrections and not keep_merged:
        raise ApprovalRejected("approval form is empty")
    return corrections, keep_merged


def approval_scope(index, corrections, keep_merged=()):
    """Bounding box of corrections, keep-merged groups and connected merges."""
    seeds = [(row, col, row, col) for row, col in corrections]
    for group in keep_merged:
        rows = [r for r, _c in group]
        cols = [c for _r, c in group]
        seeds.append((min(rows), min(cols), max(rows), max(cols)))
    scope = bounding_box(seeds)
    changed = True
    while changed:
        changed = False
        for merge in index.merges:
            if ranges_intersect(merge, scope) and not _inside(merge, scope):
                scope = bounding_box([scope, merge])
                changed = True
    return scope


def _inside(inner, outer):
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and inner[2] <= outer[2]
        and inner[3] <= outer[3]
    )


def effective_values(xlsx_bytes, index, scope):
    """Value and format each scope cell effectively shows (merges resolved)."""
    scope_cells = set(cells_in_range(*scope))
    anchors = set()
    for merge in index.merges_intersecting(scope):
        anchors.add((merge[0], merge[1]))
    stored, _rows = read_cells(xlsx_bytes, index, scope_cells | anchors)
    values = {}
    for row, col in scope_cells:
        merge = index.merge_containing(row, col)
        if merge is not None:
            values[(row, col)] = stored.get((merge[0], merge[1]), (None, "General"))
        else:
            values[(row, col)] = stored.get((row, col), (None, "General"))
    return values


def minimal_partition(cells):
    """Split same-valued cells into the fewest disjoint rectangles.

    Every rectangle becomes one merge storing a single anchor value, so the
    number of rectangles is exactly the number of value-storing cells.
    """
    cells = frozenset(cells)
    if not cells:
        return []
    if len(cells) > 64:
        return _greedy_partition(cells)

    @lru_cache(maxsize=None)
    def solve(remaining):
        if not remaining:
            return ()
        row0, col0 = min(remaining)
        max_row = max(r for r, _c in remaining)
        max_col = max(c for _r, c in remaining)
        best = None
        row1 = row0
        while row1 <= max_row:
            col1 = col0
            while col1 <= max_col:
                rect = frozenset(cells_in_range(row0, col0, row1, col1))
                if rect <= remaining:
                    candidate = ((row0, col0, row1, col1),) + solve(remaining - rect)
                    if best is None or len(candidate) < len(best):
                        best = candidate
                col1 += 1
            row1 += 1
        return best

    return list(solve(cells))


def _greedy_partition(cells):
    remaining = set(cells)
    rects = []
    while remaining:
        row0, col0 = min(remaining)
        row1, col1 = row0, col0
        while (row0, col1 + 1) in remaining:
            col1 += 1
        while all((row1 + 1, c) in remaining for c in range(col0, col1 + 1)):
            row1 += 1
        rect = cells_in_range(row0, col0, row1, col1)
        rects.append((row0, col0, row1, col1))
        remaining.difference_update(rect)
    return rects


def plan_layout(index, values, keep_merged, scope):
    """Decide merges and stored anchors inside the scope.

    Returns (rects, stored) where rects are merge rectangles and stored maps
    (row, col) -> (value, number_format) for each anchor. Raises
    ApprovalRejected when a keep-merged constraint conflicts with the
    approved values.
    """
    reserved = set()
    forced = []
    for group in keep_merged:
        rows = [r for r, _c in group]
        cols = [c for _r, c in group]
        box = (min(rows), min(cols), max(rows), max(cols))
        if not _inside(box, scope):
            raise ApprovalRejected(
                "keep_merged group %s reaches outside the approval scope %s"
                % (range_ref(*box), range_ref(*scope))
            )
        box_values = {values[cell][0] for cell in cells_in_range(*box)}
        if len(box_values) != 1 or None in box_values:
            raise ApprovalRejected(
                "keep_merged group %s holds different discounts %s; "
                "one merged region cannot store them all"
                % (range_ref(*box), sorted(v for v in box_values if v is not None))
            )
        forced.append(box)
        reserved.update(cells_in_range(*box))

    by_value = defaultdict(set)
    for cell, (value, _fmt) in values.items():
        if value is None or cell in reserved:
            continue
        by_value[value].add(cell)

    rects = list(forced)
    for value_cells in by_value.values():
        rects.extend(minimal_partition(value_cells))

    stored = {}
    for rect in rects:
        anchor = (rect[0], rect[1])
        stored[anchor] = values[anchor]
    return rects, stored


def build_revision(xlsx_bytes, index, payload):
    """Validate an approval and build the revised workbook bytes.

    Returns (new_bytes, report). Raises ApprovalRejected without touching
    anything when the approval cannot be published.
    """
    corrections, keep_merged = parse_approval(payload)
    if not corrections:
        raise ApprovalRejected("approval form has no corrections")
    scope = approval_scope(index, corrections, keep_merged)
    values = effective_values(xlsx_bytes, index, scope)
    for cell, value in corrections.items():
        fmt = values[cell][1]
        values[cell] = (value, fmt)
    rects, stored = plan_layout(index, values, keep_merged, scope)

    wb = load_workbook(io.BytesIO(xlsx_bytes))
    ws = wb[index.sheet_name]
    for merge in index.merges:
        if ranges_intersect(merge, scope):
            ws.unmerge_cells(range_ref(*merge))
    for row, col in cells_in_range(*scope):
        ws.cell(row=row, column=col).value = None
    for (row, col), (value, fmt) in stored.items():
        cell = ws.cell(row=row, column=col)
        cell.value = value
        cell.number_format = fmt
    for rect in rects:
        if (rect[0], rect[1]) != (rect[2], rect[3]):
            ws.merge_cells(range_ref(*rect))
    out = io.BytesIO()
    wb.save(out)
    report = {
        "scope": range_ref(*scope),
        "merges": [range_ref(*rect) for rect in rects],
        "stored_cells": len(stored),
    }
    return out.getvalue(), report
