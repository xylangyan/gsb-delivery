"""Decimal half-even rounding with fixed trailing zeros."""

from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction

_NA = "NA"


def format_fixed(value, places):
    """Format ``value`` to exactly ``places`` decimals using half-even.

    ``value`` may be a ``Fraction`` (exact), ``Decimal``, ``int`` or
    ``float``.  Missing values (``None``) become ``NA``.  Trailing zeros
    are preserved so a 0-place / 2-place format stays distinguishable in
    the emitted ASCII record.
    """
    if value is None:
        return _NA
    if isinstance(value, Fraction):
        dec = _fraction_to_decimal(value, places)
    elif isinstance(value, Decimal):
        dec = value
    else:
        dec = Decimal(repr(float(value)))
    quantum = Decimal(1).scaleb(-places)
    return str(dec.quantize(quantum, rounding=ROUND_HALF_EVEN))


def _fraction_to_decimal(value, places):
    # One extra guard digit so the half-even decision is never made on a
    # prematurely truncated binary/decimal expansion.
    with localcontext() as ctx:
        ctx.prec = max(50, places + 20)
        return Decimal(value.numerator) / Decimal(value.denominator)


def is_missing(text):
    return text == _NA
