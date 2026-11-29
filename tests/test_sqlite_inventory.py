import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
import sqlite_utils
from click.testing import CliRunner

from db_to_sqlite import cli

ROOT = Path(__file__).parent.parent


def make_source(path, rows, *, pk=True, extra_ddl=""):
    path = Path(path)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    if pk:
        con.execute(
            "CREATE TABLE inventory ("
            "item_no TEXT NOT NULL, depot TEXT NOT NULL, qty INTEGER, "
            "PRIMARY KEY(depot, item_no))"
        )
    else:
        con.execute("CREATE TABLE inventory (item_no TEXT, depot TEXT, qty INTEGER)")
    con.executescript(extra_ddl)
    con.executemany("INSERT INTO inventory VALUES (?, ?, ?)", rows)
    con.commit()
    con.close()
    return path


def make_old_store(path, *, wal=True, labeled=(11,), note_11="已盘"):
    path = Path(path)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()
    con = sqlite3.connect(path)
    if wal:
        assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    con.executescript(
        """
        CREATE TABLE inventory(item_no TEXT, depot TEXT, qty INTEGER, note TEXT);
        CREATE TABLE labels(id INTEGER PRIMARY KEY, inv_rowid INTEGER);
        CREATE TABLE qty_audit(
            id INTEGER PRIMARY KEY, inv_rowid INTEGER,
            old_qty INTEGER, new_qty INTEGER
        );
        CREATE INDEX idx_inventory_note ON inventory(note);
        CREATE VIEW inventory_view AS SELECT item_no, depot, qty FROM inventory;
        CREATE TRIGGER inventory_qty_au AFTER UPDATE OF qty ON inventory
        FOR EACH ROW WHEN OLD.qty IS NOT NEW.qty
        BEGIN
            INSERT INTO qty_audit(inv_rowid, old_qty, new_qty)
            VALUES (OLD.rowid, OLD.qty, NEW.qty);
        END;
        """
    )
    con.execute(
        "INSERT INTO inventory(rowid, item_no, depot, qty, note) "
        "VALUES (10,'01','east',5,NULL),(11,'01','east',6,NULL),"
        "(20,'01','west',20,NULL)"
    )
    con.executemany(
        "INSERT INTO labels(inv_rowid) VALUES (?)", [(rowid,) for rowid in labeled]
    )
    if note_11 is not None:
        con.execute("UPDATE inventory SET note=? WHERE rowid=11", (note_11,))
    con.commit()
    con.close()
    return path


def invoke(src, dst, *extra):
    return CliRunner().invoke(
        cli.cli,
        ["sqlite:///" + str(src), str(dst), "--table", "inventory", *extra],
        catch_exceptions=False,
    )


def test_empty_source_table_keeps_composite_primary_key(tmpdir):
    src = make_source(tmpdir / "source.db", [])
    dst = tmpdir / "store.db"
    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(str(dst))
    table = db["inventory"]
    assert table.count == 0
    assert table.pks == ["depot", "item_no"]
    columns = {column.name: column for column in table.columns}
    assert [column.name for column in table.columns] == ["item_no", "depot", "qty"]
    assert columns["depot"].notnull == 1
    assert columns["item_no"].notnull == 1
    assert (
        table.schema
        == 'CREATE TABLE "inventory" (\n'
        '   "item_no" TEXT NOT NULL,\n'
        '   "depot" TEXT NOT NULL,\n'
        '   "qty" INTEGER,\n'
        '   PRIMARY KEY ("depot", "item_no")\n'
        ")"
    )


def test_fresh_nonempty_export_keeps_primary_key_and_not_null(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 5), ("02", "east", 7)])
    dst = tmpdir / "store.db"
    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(str(dst))
    table = db["inventory"]
    assert table.pks == ["depot", "item_no"]
    columns = {column.name: column for column in table.columns}
    assert columns["depot"].notnull == 1
    assert columns["item_no"].notnull == 1
    assert [column.name for column in table.columns] == ["item_no", "depot", "qty"]
    con = sqlite3.connect(str(dst))
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO inventory(item_no, depot, qty) VALUES ('03', NULL, 1)")
    con.close()


def test_empty_source_table_without_primary_key_stays_without_pk(tmpdir):
    src = make_source(tmpdir / "source.db", [], pk=False)
    dst = tmpdir / "store.db"
    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(str(dst))
    assert db["inventory"].pks == ["rowid"]
    assert db["inventory"].count == 0
    assert "PRIMARY KEY" not in db["inventory"].schema.upper()


def test_merge_preserves_rowid_note_label_and_audit(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = make_old_store(tmpdir / "store.db")

    # A report already holding a read transaction must keep the old snapshot.
    reader = sqlite3.connect(str(dst))
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM inventory").fetchall()

    result = invoke(src, dst)
    assert result.exit_code == 0, result.output

    assert reader.execute("SELECT count(*) FROM inventory").fetchone() == (3,)
    reader.close()

    con = sqlite3.connect(str(dst))
    assert con.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    rows = con.execute(
        "SELECT rowid, item_no, depot, qty, note FROM inventory ORDER BY rowid"
    ).fetchall()
    assert rows == [
        (11, "01", "east", 7, "已盘"),
        (20, "01", "west", 20, None),
    ]
    assert con.execute("SELECT inv_rowid FROM labels").fetchall() == [(11,)]
    assert con.execute(
        "SELECT inv_rowid, old_qty, new_qty FROM qty_audit"
    ).fetchall() == [(11, 6, 7)]
    # Trigger, index and view survive the table rebuild
    trigger_sql = con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory_qty_au'"
    ).fetchone()[0]
    assert "AFTER UPDATE OF qty ON inventory" in trigger_sql
    assert con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_inventory_note'"
    ).fetchone() is not None
    assert con.execute("SELECT * FROM inventory_view").fetchall() == [
        ("01", "east", 7),
        ("01", "west", 20),
    ]
    # Duplicate business key is rejected by the new primary key
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO inventory(rowid, item_no, depot, qty) "
            "VALUES (99, '01', 'east', 1)"
        )
    con.close()


def test_rerun_same_source_adds_no_audit_and_keeps_label(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = make_old_store(tmpdir / "store.db")
    assert invoke(src, dst).exit_code == 0
    assert invoke(src, dst).exit_code == 0
    con = sqlite3.connect(str(dst))
    assert con.execute("SELECT count(*) FROM qty_audit").fetchone() == (1,)
    assert con.execute("SELECT inv_rowid FROM labels").fetchall() == [(11,)]
    assert con.execute(
        "SELECT rowid, qty, note FROM inventory ORDER BY rowid"
    ).fetchall() == [(11, 7, "已盘"), (20, 20, None)]
    con.close()

    # Source quantity changes 7 -> 8: only one new audit row
    make_source(src, [("01", "east", 8)])
    assert invoke(src, dst).exit_code == 0
    con = sqlite3.connect(str(dst))
    assert con.execute(
        "SELECT inv_rowid, old_qty, new_qty FROM qty_audit"
    ).fetchall() == [(11, 6, 7), (11, 7, 8)]
    assert con.execute("SELECT qty FROM inventory WHERE rowid=11").fetchone() == (8,)
    assert con.execute("SELECT note FROM inventory WHERE rowid=11").fetchone() == (
        "已盘",
    )
    con.close()


def test_conflict_reports_key_and_rowids_and_leaves_file_untouched(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = make_old_store(tmpdir / "store.db", labeled=(10, 11))
    result = invoke(src, dst)
    assert result.exit_code != 0
    message = result.output
    assert "depot='east'" in message
    assert "item_no='01'" in message
    assert "10" in message and "11" in message

    con = sqlite3.connect(str(dst))
    # Old table, original quantities, labels and audit all remain as they were
    assert con.execute(
        "SELECT rowid, item_no, depot, qty, note FROM inventory ORDER BY rowid"
    ).fetchall() == [
        (10, "01", "east", 5, None),
        (11, "01", "east", 6, "已盘"),
        (20, "01", "west", 20, None),
    ]
    assert "PRIMARY KEY" not in con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory'"
    ).fetchone()[0].upper()
    assert con.execute(
        "SELECT inv_rowid FROM labels ORDER BY inv_rowid"
    ).fetchall() == [(10,), (11,)]
    assert con.execute("SELECT count(*) FROM qty_audit").fetchone() == (0,)
    con.close()

    # After the shop removes the rowid 10 label, the same command succeeds
    con = sqlite3.connect(str(dst))
    con.execute("DELETE FROM labels WHERE inv_rowid=10")
    con.commit()
    con.close()
    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    con = sqlite3.connect(str(dst))
    assert con.execute(
        "SELECT rowid, item_no, depot, qty, note FROM inventory ORDER BY rowid"
    ).fetchall() == [
        (11, "01", "east", 7, "已盘"),
        (20, "01", "west", 20, None),
    ]
    assert con.execute(
        "SELECT inv_rowid, old_qty, new_qty FROM qty_audit"
    ).fetchall() == [(11, 6, 7)]
    con.close()


def test_local_only_rows_and_smaller_rowid_rules(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = tmpdir / "store.db"
    con = sqlite3.connect(str(dst))
    con.execute(
        "CREATE TABLE inventory(item_no TEXT, depot TEXT, qty INTEGER, note TEXT)"
    )
    # Same key, two rows, neither labelled nor noted: keep smaller rowid
    con.execute(
        "INSERT INTO inventory(rowid,item_no,depot,qty) VALUES "
        "(10,'01','east',5),(11,'01','east',6),"
        # Local-only row with a note: stays, source knows nothing about west
        "(20,'01','west',20)"
    )
    con.execute("UPDATE inventory SET note='班终已核' WHERE rowid=20")
    con.execute("CREATE TABLE labels(id INTEGER PRIMARY KEY, inv_rowid INTEGER)")
    con.commit()
    con.close()

    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    con = sqlite3.connect(str(dst))
    assert con.execute(
        "SELECT rowid, item_no, depot, qty, note FROM inventory ORDER BY rowid"
    ).fetchall() == [
        (10, "01", "east", 7, None),
        (20, "01", "west", 20, "班终已核"),
    ]
    con.close()


def test_note_only_row_wins_over_plain_duplicate(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = tmpdir / "store.db"
    con = sqlite3.connect(str(dst))
    con.execute(
        "CREATE TABLE inventory(item_no TEXT, depot TEXT, qty INTEGER, note TEXT)"
    )
    con.execute(
        "INSERT INTO inventory(rowid,item_no,depot,qty,note) VALUES "
        "(10,'01','east',5,NULL),(11,'01','east',6,'值班备注')"
    )
    con.execute("CREATE TABLE labels(id INTEGER PRIMARY KEY, inv_rowid INTEGER)")
    con.commit()
    con.close()

    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    con = sqlite3.connect(str(dst))
    # rowid 11 carries the note, so it is the one kept
    assert con.execute(
        "SELECT rowid, qty, note FROM inventory"
    ).fetchall() == [(11, 7, "值班备注")]
    con.close()


def test_concurrent_local_commit_during_export_is_visible(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = make_old_store(tmpdir / "store.db", labeled=())
    reader = sqlite3.connect(str(dst))
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM inventory").fetchall()

    env = dict(os.environ, PYTHONPATH=str(ROOT))
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "db_to_sqlite.cli",
            "sqlite:///" + str(src),
            str(dst),
            "--table",
            "inventory",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Commit the local label/notes while the export process is still starting
    # up and reading the source.
    time.sleep(0.2)
    writer = sqlite3.connect(str(dst))
    writer.execute("INSERT INTO labels(inv_rowid) VALUES (11)")
    writer.execute("UPDATE inventory SET note=? WHERE rowid=11", ("已盘",))
    writer.execute("UPDATE inventory SET note=? WHERE rowid=20", ("班终已核",))
    writer.commit()
    writer.close()
    stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, stderr

    assert reader.execute("SELECT count(*) FROM inventory").fetchone() == (3,)
    reader.close()

    con = sqlite3.connect(str(dst))
    assert con.execute(
        "SELECT rowid, item_no, depot, qty, note FROM inventory ORDER BY rowid"
    ).fetchall() == [
        (11, "01", "east", 7, "已盘"),
        (20, "01", "west", 20, "班终已核"),
    ]
    assert con.execute(
        "SELECT inv_rowid, old_qty, new_qty FROM qty_audit"
    ).fetchall() == [(11, 6, 7)]
    con.close()


def test_source_without_primary_key_uses_original_replace_path(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)], pk=False)
    dst = tmpdir / "store.db"
    result = invoke(src, dst)
    assert result.exit_code == 0, result.output
    con = sqlite3.connect(str(dst))
    assert "PRIMARY KEY" not in con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory'"
    ).fetchone()[0].upper()
    assert con.execute("SELECT item_no, depot, qty FROM inventory").fetchall() == [
        ("01", "east", 7)
    ]
    con.close()


def test_rerun_merges_in_place_without_rebuilding_table(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = make_old_store(tmpdir / "store.db")
    assert invoke(src, dst).exit_code == 0

    con = sqlite3.connect(str(dst))
    trigger_sql_before = con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory_qty_au'"
    ).fetchone()[0]
    view_sql_before = con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory_view'"
    ).fetchone()[0]
    con.close()

    # A second run with a changed quantity must update in place: no rebuild
    # leftovers, trigger/view definitions unchanged, single extra audit row.
    make_source(src, [("01", "east", 8)])
    assert invoke(src, dst).exit_code == 0
    con = sqlite3.connect(str(dst))
    leftovers = con.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE '_old_%'"
    ).fetchall()
    assert leftovers == []
    assert con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory_qty_au'"
    ).fetchone()[0] == trigger_sql_before
    assert con.execute(
        "SELECT sql FROM sqlite_master WHERE name='inventory_view'"
    ).fetchone()[0] == view_sql_before
    assert con.execute(
        "SELECT inv_rowid, old_qty, new_qty FROM qty_audit"
    ).fetchall() == [(11, 6, 7), (11, 7, 8)]
    # rowid 11 is still the same physical row
    assert con.execute(
        "SELECT rowid, qty, note FROM inventory"
    ).fetchall() == [(11, 8, "已盘"), (20, 20, None)]
    con.close()


def test_in_place_merge_handles_new_key_and_dropped_key(tmpdir):
    src = make_source(tmpdir / "source.db", [("01", "east", 7)])
    dst = make_old_store(tmpdir / "store.db")
    assert invoke(src, dst).exit_code == 0

    # Source adds a brand new key. The local-only west row (which the source
    # does not report) must stay, and the new north key is inserted.
    make_source(src, [("02", "north", 9), ("01", "east", 7)])
    assert invoke(src, dst).exit_code == 0
    con = sqlite3.connect(str(dst))
    rows = con.execute(
        "SELECT rowid, item_no, depot, qty, note FROM inventory ORDER BY rowid"
    ).fetchall()
    by_key = {(depot, item_no): (rowid, item_no, depot, qty, note)
              for rowid, item_no, depot, qty, note in rows}
    assert by_key[("east", "01")] == (11, "01", "east", 7, "已盘")
    # west is a local-only row the source no longer reports: retained as-is
    assert by_key[("west", "01")] == (20, "01", "west", 20, None)
    # north is a brand new source key
    north = by_key[("north", "02")]
    assert north[1:] == ("02", "north", 9, None)
    assert north[0] not in (11, 20)
    con.close()


def test_in_place_conflict_logic_matches_rebuild_path(tmpdir):
    # The PK prevents duplicate business keys in an already-fixed table, so
    # the two-local-rows conflict can only occur on old tables without the PK
    # (covered by test_conflict_reports_key_and_rowids...). Here we verify the
    # shared planner still flags it if duplicates are fed to it directly.
    from db_to_sqlite.cli import _build_merge_plan

    def has_local(row):
        return row["labeled"] or bool(row.get("note"))

    groups = {
        ("east", "01"): [
            {"__preserved_rowid__": 10, "labeled": True, "note": None},
            {"__preserved_rowid__": 11, "labeled": True, "note": "x"},
        ]
    }
    plan, conflicts = _build_merge_plan(
        groups, ("depot", "item_no"), {("east", "01"): {}}, has_local
    )
    assert plan == []
    assert conflicts == [(("east", "01"), [10, 11])]
