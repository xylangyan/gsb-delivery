"""Tests for the offline Binseg report audit entry point.

The canonical oracle is the hand-checkable brief example
``[0, 0, 10, 0, 0]`` with ``min_size=1``, ``jump=1`` and integer penalties
``0..50``:

* whole-segment L2 squared deviation is 80;
* the best single cut saves at most 40/3 (positions 2 and 3 tie exactly);
* the report stops at the root for integer P >= 14 (first gain 40/3);
* cuts at positions 2 and 3 give data cost 0 and two penalties;
* global review fails for integer P in 14..39;
* P = 40 is an exact tie (no cut vs {2,3}, both 80) and the old report
  remains a valid global optimum;
* P in 0..13 the report itself reaches {2,3} and passes; P >= 40 the
  no-cut report is globally optimal (within the queried range to 50).
"""

import json
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from ruptures.audit import (
    CANONICAL_PEN_HIGH,
    CANONICAL_PEN_LOW,
    CANONICAL_SIGNAL,
    AuditSheet,
    exact_segment_cost,
    enumerate_partitions_by_k,
    grid_cuts,
    main as audit_main,
    partition_exact_cost,
    review_binseg,
)
from ruptures.review import review_binseg as review_binseg_alias
from ruptures.detection import Binseg

REPO_ROOT = Path(__file__).resolve().parents[1]


def prefixes(samples):
    pref1 = [0]
    pref2 = [0]
    sx = sx2 = 0
    for value in samples:
        sx += value
        sx2 += value * value
        pref1.append(sx)
        pref2.append(sx2)
    return pref1, pref2


@pytest.fixture(scope="module")
def canonical_report():
    return review_binseg(
        list(CANONICAL_SIGNAL),
        pen_low=CANONICAL_PEN_LOW,
        pen_high=CANONICAL_PEN_HIGH,
        min_size=1,
        jump=1,
    )


@pytest.fixture(scope="module")
def canonical_sheet(canonical_report):
    return canonical_report.sheet


# ---------------------------------------------------------------------------
# Hand-computed exact costs
# ---------------------------------------------------------------------------


def test_canonical_segment_costs_are_exact():
    samples = list(CANONICAL_SIGNAL)
    pref1, pref2 = prefixes(samples)
    assert exact_segment_cost(pref1, pref2, 0, 5) == Fraction(80)
    assert exact_segment_cost(pref1, pref2, 0, 2) == Fraction(0)
    assert exact_segment_cost(pref1, pref2, 2, 5) == Fraction(200, 3)
    assert exact_segment_cost(pref1, pref2, 0, 3) == Fraction(200, 3)
    assert exact_segment_cost(pref1, pref2, 3, 5) == Fraction(0)
    assert exact_segment_cost(pref1, pref2, 2, 3) == Fraction(0)
    # first-cut gains
    for bkp in (2, 3):
        gain = (
            exact_segment_cost(pref1, pref2, 0, 5)
            - exact_segment_cost(pref1, pref2, 0, bkp)
            - exact_segment_cost(pref1, pref2, bkp, 5)
        )
        assert gain == Fraction(40, 3)
    assert grid_cuts(5, 1) == (1, 2, 3, 4)


def test_canonical_dk_cost_line_table(canonical_sheet):
    expected = [
        (0, Fraction(80), ()),
        (1, Fraction(200, 3), (2,)),
        (2, Fraction(0), (2, 3)),
        (3, Fraction(0), (1, 2, 3)),
        (4, Fraction(0), (1, 2, 3, 4)),
    ]
    assert len(canonical_sheet.by_k) == len(expected)
    for option, (k, cost, cuts) in zip(canonical_sheet.by_k, expected):
        assert option.k == k
        assert option.exact_cost == cost
        assert option.cuts == cuts


def test_canonical_interval_oracle(canonical_report):
    intervals = canonical_report.intervals
    assert intervals.pass_intervals == [(0, 13), (40, 50)]
    assert intervals.fail_intervals == [(14, 39)]
    covered = [
        pen
        for start, end in intervals.pass_intervals + intervals.fail_intervals
        for pen in range(start, end + 1)
    ]
    assert sorted(covered) == list(range(0, 51))
    assert len(covered) == 51  # intervals tile the domain without overlap


@pytest.mark.parametrize("pen", list(range(0, 14)))
def test_canonical_low_penalties_report_matches_global(canonical_sheet, pen):
    verdict = canonical_sheet.verdict(pen)
    assert verdict.report_cuts == (2, 3)
    assert verdict.passed is True
    assert verdict.report_total == 2 * pen
    assert verdict.global_total == 2 * pen


@pytest.mark.parametrize("pen", list(range(14, 40)))
def test_canonical_failure_range(canonical_sheet, pen):
    verdict = canonical_sheet.verdict(pen)
    assert verdict.report_cuts == ()
    assert verdict.report_total == 80
    assert verdict.passed is False
    assert verdict.global_k == 2
    assert verdict.global_cuts == (2, 3)
    assert verdict.global_data_cost == 0
    assert verdict.global_total == 2 * pen
    assert verdict.margin == 80 - 2 * pen
    assert verdict.witness is not None
    assert verdict.witness.cuts == (2, 3)
    assert verdict.witness.total_exact == 2 * pen
    assert verdict.witness.saving_exact == 80 - 2 * pen
    # every witness segment is hand-checkable
    assert [seg.values for seg in verdict.witness.segments] == [
        [0, 0],
        [10],
        [0, 0],
    ]
    assert sum(seg.exact_cost for seg in verdict.witness.segments) == 0


def test_canonical_penalty_20_headline_witness(canonical_sheet):
    verdict = canonical_sheet.verdict(20)
    assert not verdict.passed
    assert verdict.report_cuts == ()
    assert verdict.report_total == 80
    assert verdict.global_total == 40
    assert verdict.witness is not None
    assert verdict.witness.data_cost_exact == 0
    assert verdict.witness.penalty_cost == 40
    assert verdict.witness.saving_exact == 40
    assert "predict(n_bkps=2)" in verdict.witness.replay_snippet


def test_canonical_penalty_39_boundary(canonical_sheet):
    verdict = canonical_sheet.verdict(39)
    assert not verdict.passed
    assert verdict.global_total == 78
    assert verdict.margin == 2


@pytest.mark.parametrize("pen", [40, 41, 50])
def test_canonical_penalty_40_tie_still_passes(canonical_sheet, pen):
    verdict = canonical_sheet.verdict(pen)
    assert verdict.report_cuts == ()
    assert verdict.passed is True
    assert verdict.report_total == 80
    if pen == 40:
        # exact tie between the no-cut report (k=0) and {2,3} (k=2)
        assert verdict.tied_global_ks == (0, 2)
        assert verdict.global_total == 80
    else:
        assert verdict.global_k == 0
        assert verdict.global_total == 80


# ---------------------------------------------------------------------------
# Fidelity to the real Binseg report and its tie-breaking
# ---------------------------------------------------------------------------


def test_chain_replay_matches_real_binseg_predict(canonical_report):
    assert canonical_report.predict_mismatches == []
    sheet = canonical_report.sheet
    signal_arr = np.array(CANONICAL_SIGNAL, dtype=np.int64)
    for pen in range(0, 51):
        real = Binseg(model="l2", min_size=1, jump=1).fit(signal_arr)
        real_bkps = tuple(b for b in real.predict(pen=float(pen)) if b != 5)
        assert sheet.chain.outcome(pen) == real_bkps


def test_real_binseg_behavior_unchanged_on_canonical():
    # The audit reads the stock Binseg interface; these are the exact report
    # decisions the review anchors to (terminal n=5 marker included).
    assert Binseg(model="l2", min_size=1, jump=1).fit_predict(
        np.array(CANONICAL_SIGNAL), pen=0
    ) == [2, 3, 5]
    assert Binseg(model="l2", min_size=1, jump=1).fit_predict(
        np.array(CANONICAL_SIGNAL), pen=13
    ) == [2, 3, 5]
    assert Binseg(model="l2", min_size=1, jump=1).fit_predict(
        np.array(CANONICAL_SIGNAL), pen=14
    ) == [5]
    assert Binseg(model="l2", min_size=1, jump=1).fit_predict(
        np.array(CANONICAL_SIGNAL), pen=20
    ) == [5]


def test_first_cut_tie_table_and_library_choice(canonical_sheet):
    table = canonical_sheet.root_candidate_table()
    by_position = {row.position: row for row in table}
    assert [row.position for row in table] == [1, 2, 3, 4]
    assert by_position[2].exact_gain == Fraction(40, 3)
    assert by_position[3].exact_gain == Fraction(40, 3)
    assert by_position[2].float_gain == by_position[3].float_gain
    # The library's max over (gain, bkp) tuples breaks the exact tie to the
    # larger position, and the recorded chain agrees with single_bkp.
    assert canonical_sheet.actual_first_cut()[0] == 3
    assert canonical_sheet.chain.steps[0].position == 3
    assert canonical_sheet.chain.steps[0].exact_gain == Fraction(40, 3)
    # Follow-up: after first cut at 3, splitting [0,3) at 2 isolates the 10
    # with gain 200/3; the other segment [3,5) only offers a zero gain cut.
    second = canonical_sheet.chain.steps[1]
    assert (second.seg_start, second.seg_end) == (0, 3)
    assert second.position == 2
    assert second.exact_gain == Fraction(200, 3)
    third = canonical_sheet.chain.steps[2]
    assert third.position == 1
    assert third.gain_float == 0.0


def test_dynp_crosscheck_matches_every_dk(canonical_report):
    checks = canonical_report.dynp_checks
    assert [check.k for check in checks] == [0, 1, 2, 3, 4]
    assert all(check.error is None for check in checks)
    assert all(check.matches_exact_dk is True for check in checks)
    k2 = next(check for check in checks if check.k == 2)
    assert k2.dynp_bkps == [2, 3, 5]


def test_sweep_agrees_with_bruteforce_enumeration(canonical_sheet):
    intervals = canonical_sheet.intervals(verify=True)
    brute = canonical_sheet.brute_force_intervals()
    assert intervals.pass_intervals == brute.pass_intervals
    assert intervals.fail_intervals == brute.fail_intervals


def test_envelope_regions_give_fastest_breakpoint_counts(canonical_sheet):
    regions = canonical_sheet.envelope_regions()
    by_range = {
        (region["start"], region["end"]): region["optimal_k"] for region in regions
    }
    assert by_range[(0, 0)] == [2, 3, 4]  # zero-data counts tie at P=0
    assert by_range[(1, 39)] == [2]
    assert by_range[(40, 40)] == [0, 2]
    assert by_range[(41, 50)] == [0]


def test_alias_module_exports_same_entry():
    assert review_binseg_alias is review_binseg


# ---------------------------------------------------------------------------
# Second hand-checkable multi-tie sample
# ---------------------------------------------------------------------------


def test_second_multi_tie_sample_chain():
    signal = [0, 10, 0, 0, 10, 0]  # palindrome, exact symmetric ties
    sheet = AuditSheet.build(signal, pen_low=0, pen_high=60, min_size=1, jump=1)
    table = sheet.root_candidate_table()
    top = max(row.exact_gain for row in table)
    tied = [row.position for row in table if row.exact_gain == top]
    assert top == Fraction(40, 3)
    assert tied == [1, 5]
    # Library tuple tie-break picks the larger position 5.
    assert sheet.actual_first_cut()[0] == 5
    assert [step.position for step in sheet.chain.steps[:4]] == [5, 4, 2, 1]
    assert sheet.chain.steps[1].exact_gain == 45
    # Chain replay must agree with the real report for every queried penalty.
    assert sheet.report_predict_crosscheck(list(range(0, 61))) == []
    # At P=20 the report stops after the weak first gain (40/3 < 20).
    verdict = sheet.verdict(20)
    assert verdict.report_cuts == ()
    assert verdict.passed is False


# ---------------------------------------------------------------------------
# Property tests against independent brute-force partition enumeration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
@pytest.mark.parametrize("min_size,jump", [(1, 1), (1, 2), (2, 1), (2, 2)])
def test_dp_and_intervals_match_brute_force(seed, min_size, jump):
    rng = np.random.default_rng(seed)
    n = int(rng.integers(4, 10))
    signal = [int(v) for v in rng.integers(-4, 7, size=n)]
    pen_hi = 25
    sheet = AuditSheet.build(
        signal,
        pen_low=0,
        pen_high=pen_hi,
        min_size=min_size,
        jump=jump,
    )
    pref1, pref2 = prefixes(signal)

    # Per-k D_k matches exhaustive enumeration of all grid partitions.
    for option in sheet.by_k:
        partitions = enumerate_partitions_by_k(signal, min_size, jump, option.k)
        assert partitions, f"k={option.k} should be feasible"
        brute_cost = min(
            partition_exact_cost(pref1, pref2, cuts, n) for cuts in partitions
        )
        assert option.exact_cost == brute_cost
        assert partition_exact_cost(pref1, pref2, option.cuts, n) == option.exact_cost

    # Every feasible k is represented; no infeasible k leaks.
    max_feasible = 0
    for k in range(n + 1):
        if enumerate_partitions_by_k(signal, min_size, jump, k):
            max_feasible = k
    assert [option.k for option in sheet.by_k] == list(range(max_feasible + 1))

    # Interval sweep equals per-integer verdict enumeration.
    sweep = sheet.intervals()
    brute = sheet.brute_force_intervals()
    assert sweep.pass_intervals == brute.pass_intervals
    assert sweep.fail_intervals == brute.fail_intervals

    # Chain replay equals the real Binseg.predict at every integer penalty.
    assert sheet.report_predict_crosscheck(list(range(0, pen_hi + 1))) == []

    # Verdict pass flag agrees with an independent global brute-force minimum.
    for pen in range(0, pen_hi + 1):
        report_cuts = sheet.chain.outcome(pen)
        report_total = (
            partition_exact_cost(pref1, pref2, report_cuts, n) + len(report_cuts) * pen
        )
        global_min = min(
            partition_exact_cost(pref1, pref2, cuts, n) + len(cuts) * pen
            for k in range(max_feasible + 1)
            for cuts in enumerate_partitions_by_k(signal, min_size, jump, k)
        )
        verdict = sheet.verdict(pen)
        assert verdict.passed == (report_total == global_min)
        assert verdict.report_total == report_total
        assert verdict.global_total == global_min


def test_constant_signal_always_passes():
    sheet = AuditSheet.build([7] * 6, 0, 10, min_size=1, jump=1)
    assert all(option.exact_cost == 0 for option in sheet.by_k)
    intervals = sheet.intervals()
    assert intervals.pass_intervals == [(0, 10)]
    assert intervals.fail_intervals == []
    for pen in range(0, 11):
        verdict = sheet.verdict(pen)
        assert verdict.report_cuts == ()
        assert verdict.passed is True


def test_jump_grid_and_min_size_constraints():
    assert grid_cuts(7, 2) == (2, 4, 6)
    signal = [0, 0, 10, 0, 0]
    sheet = AuditSheet.build(signal, 0, 10, min_size=2, jump=1)
    # n=5 with min segment length 2 allows at most one breakpoint.
    assert [option.k for option in sheet.by_k] == [0, 1]
    k1 = sheet.by_k[1]
    assert k1.cuts == (2,) or k1.cuts == (3,)
    pref1, pref2 = prefixes(signal)
    expected_d1 = min(partition_exact_cost(pref1, pref2, (b,), 5) for b in (2, 3))
    assert k1.exact_cost == expected_d1


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        AuditSheet.build([], 0, 5)
    with pytest.raises(ValueError):
        AuditSheet.build([[1, 2], [3, 4]], 0, 5)
    with pytest.raises(ValueError):
        AuditSheet.build([0, 0.5, 10], 0, 5)
    with pytest.raises(ValueError):
        AuditSheet.build([0, float("nan"), 1], 0, 5)
    with pytest.raises(ValueError):
        review_binseg([0, 0, 10], pen_low=5, pen_high=2)
    with pytest.raises(ValueError):
        review_binseg([0, 0, 10], pen_low=-1, pen_high=2)
    with pytest.raises(ValueError):
        AuditSheet.build([0, 0, 10], 0, 5, min_size=0)
    with pytest.raises(ValueError):
        AuditSheet.build([0, 0, 10], 0, 5, jump=0)
    with pytest.raises(ValueError):
        AuditSheet.build([0, 1], 0, 5, min_size=3)


# ---------------------------------------------------------------------------
# CLI / entry point
# ---------------------------------------------------------------------------


def test_cli_canonical_text(capsys):
    rc = audit_main(["canonical"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[0,13], [40,50]" in out
    assert "[14,39]" in out
    assert "位置 2、3" or "[2, 3]" in out
    assert "离线校对单" in out


def test_cli_canonical_json(capsys):
    rc = audit_main(["canonical", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["interval_report"]["pass_intervals"] == [[0, 13], [40, 50]]
    assert data["interval_report"]["fail_intervals"] == [[14, 39]]
    assert len(data["verdicts"]) == 51
    p20 = next(v for v in data["verdicts"] if v["penalty"] == 20)
    assert p20["passed"] is False
    assert p20["witness"]["cut_positions"] == [2, 3]
    assert p20["witness"]["global_total_exact"] == "40"
    assert data["report_predict_mismatches"] == []
    assert all(c["cost_matches"] for c in data["dynp_crosscheck"])
    tie_penalties = [tie["penalty"] for tie in data["rounding"]["integer_cost_ties"]]
    assert tie_penalties == [0, 40]
    assert data["rounding"]["critical_ambiguity"] is False


def test_cli_query_json(capsys):
    rc = audit_main(
        [
            "query",
            "--signal",
            "0,0,10,0,0",
            "--min-size",
            "1",
            "--jump",
            "1",
            "--pen",
            "20",
            "--json",
        ]
    )
    assert rc == 0
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["penalty"] == 20
    assert verdict["report_cut_positions"] == []
    assert verdict["passed"] is False
    assert verdict["witness"]["cut_positions"] == [2, 3]


def test_cli_review_custom_signal_with_check(capsys):
    rc = audit_main(
        [
            "review",
            "--signal",
            "0,0,10,0,0",
            "--min-size",
            "1",
            "--jump",
            "1",
            "--pen-low",
            "0",
            "--pen-high",
            "50",
            "--check",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "[14,39]" in out
    assert "Dynp.predict 返回" in out


def test_module_and_script_entry_points():
    module_proc = subprocess.run(
        [sys.executable, "-m", "ruptures.audit", "canonical"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert module_proc.returncode == 0, module_proc.stderr
    assert "[14,39]" in module_proc.stdout

    script_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "audit_binseg.py")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert script_proc.returncode == 0, script_proc.stderr
    assert "[0,13], [40,50]" in script_proc.stdout
    assert "[14,39]" in script_proc.stdout
