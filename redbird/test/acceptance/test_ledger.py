"""Tests for the versioned ledger and its immutable journal."""

import pytest

from redbird.acceptance import VersionedLedger
from redbird.oper import greater_than


def test_insert_starts_at_version_one():
    ledger = VersionedLedger("wh")
    row = ledger.insert({"name": "x", "value": 1}, row_id="r1")
    assert row.version == 1
    assert row.origin == "initial"
    assert ledger.head_version("r1") == 1
    assert ledger.head_data("r1") == {"name": "x", "value": 1}


def test_duplicate_insert_rejected():
    ledger = VersionedLedger("wh")
    ledger.insert({"value": 1}, row_id="r1")
    with pytest.raises(KeyError):
        ledger.insert({"value": 2}, row_id="r1")


def test_write_appends_version_and_keeps_history():
    ledger = VersionedLedger("wh")
    ledger.insert({"value": 1}, row_id="r1")
    ledger.write_version("r1", {"value": 2}, base_version=1, actor="t1")
    ledger.write_version("r1", {"value": 3}, base_version=2, actor="t2")

    assert ledger.head_version("r1") == 3
    assert ledger.head_data("r1") == {"value": 3}
    assert [row.version for row in ledger.history("r1")] == [1, 2, 3]
    assert [row.data["value"] for row in ledger.history("r1")] == [1, 2, 3]


def test_stale_write_refuses_to_overwrite_head():
    ledger = VersionedLedger("wh")
    ledger.insert({"value": 1}, row_id="r1")
    ledger.write_version("r1", {"value": 2}, base_version=1)
    with pytest.raises(RuntimeError):
        ledger.write_version("r1", {"value": 9}, base_version=1)
    # Head must stay untouched after the refused write.
    assert ledger.head_data("r1") == {"value": 2}
    assert ledger.head_version("r1") == 2


def test_restore_appends_new_version_without_erasing_gap():
    ledger = VersionedLedger("wh")
    ledger.insert({"value": 1}, row_id="r1")
    ledger.write_version("r1", {"value": 5}, base_version=1)
    restored = ledger.restore_version("r1", version=1)

    assert restored.version == 3
    assert restored.data == {"value": 1}
    assert ledger.head_version("r1") == 3
    # The intermediate value is still present in the version chain.
    assert [row.data["value"] for row in ledger.history("r1")] == [1, 5, 1]


def test_read_filters_on_head_and_journals():
    ledger = VersionedLedger("wh")
    ledger.insert({"id": "r1", "kind": "a", "n": 1}, row_id="r1")
    ledger.insert({"id": "r2", "kind": "a", "n": 3}, row_id="r2")
    ledger.insert({"id": "r3", "kind": "b", "n": 5}, row_id="r3")

    rows = ledger.read({"kind": "a", "n": greater_than(2)}, actor="viewer")
    assert [row.row_id for row in rows] == ["r2"]

    journal = ledger.journal()
    assert [entry.kind for entry in journal] == [
        "insert", "insert", "insert", "read",
    ]
    read_entry = journal[-1]
    assert read_entry.actor == "viewer"
    assert set(read_entry.query) == {"kind", "n"}
    assert read_entry.query["kind"] == "a"
    assert read_entry.seq == len(journal)


def test_two_scopes_are_fully_isolated():
    jia = VersionedLedger("jia")
    yi = VersionedLedger("yi")
    jia.insert({"code": "INS-1", "value": 1}, row_id="r1")
    yi.insert({"code": "INS-1", "value": 1}, row_id="r1")

    jia.write_version("r1", {"code": "INS-1", "value": 99}, base_version=1)

    assert jia.head_data("r1")["value"] == 99
    assert yi.head_data("r1")["value"] == 1
    assert yi.head_version("r1") == 1
    assert [e.kind for e in yi.journal()] == ["insert"]


def test_snapshot_and_head_data_are_deep_copies():
    ledger = VersionedLedger("wh")
    ledger.insert({"nested": {"x": 1}}, row_id="r1")
    snapshot = ledger.snapshot()
    snapshot["r1"]["nested"]["x"] = 999
    assert ledger.head_data("r1")["nested"]["x"] == 1


def test_get_version_returns_immutable_snapshot():
    ledger = VersionedLedger("wh")
    ledger.insert({"value": 1}, row_id="r1")
    ledger.write_version("r1", {"value": 2}, base_version=1)
    old = ledger.get_version("r1", 1)
    old.data["value"] = 999
    assert ledger.get_version("r1", 1).data["value"] == 1


def test_unknown_row_and_version_errors():
    ledger = VersionedLedger("wh")
    ledger.insert({"value": 1}, row_id="r1")
    with pytest.raises(KeyError):
        ledger.head_version("missing")
    with pytest.raises(ValueError):
        ledger.get_version("r1", 5)
