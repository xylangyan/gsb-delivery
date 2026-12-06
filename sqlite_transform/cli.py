import click
from dateutil import parser
import json
import sqlite3
import sqlite_utils
import tqdm

from .batch import (
    BatchError,
    BatchPlan,
    ConflictError,
    Mapping,
    plan_transform,
    run_batch,
    suggest_column_types as _suggest_column_types,
)
from .identity import (
    IdentityUnavailable,
    TableNotFoundError,
    locate_and_update,
    quote_identifier,
    resolve_identity,
)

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
@common_options
def lambda_(
    db_path,
    table,
    columns,
    code,
    imports,
    dry_run,
    multi,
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
    if dry_run:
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
        try:
            _transform_multi(db_path, table, columns[0], fn, drop, silent)
        except (IdentityUnavailable, TableNotFoundError) as exc:
            raise click.ClickException(str(exc))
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


def _transform_multi(db_path, table, column, fn, drop, silent):
    db = sqlite_utils.Database(db_path)
    # Resolve the real row identity before reading anything.  A business
    # column named rowid/_rowid_/oid must never be mistaken for the rowid
    # alias; resolve_identity picks a non-shadowed alias or the declared key.
    identity = resolve_identity(db.conn, table)
    # First we execute the function against the original physical rows and
    # keep one plan entry per physical row, keyed by the resolved identity.
    row_writes = []
    new_column_types = {}
    with tqdm.tqdm(total=db[table].count, disable=silent, desc="1: Evaluating") as bar:
        id_fragment, id_aliases = identity.select_expressions()
        source_fragment = "{} AS {}".format(
            quote_identifier(column), quote_identifier("__gsb_source__")
        )
        select_sql = "SELECT {}, {} FROM {} ORDER BY {}".format(
            id_fragment,
            source_fragment,
            quote_identifier(table),
            identity.order_by_sql(),
        )
        for raw_row in db.conn.execute(select_sql).fetchall():
            key_values = tuple(raw_row[index] for index in range(len(id_aliases)))
            source_value = raw_row[len(id_aliases)]
            values = fn(source_value)
            if values is not None and not isinstance(values, dict):
                raise click.ClickException(
                    "With --multi code must return a Python dictionary - returned {}".format(
                        repr(values)
                    )
                )
            if values:
                for key, value in values.items():
                    new_column_types.setdefault(key, set()).add(type(value))
                row_writes.append((key_values, values))
            bar.update(1)

    # A newly created target column could occupy the chosen rowid alias name
    # and shadow it once the column exists.  Re-resolve with planned targets
    # reserved so the locator always stays a real row identity (or we refuse
    # before any schema/write change).
    if identity.is_rowid:
        identity = resolve_identity(
            db.conn, table, reserved_names=list(new_column_types.keys())
        )

    # Add any new columns
    columns_to_create = _suggest_column_types(new_column_types)
    for column_name, column_type in columns_to_create.items():
        if column_name not in db[table].columns_dict:
            db[table].add_column(column_name, column_type)

    # Run the updates, one located statement per physical row inside a single
    # transaction.  Every output value was computed from the entry snapshot,
    # so later columns or same-named target keys cannot move a write to
    # another row.
    with tqdm.tqdm(total=db[table].count, disable=silent, desc="2: Updating") as bar:
        with db.conn:
            for key_values, updates in row_writes:
                locate_and_update(db.conn, table, identity, key_values, updates)
                bar.update(1)
            if drop:
                db[table].transform(drop=(column,))


def _load_mappings(spec_path):
    with open(spec_path, "r", encoding="utf-8") as handle:
        spec = json.load(handle)
    raw_mappings = spec.get("mappings", spec if isinstance(spec, list) else [])
    mappings = []
    for item in raw_mappings:
        if "source" not in item or "target" not in item:
            raise click.ClickException(
                "Each mapping needs 'source' and 'target': {}".format(item)
            )
        mappings.append(
            Mapping(
                source=item["source"],
                target=item["target"],
                code=item.get("code"),
                output_type=item.get("output_type"),
                imports=tuple(item.get("imports", [])),
            )
        )
    return mappings


@cli.group(name="batch")
def batch_group():
    """Plan and confirm multi-column transformations with conflict checks."""


@batch_group.command(name="plan")
@click.argument(
    "db_path",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument("table", type=str)
@click.option(
    "--spec",
    "spec_path",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
    help="JSON file with a 'mappings' list of {source, target, code} objects",
)
@click.option(
    "--plan-file",
    "plan_file",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    default=None,
    help="Where to write the frozen plan JSON (default: <db>.plan.json)",
)
@click.option("--silent", "-s", is_flag=True, help="Hide progress output")
def batch_plan(db_path, table, spec_path, plan_file, silent):
    """Read the original rows, compute every output and freeze a plan."""
    mappings = _load_mappings(spec_path)
    try:
        plan = plan_transform(db_path, table, mappings)
    except (IdentityUnavailable, TableNotFoundError, BatchError) as exc:
        raise click.ClickException(str(exc))
    if plan_file is None:
        plan_file = "{}.{}.plan.json".format(db_path, table)
    saved_path = plan.save(plan_file)
    summary = {
        "status": "planned",
        "plan_id": plan.plan_id,
        "plan_file": saved_path,
        "db_path": plan.db_path,
        "table": plan.table,
        "identity": plan.identity.to_dict(),
        "rows_planned": len(plan.rows),
        "target_columns": plan.target_columns,
    }
    click.echo(json.dumps(summary, ensure_ascii=False, indent=2))
    if not silent:
        click.echo(
            "Plan written to {}; review it then run: sqlite-transform batch confirm {}".format(
                saved_path, saved_path
            ),
            err=True,
        )


@batch_group.command(name="confirm")
@click.argument(
    "plan_file",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
def batch_confirm(plan_file):
    """Re-check the frozen plan against the live table and commit it.

    If any planned row was externally changed or removed after planning the
    whole batch is rejected and the first conflict is reported as JSON.
    """
    try:
        plan = BatchPlan.load(plan_file)
    except (ValueError, OSError) as exc:
        raise click.ClickException("Cannot load plan {}: {}".format(plan_file, exc))
    try:
        receipt = plan.confirm()
    except ConflictError as exc:
        click.echo(exc.receipt.to_json())
        raise click.ClickException(exc.first_conflict["message"])
    except (IdentityUnavailable, TableNotFoundError, BatchError) as exc:
        raise click.ClickException(str(exc))
    click.echo(receipt.to_json())


@batch_group.command(name="run")
@click.argument(
    "db_path",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument("table", type=str)
@click.option(
    "--spec",
    "spec_path",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
    help="JSON file with a 'mappings' list of {source, target, code} objects",
)
def batch_run(db_path, table, spec_path):
    """Plan and immediately confirm a multi-column transformation."""
    mappings = _load_mappings(spec_path)
    try:
        receipt = run_batch(db_path, table, mappings)
    except ConflictError as exc:
        click.echo(exc.receipt.to_json())
        raise click.ClickException(exc.first_conflict["message"])
    except (IdentityUnavailable, TableNotFoundError, BatchError) as exc:
        raise click.ClickException(str(exc))
    click.echo(receipt.to_json())


if __name__ == "__main__":
    cli()
