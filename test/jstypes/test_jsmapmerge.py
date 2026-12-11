from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from v8serialize.jstypes import JSObject
from v8serialize.jstypes.jsmap import JSMap
from v8serialize.jstypes.jsmapmerge import (
    KeyApproval,
    MergedSnapshotMap,
    SnapshotEntry,
    SnapshotMapMerger,
    merge_snapshot_maps,
)

ObjectsByName = dict[str, JSObject[Any]]
SnapshotsByName = dict[str, JSMap[Any, Any]]


@pytest.fixture
def cross_referencing_snapshots() -> tuple[
    ObjectsByName, ObjectsByName, SnapshotsByName
]:
    a1, a2 = JSObject(name="A1"), JSObject(name="A2")
    b1, b2 = JSObject(name="B1"), JSObject(name="B2")
    snapshots: SnapshotsByName = {
        "甲": JSMap([(a1, a2), (a2, a1)]),
        "乙": JSMap([(b1, b2), (b2, b1)]),
    }
    return {"a1": a1, "a2": a2}, {"b1": b1, "b2": b2}, snapshots


def approvals_cheapest_first(a: ObjectsByName, b: ObjectsByName) -> list[KeyApproval]:
    return [
        KeyApproval(a["a1"], b["b1"], cost=1),
        KeyApproval(a["a1"], b["b2"], cost=2),
        KeyApproval(a["a2"], b["b1"], cost=3),
    ]


def test_approved_keys_merge_into_minimal_mutually_referencing_keys(
    cross_referencing_snapshots: tuple[ObjectsByName, ObjectsByName, SnapshotsByName],
) -> None:
    a, b, snapshots = cross_referencing_snapshots
    merged = merge_snapshot_maps(snapshots, approvals_cheapest_first(a, b))

    assert merged.conflicts == ()
    # Fewest object keys wins: two groups {a1, b2} and {a2, b1}, even though
    # the cheapest approved pair is a1/b1.
    assert len(merged) == 2
    assert list(merged.map.items()) == [(a["a1"], a["a2"]), (a["a2"], a["a1"])]
    # The two merged keys reference each other, like the originals did.
    assert merged[a["a1"]] is a["a2"]
    assert merged[a["a2"]] is a["a1"]


def test_merged_map_is_queryable_with_any_snapshot_objects(
    cross_referencing_snapshots: tuple[ObjectsByName, ObjectsByName, SnapshotsByName],
) -> None:
    a, b, snapshots = cross_referencing_snapshots
    merged = merge_snapshot_maps(snapshots, approvals_cheapest_first(a, b))

    assert isinstance(merged, Mapping)
    assert isinstance(merged.map, JSMap)
    # Original object keys from either snapshot locate the merged keys.
    assert merged[b["b1"]] is a["a1"]
    assert merged[b["b2"]] is a["a2"]
    assert merged.canonical_key("甲", a["a1"]) is a["a1"]
    assert merged.canonical_key("乙", b["b2"]) is a["a1"]
    assert merged.canonical_key("乙", b["b1"]) is a["a2"]


def test_merged_keys_look_back_every_original_entry(
    cross_referencing_snapshots: tuple[ObjectsByName, ObjectsByName, SnapshotsByName],
) -> None:
    a, b, snapshots = cross_referencing_snapshots
    merged = merge_snapshot_maps(snapshots, approvals_cheapest_first(a, b))

    assert merged.origin_items(a["a1"]) == {
        "甲": (a["a1"], a["a2"]),
        "乙": (b["b2"], b["b1"]),
    }
    assert merged.origin_items(a["a2"]) == {
        "甲": (a["a2"], a["a1"]),
        "乙": (b["b1"], b["b2"]),
    }
    # Lookback works from any original key, not just canonical keys.
    assert merged.origin_items(b["b1"]) == merged.origin_items(a["a2"])
    assert merged.origin_key("乙", a["a1"]) is b["b2"]
    assert merged.origin_value("乙", a["a1"]) is b["b1"]
    # Following a merged reference reaches the other group's origins.
    assert merged.origin_items(merged[a["a1"]]) == merged.origin_items(a["a2"])


def test_conflicting_values_keep_four_independent_keys(
    cross_referencing_snapshots: tuple[ObjectsByName, ObjectsByName, SnapshotsByName],
) -> None:
    a, b, _snapshots = cross_referencing_snapshots
    # Second version: a2's value is the number 1, b1's is True; the other keys
    # keep their old references.
    snapshots = {
        "甲": JSMap([(a["a1"], a["a2"]), (a["a2"], 1)]),
        "乙": JSMap([(b["b1"], True), (b["b2"], b["b1"])]),
    }
    merged = merge_snapshot_maps(snapshots, approvals_cheapest_first(a, b))

    assert len(merged) == 4
    assert merged[a["a1"]] is a["a2"]
    assert merged[a["a2"]] == 1
    assert merged[b["b1"]] is True
    assert merged[b["b2"]] is b["b1"]
    # Each snapshot's lookback recognises its own actual keys.
    assert merged.origin_items(a["a1"]) == {"甲": (a["a1"], a["a2"])}
    assert merged.origin_items(a["a2"]) == {"甲": (a["a2"], 1)}
    assert merged.origin_items(b["b1"]) == {"乙": (b["b1"], True)}
    assert merged.origin_items(b["b2"]) == {"乙": (b["b2"], b["b1"])}
    # The scalar values 1 and True are not shared or unified.
    assert merged[a["a2"]] == 1
    assert merged[b["b1"]] is True

    conflict = next(
        conflict
        for conflict in merged.conflicts
        if conflict.reason == "scalar values differ"
    )
    assert SnapshotEntry("甲", a["a2"], 1) in conflict.origins
    assert SnapshotEntry("乙", b["b1"], True) in conflict.origins


def test_same_scalar_key_with_different_values_conflicts_and_keeps_sources() -> None:
    merged = merge_snapshot_maps({"甲": JSMap([("x", 1)]), "乙": JSMap([("x", 2)])})

    assert len(merged) == 0
    assert "x" not in merged
    with pytest.raises(KeyError):
        merged.canonical_key("甲", "x")
    (conflict,) = merged.conflicts
    assert conflict.origins == (
        SnapshotEntry("甲", "x", 1),
        SnapshotEntry("乙", "x", 2),
    )
    assert conflict.reason == "scalar values differ"


def test_same_scalar_key_with_equal_values_is_shared() -> None:
    merged = merge_snapshot_maps({"甲": JSMap([("x", 1)]), "乙": JSMap([("x", 1)])})

    assert merged["x"] == 1
    assert merged.origin_items("x") == {"甲": ("x", 1), "乙": ("x", 1)}


def test_distinct_scalar_keys_are_not_shared() -> None:
    # 1 and True are different keys under same-value-zero rules.
    merged = merge_snapshot_maps(
        {"甲": JSMap([(1, "one")]), "乙": JSMap([(True, "yes")])}
    )

    assert len(merged) == 2
    assert merged[1] == "one"
    assert merged[True] == "yes"
    assert merged.conflicts == ()


def test_same_object_instance_in_two_snapshots_is_one_original() -> None:
    shared = JSObject(name="shared")
    merged = merge_snapshot_maps(
        {"甲": JSMap([(shared, 1)]), "乙": JSMap([(shared, 1)])}
    )

    assert len(merged) == 1
    assert merged[shared] == 1
    assert merged.origin_items(shared) == {"甲": (shared, 1), "乙": (shared, 1)}


def test_same_object_instance_with_different_values_conflicts() -> None:
    shared = JSObject(name="shared")
    merged = merge_snapshot_maps(
        {"甲": JSMap([(shared, 1)]), "乙": JSMap([(shared, 2)])}
    )

    assert len(merged) == 0
    (conflict,) = merged.conflicts
    assert conflict.reason == "scalar values differ"
    assert conflict.origins == (
        SnapshotEntry("甲", shared, 1),
        SnapshotEntry("乙", shared, 2),
    )


def test_equal_looking_object_keys_stay_independent_without_approval() -> None:
    x1, x2 = JSObject(name="x"), JSObject(name="x")
    assert x1 == x2 and x1 is not x2
    merged = merge_snapshot_maps({"甲": JSMap([(x1, 1)]), "乙": JSMap([(x2, 1)])})

    assert len(merged) == 2
    assert merged[x1] == 1
    assert merged[x2] == 1
    assert merged.canonical_key("甲", x1) is x1
    assert merged.canonical_key("乙", x2) is x2


def test_unapproved_object_keys_never_merge() -> None:
    x1, x2 = JSObject(name="x1"), JSObject(name="x2")
    merged = merge_snapshot_maps({"甲": JSMap([(x1, 0)]), "乙": JSMap([(x2, 0)])})
    assert len(merged) == 2


def test_fewest_keys_wins_over_cheapest_approval() -> None:
    a, b1, b2 = JSObject(name="a"), JSObject(name="b1"), JSObject(name="b2")
    snapshots = {"甲": JSMap([(a, 0)]), "乙": JSMap([(b1, 0), (b2, 0)])}

    merged = merge_snapshot_maps(
        snapshots, [KeyApproval(a, b1, cost=1), KeyApproval(a, b2, cost=5)]
    )
    assert len(merged) == 2
    assert merged.canonical_key("乙", b1) is a
    assert merged.canonical_key("乙", b2) is b2


def test_ties_break_by_approval_cost_then_work_order() -> None:
    a, b1, b2 = JSObject(name="a"), JSObject(name="b1"), JSObject(name="b2")
    snapshots = {"甲": JSMap([(a, 0)]), "乙": JSMap([(b1, 0), (b2, 0)])}

    # Equal key counts: the cheaper approval wins.
    merged = merge_snapshot_maps(
        snapshots, [KeyApproval(a, b1, cost=5), KeyApproval(a, b2, cost=1)]
    )
    assert merged.canonical_key("乙", b2) is a
    assert merged.canonical_key("乙", b1) is b1

    # Equal costs: the earlier work-order entry wins.
    merged = merge_snapshot_maps(snapshots, [KeyApproval(a, b1), KeyApproval(a, b2)])
    assert merged.canonical_key("乙", b1) is a
    assert merged.canonical_key("乙", b2) is b2


def test_group_requires_every_pair_approved() -> None:
    a, b, c = JSObject(name="a"), JSObject(name="b"), JSObject(name="c")
    snapshots = {
        "甲": JSMap([(a, 0)]),
        "乙": JSMap([(b, 0)]),
        "丙": JSMap([(c, 0)]),
    }

    # Without a/c approval the three keys can't share one key; the earliest
    # approved pair still merges.
    merged = merge_snapshot_maps(snapshots, [KeyApproval(a, b), KeyApproval(b, c)])
    assert len(merged) == 2
    assert merged.canonical_key("乙", b) is a
    assert merged.canonical_key("丙", c) is c

    # With all pairs approved, all three share one key.
    merged = merge_snapshot_maps(
        snapshots, [KeyApproval(a, b), KeyApproval(b, c), KeyApproval(a, c)]
    )
    assert len(merged) == 1
    assert merged.canonical_key("乙", b) is a
    assert merged.canonical_key("丙", c) is a


def test_values_referencing_registered_keys_use_the_merged_key() -> None:
    a1, b1 = JSObject(name="a1"), JSObject(name="b1")
    merged = merge_snapshot_maps(
        {
            "甲": JSMap([("ref", a1), (a1, 1)]),
            "乙": JSMap([("ref", b1), (b1, 1)]),
        },
        [KeyApproval(a1, b1)],
    )

    assert merged["ref"] is a1
    assert merged[a1] == 1
    assert merged.origin_items("ref") == {"甲": ("ref", a1), "乙": ("ref", b1)}


def test_reference_chains_resolve_through_merged_groups() -> None:
    a1, a2, a3 = (JSObject(name=f"a{i}") for i in (1, 2, 3))
    b1, b2, b3 = (JSObject(name=f"b{i}") for i in (1, 2, 3))
    merged = merge_snapshot_maps(
        {
            "甲": JSMap([(a1, a2), (a2, a3), (a3, 0)]),
            "乙": JSMap([(b1, b2), (b2, b3), (b3, 0)]),
        },
        [KeyApproval(a1, b1), KeyApproval(a2, b2), KeyApproval(a3, b3)],
    )

    assert len(merged) == 3
    assert merged[a1] is a2
    assert merged[a2] is a3
    assert merged[a3] == 0
    assert merged.origin_items(b2) == {"甲": (a2, a3), "乙": (b2, b3)}


def test_unregistered_object_values_compare_by_identity() -> None:
    x, y = JSObject(name="x"), JSObject(name="y")
    merged = merge_snapshot_maps({"甲": JSMap([("k", x)]), "乙": JSMap([("k", y)])})
    (conflict,) = merged.conflicts
    assert conflict.reason == "scalar values differ"
    assert "k" not in merged

    merged = merge_snapshot_maps({"甲": JSMap([("k", x)]), "乙": JSMap([("k", x)])})
    assert merged.conflicts == ()
    assert merged["k"] is x


def test_approval_validation() -> None:
    a1, a2 = JSObject(name="a1"), JSObject(name="a2")
    b1 = JSObject(name="b1")
    snapshots: SnapshotsByName = {
        "甲": JSMap([(a1, a2), (a2, a1)]),
        "乙": JSMap([(b1, 1)]),
    }

    with pytest.raises(ValueError, match=">= 0"):
        SnapshotMapMerger().approve(a1, b1, cost=-1)

    with pytest.raises(ValueError, match="different objects"):
        merge_snapshot_maps(snapshots, [KeyApproval(a1, a1)])

    with pytest.raises(ValueError, match="same snapshot"):
        merge_snapshot_maps(snapshots, [KeyApproval(a1, a2)])

    with pytest.raises(ValueError, match="object keys"):
        merge_snapshot_maps(snapshots, [KeyApproval(a1, "scalar")])


def test_approvals_for_unregistered_objects_do_not_apply() -> None:
    a1, b1 = JSObject(name="a1"), JSObject(name="b1")
    ghost = JSObject(name="ghost")
    merged = merge_snapshot_maps(
        {"甲": JSMap([(a1, 1)]), "乙": JSMap([(b1, 1)])},
        [KeyApproval(a1, ghost), KeyApproval(ghost, b1)],
    )
    assert len(merged) == 2
    assert merged.conflicts == ()


def test_merge_snapshot_maps_accepts_plain_mappings_and_tuple_approvals() -> None:
    a1, b1 = JSObject(name="a1"), JSObject(name="b1")
    merged = merge_snapshot_maps(
        {"甲": JSMap([(a1, 1), ("x", "y")]), "乙": JSMap([(b1, 1), ("x", "y")])},
        [(a1, b1, 0.0)],
    )
    assert len(merged) == 2
    assert merged["x"] == "y"
    assert merged.canonical_key("乙", b1) is a1

    plain = merge_snapshot_maps({"甲": {"x": 1}, "乙": {"x": 1}})
    assert plain["x"] == 1


def test_merger_returns_cached_result_when_nothing_changed() -> None:
    a1, b1 = JSObject(name="a1"), JSObject(name="b1")
    merger = SnapshotMapMerger()
    merger.set_snapshot("甲", JSMap([(a1, 1)]))
    merger.set_snapshot("乙", JSMap([(b1, 1)]))
    merger.approve(a1, b1)

    result = merger.merge()
    assert merger.merge() is result
    assert merger.component_evaluation_count == 1
    assert merger.snapshots == ("甲", "乙")
    assert merger.approvals == (KeyApproval(a1, b1),)


def test_merger_reuses_unrelated_components_when_one_source_changes() -> None:
    x1, x2 = JSObject(name="x1"), JSObject(name="x2")
    y1, y2 = JSObject(name="y1"), JSObject(name="y2")
    z, w = JSObject(name="z"), JSObject(name="w")
    merger = SnapshotMapMerger()
    merger.set_snapshot("甲", JSMap([(x1, x2), (x2, x1)]))
    merger.set_snapshot("乙", JSMap([(y1, y2), (y2, y1)]))
    merger.set_snapshot("丙", JSMap([(z, 1)]))
    merger.set_snapshot("丁", JSMap([(w, 1)]))
    merger.approve(x1, y1)
    merger.approve(x2, y2)
    merger.approve(z, w)

    result1 = merger.merge()
    assert merger.component_evaluation_count == 2
    assert len(result1) == 3  # {x1, y1}, {x2, y2}, {z, w}

    # Changing only 丁 must not disturb the unrelated 甲/乙 component.
    merger.set_snapshot("丁", JSMap([(w, 2)]))
    result2 = merger.merge()
    assert merger.component_evaluation_count == 3  # only the 丙/丁 component

    def component_of(merged: MergedSnapshotMap, key: object) -> object:
        return next(
            component
            for component in merged._components
            if any(
                key is member.key
                for group in component.groups
                for member in group.members
            )
        )

    assert component_of(result2, x1) is component_of(result1, x1)
    # The changed component reports the conflict and keeps its sources.
    assert len(result2.conflicts) == 1
    assert result2.conflicts[0].origins == (
        SnapshotEntry("丙", z, 1),
        SnapshotEntry("丁", w, 2),
    )
    # The unrelated pairing is unchanged, and the old result stays usable.
    assert result2.canonical_key("乙", y1) is x1
    assert len(result1) == 3
    assert result1.conflicts == ()


def test_merger_read_volume_does_not_grow_with_unrelated_pools() -> None:
    merger = SnapshotMapMerger()
    z, w = JSObject(name="z"), JSObject(name="w")
    merger.set_snapshot("丙", JSMap([(z, 1)]))
    merger.set_snapshot("丁", JSMap([(w, 1)]))
    merger.approve(z, w)
    merger.merge()
    assert merger.component_evaluation_count == 1

    # Register many unrelated snapshots; they are each evaluated once...
    for i in range(10):
        merger.set_snapshot(f"extra{i}", JSMap([(JSObject(name=f"e{i}"), i)]))
    merger.merge()
    assert merger.component_evaluation_count == 11

    # ...and changing one source only re-evaluates its own component.
    merger.set_snapshot("丁", JSMap([(w, 2)]))
    merger.merge()
    assert merger.component_evaluation_count == 12


def test_merger_supports_removing_snapshots() -> None:
    a1, b1 = JSObject(name="a1"), JSObject(name="b1")
    merger = SnapshotMapMerger()
    merger.set_snapshot("甲", JSMap([(a1, 1)]))
    merger.set_snapshot("乙", JSMap([(b1, 1)]))
    merger.approve(a1, b1)
    assert len(merger.merge()) == 1

    merger.remove_snapshot("乙")
    merged = merger.merge()
    assert merger.snapshots == ("甲",)
    assert len(merged) == 1
    assert merged[a1] == 1


def test_merger_tracks_values_that_become_registered_keys() -> None:
    x, y = JSObject(name="x"), JSObject(name="y")
    merger = SnapshotMapMerger()
    merger.set_snapshot("甲", JSMap([("k", x)]))
    merger.set_snapshot("乙", JSMap([(y, 1)]))
    merger.approve(x, y)

    # x is only an unregistered value: it compares by identity, and y is an
    # independent key.
    merged = merger.merge()
    assert merged["k"] is x
    assert merged[y] == 1
    assert len(merged) == 2

    # Once x is registered as a key, the approval applies — but only when the
    # values agree.
    merger.set_snapshot("甲", JSMap([("k", x), (x, 5)]))
    merged = merger.merge()
    assert len(merged) == 3
    assert len(merged.conflicts) == 1

    merger.set_snapshot("乙", JSMap([(y, 5)]))
    merged = merger.merge()
    assert merged.conflicts == ()
    assert merged.canonical_key("乙", y) is x
    assert merged["k"] is x
    assert merged.origin_items(x) == {"甲": (x, 5), "乙": (y, 5)}


def test_merged_snapshot_map_equality() -> None:
    a1, b1 = JSObject(name="a1"), JSObject(name="b1")
    snapshots = {"甲": JSMap([(a1, 1)]), "乙": JSMap([(b1, 1)])}
    approvals = [KeyApproval(a1, b1)]

    assert merge_snapshot_maps(snapshots, approvals) == merge_snapshot_maps(
        snapshots, approvals
    )
    assert merge_snapshot_maps(snapshots, approvals) == JSMap([(a1, 1)])
    assert merge_snapshot_maps(snapshots, approvals) != merge_snapshot_maps(
        {"甲": JSMap([(a1, 1)]), "乙": JSMap([(b1, 2)])}, approvals
    )
    assert merge_snapshot_maps(snapshots, approvals) != object()


def test_merged_snapshot_map_repr() -> None:
    merged = merge_snapshot_maps({"甲": JSMap([("x", 1)])})
    assert repr(merged) == (
        "MergedSnapshotMap(JSMap({'x': 1}), snapshots=('甲',), conflicts=())"
    )
