"""Approval vocabulary alias module.

Re-exports the approval workflow from :mod:`pysondb.approvals` under the
shorter ``pysondb.approval`` name.
"""

from .approvals import (
    ApprovalWorkflow,
    ApprovalWorkflow as ApprovalManager,
    ApprovalTicket as ApprovalTicketRecord,
    Receipt as ApprovalReceipt,
    ConflictReport,
    ConflictItem,
    BatchConflictError,
    RequestIdConflictError,
    ApprovalBudgetError,
    TicketNotFoundError,
    ReceiptUnavailableError,
    ApprovalError,
    TypeCondition,
)

__all__ = [
    "ApprovalWorkflow",
    "ApprovalManager",
    "ApprovalTicketRecord",
    "ApprovalReceipt",
    "ConflictReport",
    "ConflictItem",
    "BatchConflictError",
    "RequestIdConflictError",
    "ApprovalBudgetError",
    "TicketNotFoundError",
    "ReceiptUnavailableError",
    "ApprovalError",
    "TypeCondition",
]
