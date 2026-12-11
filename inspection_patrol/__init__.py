"""North/South GraphQL inspection subscription patrol solution.

Public entry points:

* :func:`run_scripted_scenario` — execute the full incident and emit the
  receipt/confirmation/peak report JSON;
* :class:`PatrolCoordinator` — the reusable bounded, idempotent engine;
* :class:`ScriptedInspectionGateway` — scripted two-region upstream;
* :func:`build_inspection_schema` (via :mod:`inspection_patrol.graphql_link`)
  — real graphql-core subscription wiring.
"""

from __future__ import annotations

from .archive import IdempotentArchive
from .coordinator import PatrolCoordinator, SubscriptionRuntime
from .gateway import (
    BlockedDetails,
    ReadyDetails,
    ScriptedInspectionGateway,
    SubscriptionChannel,
)
from .ledger import AdmissionGate, ReceiptLedger
from .model import (
    EVENT_SUBSCRIPTION,
    MAX_PENDING_EVENTS,
    NORTH,
    SOUTH,
    ZONE_LABELS,
    Confirmation,
    ConfirmationStatus,
    ConnectionLost,
    DetailRow,
    EpisodeOutcome,
    InspectionHeader,
    Receipt,
    ReceiptKind,
    StreamEnvelope,
    StoredInspection,
)
from .graphql_link import (
    INSPECTION_SCHEMA,
    SUBSCRIPTION_DOCUMENT,
    build_inspection_schema,
    open_graphql_subscription,
)
from .report import build_report, console_summary, write_report
from .scenario import (
    DEFAULT_REPORT_PATH,
    run_bounded_load_check,
    run_scripted_scenario,
    wait_until,
)

__version__ = "1.0.0"

__all__ = [
    "AdmissionGate",
    "BlockedDetails",
    "Confirmation",
    "ConfirmationStatus",
    "ConnectionLost",
    "DEFAULT_REPORT_PATH",
    "DetailRow",
    "EVENT_SUBSCRIPTION",
    "EpisodeOutcome",
    "IdempotentArchive",
    "INSPECTION_SCHEMA",
    "InspectionHeader",
    "MAX_PENDING_EVENTS",
    "NORTH",
    "SOUTH",
    "SUBSCRIPTION_DOCUMENT",
    "PatrolCoordinator",
    "Receipt",
    "ReceiptKind",
    "ReadyDetails",
    "ReceiptLedger",
    "ScriptedInspectionGateway",
    "StreamEnvelope",
    "StoredInspection",
    "SubscriptionChannel",
    "SubscriptionRuntime",
    "ZONE_LABELS",
    "build_inspection_schema",
    "build_report",
    "console_summary",
    "open_graphql_subscription",
    "run_bounded_load_check",
    "run_scripted_scenario",
    "wait_until",
    "write_report",
]
