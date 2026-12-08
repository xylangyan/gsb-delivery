import sqlite3

from db_to_sqlite import generated


INV_DDL = """
CREATE TABLE inv (
    id INTEGER PRIMARY KEY,
    qty INT,
    "unit price" INT,
    total INT GENERATED ALWAYS AS (qty * "unit price") STORED,
    high INT GENERATED ALWAYS AS (total >= 40) VIRTUAL
)
"""


def test_referenced_columns_handles_quoted_names_and_literals():
    columns = ["qty", "unit price", "total", "gross", "net"]
    expression = (
        "CASE WHEN 'total' = 'x' THEN length(\"total\") "
        "ELSE qty * \"unit price\" END"
    )
    assert generated.referenced_columns(expression, columns) == [
        "total",
        "qty",
        "unit price",
    ]
    # 'total' inside a string literal is not a column reference
    assert generated.referenced_columns(
        "CASE WHEN 'gross' = 'gross' THEN qty + 1 ELSE 0 END", columns
    ) == ["qty"]


def test_dependency_closure_and_frozen_paths():
    schema = generated.TableSchema(
        "inv",
        [
            generated.Column("id", "INTEGER", pk=1),
            generated.Column("qty", "INT"),
            generated.Column("unit price", "INT"),
            generated.Column(
                "total",
                "INT",
                generated=True,
                storage="STORED",
                expression='qty * "unit price"',
            ),
            generated.Column(
                "high",
                "INT",
                generated=True,
                storage="VIRTUAL",
                expression="total >= 40",
            ),
        ],
    )
    graph = generated.dependency_graph(schema)
    included, frozen = generated.closure_paths(
        graph, ["id", "high"], {"total", "qty"}, schema.column_names
    )
    assert included == {"id", "high", "total", "qty"}
    assert frozen == [["high", "total", "unit price"]]
    assert generated.format_path(frozen[0]) == 'high -> total -> "unit price"'


def test_parse_create_table_preserves_storage_and_type():
    definitions, table_pk = generated.parse_create_table(INV_DDL)
    assert table_pk == []
    assert definitions["total"]["storage"] == "STORED"
    assert definitions["total"]["declared_type"] == "INT"
    assert definitions["high"]["storage"] == "VIRTUAL"
    assert definitions["total"]["expression"] == 'qty * "unit price"'
    assert definitions["unit price"]["declared_type"] == "INT"


def test_empty_table_still_gets_editable_generated_columns(tmpdir, cli_runner):
    source = str(tmpdir / "source.db")
    target = str(tmpdir / "target.db")
    db = sqlite3.connect(source)
    db.execute(INV_DDL)
    db.commit()
    db.close()
    result = cli_runner(
        [
            "sqlite:///" + source,
            target,
            "--table",
            "inv",
            "--select",
            "id,high",
            "--allow",
            "inv",
            "total",
            "--allow",
            "inv",
            "qty",
            "--allow",
            "inv",
            "unit price",
        ]
    )
    assert result.exit_code == 0, result.output
    copied = sqlite3.connect(target)
    assert copied.execute("select * from inv").fetchall() == []
    copied.execute('insert into inv (id, qty, "unit price") values (1, 3, 15)')
    assert copied.execute("select total, high from inv").fetchall() == [(45, 1)]
    copied.close()


def test_string_literal_does_not_create_phantom_dependency(tmpdir, cli_runner):
    source = str(tmpdir / "source.db")
    target = str(tmpdir / "target.db")
    db = sqlite3.connect(source)
    db.execute(
        """
        CREATE TABLE t (
            id INTEGER PRIMARY KEY,
            qty INT,
            label TEXT GENERATED ALWAYS AS ('qty' || ' total') STORED
        )
        """
    )
    db.execute("insert into t (id, qty) values (1, 2)")
    db.commit()
    db.close()
    result = cli_runner(
        [
            "sqlite:///" + source,
            target,
            "--table",
            "t",
            "--select",
            "id,label",
            "--allow",
            "t",
            "qty",
        ]
    )
    assert result.exit_code == 0, result.output
    copied = sqlite3.connect(target)
    assert copied.execute("select * from t").fetchall() == [(1, "qty total")]
    copied.close()
