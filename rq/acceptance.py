"""Purpose-aware acceptance mode for RQ dependencies.

Implementation lives in :mod:`rq.settlement`; this module is a stable,
descriptive import path for the per-purpose acceptance API.

Typical usage::

    from rq.acceptance import PurposeAcceptance, PurposeRequirement, SettlementLedger
    from rq.job import Dependency

    plan = PurposeAcceptance(report_id='jia', requirements=[...])
    queue.enqueue(report_func, depends_on=Dependency(acceptance=plan))
"""

# ruff: noqa: F401  (re-export surface)
from .settlement import (
    AcceptanceMode,
    BlankToken,
    BlockedPurpose,
    BlockReason,
    CheckResult,
    ClaimReceipt,
    Evaluation,
    InvalidSignCredentialError,
    Ledger,
    OutcomeState,
    PurposeAcceptance,
    PurposeRequirement,
    ReconciliationReport,
    ReportAllocation,
    ReportSpec,
    ReportState,
    SealDecision,
    SealResult,
    SelectionPlan,
    SettlementError,
    SettlementLedger,
    SignKind,
    SignOff,
    SignUsage,
    TokenAssignment,
    TokenScope,
    TokenStatus,
    TokenUse,
    UnknownReportError,
    UnknownTokenError,
    purpose_dependency,
    solve_seal,
)

__all__ = [
    'AcceptanceMode',
    'BlankToken',
    'BlockReason',
    'BlockedPurpose',
    'CheckResult',
    'ClaimReceipt',
    'Evaluation',
    'InvalidSignCredentialError',
    'Ledger',
    'OutcomeState',
    'PurposeAcceptance',
    'PurposeRequirement',
    'ReconciliationReport',
    'ReportAllocation',
    'ReportSpec',
    'ReportState',
    'SealDecision',
    'SealResult',
    'SelectionPlan',
    'SignKind',
    'SignOff',
    'SignUsage',
    'SettlementError',
    'SettlementLedger',
    'TokenAssignment',
    'TokenScope',
    'TokenStatus',
    'TokenUse',
    'UnknownReportError',
    'UnknownTokenError',
    'purpose_dependency',
    'solve_seal',
]
