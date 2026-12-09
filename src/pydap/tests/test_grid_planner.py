"""Tests for the joint two-source grid subscription planner."""

from itertools import product as _cartesian

import pytest

from pydap.grid_planner import (
    CellResult,
    GridSource,
    InfeasiblePlan,
    Product,
    Rectangle,
    SubscriptionPlanner,
)


def _cells_in(lo, hi):
    return set(_cartesian(*[range(low, high + 1) for low, high in zip(lo, hi)]))


def make_source(name, axes, coordinates, values, **kwargs):
    defaults = dict(
        max_rectangle_cells=100,
        max_calls=100,
        cell_budget=100,
    )
    defaults.update(kwargs)
    return GridSource(name, axes, coordinates, values, **defaults)


class TestAxisOrderAndDuplicates:
    """Two grids order their axes differently and a station may be
    re-reported, occupying two physical positions in one grid."""

    def build_planner(self):
        axes = {"lat": (10, 20, 30), "lon": (40, 50)}
        calibrated = make_source(
            "cal",
            ("lat", "lon"),
            {"lat": (10, 20, 30), "lon": (40, 50)},
            {(i, j): 100 + 10 * i + j for i in range(3) for j in range(2)},
            calibration_priority=True,
        )
        # second source stores (lon, lat) and re-reports the station at
        # lat=20, so it physically appears at lat indices 1 and 2
        raw = make_source(
            "raw",
            ("lon", "lat"),
            {"lon": (40, 50), "lat": (10, 20, 20, 30)},
            {(j, i): 200 + 10 * i + j for j in range(2) for i in range(4)},
        )
        return SubscriptionPlanner(axes, [calibrated, raw])

    def test_product_axes_are_the_real_subscription_window_axes(self):
        planner = self.build_planner()
        planner.subscribe({"lat": slice(0, 2), "lon": slice(0, 2)})
        product = planner.plan()
        assert product.axes == {"lat": (10, 20), "lon": (40, 50)}

    def test_shared_cells_come_from_calibration_priority_source(self):
        planner = self.build_planner()
        planner.subscribe({"lat": slice(0, 2), "lon": slice(0, 2)})
        product = planner.plan()
        assert {cell.source for cell in product.cells.values()} == {"cal"}
        assert product.cells[(1, 0)].value == 110
        assert product.cells[(1, 0)].coordinate == (1, 0)

    def test_duplicate_station_positions_are_reported(self):
        planner = self.build_planner()
        # forbid the priority source from serving the re-reported station
        planner.sources["cal"].permitted = frozenset(
            (i, j) for i in (0, 2) for j in range(2)
        )
        planner.subscribe({"lat": slice(1, 2), "lon": slice(0, 2)})
        product = planner.plan()
        cell = product.cells[(1, 0)]
        assert cell.source == "raw"
        # lat=20 is stored twice in "raw"; the first position is read and
        # the second one is exposed as a duplicate, in (lon, lat) order
        assert cell.coordinate == (0, 1)
        assert cell.duplicates == ((0, 2),)
        assert cell.value == 210
        # the request rectangles follow the source's own axis order
        assert product.requests["raw"][0].axes == ("lon", "lat")

    def test_missing_first_duplicate_falls_back_to_second(self):
        planner = self.build_planner()
        planner.sources["cal"].permitted = frozenset()
        raw = planner.sources["raw"]
        raw.missing = frozenset({(0, 1)})
        planner.subscribe({"lat": slice(1, 2), "lon": slice(0, 1)})
        product = planner.plan()
        cell = product.cells[(1, 0)]
        assert cell.coordinate == (0, 2)
        assert cell.value == 220
        assert not cell.missing


class TestJointPlanning:
    """Planning each source on its own can spend the call slots the
    other source needs; the joint planner reserves them."""

    def build_planner(self):
        axes = {"x": tuple(range(7))}
        # x=0,1 exclusive to "cal"; x=5,6 exclusive to "raw"; 2..4 shared
        calibrated = make_source(
            "cal",
            ("x",),
            {"x": tuple(range(7))},
            {(i,): float(i) for i in range(7)},
            permitted=[(i,) for i in range(5)],
            calibration_priority=True,
            max_rectangle_cells=4,
            max_calls=1,
            cell_budget=4,
        )
        raw = make_source(
            "raw",
            ("x",),
            {"x": tuple(range(7))},
            {(i,): float(10 * i) for i in range(7)},
            permitted=[(i,) for i in range(2, 7)],
            max_rectangle_cells=4,
            max_calls=2,
            cell_budget=6,
        )
        return SubscriptionPlanner(axes, [calibrated, raw])

    def test_exclusive_cells_are_served_despite_greedy_pressure(self):
        planner = self.build_planner()
        planner.subscribe({"x": slice(0, 7)})
        product = planner.plan()
        # a greedy all-shared-on-priority plan would read 5 cells from
        # "cal", blowing its budget of 4 and leaving its exclusive cells
        # unservable; the joint plan keeps "cal" within its actual limits
        assert product.usage["cal"]["cells"] <= 4
        assert product.usage["cal"]["calls"] <= 1
        assert product.cells[(0,)].source == "cal"
        assert product.cells[(1,)].source == "cal"
        assert product.cells[(5,)].source == "raw"
        assert product.cells[(6,)].source == "raw"
        # shared cells the priority source cannot afford move to "raw"
        assert product.cells[(4,)].source == "raw"
        assert product.cells[(4,)].value == 40.0

    def test_product_requests_are_actual_rectangles_within_limits(self):
        planner = self.build_planner()
        planner.subscribe({"x": slice(0, 7)})
        product = planner.plan()
        for name, rectangles in product.requests.items():
            source = planner.sources[name]
            assert len(rectangles) <= source.max_calls
            for rect in rectangles:
                assert isinstance(rect, Rectangle)
                assert rect.cells <= source.max_rectangle_cells
                assert rect.axes == source.axes
        assert product.requests["cal"] == [
            Rectangle("cal", ("x",), ((0, 3),), 4)
        ]
        assert product.requests["raw"] == [
            Rectangle("raw", ("x",), ((4, 6),), 3)
        ]


class TestFewestRequestsTieBreak:
    """With the priority share maxed out, the plan minimizes requests."""

    def test_swap_reduces_total_requests(self):
        axes = {"x": tuple(range(5))}
        # x=0,2 exclusive to "cal"; x=4 exclusive to "raw"; x=1,3 shared
        calibrated = make_source(
            "cal",
            ("x",),
            {"x": tuple(range(5))},
            {(i,): float(i) for i in range(5)},
            permitted=[(0,), (1,), (2,), (3,)],
            calibration_priority=True,
            max_rectangle_cells=3,
            max_calls=2,
            cell_budget=3,
        )
        raw = make_source(
            "raw",
            ("x",),
            {"x": tuple(range(5))},
            {(i,): float(i) for i in range(5)},
            permitted=[(1,), (3,), (4,)],
            max_rectangle_cells=3,
            max_calls=2,
            cell_budget=3,
        )
        planner = SubscriptionPlanner(axes, [calibrated, raw])
        planner.subscribe({"x": slice(0, 5)})
        product = planner.plan()
        # best plan: cal reads [0..2] (one call), raw reads [3..4] (one
        # call); any other feasible split needs more requests
        total_calls = sum(len(r) for r in product.requests.values())
        assert total_calls == 2
        assert product.cells[(1,)].source == "cal"
        assert product.cells[(3,)].source == "raw"


class TestBudgetsAndOverlap:
    def test_overlapping_subscriptions_charged_once(self):
        axes = {"x": tuple(range(6))}
        source = make_source(
            "only",
            ("x",),
            {"x": tuple(range(6))},
            {(i,): float(i) for i in range(6)},
            cell_budget=6,
        )
        planner = SubscriptionPlanner(axes, [source])
        planner.subscribe({"x": slice(0, 4)})
        planner.subscribe({"x": slice(2, 6)})
        product = planner.plan()
        # the overlap (x=2,3) must not consume the budget twice:
        # 6 distinct cells fit exactly in the budget of 6
        assert len(product.cells) == 6
        assert product.usage["only"]["cells"] == 6

    def test_two_dimensional_overlap_split_across_sources(self):
        axes = {"lat": tuple(range(4)), "lon": tuple(range(4))}
        calibrated = make_source(
            "cal",
            ("lat", "lon"),
            {"lat": tuple(range(4)), "lon": tuple(range(4))},
            {(i, j): 1.0 for i in range(4) for j in range(4)},
            calibration_priority=True,
            max_rectangle_cells=4,
            max_calls=4,
            cell_budget=12,
        )
        raw = make_source(
            "raw",
            ("lon", "lat"),
            {"lon": tuple(range(4)), "lat": tuple(range(4))},
            {(j, i): 2.0 for i in range(4) for j in range(4)},
            max_rectangle_cells=4,
            max_calls=4,
            cell_budget=12,
        )
        planner = SubscriptionPlanner(axes, [calibrated, raw])
        planner.subscribe({"lat": slice(0, 3), "lon": slice(0, 3)})
        planner.subscribe({"lat": slice(1, 4), "lon": slice(1, 4)})
        product = planner.plan()
        # 14 distinct cells; the priority source reads as many as its
        # budget allows, the rest falls to the second source
        assert len(product.cells) == 14
        assert product.usage["cal"]["cells"] == 12
        assert product.usage["raw"]["cells"] == 2
        # rectangles only contain assigned cells: no source is over-read
        for name, rectangles in product.requests.items():
            source = planner.sources[name]
            covered = set()
            for rect in rectangles:
                assert rect.cells <= source.max_rectangle_cells
                for axis_range in rect.ranges:
                    assert axis_range[0] <= axis_range[1]
                lo = [r[0] for r in rect.ranges]
                hi = [r[1] for r in rect.ranges]
                for pos in _cells_in(lo, hi):
                    covered.add(pos)
            served = {
                cell.coordinate
                for cell in product.cells.values()
                if cell.source == name
            }
            assert covered == served

    def test_cell_budget_is_enforced(self):
        axes = {"x": tuple(range(6))}
        source = make_source(
            "only",
            ("x",),
            {"x": tuple(range(6))},
            {(i,): float(i) for i in range(6)},
            cell_budget=5,
        )
        planner = SubscriptionPlanner(axes, [source])
        planner.subscribe({"x": slice(0, 6)})
        with pytest.raises(InfeasiblePlan):
            planner.plan()


class TestMissingAndUncovered:
    def test_provider_missing_and_unsubscribed_cells_are_separate(self):
        axes = {"x": tuple(range(5))}
        source = make_source(
            "only",
            ("x",),
            {"x": tuple(range(5))},
            {(i,): float(i) for i in range(5) if i != 1},
            missing=[(1,)],
        )
        planner = SubscriptionPlanner(axes, [source])
        planner.subscribe({"x": slice(0, 3)})
        product = planner.plan()
        # provider truly lacks x=1: shown as missing, value None
        assert product.missing_cells == frozenset({(1,)})
        assert product.cells[(1,)].missing
        assert product.cells[(1,)].value is None
        # x=3,4 are outside every subscription: uncovered, not missing
        assert product.uncovered_cells == frozenset({(3,), (4,)})
        assert product.missing_cells.isdisjoint(product.uncovered_cells)


class TestInfeasible:
    def build_planner(self):
        axes = {"x": tuple(range(4))}
        calibrated = make_source(
            "cal",
            ("x",),
            {"x": tuple(range(4))},
            {(i,): float(i) for i in range(4)},
            permitted=[(0,), (1,)],
            calibration_priority=True,
            max_calls=2,
            max_rectangle_cells=2,
            cell_budget=2,
        )
        raw = make_source(
            "raw",
            ("x",),
            {"x": tuple(range(4))},
            {(i,): float(i) for i in range(4)},
            permitted=[(2,), (3,)],
            max_calls=2,
            max_rectangle_cells=2,
            cell_budget=2,
        )
        return SubscriptionPlanner(axes, [calibrated, raw])

    def test_unpermitted_cell_reports_stuck_cells_and_limits(self):
        planner = self.build_planner()
        planner.subscribe({"x": slice(0, 2)})
        product = planner.plan()
        # subscribe a window containing a cell no source may serve
        planner.sources["raw"].permitted = frozenset({(2,)})
        planner.subscribe({"x": slice(2, 4)})
        with pytest.raises(InfeasiblePlan) as excinfo:
            planner.plan()
        assert excinfo.value.stuck_cells == [(3,)]
        assert excinfo.value.limits["cal"]["max_calls"] == 2
        assert excinfo.value.limits["cal"]["cell_budget"] == 2
        assert excinfo.value.limits["raw"]["max_rectangle_cells"] == 2
        # the failed plan did not produce a product; the old one remains
        assert planner.product_ids == (product.id,)
        assert planner.get_product(product.id) is product

    def test_over_limit_source_is_not_over_read(self):
        planner = self.build_planner()
        planner.subscribe({"x": slice(0, 2)})
        product = planner.plan()
        # shrink the raw budget so its exclusive cells no longer fit
        planner.sources["raw"].cell_budget = 1
        planner.subscribe({"x": slice(2, 4)})
        with pytest.raises(InfeasiblePlan) as excinfo:
            planner.plan()
        assert excinfo.value.stuck_cells == [(2,), (3,)]
        assert excinfo.value.limits["raw"]["pending_cells"] == 2
        # nothing was read beyond the budgets and old products survive
        assert product.usage["cal"]["cells"] <= 2
        assert planner.get_product(product.id) is product
        with pytest.raises(KeyError):
            planner.get_product(product.id + 1)


class TestProductContents:
    def test_product_contains_only_permitted_cells(self):
        axes = {"x": tuple(range(3))}
        source = make_source(
            "only",
            ("x",),
            {"x": tuple(range(3))},
            {(i,): float(i) for i in range(3)},
            permitted=[(0,), (1,)],
        )
        planner = SubscriptionPlanner(axes, [source])
        planner.subscribe({"x": slice(0, 2)})
        product = planner.plan()
        assert isinstance(product, Product)
        assert set(product.cells) == {(0,), (1,)}
        assert all(isinstance(c, CellResult) for c in product.cells.values())

    def test_empty_subscription_raises(self):
        axes = {"x": tuple(range(3))}
        source = make_source(
            "only", ("x",), {"x": tuple(range(3))}, {(i,): float(i) for i in range(3)}
        )
        planner = SubscriptionPlanner(axes, [source])
        with pytest.raises(ValueError):
            planner.plan()

    def test_window_validation(self):
        axes = {"x": tuple(range(3))}
        source = make_source(
            "only", ("x",), {"x": tuple(range(3))}, {(i,): float(i) for i in range(3)}
        )
        planner = SubscriptionPlanner(axes, [source])
        with pytest.raises(KeyError):
            planner.subscribe({"y": slice(0, 1)})
        with pytest.raises(TypeError):
            planner.subscribe({"x": 1})
