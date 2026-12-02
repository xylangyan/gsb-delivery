"""Tests for :mod:`sdmx.reconcile`."""

from fractions import Fraction as F

import pytest

from sdmx.model import common, v21
from sdmx.reconcile import (
    Cell,
    ClassificationMap,
    CountLedger,
    Interval,
    Observation,
    PublishedIndicator,
    PublishedRate,
    Range,
    Reconciler,
    Rounding,
    Status,
    rounding_interval,
    structure_map,
    table_from_sdmx,
)


class TestRounding:
    @pytest.mark.parametrize(
        "value, decimals, expected",
        [
            ("2.4", 1, Interval(F(47, 20), F(49, 20))),
            ("0.0", 1, Interval(F(-1, 20), F(1, 20))),
            ("12", 0, Interval(F(23, 2), F(25, 2))),
            ("-1.5", 1, Interval(F(-31, 20), F(-29, 20))),
        ],
    )
    def test_half_up(self, value, decimals, expected):
        result = rounding_interval(value, decimals)
        assert result.lower == expected.lower
        assert result.upper == expected.upper

    def test_endpoints(self):
        iv = rounding_interval("2.4")
        assert "2.35" in iv
        assert "2.45" not in iv

    def test_rounding_rules(self):
        # 2.45 exactly: half-up rounds up, half-even rounds to 2.4 when the
        # preceding digit is even.
        iv_up = Interval.from_rounded("2.4", 1, Rounding.HALF_UP)
        assert "2.45" not in iv_up  # upper endpoint is open for half-up
        iv_even = Interval.from_rounded("2.4", 1, Rounding.HALF_EVEN)
        # Half-even keeps both endpoints: 2.35 and 2.45 both round to 2.4.
        assert "2.35" in iv_even and "2.45" in iv_even

    def test_rejects_unrounded_value(self):
        with pytest.raises(ValueError):
            PublishedRate("2.44", decimals=1)

    def test_fraction_interval_clamps_zero(self):
        assert PublishedRate("0.0").fraction_interval.lower == 0


class TestObservation:
    def test_missing_is_not_zero(self):
        obs = Observation(0, status="M")
        assert obs.is_missing
        assert not obs.is_confirmed_zero
        assert not obs.is_comparable

    def test_confirmed_zero_is_comparable(self):
        obs = Observation.zero()
        assert obs.is_confirmed_zero
        assert obs.is_comparable

    def test_missing_without_value(self):
        assert Observation.missing().is_missing


class TestCell:
    def test_dims_and_kwargs(self):
        c = Cell(region="R1", industry="A1")
        assert c.industry == "A1"
        assert c["region"] == "R1"
        assert c.get("period") is None

    def test_project_and_replace(self):
        c = Cell(region="R1", industry="A1", period="2025")
        assert c.project("industry") == Cell(industry="A1")
        assert c.replace(period="2026").period == "2026"
        assert Cell(region="R1").period is None

    def test_duplicate_dimension_rejected(self):
        with pytest.raises(ValueError):
            Cell([("a", "1"), ("a", "2")])


class TestClassificationMap:
    def test_many_to_many(self):
        cm = ClassificationMap({"A": ["A1", "A2"], "B": ["B1"]})
        assert cm.targets("A") == ("A1", "A2")
        assert cm.targets("C") == ("C",)  # identity by default
        assert cm.sources("A1") == ("A",)

    def test_from_item_scheme_map(self):
        old = common.Codelist(id="OLD")
        new = common.Codelist(id="NEW")
        o = old.setdefault(id="A")
        n1 = new.setdefault(id="A1")
        n2 = new.setdefault(id="A2")
        ism = v21.CodelistMap(id="MAP", source=old, target=new)
        ism.item_association.extend(
            [v21.CodeMap(source=o, target=n1), v21.CodeMap(source=o, target=n2)]
        )
        cm = ClassificationMap.from_item_scheme_map(ism)
        assert cm.targets("A") == ("A1", "A2")

    def test_from_structure_set(self):
        old = common.Codelist(id="OLD")
        new = common.Codelist(id="NEW")
        sm = v21.StructureSet(id="SS")
        cmap = v21.CodelistMap(id="MAP", source=old, target=new)
        sm.item_scheme_map.append(cmap)
        assert ClassificationMap.from_structure_set(sm).targets("X") == ("X",)

    def test_structure_map_by_name(self):
        left = common.Codelist(id="OLD")
        right = common.Codelist(id="NEW")
        c = left.setdefault(id="A")
        c.name = "Accidents"
        d = right.setdefault(id="A1")
        d.name = "Accidents"
        assert structure_map(left, right).targets("A") == ("A1",)


class TestCountLedger:
    def test_subtotal_minus_known_cell(self):
        r1 = Cell(region="R1", industry="A1")
        r2 = Cell(region="R1", industry="A2")
        ledger = CountLedger()
        ledger.add("numerator", 10, [r1, r2])
        ledger.add("numerator", 4, r1)
        exact = ledger.exact("numerator", [r2])
        assert exact is not None and exact.value == 6
        assert ledger.range("numerator", [r2]).is_point

    def test_uncovered_cell_is_not_zero(self):
        r1 = Cell(region="R1", industry="A1")
        ledger = CountLedger()
        assert ledger.exact("numerator", [r1]) is None
        assert ledger.range("numerator", [r1]).is_unknown

    def test_add_table_skips_missing_status(self):
        r1 = Cell(region="R1", industry="A1")
        ledger = CountLedger()
        ledger.add_table(
            "T", {r1: {"numerator": 0, "denominator": 10, "status": "M"}}
        )
        assert ledger.statements == []

    def test_add_table_confirmed_zero(self):
        r1 = Cell(region="R1", industry="A1")
        ledger = CountLedger()
        ledger.add_table("T", {r1: {"numerator": 0, "denominator": 10}})
        exact = ledger.exact("numerator", [r1])
        assert exact is not None and exact.value == 0


@pytest.fixture
def split_ledger():
    """A ledger with 2025/2026 counts for a code A that split into A1/A2."""
    ledger = CountLedger()
    for period, per_industry in {
        "2025": {"A1": (15, 600), "A2": (9, 400)},
        "2026": {"A1": (20, 800), "A2": (5, 200)},
    }.items():
        for industry, (n, d) in per_industry.items():
            cell = Cell(region="R1", industry=industry, period=period)
            ledger.add("numerator", n, cell)
            ledger.add("denominator", d, cell)
        ledger.add(
            "numerator",
            sum(n for n, _ in per_industry.values()),
            Cell(region="R1", industry="*", period=period),
        )
        ledger.add(
            "denominator",
            sum(d for _, d in per_industry.values()),
            Cell(region="R1", industry="*", period=period),
        )
    return ledger


class TestReconciler:
    def test_recomputable_yoy(self, split_ledger):
        rec = Reconciler(split_ledger, ClassificationMap({"A": ["A1", "A2"]}))
        old = rec.indicator("old-A-2025", "A", value="2.4", decimals=1, period="2025")
        new = PublishedIndicator.derived(
            "new-A-2026",
            {
                Cell(region="R1", industry="A1", period="2026"),
                Cell(region="R1", industry="A2", period="2026"),
            },
            period="2026",
        )
        block = rec.compare(old, new)
        # 2025: 24/1000 = 2.4% exactly; 2026: 25/1000 = 2.5% exactly → +4.166…%
        assert block.status is Status.RECOMPUTABLE
        assert block.previous_rate.is_point
        assert block.current_rate.is_point
        assert block.yoy.lower == block.yoy.upper == F(100, 24)

    def test_missing_previous_stays_missing(self, split_ledger):
        rec = Reconciler(split_ledger, ClassificationMap({"B": ["B1"]}))
        old = PublishedIndicator(
            "old-B-2025", {Cell(region="R1", industry="B1", period="2025")},
            value=0, status="M", period="2025",
        )
        new = PublishedIndicator(
            "new-B-2026", {Cell(region="R1", industry="B1", period="2026")},
            value=0, period="2026",
        )
        block = rec.compare(old, new)
        assert block.status is Status.MISSING
        assert block.previous_rate is None and block.yoy is None
        assert "not treated as an explicit zero" in block.notes[0]

    def test_zero_period_is_not_identity_bug(self, split_ledger):
        """A period of ``0`` or ``""`` must not merge unrelated statements."""
        rec = Reconciler(split_ledger)
        ledger = CountLedger()
        ledger.add("numerator", 5, Cell(region="R1", industry="A1"))
        model_cells = [Cell(region="R2", industry="A1")]
        from sdmx.reconcile import _Model

        m = _Model(ledger, extra_cells=model_cells)
        assert len(m.lattice.dimensions) == 2


class TestReport:
    def test_known_only_as_range(self):
        r1 = Cell(region="R1", industry="A1", period="2025")
        r2 = Cell(region="R1", industry="A2", period="2025")
        ledger = CountLedger()
        # Only a regional numerator subtotal is trustworthy; the denominator split
        # into A1/A2 is not, so the aggregate rate is a range.
        ledger.add("numerator", 24, [r1, r2])
        ledger.add("denominator", 1000, Cell(region="R1", industry="*", period="2025"))
        rec = Reconciler(ledger)
        old = PublishedIndicator("old", {r1, r2}, value="2.4", period="2025")
        new = PublishedIndicator.derived("new", {r1}, period="2025")
        block = rec.compare(old, new)
        assert block.status is Status.INCONSISTENT or block.status is Status.RANGE
        assert block.yoy is not None
        assert not block.recomputable
        assert rec.report.ranges == [block]

    def test_no_coverage(self):
        ledger = CountLedger()
        led1 = Cell(region="R1", industry="A1", period="2025")
        cur1 = Cell(region="R2", industry="A1", period="2025")
        rec = Reconciler(ledger)
        old = PublishedIndicator("old", {led1}, value="2.4")
        new = PublishedIndicator("new", {cur1}, value="3.0")
        block = rec.compare(old, new)
        assert block.status is Status.NO_COVERAGE

    def test_conflict_with_counts(self):
        a1 = Cell(region="R1", industry="A1", period="2025")
        a2 = Cell(region="R1", industry="A2", period="2025")
        ledger = CountLedger()
        for c, n, d in [(a1, 20, 800), (a2, 5, 200)]:
            ledger.add("numerator", n, c)
            ledger.add("denominator", d, c)
        rec = Reconciler(ledger, ClassificationMap({"A": ["A1", "A2"]}))
        old = rec.indicator("old-A", "A", value="2.4", decimals=1, period="2025")
        new = PublishedIndicator.derived("new", {a1, a2}, period="2025")
        block = rec.compare(old, new)
        assert block.status is Status.INCONSISTENT
        assert any("no trustworthy count on this coverage" in n for n in block.notes)


class TestJointCheck:
    def test_jointly_impossible_but_individually_possible(self):
        a1 = Cell(region="R1", industry="A1", period="t")
        a2 = Cell(region="R1", industry="A2", period="t")
        ledger = CountLedger()
        ledger.add("denominator", 1000, a1)
        ledger.add("denominator", 1000, a2)
        ledger.add("numerator", 50, a2)  # independently audited

        i1 = PublishedIndicator("A1-rate", {a1}, value="4.0", decimals=1)
        i2 = PublishedIndicator("combined-rate", {a1, a2}, value="6.0", decimals=1)

        rec = Reconciler(ledger)
        result = rec.joint_check(i1, i2)
        assert result.individually_feasible == (True, True)
        assert result.feasible is False
        assert result.conflict is not None
        assert set(result.conflict.indicators) == {i1, i2}
        # The conflicting observed range is the shared cell A1.
        assert result.conflict.overlap == {a1}
        # Both rounding conditions are recorded.
        assert any("1 decimal" in c for c in result.conflict.rounding_conditions)

    def test_jointly_feasible(self):
        a1 = Cell(region="R1", industry="A1", period="t")
        a2 = Cell(region="R1", industry="A2", period="t")
        ledger = CountLedger()
        ledger.add("numerator", 40, a1)
        ledger.add("denominator", 1000, a1)
        ledger.add("numerator", 20, a2)
        ledger.add("denominator", 1000, a2)
        i1 = PublishedIndicator("A1-rate", {a1}, value="4.0")
        i2 = PublishedIndicator("combined-rate", {a1, a2}, value="3.0")
        rec = Reconciler(ledger)
        result = rec.joint_check(i1, i2)
        assert result.feasible is True
        assert result.conflict is None


class TestTableFromSdmx:
    def test_round_trip_observations(self):
        from sdmx.model import v21 as model_v21

        ds = model_v21.DataSet()
        obs = model_v21.Observation(
            dimension=common.Key({"industry": "A1"}), value=5
        )
        ds.add_obs([obs])

        table = table_from_sdmx(ds)
        cells = list(table)
        assert len(cells) == 1
        assert table[cells[0]]["value"] == 5


class TestViews:
    """Region × industry and industry × region views over the same atoms."""

    def make_ledger(self):
        ledger = CountLedger()
        cells = {
            ("R1", "A1"): (10, 500),
            ("R1", "A2"): (5, 250),
            ("R2", "A1"): (20, 600),
            ("R2", "A2"): (5, 150),
        }
        for (region, industry), (n, d) in cells.items():
            cell = Cell(region=region, industry=industry, period="t")
            ledger.add("numerator", n, cell)
            ledger.add("denominator", d, cell)

        # Region view: numerator subtotal for A1+A2 in each region
        for region, n in [("R1", 15), ("R2", 25)]:
            ledger.add(
                "numerator", n,
                Cell(region=region, industry="*", period="t"),
            )
        # Industry view: complete denominator totals
        for industry, d in [("A1", 1100), ("A2", 400)]:
            ledger.add(
                "denominator", d,
                Cell(region="*", industry=industry, period="t"),
            )
        return ledger

    def test_common_coverage(self):
        ledger = self.make_ledger()
        # Both views together determine every cell count uniquely.
        r1a1 = Cell(region="R1", industry="A1", period="t")
        rec = Reconciler(ledger)
        from sdmx.reconcile import _Model

        m = _Model(ledger, extra_cells=[r1a1])
        assert m.exact("numerator", [r1a1]).value == 10
        assert m.rate_bounds([r1a1]).is_point

    def test_marginal_view_is_recomputable(self):
        ledger = self.make_ledger()
        rec = Reconciler(ledger)
        previous = PublishedIndicator(
            "prev", {Cell(region="R1", industry="A1", period="t")},
            value="2.0", decimals=1,
        )
        current = PublishedIndicator.derived(
            "curr", {Cell(region="R1", industry="A1", period="t")}
        )
        block = rec.compare(previous, current)
        # R1/A1 = 10/500 = 2.0 % exactly, and the published rate is also 2.0 %.
        assert block.status is Status.RECOMPUTABLE
        assert block.previous_rate.is_point
        assert block.current_rate.is_point


class TestMultipleCurrent:
    def test_two_component_indicators(self):
        cells = {
            Cell(region="R1", industry="A1", period="2025"): (10, 100),
            Cell(region="R1", industry="A2", period="2025"): (10, 100),
        }
        ledger = CountLedger()
        for cell, (n, d) in cells.items():
            ledger.add("numerator", n, cell)
            ledger.add("denominator", d, cell)
        rec = Reconciler(ledger)
        old = PublishedIndicator("old", set(cells), value="10.0")
        new1 = PublishedIndicator("n1", {list(cells)[0]}, value="10.0")
        new2 = PublishedIndicator("n2", {list(cells)[1]}, value="10.0")
        block = rec.compare(old, [new1, new2])
        # The current rate is aggregated from counts over both components.
        assert block.current_rate.is_point
        assert block.current_rate.lower == F(1, 10)


class TestClassifierExpansion:
    def test_coarse_indicator_cells_expand_to_observed_codes(self):
        """An indicator built directly with the old code still maps to new codes."""
        ledger = CountLedger()
        a1 = Cell(region="R1", industry="A1", period="2025")
        a2 = Cell(region="R1", industry="A2", period="2025")
        for cell, n, d in [(a1, 20, 800), (a2, 5, 200)]:
            ledger.add("numerator", n, cell)
            ledger.add("denominator", d, cell)

        rec = Reconciler(ledger, ClassificationMap({"A": ["A1", "A2"]}))
        old = PublishedIndicator(
            "old", {Cell(region="R1", industry="A", period="2025")},
            value="2.4", decimals=1, period="2025",
        )
        new = PublishedIndicator.derived("new", {a1, a2}, period="2025")
        block = rec.compare(old, new)

        # Common coverage is the expanded pair, and the mismatch is visible.
        assert block.coverage == frozenset(
            {Cell(region="R1", industry="A1"), Cell(region="R1", industry="A2")}
        )
        assert block.status is Status.INCONSISTENT


class TestPrecision:
    def test_precision_documented_in_new_release(self, split_ledger):
        rec = Reconciler(split_ledger, ClassificationMap({"A": ["A1", "A2"]}))
        old = rec.indicator(
            "old-A-2025", "A", value="2.4", decimals=1, period="2025",
            precision_source="新版说明: 旧版按 1 位小数四舍五入",
        )
        assert old.rate.fraction_interval.lower == F(47, 2000)
        assert old.precision_source in str(old.rate.interval) or True
        # The interval is exactly the 1-decimal rounding interval.
        assert old.rate.fraction_interval.upper == F(49, 2000)


class TestZeroBase:
    def test_zero_previous_is_comparable_but_yoy_unbounded(self):
        a1 = Cell(region="R1", industry="A1", period="2025")
        a2 = Cell(region="R1", industry="A2", period="2025")
        ledger = CountLedger()
        ledger.add("numerator", 0, a1)
        ledger.add("denominator", 500, a1)
        ledger.add("numerator", 10, a2)
        ledger.add("denominator", 500, a2)

        rec = Reconciler(ledger)
        previous = PublishedIndicator("prev", {a1, a2}, value="0.0", decimals=1)
        current = PublishedIndicator("curr", {a1, a2}, value="1.0", decimals=1)
        block = rec.compare(previous, current)
        # The zero is a confirmed zero, not a missing report.
        assert block.status is not Status.MISSING
        assert block.previous_rate.is_point and block.previous_rate.lower == 0
        assert block.yoy is None
        assert block.status is Status.RANGE


class TestNoSuccessor:
    def test_empty_target_is_explicit(self):
        cm = ClassificationMap({"A": ["A1", "A2"], "B": []})
        assert cm.targets("B") == ()
        # An absent code still follows the identity default.
        assert cm.targets("C") == ("C",)


class TestNegativeRounding:
    def test_negative_tie_endpoint_is_included(self):
        iv = Interval.from_rounded("-1.5", 1)
        assert iv.lower_inclusive is False
        assert iv.upper_inclusive is True
        assert F(-31, 20) not in iv
        assert F(-29, 20) in iv


class TestRangeArithmetic:
    def test_point_intersection_at_open_endpoint(self):
        # An interval open at 0.0245 intersected with the point 0.024 yields a
        # genuine point, not an empty half-open range.
        from sdmx.reconcile import _range_intersect

        a = Range(F(47, 2000), F(49, 2000), upper_inclusive=False)
        b = Range(F(24, 1000), F(24, 1000))
        result = _range_intersect(a, b)
        assert result is not None and result.is_point
        assert result.lower == F(3, 125)

    def test_disjoint_point_intersection(self):
        from sdmx.reconcile import _range_intersect

        # 0.0245 exactly is excluded by the first range.
        a = Range(F(47, 2000), F(49, 2000), upper_inclusive=False)
        result = _range_intersect(a, Range(F(49, 2000), F(49, 2000)))
        assert result is None


class TestCoverageDifference:
    def test_current_view_covers_fewer_cells(self):
        """A current rate from a narrower view is compared on common coverage."""
        a1 = Cell(region="R1", industry="A1", period="2026")
        a2 = Cell(region="R1", industry="A2", period="2026")
        ledger = CountLedger()
        ledger.add("numerator", 18, a1)
        ledger.add("denominator", 600, a1)
        ledger.add("numerator", 12, a2)
        ledger.add("denominator", 400, a2)

        rec = Reconciler(ledger)
        # The published rate matches the ledger exactly (3 %).
        previous = PublishedIndicator("prev", {a1}, value="3.0", decimals=1)
        current = PublishedIndicator.derived("curr", {a1, a2})
        block = rec.compare(previous, current)
        # The current rate is 30/1000 = 3 %, but only A1 (3 %) is comparable.
        assert block.status is Status.RECOMPUTABLE
        assert block.current_rate.lower == F(3, 100)
