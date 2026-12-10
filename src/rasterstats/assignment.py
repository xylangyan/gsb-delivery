"""Pixel-to-zone assignment entry points for 街区汇交.

Thin alias layer over :mod:`rasterstats.reconcile` for callers that describe
the delivered partition as assigning each measured pixel to one terminal
survey zone.
"""

from rasterstats.reconcile import (
    GridCell,
    ReconciliationError,
    ZoneSpec,
    assign_cells,
    assign_pixels,
    reconcile_cells,
    reconcile_zones,
    result_to_geojson,
    solve_partition,
)

__all__ = [
    "GridCell",
    "ReconciliationError",
    "ZoneSpec",
    "assign_cells",
    "assign_pixels",
    "reconcile_cells",
    "reconcile_zones",
    "result_to_geojson",
    "solve_partition",
]

assign = reconcile_zones
assign_grid = reconcile_cells
