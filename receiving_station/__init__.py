"""receiving_station — pypeln-backed independent work-order inspection station.

Scenario mapping (GSB1109-PERSONAL-62400):

* 收件站 uses :mod:`pypeln` thread pipelines to send original items through the
  inspection stages declared by each work order.
* Work orders (``A`` needs three stages, ``B`` needs two) carry stable ids and
  per-item stage precedence.
* Each source/cabinet (来源/柜) accepts stage tasks sequentially
  (:class:`~receiving_station.sources.SourceCabinet`).
* Receipts (回条) have stable identities; confirmed stages are never re-run on
  work-order resend.
* B settles and is delivered as soon as both valid receipts are confirmed,
  independent of slow A.
* Cancelling A withdraws only A: confirmed receipts stay durable, receipts that
  arrive afterwards are recorded as ``late_after_withdrawal``, and other
  cabinets' orders (C) keep completing.
* The formal active window is capped at 128 orders and withdrawal releases the
  slot immediately; all history lives in a bounded-memory SQLite ledger.

Quick start::

    from receiving_station import (
        ReceivingStation, WorkOrder, Receipt, SourceCabinet, PipelineRunner,
        build_canonical_scenario, run_canonical_demo, run_growth_probe,
    )

    report = run_canonical_demo("receiving_station_report")

See ``tests/test_receiving_station.py`` for executable usage of every rule.
"""

from __future__ import annotations

from .domain import (
    ACTIVE_STATUSES,
    CLOSED_STATUSES,
    MAX_ACTIVE_ORDERS,
    ActiveWindowFull,
    Delivery,
    ItemSpec,
    OrderStatus,
    OrderView,
    Receipt,
    ReceiptDisposition,
    ReceiptResult,
    RegistrationKind,
    RegistrationResult,
    StageConfirmation,
    StageSpec,
    UnknownOrderError,
    WithdrawalResult,
    WorkOrder,
    coerce_order,
    coerce_receipt,
    default_receipt_id,
)
from .growth import run_growth_probe
from .history import HistoryStore
from .runner import PipelineRunner, process_orders_ordered, wait_until
from .scenario import CanonicalScenario, build_canonical_scenario, run_canonical_demo
from .sources import SourceCabinet, StageTask, execute_task
from .station import ReceivingStation

__version__ = "1.0.0"

__all__ = [
    # domain
    "MAX_ACTIVE_ORDERS",
    "ACTIVE_STATUSES",
    "CLOSED_STATUSES",
    "OrderStatus",
    "ReceiptDisposition",
    "RegistrationKind",
    "WorkOrder",
    "ItemSpec",
    "StageSpec",
    "Receipt",
    "Delivery",
    "StageConfirmation",
    "OrderView",
    "ReceiptResult",
    "RegistrationResult",
    "WithdrawalResult",
    "ActiveWindowFull",
    "UnknownOrderError",
    "coerce_order",
    "coerce_receipt",
    "default_receipt_id",
    # storage / station
    "HistoryStore",
    "ReceivingStation",
    # sources / pypeln runner
    "SourceCabinet",
    "StageTask",
    "execute_task",
    "PipelineRunner",
    "process_orders_ordered",
    "wait_until",
    # canonical scenario + growth evidence
    "CanonicalScenario",
    "build_canonical_scenario",
    "run_canonical_demo",
    "run_growth_probe",
    "__version__",
]
