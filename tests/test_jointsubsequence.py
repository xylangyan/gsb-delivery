import pytest
import numpy as np

from dtaidistance.subsequence import (
    joint_subsequence_alignment,
    JointSubsequenceNoMatch,
    JointSubsequenceGapBudgetExceeded,
)

# Archive from the task description.
SAMPLE_IDS = np.array([101, 104, 105, 106, 109, 110])
VALUES = np.array([0., 8., 10., 20., 29., 30.])
GAPS = [(101, 104, "running"), (106, 109, "running")]
TEMPLATES = [np.array([0., 10.]), np.array([20., 30.])]
MAX_VALUES = [80., 70.]


def test_budget_four_uses_both_gaps():
    match = joint_subsequence_alignment(
        TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
        max_gap=2, gap_budget=4)
    assert match.total_gap == 4
    assert match.total_value == pytest.approx(5.0)
    first, second = match.segments
    assert first.segment == [101, 104]
    assert first.gap == 2
    assert first.value == pytest.approx(4.0)
    assert first.path == [101, 104]
    assert second.segment == [106, 109]
    assert second.gap == 2
    assert second.value == pytest.approx(1.0)
    assert second.path == [106, 109]


def test_budget_two_avoids_first_gap():
    match = joint_subsequence_alignment(
        TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
        max_gap=2, gap_budget=2)
    first, second = match.segments
    # The first fragment shrinks to adjacent samples to avoid the gap.
    assert first.segment == [104, 105]
    assert first.gap == 0
    assert first.value == pytest.approx(64.0)
    assert second.segment == [106, 109]
    assert second.gap == 2
    assert match.total_gap == 2
    assert match.total_value == pytest.approx(65.0)


def test_budget_one_reports_exhaustion():
    with pytest.raises(JointSubsequenceGapBudgetExceeded) as exc:
        joint_subsequence_alignment(
            TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
            max_gap=2, gap_budget=1)
    # A placement exists but needs at least two missing points.
    assert exc.value.min_budget == 2


def test_stop_prevents_single_run_placement():
    gaps = [(101, 104, "running"), (105, 106, "stop"),
            (106, 109, "running")]
    with pytest.raises(JointSubsequenceNoMatch):
        joint_subsequence_alignment(
            TEMPLATES, VALUES, SAMPLE_IDS, gaps, MAX_VALUES,
            max_gap=2, gap_budget=4)


def test_gap_at_limit_is_crossable():
    # max_gap equals the missing count, so the gap is still crossable.
    match = joint_subsequence_alignment(
        TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
        max_gap=2, gap_budget=4)
    assert match.total_gap == 4


def test_over_limit_gap_is_not_crossable():
    with pytest.raises(JointSubsequenceNoMatch):
        joint_subsequence_alignment(
            TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
            max_gap=1, gap_budget=4)


def test_fragment_needs_two_observed_points():
    # A single-point template can still match a two-point fragment by
    # horizontal warping; a one-point archive can never host any fragment.
    one_point_ids = np.array([101])
    with pytest.raises(JointSubsequenceNoMatch):
        joint_subsequence_alignment(
            [np.array([0.])], np.array([0.]), one_point_ids, None,
            [10.], max_gap=0, gap_budget=0)


def test_unused_between_fragment_gap_not_counted():
    # The gap between the two fragments (none here) is not charged; only
    # gaps internal to a fragment count.
    match = joint_subsequence_alignment(
        TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
        max_gap=2, gap_budget=4)
    assert match.total_gap == sum(s.gap for s in match)


def test_default_sample_ids_are_zero_based():
    values = np.array([1., 2., 3., 4.])
    match = joint_subsequence_alignment(
        [np.array([1., 2.]), np.array([3., 4.])], values, None, None,
        [1e9, 1e9], max_gap=0, gap_budget=0)
    assert match[0].segment == [0, 1]
    assert match[1].segment == [2, 3]
    assert match[0].path == [0, 1]


def test_boolean_and_string_gap_kinds_equivalent():
    bool_gaps = [(101, 104, True), (106, 109, True)]
    a = joint_subsequence_alignment(
        TEMPLATES, VALUES, SAMPLE_IDS, GAPS, MAX_VALUES,
        max_gap=2, gap_budget=4)
    b = joint_subsequence_alignment(
        TEMPLATES, VALUES, SAMPLE_IDS, bool_gaps, MAX_VALUES,
        max_gap=2, gap_budget=4)
    assert a.total_value == pytest.approx(b.total_value)
    assert [s.segment for s in a] == [s.segment for s in b]
