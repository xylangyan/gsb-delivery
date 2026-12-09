import pickle
import tracemalloc
from time import perf_counter

import pytest

from ordered_set import (
    Correction,
    Misalignment,
    OrderedSet,
    SharedLedger,
    SharedWarehouse,
)


def test_warehouse_stores_each_item_once_in_approval_order():
    warehouse = SharedWarehouse()
    first = warehouse.ledger("first", ["a", "b", "c"])
    second = warehouse.ledger("second", ["c", "b", "d"])
    assert list(warehouse) == ["a", "b", "c", "d"]
    assert list(first) == ["a", "b", "c"]
    assert list(second) == ["c", "b", "d"]


def test_from_ordered_sets_reads_back_with_ordered_set_semantics():
    first = OrderedSet([3, 1, 2])
    second = OrderedSet([2, 5])
    warehouse = SharedWarehouse.from_ordered_sets(
        first, second, names=["first", "second"]
    )
    assert list(warehouse) == [3, 1, 2, 5]
    assert warehouse.to_ordered_set() == OrderedSet([3, 1, 2, 5])
    assert warehouse.get_ledger("first").to_ordered_set() == first
    assert warehouse.get_ledger("second").to_ordered_set() == second
    assert warehouse.get_ledger("first") == first
    assert warehouse.get_ledger("second") == second


def test_warehouse_constructor_accepts_a_mapping():
    warehouse = SharedWarehouse({"a": [1, 2], "b": [2, 3]})
    assert list(warehouse) == [1, 2, 3]
    assert list(warehouse.ledgers) == ["a", "b"]
    with pytest.raises(ValueError):
        warehouse.ledger("a", [4])


def test_negative_positions_are_not_moved_by_other_ledgers():
    warehouse = SharedWarehouse()
    first = warehouse.ledger("first", ["a"])
    second = warehouse.ledger("second", ["x", "y", "z"])
    assert second[-1] == "z"
    # Reserving more numbers through the first ledger must not move the
    # second ledger's negative-position tickets.
    first.add("new")
    first.update(["more", "items"])
    assert second[-1] == "z"
    assert second[-3] == "x"
    assert second[[-1, -1, 0]] == ["z", "z", "x"]
    assert second.pop() == "z"
    assert second[-1] == "y"


def test_equal_value_keys_share_one_slot():
    warehouse = SharedWarehouse()
    assert warehouse.reserve(1) == warehouse.reserve(True) == warehouse.reserve(1.0)
    assert warehouse.reserve((1, 2)) == warehouse.reserve((1.0, 2.0))
    assert len(warehouse) == 2
    ledger = warehouse.ledger("x", [(1, 2), 2])
    assert ledger.index((1.0, 2)) == 0
    assert ledger[0] == (1, 2)


def test_multi_level_duplicate_and_source_lookups():
    warehouse = SharedWarehouse()
    ledger = warehouse.ledger("x", ["a", "b", "c"])
    warehouse.ledger("y", ["b"])
    assert ledger.index([["a", "b"], "c"]) == [[0, 1], 2]
    assert ledger[[0, 0, -1]] == ["a", "a", "c"]
    assert ledger.get_loc("b") == 1
    assert ledger.get_indexer(["c", "a"]) == [2, 0]
    assert ledger.slot(-1) == warehouse.slot_of("c") == 2
    assert ledger.source("b") == warehouse.slot_of("b") == 1
    assert warehouse.ledgers_with("b") == ["x", "y"]
    assert warehouse.ledgers_with("a") == ["x"]
    with pytest.raises(KeyError):
        ledger.source("missing")
    with pytest.raises(KeyError):
        warehouse.slot_of("missing")


def test_ledger_correction_stays_local_and_is_logged():
    warehouse = SharedWarehouse()
    first = warehouse.ledger("first", ["a", "b"])
    second = warehouse.ledger("second", ["b", "c"])
    record = first.correct(-1, "B")
    assert isinstance(record, Correction)
    assert record.ledger == "first"
    assert record.position == 1
    assert record.old_item == "b"
    assert record.new_item == "B"
    assert list(first) == ["a", "B"]
    assert first[-1] == "B"
    # The other ledger keeps its tickets, and the entries still
    # referencing the old reserved number are queryable.
    assert list(second) == ["b", "c"]
    assert warehouse.affected("b") == [("second", 0)]
    # The old issued version is queryable through the correction log.
    assert warehouse.corrections() == [record]
    assert first.corrections() == [record]
    assert second.corrections() == []
    assert warehouse.verify() == []
    # Correcting to the same item is a no-op.
    assert first.correct(-1, "B") is None


def test_warehouse_correction_propagates_and_keeps_history():
    warehouse = SharedWarehouse()
    first = warehouse.ledger("first", ["a", "b"])
    second = warehouse.ledger("second", ["b", "c"])
    record = warehouse.replace_item("b", "B")
    assert isinstance(record, Correction)
    assert record.ledger is None
    assert list(first) == ["a", "B"]
    assert list(second) == ["B", "c"]
    slot = warehouse.slot_of("B")
    assert warehouse.history(slot) == ["b"]
    assert "b" not in warehouse
    assert warehouse.affected("B") == [("first", 1), ("second", 0)]
    assert warehouse.verify() == []
    with pytest.raises(KeyError):
        warehouse.replace_item("b", "C")


def test_warehouse_correction_conflict_is_recorded_not_applied():
    warehouse = SharedWarehouse()
    warehouse.ledger("x", ["a", "b"])
    result = warehouse.correct_slot(0, "b")
    assert result is None
    assert list(warehouse) == ["a", "b"]
    assert len(warehouse.conflicts) == 1
    conflict = warehouse.conflicts[0]
    assert isinstance(conflict, Misalignment)
    assert conflict.ledger is None
    assert conflict.expected == "b"
    assert conflict.found == "a"


def test_ledger_correction_conflict_is_reported_by_verify():
    warehouse = SharedWarehouse()
    ledger = warehouse.ledger("x", ["a", "b"])
    warehouse.ledger("y", ["b", "c"])
    record = ledger.correct(0, "b")
    assert record is not None
    # The original ticket that cannot jointly hold is recorded.
    assert len(warehouse.conflicts) == 1
    conflict = warehouse.conflicts[0]
    assert conflict.ledger == "x"
    assert conflict.position == 0
    # The re-review reports the misaligned (duplicated) position.
    problems = warehouse.verify()
    assert any(
        problem.ledger == "x" and problem.position == 1 for problem in problems
    )


def test_verify_reports_misaligned_records():
    warehouse = SharedWarehouse()
    ledger = warehouse.ledger("x", ["a", "b", "c"])
    assert ledger.verify() == []
    ledger.map["a"] = 2  # tamper with the recorded position
    problems = ledger.verify()
    assert len(problems) == 1
    assert problems[0].expected == 0
    assert problems[0].found == 2
    assert warehouse.verify() == problems


def test_pickle_roundtrip_shares_one_warehouse():
    warehouse = SharedWarehouse()
    first = warehouse.ledger("first", ["x", "y"])
    second = warehouse.ledger("second", ["y", "z"])
    warehouse2, first2, second2 = pickle.loads(pickle.dumps((warehouse, first, second)))
    assert first2.warehouse is warehouse2
    assert second2.warehouse is warehouse2
    assert list(warehouse2) == list(warehouse)
    assert first2.to_ordered_set() == first.to_ordered_set()
    assert second2.to_ordered_set() == second.to_ordered_set()
    assert second2[-1] == "z"
    first2.add("new")
    assert second2[-1] == "z"


def test_standalone_ledger_behaves_like_ordered_set():
    ledger = SharedLedger("abracadabra")
    assert len(ledger) == 5
    assert ledger == OrderedSet(["a", "b", "r", "c", "d"])
    assert list(reversed(ledger)) == ["d", "c", "r", "b", "a"]
    assert ledger[:] == ledger
    assert ledger[:] is not ledger
    assert ledger[[1, 2]] == ["b", "r"]
    assert ledger[1:3] == SharedLedger(["b", "r"])
    assert ledger.index("b") == 1
    assert ledger.index(["b", "r"]) == [1, 2]
    with pytest.raises(KeyError):
        ledger.index("br")
    with pytest.raises(TypeError):
        ledger["a"]
    with pytest.raises(TypeError):
        ledger[1.5]


def test_ledger_set_operations():
    ledger = SharedLedger("abracadabra")
    ledger |= "shazam"
    assert ledger == SharedLedger(["a", "b", "r", "c", "d", "s", "h", "z", "m"])
    assert ledger & set("aeiou") == SharedLedger(["a"])
    assert ledger | SharedLedger(["1"]) == SharedLedger(
        ["a", "b", "r", "c", "d", "s", "h", "z", "m", "1"]
    )
    assert ledger - "abcd" == SharedLedger(["r", "s", "h", "z", "m"])
    assert ledger.union(["1"]) == SharedLedger(
        ["a", "b", "r", "c", "d", "s", "h", "z", "m", "1"]
    )
    assert ledger.intersection("abcd") == SharedLedger(["a", "b", "c", "d"])
    assert ledger.difference("abcd") == SharedLedger(["r", "s", "h", "z", "m"])
    assert SharedLedger([1, 2]).issubset({1, 2, 3})
    assert SharedLedger([1, 2, 3]).issuperset({1, 2})
    assert SharedLedger([1, 2]) < SharedLedger([1, 2, 3])
    assert SharedLedger([1, 2, 3]) > SharedLedger([1, 2])


def test_ledger_mutation_parity():
    ledger = SharedLedger("abracadabra")
    ledger.remove("a")
    ledger.remove("b")
    assert ledger == SharedLedger("rcd")
    assert ledger[0] == "r"
    assert ledger.index("d") == 2
    ledger.discard("a")
    with pytest.raises(KeyError):
        ledger.remove("z")
    ledger.update("xy")
    assert ledger == SharedLedger("rcdxy")
    popped = ledger.pop()
    assert popped == "y"
    assert ledger == SharedLedger("rcdx")
    ledger.clear()
    assert len(ledger) == 0
    assert ledger == SharedLedger()
    assert repr(ledger) == "SharedLedger()"
    with pytest.raises(KeyError):
        ledger.pop()


def test_ledger_update_variants():
    ledger = SharedLedger([1, 2, 3, 4, 5])
    ledger.difference_update(SharedLedger([2, 4]))
    assert ledger == SharedLedger([1, 3, 5])
    ledger.intersection_update([3, 5, 6])
    assert ledger == SharedLedger([3, 5])
    ledger.symmetric_difference_update([5, 7])
    assert ledger == SharedLedger([3, 7])
    copy = ledger.copy()
    assert copy == ledger
    assert copy is not ledger
    copy.add(9)
    assert ledger == SharedLedger([3, 7])


def test_ledger_tuples():
    ledger = SharedLedger()
    tup = ("tuple", 1)
    ledger.add(tup)
    assert ledger.index(tup) == 0
    assert ledger[0] == tup


def test_ledger_repr_and_eq():
    assert repr(SharedLedger()) == "SharedLedger()"
    assert repr(SharedLedger([1])) == "SharedLedger([1])"
    named = SharedLedger([1], name="x")
    assert repr(named) == "SharedLedger([1], name='x')"
    assert SharedLedger([1, 2]) == {1, 2}
    assert SharedLedger([1, 2]) != 2
    assert SharedLedger([1, 2]) != [2, 1]


def test_empty_ledger_then_bulk_update_stays_compact():
    warehouse = SharedWarehouse()
    warehouse.ledger("big", range(1000))
    ledger = warehouse.ledger("late")
    ledger.update(range(1000))
    assert ledger._compact
    assert ledger[999] == 999
    assert ledger[-1] == 999
    assert 500 in ledger
    assert ledger.index(500) == 500


def test_shared_warehouse_keeps_large_ranges_compact():
    count = 1_000_000
    warehouse = SharedWarehouse()
    big = warehouse.ledger("big", range(count))
    mirror = warehouse.ledger("mirror", range(count))
    # The million candidate numbers are stored once, in approval order.
    assert len(warehouse) == count
    assert list(warehouse.slot_of(i) for i in (0, 1, count - 1)) == [0, 1, count - 1]
    # Both ledgers read back with OrderedSet semantics.
    assert big[-1] == count - 1
    assert mirror[-1] == count - 1
    assert big.index(count - 1) == count - 1
    assert count - 1 in mirror
    assert len(big) == count
    # Reserving through one ledger does not move the other's tickets.
    big.add("extra")
    assert mirror[-1] == count - 1
    assert warehouse.verify() == []


def test_local_corrections_beat_full_reviews():
    count = 1_000_000
    warehouse = SharedWarehouse()
    big = warehouse.ledger("big", range(count))
    warehouse.ledger("mirror", range(count))

    tracemalloc.start()
    start = perf_counter()
    for i in range(10):
        big.correct(-1, "correction-%d" % i)
    correction_time = perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # Ten local corrections stay well under the 64 MiB resident cap.
    assert peak < 64 * 2**20

    start = perf_counter()
    for _ in range(10):
        assert warehouse.verify() == []
    review_time = perf_counter() - start

    # Ten local corrections cost less than half of ten full re-reviews.
    assert correction_time < review_time / 2

    # The corrections are all queryable afterwards.
    assert big[-1] == "correction-9"
    assert len(warehouse.corrections()) == 10
    assert warehouse.get_ledger("mirror")[-1] == count - 1
    assert warehouse.affected(count - 1) == [("mirror", count - 1)]
