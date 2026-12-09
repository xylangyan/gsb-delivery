"""Exact rational numeric helpers for archive reconciliation.

The reconciliation engine never uses binary floating point for value
agreement: recorded tokens are parsed as :class:`fractions.Fraction` so
that approved linear conversions (for example ``mg/dL -> mmol/L`` with
factor ``1/18``) compare exactly. Native JSON numbers are only produced at
the boundary for reporting, alongside an exact decimal/rational string.
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any, Optional

_INTEGER_TOKEN = re.compile(r"^[+-]?\d+$")
_DECIMAL_TOKEN = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")
_RATIONAL_TOKEN = re.compile(r"^[+-]?\d+/\d+$")

_TEXT_DATA_TYPES = {
    "text", "string", "date", "datetime", "time", "partialdate",
    "partialdatetime", "durationdatetime", "bool", "boolean",
}
_INTEGER_DATA_TYPES = {"integer", "int"}


def parse_exact(value: Any) -> Optional[Fraction]:
    """Parse a recorded numeric value into an exact ``Fraction``.

    Accepts ``int``, ``Fraction``, decimal strings (``"10.0"``), integer
    strings (``"180"``), explicit rationals (``"1/18"``) and ``Decimal``.
    Returns ``None`` for blank/``None`` input and raises ``ValueError`` for
    tokens that cannot be interpreted as numbers.
    """
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value).limit_denominator(10**12)
    if hasattr(value, "as_integer_ratio") and not isinstance(value, str):
        return Fraction(value.numerator, value.denominator)
    text = str(value).strip()
    if text == "":
        return None
    if _RATIONAL_TOKEN.match(text):
        numerator, denominator = text.split("/")
        return Fraction(int(numerator), int(denominator))
    if _DECIMAL_TOKEN.match(text):
        return Fraction(text)
    raise ValueError(f"cannot parse numeric value: {value!r}")


def token_numeric_kind(token: Any, data_type: Optional[str] = None) -> str:
    """Return the actual numeric kind of a recorded token.

    ``"integer"`` for integral tokens/ODM integer items, ``"decimal"`` for
    non-integral numeric tokens, and ``"text"`` for non-numeric items.
    """
    if data_type and str(data_type).lower() in _TEXT_DATA_TYPES:
        return "text"
    if token is None or token == "":
        return "text"
    text = str(token).strip()
    if _INTEGER_TOKEN.match(text):
        return "integer"
    if _DECIMAL_TOKEN.match(text):
        return "decimal"
    if _RATIONAL_TOKEN.match(text):
        return "integer" if parse_exact(text).denominator == 1 else "decimal"
    if data_type and str(data_type).lower() in _INTEGER_DATA_TYPES:
        return "integer"
    return "text"


def token_decimal_places(token: Any) -> int:
    """Number of fractional digits explicitly present in a decimal token."""
    text = str(token).strip()
    if "e" in text.lower() or "." not in text:
        return 0
    return len(text.split(".", 1)[1])


def exact_string(value: Fraction) -> str:
    """Render a Fraction as an exact decimal when terminating, else ``n/d``."""
    denominator = value.denominator
    if denominator == 1:
        return str(value.numerator)
    twos = fives = 0
    remainder = denominator
    while remainder % 2 == 0:
        remainder //= 2
        twos += 1
    while remainder % 5 == 0:
        remainder //= 5
        fives += 1
    if remainder != 1:
        return f"{value.numerator}/{value.denominator}"
    places = max(twos, fives)
    scaled_numerator = value.numerator * (10**places // denominator)
    digits = str(abs(scaled_numerator))
    if places > 0:
        if len(digits) <= places:
            digits = digits.zfill(places + 1)
        rendered = f"{digits[:-places]}.{digits[-places:]}"
    else:
        rendered = digits
    return ("-" if value.numerator < 0 else "") + rendered


def to_json_number(value: Fraction, numeric_kind: str) -> Any:
    """Return a JSON-native number preserving the reported numeric kind.

    Decimal-kind values always serialize as floats (so ``10.0`` keeps a
    decimal type at the JSON boundary); exact scale is carried separately
    in ``value_exact``.
    """
    if numeric_kind == "integer":
        return int(value) if value.denominator == 1 else float(value)
    if numeric_kind == "decimal":
        return float(value)
    if value.denominator == 1:
        return int(value.numerator)
    return float(value)


def grid_points(step: Fraction, lower: Fraction, upper: Fraction) -> list[Fraction]:
    """Enumerate grid points ``k * step`` inside the closed interval."""
    if step <= 0:
        return []
    k_start = math.ceil(lower / step)
    k_end = math.floor(upper / step)
    return [k * step for k in range(k_start, k_end + 1)]
