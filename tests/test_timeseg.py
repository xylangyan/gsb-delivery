"""Tests for the real-time, interval-based segmenter (`ruptures.timeseg`)."""

import pytest

from ruptures import (
    CoverageGap,
    IntervalObservation,
    NotEnoughCandidates,
    ObservationLedger,
    RealTimeSegmenter,
)


def _chemical_probe_ledger():
    """Scenario 1 ledger: A is fully observed, B has a gap, a backfill and a
    correction of that very backfill."""
    ledger = ObservationLedger(n_channels=2)
    # Channel A: 0 on [0, 5), 10 on [5, 10).
    ledger.add(obs_id=1, start=0, end=5, value=0, received_at=0, channel=0)
    ledger.add(obs_id=2, start=5, end=10, value=10, received_at=0, channel=0)
    # Channel B: 0 on [0, 1), missing on [1, 5), 6 on [5, 10).
    ledger.add(obs_id=3, start=0, end=1, value=0, received_at=0, channel=1)
    ledger.add(obs_id=4, start=5, end=10, value=6, received_at=0, channel=1)
    # Backfill: B reports 0 on [4, 5), received at book time 10.
    ledger.add(obs_id=5, start=4, end=5, value=0, received_at=10, channel=1)
    # Correction of obs 5: now 0 on [3, 4), received at book time 20.
    ledger.add(obs_id=5, start=3, end=4, value=0, received_at=20, channel=1)
    return ledger


def test_first_book_closing_must_cut_at_six():
    ledger = _chemical_probe_ledger()
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[5, 6],
        n_cuts=1,
        min_coverage=2,
    )
    # Cutoff 5: the backfill (received at 10) is not yet visible.
    result = segmenter.fit_predict(cutoff=5)
    assert result["cuts"] == [6]
    assert result["boundaries"] == [0, 6, 10]

    # Cutting at 5 would leave channel B with only one valid second in [0, 5).
    first_segment_b = result["segments"][0]["channels"][1]
    assert first_segment_b["coverage"] == pytest.approx(2.0)
    used = {
        (piece["obs_id"], piece["start"], piece["end"])
        for piece in first_segment_b["observations"]
    }
    assert used == {(3, 0, 1), (4, 5, 6)}


def test_backfill_makes_cut_at_five_best():
    ledger = _chemical_probe_ledger()
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[5, 6],
        n_cuts=1,
        min_coverage=2,
    )
    # Cutoff 15: the backfill [4, 5) is visible, the correction is not.
    result = segmenter.fit_predict(cutoff=15)
    assert result["cuts"] == [5]
    # Cutting at 5 now isolates each constant piece, hence zero total error.
    assert result["total_sse"] == pytest.approx(0.0)

    first_segment_b = result["segments"][0]["channels"][1]
    assert first_segment_b["coverage"] == pytest.approx(2.0)
    used = {
        (piece["obs_id"], piece["start"], piece["end"], piece["seconds"])
        for piece in first_segment_b["observations"]
    }
    # The backfill is the [4, 5) version at this book closing.
    assert used == {(3, 0, 1, 1.0), (5, 4, 5, 1.0)}


def test_correction_is_recomputed_per_book_closing():
    ledger = _chemical_probe_ledger()
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[5, 6],
        n_cuts=1,
        min_coverage=2,
    )

    # At the early book closing the old backfill version is what is visible.
    early = segmenter.fit_predict(cutoff=15)
    early_b = early["segments"][0]["channels"][1]["observations"]
    assert any(
        piece["obs_id"] == 5 and (piece["start"], piece["end"]) == (4, 5)
        for piece in early_b
    )

    # At the later closing, obs 5 has been replaced by the [3, 4) version.
    late = segmenter.fit_predict(cutoff=25)
    late_first_b = late["segments"][0]["channels"][1]
    assert late_first_b["coverage"] == pytest.approx(2.0)
    late_used = {
        (piece["obs_id"], piece["start"], piece["end"], piece["seconds"])
        for piece in late_first_b["observations"]
    }
    assert late_used == {(3, 0, 1, 1.0), (5, 3, 4, 1.0)}
    # Weights follow the then-current intersected time, never the old version.
    assert all(
        piece["obs_id"] != 5 or piece["start"] == 3
        for piece in late_first_b["observations"]
    )


def test_view_as_of_keeps_latest_version_and_is_sorted():
    ledger = _chemical_probe_ledger()
    early = ledger.view_as_of(15)
    late = ledger.view_as_of(25)

    early_b = {obs.obs_id: obs for obs in early[1]}
    late_b = {obs.obs_id: obs for obs in late[1]}
    assert (early_b[5].start, early_b[5].end) == (4, 5)
    assert (late_b[5].start, late_b[5].end) == (3, 4)
    # The original interval observations are untouched at every cutoff.
    assert late_b[3].start == 0 and late_b[4].start == 5
    assert [obs.start for obs in late[1]] == sorted(obs.start for obs in late[1])


def test_overlapping_valid_intervals_are_rejected():
    ledger = ObservationLedger(n_channels=1)
    ledger.add(obs_id=1, start=0, end=5, value=1, received_at=0, channel=0)
    ledger.add(obs_id=2, start=4, end=6, value=2, received_at=0, channel=0)
    with pytest.raises(ValueError):
        ledger.view_as_of(0)


def test_global_two_cut_result_is_three_and_six():
    ledger = ObservationLedger(n_channels=2)
    # A: 0 on [0, 2), 10 on [2, 7), 0 on [7, 9).
    ledger.add(obs_id=1, start=0, end=2, value=0, received_at=0, channel=0)
    ledger.add(obs_id=2, start=2, end=7, value=10, received_at=0, channel=0)
    ledger.add(obs_id=3, start=7, end=9, value=0, received_at=0, channel=0)
    # B: 2 over the whole nine seconds.
    ledger.add(obs_id=4, start=0, end=9, value=2, received_at=0, channel=1)

    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 9),
        cut_seconds=[2, 3, 5, 6, 7],
        n_cuts=2,
        min_coverage=3,
    )
    result = segmenter.fit_predict(cutoff=0)
    assert result["cuts"] == [3, 6]
    assert result["boundaries"] == [0, 3, 6, 9]
    for segment in result["segments"]:
        for channel in segment["channels"]:
            assert channel["coverage"] >= 3.0


def test_without_coverage_rule_zero_error_cuts_would_be_two_and_seven():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=2, value=0, received_at=0, channel=0)
    ledger.add(obs_id=2, start=2, end=7, value=10, received_at=0, channel=0)
    ledger.add(obs_id=3, start=7, end=9, value=0, received_at=0, channel=0)
    ledger.add(obs_id=4, start=0, end=9, value=2, received_at=0, channel=1)

    relaxed = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 9),
        cut_seconds=[2, 3, 5, 6, 7],
        n_cuts=2,
        min_coverage=0,
    )
    result = relaxed.fit_predict(cutoff=0)
    # The only zero-error combination aligns exactly with A's constant pieces.
    assert result["cuts"] == [2, 7]
    assert result["total_sse"] == pytest.approx(0.0)


def test_not_enough_candidates_is_distinct_from_coverage_gap():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=10, value=1, received_at=0, channel=0)
    ledger.add(obs_id=2, start=0, end=10, value=1, received_at=0, channel=1)
    with pytest.raises(NotEnoughCandidates):
        RealTimeSegmenter(
            ledger=ledger,
            time_range=(0, 10),
            cut_seconds=[5],
            n_cuts=2,
            min_coverage=1,
        )


def test_coverage_gap_raises_with_review_samples_and_never_drops_a_cut():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=10, value=1, received_at=0, channel=0)
    # B only observes two seconds at each end, three valid seconds are impossible
    # in both halves when cutting at 5.
    ledger.add(obs_id=2, start=0, end=2, value=1, received_at=0, channel=1)
    ledger.add(obs_id=3, start=8, end=10, value=1, received_at=0, channel=1)

    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[5],
        n_cuts=1,
        min_coverage=3,
    )
    with pytest.raises(CoverageGap) as exc_info:
        segmenter.fit_predict(cutoff=0)

    error = exc_info.value
    assert error.n_combinations == 1
    assert len(error.samples) == 1
    sample = error.samples[0]
    assert sample["cuts"] == [5]
    assert sample["n_gaps"] == 2
    flagged = {(gap["segment"], gap["channel"]) for gap in sample["gaps"]}
    assert flagged == {(0, 1), (1, 1)}
    for gap in sample["gaps"]:
        assert gap["coverage"] < gap["required"]


def test_zero_measurements_count_towards_coverage():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=4, value=0, received_at=0, channel=0)
    ledger.add(obs_id=2, start=4, end=10, value=0, received_at=0, channel=0)
    ledger.add(obs_id=3, start=0, end=10, value=0, received_at=0, channel=1)
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[4],
        n_cuts=1,
        min_coverage=3,
    )
    result = segmenter.fit_predict(cutoff=0)
    assert result["cuts"] == [4]
    for segment in result["segments"]:
        for channel in segment["channels"]:
            assert channel["coverage"] >= 3.0
            assert channel["mean"] == pytest.approx(0.0)


def test_tie_goes_to_earliest_cut_set():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=10, value=7, received_at=0, channel=0)
    ledger.add(obs_id=2, start=0, end=10, value=7, received_at=0, channel=1)
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[3, 5, 7],
        n_cuts=2,
        min_coverage=2,
    )
    result = segmenter.fit_predict(cutoff=0)
    # Every feasible combination has zero error; the earliest one wins.
    assert result["cuts"] == [3, 5]


def test_weighted_mean_and_squared_error_hand_calc():
    ledger = ObservationLedger(n_channels=1)
    ledger.add(obs_id=1, start=0, end=5, value=0, received_at=0, channel=0)
    ledger.add(obs_id=2, start=5, end=10, value=10, received_at=0, channel=0)
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[6],
        n_cuts=1,
        min_coverage=0,
    )
    result = segmenter.fit_predict(cutoff=0)
    first_channel = result["segments"][0]["channels"][0]
    # [0, 6): five seconds at 0 and one second at 10.
    assert first_channel["coverage"] == pytest.approx(6.0)
    assert first_channel["mean"] == pytest.approx(10.0 / 6.0)
    # 1 * (10 - 10/6)^2 + 5 * (0 - 10/6)^2 = 100 - 100/6
    assert first_channel["sse"] == pytest.approx(100.0 - 100.0 / 6.0)
    assert result["total_sse"] == pytest.approx(100.0 - 100.0 / 6.0)


def test_zero_cuts_returns_the_whole_range():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=10, value=3, received_at=0, channel=0)
    ledger.add(obs_id=2, start=0, end=10, value=4, received_at=0, channel=1)
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[5],
        n_cuts=0,
        min_coverage=2,
    )
    result = segmenter.fit_predict(cutoff=0)
    assert result["cuts"] == []
    assert result["boundaries"] == [0, 10]
    assert len(result["segments"]) == 1


def test_cut_may_split_an_observation():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=10, value=5, received_at=0, channel=0)
    ledger.add(obs_id=2, start=0, end=10, value=5, received_at=0, channel=1)
    segmenter = RealTimeSegmenter(
        ledger=ledger,
        time_range=(0, 10),
        cut_seconds=[5],
        n_cuts=1,
        min_coverage=1,
    )
    result = segmenter.fit_predict(cutoff=0)
    left = result["segments"][0]["channels"][0]["observations"]
    right = result["segments"][1]["channels"][0]["observations"]
    assert (left[0]["obs_id"], left[0]["start"], left[0]["end"]) == (1, 0, 5)
    assert (right[0]["obs_id"], right[0]["start"], right[0]["end"]) == (1, 5, 10)


def test_invalid_arguments():
    ledger = ObservationLedger(n_channels=2)
    ledger.add(obs_id=1, start=0, end=10, value=1, received_at=0, channel=0)
    ledger.add(obs_id=2, start=0, end=10, value=1, received_at=0, channel=1)
    with pytest.raises(ValueError):
        RealTimeSegmenter(
            ledger=ledger,
            time_range=(0, 10),
            cut_seconds=[0, 10],  # cuts must be strictly inside the range
            n_cuts=1,
            min_coverage=1,
        )
    with pytest.raises(ValueError):
        IntervalObservation(obs_id=1, start=5, end=5, value=1, received_at=0, channel=0)
