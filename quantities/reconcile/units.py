"""Exact, rational unit handling for volume quantities.

Floating-point conversion factors supplied by :mod:`quantities` are
rationalised through their shortest exact decimal representation, so all
downstream arithmetic can be performed with :class:`fractions.Fraction`.
Volumes are normalised to cubic metres (the SI base volume unit) as the
common dimension.
"""

from dataclasses import dataclass
from fractions import Fraction

from .. import Quantity

_VOLUME_DIMENSIONALITY = Quantity(1, "m**3").simplified.dimensionality


class UnitError(Exception):
    """Raised when a value cannot be used as a volume."""


class UnknownUnitError(UnitError):
    """Raised when a unit name is not recognised by the registry."""


@dataclass(frozen=True)
class ExactVolume:
    """A volume stored exactly in both its own unit and cubic metres."""

    magnitude: Fraction
    unit: object
    base: Fraction

    @property
    def units(self):
        return self.unit

    @property
    def name(self):
        return Quantity(1, self.unit).dimensionality.string

    def in_unit(self, unit):
        """Return the exact magnitude expressed in ``unit``."""
        factor, _ = _unit_factor(unit)
        return self.base / factor

    def rescale(self, unit):
        factor, target = _unit_factor(unit)
        return ExactVolume(self.base / factor, target, self.base)


def volume_quantity(value, unit=None):
    """Coerce ``value`` into an :class:`ExactVolume`.

    ``value`` may be a number, a :class:`quantities.Quantity` or an
    existing :class:`ExactVolume`.  A bare number requires ``unit``.
    Unknown units raise :class:`UnknownUnitError`; values that are not
    volumes raise :class:`UnitError`.
    """
    if isinstance(value, ExactVolume):
        if unit is None:
            return value
        return value.rescale(unit)

    if isinstance(value, Quantity):
        return _from_quantity(value, unit)

    if unit is None:
        raise UnitError("a unit is required for values without units")

    factor, target = _unit_factor(unit)
    magnitude = _as_fraction(value)
    return ExactVolume(magnitude, target, magnitude * factor)


def same_volume_dimension(unit):
    """Whether ``unit`` denotes a volume dimensionality."""
    try:
        probe = Quantity(1, unit)
    except (LookupError, TypeError, ValueError):
        return False
    return probe.simplified.dimensionality == _VOLUME_DIMENSIONALITY


def unit_name(unit):
    """Stable parseable name (e.g. ``'L'``) for any unit specification."""
    return Quantity(1, unit).dimensionality.string


def _from_quantity(quantity, override_unit):
    base_factor, _ = _unit_factor(quantity.units)
    magnitude = _as_fraction(quantity.magnitude)
    base = magnitude * base_factor
    if override_unit is None:
        return ExactVolume(magnitude, quantity.units, base)
    target_factor, target = _unit_factor(override_unit)
    return ExactVolume(base / target_factor, target, base)


def _unit_factor(unit):
    """Return ``(factor to m**3, canonical unit object)``."""
    try:
        probe = Quantity(1, unit)
    except LookupError as exc:
        raise UnknownUnitError(f"unknown unit: {unit!r}") from exc
    except (TypeError, ValueError) as exc:
        raise UnitError(f"invalid unit: {unit!r}") from exc

    simplified = probe.simplified
    if simplified.dimensionality != _VOLUME_DIMENSIONALITY:
        raise UnitError(
            f"incompatible dimensionality {probe.dimensionality!r}, "
            "a volume is required"
        )
    # Registry factors are exact decimals (e.g. inch = 0.0254 m); snapping
    # to 12 significant digits recovers them instead of binary float noise.
    factor = Fraction(format(float(simplified.magnitude), ".12g"))
    return factor, probe.units


def _as_fraction(value):
    if isinstance(value, Fraction):
        return value
    try:
        scalar = value.item()
    except AttributeError:
        scalar = value
    if isinstance(scalar, Fraction):
        return scalar
    if isinstance(scalar, int):
        return Fraction(scalar)
    return Fraction(repr(float(scalar)))
