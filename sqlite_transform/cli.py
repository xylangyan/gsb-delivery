import click
from dateutil import parser
import json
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
    "--only-changed",
    is_flag=True,
    help=(
        "With --multi, only name columns whose stored value would actually change. "
        "Comparison is SQLite affinity and storage-class aware, so a text value "
        "such as '04' stored into an INTEGER column as 4 is treated as unchanged "
        "and omitted from the UPDATE, which avoids firing UPDATE OF triggers for "
        "that column. All changed columns of a row are still written together in "
        "one UPDATE and the whole batch is one transaction. Only existing columns "
        "are supported."
    ),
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
    only_changed,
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
    if only_changed and not multi:
        raise click.ClickException(
            "--only-changed can only be used together with --multi"
        )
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
        _transform_multi(
            db_path,
            table,
            columns[0],
            fn,
            drop,
            silent,
            only_changed=only_changed,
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


def _transform_multi(db_path, table, column, fn, drop, silent, only_changed=False):
    db = sqlite_utils.Database(db_path)
    if only_changed:
        _transform_multi_delta(db, table, column, fn, drop, silent)
        return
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

    # Add any new columns
    columns_to_create = _suggest_column_types(new_column_types)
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


def _storage_signature(value):
    # (SQLite storage class, value) as returned by the sqlite3 driver.
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("integer", int(value))
    if isinstance(value, int):
        return ("integer", value)
    if isinstance(value, float):
        return ("real", value)
    if isinstance(value, str):
        return ("text", value)
    if isinstance(value, bytes):
        return ("blob", value)
    return (None, value)


def _probe_stored_signature(conn, declared_type, value, probe_tables):
    # Store the candidate through a TEMP probe column declared with the exact
    # target type name so SQLite applies the same affinity as the real UPDATE,
    # then read back the storage class and coerced value.
    probe_name = probe_tables.get(declared_type)
    if probe_name is None:
        probe_name = "_sqlite_transform_probe_{}".format(len(probe_tables))
        conn.execute(
            'CREATE TEMP TABLE "{}" ("v" {})'.format(probe_name, declared_type or "")
        )
        probe_tables[declared_type] = probe_name
    cursor = conn.execute(
        'INSERT INTO "{}" ("v") VALUES (?)'.format(probe_name), (value,)
    )
    stored_class, stored_value = conn.execute(
        'SELECT typeof("v"), "v" FROM "{}" WHERE rowid = ?'.format(probe_name),
        (cursor.lastrowid,),
    ).fetchone()
    return stored_class, stored_value


def _value_would_change(conn, declared_type, old_value, new_value, probe_tables):
    new_signature = _probe_stored_signature(
        conn, declared_type, new_value, probe_tables
    )
    old_signature = _storage_signature(old_value)
    if old_signature[0] is None:
        # A value type SQLite would never return; let the real UPDATE raise.
        return True
    return new_signature != old_signature


def _build_delta_update_sql(table, pks, row_pk, updates):
    if not isinstance(row_pk, tuple):
        row_pk = (row_pk,)
    set_sql = ", ".join("[{}] = ?".format(name) for name in updates)
    where_sql = " AND ".join("[{}] = ?".format(pk) for pk in pks)
    sql = "UPDATE [{}] SET {} WHERE {}".format(table, set_sql, where_sql)
    params = list(updates.values()) + list(row_pk)
    return sql, params


def _transform_multi_delta(db, table, source_column, fn, drop, silent):
    table_obj = db[table]
    pks = [column.name for column in table_obj.columns if column.is_pk]
    if not pks:
        pks = ["rowid"]
    declared_types = {column.name: (column.type or "") for column in table_obj.columns}

    select_names = []
    for name in pks + list(declared_types):
        if name not in select_names:
            select_names.append(name)
    select_sql = ", ".join("[{}]".format(name) for name in select_names)

    # row_pk -> {column name: new value}; only columns with a real storage change
    planned_updates = {}
    probe_tables = {}
    with tqdm.tqdm(
        total=table_obj.count, disable=silent, desc="1: Evaluating"
    ) as bar:
        # Snapshot every row's old values first; each transform runs once per row
        # against that snapshot and the diff is computed from the same old state.
        old_rows = list(table_obj.rows_where(select=select_sql))
        for row in old_rows:
            row_pk = tuple(row[pk] for pk in pks)
            if len(row_pk) == 1:
                row_pk = row_pk[0]
            values = fn(row[source_column])
            if values is not None and not isinstance(values, dict):
                raise click.ClickException(
                    "With --multi code must return a Python dictionary - returned {}".format(
                        repr(values)
                    )
                )
            if values:
                updates = {}
                for key, new_value in values.items():
                    if key not in declared_types:
                        raise click.ClickException(
                            "--only-changed only writes columns that already exist "
                            "on table [{}]; returned key {!r} is not an existing "
                            "column".format(table, key)
                        )
                    if _value_would_change(
                        db.conn,
                        declared_types[key],
                        row.get(key),
                        new_value,
                        probe_tables,
                    ):
                        updates[key] = new_value
                if updates:
                    planned_updates[row_pk] = updates
            bar.update(1)

    # Probe writes may have opened an implicit transaction; close it so the
    # update batch below owns a single transaction for the whole run.
    db.conn.commit()

    with tqdm.tqdm(
        total=len(planned_updates), disable=silent, desc="2: Updating"
    ) as bar:
        db.conn.execute("BEGIN")
        try:
            for row_pk, updates in planned_updates.items():
                # One UPDATE per row naming exactly the changed columns, so joint
                # CHECK constraints and row-level triggers see the final row state.
                sql, params = _build_delta_update_sql(table, pks, row_pk, updates)
                db.execute(sql, params)
                bar.update(1)
            if drop:
                table_obj.transform(drop=(source_column,))
            db.conn.commit()
        except Exception as exc:
            db.conn.rollback()
            if isinstance(exc, sqlite3.IntegrityError):
                raise click.ClickException(
                    "A constraint failed while applying the transformed rows; "
                    "the entire batch was rolled back: {}".format(exc)
                ) from exc
            raise
