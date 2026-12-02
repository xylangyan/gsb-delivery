import json
import sqlite3

from click.testing import CliRunner

from sqlite_transform import cli
from sqlite_transform.cli import (
    _build_delta_update_sql,
    _value_would_change,
)


SCHEMA_SQL = """
CREATE TABLE stock (
    id INTEGER PRIMARY KEY,
    available INTEGER NOT NULL,
    held INTEGER NOT NULL,
    remark TEXT,
    note TEXT,
    misc,
    payload TEXT,
    CHECK (available + held = 10)
);
CREATE TABLE held_notice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goods_id INTEGER NOT NULL,
    available INTEGER NOT NULL,
    held INTEGER NOT NULL,
    run_tag TEXT
);
CREATE TRIGGER stock_held_notify AFTER UPDATE OF held ON stock
BEGIN
    INSERT INTO held_notice (goods_id, available, held, run_tag)
    VALUES (NEW.id, NEW.available, NEW.held, 'delta');
END;
"""

DELTA_CODE_ARGS = [
    "lambda",
    "{db_path}",
    "stock",
    "payload",
    "--multi",
    "--only-changed",
    "--silent",
    "--import",
    "json",
    "--code",
    "return json.loads(value)",
]

SCENARIO_ROWS = [
    {
        "id": 1,
        "available": 6,
        "held": 4,
        "remark": "remark-1-old",
        "note": None,
        "misc": None,
        "payload": json.dumps({"held": "04", "remark": "remark-1-new"}),
    },
    {
        "id": 2,
        "available": 6,
        "held": 4,
        "remark": "remark-2-old",
        "note": None,
        "misc": None,
        "payload": json.dumps({"available": 3, "held": 7}),
    },
    {
        "id": 3,
        "available": 6,
        "held": 4,
        "remark": None,
        "note": None,
        "misc": 1,
        "payload": json.dumps({"misc": 1.0}),
    },
    {
        "id": 4,
        "available": 6,
        "held": 4,
        "remark": "remark-4-old",
        "note": "note-4-keep",
        "misc": None,
        "payload": json.dumps({"remark": "remark-4-new"}),
    },
    {
        "id": 5,
        "available": 6,
        "held": 4,
        "remark": None,
        "note": "note-5-clear",
        "misc": None,
        "payload": json.dumps({"note": None}),
    },
]

ROLLBACK_ROWS = SCENARIO_ROWS + [
    {
        "id": 6,
        "available": 6,
        "held": 4,
        "remark": None,
        "note": None,
        "misc": None,
        "payload": json.dumps({"available": 9, "held": 9}),
    },
]


def _build_db(db, rows):
    db.conn.executescript(SCHEMA_SQL)
    db["stock"].insert_all(rows, pk="id")
    db.conn.commit()


def _reopen(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _invoke_delta(db_path, extra_args=None):
    args = [arg.format(db_path=db_path) for arg in DELTA_CODE_ARGS]
    if extra_args:
        args += extra_args
    return CliRunner().invoke(cli.cli, args)


def test_only_changed_writes_only_real_changes(fresh_db_and_path):
    db, db_path = fresh_db_and_path
    _build_db(db, SCENARIO_ROWS)

    result = _invoke_delta(db_path)
    assert result.exit_code == 0, result.output

    conn = _reopen(db_path)
    try:
        row1 = conn.execute(
            "SELECT available, held, typeof(held) AS held_type, remark "
            "FROM stock WHERE id = 1"
        ).fetchone()
        assert tuple(row1) == (6, 4, "integer", "remark-1-new")

        row2 = conn.execute(
            "SELECT available, held, typeof(held) AS held_type, remark "
            "FROM stock WHERE id = 2"
        ).fetchone()
        assert tuple(row2) == (3, 7, "integer", "remark-2-old")

        row3 = conn.execute(
            "SELECT misc, typeof(misc) AS misc_type FROM stock WHERE id = 3"
        ).fetchone()
        assert tuple(row3) == (1.0, "real")

        row4 = conn.execute(
            "SELECT remark, note FROM stock WHERE id = 4"
        ).fetchone()
        assert tuple(row4) == ("remark-4-new", "note-4-keep")

        row5 = conn.execute(
            "SELECT note, typeof(note) AS note_type FROM stock WHERE id = 5"
        ).fetchone()
        assert tuple(row5) == (None, "null")

        notices = conn.execute(
            "SELECT goods_id, available, held FROM held_notice ORDER BY id"
        ).fetchall()
        assert [tuple(n) for n in notices] == [(2, 3, 7)]
    finally:
        conn.close()


def test_legacy_multi_still_fires_notice_for_affinity_noop(fresh_db_and_path):
    # Negative control: without --only-changed the named-but-equal '04' held
    # column still drives the UPDATE OF trigger, reproducing the old behaviour.
    db, db_path = fresh_db_and_path
    _build_db(db, SCENARIO_ROWS)

    args = [
        "lambda",
        db_path,
        "stock",
        "payload",
        "--multi",
        "--silent",
        "--import",
        "json",
        "--code",
        "return json.loads(value)",
    ]
    result = CliRunner().invoke(cli.cli, args)
    assert result.exit_code == 0, result.output

    conn = _reopen(db_path)
    try:
        notices = conn.execute(
            "SELECT goods_id, available, held FROM held_notice ORDER BY id"
        ).fetchall()
        assert [tuple(n) for n in notices] == [(1, 6, 4), (2, 3, 7)]
    finally:
        conn.close()


def test_only_changed_constraint_failure_rolls_back_everything(fresh_db_and_path):
    db, db_path = fresh_db_and_path
    _build_db(db, ROLLBACK_ROWS)

    setup_conn = _reopen(db_path)
    before = setup_conn.execute(
        "SELECT id, available, held, typeof(held), remark, note, typeof(note), "
        "misc, typeof(misc) FROM stock ORDER BY id"
    ).fetchall()
    before = [tuple(r) for r in before]
    setup_conn.close()

    result = _invoke_delta(db_path)
    assert result.exit_code != 0
    assert "rolled back" in result.output or (
        result.exception is not None and "CHECK" in str(result.exception)
    )

    conn = _reopen(db_path)
    try:
        after = conn.execute(
            "SELECT id, available, held, typeof(held), remark, note, typeof(note), "
            "misc, typeof(misc) FROM stock ORDER BY id"
        ).fetchall()
        after = [tuple(r) for r in after]
        assert after == before
        assert conn.execute("SELECT COUNT(*) FROM held_notice").fetchone()[0] == 0
    finally:
        conn.close()


def test_only_changed_rejects_unknown_columns(fresh_db_and_path):
    db, db_path = fresh_db_and_path
    db["stock"].insert_all(
        [{"id": 1, "payload": "x"}],
        pk="id",
    )
    db.conn.commit()

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "stock",
            "payload",
            "--multi",
            "--only-changed",
            "--silent",
            "--code",
            "return {'ghost_column': 1}",
        ],
    )
    assert result.exit_code != 0
    assert "already exist" in result.output
    assert db["stock"].get(1)["payload"] == "x"


def test_only_changed_requires_multi(fresh_db_and_path):
    db, db_path = fresh_db_and_path
    db["stock"].insert_all([{"id": 1, "payload": "x"}], pk="id")
    db.conn.commit()

    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "stock",
            "payload",
            "--only-changed",
            "--code",
            "return value",
        ],
    )
    assert result.exit_code != 0
    assert "--only-changed can only be used together with --multi" in result.output


def test_delta_planner_is_affinity_and_storage_class_aware():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (held INTEGER, note TEXT, misc)")
    probes = {}

    # Text '04' lands as INTEGER 4 in an INTEGER-affinity column: unchanged.
    assert _value_would_change(conn, "INTEGER", 4, "04", probes) is False
    # Typeless column keeps REAL 1.0 distinct from INTEGER 1 storage.
    assert _value_would_change(conn, "", 1, 1.0, probes) is True
    # Equal text stays unchanged; clearing to NULL is a real change.
    assert _value_would_change(conn, "TEXT", "keep", "keep", probes) is False
    assert _value_would_change(conn, "TEXT", "keep", None, probes) is True
    # INTEGER affinity coerces integral REAL back to INTEGER.
    assert _value_would_change(conn, "INTEGER", 1, 1.0, probes) is False

    sql, params = _build_delta_update_sql("stock", ["id"], 1, {"remark": "new"})
    assert sql == "UPDATE [stock] SET [remark] = ? WHERE [id] = ?"
    assert params == ["new", 1]

    sql, params = _build_delta_update_sql(
        "stock", ["id"], 2, {"available": 3, "held": 7}
    )
    assert sql == (
        "UPDATE [stock] SET [available] = ?, [held] = ? WHERE [id] = ?"
    )
    assert params == [3, 7, 2]

    sql, params = _build_delta_update_sql(
        "stock", ["id", "tenant"], (7, "t1"), {"held": 9}
    )
    assert sql == (
        "UPDATE [stock] SET [held] = ? WHERE [id] = ? AND [tenant] = ?"
    )
    assert params == [9, 7, "t1"]
    conn.close()
