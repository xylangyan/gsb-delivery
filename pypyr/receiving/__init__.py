"""Durable local receiving ledger driven by pypyr pipelines.

Public surface:
- ReceivingEngine: receipts, withdrawals, consolidation, versions.
- ReceiptStore: append-only journals and bounded in-memory projections.
- WorkOrderSpec: approved branches, required receipts and fields.
- evaluation: consolidate branches and decide whether a ledger publishes.

Identity is always (work order, step), never display material. Attempt state
and settled state are separate; only a completion receipt settles a step.
"""
from pypyr.receiving.engine import ReceivingEngine
from pypyr.receiving.errors import (AttemptRecorded,
                                    DuplicateReceipt,
                                    InvalidFieldValue,
                                    PublishBlocked,
                                    ReceivingError,
                                    SpecError,
                                    StepPending)
from pypyr.receiving.model import canonical_json, field_presence
from pypyr.receiving.spec import BranchSpec, WorkOrderDef, WorkOrderSpec
from pypyr.receiving.store import ReceiptStore

__all__ = [
    'AttemptRecorded',
    'BranchSpec',
    'DuplicateReceipt',
    'InvalidFieldValue',
    'PublishBlocked',
    'ReceiptStore',
    'ReceivingEngine',
    'ReceivingError',
    'SpecError',
    'StepPending',
    'WorkOrderDef',
    'WorkOrderSpec',
    'canonical_json',
    'field_presence',
]
