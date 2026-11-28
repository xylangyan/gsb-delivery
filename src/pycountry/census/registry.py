"""Versioned publication registry.

A :class:`CensusRegistry` keeps every publication round side by side.
Each publication freezes the vintage (region definitions, allocation
intervals and the tables actually incorporated), so an older release
can always be revisited with the geography and allocation version it
was built on -- including when a code has since been reused for a
different geography.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pycountry

from pycountry.census.model import (
    Cell,
    GeographicDefinition,
    Table,
    Vintage,
)
from pycountry.census.solver import InfeasibleError, Problem


@dataclass(frozen=True)
class PublishedCell:
    """The public verdict for one allocation cell."""

    region: str
    target: str
    fixed: bool
    value: int | None
    bounds: tuple[int, int] | None

    @property
    def cell(self) -> Cell:
        return self.region, self.target


@dataclass(frozen=True)
class Publication:
    """One released allocation result and everything needed to audit it."""

    publication_id: str
    created_at: str
    vintage: Vintage
    cells: tuple[PublishedCell, ...]
    representative_solution: dict[Cell, int]
    reconciliation: dict[str, int]
    included_tables: tuple[str, ...]
    supersedes: str | None
    status: str

    @property
    def fixed_cells(self) -> tuple[PublishedCell, ...]:
        return tuple(cell for cell in self.cells if cell.fixed)

    @property
    def ranged_cells(self) -> tuple[PublishedCell, ...]:
        return tuple(cell for cell in self.cells if not cell.fixed)

    def lookup(self, region: str, target: str) -> PublishedCell:
        for cell in self.cells:
            if cell.region == region and cell.target == target:
                return cell
        raise KeyError(f"no published cell for {region}->{target}")

    def provenance(self) -> dict[str, str | tuple[str, ...]]:
        return {
            "year": self.vintage.year,
            "effective_on": self.vintage.effective_on,
            "definitions_version": self.vintage.definitions_version,
            "allocations_version": self.vintage.allocations_version,
            "included_tables": self.included_tables,
            "supersedes": self.supersedes or "",
            "created_at": self.created_at,
        }


class CensusRegistry:
    def __init__(self) -> None:
        self._publications: dict[str, Publication] = {}
        self._order: list[str] = []
        self._definitions: list[GeographicDefinition] = []

    # -- geographic definitions and code reuse ---------------------------

    def add_definition(self, definition: GeographicDefinition) -> None:
        for existing in self._definitions:
            if existing.code != definition.code:
                continue
            if self._intervals_overlap(existing, definition):
                raise ValueError(
                    f"code {definition.code!r} has overlapping validity "
                    f"intervals: {existing.valid_from}..{existing.valid_to} "
                    f"vs {definition.valid_from}..{definition.valid_to}"
                )
        self._definitions.append(definition)

    @staticmethod
    def _intervals_overlap(
        first: GeographicDefinition,
        second: GeographicDefinition,
    ) -> bool:
        first_to = first.valid_to or "9999-12-31"
        second_to = second.valid_to or "9999-12-31"
        return first.valid_from < second_to and second.valid_from < first_to

    def resolve_code(self, code: str, on_date: str) -> GeographicDefinition:
        """Return the geography ``code`` denoted on ``on_date`` (ISO date).

        Half-open intervals ``[valid_from, valid_to)`` make reused codes
        unambiguous: the definition in force on the given date wins.
        """
        candidates = [
            definition
            for definition in self._definitions
            if definition.code == code
            and definition.valid_from <= on_date
            and (definition.valid_to is None or on_date < definition.valid_to)
        ]
        if not candidates:
            known = [
                definition
                for definition in self._definitions
                if definition.code == code
            ]
            raise LookupError(
                f"code {code!r} has no definition in force on {on_date}; "
                f"known intervals: "
                f"{[(d.valid_from, d.valid_to, d.name) for d in known]}"
            )
        if len(candidates) > 1:  # pragma: no cover - guarded on insertion
            raise RuntimeError(f"overlapping definitions for {code!r}")
        return candidates[0]

    def name_for_code(self, code: str, on_date: str | None = None) -> str:
        """Resolve a display name.

        With ``on_date`` the historical definition registered for the
        code's validity interval is used. Without a date the ordinary,
        current-code lookup against pycountry is performed, so existing
        business behaviour is unchanged.
        """
        if on_date is not None:
            return self.resolve_code(code, on_date).name
        subdivision = pycountry.subdivisions.get(code=code)
        if subdivision is not None:
            return subdivision.name
        country = pycountry.countries.get(alpha_2=code)
        if country is not None:
            return country.name
        raise LookupError(f"no current pycountry entry for code {code!r}")

    # -- publications -----------------------------------------------------

    def publish(
        self,
        vintage: Vintage,
        *,
        publication_id: str,
        created_at: str | None = None,
        include_tables: tuple[str, ...] | None = None,
        supersedes: str | None = None,
        status: str = "published",
    ) -> Publication:
        if publication_id in self._publications:
            raise ValueError(
                f"publication id {publication_id!r} already exists"
            )
        tables = self._select_tables(vintage, include_tables)
        problem = Problem(vintage, tables=tables)
        solution = problem.solve()
        if solution is None:
            raise InfeasibleError(problem.explain_contradiction())
        ranges = problem.cell_ranges()
        cells = tuple(
            self._publish_cell(cell, bounds)
            for cell, bounds in sorted(ranges.items())
        )
        reconciliation = {
            constraint.name: sum(
                solution.get(cell, 0) for cell in constraint.cells
            )
            for constraint in problem.constraints
        }
        publication = Publication(
            publication_id=publication_id,
            created_at=created_at or date.today().isoformat(),
            vintage=vintage,
            cells=cells,
            representative_solution=solution,
            reconciliation=reconciliation,
            included_tables=tuple(table.table_id for table in tables),
            supersedes=supersedes,
            status=status,
        )
        self._publications[publication_id] = publication
        self._order.append(publication_id)
        return publication

    @staticmethod
    def _select_tables(
        vintage: Vintage,
        include_tables: tuple[str, ...] | None,
    ) -> tuple[Table, ...]:
        if include_tables is None:
            return vintage.tables
        available = {table.table_id: table for table in vintage.tables}
        missing = [
            table_id
            for table_id in include_tables
            if table_id not in available
        ]
        if missing:
            raise KeyError(f"unknown table ids: {missing}")
        return tuple(available[table_id] for table_id in include_tables)

    @staticmethod
    def _publish_cell(
        cell: Cell,
        bounds: tuple[int, int],
    ) -> PublishedCell:
        region, target = cell
        lower, upper = bounds
        if lower == upper:
            return PublishedCell(
                region=region,
                target=target,
                fixed=True,
                value=lower,
                bounds=None,
            )
        return PublishedCell(
            region=region,
            target=target,
            fixed=False,
            value=None,
            bounds=(lower, upper),
        )

    def get_publication(self, publication_id: str) -> Publication:
        try:
            return self._publications[publication_id]
        except KeyError:
            raise KeyError(f"unknown publication {publication_id!r}") from None

    def publications_for_year(self, year: int) -> tuple[Publication, ...]:
        return tuple(
            self._publications[publication_id]
            for publication_id in self._order
            if self._publications[publication_id].vintage.year == year
        )

    def previous_publication(
        self,
        publication_id: str,
    ) -> Publication | None:
        """The release immediately before the given one, if any."""
        try:
            index = self._order.index(publication_id)
        except ValueError:
            raise KeyError(
                f"unknown publication {publication_id!r}"
            ) from None
        if index == 0:
            return None
        return self._publications[self._order[index - 1]]

    def __len__(self) -> int:
        return len(self._publications)

    def __iter__(self):
        return iter(self._publications[key] for key in self._order)
