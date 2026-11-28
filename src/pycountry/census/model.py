"""Versioned census allocation model.

The model describes how population counts published for an *old* set of
administrative regions are redistributed onto a *new* base map.

Everything in this module is immutable so that a published vintage can keep
referencing exactly the region definitions and allocation intervals that
were in force when it was produced, even if codes are reused for different
geographies later.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Mapping, Union

Cell = tuple[str, str]
"""A cell is an ``(old_region_code, new_target_code)`` pair."""

Value = Union[int, tuple[int, int]]
"""An exact count or an inclusive ``(lower, upper)`` suppression range."""


def as_fraction(
    value: Fraction | int | float | str,
) -> Fraction:
    """Convert share inputs to :class:`Fraction` without float drift."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(repr(value))
    return Fraction(value)


def _normalize_value(value: Value) -> int | tuple[int, int]:
    if isinstance(value, int):
        if value < 0:
            raise ValueError("population counts must be non-negative")
        return value
    if isinstance(value, tuple) and len(value) == 2:
        lower, upper = value
        if not (isinstance(lower, int) and isinstance(upper, int)):
            raise ValueError("suppression bounds must be integers")
        if lower < 0 or lower > upper:
            raise ValueError(f"invalid suppression range: {value!r}")
        return lower, upper
    raise TypeError(
        "total must be an int or an inclusive (lower, upper) tuple"
    )


@dataclass(frozen=True)
class Region:
    """An administrative region as defined in the yearbook's vintage."""

    code: str
    name: str
    total: int | tuple[int, int]
    parent_code: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.total, int):
            if self.total < 0:
                raise ValueError("population counts must be non-negative")
        elif isinstance(self.total, tuple) and len(self.total) == 2:
            lower, upper = self.total
            if not (isinstance(lower, int) and isinstance(upper, int)):
                raise ValueError("suppression bounds must be integers")
            if lower < 0 or lower > upper:
                raise ValueError(f"invalid suppressed total: {self.total!r}")
        else:
            raise TypeError(
                "region total must be an int or an inclusive "
                "(lower, upper) tuple"
            )

    @property
    def total_range(self) -> tuple[int, int]:
        if isinstance(self.total, int):
            return self.total, self.total
        return self.total


@dataclass(frozen=True)
class Allocation:
    """Inclusive share interval of one old region flowing to one target."""

    region: str
    target: str
    share: tuple[Fraction, Fraction]

    def __post_init__(self) -> None:
        lower = as_fraction(self.share[0])
        upper = as_fraction(self.share[1])
        if lower < 0 or upper < lower or upper > 1:
            raise ValueError(
                f"invalid share interval for {self.region}->{self.target}: "
                f"{self.share!r}"
            )
        object.__setattr__(self, "share", (lower, upper))


@dataclass(frozen=True)
class Total:
    """A published visible total.

    Totals are the constraints that any legal integer allocation must match.
    A value may be an exact integer or an inclusive suppression range. Use
    the factory classmethods to declare which cells a total covers.
    """

    value: int | tuple[int, int]
    kind: str
    key: str
    cells: frozenset[Cell] | None = None
    note: str = ""

    @classmethod
    def cell(
        cls,
        region: str,
        target: str,
        value: Value,
        note: str = "",
    ) -> "Total":
        return cls(
            value=_normalize_value(value),
            kind="cell",
            key=f"{region}->{target}",
            cells=frozenset({(region, target)}),
            note=note,
        )

    @classmethod
    def target(cls, target: str, value: Value, note: str = "") -> "Total":
        return cls(
            value=_normalize_value(value),
            kind="target",
            key=target,
            note=note,
        )

    @classmethod
    def region(cls, region: str, value: Value, note: str = "") -> "Total":
        return cls(
            value=_normalize_value(value),
            kind="region",
            key=region,
            note=note,
        )

    @classmethod
    def group(cls, group_id: str, value: Value, note: str = "") -> "Total":
        return cls(
            value=_normalize_value(value),
            kind="group",
            key=group_id,
            note=note,
        )

    @classmethod
    def parent(
        cls,
        parent_code: str,
        value: Value,
        note: str = "",
    ) -> "Total":
        return cls(
            value=_normalize_value(value),
            kind="parent",
            key=parent_code,
            note=note,
        )

    @classmethod
    def for_cells(
        cls,
        cells: frozenset[Cell] | set[Cell],
        value: Value,
        note: str = "",
    ) -> "Total":
        scope = frozenset(cells)
        if not scope:
            raise ValueError("an explicit total needs at least one cell")
        return cls(
            value=_normalize_value(value),
            kind="cells",
            key=", ".join(f"{r}->{t}" for r, t in sorted(scope)),
            cells=scope,
            note=note,
        )

    @property
    def bounds(self) -> tuple[int, int]:
        if isinstance(self.value, int):
            return self.value, self.value
        return self.value


@dataclass(frozen=True)
class Table:
    """One yearbook table, published against a specific boundary version."""

    table_id: str
    totals: tuple[Total, ...]
    boundary_version: str | None = None


@dataclass(frozen=True)
class Vintage:
    """A complete, versioned input snapshot for one publication round."""

    year: int
    effective_on: str
    definitions_version: str
    allocations_version: str
    regions: tuple[Region, ...]
    allocations: tuple[Allocation, ...]
    tables: tuple[Table, ...]
    merge_groups: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "merge_groups",
            {
                group: tuple(targets)
                for group, targets in self.merge_groups.items()
            },
        )

    @property
    def region_map(self) -> dict[str, Region]:
        return {region.code: region for region in self.regions}

    @property
    def cells(self) -> tuple[Cell, ...]:
        return tuple(
            (allocation.region, allocation.target)
            for allocation in self.allocations
        )

    def with_tables(self, *tables: Table) -> "Vintage":
        """Return a copy with replacement tables, keeping all versions."""
        return replace(self, tables=tuple(tables))

    def with_versions(
        self,
        *,
        definitions_version: str | None = None,
        allocations_version: str | None = None,
    ) -> "Vintage":
        return replace(
            self,
            definitions_version=definitions_version
            or self.definitions_version,
            allocations_version=allocations_version
            or self.allocations_version,
        )


@dataclass(frozen=True)
class GeographicDefinition:
    """A code with the geography it denoted during a validity interval.

    Validity intervals are ``[valid_from, valid_to)``; an open ``valid_to``
    means the definition is still current.
    """

    code: str
    name: str
    valid_from: str
    valid_to: str | None
    kind: str
    version: str
