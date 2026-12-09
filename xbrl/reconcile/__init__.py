"""Approved-classification XBRL fact reconciliation engine.

Public entry points::

    from xbrl.reconcile import (
        ApprovedCatalog, read_inbox, reconcile, LedgerStore,
        RecordIndex, ImpactChange, closure_from_index, run_demo,
    )

The engine keeps the full coordinate provenance of every fact
(approved QName + periodType + real entity + period + dimensions + unit +
precision), quarantines context/periodType mismatches with their original
ticket, reconciles duplicate precision ranges, separates duration flows from
instant balances, preserves empty / explicit nil / true zero sources, and
provides independently reopenable sealed books plus scoped impact closure and
locality probes for large unrelated archives.
"""

from xbrl.reconcile.aggregate import (
    CellResult,
    ConflictRecord,
    LegacyAudit,
    ReconciliationResult,
    SubtotalRow,
    audit_legacy_ledger,
    reconcile,
    read_legacy_ledger,
)
from xbrl.reconcile.catalog import ApprovedCatalog, ApprovedConcept, EntityLink, SemanticGroup
from xbrl.reconcile.impact import ImpactChange, ImpactClosure, ImpactGraph, closure_from_index
from xbrl.reconcile.index import RecordIndex
from xbrl.reconcile.model import (
    DimensionCoord,
    FactRecord,
    PeriodCoord,
    PeriodKind,
    SourceRef,
    ValueState,
    canonical_decimal,
)
from xbrl.reconcile.precision import PrecisionRange, common_range, fact_range
from xbrl.reconcile.store import LedgerStore, ReopenedBook, RevisionInfo
from xbrl.reconcile.units import UnitSignature, unit_family
from xbrl.reconcile.validate import QuarantineItem, partition_records, validate_record
from xbrl.reconcile.xbrl_reader import IngestionResult, read_inbox, read_jsonl_file, read_xbrl_file
from xbrl.reconcile.scenario import run_demo

__all__ = [
    "ApprovedCatalog",
    "ApprovedConcept",
    "CellResult",
    "ConflictRecord",
    "DimensionCoord",
    "EntityLink",
    "FactRecord",
    "ImpactChange",
    "ImpactClosure",
    "ImpactGraph",
    "IngestionResult",
    "LegacyAudit",
    "LedgerStore",
    "PeriodCoord",
    "PeriodKind",
    "PrecisionRange",
    "QuarantineItem",
    "ReconciliationResult",
    "ReopenedBook",
    "RecordIndex",
    "RevisionInfo",
    "SemanticGroup",
    "SourceRef",
    "SubtotalRow",
    "UnitSignature",
    "ValueState",
    "audit_legacy_ledger",
    "canonical_decimal",
    "closure_from_index",
    "common_range",
    "fact_range",
    "partition_records",
    "read_inbox",
    "read_jsonl_file",
    "read_legacy_ledger",
    "read_xbrl_file",
    "reconcile",
    "run_demo",
    "unit_family",
    "validate_record",
]

__version__ = "1.0.0"
