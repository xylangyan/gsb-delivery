"""Archive view entry point for warranty Microdata pages.

Thin compatibility module; the implementation lives in
:mod:`extruct.warranty`.
"""

from extruct.warranty import (
    ArchiveView,
    ChangeReceipt,
    CycleReport,
    Edge,
    MicrodataGraph,
    NodeRecord,
    Occurrence,
    ScopeRecord,
    UnresolvedRef,
    WarrantyLedger,
    archive_from_html,
    build_archive,
    build_warranty_archive,
    default_stable_id,
    is_warranty_property,
    run_cycle_demo,
    run_narrative_demo,
)

__all__ = [
    "ArchiveView",
    "ChangeReceipt",
    "CycleReport",
    "Edge",
    "MicrodataGraph",
    "NodeRecord",
    "Occurrence",
    "ScopeRecord",
    "UnresolvedRef",
    "WarrantyLedger",
    "archive_from_html",
    "build_archive",
    "build_warranty_archive",
    "default_stable_id",
    "is_warranty_property",
    "run_cycle_demo",
    "run_narrative_demo",
]
