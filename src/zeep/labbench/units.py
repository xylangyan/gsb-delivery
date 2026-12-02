"""Exact unit handling and decimal formatting for lab-bench quantities."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional

from zeep.labbench.models import ExportError, contract_error

__all__ = [
    "UnitError",
    "convert",
    "dimension",
    "format_decimal",
    "is_known",
    "normalize_unit",
    "parse_decimal",
    "quantity_to",
    "unit_or_error",
]


class UnitError(ValueError):
    """A unit is missing or incompatible for the requested conversion."""


@dataclass(frozen=True)
class _UnitDefinition:
    dimension: str
    factor: Decimal


_DEFINITIONS = {
    # Mass, base unit gram.
    "ng": ("mass", "0.000000001"),
    "ug": ("mass", "0.000001"),
    "mg": ("mass", "0.001"),
    "g": ("mass", "1"),
    "kg": ("mass", "1000"),
    "t": ("mass", "1000000"),
    # Volume, base unit litre.
    "ul": ("volume", "0.000001"),
    "ml": ("volume", "0.001"),
    "cl": ("volume", "0.01"),
    "dl": ("volume", "0.1"),
    "l": ("volume", "1"),
}

_UNITS = {
    symbol: _UnitDefinition(dimension, Decimal(factor))
    for symbol, (dimension, factor) in _DEFINITIONS.items()
}

_ALIASES = {
    "mcg": "ug",
    "μg": "ug",
    "µg": "ug",
    "microgram": "ug",
    "micrograms": "ug",
    "milligram": "mg",
    "milligrams": "mg",
    "gram": "g",
    "grams": "g",
    "kilogram": "kg",
    "kilograms": "kg",
    "tonne": "t",
    "tonnes": "t",
    "microlitre": "ul",
    "microliter": "ul",
    "millilitre": "ml",
    "milliliter": "ml",
    "centilitre": "cl",
    "centiliter": "cl",
    "decilitre": "dl",
    "deciliter": "dl",
    "litre": "l",
    "liter": "l",
}


def normalize_unit(unit: Optional[str]) -> Optional[str]:
    """Return the canonical spelling of a unit, without changing its scale."""
    if unit is None:
        return None
    token = unit.strip()
    if not token:
        return None
    lower = token.lower()
    if lower in _ALIASES:
        return _ALIASES[lower]
    if lower in _UNITS:
        return lower
    return lower


def is_known(unit: Optional[str]) -> bool:
    return normalize_unit(unit) in _UNITS


def dimension(unit: Optional[str]) -> Optional[str]:
    definition = _UNITS.get(normalize_unit(unit))
    return definition.dimension if definition else None


def convert(
    amount: Optional[Decimal],
    from_unit: Optional[str],
    to_unit: Optional[str],
    *,
    context: str = "quantity",
) -> Optional[Decimal]:
    """Convert exactly, raising when the units are missing/incompatible."""
    if amount is None:
        return None
    if from_unit is None or to_unit is None:
        raise UnitError("%s: both source and target units are required" % context)

    source = normalize_unit(from_unit)
    target = normalize_unit(to_unit)
    if source == target:
        return amount

    source_def = _UNITS.get(source)
    target_def = _UNITS.get(target)
    if source_def is None:
        raise UnitError("%s: unknown source unit %r" % (context, from_unit))
    if target_def is None:
        raise UnitError("%s: unknown target unit %r" % (context, to_unit))
    if source_def.dimension != target_def.dimension:
        raise UnitError(
            "%s: cannot convert %s (%s) to %s (%s)"
            % (
                context,
                from_unit,
                source_def.dimension,
                to_unit,
                target_def.dimension,
            )
        )
    return amount * source_def.factor / target_def.factor


def quantity_to(
    amount: Optional[Decimal],
    from_unit: Optional[str],
    to_unit: Optional[str],
    *,
    context: str = "quantity",
) -> Optional[Decimal]:
    try:
        return convert(amount, from_unit, to_unit, context=context)
    except UnitError as exc:
        raise ExportError(str(exc)) from exc


def unit_or_error(unit: Optional[str], *, context: str) -> str:
    normalized = normalize_unit(unit)
    if normalized is None:
        raise ExportError("%s: a provable unit is required" % context)
    return normalized


def parse_decimal(value: Optional[str], *, context: str = "value") -> Optional[Decimal]:
    if value is None:
        return None
    token = value.strip()
    if not token:
        return None
    try:
        return Decimal(token)
    except InvalidOperation as exc:
        raise contract_error("%s: invalid decimal %r" % (context, value)) from exc


def format_decimal(value: Decimal) -> str:
    """Render a decimal without exponent notation or a forced trailing point."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
