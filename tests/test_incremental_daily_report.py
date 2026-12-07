"""Acceptance tests for the incremental DoubleRolling daily-report entry.

These tests encode the pump-station scenario from the task statement:

* center mode, left window 4 minutes (time based, closed left), right window
  2 rows, sum on both sides, min valid counts 1 and 2, result right-minus-left;
* six fixed-id samples at minutes 0, 1, 4, 9, 12, 15 with values
  2, 5, 7, 11, 13, 17;
* one batch correction moves the id at minute 9 (value unchanged) to minute 3;
* published diffs at minutes 4 and 1 and 12 change exactly as specified, the
  moved sample reappears at minute 3 and its minute-9 row is withdrawn;
* an empty reading exactly at the second row of the right window makes that
  side uncomputable and the next valid row stays outside the window.

The core module only needs pandas/numpy, so this file collects in the pinned
environment without statsmodels/scikit-learn.  The test that drives the real
``adtk.transformer.DoubleRollingAggregate`` skips when those optional ADTK
dependencies are not installed.
"""

import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import adtk
from adtk.daily_report import (
    BatchUpdate,
    IncrementalDoubleRollingAggregate,
    IncrementalDoubleRollingDailyReport,
    reference_double_rolling_diff,
)

MINUTE_ORIGIN = pd.Timestamp("1970-01-01")
SCENARIO_IDS = ["S0", "S1", "S2", "S3", "S4", "S5"]
SCENARIO_MINUTES = [0, 1, 4, 9, 12, 15]
SCENARIO_VALUES = [2, 5, 7, 11, 13, 17]


def minute_ts(minute):
    return MINUTE_ORIGIN + pd.Timedelta(minutes=int(minute))


def make_scenario_report(**kwargs):
    report = IncrementalDoubleRollingDailyReport(**kwargs)
    report.register(
        [(sid, minute, value) for sid, minute, value in
         zip(SCENARIO_IDS, SCENARIO_MINUTES, SCENARIO_VALUES)]
    )
    return report


def is_nan(value):
    return value is None or (isinstance(value, float) and math.isnan(value))


def assert_diff_matches(report, times_minutes, values, **params):
    """The tracker's current series equals the from-scratch ADTK-style read."""
    expected = reference_double_rolling_diff(times_minutes, values, **params)
    actual = report.diff_series()
    assert len(actual) == len(expected)
    for i, (expected_value, actual_value) in enumerate(zip(expected.iloc, actual.iloc)):
        if is_nan(expected_value):
            assert is_nan(actual_value), (i, expected_value, actual_value)
        else:
            assert float(expected_value) == float(actual_value), (
                i, expected_value, actual_value
            )


# ---------------------------------------------------------------------------
# The worked example from the prompt
# ---------------------------------------------------------------------------

def test_first_registration_publishes_original_diffs():
    report = make_scenario_report()
    assert report.version() == 1

    result = report.full_report()  # already indexed by sample original id
    assert result.index.name == "sample_id"
    assert result.loc["S1", "diff"] == 10
    assert result.loc["S2", "diff"] == 11
    assert result.loc["S4", "diff"] == 19
    # Boundary/edge rows are uncomputable under min_periods (1 left / 2 right).
    assert is_nan(result.loc["S0", "diff"])
    assert is_nan(result.loc["S3", "diff"])
    assert is_nan(result.loc["S5", "diff"])

    assert_diff_matches(report, SCENARIO_MINUTES, SCENARIO_VALUES)

    # The original two-side sources for the minute-4 row.
    sources_s2 = report.window_sources("S2")
    assert sources_s2["diff"] == 11
    assert sources_s2["left"]["member_ids"] == ["S0", "S1"]
    assert sources_s2["left"]["valid_count"] == 2
    assert sources_s2["left"]["sum"] == 7
    assert sources_s2["right"]["member_ids"] == ["S2", "S3"]
    assert sources_s2["right"]["valid_count"] == 2
    assert sources_s2["right"]["sum"] == 18


def test_correction_move_batch_emits_only_affected_rows():
    report = make_scenario_report()
    update = report.apply_corrections([{"sample_id": "S3", "time": 3}])

    assert isinstance(update, BatchUpdate)
    assert update.version == 2
    # Exactly the four rows whose report outcome can change are delivered.
    assert set(update.changed_ids) == {"S1", "S2", "S3", "S4"}
    assert set(update.rows.index) == {"S1", "S2", "S3", "S4"}
    assert len(update) == 4 and bool(update)

    rows = update.rows
    # Minute 4 (S2): 11 -> 2; left gains the moved original, right swaps in S4.
    s2 = rows.loc["S2"]
    assert s2["old_time"] == minute_ts(4)
    assert s2["time"] == minute_ts(4)
    assert s2["old_diff"] == 11
    assert s2["diff"] == 2
    assert s2["diff_changed"] and not s2["time_changed"]

    # Minute 1 (S1): 10 -> 14 because the moved S3 becomes its next right row.
    s1 = rows.loc["S1"]
    assert s1["old_diff"] == 10
    assert s1["diff"] == 14

    # Minute 12 (S4): 19 -> uncomputable once S3 leaves the left coverage.
    s4 = rows.loc["S4"]
    assert s4["old_diff"] == 19
    assert is_nan(s4["diff"])
    assert s4["diff_changed"]

    # The moved original is published at its new time (and counted as a
    # time change); its old minute-9 position is retracted.
    s3 = rows.loc["S3"]
    assert s3["old_time"] == minute_ts(9)
    assert s3["time"] == minute_ts(3)
    assert s3["time_changed"]
    assert set(update.retracted_rows.index) == {"S3"}
    assert update.retracted_rows.loc["S3", "time"] == minute_ts(9)

    # Unchanged samples are not delivered at all.
    assert "S0" not in rows.index and "S5" not in rows.index

    # The committed full report is the final-table result.
    current = report.full_report()
    assert current.loc["S2", "diff"] == 2
    assert current.loc["S1", "diff"] == 14
    assert is_nan(current.loc["S4", "diff"])
    assert current.loc["S3", "time"] == minute_ts(3)
    # No row remains at minute 9; a row exists at minute 3.
    assert minute_ts(9) not in set(report.report_by_time().index)
    assert minute_ts(3) in set(report.report_by_time().index)

    assert_diff_matches(
        report, [0, 1, 3, 4, 12, 15], [2, 5, 11, 7, 13, 17]
    )


def test_new_version_sources_show_swaps_and_valid_counts():
    report = make_scenario_report()
    report.apply_corrections([{"sample_id": "S3", "time": 3}])

    # S2 (minute 4): left swaps the moved S3 in; right swaps S3 out and S4 in.
    s2 = report.window_sources("S2")
    assert s2["left"]["member_ids"] == ["S0", "S1", "S3"]
    assert s2["left"]["valid_ids"] == ["S0", "S1", "S3"]
    assert s2["left"]["valid_count"] == 3
    assert s2["left"]["sum"] == 18
    assert s2["left"]["min_valid_count"] == 1
    assert s2["right"]["member_ids"] == ["S2", "S4"]
    assert s2["right"]["valid_count"] == 2
    assert s2["right"]["sum"] == 20
    assert s2["right"]["min_valid_count"] == 2
    assert s2["diff"] == 2

    # S1 (minute 1): right window now starts [S1, S3] with sum 16.
    s1 = report.window_sources("S1")
    assert s1["left"]["member_ids"] == ["S0"]
    assert s1["left"]["valid_count"] == 1
    assert s1["right"]["member_ids"] == ["S1", "S3"]
    assert s1["right"]["valid_count"] == 2
    assert s1["right"]["sum"] == 16
    assert s1["diff"] == 14

    # S4 (minute 12): left coverage loses S3 entirely -> 0 valid < threshold 1.
    s4 = report.window_sources("S4")
    assert s4["left"]["member_ids"] == []
    assert s4["left"]["valid_count"] == 0
    assert s4["left"]["sum"] is None
    assert not s4["left"]["computable"]
    assert s4["right"]["member_ids"] == ["S4", "S5"]
    assert s4["right"]["valid_count"] == 2
    assert s4["right"]["sum"] == 30
    assert s4["diff"] is None


def test_sources_reflect_swaps_even_when_diff_unchanged():
    # Sparse schedule so moving B does not collide and X's right sum stays
    # identical after swapping B for C (both carry value 10).
    report = IncrementalDoubleRollingDailyReport()
    report.register([("X", 4, 0), ("B", 5, 10), ("C", 8, 10), ("D", 20, 100)])

    before = report.window_sources("X")
    assert before["right"]["member_ids"] == ["X", "B"]
    assert before["right"]["sum"] == 10
    diff_before = report.get_result("X")["diff"]

    update = report.apply_corrections([{"sample_id": "B", "time": 21}])
    after = report.window_sources("X")

    assert after["right"]["member_ids"] == ["X", "C"]
    assert after["right"]["valid_count"] == 2
    assert after["right"]["sum"] == 10
    assert report.get_result("X")["diff"] == diff_before
    # X has neither a time nor a diff change -> it is not delivered, but its
    # queried sources already show the new version's swapped rows.
    assert "X" not in update.rows.index
    assert "B" in update.changed_ids and "C" in update.changed_ids

    # D gains the moved B as its second right row; D's diff stays
    # uncomputable because its left window is empty (NaN == NaN).
    d_sources = report.window_sources("D")
    assert d_sources["right"]["member_ids"] == ["D", "B"]
    assert d_sources["right"]["valid_count"] == 2
    assert d_sources["diff"] is None
    assert "D" not in update.rows.index


def test_empty_reading_at_right_window_second_row_stays_local():
    report = IncrementalDoubleRollingDailyReport()
    report.register(
        [("E0", 0, 10), ("E1", 1, None), ("E2", 2, 30), ("E3", 3, 40), ("E4", 4, 50)]
    )

    sources_e0 = report.window_sources("E0")
    right = sources_e0["right"]
    # The empty reading is exactly the second row of the 2-row right window.
    assert [member["sample_id"] for member in right["members"]] == ["E0", "E1"]
    assert right["members"][1]["value"] is None
    assert right["members"][1]["valid"] is False
    assert right["member_ids"] == ["E0", "E1"]
    assert right["valid_ids"] == ["E0"]
    assert right["valid_count"] == 1
    assert right["sum"] is None  # 1 valid < right_min_periods=2
    assert not right["computable"]
    assert sources_e0["diff"] is None
    # The next valid row (E2) is outside the fixed row window.
    assert "E2" not in right["member_ids"]
    assert "E2" not in right["valid_ids"]

    # The whole series matches the from-scratch ADTK-style read.
    assert_diff_matches(
        report, [0, 1, 2, 3, 4], [10, None, 30, 40, 50]
    )
    series = report.diff_series()
    assert is_nan(series.loc[minute_ts(0)])
    assert is_nan(series.loc[minute_ts(1)])
    assert series.loc[minute_ts(2)] == 60
    assert series.loc[minute_ts(3)] == 50
    assert is_nan(series.loc[minute_ts(4)])


# ---------------------------------------------------------------------------
# Repeated / multi-id batches and input formats
# ---------------------------------------------------------------------------

def test_repeated_batches_and_multi_id_value_time_changes():
    report = make_scenario_report()
    report.apply_corrections([{"sample_id": "S3", "time": 3}])

    second = report.apply_corrections(
        [
            {"sample_id": "S2", "value": 100},
            {"sample_id": "S5", "time": 16, "value": 18},
            {"sample_id": "S0", "value": None},
        ]
    )
    assert report.version() == 3
    assert len(second) >= 1
    # Batch log keeps every accepted batch.
    assert [entry["version"] for entry in report.batch_log] == [1, 2, 3]
    assert report.batch_log[2]["n_corrections"] == 3

    # Final table: S0 stays at minute 0 but its reading is cleared; S5 moves
    # 15 -> 16 with value 18; S2's value becomes 100; S3 remains at minute 3.
    final_minutes = [0, 1, 3, 4, 12, 16]
    final_values = [None, 5, 11, 100, 13, 18]
    assert report.get_record("S0") == (minute_ts(0), None)
    assert report.get_record("S5") == (minute_ts(16), 18)

    assert_diff_matches(report, final_minutes, final_values)

    # A third batch whose fields already match the committed state delivers
    # no changed rows.
    noop = report.apply_corrections([{"sample_id": "S1", "time": 1, "value": 5}])
    assert len(noop) == 0
    assert bool(noop) is False
    assert report.version() == 4  # the batch receipt is still recorded


def test_batch_without_external_change_emits_empty():
    report = make_scenario_report()
    update = report.apply_corrections([{"sample_id": "S0", "value": 2}])
    assert len(update) == 0
    assert update.changed_ids == []
    assert update.candidate_ids  # neighbourhood was still inspected
    assert_diff_matches(report, SCENARIO_MINUTES, SCENARIO_VALUES)


def test_accepts_dataframe_chinese_columns_and_mapping():
    df = pd.DataFrame(
        {"编号": SCENARIO_IDS, "时间": SCENARIO_MINUTES, "读数": SCENARIO_VALUES}
    )
    report = IncrementalDoubleRollingDailyReport()
    full = report.register(df)
    assert list(full.index) == SCENARIO_IDS  # registered order preserved in frame?
    # full_report is time-sorted; ids are the same set.
    assert set(full.index) == set(SCENARIO_IDS)
    assert full.loc["S2", "diff"] == 11

    mapping = {sid: (minute, value) for sid, minute, value in
               zip(SCENARIO_IDS, SCENARIO_MINUTES, SCENARIO_VALUES)}
    report2 = IncrementalDoubleRollingDailyReport()
    report2.register(mapping)
    assert report2.get_result("S4")["diff"] == 19

    # Three parallel sequences and dict-style corrections.
    report3 = IncrementalDoubleRollingDailyReport()
    report3.register(SCENARIO_IDS, SCENARIO_MINUTES, SCENARIO_VALUES)
    update = report3.apply_corrections({"S3": {"time": 3}})
    assert set(update.changed_ids) == {"S1", "S2", "S3", "S4"}

    # DataFrame correction batch.
    report4 = make_scenario_report()
    corr_df = pd.DataFrame({"sample_id": ["S3"], "time": [3]})
    update4 = report4.apply_corrections(corr_df)
    assert "S3" in update4.changed_ids


def test_real_datetime_index_coordinates_match_reference():
    base = pd.Timestamp("2026-01-01")
    times = [base + pd.Timedelta(minutes=m) for m in SCENARIO_MINUTES]
    report = IncrementalDoubleRollingDailyReport()
    report.register(list(zip(SCENARIO_IDS, times, SCENARIO_VALUES)))
    expected = reference_double_rolling_diff(times, SCENARIO_VALUES)
    actual = report.diff_series()
    pd.testing.assert_index_equal(actual.index, expected.index, check_names=False)
    pd.testing.assert_series_equal(
        actual.astype("float64"), expected.astype("float64"), check_names=False
    )


# ---------------------------------------------------------------------------
# Parameter coverage and ADTK bridge / aliases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "L,R,ML,MR",
    [
        (4, 2, 1, 2),
        (1, 1, 1, 1),
        (2, 3, 1, 2),
        (5, 2, 2, 2),
        (10, 4, 1, 3),
    ],
)
def test_custom_parameters_match_reference(L, R, ML, MR):
    rng = np.random.default_rng(42)
    minutes = sorted(rng.choice(np.arange(0, 120), size=24, replace=False).tolist())
    values = [
        None if rng.random() < 0.2 else int(rng.integers(-10, 40))
        for _ in minutes
    ]
    report = IncrementalDoubleRollingDailyReport(
        left_window_minutes=L,
        right_window_rows=R,
        left_min_periods=ML,
        right_min_periods=MR,
    )
    report.register([(f"P{i}", t, v) for i, (t, v) in enumerate(zip(minutes, values))])
    assert_diff_matches(
        report, minutes, values,
        left_window_minutes=L, right_window_rows=R,
        left_min_periods=ML, right_min_periods=MR,
    )

    # A correction batch with moves/value edits still matches the final read.
    batch = [
        {"sample_id": "P3", "time": minutes[0] + 120},
        {"sample_id": "P7", "value": 99},
        {"sample_id": "P11", "value": None},
    ]
    report.apply_corrections(batch)
    records = {sid: report.get_record(sid) for sid in [f"P{i}" for i in range(24)]}
    ordered = sorted(records.items(), key=lambda kv: kv[1][0])
    final_minutes = [int((t - MINUTE_ORIGIN) / pd.Timedelta(minutes=1)) for _, (t, _) in ordered]
    final_values = [v for _, (_, v) in ordered]
    assert_diff_matches(
        report, final_minutes, final_values,
        left_window_minutes=L, right_window_rows=R,
        left_min_periods=ML, right_min_periods=MR,
    )


def test_constructor_validation():
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport(left_window_minutes=0)
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport(right_window_rows=-2)
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport(left_min_periods=0)
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport(right_window_rows=2, right_min_periods=3)


def test_registration_and_correction_validation():
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport().register(
            [("A", 0, 1), ("B", 0, 2)]  # duplicate time
        )
    report = make_scenario_report()
    with pytest.raises(KeyError):
        report.apply_corrections([{"sample_id": "NOPE", "time": 1}])
    # Moving S0 onto S1's time would violate time uniqueness in the final batch.
    with pytest.raises(ValueError):
        report.apply_corrections([{"sample_id": "S0", "time": 1}])
    # Failed batch must not mutate the committed version.
    assert report.get_result("S0")["time"] == minute_ts(0)
    assert report.version() == 1


def test_locality_scale_only_touches_neighbourhood():
    """A correction in a large mostly-unrelated volume is a local update."""
    n_samples = 5000
    minutes = [i * 60 for i in range(n_samples)]  # hourly grid vs 4-min left window
    ids = [f"P{i}" for i in range(n_samples)]
    report = IncrementalDoubleRollingDailyReport()
    report.register([(sid, minute, (i * 7) % 100)
                     for i, (sid, minute) in enumerate(zip(ids, minutes))])

    # Move P5 (minute 300) to a free off-grid slot just after the last row.
    new_time = (n_samples - 1) * 60 + 30
    update = report.apply_corrections([{"sample_id": "P5", "time": new_time}])

    # The inspected neighbourhood is bounded by the two window reaches on
    # both old and new positions, not by the volume size.
    assert len(update.candidate_ids) <= 10
    assert "P5" in update.changed_ids
    assert set(update.retracted_rows.index) == {"P5"}

    # Every committed row still equals the from-scratch read on the final table.
    records = {sid: report.get_record(sid) for sid in ids}
    records["P5"] = (minute_ts(new_time), (5 * 7) % 100)
    ordered = sorted(records.items(), key=lambda kv: kv[1][0])
    final_minutes = [int((t - MINUTE_ORIGIN) / pd.Timedelta(minutes=1))
                     for _, (t, _) in ordered]
    final_values = [value for _, (_, value) in ordered]
    assert_diff_matches(report, final_minutes, final_values)


def test_randomized_incremental_invariant_against_brute_force():
    rng = np.random.default_rng(1160182)

    def brute(records, L, R, ML, MR):
        ordered = sorted(records.items(), key=lambda kv: kv[1][0])
        times = [t for _, (t, _) in ordered]
        brute_ids = [sid for sid, _ in ordered]
        expected = {}
        for position, (sid, (minute, value)) in enumerate(ordered):
            left = [brute_ids[q] for q in range(position)
                    if minute - L <= times[q] < minute]
            right = [brute_ids[q] for q in range(position, min(len(ordered), position + R))]
            left_values = [records[item][1] for item in left if records[item][1] is not None]
            right_values = [records[item][1] for item in right if records[item][1] is not None]
            left_sum = sum(left_values) if len(left_values) >= ML else None
            right_sum = sum(right_values) if len(right_values) >= MR else None
            diff = right_sum - left_sum if left_sum is not None and right_sum is not None else None
            expected[sid] = (diff, left, right, len(left_values), len(right_values))
        return expected

    for trial in range(60):
        L = int(rng.choice([1, 2, 3, 4, 6]))
        R = int(rng.choice([1, 2, 3]))
        ML = int(rng.choice([1, 1, 2]))
        MR = min(int(rng.choice([1, 2])), R)
        n_samples = int(rng.integers(2, 30))
        minutes = sorted(rng.choice(np.arange(0, 240), size=n_samples, replace=False).tolist())
        ids = [f"R{trial}_{i}" for i in range(n_samples)]
        records = {
            sid: (minute, None if rng.random() < 0.2 else int(rng.integers(-20, 50)))
            for sid, minute in zip(ids, minutes)
        }
        report = IncrementalDoubleRollingDailyReport(L, R, ML, MR)
        report.register([(sid, minute, value) for sid, (minute, value) in records.items()])

        for _batch in range(3):
            batch = []
            free_times = set(range(0, 300)) - {minute for minute, _ in records.values()}
            for _ in range(int(rng.integers(1, 4))):
                sid = str(rng.choice(ids))
                change = {"sample_id": sid}
                if rng.random() < 0.7:
                    new_minute = int(rng.choice(sorted(free_times)))
                    free_times.discard(new_minute)
                    free_times.add(records[sid][0])
                    change["time"] = new_minute
                    records[sid] = (new_minute, records[sid][1])
                if rng.random() < 0.6:
                    new_value = None if rng.random() < 0.25 else int(rng.integers(-20, 50))
                    change["value"] = new_value
                    records[sid] = (records[sid][0], new_value)
                batch.append(change)
            report.apply_corrections(batch)

            expected = brute(records, L, R, ML, MR)
            for sid, (diff, left_members, right_members, left_count, right_count) in expected.items():
                sources = report.window_sources(sid)
                assert sources["left"]["member_ids"] == left_members
                assert sources["right"]["member_ids"] == right_members
                assert sources["left"]["valid_count"] == left_count
                assert sources["right"]["valid_count"] == right_count
                actual_diff = sources["diff"]
                if diff is None:
                    assert is_nan(actual_diff)
                else:
                    assert float(actual_diff) == float(diff)


def test_simultaneous_swap_chain_moves_are_batch_safe():
    # Three samples exchange minute slots in one batch (final schedule unique).
    report = IncrementalDoubleRollingDailyReport()
    report.register(
        [("A", 0, 2), ("B", 1, 5), ("C", 4, 7), ("D", 9, 11), ("E", 12, 13)]
    )
    update = report.apply_corrections(
        [
            {"sample_id": "A", "time": 1},
            {"sample_id": "B", "time": 4},
            {"sample_id": "C", "time": 0},
        ]
    )
    assert len(update) > 0
    final_order = [sid for sid, _ in
                   sorted(((sid, report.get_record(sid)[0]) for sid in "ABCDE"),
                          key=lambda item: item[1])]
    assert final_order == ["C", "A", "B", "D", "E"]
    assert report.get_record("C")[0] == minute_ts(0)
    assert report.get_record("A")[0] == minute_ts(1)
    assert report.get_record("B")[0] == minute_ts(4)
    assert set(update.retracted_rows.index) == {"A", "B", "C"}
    assert_diff_matches(
        report, [0, 1, 4, 9, 12], [7, 2, 5, 11, 13]
    )


def test_aliases_and_top_level_exports():
    assert adtk.IncrementalDoubleRollingAggregate is IncrementalDoubleRollingDailyReport
    assert IncrementalDoubleRollingAggregate is IncrementalDoubleRollingDailyReport
    from adtk.incremental import (
        CorrectionDoubleRollingAggregate,
        DoubleRollingCorrectionTracker,
        DoubleRollingIncrementalReport,
        DailyDoubleRollingReport,
    )
    assert CorrectionDoubleRollingAggregate is IncrementalDoubleRollingDailyReport
    assert DoubleRollingCorrectionTracker is IncrementalDoubleRollingDailyReport
    assert DoubleRollingIncrementalReport is IncrementalDoubleRollingDailyReport
    assert DailyDoubleRollingReport is IncrementalDoubleRollingDailyReport

    tracker = DoubleRollingCorrectionTracker()
    tracker.register([("A", 0, 2), ("B", 1, 5), ("C", 4, 7)])
    # B's diff is 12 - 2 = 10; raising A's reading changes B's left sum.
    update = tracker.update([{"sample_id": "A", "value": 20}])
    assert "B" in update.rows.index
    assert update.rows.loc["B", "diff"] == 12 - 20


def test_from_double_rolling_duck_typed_model():
    model = SimpleNamespace(
        window=("4min", 2),
        agg="sum",
        agg_params=None,
        center=True,
        min_periods=(1, 2),
        diff="diff",
    )
    report = IncrementalDoubleRollingDailyReport.from_double_rolling(model)
    assert (
        report.left_window_minutes,
        report.right_window_rows,
        report.left_min_periods,
        report.right_min_periods,
    ) == (4, 2, 1, 2)

    bad = SimpleNamespace(
        window=(4, 2), agg="sum", center=True, min_periods=(1, 2), diff="diff"
    )
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport.from_double_rolling(bad)


def test_adtk_style_constructor_and_series_with_ids():
    report = IncrementalDoubleRollingAggregate(
        window=("4min", 2), min_periods=(1, 2), center=True, agg="sum", diff="diff"
    )
    assert (
        report.left_window_minutes,
        report.right_window_rows,
        report.left_min_periods,
        report.right_min_periods,
    ) == (4, 2, 1, 2)

    # Default thresholds mirror pandas/ADTK defaults for this shape: (1, R).
    report_defaults = IncrementalDoubleRollingDailyReport(window=("3min", 3))
    assert (
        report_defaults.left_window_minutes,
        report_defaults.right_window_rows,
        report_defaults.left_min_periods,
        report_defaults.right_min_periods,
    ) == (3, 3, 1, 3)

    # Time-indexed Series plus explicit fixed ids.
    index = pd.DatetimeIndex([minute_ts(m) for m in SCENARIO_MINUTES])
    series = pd.Series(SCENARIO_VALUES, index=index)
    report_series = IncrementalDoubleRollingDailyReport()
    report_series.register(series, ids=SCENARIO_IDS)
    assert report_series.get_result("S2")["diff"] == 11
    update = report_series.apply_corrections([{"sample_id": "S3", "time": 3}])
    assert set(update.changed_ids) == {"S1", "S2", "S3", "S4"}

    # Unsupported shapes are rejected by the fast specialized entry.
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport(window=("4min", 2), agg="mean")
    with pytest.raises(ValueError):
        IncrementalDoubleRollingDailyReport(window=(4, 2))  # left must be a time offset


def test_real_adtk_double_rolling_equivalence():
    pytest.importorskip("statsmodels")
    pytest.importorskip("sklearn")
    from adtk.transformer import DoubleRollingAggregate

    base = pd.Timestamp("2026-01-01")

    def real_read(minutes, values):
        index = pd.DatetimeIndex([base + pd.Timedelta(minutes=m) for m in minutes])
        series = pd.Series(values, index=index, dtype="float64")
        model = DoubleRollingAggregate(
            window=("4min", 2),
            agg="sum",
            min_periods=(1, 2),
            center=True,
            diff="diff",
        )
        return model.transform(series)

    original = real_read(SCENARIO_MINUTES, SCENARIO_VALUES)
    assert original.loc[base + pd.Timedelta(minutes=1)] == 10
    assert original.loc[base + pd.Timedelta(minutes=4)] == 11
    assert original.loc[base + pd.Timedelta(minutes=12)] == 19

    report = make_scenario_report()
    report.apply_corrections([{"sample_id": "S3", "time": 3}])
    final = real_read([0, 1, 3, 4, 12, 15], [2, 5, 11, 7, 13, 17])
    actual = report.diff_series()
    for moment, expected in final.items():
        minute = int((moment - base) / pd.Timedelta(minutes=1))
        got = actual.loc[minute_ts(minute)]
        assert (is_nan(expected) and is_nan(got)) or float(expected) == float(got)

    # The ADTK-side class next to DoubleRollingAggregate is a thin subclass
    # of the dependency-light engine and defaults to the prompt parameters.
    from adtk.transformer import IncrementalDoubleRollingAggregate as AdtkEntry

    assert issubclass(AdtkEntry, IncrementalDoubleRollingDailyReport)
    adtk_entry = AdtkEntry()
    assert (
        adtk_entry.left_window_minutes,
        adtk_entry.right_window_rows,
        adtk_entry.left_min_periods,
        adtk_entry.right_min_periods,
    ) == (4, 2, 1, 2)
