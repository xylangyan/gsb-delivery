from click.testing import CliRunner
from sqlite_transform import cli
import textwrap
import pytest


@pytest.mark.parametrize(
    "code",
    [
        "return value.replace('October', 'Spooktober')",
        # Return is optional:
        "value.replace('October', 'Spooktober')",
    ],
)
def test_lambda_single_line(test_db_and_path, code):
    db, db_path = test_db_and_path
    result = CliRunner().invoke(
        cli.cli, ["lambda", db_path, "example", "dt", "--code", code]
    )
    assert 0 == result.exit_code, result.output
    assert [
        {"id": 1, "dt": "5th Spooktober 2019 12:04"},
        {"id": 2, "dt": "6th Spooktober 2019 00:05:06"},
        {"id": 3, "dt": ""},
        {"id": 4, "dt": None},
    ] == list(db["example"].rows)


def test_lambda_multiple_lines(test_db_and_path):
    db, db_path = test_db_and_path
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "example",
            "dt",
            "--code",
            "v = value.replace('October', 'Spooktober')\nreturn v.upper()",
        ],
    )
    assert 0 == result.exit_code, result.output
    assert [
        {"id": 1, "dt": "5TH SPOOKTOBER 2019 12:04"},
        {"id": 2, "dt": "6TH SPOOKTOBER 2019 00:05:06"},
        {"id": 3, "dt": ""},
        {"id": 4, "dt": None},
    ] == list(db["example"].rows)


def test_lambda_import(test_db_and_path):
    db, db_path = test_db_and_path
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "example",
            "dt",
            "--code",
            "return re.sub('O..', 'OXX', value)",
            "--import",
            "re",
        ],
    )
    assert 0 == result.exit_code, result.output
    assert [
        {"id": 1, "dt": "5th OXXober 2019 12:04"},
        {"id": 2, "dt": "6th OXXober 2019 00:05:06"},
        {"id": 3, "dt": ""},
        {"id": 4, "dt": None},
    ] == list(db["example"].rows)


def test_lambda_dryrun(test_db_and_path):
    db, db_path = test_db_and_path
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "example",
            "dt",
            "--code",
            "return re.sub('O..', 'OXX', value)",
            "--import",
            "re",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0
    assert result.output.strip() == (
        "5th October 2019 12:04\n"
        " --- becomes:\n"
        "5th OXXober 2019 12:04\n"
        "\n"
        "6th October 2019 00:05:06\n"
        " --- becomes:\n"
        "6th OXXober 2019 00:05:06\n"
        "\n"
        "\n"
        " --- becomes:\n"
        "\n"
        "\n"
        "None\n"
        " --- becomes:\n"
        "None"
    )
    # But it should not have actually modified the table data
    assert list(db["example"].rows) == [
        {"id": 1, "dt": "5th October 2019 12:04"},
        {"id": 2, "dt": "6th October 2019 00:05:06"},
        {"id": 3, "dt": ""},
        {"id": 4, "dt": None},
    ]


@pytest.mark.parametrize("drop", (True, False))
def test_lambda_output_column(test_db_and_path, drop):
    db, db_path = test_db_and_path
    args = [
        "lambda",
        db_path,
        "example",
        "dt",
        "--code",
        "value.replace('October', 'Spooktober')",
        "--output",
        "newcol",
    ]
    if drop:
        args += ["--drop"]
    result = CliRunner().invoke(cli.cli, args)
    assert 0 == result.exit_code, result.output
    expected = [
        {
            "id": 1,
            "dt": "5th October 2019 12:04",
            "newcol": "5th Spooktober 2019 12:04",
        },
        {
            "id": 2,
            "dt": "6th October 2019 00:05:06",
            "newcol": "6th Spooktober 2019 00:05:06",
        },
        {"id": 3, "dt": "", "newcol": ""},
        {"id": 4, "dt": None, "newcol": None},
    ]
    if drop:
        for row in expected:
            del row["dt"]
    assert list(db["example"].rows) == expected


@pytest.mark.parametrize(
    "output_type,expected",
    (
        ("text", [(1, "1"), (2, "2"), (3, "3"), (4, "4")]),
        ("float", [(1, 1.0), (2, 2.0), (3, 3.0), (4, 4.0)]),
        ("integer", [(1, 1), (2, 2), (3, 3), (4, 4)]),
        (None, [(1, "1"), (2, "2"), (3, "3"), (4, "4")]),
    ),
)
def test_lambda_output_column_output_type(test_db_and_path, output_type, expected):
    db, db_path = test_db_and_path
    args = [
        "lambda",
        db_path,
        "example",
        "id",
        "--code",
        "value",
        "--output",
        "new_id",
    ]
    if output_type:
        args += ["--output-type", output_type]
    result = CliRunner().invoke(
        cli.cli,
        args,
    )
    assert 0 == result.exit_code, result.output
    assert expected == list(db.execute("select id, new_id from example"))


@pytest.mark.parametrize(
    "options,expected_error",
    [
        (
            [
                "dt",
                "id",
                "--code",
                "value.replace('October', 'Spooktober')",
                "--output",
                "newcol",
            ],
            "Cannot use --output with more than one column",
        ),
        (
            [
                "dt",
                "--code",
                "value.replace('October', 'Spooktober')",
                "--output",
                "newcol",
                "--output-type",
                "invalid",
            ],
            "Error: Invalid value for '--output-type'",
        ),
        (
            [
                "--code",
                "value.replace('October', 'Spooktober')",
            ],
            "Missing argument 'COLUMNS...'",
        ),
    ],
)
def test_lambda_output_error(test_db_and_path, options, expected_error):
    db_path = test_db_and_path[1]
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "example",
        ]
        + options,
    )
    assert result.exit_code != 0
    assert expected_error in result.output


@pytest.mark.parametrize("drop", (True, False))
def test_lambda_multi(fresh_db_and_path, drop):
    db, db_path = fresh_db_and_path
    db["creatures"].insert_all(
        [
            {"id": 1, "name": "Simon"},
            {"id": 2, "name": "Cleo"},
        ],
        pk="id",
    )
    args = [
        "lambda",
        db_path,
        "creatures",
        "name",
        "--multi",
        "--code",
        '{"upper": value.upper(), "lower": value.lower()}',
    ]
    if drop:
        args += ["--drop"]
    result = CliRunner().invoke(cli.cli, args)
    assert result.exit_code == 0, result.output
    expected = [
        {"id": 1, "name": "Simon", "upper": "SIMON", "lower": "simon"},
        {"id": 2, "name": "Cleo", "upper": "CLEO", "lower": "cleo"},
    ]
    if drop:
        for row in expected:
            del row["name"]
    assert list(db["creatures"].rows) == expected


def test_lambda_multi_complex_column_types(fresh_db_and_path):
    db, db_path = fresh_db_and_path
    db["rows"].insert_all(
        [
            {"id": 1},
            {"id": 2},
            {"id": 3},
            {"id": 4},
        ],
        pk="id",
    )
    code = textwrap.dedent(
        """
    if value == 1:
        return {"is_str": "", "is_float": 1.2, "is_int": None}
    elif value == 2:
        return {"is_float": 1, "is_int": 12}
    elif value == 3:
        return {"is_bytes": b"blah"}
    """
    )
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "rows",
            "id",
            "--multi",
            "--code",
            code,
        ],
    )
    assert result.exit_code == 0, result.output
    assert list(db["rows"].rows) == [
        {"id": 1, "is_str": "", "is_float": 1.2, "is_int": None, "is_bytes": None},
        {"id": 2, "is_str": None, "is_float": 1.0, "is_int": 12, "is_bytes": None},
        {
            "id": 3,
            "is_str": None,
            "is_float": None,
            "is_int": None,
            "is_bytes": b"blah",
        },
        {"id": 4, "is_str": None, "is_float": None, "is_int": None, "is_bytes": None},
    ]
    assert db["rows"].schema == (
        "CREATE TABLE [rows] (\n"
        "   [id] INTEGER PRIMARY KEY\n"
        ", [is_str] TEXT, [is_float] FLOAT, [is_int] INTEGER, [is_bytes] BLOB)"
    )


def _markers_db(fresh_db_and_path, rows):
    db, db_path = fresh_db_and_path
    db["markers"].insert_all(rows, pk="id")
    return db, db_path


STRICT_CODE = (
    "import json\n"
    "return json.loads(value)"
)


def test_lambda_multi_types_requires_multi(fresh_db_and_path):
    db, db_path = _markers_db(fresh_db_and_path, [{"id": 1, "marker": "{}"}])
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--code",
            "return {}",
            "--types",
            "reading=real",
        ],
    )
    assert result.exit_code != 0
    assert "--types can only be used with --multi" in result.output


@pytest.mark.parametrize("dry_run", (True, False))
def test_lambda_multi_types_real_precision(fresh_db_and_path, dry_run):
    # 9007199254740993 is 2**53 + 1 and cannot be stored exactly as REAL
    db, db_path = _markers_db(
        fresh_db_and_path,
        [
            {"id": 1, "marker": '{"reading": 9007199254740993}'},
            {"id": 2, "marker": '{"reading": 1.25}'},
        ],
    )
    args = [
        "lambda",
        db_path,
        "markers",
        "marker",
        "--multi",
        "--code",
        STRICT_CODE,
        "--types",
        "reading=real",
    ]
    if dry_run:
        args.append("--dry-run")
    result = CliRunner().invoke(cli.cli, args)
    assert result.exit_code == 0 if dry_run else result.exit_code != 0
    # The exact row and reason are reported
    assert "id=1" in result.output
    assert "reading" in result.output
    assert "9007199254740993 cannot be stored exactly as REAL" in result.output
    # The row that is fine is not reported
    assert "id=2" not in result.output
    # The column was not created and the original JSON is untouched
    assert "reading" not in db["markers"].columns_dict
    assert list(db["markers"].rows) == [
        {"id": 1, "marker": '{"reading": 9007199254740993}'},
        {"id": 2, "marker": '{"reading": 1.25}'},
    ]


def test_lambda_multi_types_dry_run_and_apply_report_same_problems(fresh_db_and_path):
    rows = [
        {"id": 1, "marker": '{"reading": 9007199254740993}'},
        {"id": 2, "marker": '{"reading": 1.25}'},
    ]
    db, db_path = _markers_db(fresh_db_and_path, rows)
    base_args = [
        "lambda",
        db_path,
        "markers",
        "marker",
        "--multi",
        "--code",
        STRICT_CODE,
        "--types",
        "reading=real",
    ]
    dry_run_result = CliRunner().invoke(cli.cli, base_args + ["--dry-run"])
    apply_result = CliRunner().invoke(cli.cli, base_args)
    assert dry_run_result.exit_code == 0
    assert apply_result.exit_code != 0
    dry_run_problems = [
        line.strip() for line in dry_run_result.output.splitlines() if "id=" in line
    ]
    apply_problems = [
        line.strip() for line in apply_result.output.splitlines() if "id=" in line
    ]
    assert dry_run_problems == apply_problems != []
    assert list(db["markers"].rows) == rows


def test_lambda_multi_types_real_success(fresh_db_and_path):
    db, db_path = _markers_db(
        fresh_db_and_path,
        [
            {"id": 1, "marker": '{"reading": 9007199254740992}'},
            {"id": 2, "marker": '{"reading": 1.25}'},
        ],
    )
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--multi",
            "--code",
            STRICT_CODE,
            "--types",
            "reading=real",
        ],
    )
    assert result.exit_code == 0, result.output
    assert list(db["markers"].rows) == [
        {"id": 1, "marker": '{"reading": 9007199254740992}', "reading": 9007199254740992.0},
        {"id": 2, "marker": '{"reading": 1.25}', "reading": 1.25},
    ]
    assert db["markers"].columns_dict["reading"] == float


def test_lambda_multi_types_integer_zero_is_a_value(fresh_db_and_path):
    db, db_path = _markers_db(
        fresh_db_and_path,
        [
            {"id": 1, "marker": '{"count": 0}'},
            {"id": 2, "marker": '{"count": 5}'},
        ],
    )
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--multi",
            "--code",
            STRICT_CODE,
            "--types",
            "count=integer",
        ],
    )
    assert result.exit_code == 0, result.output
    assert list(db["markers"].rows) == [
        {"id": 1, "marker": '{"count": 0}', "count": 0},
        {"id": 2, "marker": '{"count": 5}', "count": 5},
    ]
    assert list(db.execute("select typeof(count) from markers where id = 1")) == [
        ("integer",)
    ]


def test_lambda_multi_types_existing_column_conflict(fresh_db_and_path):
    db, db_path = _markers_db(
        fresh_db_and_path,
        [
            {"id": 1, "marker": '{"code": 7}'},
            {"id": 2, "marker": '{"code": 8}'},
        ],
    )
    # Pre-existing destination column with a legacy text value in one row
    db["markers"].add_column("code", int)
    db.execute("update markers set code = ? where id = 1", ["pending"])
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--multi",
            "--code",
            STRICT_CODE,
            "--types",
            "code=integer",
        ],
    )
    assert result.exit_code != 0
    # The exact conflict position is reported
    assert "id=1" in result.output
    assert "code" in result.output
    assert "'pending' is not an integer" in result.output
    assert "id=2" not in result.output
    # The conflicting old value was not modified to make the check pass
    assert list(db["markers"].rows) == [
        {"id": 1, "marker": '{"code": 7}', "code": "pending"},
        {"id": 2, "marker": '{"code": 8}', "code": None},
    ]
    # Fix the conflict, then the same command applies cleanly and keeps
    # the original JSON column for review
    db.execute("update markers set code = ? where id = 1", [7])
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--multi",
            "--code",
            STRICT_CODE,
            "--types",
            "code=integer",
        ],
    )
    assert result.exit_code == 0, result.output
    assert list(db["markers"].rows) == [
        {"id": 1, "marker": '{"code": 7}', "code": 7},
        {"id": 2, "marker": '{"code": 8}', "code": 8},
    ]


def test_lambda_multi_types_undeclared_column(fresh_db_and_path):
    db, db_path = _markers_db(
        fresh_db_and_path,
        [{"id": 1, "marker": '{"reading": 1.25, "extra": 2}'}],
    )
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--multi",
            "--code",
            STRICT_CODE,
            "--types",
            "reading=real",
        ],
    )
    assert result.exit_code != 0
    assert "column [extra] has no declared type" in result.output
    assert "reading" not in db["markers"].columns_dict


def test_lambda_multi_types_dry_run_success_writes_nothing(fresh_db_and_path):
    db, db_path = _markers_db(
        fresh_db_and_path,
        [{"id": 1, "marker": '{"reading": 1.25}'}],
    )
    result = CliRunner().invoke(
        cli.cli,
        [
            "lambda",
            db_path,
            "markers",
            "marker",
            "--multi",
            "--code",
            STRICT_CODE,
            "--types",
            "reading=real",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Type check passed" in result.output
    assert "reading" not in db["markers"].columns_dict
