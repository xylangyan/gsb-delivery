import threading

import pytest

from deepmerge import Merger, STRATEGY_END, always_merger, merge_or_raise
from deepmerge.exception import (
    InvalidMerge,
    MergeConflict,
    MergeRejected,
    MergeStateError,
)


def test_preview_does_not_mutate_base_and_shows_result():
    base = {"a": [1], "b": {"x": 1}, "c": {1}}
    nxt = {"a": [2], "b": {"y": 2}, "c": {2}, "new": 3}

    prepared = always_merger.preview(base, nxt)

    assert prepared["a"] == [1, 2]
    assert prepared["b"] == {"x": 1, "y": 2}
    assert prepared["c"] == {1, 2}
    assert prepared["new"] == 3
    assert base == {"a": [1], "b": {"x": 1}, "c": {1}}


def test_preview_is_compared_like_the_merged_value():
    base = {"foo": ["bar"]}
    prepared = always_merger.preview(base, {"foo": ["baz"], "bar": 1})

    assert prepared == {"foo": ["bar", "baz"], "bar": 1}
    assert prepared.to_dict() == {"foo": ["bar", "baz"], "bar": 1}


def test_commit_applies_in_place_for_containers_held_elsewhere():
    base = {"a": [1], "b": {"x": 1}, "c": {1}}
    list_ref, dict_ref, set_ref = base["a"], base["b"], base["c"]

    prepared = always_merger.preview(base, {"a": [2], "b": {"y": 2}, "c": {2}})
    result = prepared.commit()

    assert result is base
    assert list_ref == [1, 2]
    assert dict_ref == {"x": 1, "y": 2}
    assert set_ref == {1, 2}
    assert base["a"] is list_ref
    assert base["b"] is dict_ref
    assert base["c"] is set_ref


def test_commit_only_affects_prepared_scope():
    base = {"a": {"x": 1}, "other": [1]}
    prepared = always_merger.preview(base, {"a": {"y": 2}})
    base["other"].append(99)

    prepared.commit()

    assert base["a"] == {"x": 1, "y": 2}
    assert base["other"] == [1, 99]


def test_scalar_conflict_between_prepare_and_commit():
    base = {"a": 1}
    prepared = always_merger.preview(base, {"a": 2})
    base["a"] = 3

    with pytest.raises(MergeConflict) as excinfo:
        prepared.commit()

    assert excinfo.value.path == ["a"]


def test_container_content_conflict():
    base = {"a": {"x": 1}}
    prepared = always_merger.preview(base, {"a": {"x": 2}})
    base["a"]["x"] = 5

    with pytest.raises(MergeConflict) as excinfo:
        prepared.commit()

    assert excinfo.value.path[0] == "a"
    assert base == {"a": {"x": 5}}


def test_change_to_untouched_sibling_is_not_a_conflict():
    base = {"a": {"x": 1, "z": 1}}
    prepared = always_merger.preview(base, {"a": {"y": 2}})
    base["a"]["z"] = 5

    prepared.commit()

    assert base == {"a": {"x": 1, "z": 5, "y": 2}}


def test_preview_result_is_a_detached_snapshot():
    base = {"a": [1]}
    prepared = always_merger.preview(base, {"a": [2]})
    preview_value = prepared["a"]
    preview_value.append(99)

    assert prepared["a"] == [1, 2]
    prepared.commit()
    assert base == {"a": [1, 2]}


def test_container_identity_conflict_even_with_equal_content():
    base = {"a": {"x": 1}}
    prepared = always_merger.preview(base, {"a": {"y": 2}})
    base["a"] = {"x": 1}

    with pytest.raises(MergeConflict) as excinfo:
        prepared.commit()

    assert excinfo.value.path == ["a"]


def test_unrelated_change_does_not_conflict_but_relevant_does():
    base = {"a": {"x": 1}, "unrelated": 1}
    prepared = always_merger.preview(base, {"a": {"y": 2}})
    base["unrelated"] = 42
    assert prepared.commit() is base

    base = {"a": {"x": 1}, "unrelated": 1}
    prepared = always_merger.preview(base, {"a": {"y": 2}})
    base["a"] = {"x": 2}
    with pytest.raises(MergeConflict):
        prepared.commit()


def test_reject_then_commit_is_rejected():
    base = {"x": 1}
    prepared = always_merger.preview(base, {"x": 2})
    prepared.reject()

    assert prepared.state == "rejected"
    assert base == {"x": 1}
    with pytest.raises(MergeRejected):
        prepared.commit()


def test_second_commit_raises():
    base = {"x": 1}
    prepared = always_merger.preview(base, {"x": 2})
    prepared.commit()

    with pytest.raises(MergeStateError):
        prepared.commit()


def test_concurrent_commit_only_signs_once():
    import deepmerge.transaction as transaction

    base = {"x": 1}
    prepared = always_merger.preview(base, {"x": 2})
    entered = threading.Event()
    release = threading.Event()
    original_apply = transaction._Transaction._apply_dict_plan
    applied = []

    def slow_apply(tx, plan):
        applied.append(plan)
        entered.set()
        release.wait(timeout=5)
        return original_apply(tx, plan)

    transaction._Transaction._apply_dict_plan = slow_apply
    errors = []

    def second_commit():
        entered.wait(timeout=5)
        try:
            prepared.commit()
        except MergeStateError as error:
            errors.append(error)

    worker = threading.Thread(target=second_commit)
    try:
        worker.start()
        prepared.commit()
        assert len(applied) == 1
    finally:
        release.set()
        worker.join(timeout=5)
        transaction._Transaction._apply_dict_plan = original_apply

    assert len(errors) == 1
    assert base == {"x": 2}


def test_failed_strategy_is_rolled_back_for_later_strategies():
    def polluting_strategy(config, path, base, nxt):
        base.append("polluted")
        return STRATEGY_END

    def accepting_strategy(config, path, base, nxt):
        base.append("ok")
        return base

    merger = Merger([(list, [polluting_strategy, accepting_strategy])], [], [])
    base = [1]
    prepared = merger.preview(base, [2])

    assert prepared == [1, "ok"]
    assert base == [1]
    prepared.commit()
    assert base == [1, "ok"]


def test_invalid_merge_leaves_base_untouched():
    base = {"a": 1}
    with pytest.raises(InvalidMerge) as excinfo:
        merge_or_raise.preview(base, {"a": "string"})

    assert excinfo.value.path == ["a"]
    assert base == {"a": 1}


def test_different_strategy_rejections_keep_distinct_results():
    def rejecting_list_override(config, path, base, nxt):
        return base

    override_merger = Merger([(dict, "override")], ["override"], ["override"])
    keep_merger = Merger([(dict, rejecting_list_override)], ["use_existing"], ["use_existing"])

    assert override_merger.preview({"a": 1}, {"a": 2}) == {"a": 2}
    assert keep_merger.preview({"a": 1}, {"a": 2}) == {"a": 1}


def test_memory_for_large_ledger_with_few_touched_slots():
    pytest.importorskip("tracemalloc")
    import tracemalloc

    size = 2_000_000
    base = {index: index for index in range(size)}
    nxt = {1: "one", 1_000_000: "middle", size - 1: "last"}

    tracemalloc.start()
    before, _ = tracemalloc.get_traced_memory()
    prepared = always_merger.preview(base, nxt)
    after_preview, _ = tracemalloc.get_traced_memory()
    prepared.commit()
    after_commit, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert after_preview - before < 24 * 1024 * 1024
    assert after_commit - after_preview < 24 * 1024 * 1024
    assert base[1] == "one"
    assert base[1_000_000] == "middle"
    assert base[size - 1] == "last"
