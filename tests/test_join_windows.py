import numpy as np
import pandas as pd
import pytest

import akimbo
import akimbo.pandas
from akimbo.joins import NestedJoinPlan

pytest.importorskip("pyarrow")


def left_frame():
    return pd.DataFrame(
        {"key": [2, 1, 2], "v": ["L0", "L1", "L2"]},
        index=pd.Index([7, 8, 7], name="ticket"),
    )


def right_frame():
    return pd.DataFrame({"key": [2, 1, 2], "w": ["R0", "R1", "R2"]})


def test_join_preserves_left_order_and_duplicate_groups():
    left, right = left_frame(), right_frame()
    out = left.ak.join(right, "key", "match")
    assert out.index.tolist() == [7, 8, 7]
    assert out.index.name == "ticket"
    assert out.ak.array["v"].tolist() == ["L0", "L1", "L2"]
    nested = out.ak.array["match"].tolist()
    assert nested[0] == [{"key": 2, "w": "R0"}, {"key": 2, "w": "R2"}]
    assert nested[1] == [{"key": 1, "w": "R1"}]
    ## L2 has the same key as L0 and must get the same complete group
    assert nested[2] == [{"key": 2, "w": "R0"}, {"key": 2, "w": "R2"}]


def test_sort_flag_does_not_reorder():
    left, right = left_frame(), right_frame()
    plain = left.ak.join(right, "key", "match").ak.array.tolist()
    sorted_ = left.ak.join(right, "key", "match", sort=True).ak.array.tolist()
    assert plain == sorted_
    assert plain[0]["v"] == "L0"
    assert plain[-1]["v"] == "L2"
    assert plain[-1]["match"] == plain[0]["match"]


def test_standard_join_format_unchanged():
    left, right = left_frame(), right_frame()
    out = akimbo.join(left.ak.array, right.ak.array, "key", "match")
    assert out.fields == ["key", "v", "ticket", "match"]
    assert out.type == akimbo.join(left.ak.array, right.ak.array, "key", "match").type


def test_join_matches_individual_standard_joins():
    """Small table: each left ticket against the standard .ak join."""
    left, right = left_frame(), right_frame()
    whole = left.ak.join(right, "key", "match").ak.array
    plan = NestedJoinPlan(left, right, "key")
    for position in range(len(left)):
        one = left.iloc[[position]]
        single = one.ak.join(right, "key", "match").ak.array
        assert single[0]["match"].tolist() == whole[position]["match"].tolist()
        window = plan.window(position, as_pandas=False)
        assert window[0]["match"].tolist() == whole[position]["match"].tolist()


def test_window_by_position_ticket_and_key():
    plan = NestedJoinPlan(left_frame(), right_frame(), "key")
    first_two = plan.window(positions=[0, 1])
    assert first_two.index.tolist() == [7, 8]
    assert first_two["v"].tolist() == ["L0", "L1"]
    assert first_two["match"].tolist()[0] == [
        {"key": 2, "w": "R0"},
        {"key": 2, "w": "R2"},
    ]

    ## duplicate label: both L0 and L2 are returned, in intake order
    by_ticket = plan.window(ticket=7)
    assert by_ticket.index.tolist() == [7, 7]
    assert by_ticket["_ak_position"].tolist() == [0, 2]
    assert by_ticket["v"].tolist() == ["L0", "L2"]

    by_key = plan.window(key=2)
    assert by_key["_ak_position"].tolist() == [0, 2]

    assert plan.loc[7].index.tolist() == [7, 7]
    assert plan.iloc[[0, 1]].index.tolist() == [7, 8]
    assert plan.position_of(7, all=True).tolist() == [0, 2]
    assert plan.label_at(1) == 8


def test_window_positions_and_source_for_each_item():
    right = right_frame()
    plan = NestedJoinPlan(left_frame(), right, "key")
    window = plan.window(all=True)
    assert window["_ak_position"].tolist() == [0, 1, 2]
    assert window["_ak_key"].tolist() == [2, 1, 2]
    assert window["_ak_source"].tolist() == [[0, 2], [1], [0, 2]]
    ## source positions index back into the original right table
    for row in range(len(window)):
        sources = window["_ak_source"].iloc[row]
        for match, source in zip(window["match"].iloc[row], sources):
            assert match == right.iloc[source].to_dict()


def test_accessor_plan_entry_point():
    plan = left_frame().ak.join_plan(right_frame(), "key")
    assert isinstance(plan, NestedJoinPlan)
    assert plan.window(ticket=7).index.tolist() == [7, 7]

    ## join(plan=True) keeps pandas labels without converting to arrays
    by_join = left_frame().ak.join(right_frame(), "key", plan=True)
    assert isinstance(by_join, NestedJoinPlan)
    assert by_join.window(ticket=7).index.tolist() == [7, 7]


def test_unmatched_left_keeps_empty_list_and_nulls():
    left = pd.DataFrame(
        {"key": [2, 1, 2, 9], "v": ["L0", "L1", "L2", "LX"]},
        index=pd.Index([7, 8, 7, 9], name="ticket"),
    )
    right = pd.DataFrame(
        {
            "key": [2, 1, 2],
            "w": ["R0", "R1", "R2"],
            "z": pd.Series([None, 5.0, None], dtype="float64"),
        }
    )
    plan = NestedJoinPlan(left, right, "key")
    out = plan.window(position=3)
    assert out.index.tolist() == [9]
    assert out["match"].iloc[0] == []
    ## null right values are kept as-is inside matched records
    matches = plan.window(position=0, as_pandas=False)[0]["match"].tolist()
    assert [m["z"] for m in matches] == [None, None]
    assert plan.window(all=True).index.tolist() == [7, 8, 7, 9]

    whole = left.ak.join(right, "key", "match").ak.array
    assert whole["match"].tolist()[3] == []
    assert whole["match"].tolist()[0][0]["z"] is None


def test_window_arrow_backed_nested_pandas():
    plan = NestedJoinPlan(left_frame(), right_frame(), "key")
    window = plan.window(position=0)
    dtype = window.dtypes["match"]
    assert isinstance(dtype, pd.ArrowDtype)
    assert "large_list" in str(dtype)
    assert isinstance(window.index, pd.Index)
    assert window.index.name == "ticket"
    assert window.loc[window.index[0], "match"] == [
        {"key": 2, "w": "R0"},
        {"key": 2, "w": "R2"},
    ]


def test_windows_always_return_intake_order():
    plan = NestedJoinPlan(left_frame(), right_frame(), "key")
    ## A selector may name rows in any order; output order is always intake order.
    assert plan.window(positions=[1, 0])["_ak_position"].tolist() == [0, 1]
    assert plan.window(positions=[2, 0])["_ak_position"].tolist() == [0, 2]
    assert plan.window(positions=slice(0, 2)).index.tolist() == [7, 8]


def test_record_metadata_matches_window():
    plan = NestedJoinPlan(left_frame(), right_frame(), "key")
    for position in range(len(plan)):
        record = plan.record(position)
        window = plan.window(position)
        assert record["source"] == window["_ak_source"].iloc[0]
        assert record["ticket"] == window.index[0]
        assert int(record["key"]) == int(window["_ak_key"].iloc[0])


def test_plan_does_not_retain_per_match_references():
    left = left_frame()
    right = right_frame()
    plan = NestedJoinPlan(left, right, "key")
    ## One right group happens twice on the left, but the plan stores one
    ## group cursor only, not a pointer per real matching pair.
    assert len(plan.grouping.right_sorted) == len(right)
    assert len(plan.grouping.left_group) == len(left)
    assert len(plan.right) == len(right)
    assert len(plan.left) == len(left)


def test_large_duplicate_keys_and_duplicate_index():
    rng = np.random.default_rng(0)
    n_left, n_right = 100_000, 60_000
    keys = np.array([1, 2, 3, 4])
    left_keys = rng.choice(keys, size=n_left)
    right_keys = rng.choice(keys, size=n_right)
    labels = rng.integers(0, 2, size=n_left)
    left = pd.DataFrame(
        {"key": left_keys, "v": np.arange(n_left)},
        index=pd.Index(labels, name="ticket"),
    )
    right = pd.DataFrame({"key": right_keys, "w": np.arange(n_right)})

    plan = NestedJoinPlan(left, right, "key")
    sample = [0, 1, 2, n_left - 1]
    window = plan.window(positions=sample)
    assert window.index.tolist() == labels[sample].tolist()
    assert window["_ak_position"].tolist() == sample
    counts = np.bincount(right_keys, minlength=5)[left_keys[sample]]
    assert window["match"].map(len).tolist() == counts.tolist()

    ## Spot-check one window against a per-key reference computed independently.
    position = sample[2]
    expected = np.nonzero(right_keys == left_keys[position])[0]
    actual = plan.window(position, as_pandas=False)[0]["_ak_source"].tolist()
    assert actual == expected.tolist()
    expected_text = right["w"].iloc[expected].tolist()
    assert [m["w"] for m in window["match"].iloc[2]] == expected_text


def test_large_windows_are_narrow():
    rng = np.random.default_rng(1)
    n_left, n_right = 100_000, 50_000
    left = pd.DataFrame(
        {
            "key": rng.integers(0, 5, size=n_left),
            "v": np.arange(n_left),
        },
        index=pd.Index(rng.integers(0, 2, size=n_left), name="ticket"),
    )
    right = pd.DataFrame(
        {"key": rng.integers(0, 5, size=n_right), "w": np.arange(n_right)}
    )
    plan = NestedJoinPlan(left, right, "key")
    narrow = plan.window(positions=[3, 4, n_left - 2])
    assert len(narrow) == 3
    ## Plan storage stays proportional to both tables, not to all match pairs
    pairs = int(plan.grouping.left_counts.sum())
    assert pairs > 100_000
    index_bytes = (
        plan.grouping.starts.nbytes
        + plan.grouping.right_sorted.nbytes
        + plan.grouping.left_group.nbytes
        + plan.grouping.left_counts.nbytes
    )
    ## If every matching pair were stored as a separate reference, the
    ## right-side index alone would need at least `pairs` entries.
    assert index_bytes < pairs * plan.grouping.right_sorted.itemsize
