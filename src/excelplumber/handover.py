"""Prompt-aligned facade for the handover merged-anchor workflow.

The canonical implementation lives in :mod:`excelplumber.window`,
:mod:`excelplumber.reconcile`, and :mod:`excelplumber.corrections`.  This module
exposes the same capabilities under vocabulary matching the handover scenario
("small query window", "old/new positions", "correction source") so callers and
acceptance scripts can use either naming.  Everything here is a thin alias; no
behavior is duplicated.

Typical use::

    from excelplumber.handover import read_merged_window, compare_workbooks

    cells = read_merged_window("old_handover.xlsx", "交接台账", "K100000:L100002")
    report = compare_workbooks("old_handover.xlsx", "new_handover.xlsx")
    for mapping in report.pending:
        print(mapping.relation, mapping.old, mapping.new)
"""

from __future__ import annotations

from .corrections import (
    CorrectionResult,
    apply_mapped_correction,
    write_correction,
)
from .reconcile import (
    CorrectionPlan,
    Mapping,
    Position,
    Relation,
    ReconciliationReport,
    ReviewState,
    map_address,
    reconcile_workbooks,
    resolve_correction,
)
from .window import (
    MergeIndex,
    MergeRegion,
    WindowCell,
    WindowQuery,
    WindowReader,
    list_sheet_names,
    query_window,
    read_cell,
    read_grid,
    read_window,
)

# Prompt-aligned aliases.
MergedWindowReader = WindowReader
CellView = WindowCell
WindowResult = WindowQuery
read_merged_window = read_window
query_range = query_window
get_cell = read_cell
compare_workbooks = reconcile_workbooks
map_old_to_new = resolve_correction
map_cell_address = map_address
WorkbookComparison = ReconciliationReport
CellMapping = Mapping
CorrectionMapping = CorrectionPlan
apply_correction = write_correction
apply_reconciled_correction = apply_mapped_correction

__all__ = [
    # Window reads
    "MergedWindowReader",
    "WindowReader",
    "CellView",
    "WindowCell",
    "WindowResult",
    "WindowQuery",
    "MergeRegion",
    "MergeIndex",
    "read_merged_window",
    "read_window",
    "query_range",
    "query_window",
    "get_cell",
    "read_cell",
    "read_grid",
    "list_sheet_names",
    # Old/new correspondence
    "compare_workbooks",
    "reconcile_workbooks",
    "map_old_to_new",
    "resolve_correction",
    "map_cell_address",
    "WorkbookComparison",
    "ReconciliationReport",
    "CellMapping",
    "Mapping",
    "CorrectionMapping",
    "CorrectionPlan",
    "Position",
    "Relation",
    "ReviewState",
    # Corrections
    "apply_correction",
    "write_correction",
    "apply_reconciled_correction",
    "apply_mapped_correction",
    "CorrectionResult",
]
