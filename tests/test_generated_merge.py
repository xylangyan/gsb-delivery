import sqlite3

from db_to_sqlite import cli, generated, merge


def _source(path, gross_expression, net_expression):
    db = sqlite3.connect(path)
    db.execute(
        """
        CREATE TABLE inventory (
            id INTEGER PRIMARY KEY,
            qty INT,
            gross TEXT GENERATED ALWAYS AS ({}) STORED,
            net INT GENERATED ALWAYS AS ({}) VIRTUAL
        )
        """.format(gross_expression, net_expression)
    )
    db.execute("INSERT INTO inventory (id, qty) VALUES (1, 2)")
    db.commit()
    db.close()


def _args(path_a, path_b, target):
    return [
        "merge",
        target,
        "--source",
        "A={}:inventory::id,qty,gross,net".format(path_a),
        "--source",
        "B={}:inventory::id,qty,gross,net".format(path_b),
        "--allow",
        "A",
        "id,qty,gross,net",
        "--allow",
        "B",
        "id,qty,gross,net",
    ]


def test_merge_preserves_each_source_and_reopens(tmpdir, cli_runner):
    path_a = str(tmpdir / "a.db")
    path_b = str(tmpdir / "b.db")
    target = str(tmpdir / "merged.db")
    _source(
        path_a,
        "qty+1",
        "CASE WHEN typeof(gross) = 'text' THEN length(gross) ELSE -1 END",
    )
    _source(path_b, "net-1", "qty*3")
    result = cli_runner(_args(path_a, path_b, target))
    assert result.exit_code == 0, result.output

    db = sqlite3.connect(target)
    # Reopen and read the real schema, not a cached definition.
    xinfo = db.execute("PRAGMA table_xinfo(merged)").fetchall()
    by_name = {row[1]: row for row in xinfo}
    assert by_name["gross"][2] == "TEXT"
    assert by_name["gross"][6] == 3  # STORED
    assert by_name["net"][2] == "INT"
    assert by_name["net"][6] == 2  # VIRTUAL
    assert db.execute(
        "SELECT source, id, typeof(gross), gross, typeof(net), net "
        "FROM merged ORDER BY source"
    ).fetchall() == [
        ("A", 1, "text", "3", "integer", 1),
        ("B", 1, "text", "5", "integer", 6),
    ]
    db.execute("UPDATE merged SET qty = 9")
    db.commit()
    assert db.execute(
        "SELECT source, id, typeof(gross), gross, typeof(net), net "
        "FROM merged ORDER BY source"
    ).fetchall() == [
        ("A", 1, "text", "10", "integer", 2),
        ("B", 1, "text", "26", "integer", 27),
    ]
    # No helper table, view or trigger is used for the merge.
    assert db.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table','view','trigger')"
    ).fetchall() == [("table", "merged")]
    db.close()


def test_merge_refuses_unapproved_frozen_dependency(tmpdir, cli_runner):
    path_a = str(tmpdir / "a.db")
    path_b = str(tmpdir / "b.db")
    target = str(tmpdir / "merged.db")
    _source(
        path_a,
        "qty+1",
        "CASE WHEN typeof(gross) = 'text' THEN length(gross) ELSE -1 END",
    )
    _source(path_b, "net-1", "qty*3")
    result = cli_runner(
        [
            "merge",
            target,
            "--source",
            "A={}:inventory::id,gross,net".format(path_a),
            "--source",
            "B={}:inventory::id,gross,net".format(path_b),
            "--allow",
            "A",
            "id,gross,net",
            "--allow",
            "B",
            "id,gross,net",
        ]
    )
    assert result.exit_code != 0
    assert "qty" in result.output
    assert "gross -> qty" in result.output or "net -> qty" in result.output


def test_merge_rejects_mismatched_storage_class(tmpdir, cli_runner):
    path_a = str(tmpdir / "a.db")
    path_b = str(tmpdir / "b.db")
    target = str(tmpdir / "merged.db")
    db = sqlite3.connect(path_a)
    db.execute(
        "CREATE TABLE inventory (id INTEGER PRIMARY KEY, qty INT, "
        "gross TEXT GENERATED ALWAYS AS (qty+1) STORED)"
    )
    db.execute("INSERT INTO inventory (id, qty) VALUES (1, 2)")
    db.commit()
    db.close()
    db = sqlite3.connect(path_b)
    db.execute(
        "CREATE TABLE inventory (id INTEGER PRIMARY KEY, qty INT, "
        "gross TEXT GENERATED ALWAYS AS (qty+1) VIRTUAL)"
    )
    db.execute("INSERT INTO inventory (id, qty) VALUES (1, 2)")
    db.commit()
    db.close()
    result = cli_runner(
        [
            "merge",
            target,
            "--source",
            "A={}:inventory::id,qty,gross".format(path_a),
            "--source",
            "B={}:inventory::id,qty,gross".format(path_b),
            "--allow",
            "A",
            "id,qty,gross",
            "--allow",
            "B",
            "id,qty,gross",
        ]
    )
    assert result.exit_code != 0
    assert "storage" in result.output.lower()


def test_merge_schema_uses_case_per_source_and_no_cycles():
    schema_a = generated.TableSchema(
        "inventory",
        [
            generated.Column("id", "INTEGER", pk=1),
            generated.Column("qty", "INT"),
            generated.Column(
                "gross", "TEXT", generated=True, storage="STORED",
                expression="qty+1",
            ),
            generated.Column(
                "net", "INT", generated=True, storage="VIRTUAL",
                expression="CASE WHEN typeof(gross) = 'text' "
                "THEN length(gross) ELSE -1 END",
            ),
        ],
    )
    schema_b = generated.TableSchema(
        "inventory",
        [
            generated.Column("id", "INTEGER", pk=1),
            generated.Column("qty", "INT"),
            generated.Column(
                "gross", "TEXT", generated=True, storage="STORED",
                expression="net-1",
            ),
            generated.Column(
                "net", "INT", generated=True, storage="VIRTUAL",
                expression="qty*3",
            ),
        ],
    )
    prepared = [
        merge.PreparedSource(
            merge.MergeSource("A", "a.db", "inventory", ["id", "qty", "gross", "net"], ["id", "qty", "gross", "net"]),
            schema_a,
            {"id", "qty", "gross", "net"},
            {"id", "qty", "gross", "net"},
        ),
        merge.PreparedSource(
            merge.MergeSource("B", "b.db", "inventory", ["id", "qty", "gross", "net"], ["id", "qty", "gross", "net"]),
            schema_b,
            {"id", "qty", "gross", "net"},
            {"id", "qty", "gross", "net"},
        ),
    ]
    built = merge.build_merge(prepared)
    assert built["public_expressions"]["gross"].startswith('CASE "source" WHEN')
    graph = {
        name: generated.referenced_columns(expression, built["all_columns"] + [name])
        for name, expression in built["public_expressions"].items()
    }
    assert graph["gross"] == [] or "net" not in graph["gross"]
