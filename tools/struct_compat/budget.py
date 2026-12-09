"""Run-level resident memory budget."""

from __future__ import annotations

import contextlib
import resource
import sys
from typing import Iterator

MIB = 1024 * 1024
DEFAULT_LIMIT_MIB = 64.0


def _maxrss_bytes() -> int:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform.startswith("linux"):
        raw *= 1024
    return raw


class RssBudget:
    """Track resident growth from the start of a check run.

    The checker streams sites and keeps only compact results.  The budget starts
    after imports so interpreter startup is not charged, then records the peak
    resident growth.  A breach raises ``MemoryError``.
    """

    def __init__(self, limit_mib: float = DEFAULT_LIMIT_MIB) -> None:
        self.limit_mib = float(limit_mib)
        self.start = 0
        self.peak = 0

    def start_run(self) -> "RssBudget":
        self.start = self.peak = _maxrss_bytes()
        return self

    def sample(self) -> float:
        self.peak = max(self.peak, _maxrss_bytes())
        return self.growth_mib

    @property
    def growth_mib(self) -> float:
        return max(0.0, (self.peak - self.start) / MIB)

    def check(self) -> None:
        self.sample()
        if self.growth_mib > self.limit_mib:
            raise MemoryError(
                f"resident memory grew {self.growth_mib:.1f} MiB, over the "
                f"{self.limit_mib:.0f} MiB limit"
            )


@contextlib.contextmanager
def rss_budget(limit_mib: float = DEFAULT_LIMIT_MIB) -> Iterator[RssBudget]:
    budget = RssBudget(limit_mib).start_run()
    try:
        yield budget
    finally:
        try:
            budget.check()
        except MemoryError:
            raise
