"""GSB1109-62357 Define-XML batch archive reconciliation.

A streaming reconciliation desk for two Define-XML contracts inside one
measurement batch. It resolves the two summaries of each measurement by
their actual ItemRefs, applies approved conversions with exact arithmetic,
preserves the explicit-blank vs missing distinction, validates digest-bound
batch signatures with scoped late signing, and classifies every measurement
as ``confirmed`` / ``multiple_candidates`` / ``no_common_explanation``.

Public entry points:

* :func:`run_reconciliation` — in-memory report for a case directory.
* :func:`reconcile_in_memory` — direct API over contracts/rows/signatures.
* :func:`run_streaming` — streaming full or targeted incremental run.
* :func:`build_scenario` — generate the canonical narrative/scale case.
* :func:`run_correction_experiment` — the 120k-row correction experiment.
* ``python -m odmlib.archive.cli demo|run|correct|bench`` — command line.
"""

from __future__ import annotations

from .define_contract import ContractIndex, DefineContract, load_define_contract, load_contracts_from_directory
from .incremental import run_correction_experiment
from .model import (
    ArchiveEntry,
    BatchStatus,
    BatchVerdict,
    ClauseRef,
    Conversion,
    DefineContract as DefineContractModel,
    MeasurementResolution,
    PresenceKind,
    ReconcileReport,
    ReconcileStatus,
    RunStats,
    SignatureRecord,
)
from .reconcile import Reconciler
from .runner import (
    CaseLayout,
    PipelineResult,
    compare_output_directories,
    discover_case,
    reconcile_in_memory,
    run_reconciliation,
    run_streaming,
    write_report_outputs,
)
from .scenario import STORY_BATCHES, build_scenario
from .signatures import SignatureLedger, evaluate_batch, verify_signature
from .sources import BatchIndex, ReadMeter

reconcile_archive = run_reconciliation
reconcile_case = run_reconciliation
archive_case = run_reconciliation
correct_batches = run_streaming
review_case_streaming = run_streaming

__all__ = [
    "ArchiveEntry",
    "BatchIndex",
    "BatchStatus",
    "BatchVerdict",
    "CaseLayout",
    "ClauseRef",
    "ContractIndex",
    "Conversion",
    "DefineContract",
    "DefineContractModel",
    "MeasurementResolution",
    "PipelineResult",
    "PresenceKind",
    "ReconcileReport",
    "ReconcileStatus",
    "Reconciler",
    "ReadMeter",
    "RunStats",
    "SignatureLedger",
    "SignatureRecord",
    "STORY_BATCHES",
    "archive_case",
    "build_scenario",
    "compare_output_directories",
    "correct_batches",
    "discover_case",
    "evaluate_batch",
    "load_contracts_from_directory",
    "load_define_contract",
    "reconcile_archive",
    "reconcile_case",
    "reconcile_in_memory",
    "review_case_streaming",
    "run_correction_experiment",
    "run_reconciliation",
    "run_streaming",
    "verify_signature",
    "write_report_outputs",
]

__version__ = "1.0.0"
