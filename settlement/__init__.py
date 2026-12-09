"""财务结算服务：Ion 原票校验、补账过账规划与事件溯源查询。"""

from .errors import (
    PeriodClosedError,
    RequestConflictError,
    SettlementError,
    StoreCorruptionError,
    VoucherValidationError,
)
from .ledger import EntryRecord, LedgerService, RequestRecord
from .model import BackfillRequest, Line, Option, OptionGroup, Voucher, parse_voucher, precision_report
from .planner import (
    AccountViolation,
    AuthorizationBlock,
    Plan,
    PlanStatus,
    plan_backfill,
)
from .protocol import dump_result, parse_request, result_to_ion

__all__ = [
    "AccountViolation",
    "AuthorizationBlock",
    "BackfillRequest",
    "EntryRecord",
    "LedgerService",
    "Line",
    "Option",
    "OptionGroup",
    "PeriodClosedError",
    "Plan",
    "PlanStatus",
    "RequestConflictError",
    "RequestRecord",
    "SettlementError",
    "StoreCorruptionError",
    "Voucher",
    "VoucherValidationError",
    "dump_result",
    "parse_request",
    "parse_voucher",
    "plan_backfill",
    "precision_report",
    "result_to_ion",
]
