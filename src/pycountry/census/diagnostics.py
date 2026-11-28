"""Diagnostics for independently rounded, tidy-looking allocations.

Rounding every old region's fractional shares on its own produces rows
that each sum to the published region total, so the resulting new map
looks regular. The target columns can nevertheless be off by a person
because the rounding losses and gains never cancel across regions.
These helpers reproduce that naive map and quantify the drift against
the visible totals.
"""

from __future__ import annotations

from dataclasses import dataclass

from pycountry.census.model import Cell, Vintage
from pycountry.census.solver import Problem


@dataclass(frozen=True)
class DriftEntry:
    """One visible total that the naive rounded map fails to match."""

    name: str
    source: str
    published_bounds: tuple[int, int]
    rounded_sum: int

    @property
    def delta(self) -> int:
        lo, hi = self.published_bounds
        if self.rounded_sum < lo:
            return self.rounded_sum - lo
        if self.rounded_sum > hi:
            return self.rounded_sum - hi
        return 0


def naive_independent_rounding(vintage: Vintage) -> dict[Cell, int]:
    """Round each region independently with the largest-remainder rule.

    Fractional expectations use the midpoint of every allocation share
    interval. Each region's row is forced to sum to its exact yearbook
    total, which is exactly why cross-region column totals can drift.
    """
    allocations_by_region: dict[str, list] = {}
    for allocation in vintage.allocations:
        allocations_by_region.setdefault(allocation.region, []).append(
            allocation
        )
    solution: dict[Cell, int] = {}
    for region_code, allocations in allocations_by_region.items():
        region = vintage.region_map[region_code]
        total = region.total
        if not isinstance(total, int):
            raise ValueError(
                f"region {region_code!r} has a suppressed total; "
                "independent rounding needs an exact yearbook total"
            )
        expectations = []
        for allocation in allocations:
            share_lo, share_hi = allocation.share
            midpoint = (share_lo + share_hi) / 2
            expectations.append(
                (allocation, midpoint * total)
            )
        floors = {
            (allocation.region, allocation.target): int(value)
            for allocation, value in expectations
        }
        remainder = total - sum(floors.values())
        order = sorted(
            expectations,
            key=lambda item: item[1] - int(item[1]),
            reverse=True,
        )
        for allocation, _ in order[:remainder]:
            floors[(allocation.region, allocation.target)] += 1
        solution.update(floors)
    return solution


def rounding_drift(
    problem: Problem,
    solution: dict[Cell, int] | None = None,
) -> list[DriftEntry]:
    """List visible totals violated by independent per-region rounding."""
    if solution is None:
        solution = naive_independent_rounding(problem.vintage)
    drift: list[DriftEntry] = []
    for constraint in problem.constraints:
        rounded_sum = sum(solution.get(cell, 0) for cell in constraint.cells)
        if not (constraint.lo <= rounded_sum <= constraint.hi):
            drift.append(
                DriftEntry(
                    name=constraint.name,
                    source=constraint.source,
                    published_bounds=(constraint.lo, constraint.hi),
                    rounded_sum=rounded_sum,
                )
            )
    return drift
