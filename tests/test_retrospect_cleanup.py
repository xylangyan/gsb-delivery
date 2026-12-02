"""Tests for the Retrospect cleanup planning entry point."""

import numpy as np
import pandas as pd
import pytest

from adtk._retrospect_cleanup import (
    RetrospectAudit,
    RetrospectCleanupPlan,
    plan_retrospect_cleanup,
)


def _ledger():
    """The worked example: minutes 0, 1, 4, 9, 15 with values 1, 7, 7, 7, 9."""
    index = pd.to_datetime(
        [
            "2021-01-01 00:00:00",
            "2021-01-01 00:01:00",
            "2021-01-01 00:04:00",
            "2021-01-01 00:09:00",
            "2021-01-01 00:15:00",
        ]
    )
    return pd.Series([1.0, 7.0, 7.0, 7.0, 9.0], index=index)


def _params():
    """Retrospect parameters producing the lag column t-2."""
    return {"n_steps": 1, "step_size": 2, "till": 2}


def _shift_reference(s, k):
    """Reproduce Retrospect's t-k column with plain pandas shift."""
    return s.shift(k)


def test_value_signed_deletes_highest_cost_approved_row():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
        RetrospectAudit("descending", s.index[0], ("t-2",)),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {s.index[1]: 10, s.index[2]: 20}, **_params()
    )
    assert list(plan.deleted) == [s.index[2]]
    assert plan.freed == 20
    assert list(plan.retained.index) == [
        s.index[0],
        s.index[1],
        s.index[3],
        s.index[4],
    ]


def test_value_signed_cost_tie_breaks_by_input_row_order():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
        RetrospectAudit("descending", s.index[0], ("t-2",)),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {s.index[1]: 5, s.index[2]: 5}, **_params()
    )
    assert list(plan.deleted) == [s.index[1]]
    assert plan.freed == 5


def test_source_signed_keeps_both_rows():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
        RetrospectAudit("descending", s.index[0], ("t-2",), sign_source=True),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {s.index[1]: 10, s.index[2]: 20}, **_params()
    )
    assert list(plan.deleted) == []
    assert plan.freed == 0
    assert list(plan.retained.index) == list(s.index)


def test_baseline_report_matches_retrospect_row_order():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
        RetrospectAudit("descending", s.index[0], ("t-2",)),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {s.index[1]: 10, s.index[2]: 20}, **_params()
    )
    report = plan.report.set_index("direction")
    # Ascending t-2 of minute 15 comes from minute 4.
    assert report.loc["ascending", "baseline_source"] == s.index[2]
    assert report.loc["ascending", "baseline_value"] == 7.0
    # Descending t-2 of minute 0 also comes from minute 4.
    assert report.loc["descending", "baseline_source"] == s.index[2]
    assert report.loc["descending", "baseline_value"] == 7.0
    # After deleting minute 4 the descending cell drifts to minute 9,
    # which is fine for a value-only signature (7 == 7).
    assert report.loc["descending", "planned_source"] == s.index[3]
    assert report.loc["descending", "planned_value"] == 7.0


def test_retained_rows_reproduce_audited_cells_with_shift():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
        RetrospectAudit("descending", s.index[0], ("t-2",)),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {s.index[1]: 10, s.index[2]: 20}, **_params()
    )
    retained = plan.retained
    # Past report: ascending reading of the retained rows.
    ascending = _shift_reference(retained, 2)
    assert ascending.loc[s.index[4]] == 7.0
    # Reverse-lookup report: descending reading of the same retained rows.
    descending = _shift_reference(retained[::-1], 2)
    assert descending.loc[s.index[0]] == 7.0


def test_null_from_empty_measurement_vs_missing_predecessor():
    index = pd.to_datetime(
        ["2021-01-01 00:00:00", "2021-01-01 00:01:00", "2021-01-01 00:02:00"]
    )
    s = pd.Series([np.nan, 5.0, 7.0], index=index)
    audits = [
        # Baseline source is minute 0, an existing row with empty value.
        RetrospectAudit("ascending", index[2], ("t-2",)),
        # Baseline has no predecessor at all (only one row before minute 1).
        RetrospectAudit("ascending", index[1], ("t-2",)),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {index[0]: 5, index[1]: 5}, **_params()
    )
    # Minute 1 is an audit target and therefore always retained. Minute 0
    # can go: the value-only null it sourced may equally be reported by
    # a nonexistent predecessor.
    assert list(plan.deleted) == [index[0]]
    assert plan.freed == 5
    report = plan.report
    first = report[report["target"] == index[2]].iloc[0]
    assert pd.isna(first["baseline_value"])
    assert first["baseline_source"] == index[0]
    assert pd.isna(first["planned_value"])
    assert first["planned_source"] is None
    second = report[report["target"] == index[1]].iloc[0]
    assert pd.isna(second["baseline_value"])
    assert second["baseline_source"] is None
    assert second["planned_source"] is None


def test_source_signed_distinguishes_empty_and_missing_predecessor():
    index = pd.to_datetime(
        ["2021-01-01 00:00:00", "2021-01-01 00:01:00", "2021-01-01 00:02:00"]
    )
    s = pd.Series([np.nan, 5.0, 7.0], index=index)
    audits = [
        RetrospectAudit("ascending", index[2], ("t-2",), sign_source=True),
    ]
    plan = plan_retrospect_cleanup(
        s, audits, {index[0]: 5, index[1]: 5}, **_params()
    )
    # Deleting minute 0 removes the signed source row; deleting minute 1
    # turns the source into a nonexistent predecessor. Both are blocked.
    assert list(plan.deleted) == []
    assert plan.freed == 0
    row = plan.report.iloc[0]
    assert row["baseline_source"] == index[0]
    assert row["planned_source"] == index[0]
    assert pd.isna(row["baseline_value"])


def test_targets_and_anchors_are_always_retained():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
    ]
    # Minute 15 is an audit target and minute 9 is a frequency anchor:
    # both stay even though approved with a high payoff.
    plan = plan_retrospect_cleanup(
        s,
        audits,
        {s.index[1]: 10, s.index[3]: 1000, s.index[4]: 1000},
        anchors=[s.index[3]],
        **_params(),
    )
    assert s.index[3] not in plan.deleted
    assert s.index[4] not in plan.deleted
    assert s.index[3] in plan.retained.index
    assert s.index[4] in plan.retained.index


def test_unapproved_rows_are_never_deleted():
    s = _ledger()
    audits = [
        RetrospectAudit("ascending", s.index[4], ("t-2",)),
        RetrospectAudit("descending", s.index[0], ("t-2",)),
    ]
    plan = plan_retrospect_cleanup(s, audits, {s.index[1]: 10}, **_params())
    assert list(plan.deleted) == [s.index[1]]
    assert s.index[2] in plan.retained.index


def test_descending_input_ledger_and_input_order_tie_break():
    s = _ledger()[::-1]
    audits = [
        RetrospectAudit("ascending", s.index[0], ("t-2",)),  # minute 15
        RetrospectAudit("descending", s.index[4], ("t-2",)),  # minute 0
    ]
    approved = {s.index[3]: 5, s.index[2]: 5}  # minutes 1 and 4
    plan = plan_retrospect_cleanup(s, audits, approved, **_params())
    # Equal payoff: the row appearing first in the (descending) input,
    # i.e. minute 4, is selected.
    assert list(plan.deleted) == [pd.Timestamp("2021-01-01 00:04:00")]
    # Retained rows keep the input (descending) order.
    assert list(plan.retained.index) == [
        pd.Timestamp("2021-01-01 00:15:00"),
        pd.Timestamp("2021-01-01 00:09:00"),
        pd.Timestamp("2021-01-01 00:01:00"),
        pd.Timestamp("2021-01-01 00:00:00"),
    ]


def test_audits_as_dicts_and_lag_columns_as_ints():
    s = _ledger()
    audits = [
        {"direction": "ascending", "target": s.index[4], "columns": [2]},
        {
            "direction": "descending",
            "target": s.index[0],
            "columns": ["t-2"],
            "sign_source": True,
        },
    ]
    plan = plan_retrospect_cleanup(
        s, audits, pd.Series({s.index[1]: 10, s.index[2]: 20}), **_params()
    )
    assert isinstance(plan, RetrospectCleanupPlan)
    assert list(plan.deleted) == []
    assert set(plan.report["column"]) == {"t-2"}


def test_invalid_inputs_raise():
    s = _ledger()
    with pytest.raises(ValueError):
        plan_retrospect_cleanup(
            s,
            [RetrospectAudit("sideways", s.index[4], ("t-2",))],
            {},
            **_params(),
        )
    with pytest.raises(ValueError):
        plan_retrospect_cleanup(
            s,
            [RetrospectAudit("ascending", s.index[4], ("t-3",))],
            {},
            **_params(),
        )
    unknown_target = RetrospectAudit(
        "ascending", pd.Timestamp("2030-01-01"), ("t-2",)
    )
    with pytest.raises(ValueError):
        plan_retrospect_cleanup(s, [unknown_target], {}, **_params())
    with pytest.raises(ValueError):
        plan_retrospect_cleanup(
            s,
            [],
            {pd.Timestamp("2030-01-01"): 1},
            **_params(),
        )
