"""Integer allocation solver for census redistribution.

The solver finds integer cell values (people counted in each
``old_region -> new_target`` cell) that simultaneously satisfy:

* exact yearbook row totals for every old region,
* exact or suppressed (ranged) totals from every published table,
  including target columns, parent/merge-group aggregates and single
  cells,
* the inclusive allocation share intervals attached to each cell.

It uses bounds propagation on linear sum constraints plus binary-split
backtracking, so runtime does not depend on the magnitude of the
population counts. Per-cell minima and maxima across *all* legal
solutions are derived with a binary search over a feasibility oracle.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from pycountry.census.model import (
    Allocation,
    Cell,
    Table,
    Total,
    Vintage,
)


@dataclass(frozen=True)
class Constraint:
    """``sum(cells)`` must lie in the inclusive interval ``[lo, hi]``."""

    name: str
    cells: tuple[Cell, ...]
    lo: int
    hi: int
    source: str
    table_id: str | None = None
    boundary_version: str | None = None
    total: Total | None = None

    def is_equality(self) -> bool:
        return self.lo == self.hi


@dataclass(frozen=True)
class ConflictingTotals:
    """Two published totals that cannot hold at the same time."""

    first: Constraint
    second: Constraint

    def describe(self) -> str:
        return (
            f"{self.first.source}: "
            f"[{self.first.lo}, {self.first.hi}] vs "
            f"{self.second.source}: "
            f"[{self.second.lo}, {self.second.hi}]"
        )


@dataclass
class Contradiction:
    """A concrete, reviewable set of conflicting restrictions.

    The cited :attr:`constraints` form an irreducible infeasible set:
    removing any single one of them makes the remaining system
    feasible. Every entry carries its source (yearbook region total,
    table id and boundary version, or allocation interval) so the
    original figures can be re-checked immediately.
    """

    constraints: list[Constraint]
    totals: list[Total]
    table_ids: tuple[str, ...]
    boundary_versions: tuple[str | None, ...]
    allocations: tuple[Allocation, ...]
    conflicting_pairs: tuple[ConflictingTotals, ...] = ()

    def describe(self) -> str:
        lines = [
            "No integer allocation satisfies the published figures.",
            "The following restrictions are jointly inconsistent "
            "(drop any one and the rest becomes feasible):",
        ]
        for constraint in self.constraints:
            if constraint.is_equality():
                interval = f"= {constraint.lo}"
            else:
                interval = f"in [{constraint.lo}, {constraint.hi}]"
            lines.append(
                f"  - {constraint.name} {interval}  [{constraint.source}]"
            )
        if self.conflicting_pairs:
            lines.append("Directly conflicting original totals:")
            for pair in self.conflicting_pairs:
                lines.append(f"  - {pair.describe()}")
        lines.append(
            f"Tables involved: {', '.join(self.table_ids)}; "
            f"boundary versions: {', '.join(map(str, self.boundary_versions))}."
        )
        return "\n".join(lines)


class InfeasibleError(ValueError):
    def __init__(self, contradiction: Contradiction) -> None:
        super().__init__(contradiction.describe())
        self.contradiction = contradiction


def _propagate(
    domains: dict[Cell, list[int]],
    constraints: list[Constraint],
) -> bool:
    """Apply bounds consistency until fixpoint. Return False on failure."""
    changed = True
    while changed:
        changed = False
        for constraint in constraints:
            while True:
                lows = sum(domains[cell][0] for cell in constraint.cells)
                highs = sum(domains[cell][1] for cell in constraint.cells)
                if highs < constraint.lo or lows > constraint.hi:
                    return False
                local_change = False
                for cell in constraint.cells:
                    cur_lo, cur_hi = domains[cell]
                    other_hi = highs - cur_hi
                    other_lo = lows - cur_lo
                    new_lo = max(cur_lo, constraint.lo - other_hi)
                    new_hi = min(cur_hi, constraint.hi - other_lo)
                    if new_lo > new_hi:  # pragma: no cover - defensive
                        # The aggregate check above already proves this
                        # cannot trigger; kept to guard future edits.
                        return False
                    if new_lo != cur_lo or new_hi != cur_hi:
                        domains[cell] = [new_lo, new_hi]
                        local_change = True
                        changed = True
                if not local_change:
                    break
    return True


def _search(
    domains: dict[Cell, list[int]],
    constraints: list[Constraint],
) -> dict[Cell, int] | None:
    domains = {cell: list(bounds) for cell, bounds in domains.items()}
    if not _propagate(domains, constraints):
        return None
    branched = next(
        (cell for cell, bounds in domains.items() if bounds[0] != bounds[1]),
        None,
    )
    if branched is None:
        return {cell: bounds[0] for cell, bounds in domains.items()}
    lo, hi = domains[branched]
    mid = (lo + hi) // 2
    for child in (
        {**domains, branched: [lo, mid]},
        {**domains, branched: [mid + 1, hi]},
    ):
        result = _search(child, constraints)
        if result is not None:
            return result
    return None


class Problem:
    """A built constraint system for one :class:`Vintage`."""

    def __init__(
        self,
        vintage: Vintage,
        *,
        tables: tuple[Table, ...] | None = None,
    ) -> None:
        self.vintage = vintage
        self.tables = tables if tables is not None else vintage.tables
        self._cells: tuple[Cell, ...] = vintage.cells
        self._regions = vintage.region_map
        self._base_domains = self._share_domains(vintage)
        self.constraints: list[Constraint] = []
        self._build_row_constraints(vintage)
        self._build_table_constraints(vintage, self.tables)

    # -- construction -----------------------------------------------------

    @staticmethod
    def _share_domains(vintage: Vintage) -> dict[Cell, list[int]]:
        domains: dict[Cell, list[int]] = {}
        for allocation in vintage.allocations:
            region = vintage.region_map[allocation.region]
            total_lo, total_hi = region.total_range
            share_lo, share_hi = allocation.share
            lower = math.ceil(share_lo * total_lo)
            upper = math.floor(share_hi * total_hi)
            if region.total_range[0] == region.total_range[1]:
                upper = min(upper, total_hi)
            domains[(allocation.region, allocation.target)] = [
                max(0, lower),
                max(0, upper),
            ]
        return domains

    def _build_row_constraints(self, vintage: Vintage) -> None:
        cells_by_region: dict[str, list[Cell]] = {}
        for cell in self._cells:
            cells_by_region.setdefault(cell[0], []).append(cell)
        for code, region in vintage.region_map.items():
            row = tuple(sorted(cells_by_region.get(code, ())))
            if not row:
                raise ValueError(
                    f"region {code!r} has a yearbook total but no allocations"
                )
            lo, hi = region.total_range
            constraint = Constraint(
                name=f"yearbook region total {code}",
                cells=row,
                lo=lo,
                hi=hi,
                source=f"yearbook total for {region.name!r}",
            )
            self.constraints.append(constraint)

    def _resolve_scope(self, total: Total) -> tuple[Cell, ...]:
        if total.cells is not None:
            scope = tuple(sorted(total.cells))
            missing = [cell for cell in scope if cell not in self._base_domains]
            if missing:
                raise ValueError(f"total references unknown cells: {missing}")
            return scope
        kind, key = total.kind, total.key
        if kind == "target":
            scope = tuple(cell for cell in self._cells if cell[1] == key)
        elif kind == "region":
            scope = tuple(cell for cell in self._cells if cell[0] == key)
        elif kind in ("parent", "group"):
            scope = self._resolve_aggregate(key)
        else:  # pragma: no cover - guarded by Total factories
            raise ValueError(f"unsupported total kind: {kind}")
        if not scope:
            raise ValueError(
                f"total {kind}:{key!r} does not cover any allocation cell"
            )
        return scope

    def _resolve_aggregate(self, key: str) -> tuple[Cell, ...]:
        members = self.vintage.merge_groups.get(key)
        if members is not None:
            member_set = set(members)
            return tuple(
                cell for cell in self._cells if cell[1] in member_set
            )
        child_regions = {
            region.code
            for region in self.vintage.regions
            if region.parent_code == key
        }
        if child_regions:
            return tuple(
                cell for cell in self._cells if cell[0] in child_regions
            )
        raise ValueError(f"unknown parent/merge group code: {key!r}")

    def _build_table_constraints(
        self,
        vintage: Vintage,
        tables: tuple[Table, ...],
    ) -> None:
        for table in tables:
            for total in table.totals:
                scope = self._resolve_scope(total)
                lo, hi = total.bounds
                source = (
                    f"table {table.table_id!r}"
                    f" (boundary {table.boundary_version!r})"
                    f" {total.kind} {total.key!r}"
                )
                if total.note:
                    source = f"{source} note={total.note!r}"
                constraint = Constraint(
                    name=f"{total.kind} total {total.key}",
                    cells=scope,
                    lo=lo,
                    hi=hi,
                    source=source,
                    table_id=table.table_id,
                    boundary_version=table.boundary_version,
                    total=total,
                )
                self.constraints.append(constraint)

    # -- solving ----------------------------------------------------------

    def _fresh_domains(self) -> dict[Cell, list[int]]:
        return {
            cell: list(bounds)
            for cell, bounds in self._base_domains.items()
        }

    def feasible(
        self,
        extra_bounds: dict[Cell, tuple[int, int]] | None = None,
        constraints: list[Constraint] | None = None,
    ) -> bool:
        return self.solve(extra_bounds, constraints) is not None

    def solve(
        self,
        extra_bounds: dict[Cell, tuple[int, int]] | None = None,
        constraints: list[Constraint] | None = None,
    ) -> dict[Cell, int] | None:
        domains = self._fresh_domains()
        for cell, (lo, hi) in (extra_bounds or {}).items():
            if cell not in domains:
                raise KeyError(f"unknown cell: {cell}")
            cur_lo, cur_hi = domains[cell]
            domains[cell] = [max(cur_lo, lo), min(cur_hi, hi)]
            if domains[cell][0] > domains[cell][1]:
                return None
        active = (
            self.constraints if constraints is None else constraints
        )
        return _search(domains, active)

    def propagated_domains(self) -> dict[Cell, tuple[int, int]]:
        domains = self._fresh_domains()
        if not _propagate(domains, self.constraints):
            return {}
        return {  # type: ignore[misc]
            cell: tuple(bounds) for cell, bounds in domains.items()
        }

    def cell_ranges(self) -> dict[Cell, tuple[int, int]]:
        """Minimum and maximum of each cell across all legal solutions."""
        if not self.feasible():
            raise InfeasibleError(self.explain_contradiction())
        domains = self.propagated_domains()
        result: dict[Cell, tuple[int, int]] = {}
        for cell, (lo, hi) in domains.items():
            if lo == hi:
                result[cell] = (lo, hi)
                continue
            minimum = self._extremum(cell, lo, hi, minimize=True)
            maximum = self._extremum(cell, lo, hi, minimize=False)
            result[cell] = (minimum, maximum)
        return result

    def _extremum(
        self,
        cell: Cell,
        lo: int,
        hi: int,
        *,
        minimize: bool,
    ) -> int:
        low, high = lo, hi
        best = lo if minimize else hi
        while low <= high:
            mid = (low + high) // 2
            if minimize:
                if self.feasible({cell: (0, mid)}):
                    best = mid
                    high = mid - 1
                else:
                    low = mid + 1
            else:
                upper = self._base_domains[cell][1]
                if self.feasible({cell: (mid, upper)}):
                    best = mid
                    low = mid + 1
                else:
                    high = mid - 1
        return best

    def fixed_cells(self) -> dict[Cell, int]:
        return {
            cell: bounds[0]
            for cell, bounds in self.cell_ranges().items()
            if bounds[0] == bounds[1]
        }

    # -- contradiction analysis ------------------------------------------

    def explain_contradiction(self) -> Contradiction:
        """Return a greedy irreducible infeasible set of constraints."""
        if self.feasible():
            raise ValueError("the constraint system is feasible")
        # Pairwise conflicts are computed against the full constraint set:
        # a greedy IIS can legitimately collapse to a single constraint when
        # that constraint already breaks the share-derived cell domains, but
        # the reviewer still needs every pair of original table totals that
        # cannot hold jointly.
        conflicting_pairs = tuple(
            ConflictingTotals(first, second)
            for index, first in enumerate(self.constraints)
            for second in self.constraints[index + 1 :]
            if not self.feasible(constraints=[first, second])
        )
        active = list(self.constraints)
        for constraint in list(self.constraints):
            trial = [c for c in active if c is not constraint]
            if not self.feasible(constraints=trial):
                active = trial
        cited_totals = [
            constraint.total
            for constraint in active
            if constraint.total is not None
        ]
        involved_cells = {cell for c in active for cell in c.cells}
        involved_allocations = tuple(
            allocation
            for allocation in self.vintage.allocations
            if (allocation.region, allocation.target) in involved_cells
        )
        evidence = list(active)
        for pair in conflicting_pairs:
            evidence.extend((pair.first, pair.second))
        table_ids = tuple(
            dict.fromkeys(
                c.table_id for c in evidence if c.table_id is not None
            )
        )
        boundary_versions = tuple(
            dict.fromkeys(
                c.boundary_version
                for c in evidence
                if c.boundary_version is not None
            )
        )
        return Contradiction(
            constraints=active,
            totals=cited_totals,
            table_ids=table_ids,
            boundary_versions=boundary_versions,
            allocations=involved_allocations,
            conflicting_pairs=conflicting_pairs,
        )

    def check_solution(
        self,
        solution: dict[Cell, int],
    ) -> list[str]:
        """Return human-readable violations; an empty list means valid."""
        violations: list[str] = []
        for cell, value in solution.items():
            if not isinstance(value, int) or value < 0:
                violations.append(f"{cell}: value must be a non-negative int")
                continue
            lo, hi = self._base_domains[cell]
            if not (lo <= value <= hi):
                violations.append(
                    f"{cell}: {value} outside share-derived domain [{lo}, {hi}]"
                )
        for constraint in self.constraints:
            total = sum(solution.get(cell, 0) for cell in constraint.cells)
            if not (constraint.lo <= total <= constraint.hi):
                violations.append(
                    f"{constraint.name}: sums to {total}, required "
                    f"[{constraint.lo}, {constraint.hi}] ({constraint.source})"
                )
        return violations

    def require_feasible(self) -> dict[Cell, int]:
        solution = self.solve()
        if solution is None:
            raise InfeasibleError(self.explain_contradiction())
        return solution
