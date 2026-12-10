"""Pixel allocation entry points for the 街区汇交 reconciliation workflow.

This module is a thin alias layer over :mod:`rasterstats.reconcile` so callers
that think of the feature as *allocating* overlapping pixels to signed zones
can import the same implementation under allocation-oriented names.
"""

from rasterstats.reconcile import (
    GridCell,
    ReconciliationError,
    ZoneSpec,
    allocate_cells,
    allocate_pixels,
    allocate_zones,
    reconcile_cells,
    reconcile_zones,
    result_to_geojson,
    solve_partition,
)

__all__ = [
    "GridCell",
    "ReconciliationError",
    "ZoneSpec",
    "allocate_cells",
    "allocate_pixels",
    "allocate_zones",
    "reconcile_cells",
    "reconcile_zones",
    "result_to_geojson",
    "solve_partition",
]

# Additional verb-first aliases for callers naming the operation "allocate".
allocate = reconcile_zones
allocate_grid = reconcile_cells
