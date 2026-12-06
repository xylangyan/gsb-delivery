"""Tests for row-identity resolution and the two-phase batch transform.

These cover the three disk-database acceptance classes from the task:

1. A table whose business column ``rowid`` repeats the same value on two
   physical rows; the multi-field output also writes a column named ``rowid``
   plus a derived column.  Each physical row must receive its own result.
2. A table with a composite key where another transaction corrects one row
   after planning; confirmation must reject the whole batch with the first
   real conflict and leave the database consistent.
3. A table where all three rowid aliases (``rowid``, ``_rowid_``, ``oid``)
   are occupied by business columns and no key exists; planning must refuse
   before any write with an exact reason.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from click.testing import CliRunner

from sqlite_transform import cli
from sqlite_transform.batch import (
    BatchPlan,
    ConflictError,
    Mapping,
    confirm_plan,
    plan_transform,
    run_batch,
)
from sqlite_transform.identity import (
    IdentityUnavailable,
    resolve_identity,
)


def connect(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def columns_of(conn, table):
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


# ---------------------------------------------------------------------------
# Identity resolution
# ---------------------------------------------------------------------------


def test_resolve_identity_duplicate_business_rowid_uses_free_alias(tmp_path):
    path = tmp_path / "db1.db"
    conn = connect(path)
    conn.execute("CREATE TABLE inventory (rowid TEXT, sku TEXT)")
    conn.executemany(
        "INSERT INTO inventory VALUES (?, ?)", [("K", "A"), ("K", "B")]
    )
    conn.commit()

    identity = resolve_identity(conn, "inventory")
    assert identity.kind == "rowid"
    assert identity.key_columns == ("_rowid_",)
    assert identity.rowid_alias == "_rowid_"
    keys = [row[0] for row in conn.execute('SELECT "_rowid_" FROM inventory ORDER BY "_rowid_"')]
    assert keys == [1, 2]
    conn.close()


def test_resolve_identity_uses_oid_when_first_two_aliases_occupied(tmp_path):
    path = tmp_path / "db.db"
    conn = connect(path)
    conn.execute("CREATE TABLE t (rowid TEXT, _rowid_ TEXT, v TEXT)")
    conn.execute("INSERT INTO t VALUES ('k', 'r', 'x')")
    conn.commit()

    identity = resolve_identity(conn, "t")
    assert identity.kind == "rowid"
    assert identity.key_columns == ("oid",)
    assert conn.execute('SELECT oid FROM t').fetchone()[0] == 1
    conn.close()


def test_resolve_identity_case_insensitive_shadowing(tmp_path):
    path = tmp_path / "db.db"
    conn = connect(path)
    conn.execute('CREATE TABLE t ("RowId" TEXT, v TEXT)')
    conn.execute("INSERT INTO t VALUES ('K', 'x')")
    conn.commit()

    identity = resolve_identity(conn, "t")
    assert identity.key_columns == ("_rowid_",)
    conn.close()


def test_resolve_identity_composite_primary_key(tmp_path):
    path = tmp_path / "db2.db"
    conn = connect(path)
    conn.execute(
        "CREATE TABLE stock (warehouse TEXT, sku TEXT, label TEXT, "
        "PRIMARY KEY (warehouse, sku))"
    )
    conn.execute("INSERT INTO stock VALUES ('WH1', 'A', 'old')")
    conn.commit()

    identity = resolve_identity(conn, "stock")
    assert identity.kind == "primary_key"
    assert identity.key_columns == ("warehouse", "sku")
    conn.close()


def test_resolve_identity_without_rowid_uses_declared_key(tmp_path):
    path = tmp_path / "db.db"
    conn = connect(path)
    conn.execute(
        "CREATE TABLE k (a TEXT, b TEXT, v INT, PRIMARY KEY(a, b)) WITHOUT ROWID"
    )
    conn.execute("INSERT INTO k VALUES ('x', '1', 1)")
    conn.commit()

    identity = resolve_identity(conn, "k")
    assert identity.kind == "primary_key"
    assert identity.key_columns == ("a", "b")
    assert identity.without_rowid is True
    conn.close()


def test_resolve_identity_integer_primary_key_is_declared_key(tmp_path):
    path = tmp_path / "db.db"
    conn = connect(path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO t VALUES (NULL, 'a')")
    conn.commit()

    identity = resolve_identity(conn, "t")
    assert identity.kind == "primary_key"
    assert identity.key_columns == ("id",)
    conn.close()


def test_resolve_identity_all_aliases_occupied_refuses(tmp_path):
    path = tmp_path / "db3.db"
    conn = connect(path)
    conn.execute("CREATE TABLE no_key (rowid TEXT, _rowid_ TEXT, oid TEXT, sku TEXT)")
    conn.executemany(
        "INSERT INTO no_key VALUES (?, ?, ?, ?)",
        [("K", "r1", "o1", "A"), ("K", "r2", "o2", "B")],
    )
    conn.commit()

    with pytest.raises(IdentityUnavailable) as excinfo:
        resolve_identity(conn, "no_key")
    reason = excinfo.value.reason
    assert "rowid" in reason and "_rowid_" in reason and "oid" in reason
    assert "no declared primary key" in reason
    conn.close()


def test_resolve_identity_reserved_target_alias_skips_it(tmp_path):
    path = tmp_path / "db.db"
    conn = connect(path)
    conn.execute("CREATE TABLE t (rowid TEXT, sku TEXT)")
    conn.execute("INSERT INTO t VALUES ('K', 'A')")
    conn.commit()

    identity = resolve_identity(conn, "t", reserved_names={"_rowid_"})
    assert identity.key_columns == ("oid",)
    conn.close()


# ---------------------------------------------------------------------------
# Legacy `lambda --multi` entry (the existing multi-field entry point)
# ---------------------------------------------------------------------------


def build_db1(path):
    conn = connect(path)
    conn.execute("CREATE TABLE inventory (rowid TEXT, sku TEXT, stock INTEGER)")
    conn.executemany(
        "INSERT INTO inventory VALUES (?, ?, ?)",
        [("K", "SKU-A", 10), ("K", "SKU-B", 20)],
    )
    conn.commit()
    conn.close()


def test_cli_multi_db1_duplicate_business_rowid_each_row_gets_own_result(tmp_path):
    db_path = tmp_path / "db1.db"
    build_db1(db_path)

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            str(db_path),
            "inventory",
            "sku",
            "--multi",
            "-s",
            "--code",
            'return {"rowid": value + "-CLEAN", "derived": value.upper() + "#" + str(len(value))}',
        ],
    )
    assert result.exit_code == 0, result.output

    conn = connect(db_path)
    rows = conn.execute(
        'SELECT rowid AS business_rowid, "_rowid_" AS real_rowid, sku, derived '
        "FROM inventory ORDER BY real_rowid"
    ).fetchall()
    assert [(r["business_rowid"], r["real_rowid"], r["sku"], r["derived"]) for r in rows] == [
        ("SKU-A-CLEAN", 1, "SKU-A", "SKU-A#5"),
        ("SKU-B-CLEAN", 2, "SKU-B", "SKU-B#5"),
    ]
    # The receipt-like key (real rowid) re-checks each written row.
    assert conn.execute(
        'SELECT derived FROM inventory WHERE "_rowid_" = 1'
    ).fetchone()["derived"] == "SKU-A#5"
    assert conn.execute(
        'SELECT derived FROM inventory WHERE "_rowid_" = 2'
    ).fetchone()["derived"] == "SKU-B#5"
    conn.close()


def test_cli_multi_new_output_named_after_chosen_alias_keeps_location(tmp_path):
    # Business column occupies `rowid`; the transform itself creates a new
    # column named `_rowid_`, which would shadow the initially chosen alias.
    db_path = tmp_path / "alias_collision.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE t (rowid TEXT, sku TEXT)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [("K", "A"), ("K", "B")])
    conn.commit()
    conn.close()

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda", str(db_path), "t", "sku", "--multi", "-s",
            "--code", 'return {"_rowid_": value + "-ALIAS", "derived": value}',
        ],
    )
    assert result.exit_code == 0, result.output

    conn = connect(db_path)
    rows = conn.execute(
        'SELECT rowid AS biz_rowid, oid AS real_rowid, "_rowid_" AS new_alias_col, derived '
        "FROM t ORDER BY oid"
    ).fetchall()
    assert [(r["biz_rowid"], r["real_rowid"], r["new_alias_col"], r["derived"]) for r in rows] == [
        ("K", 1, "A-ALIAS", "A"),
        ("K", 2, "B-ALIAS", "B"),
    ]
    conn.close()


def test_cli_multi_db3_all_aliases_occupied_rejects_before_writes(tmp_path):
    db_path = tmp_path / "db3.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE no_key (rowid TEXT, _rowid_ TEXT, oid TEXT, sku TEXT)")
    conn.executemany(
        "INSERT INTO no_key VALUES (?, ?, ?, ?)",
        [("K", "r1", "o1", "A"), ("K", "r2", "o2", "B")],
    )
    conn.commit()
    conn.close()

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            str(db_path),
            "no_key",
            "sku",
            "--multi",
            "-s",
            "--code",
            'return {"rowid": value + "-X", "derived": value}',
        ],
    )
    assert result.exit_code != 0
    assert "all rowid aliases" in result.output
    assert "rowid, _rowid_, oid" in result.output

    conn = connect(db_path)
    assert columns_of(conn, "no_key") == ["rowid", "_rowid_", "oid", "sku"]
    assert [tuple(r) for r in conn.execute("SELECT * FROM no_key ORDER BY rowid")] == [
        ("K", "r1", "o1", "A"),
        ("K", "r2", "o2", "B"),
    ]
    conn.close()


def test_cli_multi_composite_key_writes_each_row(tmp_path):
    db_path = tmp_path / "stock.db"
    conn = connect(db_path)
    conn.execute(
        "CREATE TABLE stock (warehouse TEXT, sku TEXT, label TEXT, "
        "PRIMARY KEY (warehouse, sku))"
    )
    conn.executemany(
        "INSERT INTO stock VALUES (?, ?, ?)",
        [("WH1", "A", "old-a"), ("WH1", "B", "old-b"), ("WH2", "C", "old-c")],
    )
    conn.commit()
    conn.close()

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            str(db_path),
            "stock",
            "label",
            "--multi",
            "-s",
            "--code",
            'return {"label": value.upper(), "tag": value + "-TAG"}',
        ],
    )
    assert result.exit_code == 0, result.output

    conn = connect(db_path)
    rows = conn.execute(
        "SELECT warehouse, sku, label, tag FROM stock ORDER BY warehouse, sku"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("WH1", "A", "OLD-A", "old-a-TAG"),
        ("WH1", "B", "OLD-B", "old-b-TAG"),
        ("WH2", "C", "OLD-C", "old-c-TAG"),
    ]
    conn.close()


# ---------------------------------------------------------------------------
# Single-field compatibility with business columns sharing identity names
# ---------------------------------------------------------------------------


def test_single_field_transform_on_business_rowid_column(tmp_path):
    db_path = tmp_path / "rowidbiz.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE inventory (rowid TEXT, sku TEXT)")
    conn.executemany(
        "INSERT INTO inventory VALUES (?, ?)", [("k-one", "SKU-A"), ("k-two", "SKU-B")]
    )
    conn.commit()
    conn.close()

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            str(db_path),
            "inventory",
            "rowid",
            "-s",
            "--code",
            "value.upper()",
        ],
    )
    assert result.exit_code == 0, result.output
    conn = connect(db_path)
    rows = conn.execute(
        'SELECT rowid AS biz, "_rowid_" AS real FROM inventory ORDER BY real'
    ).fetchall()
    assert [(r["biz"], r["real"]) for r in rows] == [("K-ONE", 1), ("K-TWO", 2)]
    conn.close()

    # Writing a transformed source into the existing same-named target key
    # must target the business column, not the implicit rowid.
    db_path2 = tmp_path / "db1.db"
    build_db1(db_path2)
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            str(db_path2),
            "inventory",
            "sku",
            "--output",
            "rowid",
            "-s",
            "--code",
            "value.lower()",
        ],
    )
    assert result.exit_code == 0, result.output
    conn = connect(db_path2)
    rows = conn.execute(
        'SELECT rowid AS biz, "_rowid_" AS real FROM inventory ORDER BY real'
    ).fetchall()
    assert [(r["biz"], r["real"]) for r in rows] == [("sku-a", 1), ("sku-b", 2)]
    conn.close()


def test_single_field_output_to_new_column_still_works_with_shadowed_rowid(tmp_path):
    db_path = tmp_path / "db1.db"
    build_db1(db_path)
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            str(db_path),
            "inventory",
            "stock",
            "--output",
            "stock_plus",
            "--output-type",
            "integer",
            "-s",
            "--code",
            "value + 1",
        ],
    )
    assert result.exit_code == 0, result.output
    conn = connect(db_path)
    assert [r[0] for r in conn.execute("SELECT stock_plus FROM inventory ORDER BY _rowid_")] == [
        11,
        21,
    ]
    conn.close()


# ---------------------------------------------------------------------------
# Snapshot semantics across mappings that share same-named keys
# ---------------------------------------------------------------------------


def test_batch_all_cells_computed_from_entry_snapshot(tmp_path):
    db_path = tmp_path / "snap.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT, b TEXT)")
    conn.executemany("INSERT INTO t VALUES (?, ?, ?)", [(1, "x", "y"), (2, "p", "q")])
    conn.commit()
    conn.close()

    plan = plan_transform(
        str(db_path),
        "t",
        [
            Mapping(source="a", target="b", code="value + '-changed'"),
            Mapping(source="b", target="c", code="value + '-src'"),
        ],
    )
    receipt = confirm_plan(plan)
    assert receipt.status == "applied"

    conn = connect(db_path)
    rows = conn.execute("SELECT id, a, b, c FROM t ORDER BY id").fetchall()
    # The second mapping reads the ORIGINAL b ('y'/'q'), not the value the
    # first mapping writes into b ('x-changed'/'p-changed').
    assert [tuple(r) for r in rows] == [
        (1, "x", "x-changed", "y-src"),
        (2, "p", "p-changed", "q-src"),
    ]
    conn.close()


def test_plan_does_not_write_and_missing_source_fails_cleanly(tmp_path):
    db_path = tmp_path / "db.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'x')")
    conn.commit()
    conn.close()

    plan = plan_transform(
        str(db_path), "t", [Mapping(source="a", target="b", code="value")]
    )
    assert not (tmp_path / "db.db.plan.json").exists()
    conn = connect(db_path)
    assert columns_of(conn, "t") == ["id", "a"]
    conn.close()

    with pytest.raises(Exception):
        plan_transform(
            str(db_path), "t", [Mapping(source="missing", target="b", code="value")]
        )
    conn = connect(db_path)
    assert columns_of(conn, "t") == ["id", "a"]
    conn.close()


# ---------------------------------------------------------------------------
# Two-phase plan / confirm, conflicts and receipts (DB2 class)
# ---------------------------------------------------------------------------


def build_db2(path):
    conn = connect(path)
    conn.execute(
        "CREATE TABLE stock (warehouse TEXT, sku TEXT, qty INTEGER, label TEXT, "
        "PRIMARY KEY (warehouse, sku))"
    )
    conn.executemany(
        "INSERT INTO stock VALUES (?, ?, ?, ?)",
        [("WH1", "A", 10, "old-a"), ("WH1", "B", 20, "old-b")],
    )
    conn.commit()
    conn.close()


DB2_MAPPINGS = [
    Mapping(source="label", target="label", code="value.upper() + '-CLEAN'"),
    Mapping(source="sku", target="tag", code="value + '-TAG'"),
]


def test_batch_plan_confirm_applied_receipt_has_usable_keys(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)

    plan = plan_transform(str(db_path), "stock", DB2_MAPPINGS)
    assert plan.identity.kind == "primary_key"
    assert [row.key_display for row in plan.rows] == [["WH1", "A"], ["WH1", "B"]]

    receipt = confirm_plan(plan)
    assert receipt.status == "applied"
    assert receipt.transaction == "committed"
    assert receipt.rows_applied == 2
    assert receipt.key_columns == ["warehouse", "sku"]
    assert [item["key"] for item in receipt.applied] == [["WH1", "A"], ["WH1", "B"]]
    json.dumps(receipt.to_dict())  # receipt is JSON-serializable

    conn = connect(db_path)
    rows = conn.execute(
        "SELECT warehouse, sku, label, tag FROM stock ORDER BY warehouse, sku"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("WH1", "A", "OLD-A-CLEAN", "A-TAG"),
        ("WH1", "B", "OLD-B-CLEAN", "B-TAG"),
    ]
    # Re-check via the receipt's original composite keys.
    for item in receipt.applied:
        warehouse, sku = item["key"]
        row = conn.execute(
            "SELECT label, tag FROM stock WHERE warehouse = ? AND sku = ?",
            (warehouse, sku),
        ).fetchone()
        assert row["label"] == item["changes"]["label"]
        assert row["tag"] == item["changes"]["tag"]
    conn.close()


def test_batch_conflict_external_correction_rejects_whole_batch(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)

    plan = plan_transform(str(db_path), "stock", DB2_MAPPINGS)

    # Another transaction corrects one planned row and adds an unrelated row.
    external = sqlite3.connect(str(db_path))
    external.execute("BEGIN")
    external.execute(
        "UPDATE stock SET label = 'EXTERNAL-FIX' WHERE warehouse = 'WH1' AND sku = 'A'"
    )
    external.execute("INSERT INTO stock VALUES ('WH2', 'C', 5, 'new-row')")
    external.commit()
    external.close()

    with pytest.raises(ConflictError) as excinfo:
        confirm_plan(plan)
    receipt = excinfo.value.receipt
    assert receipt.status == "rejected"
    assert receipt.transaction == "rolled_back"
    assert receipt.rows_applied == 0
    first = receipt.first_conflict
    assert first["code"] == "externally_modified"
    assert first["key"] == ["WH1", "A"]
    assert first["key_columns"] == ["warehouse", "sku"]
    assert first["changed_columns"]["label"] == {
        "expected_at_plan": "old-a",
        "current_before_commit": "EXTERNAL-FIX",
    }
    assert "WH1" in first["message"] and "A" in first["message"]

    conn = connect(db_path)
    # New target column from the plan was rolled back as well (no half columns).
    assert columns_of(conn, "stock") == ["warehouse", "sku", "qty", "label"]
    rows = conn.execute(
        "SELECT warehouse, sku, label FROM stock ORDER BY warehouse, sku"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("WH1", "A", "EXTERNAL-FIX"),  # external correction survives
        ("WH1", "B", "old-b"),  # clean planned row was NOT written
        ("WH2", "C", "new-row"),  # unrelated new row untouched
    ]
    conn.close()


def test_batch_conflict_missing_row_rejects(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)
    plan = plan_transform(str(db_path), "stock", DB2_MAPPINGS)

    external = sqlite3.connect(str(db_path))
    external.execute("DELETE FROM stock WHERE warehouse = 'WH1' AND sku = 'B'")
    external.commit()
    external.close()

    with pytest.raises(ConflictError) as excinfo:
        confirm_plan(plan)
    assert excinfo.value.first_conflict["code"] == "row_missing"
    assert excinfo.value.first_conflict["key"] == ["WH1", "B"]

    conn = connect(db_path)
    assert columns_of(conn, "stock") == ["warehouse", "sku", "qty", "label"]
    assert conn.execute("SELECT COUNT(*) FROM stock").fetchone()[0] == 1
    conn.close()


def test_unrelated_new_row_after_plan_is_not_overwritten(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)
    plan = plan_transform(str(db_path), "stock", DB2_MAPPINGS)

    external = sqlite3.connect(str(db_path))
    external.execute("INSERT INTO stock VALUES ('WH9', 'Z', 99, 'late-row')")
    external.commit()
    external.close()

    receipt = confirm_plan(plan)
    assert receipt.status == "applied"
    conn = connect(db_path)
    row = conn.execute(
        "SELECT label, tag FROM stock WHERE warehouse = 'WH9' AND sku = 'Z'"
    ).fetchone()
    assert row["label"] == "late-row"
    assert row["tag"] is None
    conn.close()


def test_two_concurrent_batches_one_conflict_one_wins(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)

    plan_a = plan_transform(
        str(db_path),
        "stock",
        [Mapping(source="label", target="label", code="value + '-BATCH-A'")],
    )
    plan_b = plan_transform(
        str(db_path),
        "stock",
        [Mapping(source="label", target="label", code="value + '-BATCH-B'")],
    )

    outcomes = []
    errors = []

    def confirm(plan):
        try:
            receipt = confirm_plan(plan)
            return ("applied", receipt.rows_applied)
        except ConflictError as exc:
            return ("conflict", exc.first_conflict["key"])
        except Exception as exc:  # noqa: BLE001 - recorded for assertion
            return ("error", repr(exc))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm, plan_a), pool.submit(confirm, plan_b)]
        outcomes = [future.result() for future in futures]

    applied = [item for item in outcomes if item[0] == "applied"]
    conflicts = [item for item in outcomes if item[0] == "conflict"]
    assert len(applied) == 1, outcomes
    assert len(conflicts) == 1, outcomes
    assert conflicts[0][1] == ["WH1", "A"] or conflicts[0][1] == ["WH1", "B"]

    conn = connect(db_path)
    labels = [r[0] for r in conn.execute("SELECT label FROM stock ORDER BY warehouse, sku")]
    # Every row carries exactly one winner's suffix; no interleaved/half write.
    assert all(label.endswith("-BATCH-A") or label.endswith("-BATCH-B") for label in labels)
    assert not any("BATCH-A" in label and "BATCH-B" in label for label in labels)
    conn.close()


def test_plan_file_roundtrip_and_cli_plan_confirm_flow(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "mappings": [
                    {"source": "label", "target": "label", "code": "value.upper()"},
                    {"source": "qty", "target": "qty_tag", "code": "str(value) + '-q'"},
                ]
            }
        ),
        encoding="utf-8",
    )
    plan_path = tmp_path / "plan.json"
    runner = CliRunner()

    result = runner.invoke(
        cli.cli,
        ["batch", "plan", str(db_path), "stock", "--spec", str(spec_path),
         "--plan-file", str(plan_path)],
    )
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["identity"]["key_columns"] == ["warehouse", "sku"]
    assert plan_path.exists()

    # External correction between the two confirmations, via a separate conn.
    external = sqlite3.connect(str(db_path))
    external.execute(
        "UPDATE stock SET label = 'EXTERNAL' WHERE warehouse = 'WH1' AND sku = 'A'"
    )
    external.commit()
    external.close()

    result = runner.invoke(cli.cli, ["batch", "confirm", str(plan_path)])
    assert result.exit_code != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "rejected"
    assert receipt["first_conflict"]["key"] == ["WH1", "A"]

    # A fresh plan against the corrected table confirms successfully.
    result = runner.invoke(
        cli.cli,
        ["batch", "plan", str(db_path), "stock", "--spec", str(spec_path),
         "--plan-file", str(plan_path)],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(cli.cli, ["batch", "confirm", str(plan_path)])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "applied"
    conn = connect(db_path)
    row = conn.execute(
        "SELECT label, qty_tag FROM stock WHERE warehouse='WH1' AND sku='A'"
    ).fetchone()
    assert row["label"] == "EXTERNAL".upper()
    assert row["qty_tag"] == "10-q"
    conn.close()


def test_batch_run_cli_success(tmp_path):
    db_path = tmp_path / "db2.db"
    build_db2(db_path)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps({"mappings": [{"source": "label", "target": "label", "code": "value.swapcase()"}]}),
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli.cli, ["batch", "run", str(db_path), "stock", "--spec", str(spec_path)]
    )
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "applied"
    conn = connect(db_path)
    assert [r[0] for r in conn.execute("SELECT label FROM stock ORDER BY warehouse, sku")] == [
        "OLD-A",
        "OLD-B",
    ]
    conn.close()


# ---------------------------------------------------------------------------
# Triggers and transactions stay in effect
# ---------------------------------------------------------------------------


def test_legacy_multi_fires_after_update_trigger(tmp_path):
    db_path = tmp_path / "trg.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, "a"), (2, "b")])
    conn.execute(
        "CREATE TABLE audit (id INTEGER, old_name TEXT, new_name TEXT)"
    )
    conn.execute(
        "CREATE TRIGGER t_audit AFTER UPDATE ON t "
        "BEGIN INSERT INTO audit (id, old_name, new_name) "
        "VALUES (NEW.id, OLD.name, NEW.name); END"
    )
    conn.commit()
    conn.close()

    result = CliRunner().invoke(
        cli.cli,
        ["lambda", str(db_path), "t", "name", "--multi", "-s",
         "--code", 'return {"name": value.upper(), "extra": value + "!"}'],
    )
    assert result.exit_code == 0, result.output

    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 2
    assert [tuple(r) for r in conn.execute("SELECT id, old_name, new_name FROM audit ORDER BY id")] == [
        (1, "a", "A"),
        (2, "b", "B"),
    ]
    conn.close()


def test_batch_confirm_trigger_abort_rolls_back(tmp_path):
    db_path = tmp_path / "trg2.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, "a"), (2, "b")])
    conn.execute(
        "CREATE TRIGGER t_block BEFORE UPDATE ON t "
        "BEGIN SELECT RAISE(ABORT, 'trigger blocked the update'); END"
    )
    conn.commit()
    conn.close()

    plan = plan_transform(
        str(db_path), "t", [Mapping(source="name", target="name", code="value.upper()")]
    )
    with pytest.raises(sqlite3.DatabaseError, match="trigger blocked"):
        confirm_plan(plan)

    conn = connect(db_path)
    assert [r[0] for r in conn.execute("SELECT name FROM t ORDER BY id")] == ["a", "b"]
    conn.close()


# ---------------------------------------------------------------------------
# Value handling and receipt re-check on rowid-kind table
# ---------------------------------------------------------------------------


def test_receipt_keys_recheck_rowid_kind_with_business_rowid(tmp_path):
    db_path = tmp_path / "db1.db"
    build_db1(db_path)
    plan = plan_transform(
        str(db_path),
        "inventory",
        [
            Mapping(source="sku", target="rowid", code="value + '-R'"),
            Mapping(source="sku", target="derived", code="value.lower()"),
        ],
    )
    receipt = confirm_plan(plan)
    assert receipt.identity["kind"] == "rowid"
    assert receipt.key_columns == ["_rowid_"]
    assert receipt.rows_applied == 2

    conn = connect(db_path)
    for item in receipt.applied:
        real_rowid = item["key"]
        row = conn.execute(
            'SELECT rowid AS biz, derived FROM inventory WHERE "_rowid_" = ?',
            (real_rowid,),
        ).fetchone()
        assert row["biz"] == item["changes"]["rowid"]
        assert row["derived"] == item["changes"]["derived"]
    conn.close()


def test_batch_bytes_and_list_values_round_trip(tmp_path):
    db_path = tmp_path / "blob.db"
    conn = connect(db_path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'x')")
    conn.commit()
    conn.close()

    plan = plan_transform(
        str(db_path),
        "t",
        [
            Mapping(source="payload", target="blob_col", func=lambda value: b"\x00\x01" + value.encode()),
            Mapping(source="payload", target="list_col", func=lambda value: [value, value]),
        ],
    )
    plan_path = tmp_path / "plan.json"
    plan.save(str(plan_path))
    reloaded = BatchPlan.load(str(plan_path))
    receipt = confirm_plan(reloaded)
    assert receipt.status == "applied"

    conn = connect(db_path)
    row = conn.execute("SELECT blob_col, list_col FROM t").fetchone()
    assert row["blob_col"] == b"\x00\x01x"
    assert json.loads(row["list_col"]) == ["x", "x"]
    conn.close()
