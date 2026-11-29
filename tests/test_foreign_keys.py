import sqlite3

import pytest
import sqlite_utils


def create_source(path, label):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sites (
            region TEXT NOT NULL,
            site_no TEXT NOT NULL,
            label TEXT,
            PRIMARY KEY (region, site_no)
        );
        CREATE TABLE carriers (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            site_code TEXT NOT NULL,
            zone TEXT NOT NULL,
            carrier_id INTEGER,
            FOREIGN KEY (site_code, zone) REFERENCES sites(site_no, region),
            FOREIGN KEY (carrier_id) REFERENCES carriers(id)
        );
        """
    )
    conn.executemany(
        "INSERT INTO sites (region, site_no, label) VALUES (?, ?, ?)",
        [
            ("north", "01", "{} north 01".format(label)),
            ("south", "01", "{} south 01".format(label)),
            ("west", "02", "{} west 02".format(label)),
        ],
    )
    conn.execute("INSERT INTO carriers (id, name) VALUES (1, '{} carrier')".format(label))
    conn.execute(
        "INSERT INTO orders (id, site_code, zone, carrier_id) "
        "VALUES (1, '01', 'north', 1)"
    )
    conn.commit()
    conn.close()


def sqlite_connection(path):
    return "sqlite:///{}".format(path)


@pytest.fixture
def sources(tmpdir):
    a = tmpdir / "A.db"
    b = tmpdir / "B.db"
    create_source(a, "formal")
    create_source(b, "rehearsal")
    return str(a), str(b)


def site_foreign_keys(db):
    return [fk for fk in db["orders"].foreign_keys if fk.other_table == "sites"]


def carrier_foreign_keys(db):
    return [fk for fk in db["orders"].foreign_keys if fk.other_table == "carriers"]


def test_rehearsal_sites_are_not_used_for_formal_orders(
    sources, tmpdir, cli_runner
):
    a, b = sources
    db_path = str(tmpdir / "core.db")
    result = cli_runner([sqlite_connection(b), db_path, "--table", "sites"])
    assert result.exit_code == 0, result.output
    result = cli_runner(
        [
            sqlite_connection(a),
            db_path,
            "--table",
            "orders",
            "--table",
            "carriers",
        ]
    )
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(db_path)
    assert db["orders"].foreign_keys == carrier_foreign_keys(db)
    assert len(carrier_foreign_keys(db)) == 1
    assert all(row["label"].startswith("rehearsal") for row in db["sites"].rows)


def test_formal_sites_attach_to_existing_orders(sources, tmpdir, cli_runner):
    a, b = sources
    db_path = str(tmpdir / "core.db")
    cli_runner([sqlite_connection(b), db_path, "--table", "sites"])
    cli_runner(
        [
            sqlite_connection(a),
            db_path,
            "--table",
            "orders",
            "--table",
            "carriers",
        ]
    )
    db = sqlite_utils.Database(db_path)
    db["sites"].drop()
    result = cli_runner([sqlite_connection(a), db_path, "--table", "sites"])
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(db_path)
    site_fks = site_foreign_keys(db)
    assert len(site_fks) == 1
    assert site_fks[0].is_compound
    assert site_fks[0].columns == ("site_code", "zone")
    assert site_fks[0].other_columns == ("site_no", "region")
    assert len(carrier_foreign_keys(db)) == 1
    assert all(row["label"].startswith("formal") for row in db["sites"].rows)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO orders (id, site_code, zone, carrier_id) "
        "VALUES (2, '01', 'north', 1)"
    )
    conn.execute(
        "INSERT INTO orders (id, site_code, zone, carrier_id) "
        "VALUES (3, '01', 'south', 1)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO orders (id, site_code, zone, carrier_id) "
            "VALUES (4, '02', 'north', 1)"
        )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.rollback()
    conn.close()


def test_redacting_orders_drops_whole_site_foreign_key(
    sources, tmpdir, cli_runner
):
    a, _ = sources
    db_path = str(tmpdir / "core.db")
    cli_runner(
        [
            sqlite_connection(a),
            db_path,
            "--table",
            "sites",
            "--table",
            "orders",
            "--table",
            "carriers",
        ]
    )
    db = sqlite_utils.Database(db_path)
    assert len(site_foreign_keys(db)) == 1
    result = cli_runner(
        [
            sqlite_connection(a),
            db_path,
            "--table",
            "orders",
            "--redact",
            "orders",
            "site_code",
        ]
    )
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(db_path)
    assert site_foreign_keys(db) == []
    assert len(carrier_foreign_keys(db)) == 1
    assert [row["site_code"] for row in db["orders"].rows] == ["***"]
    assert list(db["sites"].rows)

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO orders (id, site_code, zone, carrier_id) "
        "VALUES (2, '***', 'south', 1)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO orders (id, site_code, zone, carrier_id) "
            "VALUES (3, '***', 'south', 999)"
        )
    conn.rollback()
    conn.close()

    result = cli_runner([sqlite_connection(a), db_path, "--table", "orders"])
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(db_path)
    assert len(site_foreign_keys(db)) == 1
    assert len(carrier_foreign_keys(db)) == 1
    rows = db.execute("PRAGMA foreign_key_list(orders)").fetchall()
    assert len([row for row in rows if row[2] == "sites"]) == 2


def test_redacting_site_number_keeps_site_relation_unavailable(
    sources, tmpdir, cli_runner
):
    a, _ = sources
    db_path = str(tmpdir / "masked_sites.db")
    result = cli_runner(
        [
            sqlite_connection(a),
            db_path,
            "--table",
            "sites",
            "--table",
            "orders",
            "--table",
            "carriers",
            "--redact",
            "sites",
            "site_no",
        ]
    )
    assert result.exit_code == 0, result.output
    db = sqlite_utils.Database(db_path)
    assert {row["site_no"] for row in db["sites"].rows} == {"***"}
    assert site_foreign_keys(db) == []
    assert len(carrier_foreign_keys(db)) == 1
