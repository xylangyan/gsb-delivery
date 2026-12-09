"""Work-order vocabulary alias module.

The approval/work-order implementation lives in :mod:`pysondb.approvals`;
this module re-exports it under the ``pysondb.workorder`` name so that
code written against the work-order terminology can import directly.
"""

from .approvals import (
    ApprovalWorkflow as WorkOrder,
    ApprovalWorkflow as WorkOrderHandle,
    ApprovalWorkflow as WorkOrderManager,
    ApprovalTicket as WorkOrderTicket,
    Receipt as WorkOrderReceipt,
    ConflictReport as WorkOrderConflictReport,
    ConflictItem as WorkOrderConflictItem,
    BatchConflictError as WorkOrderConflictError,
    RequestIdConflictError as WorkOrderRequestConflictError,
    ApprovalBudgetError as WorkOrderBudgetError,
    TicketNotFoundError as WorkOrderNotFoundError,
    ReceiptUnavailableError as WorkOrderReceiptUnavailable,
)
from .approvals import ApprovalWorkflow

__all__ = [
    "WorkOrder",
    "WorkOrderHandle",
    "WorkOrderManager",
    "WorkOrderTicket",
    "WorkOrderReceipt",
    "WorkOrderConflictReport",
    "WorkOrderConflictItem",
    "WorkOrderConflictError",
    "WorkOrderRequestConflictError",
    "WorkOrderBudgetError",
    "WorkOrderNotFoundError",
    "WorkOrderReceiptUnavailable",
    "ApprovalWorkflow",
]
