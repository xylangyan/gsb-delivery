from fractions import Fraction

import pytest

from tdigest import TDigest
from tdigest.review import (
    PercentileCurve,
    shift_publish_groups,
    joint_publish_domain,
)


def make_digest(pairs):
    digest = TDigest()
    from tdigest.tdigest import Centroid
    for mean, count in pairs:
        digest.C.insert(mean, Centroid(mean, count))
    digest.n = sum(count for _, count in pairs)
    return digest


@pytest.fixture()
def curve_a():
    return PercentileCurve([(0, 2), (10, 4), (30, 2)], source='a')


@pytest.fixture()
def curve_b():
    return PercentileCurve([(0, 4), (15, 8), (20, 4)], source='b')


class TestExactCurve:

    def test_value_at_rank_extrapolates_head(self, curve_a):
        assert curve_a.value_at_rank(Fraction(1, 2)) == Fraction(-5, 3)

    def test_rank_zero_is_isolated_first_centroid(self, curve_a):
        assert curve_a.value_at_rank(0) == 0
        point = curve_a.invert(0).points[0]
        assert point.percent == 0
        assert [(e.index, e.weight) for e in point.centroids] == [(0, Fraction(1))]

    def test_value_at_percent_matches_float_percentile(self, curve_a):
        digest = make_digest([(0, 2), (10, 4), (30, 2)])
        for percent in (0, 12.5, 25, 50, 68.75, 87.5, 100):
            exact = float(curve_a.value_at_percent(Fraction(str(percent))))
            assert exact == digest.percentile(percent)

    def test_invert_value_level_set(self, curve_a):
        zero = curve_a.invert(0)
        assert [point.percent for point in zero.points] == [
            Fraction(0), Fraction(25, 2)]

        twenty = curve_a.invert(20)
        (point,) = twenty.points
        assert point.percent == Fraction(275, 4)
        assert point.rank == Fraction(11, 2)
        weights = {(e.source, e.index): e.weight for e in point.centroids}
        assert weights[('a', 1)] == Fraction(1, 2)
        assert weights[('a', 2)] == Fraction(1, 2)

        thirty = curve_a.invert(30)
        (interval,) = thirty.intervals
        assert interval.lower == Fraction(175, 2)
        assert interval.upper == 100
        assert interval.lower_closed and interval.upper_closed
        assert interval.value == 30

    def test_single_centroid_covers_whole_domain(self):
        curve = PercentileCurve([(7, 3)])
        domain = curve.invert(7)
        (interval,) = domain.intervals
        assert (interval.lower, interval.upper) == (0, 100)
        assert interval.lower_closed and interval.upper_closed
        assert curve.invert(8) == PercentileCurve([(7, 3)]).invert(8)
        assert len(curve.invert(8).parts) == 0

    def test_open_value_boundary_excludes_knot(self, curve_a):
        strict_below_ten = curve_a.domain_for_values(high=10, high_closed=False)
        assert Fraction(50) not in strict_below_ten
        (interval,) = strict_below_ten.intervals
        assert interval.upper == 50 and not interval.upper_closed

        weak_below_ten = curve_a.domain_for_values(high=10)
        assert Fraction(50) in weak_below_ten

    def test_compare_domains(self, curve_a, curve_b):
        weak = curve_a.compare(curve_b, '<=')
        assert Fraction(0) in weak
        assert Fraction(25, 2) in weak
        assert Fraction(125, 2) in weak
        (point_zero, middle) = weak.parts
        assert point_zero.percent == 0
        assert (middle.lower, middle.upper) == (
            Fraction(25, 2), Fraction(125, 2))
        assert middle.lower_closed and middle.upper_closed

        strict = curve_a.compare(curve_b, '<')
        assert Fraction(25, 2) not in strict
        assert Fraction(125, 2) not in strict
        (only,) = strict.intervals
        assert not only.lower_closed and not only.upper_closed

    def test_compare_evidence_is_traceable(self, curve_a, curve_b):
        weak = curve_a.compare(curve_b, '<=')
        point_zero, middle = weak.parts
        sources = {evidence.source for evidence in middle.centroids}
        assert sources == {'a', 'b'}
        indices_by_source = {}
        for evidence in middle.centroids:
            indices_by_source.setdefault(evidence.source, set()).add(
                evidence.index)
        assert indices_by_source['a'] == {0, 1, 2}
        assert indices_by_source['b'] == {0, 1, 2}
        assert point_zero.centroids[0].mean == 0


class TestShiftWorkOrders:

    def test_offset_below_minimum_has_no_group(self, curve_a, curve_b):
        assert shift_publish_groups(
            curve_a, curve_b, (60, 75), 20, Fraction(25, 2)) == []

    def test_first_feasible_group_is_isolated_point(self, curve_a, curve_b):
        groups = shift_publish_groups(
            curve_a, curve_b, (60, 75), 20, Fraction(75, 4))
        assert [tuple(group) for group in groups] == [
            (Fraction(275, 4), Fraction(75, 4))]
        group = groups[0]
        assert group.a_percentile == Fraction(275, 4)
        assert group.b_percentile == Fraction(175, 2)
        assert group.gap == Fraction(75, 4)
        assert {e.source for e in group.a_part.centroids} == {'a'}
        assert {e.source for e in group.b_part.centroids} == {'b'}

    def test_strict_order_drops_equal_value_point(self, curve_a, curve_b):
        groups = shift_publish_groups(
            curve_a, curve_b, (60, 75), 20,
            Fraction(75, 4), strict=True)
        assert groups == []

    def test_window_restricts_a_percentiles(self, curve_a, curve_b):
        groups = shift_publish_groups(
            curve_a, curve_b, (60, 68), 20, Fraction(75, 4))
        assert groups == []

    def test_interval_solution_preserves_open_and_closed_flags(self):
        curve = PercentileCurve(
            [(0, 2), (10, 4), (30, 2)], source='c')
        groups = shift_publish_groups(
            curve, curve, (80, 100), 30, Fraction(25, 2))
        (group,) = groups
        assert group.a_part.lower == 80 and group.a_part.upper == 100
        assert group.a_part.lower_closed and group.a_part.upper_closed
        assert group.b_part.lower == Fraction(175, 2)
        assert group.gap_lower == 0 and group.gap_upper == Fraction(25, 2)

        strict_groups = shift_publish_groups(
            curve, curve, (80, 100), 30, Fraction(25, 2), strict=True)
        (strict_group,) = strict_groups
        assert strict_group.a_part.upper == Fraction(175, 2)
        assert not strict_group.a_part.upper_closed
        assert strict_group.a_part.lower_closed


class TestJointPublishing:

    def test_different_total_counts_still_share_domain(self, curve_a, curve_b):
        domain = joint_publish_domain(
            curve_a, curve_b, a_value=0, b_range=(0, 10))
        assert [point.percent for point in domain.points] == [
            Fraction(0), Fraction(25, 2)]
        for point in domain.points:
            assert {evidence.source for evidence in point.centroids} == {
                'a', 'b'}

    def test_open_b_range_drops_equal_endpoint(self, curve_a, curve_b):
        closed_domain = joint_publish_domain(
            curve_a, curve_b, a_value=0, b_range=(0, 10))
        assert [point.percent for point in closed_domain.points] == [
            Fraction(0), Fraction(25, 2)]

        open_lower = joint_publish_domain(
            curve_a, curve_b, a_value=0, b_range=(0, 10),
            b_closed=(False, True))
        assert len(open_lower.parts) == 0


class TestDigestCaching:

    def test_review_curve_is_cached_and_invalidated(self):
        digest = make_digest([(0, 2), (10, 4), (30, 2)])
        first = digest.review_curve()
        assert digest.review_curve() is first

        digest.update(30, 2)
        refreshed = digest.review_curve()
        assert refreshed is not first
        assert refreshed.n == 10
        assert digest.review_curve() is refreshed

    def test_curve_reads_centroid_store_once_per_snapshot(self, monkeypatch):
        digest = make_digest([(0, 2), (10, 4), (30, 2)])
        calls = {'count': 0}
        original_values = type(digest.C).values

        def counting_values(self):
            calls['count'] += 1
            return original_values(self)

        monkeypatch.setattr(type(digest.C), 'values', counting_values)
        digest.review_curve()
        digest.review_curve()
        digest.review_curve()
        assert calls['count'] == 1

    def test_ordinary_percentile_and_cdf_still_read(self):
        digest = make_digest([(0, 2), (10, 4), (30, 2)])
        assert digest.percentile(50) == 10
        assert digest.cdf(10) == pytest.approx(0.5)
