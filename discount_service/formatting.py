"""Render stored numbers the way the workbook displays them."""

import re

BUILTIN_FORMATS = {
    0: "General",
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    14: "mm-dd-yy",
}

_PERCENT_RE = re.compile(r"^(#+|0+)(?:\.(0+))?%$")


def render_display(value, number_format):
    """Best-effort display string for a stored value under a number format."""
    if value is None:
        return None
    fmt = (number_format or "General").strip()
    percent = _PERCENT_RE.match(fmt)
    if percent and isinstance(value, (int, float)):
        decimals = len(percent.group(2) or "")
        text = "%.*f%%" % (decimals, value * 100)
        return text
    if fmt in ("General", ""):
        return _general(value)
    if isinstance(value, (int, float)):
        plain = re.match(r"^0(?:\.(0+))?$", fmt)
        if plain:
            decimals = len(plain.group(1) or "")
            return "%.*f" % (decimals, value)
    return _general(value)


def _general(value):
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)
