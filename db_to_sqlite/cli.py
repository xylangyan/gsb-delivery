import itertools
import sqlite3

import click
from click_default_group import DefaultGroup
from sqlalchemy import create_engine, inspect, text
from sqlite_utils import Database

from . import generated, merge as merge_module


def _quote_sqlite(identifier):
    return '"{}"'.format(identifier.replace('"', '""'))


def _parse_column_values(values):
    columns = []
    for value in values:
        for part in value.split(","):
            name = part.strip()
            if name:
                if len(name) >= 2 and name[0] == name[-1] == '"':
                    name = name[1:-1].replace('""', '"')
                elif len(name) >= 2 and name[0] == name[-1] == "`":
                    name = name[1:-1].replace("``", "`")
                elif len(name) >= 2 and name[0] == "[" and name[-1] == "]":
                    name = name[1:-1]
                columns.append(name)
    return columns


def _parse_selection(values, tables):
    """Parse repeated --select options into {table: [columns]}.

    Accepted forms are ``col1,col2`` when exporting one table, or
    ``table:col1,col2`` / ``table col1,col2`` when exporting several.
    """
    valid_tables = set(tables)
    selected = {table: [] for table in tables}
    bare = []
    for value in values:
        value = value.strip()
        if not value:
            continue
        table = None
        columns_part = value
        if ":" in value:
            candidate, rest = value.split(":", 1)
            if candidate in valid_tables:
                table = candidate
                columns_part = rest
        elif len(tables) > 1 and value.split(None, 1)[0] in valid_tables:
            candidate, rest = value.split(None, 1)
            table = candidate
            columns_part = rest
        names = _parse_column_values([columns_part])
        if table is None:
            bare.extend(names)
        else:
            selected[table].extend(names)
    if bare:
        if len(tables) != 1:
            raise click.ClickException(
                "Use --select TABLE:COL when selecting columns from multiple tables"
            )
        selected[tables[0]].extend(bare)
    return selected


def _parse_allow(values):
    approved = {}
    for table_name, column_name in values:
        for name in _parse_column_values([column_name]):
            approved.setdefault(table_name, set()).add(name)
    return approved


def _legacy_export(
    connection,
    path,
    all,
    table,
    skip,
    redact,
    sql,
    output,
    pk,
    index_fks,
    progress,
    postgres_schema,
):
    if not all and not table and not sql:
        raise click.ClickException("--all OR --table OR --sql required")
    if skip and not all:
        raise click.ClickException("--skip can only be used with --all")
    redact_columns = {}
    for table_name, column_name in redact:
        redact_columns.setdefault(table_name, set()).add(column_name)
    db = Database(path)
    if postgres_schema:
        conn_args = {"options": "-csearch_path={}".format(postgres_schema)}
    else:
        conn_args = {}
    if connection.startswith("postgres://"):
        connection = connection.replace("postgres://", "postgresql://")
    db_conn = create_engine(connection, connect_args=conn_args).connect()
    inspector = inspect(db_conn)
    # Figure out which tables we are copying, if any
    tables = table
    if all:
        tables = inspector.get_table_names()
    if tables:
        foreign_keys_to_add = []
        for i, table in enumerate(tables):
            if progress:
                click.echo("{}/{}: {}".format(i + 1, len(tables), table), err=True)
            if table in skip:
                if progress:
                    click.echo("  ... skipping", err=True)
                continue
            pks = inspector.get_pk_constraint(table)["constrained_columns"]
            if len(pks) == 1:
                pks = pks[0]
            fks = inspector.get_foreign_keys(table)
            foreign_keys_to_add.extend(
                [
                    (
                        # table, column, other_table, other_column
                        table,
                        fk["constrained_columns"][0],
                        fk["referred_table"],
                        fk["referred_columns"][0],
                    )
                    for fk in fks
                ]
            )
            count = None
            table_quoted = db_conn.dialect.identifier_preparer.quote_identifier(table)
            if progress:
                count = db_conn.execute(
                    text("select count(*) from {}".format(table_quoted))
                ).fetchone()[0]
            results = db_conn.execute(text("select * from {}".format(table_quoted)))
            redact_these = redact_columns.get(table) or set()
            rows = (redacted_dict(r, redact_these) for r in results)
            # Make sure generator is not empty
            try:
                first = next(rows)
            except StopIteration:
                # This is an empty table - create an empty copy
                if not db[table].exists():
                    create_columns = {}
                    for column in inspector.get_columns(table):
                        try:
                            column_type = column["type"].python_type
                        except NotImplementedError:
                            column_type = str
                        create_columns[column["name"]] = column_type
                    db[table].create(create_columns)
            else:
                rows = itertools.chain([first], rows)
                if progress:
                    with click.progressbar(rows, length=count) as bar:
                        db[table].insert_all(bar, pk=pks, replace=True)
                else:
                    db[table].insert_all(rows, pk=pks, replace=True)
        foreign_keys_to_add_final = []
        for table, column, other_table, other_column in foreign_keys_to_add:
            # Make sure both tables exist and are not skipped - they may not
            # exist if they were empty and hence .insert_all() didn't have a
            # reason to create them.
            if (
                db[table].exists()
                and table not in skip
                and db[other_table].exists()
                and other_table not in skip
                # Also skip if this column is redacted
                and ((table, column) not in redact)
            ):
                foreign_keys_to_add_final.append(
                    (table, column, other_table, other_column)
                )
        if foreign_keys_to_add_final:
            # Add using .add_foreign_keys() to avoid running multiple VACUUMs
            if progress:
                click.echo(
                    "\nAdding {} foreign key{}\n{}".format(
                        len(foreign_keys_to_add_final),
                        "s" if len(foreign_keys_to_add_final) != 1 else "",
                        "\n".join(
                            "  {}.{} => {}.{}".format(*fk)
                            for fk in foreign_keys_to_add_final
                        ),
                    ),
                    err=True,
                )
            db.add_foreign_keys(foreign_keys_to_add_final)
    if sql:
        if not output:
            raise click.ClickException("--sql must be accompanied by --output")
        results = db_conn.execute(text(sql))
        rows = (dict(r._mapping) for r in results)
        db[output].insert_all(rows, pk=pk)
    if index_fks:
        db.index_foreign_keys()


def _generated_export(sqlite_connection, sqlite_path, tables, select, allow):
    selected = _parse_selection(select, tables)
    approved = _parse_allow(allow)
    missing_tables = [
        table_name for table_name, columns in selected.items() if columns
    ]
    if not missing_tables:
        raise click.ClickException("--select is required when using --allow")

    source = generated._raw_sqlite_connection(sqlite_connection)
    schemas = {}
    for table_name in missing_tables:
        try:
            schemas[table_name] = generated.read_table_schema(source, table_name)
        except ValueError as ex:
            raise click.ClickException(str(ex))

    plans = {}
    errors = []
    for table_name, columns in selected.items():
        if not columns:
            continue
        schema = schemas[table_name]
        known = schema.column_map
        unknown = [name for name in columns if name not in known]
        if unknown:
            raise click.ClickException(
                "Table {} has no column{} {}".format(
                    table_name,
                    "" if len(unknown) == 1 else "s",
                    ", ".join(generated.display_name(name) for name in unknown),
                )
            )
        graph = generated.dependency_graph(schema)
        included, frozen = generated.closure_paths(
            graph, columns, approved.get(table_name, set()), schema.column_names
        )
        for path in frozen:
            errors.append(
                generated.format_path(path, prefix="Unapproved dependency")
            )
        plans[table_name] = (schema, columns, included)

    if errors:
        raise click.ClickException(
            "Refusing to export table{}; missing dependency approval:\n{}".format(
                "" if sum(1 for s, c, i in plans.values() if c) == 1 else "s",
                "\n".join(errors),
            )
        )

    # Build CREATE TABLE statements.  Only selected columns and their approved
    # dependencies are copied; generated columns keep their original storage
    # class and declared type.
    create_statements = {}
    for table_name, (schema, roots, included) in plans.items():
        desired = [column for column in schema.columns if column.name in included]
        create_statements[table_name] = generated.create_table_sql(
            table_name, desired
        )

    destination = Database(sqlite_path)
    destination_conn = sqlite3.connect(sqlite_path)
    for table_name, (schema, roots, included) in plans.items():
        if destination[table_name].exists():
            destination[table_name].drop()
        destination_conn.execute(create_statements[table_name])
        base_columns = [
            column.name for column in schema.columns
            if column.name in included and not column.generated
        ]
        if base_columns:
            select_sql = "SELECT {} FROM {}".format(
                ", ".join(_quote_sqlite(name) for name in base_columns),
                _quote_sqlite(table_name),
            )
            rows = source.execute(select_sql)
            generated.insert_rows(
                destination_conn, table_name, base_columns, rows
            )
        destination_conn.commit()
    destination_conn.close()
    return plans


@click.group(cls=DefaultGroup, default="export", default_if_no_args=True)
@click.version_option()
def cli():
    """
    Load data from any database into SQLite.

    PATH is a path to the SQLite file to create, e.c. /tmp/my_database.db

    CONNECTION is a SQLAlchemy connection string, for example:

        postgresql://localhost/my_database
        postgresql://username:passwd@localhost/my_database

        mysql://root@localhost/my_database
        mysql://username:passwd@localhost/my_database

    More: https://docs.sqlalchemy.org/en/13/core/engines.html#database-urls
    """


@cli.command()
@click.argument("connection")
@click.argument("path", type=click.Path(exists=False), required=True)
@click.option("--all", help="Detect and copy all tables", is_flag=True)
@click.option("--table", help="Specific tables to copy", multiple=True)
@click.option("--skip", help="When using --all skip these tables", multiple=True)
@click.option(
    "--redact",
    help="(table, column) pairs to redact with ***",
    nargs=2,
    type=str,
    multiple=True,
)
@click.option("--sql", help="Optional SQL query to run")
@click.option("--output", help="Table in which to save --sql query results")
@click.option("--pk", help="Optional column to use as a primary key")
@click.option(
    "--index-fks/--no-index-fks",
    default=True,
    help="Should foreign keys have indexes? Default on",
)
@click.option("-p", "--progress", help="Show progress bar", is_flag=True)
@click.option("--postgres-schema", help="PostgreSQL schema to use")
@click.option(
    "--select",
    "select",
    multiple=True,
    type=str,
    metavar="[TABLE:]COL[,COL...]",
    help="Columns to export; generated columns include approved dependencies",
)
@click.option(
    "--allow",
    "allow",
    multiple=True,
    nargs=2,
    type=str,
    metavar="TABLE COLUMN",
    help="Dependency columns approved for export",
)
def export(
    connection,
    path,
    all,
    table,
    skip,
    redact,
    sql,
    output,
    pk,
    index_fks,
    progress,
    postgres_schema,
    select,
    allow,
):
    if select or allow:
        if not table:
            raise click.ClickException(
                "--select/--allow require --table (one table per export)"
            )
        if all or sql:
            raise click.ClickException(
                "--select/--allow cannot be combined with --all or --sql"
            )
        if connection.startswith("sqlite:///") or connection.startswith("sqlite:"):
            engine = create_engine(connection)
            with engine.connect() as db_conn:
                _generated_export(db_conn, path, list(table), select, allow)
        else:
            raise click.ClickException(
                "Selective generated-column export requires a SQLite source"
            )
        return
    _legacy_export(
        connection,
        path,
        all,
        table,
        skip,
        redact,
        sql,
        output,
        pk,
        index_fks,
        progress,
        postgres_schema,
    )


@cli.command()
@click.argument("target", type=click.Path(exists=False), required=True)
@click.option(
    "--source",
    "source",
    multiple=True,
    required=True,
    metavar="CODE=PATH:TABLE[::COL,...]",
    help="Source inventory and requested columns; repeat for each source",
)
@click.option(
    "--allow",
    "allow",
    multiple=True,
    nargs=2,
    type=(str, str),
    metavar="CODE COLUMNS",
    help="Approved dependency columns for a source",
)
@click.option(
    "--source-column",
    default="source",
    show_default=True,
    help="Target column storing the immutable source code",
)
@click.option(
    "--pk",
    default="id",
    show_default=True,
    help="Primary key column, combined with the source code",
)
@click.option(
    "--table",
    "table_name",
    default="merged",
    show_default=True,
    help="Name of the merged target table",
)
def merge(target, source, allow, source_column, pk, table_name):
    """Merge aligned SQLite inventories into one editable table.

    Each source keeps its own generated formula.  The target dispatches to
    the right formula using the fixed source code, and the pair
    (source, id) identifies each target row.
    """
    try:
        sources = [merge_module._parse_source_spec(value) for value in source]
    except merge_module.MergeError as ex:
        raise click.ClickException(str(ex))
    approval = {}
    for code, columns in allow:
        approval.setdefault(code, []).extend(
            _parse_column_values([columns])
        )
    known_codes = {item.code for item in sources}
    for code in approval:
        if code not in known_codes:
            raise click.ClickException(
                "--allow references unknown source code {!r}".format(code)
            )
    for item in sources:
        if item.code in approval:
            item.approved = approval[item.code]
        elif item.requested:
            item.approved = list(item.requested)
    try:
        merge_module.merge_sources(
            target,
            sources,
            table_name=table_name,
            source_code_column=source_column,
            primary_key=pk,
        )
    except merge_module.MergeError as ex:
        raise click.ClickException(str(ex))


def detect_primary_key(db_conn, table):
    inspector = inspect(db_conn)
    pks = inspector.get_pk_constraint(table)["constrained_columns"]
    if len(pks) > 1:
        raise click.ClickException("Multiple primary keys not currently supported")
    return pks[0] if pks else None


def redacted_dict(row, redact):
    d = dict(row._mapping)
    for key in redact:
        if key in d:
            d[key] = "***"
    return d


if __name__ == "__main__":
    cli()
