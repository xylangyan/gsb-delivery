"""Exact monetary values for the settlement ledger.

The ledger is moving from whole cents (``分``) to thousandths of a yuan.
An amount therefore has to carry more than a number: the source may have
been an integer ``0``, a decimal ``0.000``, SQL ``NULL`` or a column that was
absent from the source row altogether.  Those four situations are not
interchangeable and must survive a round trip through the store.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from enum import Enum
from typing import Any, Optional


CENT = Decimal("0.01")


class AmountState(str, Enum):
    """Where an amount came from and whether it has a value."""

    INTEGER = "integer"
    DECIMAL = "decimal"
    INTEGER_ZERO = "integer_zero"
    DECIMAL_ZERO = "decimal_zero"
    SQL_NULL = "sql_null"
    MISSING_COLUMN = "missing_column"

    @property
    def present(self) -> bool:
        return self not in (AmountState.SQL_NULL, AmountState.MISSING_COLUMN)


class AmountError(ValueError):
    """Base class for amount errors."""


class AmountNotPresent(AmountError):
    """Raised when a value is requested from NULL or a missing column."""


class AmountNotExactInCents(AmountError):
    """Raised when a value cannot be represented as whole cents."""


def _decimal_from(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool):
        raise AmountError("boolean is not a monetary amount")
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        result = Decimal(value)
    else:
        # Never pass a float to Decimal directly: that would reintroduce
        # binary floating point into a ledger that is explicitly decimal.
        result = Decimal(str(value))
    if not result.is_finite():
        raise AmountError(f"{result!r} is not a finite monetary amount")
    return result


def _scale_of(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    if exponent >= 0:
        return 0
    return -int(exponent)


def _quantize_to_cents(value: Decimal, rounding: str) -> Decimal:
    # Leave enough context for large values with many significant digits.
    digits = len(value.as_tuple().digits)
    with localcontext() as ctx:
        ctx.prec = max(28, digits + 8)
        return value.quantize(CENT, rounding=rounding)


@dataclass(frozen=True)
class Amount:
    """An exact decimal amount plus its source state.

    ``value`` is ``None`` only for :attr:`AmountState.SQL_NULL` and
    :attr:`AmountState.MISSING_COLUMN`.  Trailing zeroes are deliberately
    preserved: ``Decimal("0.000")`` keeps scale 3 and ``Decimal("0.020")``
    keeps scale 3 as well.
    """

    value: Optional[Decimal]
    state: AmountState
    raw: Optional[str] = None

    def __post_init__(self):
        if self.state.present and self.value is None:
            raise AmountError(f"{self.state.value} amount needs a value")
        if not self.state.present and self.value is not None:
            raise AmountError(f"{self.state.value} amount must not have a value")
        if self.value is not None and not self.value.is_finite():
            raise AmountError(f"{self.value!r} is not a finite monetary amount")

    # -- constructors -------------------------------------------------
    @classmethod
    def from_int(cls, value: int) -> "Amount":
        if isinstance(value, bool):
            raise AmountError("boolean is not a monetary amount")
        decimal_value = Decimal(value)
        state = AmountState.INTEGER_ZERO if decimal_value == 0 else AmountState.INTEGER
        return cls(decimal_value, state, str(value))

    @classmethod
    def from_decimal(cls, value: Any) -> "Amount":
        decimal_value = _decimal_from(value)
        state = AmountState.DECIMAL_ZERO if decimal_value == 0 else AmountState.DECIMAL
        return cls(decimal_value, state, format(decimal_value, "f"))

    @classmethod
    def sql_null(cls) -> "Amount":
        return cls(None, AmountState.SQL_NULL, None)

    @classmethod
    def missing_column(cls) -> "Amount":
        return cls(None, AmountState.MISSING_COLUMN, None)

    @classmethod
    def from_row(cls, value: Any, *, column_present: bool = True) -> "Amount":
        """Build an amount from a database/source row.

        ``column_present=False`` models a source row that did not contain the
        column at all.  A present column with a ``None`` value models SQL NULL.
        """

        if not column_present:
            return cls.missing_column()
        if value is None:
            return cls.sql_null()
        if isinstance(value, int) and not isinstance(value, bool):
            return cls.from_int(value)
        return cls.from_decimal(value)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Amount":
        value = data.get("value")
        if value is not None:
            value = Decimal(value)
        return cls(value, AmountState(data["state"]), data.get("raw"))

    # -- properties ---------------------------------------------------
    @property
    def present(self) -> bool:
        return self.state.present

    @property
    def is_zero(self) -> bool:
        return self.present and self.value == 0

    @property
    def scale(self) -> Optional[int]:
        if self.value is None:
            return None
        return _scale_of(self.value)

    @property
    def sign(self) -> Optional[int]:
        """Return -1, 0 or 1; a signed negative zero keeps its sign."""

        if self.value is None:
            return None
        if self.value < 0:
            return -1
        if self.value == 0:
            return -1 if self.value.is_signed() else 0
        return 1

    @property
    def text(self) -> Optional[str]:
        if self.value is None:
            return None
        return format(self.value, "f")

    def as_decimal(self) -> Decimal:
        if self.value is None:
            raise AmountNotPresent(f"{self.state.value} has no decimal value")
        return self.value

    def exact_cents(self) -> Optional[int]:
        """Return whole cents, or ``None`` when rounding would be required."""

        if self.value is None:
            return None
        scaled = self.value.scaleb(2)
        integral = scaled.to_integral_value()
        if scaled != integral:
            return None
        return int(integral)

    def require_exact_cents(self) -> int:
        cents = self.exact_cents()
        if cents is None:
            raise AmountNotExactInCents(f"{self.text} is not an exact number of cents")
        return cents

    def rounded_cents(self, rounding: str = ROUND_HALF_UP) -> int:
        if self.value is None:
            raise AmountNotPresent(f"{self.state.value} has no cents value")
        return int(_quantize_to_cents(self.value, rounding).scaleb(2))

    def is_exact_in_cents(self) -> bool:
        return self.exact_cents() is not None

    # -- serialisation ------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.text,
            "state": self.state.value,
            "raw": self.raw,
        }

    def __str__(self) -> str:
        if self.value is None:
            return self.state.value
        return self.text or ""


def sum_amounts(amounts) -> Optional[Decimal]:
    """Sum present amounts; return ``None`` if any amount is absent."""

    total = Decimal(0)
    for amount in amounts:
        if not isinstance(amount, Amount):
            amount = Amount.from_decimal(amount)
        if not amount.present:
            return None
        total += amount.as_decimal()
    return total
