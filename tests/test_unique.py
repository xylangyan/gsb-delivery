import sqlite3

import pytest
import sqlite_utils


def make_source(path):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE waybills (
            id integer primary key,
            supplier text not null,
            tracking text,
            handoff text,
            CONSTRAINT waybill_tracking_unique
                UNIQUE (supplier, tracking COLLATE NOCASE),
            CONSTRAINT waybill_handoff_unique UNIQUE (supplier, handoff)
        );
        CREATE UNIQUE INDEX waybill_partial
            ON waybills (supplier, handoff) WHERE supplier = 'LOCAL';
        CREATE UNIQUE INDEX waybill_expression
            ON waybills (supplier, lower(tracking));
        INSERT INTO waybills (id, supplier, tracking, handoff) VALUES
            (1, 'ACME', 'AA', 'H1'),
            (2, 'ACME', 'BB', 'H2'),
            (3, 'ACME', NULL, 'H3'),
            (4, 'ACME', NULL, 'H4');
        """
    )
    conn.commit()
    conn.close()


def source_url(path):
    return "sqlite:///{}".format(path)


def indexes(db_path, table="waybills"):
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            row[0]: row[1]
            for row in conn.execute(
                "select name, sql from sqlite_master "
                "where type = 'index' and tbl_name = ?",
                (table,),
            )
        }
    finally:
        conn.close()


def test_unique_rules_are_not_copied_by_default(tmpdir, cli_runner):
    source = tmpdir / "source.db"
    target = tmpdir / "target.db"
    make_source(source)
    result = cli_runner([source_url(source), str(target), "--table", "waybills"])
    assert result.exit_code == 0, result.output
    assert indexes(target) == {}
    db = sqlite_utils.Database(str(target))
    assert [
        {"id": 1, "supplier": "ACME", "tracking": "AA", "handoff": "H1"},
        {"id": 2, "supplier": "ACME", "tracking": "BB", "handoff": "H2"},
        {"id": 3, "supplier": "ACME", "tracking": None, "handoff": "H3"},
        {"id": 4, "supplier": "ACME", "tracking": None, "handoff": "H4"},
    ] == list(db["waybills"].rows)


def test_ordinary_unique_rules_are_preserved(tmpdir, cli_runner):
    source = tmpdir / "source.db"
    target = tmpdir / "target.db"
    make_source(source)
    result = cli_runner(
        [source_url(source), str(target), "--table", "waybills", "--preserve-unique"]
    )
    assert result.exit_code == 0, result.output
    # Partial and expression indexes are explicitly reported as not migrated
    assert "partial index" in result.output
    assert "expression index" in result.output
    assert "not migrated" in result.output
    # The two ordinary rules are reported with the target index that enforces
    # them
    assert "idx_waybills_supplier_tracking" in result.output
    assert "idx_waybills_supplier_handoff" in result.output
    index_sql = indexes(target)
    assert index_sql["idx_waybills_supplier_tracking"].endswith(
        '("supplier", "tracking" COLLATE NOCASE)'
    )
    assert index_sql["idx_waybills_supplier_handoff"].endswith(
        '("supplier", "handoff")'
    )
    assert "waybill_partial" not in index_sql
    assert "waybill_expression" not in index_sql
    db = sqlite_utils.Database(str(target))
    assert 2 == len([row for row in db["waybills"].rows if row["tracking"] is None])
    conn = sqlite3.connect(str(target))
    try:
        # NOCASE comparison rejects a differently cased duplicate
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "insert into waybills values (5, 'ACME', 'aa', 'H5')"
            )
        # NULLs are still allowed more than once
        conn.rollback()
        conn.execute("insert into waybills values (5, 'ACME', NULL, 'H5')")
        conn.execute("insert into waybills values (6, 'ACME', NULL, 'H6')")
        conn.commit()
        # The other rule still rejects duplicate handoff values
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "insert into waybills values (7, 'ACME', 'CC', 'H1')"
            )
    finally:
        conn.close()


def test_redacted_duplicates_disable_only_that_rule(tmpdir, cli_runner):
    source = tmpdir / "source.db"
    target = tmpdir / "target.db"
    make_source(source)
    args = [
        source_url(source),
        str(target),
        "--table",
        "waybills",
        "--preserve-unique",
        "--redact",
        "waybills",
        "tracking",
    ]
    result = cli_runner(args)
    assert result.exit_code == 0, result.output
    assert "temporarily disabled" in result.output
    assert "ACME" in result.output and "***" in result.output
    db = sqlite_utils.Database(str(target))
    assert [
        {"id": 1, "supplier": "ACME", "tracking": "***", "handoff": "H1"},
        {"id": 2, "supplier": "ACME", "tracking": "***", "handoff": "H2"},
        {"id": 3, "supplier": "ACME", "tracking": "***", "handoff": "H3"},
        {"id": 4, "supplier": "ACME", "tracking": "***", "handoff": "H4"},
    ] == list(db["waybills"].rows)
    # Only the handoff rule survives, and it still rejects duplicates
    assert set(indexes(target)) == {"idx_waybills_supplier_handoff"}
    conn = sqlite3.connect(str(target))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("insert into waybills values (9, 'ACME', 'AA', 'H1')")
    finally:
        conn.close()
    # Rerunning the same command gives the same rows and the same rules
    result2 = cli_runner(args)
    assert result2.exit_code == 0, result2.output
    assert result2.output == result.output
    assert list(db["waybills"].rows) == list(db["waybills"].rows)
    assert set(indexes(target)) == {"idx_waybills_supplier_handoff"}


def test_local_partial_index_is_kept_and_source_rule_restored(tmpdir, cli_runner):
    source = tmpdir / "source.db"
    target = tmpdir / "target.db"
    make_source(source)
    result = cli_runner(
        [source_url(source), str(target), "--table", "waybills", "--preserve-unique"]
    )
    assert result.exit_code == 0, result.output
    first_index_sql = indexes(target)
    local_sql = (
        "CREATE UNIQUE INDEX idx_waybills_supplier_tracking "
        "ON waybills(supplier, tracking) WHERE supplier = 'LOCAL'"
    )
    conn = sqlite3.connect(str(target))
    conn.execute("drop index idx_waybills_supplier_tracking")
    conn.execute(local_sql)
    conn.commit()
    conn.close()
    # Swap the two handoff values in the source
    conn = sqlite3.connect(str(source))
    conn.execute("update waybills set handoff = 'TMP' where id = 1")
    conn.execute("update waybills set handoff = 'H1' where id = 2")
    conn.execute("update waybills set handoff = 'H2' where id = 1")
    conn.commit()
    conn.close()
    # Deliver again, without redaction, preserving source uniqueness
    result = cli_runner(
        [source_url(source), str(target), "--table", "waybills", "--preserve-unique"]
    )
    assert result.exit_code == 0, result.output
    assert "enforced by index idx_waybills_supplier_tracking_2" in result.output
    index_sql = indexes(target)
    # The local partial rule is byte-for-byte unchanged
    assert index_sql["idx_waybills_supplier_tracking"] == local_sql
    assert index_sql["idx_waybills_supplier_tracking_2"].endswith(
        '("supplier", "tracking" COLLATE NOCASE)'
    )
    db = sqlite_utils.Database(str(target))
    assert [
        {"id": 1, "supplier": "ACME", "tracking": "AA", "handoff": "H2"},
        {"id": 2, "supplier": "ACME", "tracking": "BB", "handoff": "H1"},
        {"id": 3, "supplier": "ACME", "tracking": None, "handoff": "H3"},
        {"id": 4, "supplier": "ACME", "tracking": None, "handoff": "H4"},
    ] == list(db["waybills"].rows)
    conn = sqlite3.connect(str(target))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("insert into waybills values (9, 'ACME', 'aa', 'H9')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("insert into waybills values (10, 'ACME', 'CC', 'H1')")
    finally:
        conn.close()
    # A further rerun is stable, including the suffixed index name
    result = cli_runner(
        [source_url(source), str(target), "--table", "waybills", "--preserve-unique"]
    )
    assert result.exit_code == 0, result.output
    assert "enforced by index idx_waybills_supplier_tracking_2" in result.output
    assert indexes(target) == index_sql


def test_preserve_unique_requires_sqlite_source(tmpdir, cli_runner):
    target = tmpdir / "target.db"
    result = cli_runner(
        [
            "postgresql://localhost/no_such_database",
            str(target),
            "--table",
            "waybills",
            "--preserve-unique",
        ]
    )
    assert result.exit_code != 0
    assert "only supported for SQLite" in result.output


def test_named_unique_index_keeps_its_name(tmpdir, cli_runner):
    source = tmpdir / "source.db"
    target = tmpdir / "target.db"
    conn = sqlite3.connect(str(source))
    conn.executescript(
        """
        CREATE TABLE suppliers (
            id integer primary key,
            name text,
            region text
        );
        CREATE UNIQUE INDEX supplier_name_region ON suppliers (name, region);
        INSERT INTO suppliers VALUES (1, 'Acme', 'EU');
        """
    )
    conn.commit()
    conn.close()
    result = cli_runner(
        [source_url(source), str(target), "--table", "suppliers", "--preserve-unique"]
    )
    assert result.exit_code == 0, result.output
    assert "enforced by index supplier_name_region" in result.output
    assert set(indexes(target, "suppliers")) == {"supplier_name_region"}


def test_empty_table_gets_unique_rule(tmpdir, cli_runner):
    source = tmpdir / "source.db"
    target = tmpdir / "target.db"
    conn = sqlite3.connect(str(source))
    conn.executescript(
        """
        CREATE TABLE codes (
            id integer primary key,
            code text unique
        );
        """
    )
    conn.commit()
    conn.close()
    result = cli_runner(
        [source_url(source), str(target), "--table", "codes", "--preserve-unique"]
    )
    assert result.exit_code == 0, result.output
    assert set(indexes(target, "codes")) == {"idx_codes_code"}
    conn = sqlite3.connect(str(target))
    try:
        conn.execute("insert into codes values (1, 'A')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("insert into codes values (2, 'A')")
    finally:
        conn.close()
