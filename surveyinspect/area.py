"""Whole-window inspection: exact arrangement, group-count areas, point query.

The window is partitioned by every rectangle boundary into a rational grid of
half-open atomic cells.  Coordinate compression means the cost scales with the
number of ledger boundaries (``O(R^2)`` cells worst case), not with the number
of integer coordinate units spanned.

For each cell the lower-left corner is a faithful representative of the whole
half-open cell: every compressed coordinate is an edge of some half-open
region, so membership of every ledger rectangle is constant across
``[xs[i], xs[i+1]) x [ys[j], ys[j+1])`` and equals membership at
``(xs[i], ys[j])``.  Boundary *points* themselves are handled separately by
:func:`inspect_point` (and by the route atom builder), which is why the
``x = 9`` / ``x = 7`` / ``x = 6`` edge cases are reported correctly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from .catalog import RtreeCatalog
from .geometry import Edge, Point, Q, Rect, sorted_unique
from .matching import Matching, maximum_matching
from .model import Ledger


@dataclass(frozen=True)
class Cell:
    rect: Rect
    representative: Point
    groups: int
    matching: Matching
    active_edges: tuple[Edge, ...]


@dataclass(frozen=True)
class PairInfo:
    edge: Edge
    construction_id: str
    acceptance_id: str
    construction_rect: dict
    acceptance_rect: dict
    permission_regions: list[dict]
    revocation_regions: list[dict]
    co_coverage_rect: dict | None
    allowed_rects: list[dict]

    def to_json(self) -> dict:
        from .report import jsonable

        return jsonable(self)


@dataclass
class WindowReport:
    scenario: str | None
    window: Rect
    xs: list[Q]
    ys: list[Q]
    cells: list[Cell]
    area_by_groups: dict[int, Q]
    catalog_stats: dict[str, int] = field(default_factory=dict)
    rtree_order_candidates: list[str] = field(default_factory=list)
    rtree_permission_candidates: list[list[str]] = field(default_factory=list)

    def max_groups(self) -> int:
        return max(self.area_by_groups, default=0)

    def area_of_groups(self, groups: int) -> Q:
        return self.area_by_groups.get(groups, Fraction(0))

    def cells_for_groups(self, groups: int) -> list[Cell]:
        return [cell for cell in self.cells if cell.groups == groups]

    def group_grid(self) -> dict[tuple[int, int], int]:
        grid: dict[tuple[int, int], int] = {}
        for cell in self.cells:
            i = self.xs.index(cell.rect.x0)
            j = self.ys.index(cell.rect.y0)
            grid[(i, j)] = cell.groups
        return grid

    def merged_bands(self, groups: int) -> list[Rect]:
        """Merge neighbouring atomic cells with the same group count."""
        nx = len(self.xs) - 1
        ny = len(self.ys) - 1
        grid = self.group_grid()
        runs: list[Rect] = []
        for j in range(ny):
            i = 0
            while i < nx:
                current = grid[(i, j)]
                start = i
                while i + 1 < nx and grid[(i + 1, j)] == current:
                    i += 1
                if current == groups:
                    runs.append(
                        Rect(self.xs[start], self.ys[j], self.xs[i + 1], self.ys[j + 1])
                    )
                i += 1

        # Merge vertically stacked runs that share the exact x interval.
        merged: list[Rect] = []
        used = [False] * len(runs)
        for index, run in enumerate(runs):
            if used[index]:
                continue
            merged_run = run
            used[index] = True
            changed = True
            while changed:
                changed = False
                for other_index, other in enumerate(runs):
                    if used[other_index]:
                        continue
                    same_x = (merged_run.x0, merged_run.x1) == (other.x0, other.x1)
                    adjacent_y = merged_run.y1 == other.y0 or other.y1 == merged_run.y0
                    if same_x and adjacent_y:
                        merged_run = Rect(
                            min(merged_run.x0, other.x0),
                            min(merged_run.y0, other.y0),
                            max(merged_run.x1, other.x1),
                            max(merged_run.y1, other.y1),
                        )
                        used[other_index] = True
                        changed = True
            merged.append(merged_run)
        return sorted(merged, key=lambda r: (r.x0, r.y0, r.x1, r.y1))

    def canonical_matching_for_groups(self, groups: int) -> Matching | None:
        for cell in self.cells:
            if cell.groups == groups:
                return cell.matching
        return None

    def to_json(self) -> dict:
        from .report import jsonable

        return jsonable(self)


@dataclass
class PointReport:
    scenario: str | None
    point: Point
    window: Rect | None
    inside_window: bool
    coverage: dict[str, bool]
    active_orders: dict[str, list[str]]
    rtree_order_candidates: list[str]
    active_edges: tuple[Edge, ...]
    groups: int
    matching: Matching
    pair_details: list[PairInfo]

    def to_json(self) -> dict:
        from .report import jsonable

        return jsonable(self)


def _boundary_coordinates(ledger: Ledger, window: Rect) -> tuple[list[Q], list[Q]]:
    xs: set[Q] = {window.x0, window.x1}
    ys: set[Q] = {window.y0, window.y1}

    def add_rect(rect: Rect) -> None:
        for coordinate in (rect.x0, rect.x1):
            if window.x0 <= coordinate <= window.x1:
                xs.add(coordinate)
        for coordinate in (rect.y0, rect.y1):
            if window.y0 <= coordinate <= window.y1:
                ys.add(coordinate)

    for order in ledger.orders.values():
        add_rect(order.rect)
    for permission in ledger.permissions:
        add_rect(permission.region if permission.region is not None else window)
    for revocation in ledger.revocations:
        add_rect(revocation.region)
    return sorted_unique(xs), sorted_unique(ys)


def describe_pair(ledger: Ledger, edge: Edge) -> PairInfo:
    a, b = edge
    order_a = ledger.orders[a]
    order_b = ledger.orders[b]
    co_coverage = order_a.rect.intersection(order_b.rect)
    permission_regions: list[dict] = []
    allowed_rects: list[dict] = []
    for permission in ledger.permissions_for(edge):
        region = permission.region
        if region is None:
            permission_regions.append({"unrestricted": True})
            effective = co_coverage
        else:
            permission_regions.append(region.to_json())
            effective = region.intersection(order_a.rect)
            if effective is not None:
                effective = effective.intersection(order_b.rect)
        if effective is not None:
            allowed_rects.append(effective.to_json())
    revocation_regions = [rev.region.to_json() for rev in ledger.revocations_for(edge)]
    return PairInfo(
        edge=edge,
        construction_id=a,
        acceptance_id=b,
        construction_rect=order_a.rect.to_json(),
        acceptance_rect=order_b.rect.to_json(),
        permission_regions=permission_regions,
        revocation_regions=revocation_regions,
        co_coverage_rect=co_coverage.to_json() if co_coverage else None,
        allowed_rects=allowed_rects,
    )


def inspect_window(
    ledger: Ledger,
    window: Rect,
    scenario: str | None = None,
    catalog: RtreeCatalog | None = None,
) -> WindowReport:
    """Query the whole window through the Rtree entry and build area stats."""
    if catalog is None:
        catalog = RtreeCatalog(ledger, window)

    rtree_order_hits = sorted(catalog.order_ids_intersecting(window))
    rtree_perm_hits = [
        list(permission.edge) for permission in catalog.permissions_intersecting(window)
    ]

    xs, ys = _boundary_coordinates(ledger, window)
    cells: list[Cell] = []
    area_by_groups: dict[int, Q] = {}

    for i in range(len(xs) - 1):
        for j in range(len(ys) - 1):
            cell_rect = Rect(xs[i], ys[j], xs[i + 1], ys[j + 1])
            representative: Point = (xs[i], ys[j])
            edges = catalog.active_edges_at(representative)
            groups, matching = maximum_matching(edges)
            cells.append(
                Cell(
                    rect=cell_rect,
                    representative=representative,
                    groups=groups,
                    matching=matching,
                    active_edges=tuple(sorted(edges)),
                )
            )
            area_by_groups[groups] = (
                area_by_groups.get(groups, Fraction(0)) + cell_rect.area()
            )

    return WindowReport(
        scenario=scenario,
        window=window,
        xs=xs,
        ys=ys,
        cells=cells,
        area_by_groups=dict(sorted(area_by_groups.items())),
        catalog_stats=catalog.stats(),
        rtree_order_candidates=rtree_order_hits,
        rtree_permission_candidates=rtree_perm_hits,
    )


def inspect_point(
    ledger: Ledger,
    point: Point,
    window: Rect | None = None,
    scenario: str | None = None,
    catalog: RtreeCatalog | None = None,
) -> PointReport:
    """Exact point query; boundary inclusion follows the half-open convention."""
    domain = window
    if domain is None:
        all_rects = [order.rect for order in ledger.orders.values()]
        if all_rects:
            domain = Rect(
                min(r.x0 for r in all_rects),
                min(r.y0 for r in all_rects),
                max(r.x1 for r in all_rects),
                max(r.y1 for r in all_rects),
            )
        else:  # pragma: no cover - empty ledger
            domain = Rect(0, 0, 1, 1)

    if catalog is None:
        catalog = RtreeCatalog(ledger, domain)

    inside = window.contains(point) if window is not None else True
    coverage = {oid: order.rect.contains(point) for oid, order in ledger.orders.items()}
    rtree_candidates = catalog.raw_order_candidates_at(point)
    edges = catalog.active_edges_at(point)
    groups, matching = maximum_matching(edges)
    details = [describe_pair(ledger, edge) for edge in matching]

    return PointReport(
        scenario=scenario,
        point=point,
        window=window,
        inside_window=inside,
        coverage=coverage,
        active_orders=ledger.active_orders(point),
        rtree_order_candidates=sorted(rtree_candidates),
        active_edges=tuple(sorted(edges)),
        groups=groups,
        matching=matching,
        pair_details=details,
    )
