"""Acceptance tests for the optional PysonDB query index.

These cases mirror the task's ledger scenarios:

* five ledgers with x = true, 1, 1.0, null and missing x;
* Python equality semantics (bool/int/float, key-order independent dicts,
  order-sensitive arrays, including 1 vs True inside an array);
* version detection for indexes that did not observe a write and rejection of
  a wrong-version/foreign index;
* versioned result tickets across a confirmed correction;
* row-order shift after deleting the first record with duplicate values;
* local recovery after an interrupted/corrupted index update;
* incremental maintenance for small corrections;
* byte-for-byte (value + order) equivalence with the plain getByQuery scan
  under randomized JSON data.
"""

import json
import shutil
from pathlib import Path

import pytest

from pysondb import JsonDatabase, QueryIndex, TicketError, canonical_key, read_ticket
import pysondb.query_index as query_index_module


FIVE_LEDGERS = [
    {"id": 1, "x": True},
    {"id": 2, "x": 1},
    {"id": 3, "x": 1.0},
    {"id": 4, "x": None},
    {"id": 5},
]


def write_ledger(path, rows):
    Path(path).write_text(
        json.dumps({"data": rows}, ensure_ascii=False), encoding="utf-8"
    )
    return str(path)


def ids_of(records):
    return [record["id"] for record in records]


def index_path_for(db_path):
    return str(db_path) + ".query-index.json"


# ---------------------------------------------------------------------------
# Opt-in / compatibility
# ---------------------------------------------------------------------------


def test_default_database_stays_on_legacy_path_and_writes_no_index(tmp_path):
    db_path = tmp_path / "ledger.json"
    db = JsonDatabase(str(db_path))
    assert db.query_index is None

    record_id = db.add({"name": "a", "x": 1})
    assert isinstance(record_id, int)
    assert db.getByQuery({"x": 1}) == [{"id": record_id, "name": "a", "x": 1}]
    assert not Path(index_path_for(db_path)).exists()

    indexed = db.getByQuery({"x": 1}, use_index=True)
    assert ids_of(indexed) == [record_id]
    assert Path(index_path_for(db_path)).exists()

    legacy = db.getByQuery({"x": 1}, use_index=False)
    assert legacy == indexed

    alias = db.getByQuery({"x": 1}, index=True)
    assert alias == indexed


def test_constructor_aliases_and_standalone_path_entry_points(tmp_path):
    db_path = write_ledger(tmp_path / "a.json", [{"id": 1, "x": True}, {"id": 2, "x": 1}])
    db = JsonDatabase(db_path, index=True)
    assert db.query_index is not None
    assert ids_of(db.getByQuery({"x": 1})) == [1, 2]

    other_path = write_ledger(
        tmp_path / "b.json", [{"id": 7, "x": {"k": [1, 2]}}]
    )
    custom_index = str(tmp_path / "custom.idx.json")
    standalone = QueryIndex(other_path, index_path=custom_index)
    assert standalone.query({"x": {"k": [1, 2]}})[0]["id"] == 7
    assert Path(custom_index).exists()

    from pysondb import getDb

    third = getDb(str(tmp_path / "c.json"), query_index=True)
    new_id = third.add({"x": "y"})
    assert third.getByQuery({"x": "y"})[0]["id"] == new_id


def test_legacy_crud_paths_are_unchanged_without_index(tmp_path):
    db = JsonDatabase(str(tmp_path / "crud.json"))
    first_id = db.add({"name": "one", "v": 1})
    db.addMany([{"name": "two", "v": 2}, {"name": "three", "v": 3}])

    assert len(db.getAll()) == 3
    assert db.getById(first_id)["name"] == "one"

    from pysondb.errors.db_errors import SchemaError

    with pytest.raises(SchemaError):
        db.add({"unexpected": "key"})

    db.updateById(first_id, {"v": 11})
    assert db.getById(first_id)["v"] == 11

    db.updateByQuery({"name": "two"}, {"v": 22})
    assert db.getByQuery({"v": 22})[0]["name"] == "two"

    with pytest.warns(DeprecationWarning):
        assert db.getBy({"name": "two"})[0]["v"] == 22
    with pytest.warns(DeprecationWarning):
        assert db.find(first_id)["v"] == 11

    assert db.deleteById(first_id) is True
    assert len(db.getAll()) == 2
    db.deleteAll()
    assert db.getAll() == []

    # The first record after an empty database defines the schema (legacy).
    new_first_id = db.add({"brand_new": "schema"})
    assert db.getById(new_first_id)["brand_new"] == "schema"


# ---------------------------------------------------------------------------
# The five-ledger acceptance case from the prompt
# ---------------------------------------------------------------------------


def test_five_ledgers_bool_int_float_null_and_missing(tmp_path):
    db_path = write_ledger(tmp_path / "five.json", FIVE_LEDGERS)
    plain = JsonDatabase(db_path)
    db = JsonDatabase(db_path, query_index=True)

    matches_one = db.getByQuery({"x": 1})
    assert ids_of(matches_one) == [1, 2, 3]
    assert [record["x"] for record in matches_one] == [True, 1, 1.0]
    assert matches_one == plain.getByQuery({"x": 1})

    matches_null = db.getByQuery({"x": None})
    assert ids_of(matches_null) == [4]
    assert matches_null[0]["x"] is None
    assert matches_null == plain.getByQuery({"x": None})

    # The record without x must not appear for either query.
    assert ids_of(db.getByQuery({"x": 1})) == [1, 2, 3]
    assert db.getByQuery({"x": None}) == plain.getByQuery({"x": None})

    state = db.query_index.ensure_fresh()
    x_buckets = state["fields"]["x"]
    numeric_key = canonical_key(1)
    assert x_buckets[numeric_key] == [1, 2, 3]
    assert x_buckets[canonical_key(True)] == [1, 2, 3]
    assert x_buckets[canonical_key(1.0)] == [1, 2, 3]
    assert x_buckets[canonical_key(None)] == [4]
    assert state["missing"]["x"] == [5]

    index_file = json.loads(Path(index_path_for(db_path)).read_text(encoding="utf-8"))
    assert index_file["format"] == query_index_module.INDEX_FORMAT
    assert index_file["format_version"] == query_index_module.INDEX_FORMAT_VERSION
    assert index_file["checksum"].startswith("sha256:")


def test_false_and_zero_share_equality_bucket(tmp_path):
    db_path = write_ledger(
        tmp_path / "zero.json",
        [{"id": 1, "x": False}, {"id": 2, "x": 0}, {"id": 3, "x": 0.0},
         {"id": 4, "x": True}],
    )
    db = JsonDatabase(db_path, query_index=True)
    assert ids_of(db.getByQuery({"x": 0})) == [1, 2, 3]
    assert ids_of(db.getByQuery({"x": 1})) == [4]


# ---------------------------------------------------------------------------
# Deep dictionaries, key order and array ordering
# ---------------------------------------------------------------------------


DEEP_DOCS = [
    {"id": 101, "kind": "deep",
     "top": {"b": 2, "a": {"items": [1, 3], "q": "z"}}},
    {"id": 102, "kind": "deep",
     "top": {"a": {"q": "z", "items": [True, 3.0]}, "b": 2}},
    {"id": 103, "kind": "deep",
     "top": {"a": {"items": [3, 1], "q": "z"}, "b": 2}},
]


def test_deep_dicts_key_order_and_numeric_coercion(tmp_path):
    db_path = write_ledger(tmp_path / "deep.json", DEEP_DOCS)
    plain = JsonDatabase(db_path)
    db = JsonDatabase(db_path, query_index=True)

    # Query written in the second document's key order, with 1 spelled as
    # True and 3 as 3.0 inside the nested array.
    query = {"top": {"a": {"q": "z", "items": [True, 3.0]}, "b": 2}}
    got = db.getByQuery(query)
    assert ids_of(got) == [101, 102]
    assert got == plain.getByQuery(query)

    # The same query in the first document's key order / numeric spelling.
    swapped_representation = {
        "top": {"b": 2, "a": {"items": [1, 3], "q": "z"}}
    }
    assert ids_of(db.getByQuery(swapped_representation)) == [101, 102]
    assert db.getByQuery(swapped_representation) == plain.getByQuery(
        swapped_representation
    )

    # Truly reversed array element order must not match.
    reversed_order = {"top": {"b": 2, "a": {"items": [3, 1], "q": "z"}}}
    reversed_hits = db.getByQuery(reversed_order)
    assert ids_of(reversed_hits) == [103]
    assert 103 not in ids_of(db.getByQuery(query))
    assert reversed_hits == plain.getByQuery(reversed_order)


def test_array_field_value_uses_elementwise_equality(tmp_path):
    db_path = write_ledger(
        tmp_path / "arrays.json",
        [
            {"id": 1, "tags": ["a", 1]},
            {"id": 2, "tags": ["a", True]},
            {"id": 3, "tags": [1, "a"]},
            {"id": 4, "tags": ["a", 2]},
        ],
    )
    db = JsonDatabase(db_path, query_index=True)
    assert ids_of(db.getByQuery({"tags": ["a", 1]})) == [1, 2]
    assert ids_of(db.getByQuery({"tags": ["a", True]})) == [1, 2]
    assert ids_of(db.getByQuery({"tags": [1, "a"]})) == [3]
    assert db.getByQuery({"tags": ["a", 1]}) == JsonDatabase(db_path).getByQuery(
        {"tags": ["a", 1]}
    )


# ---------------------------------------------------------------------------
# Tickets: old version snapshot vs current query after correction
# ---------------------------------------------------------------------------


def test_ticket_keeps_old_version_while_current_query_updates(tmp_path):
    db_path = write_ledger(tmp_path / "ticket.json", FIVE_LEDGERS)
    old_version_copy = tmp_path / "ticket_v1.json"
    shutil.copy(db_path, old_version_copy)

    db = JsonDatabase(db_path, query_index=True)
    before_correction = db.getByQuery({"x": 1})
    assert ids_of(before_correction) == [1, 2, 3]

    ticket_path = tmp_path / "old_result_ticket.json"
    ticket = db.issue_query_ticket({"x": 1}, str(ticket_path))
    assert ticket["ids"] == [1, 2, 3]
    assert ticket["count"] == 3

    # Confirmed small correction to the third ledger entry.
    db.updateById(3, {"x": 2})

    current = db.getByQuery({"x": 1})
    assert ids_of(current) == [1, 2]
    assert current == JsonDatabase(db_path).getByQuery({"x": 1})

    # The old result ticket still reads the old version answer.
    old_ticket = read_ticket(str(ticket_path))
    assert old_ticket["ids"] == [1, 2, 3]
    assert [record["x"] for record in old_ticket["records"]] == [True, 1, 1.0]
    assert old_ticket["records"] == before_correction

    # The preserved old database file answers the old query too.
    old_db = JsonDatabase(str(old_version_copy))
    assert ids_of(old_db.getByQuery({"x": 1})) == [1, 2, 3]

    # A freshly issued ticket reflects the current version.
    new_ticket = db.issue_query_ticket({"x": 1})
    assert new_ticket["ids"] == [1, 2]

    # The correction was applied incrementally: initial build only.
    assert db.query_index.rebuild_count == 1
    assert db.query_index.incremental_count == 1

    # Tampered tickets are rejected.
    tampered = json.loads(ticket_path.read_text(encoding="utf-8"))
    tampered["count"] = 999
    ticket_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(TicketError):
        read_ticket(str(ticket_path))


# ---------------------------------------------------------------------------
# Delete / row shift / duplicate values
# ---------------------------------------------------------------------------


def test_delete_first_shifts_rows_but_keeps_real_records(tmp_path):
    db_path = write_ledger(
        tmp_path / "dup.json",
        [{"id": i, "x": 1, "name": "row-{0}".format(i)} for i in range(1, 5)],
    )
    plain = JsonDatabase(db_path)
    db = JsonDatabase(db_path, query_index=True)

    assert ids_of(db.getByQuery({"x": 1})) == [1, 2, 3, 4]
    assert db.deleteById(1) is True

    shifted = db.getByQuery({"x": 1})
    assert ids_of(shifted) == [2, 3, 4]
    assert [record["name"] for record in shifted] == ["row-2", "row-3", "row-4"]
    assert shifted == plain.getByQuery({"x": 1})

    state = db.query_index.ensure_fresh()
    assert state["id_order"] == [2, 3, 4]
    assert state["fields"]["x"][canonical_key(1)] == [2, 3, 4]
    assert set(state["records"].keys()) == {"2", "3", "4"}


def test_delete_via_plain_writer_then_stale_index_rebuilds(tmp_path):
    db_path = write_ledger(
        tmp_path / "shift.json",
        [{"id": i, "x": 1} for i in range(1, 5)],
    )
    indexed_db = JsonDatabase(db_path, query_index=True)
    assert ids_of(indexed_db.getByQuery({"x": 1})) == [1, 2, 3, 4]
    initial_rebuilds = indexed_db.query_index.rebuild_count

    # A legacy writer that never ran the index update removes the first row.
    legacy_db = JsonDatabase(db_path)
    assert legacy_db.deleteById(1) is True

    result = indexed_db.getByQuery({"x": 1})
    assert ids_of(result) == [2, 3, 4]
    assert indexed_db.query_index.rebuild_count == initial_rebuilds + 1
    assert result == JsonDatabase(db_path).getByQuery({"x": 1})


# ---------------------------------------------------------------------------
# Versioning: unobserved writes and wrong-version / foreign indexes
# ---------------------------------------------------------------------------


def test_index_detects_write_it_did_not_run(tmp_path):
    db_path = write_ledger(tmp_path / "stale.json", FIVE_LEDGERS)
    indexed_db = JsonDatabase(db_path, query_index=True)
    assert ids_of(indexed_db.getByQuery({"x": 1})) == [1, 2, 3]
    rebuilds_before = indexed_db.query_index.rebuild_count

    legacy_db = JsonDatabase(db_path)
    legacy_db.updateById(3, {"x": 99})

    result = indexed_db.getByQuery({"x": 1})
    assert ids_of(result) == [1, 2]
    assert indexed_db.query_index.rebuild_count == rebuilds_before + 1
    assert result == legacy_db.getByQuery({"x": 1})
    assert ids_of(indexed_db.getByQuery({"x": 99})) == [3]


def test_foreign_index_is_rejected_and_rebuilt(tmp_path):
    db_a = write_ledger(
        tmp_path / "a.json", [{"id": 1, "x": "alpha"}, {"id": 2, "x": 1}]
    )
    db_b = write_ledger(
        tmp_path / "b.json", [{"id": 10, "x": "beta"}, {"id": 11, "x": 42}]
    )

    index_a = QueryIndex(JsonDatabase(db_a))
    assert ids_of(index_a.query({"x": 1})) == [2]
    index_b = QueryIndex(JsonDatabase(db_b))
    assert ids_of(index_b.query({"x": 42})) == [11]

    # Put B's genuine index (valid checksum, wrong database version) at A's path.
    shutil.copy(index_b.index_path, index_a.index_path)

    fresh_a = QueryIndex(JsonDatabase(db_a))
    assert ids_of(fresh_a.query({"x": 1})) == [2]
    assert ids_of(fresh_a.query({"x": "alpha"})) == [1]
    assert fresh_a.rebuild_count == 1
    # The foreign posting ids (10/11) must never filter A's records.
    assert fresh_a.query({"x": 42}) == []


def test_unknown_index_format_version_triggers_rebuild(tmp_path):
    db_path = write_ledger(tmp_path / "oldfmt.json", FIVE_LEDGERS)
    index_file = Path(index_path_for(db_path))
    index_file.write_text(
        json.dumps({"format": query_index_module.INDEX_FORMAT, "format_version": 999}),
        encoding="utf-8",
    )
    index = QueryIndex(JsonDatabase(db_path))
    status = index.recover()
    assert status["recovered"] is True
    assert ids_of(index.query({"x": None})) == [4]
    reloaded = json.loads(index_file.read_text(encoding="utf-8"))
    assert reloaded["format_version"] == query_index_module.INDEX_FORMAT_VERSION


# ---------------------------------------------------------------------------
# Interrupted update / local recovery
# ---------------------------------------------------------------------------


def test_corrupt_index_and_leftover_temp_are_recovered(tmp_path):
    db_path = write_ledger(tmp_path / "recover.json", FIVE_LEDGERS)
    db = JsonDatabase(db_path, query_index=True)
    db.getByQuery({"x": 1})
    index_file = Path(index_path_for(db_path))
    assert index_file.exists()

    # Simulate a torn index write (truncated JSON).
    original_text = index_file.read_text(encoding="utf-8")
    index_file.write_text(original_text[: len(original_text) // 3], encoding="utf-8")

    index = QueryIndex(JsonDatabase(db_path))
    status = index.recover()
    assert status["recovered"] is True
    assert status["reason"] in {"index_corrupt", "index_bad_checksum", "index_incomplete"}
    assert ids_of(index.query({"x": 1})) == [1, 2, 3]
    assert ids_of(index.query({"x": None})) == [4]
    json.loads(index_file.read_text(encoding="utf-8"))

    # A leftover temp file from an interrupted atomic update is cleaned up and
    # the healthy index is reported as already fine.
    temp_file = Path(index_file.name + ".tmp")
    temp_path = index_file.parent / (index_file.name + ".tmp")
    temp_path.write_text("{\"partial\": ", encoding="utf-8")
    status2 = index.recover()
    assert not temp_path.exists()
    assert status2["removed_temp"] == [str(temp_path)]
    assert status2["recovered"] is False
    assert ids_of(index.query({"x": 1})) == [1, 2, 3]


def test_failed_index_persist_keeps_writes_working_and_self_heals(
    tmp_path, monkeypatch
):
    db_path = str(tmp_path / "fail.json")
    db = JsonDatabase(db_path, query_index=True)
    db.add({"x": 1, "name": "a"})

    def raising_atomic_write(path, payload):
        raise OSError("simulated interrupted index update")

    monkeypatch.setattr(query_index_module, "atomic_write_json", raising_atomic_write)
    # The database write must succeed even though index persistence fails.
    new_id = db.add({"x": 2, "name": "b"})
    assert isinstance(new_id, int)
    monkeypatch.undo()

    healed = db.getByQuery({"x": 2})
    assert [record["name"] for record in healed] == ["b"]
    assert db.getByQuery({"x": 1})[0]["name"] == "a"


# ---------------------------------------------------------------------------
# Incremental maintenance / bulk operations / field allow-list
# ---------------------------------------------------------------------------


def test_update_by_query_and_delete_all_maintain_index(tmp_path):
    db_path = write_ledger(
        tmp_path / "bulk.json",
        [
            {"id": 1, "group": "a", "x": 1},
            {"id": 2, "group": "a", "x": 2},
            {"id": 3, "group": "b", "x": 1},
        ],
    )
    db = JsonDatabase(db_path, query_index=True)
    assert db.query_index.rebuild_count == 1

    db.updateByQuery({"group": "a"}, {"x": 9})
    assert db.query_index.rebuild_count == 1
    assert db.query_index.incremental_count == 1
    assert ids_of(db.getByQuery({"x": 9})) == [1, 2]
    assert ids_of(db.getByQuery({"x": 1})) == [3]

    db.deleteAll()
    assert db.getByQuery({}) == []
    state = db.query_index.ensure_fresh()
    assert state["id_order"] == []
    assert state["records"] == {}


def test_index_enabled_add_and_addmany_keep_signature_fresh(tmp_path):
    db_path = str(tmp_path / "api_writes.json")
    db = JsonDatabase(db_path, query_index=True)
    assert db.query_index.rebuild_count == 1  # initial empty-db build

    first_id = db.add({"x": 1, "name": "a"})
    assert isinstance(first_id, int)
    db.addMany([{"x": 2, "name": "b"}, {"x": 1, "name": "c"}])

    assert db.query_index.incremental_count == 2
    result = db.getByQuery({"x": 1})
    assert [record["name"] for record in result] == ["a", "c"]
    assert ids_of(result) == [first_id, result[1]["id"]]

    # The add hooks ran after file close, so no stale-signature rebuild happens.
    assert db.query_index.rebuild_count == 1
    state = db.query_index.ensure_fresh()
    assert state["db"]["sha256"] == db.query_index._db_signature()["sha256"]
    assert result == JsonDatabase(db_path).getByQuery({"x": 1})


def test_field_allowlist_queries_fall_back_to_scan(tmp_path):
    db_path = write_ledger(
        tmp_path / "fields.json",
        [
            {"id": 1, "a": 1, "b": "x"},
            {"id": 2, "a": 1, "b": "y"},
            {"id": 3, "a": 2, "b": "x"},
        ],
    )
    db = JsonDatabase(db_path, query_index=True, index_fields=["a"])

    assert ids_of(db.getByQuery({"a": 1})) == [1, 2]
    assert ids_of(db.getByQuery({"b": "x"})) == [1, 3]
    assert ids_of(db.getByQuery({"a": 1, "b": "y"})) == [2]
    assert db.getByQuery({"a": {1, 2}}) == []

    state = db.query_index.ensure_fresh()
    assert state["fields_config"] == ["a"]
    assert set(state["fields"].keys()) == {"a"}


# ---------------------------------------------------------------------------
# Canonical key unit checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "left,right",
    [
        (True, 1),
        (True, 1.0),
        (1, 1.0),
        (False, 0),
        (0, 0.0),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1.0}),
        ({"a": {"x": [1, True]}}, {"a": {"x": [1.0, 1]}}),
        ([1, True, 3], [1.0, 1, 3.0]),
        (None, None),
        ("1", "1"),
    ],
)
def test_canonical_key_matches_python_equality(left, right):
    assert left == right
    assert canonical_key(left) == canonical_key(right)


@pytest.mark.parametrize(
    "left,right",
    [
        ([1, 2], [2, 1]),
        ({"a": 1}, {"a": 2}),
        (None, 0),
        (True, "true"),
        ((1, 2), [1, 2]),
    ],
)
def test_canonical_key_distinguishes_python_inequality(left, right):
    assert left != right
    assert canonical_key(left) != canonical_key(right)


# ---------------------------------------------------------------------------
# Randomized differential equivalence
# ---------------------------------------------------------------------------


VALUE_POOL = [
    None,
    True,
    False,
    0,
    1,
    2,
    1.0,
    2.5,
    0.0,
    "x",
    "1",
    "deep",
    [1, 2, 3],
    [True, 2.0, "z"],
    [1, [2, 3]],
    {"a": 1, "b": [True, 2.0]},
    {"b": [1, 2], "a": {"c": True}},
    {"nested": {"key": [1, 3], "done": False}},
]


def _random_value(rng):
    return VALUE_POOL[rng.randrange(len(VALUE_POOL))]


def test_randomized_index_matches_plain_query(tmp_path):
    rng = __import__("random").Random(20261205)
    rows = []
    for record_id in range(1, 121):
        record = {"id": record_id}
        for field in ("f0", "f1", "f2"):
            if rng.random() < 0.12:
                continue  # genuinely missing field
            record[field] = _random_value(rng)
        rows.append(record)

    db_path = write_ledger(tmp_path / "random.json", rows)
    plain = JsonDatabase(db_path)
    indexed = JsonDatabase(db_path, query_index=True)

    for _ in range(400):
        field_count = rng.choice([1, 1, 1, 2])
        fields = rng.sample(["f0", "f1", "f2"], field_count)
        query = {field: _random_value(rng) for field in fields}

        expected = plain.getByQuery(query)
        actual = indexed.getByQuery(query)
        assert ids_of(actual) == ids_of(expected), (
            "id order mismatch for query {0!r}: indexed={1} plain={2}".format(
                query, ids_of(actual), ids_of(expected)
            )
        )
        assert actual == expected, "record content mismatch for query {0!r}".format(query)

    # Canonical-key quotient must agree with Python equality across the pool.
    for left in VALUE_POOL:
        for right in VALUE_POOL:
            assert (canonical_key(left) == canonical_key(right)) == (left == right)
