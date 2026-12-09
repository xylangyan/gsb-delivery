"""Rounding / precision intervals for XBRL numeric facts.

A reported value together with ``decimals`` (or ``precision``) describes an
interval of true values that would round to the reported number.  Duplicate
submissions with different precision can only be reconciled when their intervals
share a common range; disjoint intervals name a concrete conflict.

All arithmetic uses :class:`decimal.Decimal` so that financial values such as
``1234500`` with ``decimals=0`` do not suffer binary float drift.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal(0)
HALF = Decimal("0.5")


@dataclass(frozen=True)
class PrecisionRange:
    """Closed interval of values consistent with one reported fact."""

    low: Decimal
    high: Decimal
    basis: str
    decimals: int | None = None
    precision: int | None = None
    exact: bool = False

    @property
    def width(self) -> Decimal:
        return self.high - self.low

    def contains(self, value: Decimal) -> bool:
        return self.low <= value <= self.high

    def intersect(self, other: PrecisionRange) -> PrecisionRange | None:
        low = max(self.low, other.low)
        high = min(self.high, other.high)
        if low > high:
            return None
        return PrecisionRange(
            low=low,
            high=high,
            basis="intersection",
            decimals=min((item for item in (self.decimals, other.decimals) if item is not None), default=None),
            precision=min((item for item in (self.precision, other.precision) if item is not None), default=None),
            exact=self.exact and other.exact,
        )

    def to_dict(self) -> dict[str, str | bool | int | None]:
        return {
            "low": str(self.low),
            "high": str(self.high),
            "width": str(self.width),
            "basis": self.basis,
            "decimals": self.decimals,
            "precision": self.precision,
            "exact": self.exact,
        }


def decimals_interval(value: Decimal, decimals: int) -> PrecisionRange:
    """Interval implied by XBRL ``decimals``.

    ``decimals=-3`` rounds to the nearest thousand, so the half-width is
    ``500 = 0.5 * 10**3``; ``decimals=2`` gives half-width ``0.005``.
    """
    step = Decimal(10) ** (-decimals)
    half_width = step * HALF
    return PrecisionRange(
        low=value - half_width, high=value + half_width, basis=f"decimals={decimals}", decimals=decimals
    )


def precision_interval(value: Decimal, precision: int) -> PrecisionRange:
    """Interval implied by XBRL ``precision`` (significant digits)."""
    if precision <= 0:
        raise ValueError("precision must be a positive integer")
    if value == 0:
        # Significant-digit rounding does not define a sensible interval at zero;
        # treat a reported true zero as exact at the reported magnitude.
        return PrecisionRange(low=ZERO, high=ZERO, basis=f"precision={precision}", precision=precision, exact=True)
    exponent = value.adjusted() - precision + 1
    step = Decimal(10) ** exponent
    half_width = step * HALF
    return PrecisionRange(
        low=value - half_width, high=value + half_width, basis=f"precision={precision}", precision=precision
    )


def fact_range(value: Decimal, decimals: int | None, precision: int | None) -> PrecisionRange:
    """Build the uncertainty interval for a numeric fact.

    ``decimals`` takes precedence when present (including ``INF`` which the
    reader normalises to ``None`` with an exact flag carried separately via
    ``decimals`` sentinel handling in the reader).  When neither attribute is
    given the reported value is treated as exact.
    """
    if decimals is not None:
        return decimals_interval(value, decimals)
    if precision is not None:
        return precision_interval(value, precision)
    return PrecisionRange(low=value, high=value, basis="exact", exact=True)


def common_range(ranges: list[PrecisionRange]) -> PrecisionRange | None:
    """Intersect all intervals; ``None`` when any pair leaves no common range."""
    if not ranges:
        return None
    current = ranges[0]
    for item in ranges[1:]:
        intersection = current.intersect(item)
        if intersection is None:
            return None
        current = intersection
    return current


def format_decimal(value: Decimal) -> str:
    """Render a Decimal without scientific notation for reports."""
    text = format(value, "f")
    return text
