"""结算服务异常层次。"""

from __future__ import annotations


class SettlementError(Exception):
    """所有结算服务错误的基类。"""


class VoucherValidationError(SettlementError):
    """原票本身不成立（小计、冲销、同号冲突等）。"""

    def __init__(self, message: str, *, voucher_id: str | None = None, evidence: list[str] | None = None):
        super().__init__(message)
        self.voucher_id = voucher_id
        self.evidence = list(evidence or [])


class RequestConflictError(SettlementError):
    """幂等请求编号被不同载荷复用。"""


class StoreCorruptionError(SettlementError):
    """WAL/快照出现无法恢复的损坏。"""


class PeriodClosedError(SettlementError):
    """期间已封版，需要先重开才能继续过账。"""
