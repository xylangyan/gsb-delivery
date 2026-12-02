import click
from dateutil import parser
import json
import math
import sqlite3
import sqlite_utils
import tqdm

sqlite3.enable_callback_tracebacks(True)


def common_options(fn):
    click.option("-s", "--silent", is_flag=True, help="Don't show a progress bar")(fn)
    click.option("--drop", is_flag=True, help="Drop original column afterwards")(fn)
    click.option(
        "--output-type",
        help="Column type to use for the output column",
        default="text",
        type=click.Choice(["integer", "float", "blob", "text"]),
    )(fn)
    click.option(
        "--output", help="Optional separate column to populate with the output"
    )(fn)
    return fn


@click.group()
@click.version_option()
def cli():
    "Tool for running transformations on columns in a SQLite database."


@cli.command()
@click.argument(
    "db_path",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument("table", type=str)
@click.argument("columns", type=str, nargs=-1, required=True)
@click.option(
    "--dayfirst",
    is_flag=True,
    help="Assume day comes first in ambiguous dates, e.g. 03/04/05",
)
@click.option(
    "--yearfirst",
    is_flag=True,
    help="Assume year comes first in ambiguous dates, e.g. 03/04/05",
)
@common_options
def parsedate(
    db_path, table, columns, dayfirst, yearfirst, output, output_type, drop, silent
):
    """
    Parse and convert columns to ISO dates
    """
    _transform(
        db_path,
        table,
        columns,
        lambda v: parser.parse(v, dayfirst=dayfirst, yearfirst=yearfirst)
        .date()
        .isoformat(),
        output,
        output_type,
        drop,
        silent,
    )


@cli.command()
@click.argument(
    "db_path",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument("table", type=str)
@click.argument("columns", type=str, nargs=-1, required=True)
@click.option(
    "--dayfirst",
    is_flag=True,
    help="Assume day comes first in ambiguous dates, e.g. 03/04/05",
)
@click.option(
    "--yearfirst",
    is_flag=True,
    help="Assume year comes first in ambiguous dates, e.g. 03/04/05",
)
@common_options
def parsedatetime(
    db_path, table, columns, dayfirst, yearfirst, output, output_type, drop, silent
):
    """
    Parse and convert columns to ISO timestamps
    """
    _transform(
        db_path,
        table,
        columns,
        lambda v: parser.parse(v, dayfirst=dayfirst, yearfirst=yearfirst).isoformat(),
        output,
        output_type,
        drop,
        silent,
    )


@cli.command()
@click.argument(
    "db_path",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument("table", type=str)
@click.argument("columns", type=str, nargs=-1, required=True)
@click.option("--delimiter", default=",", help="Delimiter to split on")
@click.option(
    "--type",
    type=click.Choice(("int", "float")),
    help="Type to use for values - int or float (defaults to string)",
)
@common_options
def jsonsplit(
    db_path, table, columns, delimiter, type, output, output_type, drop, silent
):
    """
    Convert columns into JSON arrays by splitting on a delimiter
    """
    value_convert = lambda s: s.strip()
    if type == "int":
        value_convert = lambda s: int(s.strip())
    elif type == "float":
        value_convert = lambda s: float(s.strip())

    def convert(value):
        return json.dumps([value_convert(s) for s in value.split(delimiter)])

    _transform(db_path, table, columns, convert, output, output_type, drop, silent)


@cli.command(name="lambda")
@click.argument(
    "db_path",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument("table", type=str)
@click.argument("columns", type=str, nargs=-1, required=True)
@click.option(
    "--code", type=str, required=True, help="Python code to transform 'value'"
)
@click.option(
    "--import", "imports", type=str, multiple=True, help="Python modules to import"
)
@click.option(
    "--dry-run", is_flag=True, help="Show results of running this against first 10 rows"
)
@click.option(
    "--multi", is_flag=True, help="Populate columns for keys in returned dictionary"
)
@click.option(
    "--types",
    "strict_types",
    multiple=True,
    metavar="COLUMN=TYPE",
    help="Declare an approved SQLite type (integer, real, text or blob) for a "
    "--multi output column. Every value written to that column - including "
    "values already stored there - is checked against the declared type "
    "before anything is written. Can be used multiple times.",
)
@common_options
def lambda_(
    db_path,
    table,
    columns,
    code,
    imports,
    dry_run,
    multi,
    strict_types,
    output,
    output_type,
    drop,
    silent,
):
    """
    Transform columns using Python code you supply. For example:

    \b
    $ sqlite-transform lambda my.db mytable mycolumn
        --code='"\\n".join(textwrap.wrap(value, 10))'
        --import=textwrap

    "value" is a variable with the column value to be transformed.
    """
    if output is not None and len(columns) > 1:
        raise click.ClickException("Cannot use --output with more than one column")
    if multi and len(columns) > 1:
        raise click.ClickException("Cannot use --multi with more than one column")
    strict_type_map = None
    if strict_types:
        if not multi:
            raise click.ClickException("--types can only be used with --multi")
        strict_type_map = {}
        for item in strict_types:
            if "=" not in item:
                raise click.ClickException(
                    "--types must be in the format COLUMN=TYPE, got {}".format(item)
                )
            name, _, declared = item.partition("=")
            declared = declared.strip().lower()
            if declared not in ("integer", "real", "text", "blob"):
                raise click.ClickException(
                    "--types type must be one of integer, real, text, blob - "
                    "got {}".format(declared)
                )
            strict_type_map[name.strip()] = declared
    # If single line and no 'return', add the return
    if "\n" not in code and not code.strip().startswith("return "):
        code = "return {}".format(code)
    # Compile the code into a function body called fn(value)
    new_code = ["def fn(value):"]
    for line in code.split("\n"):
        new_code.append("    {}".format(line))
    code_o = compile("\n".join(new_code), "<string>", "exec")
    locals = {}
    globals = {}
    for import_ in imports:
        globals[import_] = __import__(import_)
    exec(code_o, globals, locals)
    fn = locals["fn"]
    if dry_run and strict_type_map is None:
        # Pull first 20 values for first column and preview them
        db = sqlite3.connect(db_path)
        db.create_function("preview_transform", 1, lambda v: fn(v) if v else v)
        sql = """
            select
                [{column}] as value,
                preview_transform([{column}]) as preview
            from [{table}] limit 10
        """.format(
            column=columns[0], table=table
        )
        for row in db.execute(sql).fetchall():
            print(row[0])
            print(" --- becomes:")
            print(row[1])
            print()
    elif multi:
        _transform_multi(
            db_path,
            table,
            columns[0],
            fn,
            drop,
            silent,
            strict_types=strict_type_map,
            dry_run=dry_run,
        )
    else:
        _transform(db_path, table, columns, fn, output, output_type, drop, silent)


def _transform(db_path, table, columns, fn, output, output_type, drop, silent):
    db = sqlite_utils.Database(db_path)
    count_sql = "select count(*) from [{}]".format(table)
    todo_count = list(db.execute(count_sql).fetchall())[0][0] * len(columns)

    if drop and not output:
        raise click.ClickException("--drop can only be used with --output or --multi")

    if output is not None:
        if output not in db[table].columns_dict:
            db[table].add_column(output, output_type or "text")

    with tqdm.tqdm(total=todo_count, disable=silent) as bar:

        def transform_value(v):
            bar.update(1)
            if not v:
                return v
            return fn(v)

        db.register_function(transform_value)
        sql = "update [{table}] set {sets};".format(
            table=table,
            sets=", ".join(
                [
                    "[{output_column}] = transform_value([{column}])".format(
                        output_column=output or column, column=column
                    )
                    for column in columns
                ]
            ),
        )
        with db.conn:
            db.execute(sql)
            if drop:
                db[table].transform(drop=columns)


def _transform_multi(
    db_path, table, column, fn, drop, silent, strict_types=None, dry_run=False
):
    db = sqlite_utils.Database(db_path)
    # First we execute the function
    pk_to_values = {}
    new_column_types = {}
    pks = [column.name for column in db[table].columns if column.is_pk]
    if not pks:
        pks = ["rowid"]
    with tqdm.tqdm(total=db[table].count, disable=silent, desc="1: Evaluating") as bar:
        for row in db[table].rows_where(
            select=", ".join(
                "[{}]".format(column_name) for column_name in (pks + [column])
            )
        ):
            row_pk = tuple(row[pk] for pk in pks)
            if len(row_pk) == 1:
                row_pk = row_pk[0]
            values = fn(row[column])
            if values is not None and not isinstance(values, dict):
                raise click.ClickException(
                    "With --multi code must return a Python dictionary - returned {}".format(
                        repr(values)
                    )
                )
            if values:
                for key, value in values.items():
                    new_column_types.setdefault(key, set()).add(type(value))
                pk_to_values[row_pk] = values
            bar.update(1)

    if strict_types is not None:
        problems = _strict_type_check(db, table, pks, pk_to_values, strict_types)
        if problems:
            report = "\n".join("  {}".format(problem) for problem in problems)
            if dry_run:
                click.echo(
                    "Type check failed for {} problem(s):\n{}".format(
                        len(problems), report
                    )
                )
                return
            raise click.ClickException(
                "Type check failed for {} problem(s) - no changes made:\n{}".format(
                    len(problems), report
                )
            )
        if dry_run:
            click.echo(
                "Type check passed for all rows - no problems found (dry run, "
                "no changes made)"
            )
            return
        columns_to_create = {
            column_name: declared.upper()
            for column_name, declared in strict_types.items()
        }
    else:
        columns_to_create = _suggest_column_types(new_column_types)

    # Add any new columns
    for column_name, column_type in columns_to_create.items():
        if column_name not in db[table].columns_dict:
            db[table].add_column(column_name, column_type)

    # Run the updates
    with tqdm.tqdm(total=db[table].count, disable=silent, desc="2: Updating") as bar:
        with db.conn:
            for pk, updates in pk_to_values.items():
                db[table].update(pk, updates)
                bar.update(1)
            if drop:
                db[table].transform(drop=(column,))


def _describe_pk(pks, row_pk):
    if not isinstance(row_pk, tuple):
        row_pk = (row_pk,)
    return "row " + ", ".join(
        "{}={!r}".format(pk, value) for pk, value in zip(pks, row_pk)
    )


def _strict_value_problem(value, declared):
    # Returns None if value can be stored in a column of the declared
    # SQLite type without loss, otherwise a string describing the problem
    if value is None:
        return None
    if declared == "integer":
        if isinstance(value, bool):
            return None
        if not isinstance(value, int):
            return "value {!r} is not an integer".format(value)
        if not (-(2**63) <= value <= 2**63 - 1):
            return "value {} does not fit in a 64-bit integer".format(value)
        return None
    if declared == "real":
        if isinstance(value, bool):
            return None
        if not isinstance(value, (int, float)):
            return "value {!r} is not a number".format(value)
        as_float = float(value)
        if not math.isfinite(as_float):
            return "value {!r} is not a finite number".format(value)
        if isinstance(value, int) and int(as_float) != value:
            return "value {} cannot be stored exactly as REAL".format(value)
        return None
    if declared == "text":
        if not isinstance(value, str):
            return "value {!r} is not a string".format(value)
        return None
    if declared == "blob":
        if not isinstance(value, bytes):
            return "value {!r} is not bytes".format(value)
        return None
    return None


def _strict_type_check(db, table, pks, pk_to_values, strict_types):
    problems = []
    # Check every value the code produced against the declared column type
    for row_pk, values in pk_to_values.items():
        pk_desc = _describe_pk(pks, row_pk)
        for key, value in values.items():
            if key not in strict_types:
                problems.append(
                    "{}: column [{}] has no declared type".format(pk_desc, key)
                )
                continue
            reason = _strict_value_problem(value, strict_types[key])
            if reason:
                problems.append("{}: column [{}] {}".format(pk_desc, key, reason))
    # Check values already stored in any destination columns that exist
    existing = [name for name in strict_types if name in db[table].columns_dict]
    if existing:
        select_columns = ["[{}]".format(pk) for pk in pks] + [
            "[{}]".format(name) for name in existing
        ]
        sql = "select {} from [{}]".format(", ".join(select_columns), table)
        for row in db.execute(sql):
            pk_values = row[: len(pks)]
            row_pk = pk_values[0] if len(pk_values) == 1 else tuple(pk_values)
            pk_desc = _describe_pk(pks, row_pk)
            for name, value in zip(existing, row[len(pks) :]):
                reason = _strict_value_problem(value, strict_types[name])
                if reason:
                    problems.append(
                        "{}: existing column [{}] {}".format(pk_desc, name, reason)
                    )
    return problems


def _suggest_column_types(all_column_types):
    column_types = {}
    for key, types in all_column_types.items():
        # Ignore null values if at least one other type present:
        if len(types) > 1:
            types.discard(None.__class__)
        if {None.__class__} == types:
            t = str
        elif len(types) == 1:
            t = list(types)[0]
            # But if it's a subclass of list / tuple / dict, use str
            # instead as we will be storing it as JSON in the table
            for superclass in (list, tuple, dict):
                if issubclass(t, superclass):
                    t = str
        elif {int, bool}.issuperset(types):
            t = int
        elif {int, float, bool}.issuperset(types):
            t = float
        elif {bytes, str}.issuperset(types):
            t = bytes
        else:
            t = str
        column_types[key] = t
    return column_types
