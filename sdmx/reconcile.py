"""Reconcile statistical releases across classification revisions.

This module is optional: reading, writing, and converting SDMX messages is unchanged,
and no reconciliation is performed unless this module is used explicitly.

The module supports the common editorial workflow in which:

- an **old release** publishes an indicator (for instance, an accident incidence rate)
  rounded to a fixed number of decimal places, and only for a coarser classification;
- a **new release** publishes a finer classification, sometimes with several
  overlapping views (for example region-by-industry and industry-by-region);
- a published :class:`.v21.ItemSchemeMap` (or :class:`.v30.ItemSchemeMap`) gives the
  correspondence between old and new codes.

Reconciliation is performed with exact rational arithmetic.  Published percentages
are turned into :class:`Interval` objects using the number of decimal places that were
actually published; counts are kept as :class:`fractions.Fraction` values.  A result
is only labelled *recomputable* when its numerator and denominator are uniquely
determined on a common coverage.  Otherwise the result reports a finite
:class:`Range`, or is explicitly missing.

The central classes are:

- :class:`PublishedRate` — a published, rounded value and its rounding interval.
- :class:`Observation` — one published value together with its SDMX observation
  status.  Missing markers are never converted to zero.
- :class:`Cell` — coordinates of an observation (any number of dimensions).
- :class:`CountLedger` — the collection of trustworthy count statements from one or
  more tables.  Totals may cover several cells (a subtotal), a single cell, or a
  superset from which a known independent total must be subtracted.
- :class:`Reconciler` — compares an old release with a new :class:`CountLedger`,
  expands old codes through a classification map, and produces a
  :class:`Report`.

A :meth:`Report.joint_check` method tests whether two or more published indicators,
each individually possible, can hold simultaneously under the same count ledger.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction
from itertools import combinations
from typing import Any

log = logging.getLogger(__name__)

__all__ = [
    "Cell",
    "ClassificationMap",
    "Conflict",
    "CountLedger",
    "Interval",
    "JointCheck",
    "Observation",
    "ObservationState",
    "PublishedIndicator",
    "PublishedRate",
    "Range",
    "Reconciler",
    "Report",
    "Rounding",
    "Status",
    "aggregate",
    "rounding_interval",
    "structure_map",
    "table_from_sdmx",
]


# ---------------------------------------------------------------------------
# Exact intervals and rounding


class Rounding(str, Enum):
    """Rounding rules used to turn a published value into an interval."""

    #: Round halves away from zero (the usual “四舍五入”).
    HALF_UP = "half_up"
    #: Round halves to the nearest even digit.
    HALF_EVEN = "half_even"
    #: Round towards zero.
    DOWN = "down"
    #: Round away from zero.
    UP = "up"


def _round(value: Fraction, decimals: int, rounding: Rounding) -> Fraction:
    """Round `value` to `decimals` decimal places, exactly."""
    q = Fraction(10) ** decimals
    scaled = value * q
    n, d = scaled.numerator, scaled.denominator
    floor = n // d
    rem = scaled - floor  # 0 <= rem < 1

    if rem == 0:
        return value

    if rounding is Rounding.DOWN:
        result = floor if value >= 0 else floor + 1
    elif rounding is Rounding.UP:
        result = floor + 1 if value >= 0 else floor
    elif rounding is Rounding.HALF_UP:
        if value >= 0:
            result = floor + (1 if rem >= Fraction(1, 2) else 0)
        else:
            result = floor + (0 if rem > Fraction(1, 2) else 1)
    elif rounding is Rounding.HALF_EVEN:
        if rem > Fraction(1, 2):
            result = floor + 1
        elif rem < Fraction(1, 2):
            result = floor
        else:
            result = floor if floor % 2 == 0 else floor + 1
    else:  # pragma: no cover - defensive
        raise ValueError(f"Unknown rounding rule {rounding!r}")

    return Fraction(result, 1) / q


@dataclass(frozen=True, order=True)
class Interval:
    """A closed, half-open, or open interval of exact rational values.

    Defaults follow the usual result of rounding to a fixed number of decimal
    places: the lower endpoint belongs to the interval, the upper does not.
    """

    lower: Fraction
    upper: Fraction
    lower_inclusive: bool = True
    upper_inclusive: bool = False

    def __post_init__(self) -> None:
        if self.lower > self.upper:
            raise ValueError(f"lower={self.lower} > upper={self.upper}")
        if self.lower == self.upper and not (
            self.lower_inclusive and self.upper_inclusive
        ):
            raise ValueError("empty interval")

    @classmethod
    def from_rounded(
        cls,
        value: Fraction | int | float | str,
        decimals: int = 1,
        rounding: Rounding | str = Rounding.HALF_UP,
    ) -> "Interval":
        """Return the set of unrounded values that round to `value`.

        Parameters
        ----------
        value:
            The published value.  It must already be expressed at `decimals`
            decimal places; otherwise the interval is not a rounding interval.
        decimals:
            Number of decimal places actually published.  For example, a rate
            published as ``2.4`` has ``decimals=1``.
        rounding:
            Rounding rule.  The default is half-up, matching “四舍五入”.
        """
        value = _as_fraction(value)
        if isinstance(rounding, str):
            rounding = Rounding(rounding)
        verify = _round(value, decimals, rounding)
        if verify != value:
            raise ValueError(
                f"{value} is not a value rounded to {decimals} decimal places "
                f"under {rounding.value} rounding"
            )

        half = Fraction(1, 2) / Fraction(10) ** decimals
        lower, upper = value - half, value + half
        if rounding is Rounding.HALF_UP:
            # A tie is rounded away from zero: the outer endpoint is excluded on
            # either side, and the inner endpoint included.
            lower_inclusive = value >= 0
            upper_inclusive = value < 0
            return cls(lower, upper, lower_inclusive, upper_inclusive)
        return cls(
            lower,
            upper,
            lower_inclusive=_round(lower, decimals, rounding) == value,
            upper_inclusive=_round(upper, decimals, rounding) == value,
        )

    def __contains__(self, value: object) -> bool:
        try:
            value = _as_fraction(value)
        except (TypeError, ValueError):
            return False

        lower_ok = value >= self.lower if self.lower_inclusive else value > self.lower
        upper_ok = value <= self.upper if self.upper_inclusive else value < self.upper
        return lower_ok and upper_ok

    @property
    def is_point(self) -> bool:
        return self.lower == self.upper

    def intersection(self, other: "Interval") -> "Interval | None":
        """Return the intersection, or :any:`None` if the intervals are disjoint."""
        if self.lower < other.lower:
            lower, lower_inc = other.lower, other.lower_inclusive
        elif self.lower > other.lower:
            lower, lower_inc = self.lower, self.lower_inclusive
        else:
            lower, lower_inc = self.lower, self.lower_inclusive and other.lower_inclusive

        if self.upper < other.upper:
            upper, upper_inc = self.upper, self.upper_inclusive
        elif self.upper > other.upper:
            upper, upper_inc = other.upper, other.upper_inclusive
        else:
            upper, upper_inc = self.upper, self.upper_inclusive and other.upper_inclusive

        if lower > upper:
            return None
        if lower == upper and not (lower_inc and upper_inc):
            return None
        return Interval(lower, upper, lower_inc, upper_inc)

    def __str__(self) -> str:
        left = "[" if self.lower_inclusive else "("
        right = "]" if self.upper_inclusive else ")"
        return f"{left}{_fmt(self.lower)}, {_fmt(self.upper)}{right}"


@dataclass(frozen=True)
class Range:
    """A finite range of possible values, kept distinct from a point value."""

    lower: Fraction | None
    upper: Fraction | None
    lower_inclusive: bool = True
    upper_inclusive: bool = True
    #: If :any:`True`, at least one endpoint is not tight (only a known bound).
    approximate: bool = False

    def __post_init__(self) -> None:
        if self.lower is not None and self.upper is not None:
            if self.lower > self.upper:
                raise ValueError(f"lower={self.lower} > upper={self.upper}")
            if self.lower == self.upper and not (
                self.lower_inclusive and self.upper_inclusive
            ):
                raise ValueError("empty range")

    @classmethod
    def point(cls, value: Fraction | int | float | str) -> "Range":
        value = _as_fraction(value)
        return cls(value, value)

    @property
    def is_point(self) -> bool:
        return self.lower is not None and self.lower == self.upper

    @property
    def is_unknown(self) -> bool:
        return self.lower is None and self.upper is None

    def __contains__(self, value: object) -> bool:
        value = _as_fraction(value)
        if self.lower is not None:
            if value < self.lower or (value == self.lower and not self.lower_inclusive):
                return False
        if self.upper is not None:
            if value > self.upper or (value == self.upper and not self.upper_inclusive):
                return False
        return True

    def __str__(self) -> str:
        if self.is_unknown:
            return "(unknown)"
        left = "[" if self.lower_inclusive else "("
        right = "]" if self.upper_inclusive else ")"
        return f"{left}{_fmt(self.lower)}, {_fmt(self.upper)}{right}"


def rounding_interval(
    value: Fraction | int | float | str,
    decimals: int = 1,
    rounding: Rounding | str = Rounding.HALF_UP,
) -> Interval:
    """Return the interval of values that round to `value`.

    This is a convenience wrapper for :meth:`Interval.from_rounded`; for example::

        >>> print(rounding_interval("2.4", decimals=1))
        [2.35, 2.45)
    """
    return Interval.from_rounded(value, decimals, rounding)


def _as_fraction(value: Any) -> Fraction:
    """Convert a finite number to an exact :class:`~fractions.Fraction`."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise TypeError("booleans are not numeric observations")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        try:
            return Fraction(value.strip())
        except (ValueError, ZeroDivisionError):
            raise ValueError(f"not an exact decimal: {value!r}")
    if value is None:
        raise TypeError("None is not a number")
    try:
        return Fraction(value)
    except (TypeError, ValueError, ZeroDivisionError):
        raise TypeError(f"cannot interpret {value!r} as a number")


def _fmt(value: Fraction | None) -> str:
    if value is None:
        return "—"
    value = _as_fraction(value)
    if value.denominator == 1:
        return str(value.numerator)
    # Prefer a terminating decimal when it is short; otherwise give a ratio.
    sign = "-" if value < 0 else ""
    value = abs(value)
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator == 1:
        places = max(twos, fives)
        scaled = value.numerator * 10**places // value.denominator
        text = str(scaled).rjust(places + 1, "0")
        text = (text[:-places] + "." + text[-places:]) if places else text
        return sign + text
    return f"{sign}{value.numerator}/{value.denominator}"


@dataclass(frozen=True)
class PublishedRate:
    """A rate published at a limited number of decimal places.

    The rate is stored in percentage points when `percent` is :any:`True`
    (the default): a published ``2.4%`` is ``value=Fraction(12, 5)``.
    """

    value: Fraction
    decimals: int = 1
    rounding: Rounding = Rounding.HALF_UP
    percent: bool = True
    #: Optional label of where the decimal precision is documented.
    precision_source: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _as_fraction(self.value))
        if isinstance(self.rounding, str):
            object.__setattr__(self, "rounding", Rounding(self.rounding))
        if self.decimals < 0:
            raise ValueError("decimals must be nonnegative")
        Interval.from_rounded(self.value, self.decimals, self.rounding)

    @property
    def interval(self) -> Interval:
        """The interval of unrounded rates that rounds to :attr:`value`."""
        return Interval.from_rounded(self.value, self.decimals, self.rounding)

    @property
    def fraction_interval(self) -> Interval:
        """The rounding interval expressed as a fraction of 1, i.e. ``N/D``.

        Incidence rates cannot be negative, so the lower endpoint is clamped at 0.
        This keeps a published ``0.0`` a *confirmed zero* in comparable coverage
        rather than an empty or negative interval.
        """
        iv = self.interval
        if not self.percent:
            return iv
        lower = max(Fraction(0), iv.lower / 100)
        return Interval(
            lower,
            iv.upper / 100,
            iv.lower_inclusive if lower == 0 else iv.lower_inclusive,
            iv.upper_inclusive,
        )

    def rate(self) -> Fraction:
        """Return this rate as a fraction of 1 (not percentage points)."""
        return self.value / 100 if self.percent else self.value


# ---------------------------------------------------------------------------
# Observation values and missing markers


class ObservationState(str, Enum):
    """Editorial state of an observation."""

    VALUE = "value"
    ZERO = "zero"
    MISSING = "missing"
    UNKNOWN = "unknown"


#: SDMX OBS_STATUS codes that denote a missing/not-available observation rather than
#: a numeric value.  Callers may pass a different set to :class:`Observation`.
DEFAULT_MISSING_STATUS = frozenset({"M", "N", "L", "W", "Z"})


@dataclass(frozen=True)
class Observation:
    """One published observation, including its missing/zero distinction.

    A status in `missing_status` always makes the observation missing, even if a
    numeric placeholder (including zero) is present.  A numeric zero *without* such a
    status is a confirmed zero and remains in comparable coverage.
    """

    value: Fraction | None
    status: str | None = None
    missing_status: frozenset[str] = DEFAULT_MISSING_STATUS

    def __post_init__(self) -> None:
        if self.value is not None:
            object.__setattr__(self, "value", _as_fraction(self.value))
        if not isinstance(self.missing_status, frozenset):
            object.__setattr__(self, "missing_status", frozenset(self.missing_status))

    @property
    def is_missing(self) -> bool:
        """Return :any:`True` if this observation carries a missing marker."""
        if self.value is None:
            return True
        return self.status is not None and str(self.status).upper() in self.missing_status

    @property
    def state(self) -> ObservationState:
        if self.is_missing:
            return ObservationState.MISSING
        assert self.value is not None
        return ObservationState.ZERO if self.value == 0 else ObservationState.VALUE

    @property
    def is_confirmed_zero(self) -> bool:
        return self.state is ObservationState.ZERO

    @property
    def is_comparable(self) -> bool:
        """Return :any:`True` unless the observation is missing."""
        return not self.is_missing

    @classmethod
    def missing(cls, status: str = "M") -> "Observation":
        return cls(None, status)

    @classmethod
    def zero(cls, status: str | None = None) -> "Observation":
        return cls(Fraction(0), status)


def _obs_status(obs: Any) -> str | None:
    """Return the OBS_STATUS of an :mod:`sdmx` observation, if any."""
    try:
        value = obs.attrib["OBS_STATUS"]
    except (AttributeError, KeyError):
        return None
    value = getattr(value, "value", value)
    value = getattr(value, "id", value)
    return str(value)


def _obs_value(obs: Any) -> Fraction | None:
    value = getattr(obs, "value", None)
    if value is None:
        return None
    value = getattr(value, "value", value)
    return _as_fraction(value)


# ---------------------------------------------------------------------------
# Dimensions and classification maps


@dataclass(frozen=True, order=True)
class Cell:
    """Coordinates of an observation, as a sorted tuple of dimension values.

    Examples
    -------------
    >>> Cell(region="R1", industry="A1")
    Cell(dims=(('industry', 'A1'), ('region', 'R1')))
    """

    dims: tuple[tuple[str, str], ...]

    def __init__(
        self,
        dims: Iterable[tuple[str, str]] | Mapping[str, str] = (),
        **kwargs: str,
    ) -> None:
        if dims and kwargs:
            raise ValueError("give either dims or keyword dimensions, not both")
        if isinstance(dims, Mapping):
            dims = dims.items()
        values = tuple(sorted(kwargs.items() if kwargs else dims))
        if len({k for k, _ in values}) != len(values):
            raise ValueError(f"duplicate dimension names in {values!r}")
        object.__setattr__(self, "dims", values)

    def __getitem__(self, dim: str) -> str:
        for k, v in self.dims:
            if k == dim:
                return v
        raise KeyError(dim)

    def get(self, dim: str, default: Any = None) -> Any:
        try:
            return self[dim]
        except KeyError:
            return default

    @property
    def industry(self) -> str | None:
        return self.get("industry")

    @property
    def region(self) -> str | None:
        return self.get("region")

    @property
    def period(self) -> str | None:
        return self.get("period")

    def project(self, *dims: str) -> "Cell":
        return Cell((k, v) for k, v in self.dims if k in dims)

    def replace(self, **kwargs: str) -> "Cell":
        values = dict(self.dims)
        values.update(kwargs)
        return Cell(values.items())


def aggregate(name: str, **fixed: str) -> Cell:
    """Return a cell that aggregates over `name`, with other dims fixed.

    Example
    -------
    >>> aggregate("industry", region="R1")
    Cell(dims=(('industry', '*'), ('region', 'R1')))
    """
    return Cell({**fixed, name: "*"})


class ClassificationMap:
    """A many-to-many correspondence between old and new classification codes.

    The class wraps an SDMX :class:`ItemSchemeMap <.v21.ItemSchemeMap>` (usually a
    :class:`CodelistMap <.v21.CodelistMap>` from a :class:`StructureSet`) but can
    also be constructed from an explicit mapping.  Codes absent from the
    correspondence are treated as unchanged, which matches the usual SDMX convention
    that an item scheme map lists only changed items.
    """

    def __init__(
        self,
        mapping: Mapping[str, Iterable[str]] | None = None,
        *,
        source: Any = None,
        target: Any = None,
        name: str = "",
        identity: bool = True,
    ) -> None:
        self.source = source
        self.target = target
        self.name = name
        self.identity = identity
        self._forward: dict[str, tuple[str, ...]] = {}
        self._reverse: dict[str, tuple[str, ...]] = {}

        if mapping:
            for old, new in mapping.items():
                # An empty value is an explicit "no successor" statement; it is
                # kept (and yields an empty target tuple), unlike an absent key,
                # which follows the identity default.
                self._forward[old] = tuple(sorted(set(new)))
        self._rebuild_reverse()

    def _rebuild_reverse(self) -> None:
        reverse: dict[str, list[str]] = defaultdict(list)
        for old, new in self._forward.items():
            for code in new:
                reverse[code].append(old)
        self._reverse = {k: tuple(sorted(v)) for k, v in reverse.items()}

    @classmethod
    def from_item_scheme_map(
        cls, item_scheme_map: Any, *, identity: bool = True
    ) -> "ClassificationMap":
        """Build a map from an SDMX 2.1 or 3.0 :class:`ItemSchemeMap`."""
        result = cls(
            source=getattr(item_scheme_map, "source", None),
            target=getattr(item_scheme_map, "target", None),
            name=str(getattr(item_scheme_map, "id", "") or ""),
            identity=identity,
        )
        for association in getattr(item_scheme_map, "item_association", ()):
            source = getattr(association, "source", None)
            target = getattr(association, "target", None)
            source_id = _item_id(source)
            target_id = _item_id(target)
            if source_id is None or target_id is None:
                continue
            result._forward.setdefault(source_id, tuple())
            result._forward[source_id] += (target_id,)
        for old, new in result._forward.items():
            result._forward[old] = tuple(sorted(set(new))) or (old,)
        result._rebuild_reverse()
        return result

    @classmethod
    def from_structure_set(
        cls, structure_set: Any, map_id: str | None = None
    ) -> "ClassificationMap":
        """Build a map from the first (or `map_id`) :class:`ItemSchemeMap` in a set."""
        candidates = list(getattr(structure_set, "item_scheme_map", ()))
        if map_id is not None:
            candidates = [
                m for m in candidates if str(getattr(m, "id", "")) == map_id
            ]
        if not candidates:
            raise KeyError(f"no ItemSchemeMap {map_id!r} in {structure_set!r}")
        if len(candidates) > 1 and map_id is None:
            raise ValueError(
                f"{structure_set!r} has {len(candidates)} maps; give map_id=…"
            )
        return cls.from_item_scheme_map(candidates[0])

    def targets(self, code: str) -> tuple[str, ...]:
        """Return the new codes corresponding to old `code`.

        An absent code maps to itself when `identity` is :any:`True`; an explicitly
        mapped code with no successor maps to nothing.
        """
        if code in self._forward:
            return self._forward[code]
        return (code,) if self.identity else ()

    def sources(self, code: str) -> tuple[str, ...]:
        """Return the old codes that contain new `code`."""
        if code in self._reverse:
            return self._reverse[code]
        return (code,) if self.identity else ()

    def expand(self, codes: Iterable[str]) -> tuple[str, ...]:
        """Expand several old codes, dropping duplicates."""
        result: set[str] = set()
        for code in codes:
            result.update(self.targets(code))
        return tuple(sorted(result))

    def inverted(self) -> "ClassificationMap":
        """Return a map from new codes back to old codes."""
        reverse = {
            new: list(old for old, targets in self._forward.items() if new in targets)
            for new in self._reverse
        }
        return ClassificationMap(
            reverse, source=self.target, target=self.source, name=f"inverse({self.name})"
        )

    def __contains__(self, code: object) -> bool:
        return code in self._forward

    def __repr__(self) -> str:
        return f"<ClassificationMap {self.name!r}: {len(self._forward)} mappings>"


def _item_id(item: Any) -> str | None:
    if item is None:
        return None
    return str(getattr(item, "id", item))


# ---------------------------------------------------------------------------
# Counts, statements, and the ledger


@dataclass(frozen=True)
class CountStatement:
    """A trustworthy statement that a measure totals `amount` over `cells`.

    `cells` is a *coverage*: the amount is the sum over all cells in the set.  A
    single cell gives a complete count; several cells give a subtotal; a set of
    cells together with a negative `amount` can encode a difference, but normally
    differences are derived automatically from two positive statements.
    """

    measure: str
    amount: Fraction
    cells: frozenset[Cell]
    source: str = ""
    #: Table or release from which this figure was taken, for audit.
    table: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", _as_fraction(self.amount))
        if self.measure not in ("numerator", "denominator"):
            raise ValueError(f"unknown measure {self.measure!r}")
        if not self.cells:
            raise ValueError("a count statement must cover at least one cell")


@dataclass(frozen=True)
class ExactValue:
    """A count that is uniquely determined by the ledger."""

    value: Fraction
    #: Identifiers of the statements used in the derivation.
    sources: tuple[str, ...] = ()

    @property
    def is_exact(self) -> bool:
        return True


class CountLedger:
    """Trustworthy count statements collected from one or more tables.

    The ledger does not assume that every cell appears in every table.  It only
    records what each table actually says.  Coverage values that are not implied by
    the statements are *not* guessed; they are reported as ranges or as missing by
    :class:`Reconciler`.

    Parameters
    ----------
    statements:
        Initial statements.  More may be added with :meth:`add` or :meth:`add_table`.
    """

    def __init__(self, statements: Iterable[CountStatement] = ()) -> None:
        self.statements: list[CountStatement] = []
        for s in statements:
            self.add(s)

    # -- Construction -----------------------------------------------------

    def add(
        self,
        measure: str,
        amount: Fraction | int | float | str,
        cells: Iterable[Cell] | Cell,
        *,
        source: str = "",
        table: str = "",
    ) -> CountStatement:
        """Add one statement and return it."""
        if isinstance(cells, Cell):
            cells = [cells]
        statement = CountStatement(
            measure=measure,
            amount=_as_fraction(amount),
            cells=frozenset(cells),
            source=source,
            table=table,
        )
        self.statements.append(statement)
        return statement

    def add_table(
        self,
        table: str,
        values: Mapping[Cell, Mapping[str, Any]],
        *,
        source: str = "",
    ) -> None:
        """Add a whole table of per-cell values.

        `values` maps each cell to a mapping with keys ``"numerator"``,
        ``"denominator"``, and optionally ``"status"``.  A cell whose statement is
        missing is simply absent; a cell with a missing-report status is added as no
        statement at all (not as a zero).
        """
        for cell, data in values.items():
            status = data.get("status", None)
            if Observation(data.get("numerator"), status).is_missing:
                continue
            if data.get("numerator") is not None:
                self.add(
                    "numerator", data["numerator"], cell, source=source, table=table
                )
            if data.get("denominator") is not None:
                self.add(
                    "denominator", data["denominator"], cell, source=source, table=table
                )

    # -- Query ------------------------------------------------------------

    @property
    def cells(self) -> frozenset[Cell]:
        """All cells mentioned by any statement."""
        return frozenset().union(*(s.cells for s in self.statements)) if self.statements else frozenset()

    def _rows(
        self, measure: str, universe: Sequence[Cell]
    ) -> list[tuple[dict[int, Fraction], Fraction, str]]:
        """Return normalized rows ``(coeffs, rhs, source)`` for `measure`."""
        index = {cell: i for i, cell in enumerate(universe)}
        rows = []
        for s in self.statements:
            if s.measure != measure:
                continue
            coeffs = {index[c]: Fraction(1) for c in s.cells if c in index}
            if len(coeffs) != len(s.cells):
                # A statement mentions a cell outside the universe; the caller is
                # responsible for using the ledger's own universe.
                missing = s.cells.difference(universe)
                raise KeyError(f"cells not in universe: {sorted(missing)}")
            rows.append((coeffs, s.amount, s.source or s.table or "<statement>"))
        return rows

    def exact(self, measure: str, coverage: Iterable[Cell]) -> ExactValue | None:
        """Return the exact value of `measure` over `coverage`, if implied.

        The value is implied when the indicator vector of `coverage` is a linear
        combination of the ledger's statement rows.  This covers simple totals,
        subtotals, and differences (for example, a regional total minus one fully
        known industry).
        """
        universe = sorted(self.cells)
        try:
            rows = self._rows(measure, universe)
        except KeyError:
            return None
        if not rows:
            return None

        n = len(universe)
        index = {cell: i for i, cell in enumerate(universe)}
        target = [Fraction(0)] * n
        for cell in coverage:
            try:
                target[index[cell]] += 1
            except KeyError:
                return None  # A cell the ledger says nothing about.

        # Solve Aᵀ λ = target, where A has one row per statement.
        # Augmented matrix: rows are (statement coefficients; rhs).
        lam = _solve_transpose([(c, rhs) for c, rhs, _ in rows], target)
        if lam is None:
            return None

        value = sum(l * rhs for l, (_, rhs, _) in zip(lam, rows))
        used = tuple(src for l, (_, _, src) in zip(lam, rows) if l != 0)
        return ExactValue(value, used)

    def range(self, measure: str, coverage: Iterable[Cell]) -> Range:
        """Return bounds for `measure` over `coverage`, given only the ledger.

        Returns a point :class:`Range` if exact; otherwise a :class:`Range` with
        the tight nonnegativity bounds implied by the statements.  This is a
        *structural* range only; rate-derived bounds are added by
        :class:`Reconciler`.
        """
        exact = self.exact(measure, coverage)
        if exact is not None:
            return Range.point(exact.value)

        cells = sorted(coverage)
        if not cells or not set(cells).issubset(self.cells):
            return Range(None, None, approximate=True)

        var = {cell: i for i, cell in enumerate(sorted(self.cells))}
        statements = [s for s in self.statements if s.measure == measure]
        if not statements:
            return Range(None, None, approximate=True)

        constraints = [
            _Constraint(
                {var[c]: Fraction(1) for c in s.cells}, "=", s.amount
            )
            for s in statements
        ]
        objective = [Fraction(0)] * len(var)
        for c in cells:
            objective[var[c]] = Fraction(1)

        lo = _lp(len(var), constraints, objective, maximize=False)
        hi = _lp(len(var), constraints, objective, maximize=True)
        return Range(
            lo[1] if lo[0] == "optimal" else None,
            hi[1] if hi[0] == "optimal" else None,
            approximate=True,
        )


def _solve_transpose(
    rows: Sequence[tuple[dict[int, Fraction], Fraction]], target: Sequence[Fraction]
) -> list[Fraction] | None:
    """Solve Aᵀ λ = target for λ, or return :any:`None` if inconsistent."""
    n_vars = len(target)
    m = len(rows)

    # Build Aᵀ (n_vars × m) augmented with target.
    a = [[Fraction(0)] * (m + 1) for _ in range(n_vars)]
    for j, (coeffs, rhs) in enumerate(rows):
        for i, c in coeffs.items():
            a[i][j] = c
        a[j][m] = Fraction(0)  # placeholder; rhs goes in the extra column below
    # Fill the right-hand side.
    for i in range(n_vars):
        a[i][m] = target[i]

    # Gaussian elimination with exact arithmetic.
    pivots: list[tuple[int, int]] = []
    row = 0
    for col in range(m):
        pivot = None
        for r in range(row, n_vars):
            if a[r][col] != 0:
                pivot = r
                break
        if pivot is None:
            continue
        a[row], a[pivot] = a[pivot], a[row]
        pv = a[row][col]
        a[row] = [v / pv for v in a[row]]
        for r in range(n_vars):
            if r != row and a[r][col] != 0:
                factor = a[r][col]
                a[r] = [v - factor * w for v, w in zip(a[r], a[row])]
        pivots.append((row, col))
        row += 1

    # Any all-zero coefficient row with nonzero RHS is an inconsistency.
    for r in range(row, n_vars):
        if all(v == 0 for v in a[r][:m]) and a[r][m] != 0:
            return None

    # Particular solution with free variables = 0.
    result = [Fraction(0)] * m
    for r, col in pivots:
        result[col] = a[r][m]
    return result


# ---------------------------------------------------------------------------
# Exact linear programming


@dataclass
class _Constraint:
    """One linear constraint ``coeffs · x (rel) rhs``."""

    coeffs: dict[int, Fraction]
    rel: str  # "<=", ">=", "="
    rhs: Fraction
    group: int = 0
    tag: str = ""


_SP: dict[str, Any] = {}


def _lp(
    n_vars: int,
    constraints: Sequence[_Constraint],
    objective: Sequence[Fraction] | None = None,
    *,
    maximize: bool = True,
    forbid: Iterable[int] = (),
) -> tuple[str, Fraction | None, list[Fraction] | None]:
    """Solve an exact LP over nonnegative variables.

    The model is::

        maximize   c · x
        subject to A x {<=,>=,=} b,  x >= 0

    Returns ``(status, value, solution)``; status is ``"optimal"``,
    ``"infeasible"``, or ``"unbounded"``.  All arithmetic is exact.
    """
    original = [_as_fraction(c) for c in (objective or [0] * n_vars)]
    sense = 1 if maximize else -1
    c = [sense * v for v in original]

    cons = [_normalize_constraint(k) for k in constraints]
    forbidden = set(forbid)

    # Each constraint gets a row: [A | slack/surplus | artificial | rhs].
    # Columns:
    #   0 .. n_vars-1     structural
    #   n_vars ..         one slack (+1) for <= ; one surplus (-1) and artificial
    #                     for >= ; one artificial for =
    n_cols = n_vars
    col_of_slack = [None] * len(cons)
    col_of_art = [None] * len(cons)
    for i, k in enumerate(cons):
        if k.rel == "<=":
            col_of_slack[i] = n_cols
            n_cols += 1
        else:
            if k.rel == ">=":
                n_cols += 1  # surplus
            col_of_art[i] = n_cols
            n_cols += 1

    rows: list[list[Fraction]] = []
    basis: list[int] = []
    artificial: list[int] = []
    for i, k in enumerate(cons):
        row = [Fraction(0)] * (n_cols + 1)
        for j, v in k.coeffs.items():
            row[j] = v
        if col_of_slack[i] is not None:
            row[col_of_slack[i]] = Fraction(1)
            basis.append(col_of_slack[i])
        else:
            if k.rel == ">=":
                row[col_of_art[i] - 1] = Fraction(-1)
            row[col_of_art[i]] = Fraction(1)
            artificial.append(col_of_art[i])
            basis.append(col_of_art[i])
        row[-1] = k.rhs
        rows.append(row)

    if not rows:
        if any(v > 0 for v in original):
            return "unbounded", None, None
        return "optimal", Fraction(0), [Fraction(0)] * n_vars

    # Phase I: maximize -Σ artificial.
    phase1 = [Fraction(0)] * n_cols
    for j in artificial:
        phase1[j] = Fraction(-1)
    status, value, tab, basis = _simplex(rows, basis, phase1, forbid=set())
    if status != "optimal" or value is None or value != 0:
        return "infeasible", None, None

    # Remove artificials from the basis where possible.
    art_set = set(artificial)
    r = 0
    while r < len(tab):
        if basis[r] in art_set:
            j = next(
                (j for j in range(n_cols)
                 if j not in art_set and j not in forbidden and tab[r][j] != 0),
                None,
            )
            if j is None:
                del tab[r]
                del basis[r]
                continue
            _pivot(tab, basis, r, j)
            basis[r] = j
        r += 1

    # Phase II.
    phase2 = c + [Fraction(0)] * (n_cols - n_vars)
    status, value, tab, basis = _simplex(
        tab, basis, phase2, forbid=art_set | forbidden
    )
    if status != "optimal":
        return status, None, None

    x = [Fraction(0)] * n_vars
    for i, j in enumerate(basis):
        if j < n_vars:
            x[j] = tab[i][-1]
    assert value is not None
    return "optimal", sense * value, x


def _normalize_constraint(c: _Constraint) -> _Constraint:
    coeffs = dict(c.coeffs)
    rel, rhs = c.rel, _as_fraction(c.rhs)
    if rhs < 0:
        coeffs = {j: -v for j, v in coeffs.items()}
        rhs = -rhs
        rel = {"<=": ">=", ">=": "<=", "=": "="}[rel]
    return _Constraint(coeffs, rel, rhs, c.group, c.tag)


def _pivot(
    tableau: list[list[Fraction]], basis: list[int], row: int, col: int
) -> None:
    pv = tableau[row][col]
    tableau[row] = [v / pv for v in tableau[row]]
    for r in range(len(tableau)):
        if r != row and tableau[r][col] != 0:
            factor = tableau[r][col]
            tableau[r] = [v - factor * w for v, w in zip(tableau[r], tableau[row])]


def _simplex(
    tableau: list[list[Fraction]],
    basis: list[int],
    cost: Sequence[Fraction],
    *,
    forbid: set[int] = frozenset(),
    phase_one: bool = False,
) -> tuple[str, Fraction | None, list[list[Fraction]], list[int]]:
    """Run simplex on a row-reduced tableau; return status, value, tableau, basis."""
    total = len(tableau[0]) - 1 if tableau else 0
    cost = list(cost) + [Fraction(0)] * (total - len(cost))

    # Reduced-cost row: c_j - c_B · column_j.
    reduced = [
        cost[j] - sum(cost[b] * tableau[r][j] for r, b in enumerate(basis))
        for j in range(total)
    ]

    max_iter = 10000
    for _ in range(max_iter):
        entering = None
        for j in range(total):  # Bland's rule: smallest eligible index
            if j in forbid:
                continue
            if reduced[j] > 0:
                entering = j
                break
        if entering is None:
            value = sum(cost[b] * tableau[r][-1] for r, b in enumerate(basis))
            return "optimal", value, tableau, basis

        leaving = None
        best_ratio = None
        for r in range(len(tableau)):
            a = tableau[r][entering]
            if a > 0:
                ratio = tableau[r][-1] / a
                if (
                    best_ratio is None
                    or ratio < best_ratio
                    or (ratio == best_ratio and basis[r] < basis[leaving])
                ):
                    best_ratio, leaving = ratio, r
        if leaving is None:
            return "unbounded", None, tableau, basis

        _pivot(tableau, basis, leaving, entering)
        basis[leaving] = entering

        # Update reduced costs (equivalent to recomputing from scratch, but keeps
        # exactness and is cheap for these small models).
        reduced = [
            cost[j] - sum(cost[b] * tableau[r][j] for r, b in enumerate(basis))
            for j in range(total)
        ]

    raise RuntimeError("simplex iteration limit exceeded")


# ---------------------------------------------------------------------------
# Published indicators


class Status(str, Enum):
    """Result status of a reconciliation block."""

    RECOMPUTABLE = "recomputable"
    RANGE = "range"
    MISSING = "missing"
    ZERO = "zero"
    INCONSISTENT = "inconsistent"
    NO_COVERAGE = "no_coverage"


@dataclass(frozen=True)
class PublishedIndicator:
    """A value published for a coverage of cells.

    `value` is expressed in percentage points by default, exactly as published.
    `decimals` is the number of decimal places *actually published*, which may be
    documented in a later release; :attr:`precision_source` records that document.
    A missing-report status makes :attr:`state` :attr:`~ObservationState.MISSING`;
    a numeric zero without such a status is a confirmed zero.

    Parameters
    ----------
    id:
        Editorial identifier; usually the old classification code plus period.
    cells:
        The new-classification cells to which the published value applies.  For an
        old industry code, this is the expansion through a :class:`ClassificationMap`.
    """

    id: str
    cells: frozenset[Cell]
    value: Fraction | None = None
    status: str | None = None
    decimals: int = 1
    rounding: Rounding = Rounding.HALF_UP
    percent: bool = True
    period: str = ""
    classification: str = ""
    source: str = ""
    table: str = ""
    document: str = ""
    precision_source: str = ""
    missing_status: frozenset[str] = DEFAULT_MISSING_STATUS
    #: :any:`True` if no published value is supplied and the rate must be derived
    #: entirely from the count ledger.
    derived_from_ledger: bool = False

    def __post_init__(self) -> None:
        if self.derived_from_ledger and (self.value is not None or self.status is not None):
            raise ValueError(
                f"{self.id}: a derived indicator cannot also carry a published value "
                "or status"
            )
        if self.value is None and self.status is None and not self.derived_from_ledger:
            # An absent value with no status is ambiguous; require an explicit
            # choice so a missing report is never silently treated as a zero.
            raise ValueError(
                f"{self.id}: give value=… for a published observation, or "
                "derived_from_ledger=True, or status=… for a missing report"
            )
        if not isinstance(self.cells, frozenset):
            object.__setattr__(
                self, "cells", frozenset(
                    c if isinstance(c, Cell) else Cell(c) for c in self.cells
                )
            )
        if self.value is not None:
            object.__setattr__(self, "value", _as_fraction(self.value))
        if isinstance(self.rounding, str):
            object.__setattr__(self, "rounding", Rounding(self.rounding))
        if not isinstance(self.missing_status, frozenset):
            object.__setattr__(self, "missing_status", frozenset(self.missing_status))

    @classmethod
    def from_observation(
        cls,
        id: str,
        cells: Iterable[Cell],
        observation: Observation,
        *,
        decimals: int = 1,
        rounding: Rounding | str = Rounding.HALF_UP,
        percent: bool = True,
        **kwargs: Any,
    ) -> "PublishedIndicator":
        """Create an indicator from a model :class:`Observation`.

        The observation's :attr:`status` is preserved; a missing marker never
        becomes a zero, even if the SDMX observation carries a numeric placeholder.
        """
        return cls(
            id=id,
            cells=frozenset(cells),
            value=None if observation.is_missing else observation.value,
            status=observation.status,
            decimals=decimals,
            rounding=rounding,
            percent=percent,
            missing_status=observation.missing_status,
            **kwargs,
        )

    @classmethod
    def from_sdmx(
        cls,
        id: str,
        cells: Iterable[Cell],
        observation: Any,
        *,
        decimals: int = 1,
        rounding: Rounding | str = Rounding.HALF_UP,
        percent: bool = True,
        **kwargs: Any,
    ) -> "PublishedIndicator":
        """Create an indicator from an :mod:`sdmx` Observation object."""
        return cls.from_observation(
            id,
            cells,
            Observation(_obs_value(observation), _obs_status(observation), kwargs.pop(
                "missing_status", DEFAULT_MISSING_STATUS
            )),
            decimals=decimals,
            rounding=rounding,
            percent=percent,
            **kwargs,
        )

    @property
    def observation(self) -> Observation:
        return Observation(self.value, self.status, self.missing_status)

    @property
    def state(self) -> ObservationState:
        if self.derived_from_ledger:
            return ObservationState.UNKNOWN
        return self.observation.state

    @property
    def rate(self) -> PublishedRate | None:
        """The published rate, or :any:`None` if missing or derived from counts."""
        if self.state is ObservationState.MISSING or self.derived_from_ledger:
            return None
        assert self.value is not None
        return PublishedRate(
            self.value,
            self.decimals,
            self.rounding,
            self.percent,
            self.precision_source or None,
        )

    @property
    def interval(self) -> Interval | None:
        return None if self.rate is None else self.rate.interval

    @property
    def fraction_interval(self) -> Interval | None:
        """Rounding interval of the rate as a fraction of 1 (the ratio ``N/D``)."""
        return None if self.rate is None else self.rate.fraction_interval

    @property
    def is_comparable(self) -> bool:
        """Missing observations are excluded; confirmed zeros remain comparable."""
        return self.state is not ObservationState.MISSING

    @classmethod
    def derived(
        cls, id: str, cells: Iterable[Cell], **kwargs: Any
    ) -> "PublishedIndicator":
        """Return an indicator whose rate is to be derived from counts only."""
        return cls(id=id, cells=frozenset(cells), derived_from_ledger=True, **kwargs)

    def replace(self, **kwargs: Any) -> "PublishedIndicator":
        """Return a copy with the given fields replaced."""
        from dataclasses import replace as _replace

        return _replace(self, **kwargs)

    def __str__(self) -> str:
        if self.derived_from_ledger:
            return f"{self.id}: derived from counts"
        if self.state is ObservationState.MISSING:
            return f"{self.id}: missing ({self.status})"
        assert self.value is not None
        suffix = "%" if self.percent else ""
        return f"{self.id}: {_fmt(self.value)}{suffix}"


# ---------------------------------------------------------------------------
# Atomic cells and the linear model


class _Lattice:
    """The atomic cell space induced by all values mentioned anywhere.

    A :class:`Cell` in this module is a *filter*: dimensions present constrain the
    value; dimensions absent (or set to ``"*"``) aggregate over all values.  Thus
    ``Cell(industry="A1")`` is the aggregate of ``(industry="A1", region="R1")``
    and ``(industry="A1", region="R2")``.  This is what allows a region-by-industry
    table and an industry-by-region table to be compared on their common coverage.
    """

    def __init__(self, cells: Iterable[Cell], max_atoms: int = 50000) -> None:
        dims: dict[str, set[str]] = defaultdict(set)
        for cell in cells:
            for k, v in cell.dims:
                if v != "*":
                    dims[k].add(v)
        self.dimensions = {k: tuple(sorted(v)) for k, v in sorted(dims.items())}

        count = 1
        for values in self.dimensions.values():
            count *= max(1, len(values))
        if count > max_atoms:  # pragma: no cover - defensive
            raise ValueError(f"atomic cell space too large ({count} > {max_atoms})")

        atoms = [Cell()]
        for dim, values in self.dimensions.items():
            atoms = [a.replace(**{dim: v}) for a in atoms for v in values]
        self.atoms = tuple(atoms)

    def _matches(self, atom: Cell, cell: Cell) -> bool:
        for k, v in cell.dims:
            if v == "*":
                continue
            if atom.get(k) != v:
                return False
        return True

    def expand(self, cell: Cell) -> tuple[Cell, ...]:
        """Return all atoms matching the filter `cell`."""
        return tuple(a for a in self.atoms if self._matches(a, cell))

    def coverage(self, cells: Iterable[Cell]) -> frozenset[Cell]:
        """Return the atoms covered by a set of filters."""
        result: set[Cell] = set()
        for c in cells:
            result.update(self.expand(c))
        return frozenset(result)


class _Model:
    """Exact linear model of numerator and denominator counts per atomic cell.

    Variables are nonnegative.  A published rate ``2.4%`` constrains ``N/D`` to
    ``[0.0235, 0.0245)``; because count variables are integers in reality but
    relaxed to rationals here, every bound is a *continuous relaxation*.  This is
    deliberate: it never excludes a realizable count pair, while any exactness
    conclusion (min == max) still holds for integer data.
    """

    def __init__(
        self,
        ledger: CountLedger,
        extra_cells: Iterable[Cell] = (),
        *,
        require_denominator: bool = True,
        periods: Iterable[str] | None = None,
    ) -> None:
        # When several periods are compared, statements are scoped by period: a
        # count from 2025 says nothing about 2026 cells.  Extra (published) cells
        # from another period are still added to the lattice.
        self.periods = set(periods or ())
        statements = list(ledger.statements)
        if self.periods:
            statements = [
                s
                for s in statements
                if all(c.get("period") in self.periods for c in s.cells)
            ]
        self.statements_source = statements
        lattice_cells = [
            c for s in self.statements_source for c in s.cells
        ] + list(extra_cells)
        self.lattice = _Lattice(lattice_cells)
        self.atoms = self.lattice.atoms
        self.index = {cell: i for i, cell in enumerate(self.atoms)}
        self.n_cells = len(self.atoms)
        self.n_vars = 2 * self.n_cells
        self.require_denominator = require_denominator

        # Equal statements for every measure.
        self.statements: list[tuple[CountStatement, frozenset[Cell]]] = []
        for s in self.statements_source:
            atoms = self.lattice.coverage(s.cells)
            if not atoms:
                continue
            # A single statement must cover each atom at most once.
            if sum(len(self.lattice.expand(c)) for c in s.cells) != len(atoms):
                raise ValueError(
                    f"overlapping cells within one CountStatement: {sorted(s.cells)}"
                )
            self.statements.append((s, atoms))

    # -- Variable helpers -------------------------------------------------

    def num(self, atom: Cell) -> int:
        return self.index[atom]

    def den(self, atom: Cell) -> int:
        return self.n_cells + self.index[atom]

    def statement_constraints(self, measure: str | None = None) -> list[_Constraint]:
        result = []
        for s, atoms in self.statements:
            if measure is not None and s.measure != measure:
                continue
            var = self.num if s.measure == "numerator" else self.den
            result.append(
                _Constraint(
                    {var(a): Fraction(1) for a in atoms},
                    "=",
                    s.amount,
                    tag=f"{s.table or s.source}:{s.measure}",
                )
            )
        return result

    def coverage_terms(
        self, measure: str, cells: Iterable[Cell]
    ) -> dict[int, Fraction]:
        var = self.num if measure == "numerator" else self.den
        atoms = self.lattice.coverage(cells)
        return {var(a): Fraction(1) for a in atoms}

    def coverage_atoms(self, cells: Iterable[Cell]) -> frozenset[Cell]:
        return self.lattice.coverage(cells)

    # -- Indicator constraints -------------------------------------------

    def indicator_constraints(
        self,
        indicator: PublishedIndicator,
        *,
        strict: bool = True,
        atoms: Iterable[Cell] | None = None,
    ) -> tuple[list[_Constraint], list[dict[int, Fraction]]]:
        """Return closed constraints and open (strict) linear forms.

        A published rate implies ``N/D ∈ interval``.  For a half-open interval
        ``[L, U)`` this gives ``N - L·D ≥ 0`` and ``U·D - N > 0``.  Open forms are
        kept separate because exact feasibility needs a positive margin.
        """
        atoms = (
            frozenset(atoms)
            if atoms is not None
            else self.coverage_atoms(indicator.cells)
        )
        if not atoms:
            raise ValueError(f"{indicator.id}: empty coverage")
        num = {self.num(a): Fraction(1) for a in atoms}
        den = {self.den(a): Fraction(1) for a in atoms}

        closed: list[_Constraint] = []
        open_forms: list[dict[int, Fraction]] = []

        # A published rate requires a positive denominator on its coverage.
        # A published rate needs a positive, finite denominator.  The tally of
        # counts is bounded by the Ledger if it says anything about them; otherwise
        # the requirement is only positivity (strict).
        has_denominator_statements = any(
            s.measure == "denominator" for s, _ in self.statements
        )
        if self.require_denominator and has_denominator_statements:
            closed.append(
                _Constraint(den, ">=", Fraction(1), tag=f"den:{indicator.id}")
            )
        elif self.require_denominator:
            open_forms.append(dict(den))

        iv = indicator.fraction_interval
        if iv is None or not strict:
            return closed, open_forms

        lower = dict(num)
        for j, v in den.items():
            lower[j] = lower.get(j, Fraction(0)) - iv.lower * v
        if iv.lower_inclusive:
            closed.append(
                _Constraint(lower, ">=", Fraction(0), tag=f"lo:{indicator.id}")
            )
        else:
            open_forms.append(lower)

        upper = dict(num)
        for j, v in upper.items():
            upper[j] = -upper[j]
        for j, v in den.items():
            upper[j] = upper.get(j, Fraction(0)) + iv.upper * v
        if iv.upper_inclusive:
            closed.append(
                _Constraint(upper, ">=", Fraction(0), tag=f"hi:{indicator.id}")
            )
        else:
            open_forms.append(upper)

        return closed, open_forms

    # -- Exactness and bounds --------------------------------------------

    def exact(
        self,
        measure: str,
        cells: Iterable[Cell],
        *,
        constraints: Sequence[_Constraint] = (),
        skip_statements: Iterable[CountStatement] = (),
    ) -> ExactValue | None:
        """Return the exact total for `measure` over `cells`, if implied.

        First tries a linear-combination certificate over ledger statements (which
        gives a human-readable provenance).  If that fails, falls back to the full
        constraint system: the value is exact iff its minimum equals its maximum.
        """
        atoms = self.coverage_atoms(cells)
        if not atoms:
            return None
        var = self.num if measure == "numerator" else self.den
        target = {var(a): Fraction(1) for a in atoms}

        # Linear-combination certificate.
        rows = []
        for s, satoms in self.statements:
            if s.measure != measure or s in tuple(skip_statements):
                continue
            rows.append(({var(a): Fraction(1) for a in satoms}, s.amount, s.table or s.source))
        target_vec = [Fraction(0)] * self.n_vars
        for j, c in target.items():
            target_vec[j] = c
        lam = _solve_transpose(
            [({j: c for j, c in coeffs.items()}, rhs) for coeffs, rhs, _ in rows],
            target_vec,
        )
        if lam is not None:
            value = sum(l * rhs for l, (_, rhs, _) in zip(lam, rows))
            sources = tuple(src for l, (_, _, src) in zip(lam, rows) if l != 0)
            return ExactValue(value, sources)

        # General constraints: min == max?
        objective = [Fraction(0)] * self.n_vars
        for j, c in target.items():
            objective[j] = c

        all_constraints = list(self.statement_constraints(measure)) + list(constraints)
        lo = _lp(self.n_vars, all_constraints, objective, maximize=False)
        hi = _lp(self.n_vars, all_constraints, objective, maximize=True)
        if lo[0] != "optimal" or hi[0] != "optimal":
            return None
        if lo[1] == hi[1]:
            return ExactValue(lo[1], ("ledger constraints",))
        return None

    def bounds(
        self,
        measure: str,
        cells: Iterable[Cell],
        *,
        constraints: Sequence[_Constraint] = (),
    ) -> Range:
        """Return exact minimum/maximum for `measure` over `cells`."""
        atoms = self.coverage_atoms(cells)
        if not atoms:
            return Range(None, None, approximate=True)
        var = self.num if measure == "numerator" else self.den
        objective = [Fraction(0)] * self.n_vars
        for a in atoms:
            objective[var(a)] = Fraction(1)

        exact = self.exact(measure, cells, constraints=constraints)
        if exact is not None:
            return Range.point(exact.value)

        all_constraints = list(self.statement_constraints(measure)) + list(constraints)
        lo = _lp(self.n_vars, all_constraints, objective, maximize=False)
        hi = _lp(self.n_vars, all_constraints, objective, maximize=True)
        if lo[0] == "infeasible" or hi[0] == "infeasible":
            return Range(None, None, approximate=True)
        return Range(
            None if lo[0] != "optimal" else lo[1],
            None if hi[0] != "optimal" else hi[1],
            approximate=True,
        )

    # -- Rates ------------------------------------------------------------

    def rate_bounds(
        self,
        cells: Iterable[Cell],
        *,
        constraints: Sequence[_Constraint] = (),
        open_forms: Sequence[dict[int, Fraction]] = (),
    ) -> Range:
        """Return the range of ``N/D`` over `cells` under the constraints.

        Uses the Charnes–Cooper transformation: with ``y = x / D`` and ``d = 1 / D``
        the ratio becomes a linear objective under the normalization ``D_y = 1``.
        This is exact and also captures suprema approached as ``D → ∞`` (``d = 0``).
        """
        atoms = self.coverage_atoms(cells)
        if not atoms:
            return Range(None, None, approximate=True)
        para = _RatioProgram(self, atoms)
        return para.range(constraints=constraints, open_forms=open_forms)

    def is_feasible(
        self,
        constraints: Sequence[_Constraint] = (),
        open_forms: Sequence[dict[int, Fraction]] = (),
        *,
        additional: Sequence[_Constraint] = (),
    ) -> bool:
        """Return :any:`True` if the ledger statements and constraints are jointly feasible."""
        return _strict_feasible(
            self.n_vars,
            list(self.statement_constraints()) + list(constraints) + list(additional),
            open_forms,
        )


class _RatioProgram:
    """Linear-fractional program for a numerator/denominator ratio."""

    def __init__(self, model: _Model, atoms: Iterable[Cell]) -> None:
        self.model = model
        self.atoms = list(atoms)

        # Variables: y (same shape as x) plus d.
        self.n = model.n_vars + 1
        self.d = model.n_vars

        self.num_terms = {model.num(a): Fraction(-1) for a in self.atoms}
        self.den_terms = {model.den(a): Fraction(-1) for a in self.atoms}
        # Objective in y-space: maximize Σ numerator_y.
        self.objective = [Fraction(0)] * self.n
        for a in self.atoms:
            self.objective[model.num(a)] = Fraction(1)

        # Normalize the denominator: Σ denominator_y = 1.
        self.normalization = _Constraint(
            {model.den(a): Fraction(1) for a in self.atoms}, "=", Fraction(1),
            tag="ratio:normalize",
        )

    def _transform_closed(self, c: _Constraint) -> list[_Constraint]:
        """Transform a constraint A x ≥ 0, = b into y/d space."""
        y_coeffs = {j: v for j, v in c.coeffs.items()}
        if c.rel == "=" and c.rhs != 0:
            # A y - b d = 0
            y_coeffs[self.d] = y_coeffs.get(self.d, Fraction(0)) - c.rhs
            return [_Constraint(y_coeffs, "=", Fraction(0), c.group, c.tag)]
        if c.rel == "=":
            return [_Constraint(y_coeffs, "=", Fraction(0), c.group, c.tag)]
        return [_Constraint(y_coeffs, c.rel, Fraction(0), c.group, c.tag)]

    @staticmethod
    def _transform_open(form: dict[int, Fraction]) -> dict[int, Fraction]:
        # A homogeneous form is unchanged in y-space: equal statements with a
        # nonzero rhs are closed constraints and scale y and d together, but their
        # terms do not enter a form whose rhs is zero.
        return dict(form)

    def range(
        self,
        *,
        constraints: Sequence[_Constraint],
        open_forms: Sequence[dict[int, Fraction]],
    ) -> Range:
        closed: list[_Constraint] = [self.normalization]
        for c in list(self.model.statement_constraints()) + list(constraints):
            closed.extend(self._transform_closed(c))
        opens = [self._transform_open(f) for f in open_forms]

        # Strict forms are relaxed to closed ≥ 0 forms for the extremum search:
        # this gives the closed bound, and the attained-ness check below decides
        # whether the endpoint itself is feasible.
        for f in opens:
            closed.append(_Constraint(dict(f), ">=", Fraction(0), tag="ratio:open"))

        # y and d are nonnegative by the LP convention; x = y/d.
        lo = _lp(self.n, closed, self.objective, maximize=False)
        hi = _lp(self.n, closed, self.objective, maximize=True)

        # d = 0 corresponds to a supremum at infinity and is a valid outer bound;
        # mark such ranges approximate/open.
        if hi[0] == "infeasible" or lo[0] == "infeasible":
            return Range(None, None, approximate=True)
        # "unbounded" in the transformed LP means the ratio genuinely has no finite
        # bound under the given constraints.
        lower = lo[1] if lo[0] == "optimal" else None
        upper = hi[1] if hi[0] == "optimal" else None
        dngr = lo[0] != "optimal" or hi[0] != "optimal"

        if hi[0] == "optimal" and hi[2] is not None and hi[2][self.d] == 0:
            dngr = True
        if lo[0] == "optimal" and lo[2] is not None and lo[2][self.d] == 0:
            dngr = True

        # Determine inclusivity at finite endpoints when open forms are present.
        lo_inc = upper_inc = True
        if opens:
            lo_inc = self._attained(closed, opens, self.objective, lower, maximize=False)
            upper_inc = self._attained(closed, opens, self.objective, upper, maximize=True)

        return Range(
            lower,
            upper,
            lower_inclusive=lo_inc,
            upper_inclusive=upper_inc,
            approximate=dngr or bool(opens),
        )

    def _attained(
        self,
        closed: list[_Constraint],
        opens: list[dict[int, Fraction]],
        objective: list[Fraction],
        value: Fraction | None,
        *,
        maximize: bool,
    ) -> bool:
        if value is None:
            return False
        if not opens:
            return True
        # Fix the objective at its extremal value, then look for a point satisfying
        # all open forms with a strictly positive margin.
        fixed = dict()
        for j, c in enumerate(objective):
            if c != 0:
                fixed[j] = c
        extra = [
            _Constraint(fixed, "=" if not maximize else "=", value, tag="ratio:fix")
        ]
        return _lp_strict(self.n, closed + extra, opens, maximize=True) > 0


def _lp_strict(
    n_vars: int,
    constraints: Sequence[_Constraint],
    open_forms: Sequence[dict[int, Fraction]],
    *,
    maximize: bool = True,
) -> Fraction:
    """Return the largest feasible strict margin, or 0 if strict system infeasible."""
    if not open_forms:
        return Fraction(1)
    # Add epsilon variable (last column).
    n = n_vars + 1
    eps = n_vars
    forms = []
    for f in open_forms:
        coeffs = dict(f)
        # l·x - ε ≥ 0, i.e. ε ≤ l·x.
        coeffs[eps] = coeffs.get(eps, Fraction(0)) - 1
        forms.append(_Constraint(coeffs, ">=", Fraction(0), tag="strict"))
    objective = [Fraction(0)] * n
    objective[eps] = Fraction(1)
    # Bound epsilon so the LP is not trivially unbounded.
    forms.append(_Constraint({eps: Fraction(1)}, "<=", Fraction(1), tag="eps<=1"))
    status, value, _ = _lp(n, list(constraints) + forms, objective, maximize=maximize)
    if status != "optimal" or value is None or value <= 0:
        return Fraction(0)
    return value


def _strict_feasible(
    n_vars: int,
    constraints: Sequence[_Constraint],
    open_forms: Sequence[dict[int, Fraction]],
) -> bool:
    if not open_forms:
        status, _, _ = _lp(n_vars, constraints)
        return status == "optimal"
    return _lp_strict(n_vars, constraints, open_forms) > 0


# ---------------------------------------------------------------------------
# Reconciliation results


@dataclass
class Block:
    """One comparable cell/coverage block in a reconciliation report."""

    label: str
    #: Previous (old-release) indicator; :any:`None` if the old release carries a
    #: missing marker or says nothing about this block.
    previous: PublishedIndicator | None
    #: Current (new-release) indicators covering this block.
    current: tuple[PublishedIndicator, ...]
    coverage: frozenset[Cell]
    previous_rate: Range | None = None
    current_rate: Range | None = None
    yoy: Range | None = None
    status: Status = Status.RANGE
    notes: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    #: Number of decimal places used for the displayed YoY, when recomputable.
    yoy_decimals: int = 1

    @property
    def recomputable(self) -> bool:
        return self.status is Status.RECOMPUTABLE

    @property
    def known_only_as_range(self) -> bool:
        return self.status is Status.RANGE

    def as_dict(self) -> dict[str, Any]:
        def value(r: Range | None) -> str:
            return "—" if r is None else str(r)

        return {
            "block": self.label,
            "status": self.status.value,
            "coverage": "; ".join(str(c) for c in sorted(self.coverage)),
            "previous_rate": value(self.previous_rate),
            "current_rate": value(self.current_rate),
            "yoy": value(self.yoy),
            "notes": " ".join(self.notes),
            "evidence": "; ".join(self.evidence),
        }

    def __str__(self) -> str:
        return (
            f"{self.label}: {self.status.value}; "
            f"previous={self.previous_rate}, current={self.current_rate}, "
            f"yoy={self.yoy}"
        )


@dataclass
class Conflict:
    """A joint inconsistency between individually possible indicators."""

    indicators: tuple[PublishedIndicator, ...]
    #: Individually attainable rate ranges under the ledger.
    ranges: tuple[Range, ...]
    #: Reason, in editorial terms.
    reason: str
    #: Cells on which the indicators overlap and force the contradiction.
    overlap: frozenset[Cell] = frozenset()
    #: Each indicator's rounding interval (percentage points).
    intervals: tuple[Interval | None, ...] = ()
    #: Each indicator's published decimals and rounding rule.
    rounding_conditions: tuple[str, ...] = ()
    #: Tight bounds implied when each conflicting indicator excludes the others.
    alternative_bounds: str = ""

    def __str__(self) -> str:
        names = ", ".join(i.id for i in self.indicators)
        return f"conflict({names}): {self.reason}"


@dataclass
class JointCheck:
    """Result of a joint verification of several published indicators."""

    indicators: tuple[PublishedIndicator, ...]
    individually_feasible: tuple[bool, ...]
    feasible: bool
    #: Individual rate ranges, each computed with only that indicator's own
    #: rounding interval enforced (other indicators' intervals relaxed).
    ranges: tuple[Range, ...]
    conflict: Conflict | None = None

    def __bool__(self) -> bool:
        return self.feasible


class Report:
    """A reconciliation report: comparable blocks plus joint checks."""

    def __init__(
        self,
        blocks: Iterable[Block] = (),
        ledger: CountLedger | None = None,
        classification: ClassificationMap | None = None,
    ) -> None:
        self.blocks: list[Block] = list(blocks)
        self.ledger = ledger
        self.classification = classification

    def add(self, block: Block) -> Block:
        self.blocks.append(block)
        return block

    @property
    def recomputable(self) -> list[Block]:
        """Blocks whose YoY is uniquely determined on a common coverage."""
        return [b for b in self.blocks if b.status is Status.RECOMPUTABLE]

    @property
    def ranges(self) -> list[Block]:
        """Blocks whose YoY is known only as a finite range."""
        return [b for b in self.blocks if b.status is Status.RANGE]

    @property
    def missing(self) -> list[Block]:
        """Blocks excluded because of a missing marker, no coverage, or a conflict."""
        return [
            b
            for b in self.blocks
            if b.status in (Status.MISSING, Status.NO_COVERAGE, Status.INCONSISTENT)
        ]

    def table(self) -> list[dict[str, str]]:
        """Return rows suitable for printing or a DataFrame."""
        return [b.as_dict() for b in self.blocks]

    def joint_check(
        self, *indicators: PublishedIndicator, ledger: CountLedger | None = None
    ) -> JointCheck:
        """Test whether `indicators` can hold simultaneously under the ledger."""
        if not indicators:
            raise ValueError("joint_check() requires at least one indicator")
        led = ledger or self.ledger
        if led is None:
            raise ValueError("joint_check() requires a ledger")

        extra = [c for i in indicators for c in i.cells]
        model = _Model(led, extra_cells=extra)

        # Individual feasibility and ranges: enforce each indicator alone, with all
        # ledger statements but no other indicator's rounding conditions.
        individually: list[bool] = []
        ranges: list[Range] = []
        for i in indicators:
            cl, op = model.indicator_constraints(i)
            feasible = model.is_feasible(cl, op)
            individually.append(feasible)
            ranges.append(model.rate_bounds(i.cells, constraints=cl, open_forms=op))

        # Joint feasibility: enforce all intervals at once.
        all_cl: list[_Constraint] = []
        all_op: list[dict[int, Fraction]] = []
        for i in indicators:
            cl, op = model.indicator_constraints(i)
            all_cl.extend(cl)
            all_op.extend(op)
        feasible = model.is_feasible(all_cl, all_op)

        conflict = None
        if feasible:
            pass
        elif all(individually):
            # Find the smallest infeasible subset, so the report is actionable.
            subset = list(indicators)
            for size in range(2, len(indicators) + 1):
                for candidate in _combinations(indicators, size):
                    cl: list[_Constraint] = []
                    op: list[dict[int, Fraction]] = []
                    for i in candidate:
                        c1, o1 = model.indicator_constraints(i)
                        cl.extend(c1)
                        op.extend(o1)
                    if not model.is_feasible(cl, op):
                        subset = list(candidate)
                        break
                else:
                    continue
                break

            # Intersection of the indicators' own coverage: the observed cells
            # that both statements claim to describe.
            common = model.coverage_atoms(subset[0].cells)
            for i in subset[1:]:
                common = common.intersection(model.coverage_atoms(i.cells))
            reason = _conflict_reason(model, subset)
            conflict = Conflict(
                indicators=tuple(subset),
                ranges=tuple(
                    model.rate_bounds(
                        i.cells,
                        constraints=model.indicator_constraints(i)[0],
                        open_forms=model.indicator_constraints(i)[1],
                    )
                    for i in subset
                ),
                reason=reason,
                overlap=common,
                intervals=tuple(i.interval for i in subset),
                rounding_conditions=tuple(
                    f"{i.decimals} decimal place(s), {i.rounding.value}"
                    + (f", percent={i.percent}" if i.percent else "")
                    for i in subset
                ),
                alternative_bounds=_alternative_bounds(model, subset),
            )

        return JointCheck(
            indicators=tuple(indicators),
            individually_feasible=tuple(individually),
            feasible=feasible or False,
            ranges=tuple(ranges),
            conflict=conflict,
        )


def _conflict_reason(model: _Model, subset: Sequence[PublishedIndicator]) -> str:
    """Summarize where the joint system forces a contradiction."""
    common = model.coverage_atoms(subset[0].cells)
    for i in subset[1:]:
        common = common.intersection(model.coverage_atoms(i.cells))

    names = ", ".join(i.id for i in subset)
    if common:
        where = f"on shared coverage {sorted(common)}"
    else:
        where = "on disjoint coverage that is nevertheless forced to move together"

    pinned = model.bounds("denominator", common) if common else Range(None, None)
    return (
        f"{names} cannot all hold {where}; their rounded intervals require "
        f"mutually exclusive numerators/denominators for the same observed cells "
        f"(implied denominator on shared cells: {pinned})."
    )


def _alternative_bounds(model: _Model, subset: Sequence[PublishedIndicator]) -> str:
    """Describe the bounds each conflicting indicator would allow on its own."""
    parts = []
    for i in subset:
        cl, op = model.indicator_constraints(i)
        r = model.rate_bounds(i.cells, constraints=cl, open_forms=op)
        parts.append(f"{i.id}: {r}")
    return "; ".join(parts)


def _combinations(items: Sequence[Any], size: int) -> Iterable[tuple[Any, ...]]:
    """Return `size`-element combinations of `items`."""
    return combinations(items, size)


def structure_map(
    left: Any, right: Any = None, *, id: str = "", identity: bool = True
) -> ClassificationMap:
    """Return a :class:`ClassificationMap` from SDMX mapping artefacts.

    `left` may be a :class:`.StructureSet` (the first :class:`ItemSchemeMap` is
    used, or the one named `id`), an :class:`ItemSchemeMap`, or a source
    :class:`.Codelist` together with a target codelist as `right`.

    With two codelists and no explicit map, a correspondence is inferred from
    exactly matching localized names—an editorial convenience, not a substitute
    for a published map.
    """
    if hasattr(left, "item_scheme_map"):
        return ClassificationMap.from_structure_set(left, map_id=id or None)
    if hasattr(left, "item_association"):
        return ClassificationMap.from_item_scheme_map(left, identity=identity)

    from .model import common

    if not (isinstance(left, common.Codelist) and isinstance(right, common.Codelist)):
        raise TypeError("structure_map() needs codelists or an SDMX ItemSchemeMap")

    mapping: dict[str, list[str]] = {}
    right_by_name = {
        str(c.name.localized_default()): c
        for c in right
        if c.name.localized_default()
    }
    for old in left:
        name = str(old.name.localized_default()) if old.name.localized_default() else ""
        if name and name in right_by_name:
            mapping.setdefault(old.id, []).append(right_by_name[name].id)
    return ClassificationMap(mapping, source=left, target=right, identity=identity)


def _indicator_period(indicator: PublishedIndicator) -> str:
    """Return the period of an indicator, from its period or its cells."""
    if indicator.period:
        return indicator.period
    for c in indicator.cells:
        p = c.get("period")
        if p:
            return str(p)
    return ""


def _period_free(cell: Cell) -> Cell:
    """Return `cell` with the period dimension removed."""
    return Cell((k, v) for k, v in cell.dims if k != "period")


def _expanded_atoms(
    classification: ClassificationMap, model: _Model, cells: Iterable[Cell]
) -> frozenset[Cell]:
    """Atoms of `cells` after expanding coarse industry codes through the map."""
    atoms: set[Cell] = set()
    for c in cells:
        industry = c.get("industry")
        if industry is not None and industry != "*":
            for new in classification.targets(industry):
                atoms.update(model.coverage_atoms([c.replace(industry=new)]))
        else:
            atoms.update(model.coverage_atoms([c]))
    return frozenset(atoms)


def _yoy_range(current: Range, previous: Range) -> Range | None:
    """Return ``current / previous - 1`` as a percentage, from rate fractions."""
    if previous.is_unknown or current.is_unknown:
        return None
    p_lo, p_hi = previous.lower, previous.upper
    c_lo, c_hi = current.lower, current.upper
    if p_lo is None or p_hi is None:
        return None

    # Rates are fractions of 1 here.  Compute all four corners of the rectangle
    # defined by the two ranges, in percentage points relative to last year.
    candidates: list[Fraction] = []
    for c in (c_lo, c_hi):
        if c is None:
            continue
        for p in (p_lo, p_hi):
            if p == 0:
                continue
            candidates.append((c / p - 1) * 100)

    if not candidates:
        return None
    if p_lo <= 0 <= p_hi:
        # Division by a range containing zero can be unbounded in either direction.
        return Range(None, None, approximate=True)

    low = min(candidates)
    high = max(candidates)
    return Range(low, high, approximate=True)


def _interval_range(iv: Interval) -> Range:
    return Range(
        iv.lower,
        iv.upper,
        lower_inclusive=iv.lower_inclusive,
        upper_inclusive=iv.upper_inclusive,
        approximate=not (iv.lower_inclusive and iv.upper_inclusive),
    )


def _contains(r: Range, value: Fraction) -> bool:
    """Return :any:`True` if the point `value` lies in `r`."""
    return value in r


def _range_intersect(a: Range, b: Range) -> Range | None:
    """Intersect two ranges; :any:`None` if disjoint."""
    if a.is_unknown:
        return b
    if b.is_unknown:
        return a
    lower = a.lower if b.lower is None else (
        b.lower if a.lower is None else max(a.lower, b.lower)
    )
    upper = a.upper if b.upper is None else (
        b.upper if a.upper is None else min(a.upper, b.upper)
    )
    if lower is not None and upper is not None and lower > upper:
        return None

    if lower is not None and upper is not None and lower == upper:
        # A single point: include it only if both ranges contain it, regardless of
        # which end of each range supplied the bound.
        if not (_contains(a, lower) and _contains(b, lower)):
            return None
        return Range(lower, lower, approximate=a.approximate or b.approximate)

    return Range(
        lower,
        upper,
        lower_inclusive=a.lower_inclusive and b.lower_inclusive,
        upper_inclusive=a.upper_inclusive and b.upper_inclusive,
        approximate=a.approximate or b.approximate,
    )


def _incompatible(iv: Interval, r: Range) -> bool:
    """Return :any:`True` if the interval and range have no common value."""
    return _range_intersect(_interval_range(iv), r) is None


def _evidence(
    ledger: CountLedger,
    current: Iterable[PublishedIndicator],
    previous: PublishedIndicator,
) -> list[str]:
    """Return human-readable provenance for a comparison."""
    result = []
    for i in current:
        if i.table or i.source:
            result.append(f"{i.id} from table {i.table or i.source}")
    if previous.precision_source:
        result.append(f"precision: {previous.precision_source}")
    if previous.document:
        result.append(f"previous release: {previous.document}")
    for s in ledger.statements:
        if s.table or s.source:
            result.append(
                f"counts {s.measure} {s.amount} over {len(s.cells)} cell(s) "
                f"from {s.table or s.source}"
            )
    return result


class Reconciler:
    """Reconcile old-release rates with a new-release count ledger.

    Parameters
    ----------
    ledger:
        Trustworthy counts from the new-release tables.
    classification:
        Correspondence from old to new codes.  If omitted, old codes are assumed
        unchanged.
    """

    def __init__(
        self,
        ledger: CountLedger,
        classification: ClassificationMap | None = None,
    ) -> None:
        self.ledger = ledger
        self.classification = classification or ClassificationMap()
        self.report = Report(ledger=ledger, classification=self.classification)

    def cells(
        self, code: str, period: str = "", *, dimension: str = "industry"
    ) -> tuple[Cell, ...]:
        """Expand an old classification `code` to new-classification cells."""
        return tuple(
            Cell(
                ({
                    dimension: new,
                    "period": period,
                } if period else {dimension: new}).items()
            )
            for new in self.classification.targets(code)
        )

    def indicator(
        self,
        id: str,
        code_or_cells: str | Iterable[Cell],
        *,
        value: Fraction | int | float | str | None = None,
        status: str | None = None,
        decimals: int = 1,
        rounding: Rounding | str = Rounding.HALF_UP,
        period: str = "",
        classification: str = "",
        source: str = "",
        table: str = "",
        document: str = "",
        precision_source: str = "",
        dimension: str = "industry",
        missing_status: frozenset[str] = DEFAULT_MISSING_STATUS,
        derived_from_ledger: bool = False,
    ) -> PublishedIndicator:
        """Build a published indicator, expanding an old code through the map.

        If `code_or_cells` is a classification code, it is expanded through
        :attr:`classification`; a sequence of strings is treated as several old
        codes.  Otherwise it may be an iterable of :class:`Cell`.
        """
        if isinstance(code_or_cells, str):
            cells = frozenset(self.cells(code_or_cells, period, dimension=dimension))
            classification = classification or "old"
        else:
            items = list(code_or_cells)
            if all(isinstance(c, str) for c in items):
                cells = frozenset().union(
                    *(set(self.cells(c, period, dimension=dimension)) for c in items)
                ) if items else frozenset()
            else:
                cells = frozenset(
                    c if isinstance(c, Cell) else Cell(c) for c in items
                )
                if period:
                    cells = frozenset(
                        c if c.get("period") else c.replace(period=period)
                        for c in cells
                    )
            classification = classification or "new"
        return PublishedIndicator(
            id=id,
            cells=frozenset(cells),
            value=value,
            status=status,
            decimals=decimals,
            rounding=rounding,
            period=period,
            classification=classification,
            source=source,
            table=table,
            document=document,
            precision_source=precision_source,
            missing_status=missing_status,
            derived_from_ledger=derived_from_ledger,
        )

    def joint_check(
        self,
        *indicators: PublishedIndicator,
        ledger: CountLedger | None = None,
    ) -> JointCheck:
        """Test whether several published indicators can hold simultaneously."""
        return self.report.joint_check(*indicators, ledger=ledger or self.ledger)

    def compare(
        self,
        previous: PublishedIndicator,
        current: PublishedIndicator | Iterable[PublishedIndicator],
        *,
        label: str = "",
        direction: str = "improvement",
    ) -> Block:
        """Compare `previous` with one or more `current` indicators.

        Both sides are treated as constraints on the same ledger.  The rate on each
        side is taken on the *common* (period-independent) coverage of the two sides.
        A YoY result is labelled :attr:`Status.RECOMPUTABLE` only when both rates
        are uniquely determined; otherwise it is a :attr:`Status.RANGE`.
        """
        if isinstance(current, PublishedIndicator):
            current = (current,)
        else:
            current = tuple(current)
        label = label or f"{previous.id} → {', '.join(i.id for i in current)}"

        # Missing markers are decisive; never turn a missing old observation into
        # zero merely because the new catalogue contains the item.
        if previous.state is ObservationState.MISSING:
            return self.report.add(
                Block(
                    label=label,
                    previous=previous,
                    current=current,
                    coverage=frozenset(),
                    status=Status.MISSING,
                    notes=[
                        f"previous observation {previous.id} is a missing report "
                        f"(status {previous.status!r}); it is not treated as an "
                        f"explicit zero and is excluded from comparable coverage"
                    ],
                )
            )

        missing_current = [i for i in current if i.state is ObservationState.MISSING]
        if missing_current:
            return self.report.add(
                Block(
                    label=label,
                    previous=previous,
                    current=current,
                    coverage=frozenset(),
                    status=Status.MISSING,
                    notes=[
                        "current observation(s) "
                        + ", ".join(i.id for i in missing_current)
                        + " carry a missing report and are excluded; "
                        "the previous-year rate alone is not a YoY comparison"
                    ],
                )
            )

        # Coverage is compared after dropping the period dimension.
        prev_atoms = frozenset(_period_free(a) for a in self._atoms(previous))
        cur_atoms = frozenset().union(
            *(frozenset(_period_free(a) for a in self._atoms(i)) for i in current)
        )
        common = prev_atoms.intersection(cur_atoms)

        if not common:
            return self.report.add(
                Block(
                    label=label,
                    previous=previous,
                    current=current,
                    coverage=frozenset(),
                    status=Status.NO_COVERAGE,
                    notes=["no common coverage between previous and current indicators"],
                )
            )

        # A model per period, so that counts on one period never constrain another.
        prev_period = _indicator_period(previous)
        cur_periods = {_indicator_period(i) for i in current}
        if cur_periods == {prev_period} or not prev_period and not any(cur_periods):
            # Same-period comparison (a classification revision, not a YoY).
            extra = [c for i in current for c in i.cells] + list(previous.cells)
            period = prev_period or next(iter(cur_periods), "")
            model = _Model(
                self.ledger,
                extra_cells=extra,
                periods={period} if period else None,
            )
            prev_range, prev_note = self._published_rate(
                previous, self._atoms(previous), model
            )
            cur_range, cur_note = self._current_rate(
                current, {period: model}, set(cur_periods)
            )
        else:
            models: dict[str, _Model] = {}
            for p in {prev_period, *cur_periods}:
                extra = [
                    c
                    for ind in (
                        [previous] if _indicator_period(previous) == p else []
                    )
                    + [j for j in current if _indicator_period(j) == p]
                    for c in ind.cells
                ]
                extra += [
                    c
                    for s in self.ledger.statements
                    if all(c.get("period") == p for c in s.cells)
                    for c in s.cells
                ]
                models[p] = _Model(self.ledger, extra_cells=extra, periods={p})
            prev_range, prev_note = self._published_rate(
                previous, self._atoms(previous), models.get(prev_period)
            )
            cur_range, cur_note = self._current_rate(current, models, cur_periods)

        status = Status.RANGE
        yoy: Range | None = None
        if prev_range is not None and cur_range is not None:
            yoy = _yoy_range(cur_range, prev_range)

        notes = [n for n in (prev_note, cur_note) if n]
        conflicted = any(
            "no trustworthy count on this coverage" in n
            or "no count on this coverage" in n
            or "no value in this interval" in n
            for n in notes
        )
        if conflicted:
            status = Status.INCONSISTENT
            notes.append(
                "published rounding interval and trustworthy counts are mutually "
                "exclusive on this coverage; this is an upward data-quality conflict, "
                "not a YoY result"
            )
        elif cur_range is None:
            status = Status.MISSING
            if prev_range is not None:
                notes.append(
                    "current rate cannot be determined on comparable coverage; "
                    "only the previous rate is known"
                )
        elif (
            prev_range is not None
            and cur_range is not None
            and prev_range.is_point
            and cur_range.is_point
            and yoy is not None
        ):
            status = Status.RECOMPUTABLE
            notes.append("both rates uniquely determined on common coverage")
        elif (
            prev_range is not None
            and cur_range is not None
            and prev_range.is_point
            and cur_range.is_point
        ):
            # Both rates are known, but a YoY from a zero base has no finite
            # percentage: keep the rates comparable, but do not claim a YoY.
            status = Status.RANGE
            notes.append(
                "both rates are known, but the previous rate is zero "
                "(or the range contains zero), so the percentage change is unbounded"
            )
        else:
            notes.append(
                "at least one rate is known only as a range, so the YoY is a range"
            )

        evidence = _evidence(self.ledger, current, previous)
        block = Block(
            label=label,
            previous=previous,
            current=current,
            coverage=common,
            previous_rate=prev_range,
            current_rate=cur_range,
            yoy=yoy,
            status=status,
            notes=notes,
            evidence=evidence,
        )
        return self.report.add(block)

    # -- Rate helpers -----------------------------------------------------

    def _atoms(self, indicator: PublishedIndicator) -> frozenset[Cell]:
        """Atoms of `indicator` in its own period, after classification expansion."""
        atoms: set[Cell] = set()
        for c in indicator.cells:
            atoms.update(
                _expanded_atoms(
                    self.classification, _Model(self.ledger, extra_cells=[c]), [c]
                )
            )
        return frozenset(atoms)

    def _published_rate(
        self,
        indicator: PublishedIndicator,
        atoms: frozenset[Cell],
        model: _Model | None,
    ) -> tuple[Range | None, str | None]:
        """Rate of a published indicator, restricted to `atoms`."""
        if indicator.derived_from_ledger:
            return self._derived_rate(model, atoms, indicator)
        if indicator.rate is None:
            return None, f"{indicator.id}: no published rate"
        iv = indicator.rate.fraction_interval
        note = (
            f"{indicator.id} published at {indicator.decimals} decimal place(s) "
            f"({indicator.rounding.value}): {iv}"
        )
        if indicator.precision_source:
            note += f" per {indicator.precision_source}"

        # The published rate applies exactly to its own cells.  Ledger-implied
        # bounds can narrow that interval further, but only when the two are
        # mutually consistent on the indicator's own coverage.
        own = (
            model.coverage_atoms(indicator.cells)
            if model is not None
            else frozenset()
        )
        if model is not None and own:
            checked = _expanded_atoms(
                self.classification, model, indicator.cells
            )
            try:
                cl, op = model.indicator_constraints(indicator, atoms=checked or None)
                joint = model.is_feasible(cl, op)
                derived = model.rate_bounds(checked or atoms or own)
            except (KeyError, ValueError):
                joint, derived = True, None
            if not joint:
                if indicator.value == 0:
                    return Range.point(Fraction(0)), note + " (confirmed zero)"
                return _interval_range(iv), (
                    note
                    + " — publishes a rounded value that no trustworthy count on "
                    "this coverage can produce"
                )
            if (
                derived is not None
                and not derived.is_unknown
                and not _incompatible(iv, derived)
            ):
                narrowed = _range_intersect(_interval_range(iv), derived)
                if narrowed is not None and narrowed.is_point:
                    return narrowed, note + " (narrowed to a point by ledger counts)"

        if model is None or not own:
            # No ledger statement covers the indicator's own cells; rely on the
            # published interval alone.
            return _interval_range(iv), note

        restricted = model.rate_bounds(atoms) if atoms else None
        if (
            restricted is not None
            and not restricted.is_unknown
            and not _incompatible(iv, restricted)
        ):
            narrowed = _range_intersect(_interval_range(iv), restricted)
            if narrowed is not None:
                if narrowed.is_point:
                    return narrowed, note + " (narrowed to a point by ledger counts)"
                return narrowed, note + " (combined with ledger-implied bounds)"
        return _interval_range(iv), note

    def _derived_rate(
        self,
        model: _Model | None,
        atoms: frozenset[Cell],
        indicator: PublishedIndicator,
    ) -> tuple[Range | None, str | None]:
        if model is None:
            return None, f"{indicator.id}: no counts for its period"
        try:
            r = model.rate_bounds(atoms)
        except (KeyError, ValueError):
            return None, f"{indicator.id}: rate cannot be computed"
        return r, f"{indicator.id}: rate derived from ledger counts"

    def _current_rate(
        self,
        current: Sequence[PublishedIndicator],
        models: dict[str, _Model],
        periods: set[str],
    ) -> tuple[Range | None, str | None]:
        if len(current) == 1:
            i = current[0]
            return self._published_rate(
                i, self._atoms(i), models.get(_indicator_period(i))
            )
        # Several components: aggregate their counts, not their published rates.
        atoms: set[Cell] = set()
        for i in current:
            atoms.update(self._atoms(i))
        model = next(iter(models.values()), None)
        if model is None:
            return None, "no model for the current period"
        return (
            model.rate_bounds(atoms),
            "current rate aggregated from component counts",
        )


def table_from_sdmx(
    dataset_or_message: Any,
    *,
    dims: Mapping[str, str] | None = None,
    measure: str = "value",
    status: str | None = "OBS_STATUS",
    period: str = "TIME_PERIOD",
) -> dict[Cell, dict[str, Any]]:
    """Convert an SDMX :class:`.DataSet` or :class:`.DataMessage` to a table dict.

    The result maps :class:`Cell` to a dictionary with keys ``"numerator"``,
    ``"denominator"``, ``"value"``, and ``"status"`` as applicable.  It is
    suitable for :meth:`CountLedger.add_table`.
    """
    datasets = list(getattr(dataset_or_message, "data", []) or [dataset_or_message])

    result: dict[Cell, dict[str, Any]] = {}
    for ds in datasets:
        for obs in getattr(ds, "obs", ()):
            key = getattr(obs, "key", None)
            values: dict[str, str] = {}
            if key is not None:
                for kv in key.values.values():
                    values[str(kv.id)] = str(getattr(kv.value, "id", kv.value))

            cell_kwargs = {
                name: values[source]
                for name, source in (dims or {}).items()
                if source in values
            }
            if not dims:
                cell_kwargs = {
                    k: v
                    for k, v in values.items()
                    if k in ("region", "industry", "period")
                }
            if period in values and "period" not in cell_kwargs:
                cell_kwargs["period"] = values[period]
            cell = Cell(cell_kwargs)

            entry = result.setdefault(cell, {})
            if status:
                obs_status = _obs_status(obs)
                if obs_status is not None:
                    entry["status"] = obs_status

            value = getattr(obs, "value", None)
            if value is not None:
                measure_id = str(getattr(getattr(obs, "value_for", None), "id", measure))
                if measure_id in ("numerator", "denominator"):
                    entry[measure_id] = value
                else:
                    entry.setdefault(measure, value)
    return result
