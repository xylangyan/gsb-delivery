"""Tests for the shift-handover report (ruptures.shiftreport)."""

from fractions import Fraction

import numpy as np
import pytest

import ruptures as rpt
from ruptures.exceptions import BadSegmentationParameters, UnsupportedCalibrationError
from ruptures.shiftreport import (
    CalibrationGear,
    CalibrationSheet,
    OffsetEffect,
    QuadSurd,
    analyze_shift,
)


def make_example():
    """The worked example: 8 pressure readings, flow = pressure + 10."""
    pressure = [-100, -100, 0, 0, 2, 2, 4, 4]
    samples = [[p, p + 10] for p in pressure]
    effects = [OffsetEffect("t", row, channel, 1) for row in (4, 5) for channel in (0, 1)]
    return samples, effects


def sheet_v1():
    return CalibrationSheet(
        [
            CalibrationGear({"t": (-1, "-0.5")}),
            CalibrationGear({"t": ("0.5", 1)}),
        ],
        label="v1",
    )


def analyze_v1():
    samples, effects = make_example()
    return analyze_shift(
        samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet_v1()
    )


class TestQuadSurd:
    def test_rational_arithmetic_value(self):
        assert QuadSurd(1, 0, 0, 2) == Fraction(1, 2)
        assert QuadSurd(0, 1, 4, 1) == 2  # sqrt(4) folds into the rational part

    def test_comparison(self):
        sqrt2 = QuadSurd(0, 1, 2, 1)
        assert sqrt2 > Fraction(1414, 1000)
        assert sqrt2 < Fraction(1415, 1000)
        assert QuadSurd(1, 1, 2, 2) > QuadSurd(1, -1, 2, 2)

    def test_equal_surds_different_forms(self):
        assert QuadSurd(0, 1, 8, 1) == QuadSurd(0, 2, 2, 1)  # sqrt(8) == 2*sqrt(2)
        assert QuadSurd(1, -1, 8, 2) == QuadSurd(1, -2, 2, 2)

    def test_comparison_mixed_radicands(self):
        # 1 + sqrt(2) vs sqrt(6): (1+sqrt2)^2 = 3+2sqrt2 > 6? 2sqrt2 > 3? no
        assert QuadSurd(1, 1, 2, 1) < QuadSurd(0, 1, 6, 1)
        assert QuadSurd(2, 1, 2, 1) > QuadSurd(0, 1, 6, 1)


class TestWorkedExample:
    def test_first_sheet_decidable_and_pending(self):
        report = analyze_v1()
        assert report.status == "ok"
        assert report.decidable_positions() == [2]
        assert report.pending_positions() == [4, 6]
        assert report.never_optimal_positions() == []

    def test_first_sheet_evidence_comes_from_different_assignments(self):
        report = analyze_v1()
        for position in (4, 6):
            conclusion = report.conclusion(position)
            assert conclusion.side_by_side is None
            assert not conclusion.same_assignment_possible
            offsets_with = conclusion.evidence_with.offsets["t"].to_fraction()
            offsets_without = conclusion.evidence_without.offsets["t"].to_fraction()
            assert offsets_with != offsets_without
            # the two outcomes need different supplementary measurements
            assert {offsets_with > 0, offsets_without > 0} == {True, False}

    def test_first_sheet_evidence_costs_are_verifiable(self):
        report = analyze_v1()
        conclusion = report.conclusion(4)
        for evidence in (conclusion.evidence_with, conclusion.evidence_without):
            bkps = list(evidence.segmentation) + [report.n_samples]
            offsets = {k: v.to_fraction() for k, v in evidence.offsets.items()}
            assert report.evaluate(bkps, offsets) == evidence.cost.to_fraction()

    def test_continuous_sheet_gives_side_by_side_at_zero(self):
        samples, effects = make_example()
        sheet = CalibrationSheet([CalibrationGear({"t": (-1, 1)})])
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet
        )
        assert report.decidable_positions() == [2]
        for position, with_seg, without_seg in ((4, (2, 4), (2, 6)), (6, (2, 6), (2, 4))):
            conclusion = report.conclusion(position)
            assert conclusion.verdict == "pending"
            assert conclusion.same_assignment_possible
            side_by_side = conclusion.side_by_side
            assert side_by_side.offsets["t"] == 0
            assert side_by_side.cost == 8
            assert side_by_side.segmentations_with == [with_seg]
            assert side_by_side.segmentations_without == [without_seg]

    def test_tightened_sheet(self):
        samples, effects = make_example()
        sheet = CalibrationSheet([CalibrationGear({"t": ("0.75", 1)})])
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet
        )
        assert report.status == "ok"
        assert report.decidable_positions() == [2, 4]
        assert report.pending_positions() == []
        assert report.never_optimal_positions() == [6]
        assert report.conclusion(6).verdict == "never_optimal"

    def test_old_sheet_still_reproducible(self):
        first, second = analyze_v1(), analyze_v1()
        for position in (2, 4, 6):
            assert first.conclusion(position).verdict == second.conclusion(position).verdict
        assert first.conclusion(4).evidence_with.cost == second.conclusion(4).evidence_with.cost

    def test_candidate_position_never_optimal_is_queryable(self):
        samples, effects = make_example()
        report = analyze_shift(
            samples, effects, [2, 3, 4, 6], n_segments=3, min_size=2, calibration=sheet_v1()
        )
        assert report.conclusion(3).verdict == "never_optimal"
        assert 3 in report.never_optimal_positions()
        # conclusions for the other positions are unchanged
        assert report.decidable_positions() == [2]
        assert report.pending_positions() == [4, 6]


class TestFailureModes:
    def test_infeasible_calibration(self):
        samples, effects = make_example()
        # no feasible assignment: the relation pins t outside its interval
        sheet_infeasible = CalibrationSheet(
            [CalibrationGear({"t": (0, 1)}, relations=(({"t": 1}, 5),))]
        )
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet_infeasible
        )
        assert report.status == "no_feasible_offset"
        assert not report.calibration_feasible
        assert report.segmentable

    def test_not_segmentable(self):
        samples, effects = make_example()
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=3, calibration=sheet_v1()
        )
        assert report.status == "not_segmentable"
        assert report.segmentable is False
        assert report.calibration_feasible

    def test_both_failures_reported_separately(self):
        samples, effects = make_example()
        sheet = CalibrationSheet([CalibrationGear({"t": (0, 1)}, relations=(({"t": 1}, 5),))])
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=3, calibration=sheet
        )
        assert report.status == "no_feasible_offset_and_not_segmentable"
        assert not report.calibration_feasible
        assert not report.segmentable

    def test_too_many_free_offsets_rejected(self):
        samples, effects = make_example()
        effects = effects + [OffsetEffect("u", 0, 0, 1)]
        sheet = CalibrationSheet([CalibrationGear({"t": (-1, 1), "u": (-1, 1)})])
        with pytest.raises(UnsupportedCalibrationError):
            analyze_shift(samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet)


class TestLinearRelations:
    def test_relation_between_offsets(self):
        # t2 = 2*t1: two shared offsets, but the relation pins one of them
        pressure = [-100, -100, 0, 0, 2, 2, 4, 4]
        samples = [[p, p + 10] for p in pressure]
        effects = [
            OffsetEffect("t1", row, channel, 1) for row in (4, 5) for channel in (0, 1)
        ] + [
            OffsetEffect("t2", row, channel, 1) for row in (6, 7) for channel in (0, 1)
        ]
        sheet = CalibrationSheet(
            [CalibrationGear({"t1": (-1, 1), "t2": (-2, 2)}, relations=(({"t2": 1, "t1": -2}, 0),))]
        )
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet
        )
        assert report.status == "ok"
        for position in (2, 4, 6):
            conclusion = report.conclusion(position)
            for evidence in (conclusion.evidence_with, conclusion.evidence_without):
                if evidence is None:
                    continue
                t1, t2 = evidence.offsets["t1"], evidence.offsets["t2"]
                twice_t1 = QuadSurd(2 * t1.p, 2 * t1.q, t1.d, t1.r)
                assert t2 == twice_t1

    def test_inconsistent_relation_makes_gear_infeasible(self):
        samples, effects = make_example()
        sheet = CalibrationSheet(
            [
                CalibrationGear({"t": (0, 1)}, relations=(({"t": 1}, 2), ({"t": 1}, 3))),
                CalibrationGear({"t": ("0.5", 1)}),
            ]
        )
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet
        )
        assert report.status == "ok"
        assert report.gear_intervals[0] is None
        assert report.gear_intervals[1] == (Fraction(1, 2), Fraction(1))


class TestDeterminedReadings:
    def test_segment_matches_dynp(self):
        signal = np.concatenate(
            [np.full(40, 1.5), np.full(40, -2.0), np.full(40, 0.25)]
        ).reshape(-1, 1)
        report = analyze_shift(signal, n_segments=3, min_size=2, max_segmentations=10000)
        assert report.status == "ok"
        bkps = report.segment()
        assert bkps[-1] == 120
        algo = rpt.Dynp(model="l2", min_size=2, jump=1).fit(signal)
        ref_bkps = algo.predict(n_bkps=2)
        assert float(report.evaluate(bkps)) == pytest.approx(
            float(report.evaluate(ref_bkps)), rel=1e-12
        )

    def test_segment_with_fixed_offsets(self):
        samples, effects = make_example()
        sheet = CalibrationSheet([CalibrationGear({"t": ("0.75", 1)})])
        report = analyze_shift(
            samples, effects, [2, 4, 6], n_segments=3, min_size=2, calibration=sheet
        )
        bkps = report.segment(offsets={"t": "0.8"})
        assert bkps == [2, 4, 8]
        cost = report.evaluate(bkps, {"t": "0.8"})
        assert cost == 2 * (Fraction(4, 5) - 2) ** 2

    def test_segment_infeasible_raises(self):
        samples, _ = make_example()
        report = analyze_shift(samples, n_segments=3, min_size=3)
        assert report.status == "not_segmentable"
        with pytest.raises(BadSegmentationParameters):
            report.segment()
