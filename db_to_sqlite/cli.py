import itertools
import json
import os

import click
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine.url import make_url
from sqlite_utils import Database

METADATA_VIEW = "_db_to_sqlite_metadata"
METADATA_VERSION = 1


@click.command()
@click.version_option()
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
def cli(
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
    source = source_identifier(connection)
    db_conn = create_engine(connection, connect_args=conn_args).connect()
    inspector = inspect(db_conn)
    # Figure out which tables we are copying, if any
    tables = table
    if all:
        tables = inspector.get_table_names()
    if tables:
        metadata = load_metadata(db)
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
            record_table_import(metadata, source, table, fks, redact_these)
        reconcile_foreign_keys(db, metadata, progress)
        save_metadata(db, metadata)
    if sql:
        if not output:
            raise click.ClickException("--sql must be accompanied by --output")
        results = db_conn.execute(text(sql))
        rows = (dict(r._mapping) for r in results)
        db[output].insert_all(rows, pk=pk)
    if index_fks:
        db.index_foreign_keys()


def source_identifier(connection):
    "A stable identifier for the database a table was imported from."
    url = make_url(connection)
    if url.get_backend_name() == "sqlite":
        database = url.database or ""
        if database and database != ":memory:":
            database = os.path.realpath(database)
        return "sqlite://{}".format(database)
    return "{}://{}{}/{}".format(
        url.get_backend_name(),
        url.host or "",
        ":{}".format(url.port) if url.port else "",
        url.database or "",
    )


def empty_metadata():
    return {
        "version": METADATA_VERSION,
        "tables": {},
        "foreign_keys": [],
    }


def load_metadata(db):
    "Load the import bookkeeping stored alongside the imported tables."
    try:
        row = db.execute('select data from "{}"'.format(METADATA_VIEW)).fetchone()
    except Exception:
        return empty_metadata()
    if not row:
        return empty_metadata()
    try:
        metadata = json.loads(row[0])
    except (TypeError, ValueError):
        return empty_metadata()
    if not isinstance(metadata, dict):
        return empty_metadata()
    metadata.setdefault("version", METADATA_VERSION)
    metadata.setdefault("tables", {})
    metadata.setdefault("foreign_keys", [])
    return metadata


def save_metadata(db, metadata):
    "Persist import bookkeeping in a view so it does not show up as a table."
    payload = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
    quoted = db.execute("select quote(?)", [payload]).fetchone()[0]
    if METADATA_VIEW in db.table_names():
        db[METADATA_VIEW].drop()
    db.execute('drop view if exists "{}"'.format(METADATA_VIEW))
    db.execute('create view "{}" as select {} as data'.format(METADATA_VIEW, quoted))


def record_table_import(metadata, source, table, inspector_fks, redacted_columns):
    "Record where a table came from and the foreign keys declared for it."
    metadata["tables"][str(table).lower()] = {
        "source": source,
        "redacted": sorted(redacted_columns),
    }
    # The schema for this table has just been read from the source, so it
    # replaces any foreign key declarations previously recorded for the table.
    metadata["foreign_keys"] = [
        fk
        for fk in metadata["foreign_keys"]
        if str(fk.get("table")).lower() != str(table).lower()
    ]
    for fk in inspector_fks:
        columns = list(fk.get("constrained_columns") or [])
        other_columns = list(fk.get("referred_columns") or [])
        if not columns or len(columns) != len(other_columns):
            continue
        metadata["foreign_keys"].append(
            {
                "source": source,
                "table": table,
                "columns": columns,
                "other_table": fk["referred_table"],
                "other_columns": other_columns,
            }
        )


def normalized_columns(columns):
    return tuple(str(column).lower() for column in columns)


def declaration_signature(declaration):
    return (
        str(declaration["table"]).lower(),
        normalized_columns(declaration["columns"]),
        str(declaration["other_table"]).lower(),
        normalized_columns(declaration["other_columns"]),
    )


def foreign_key_signature(table, foreign_key):
    return (
        table.lower(),
        normalized_columns(foreign_key.columns),
        foreign_key.other_table.lower(),
        normalized_columns(foreign_key.other_columns),
    )


def declaration_is_active(declaration, metadata, actual_tables):
    "A declared foreign key can only be attached if both sides share a source."
    table = actual_tables.get(str(declaration["table"]).lower())
    other_table = actual_tables.get(str(declaration["other_table"]).lower())
    if table is None or other_table is None:
        return False
    source = declaration["source"]
    table_info = metadata["tables"].get(str(table).lower()) or {}
    other_table_info = metadata["tables"].get(str(other_table).lower()) or {}
    table_source = table_info.get("source")
    other_table_source = other_table_info.get("source")
    if table_source is not None and table_source != source:
        return False
    if other_table_source is not None and other_table_source != source:
        return False
    redacted = {str(column).lower() for column in table_info.get("redacted") or []}
    other_redacted = {
        str(column).lower() for column in other_table_info.get("redacted") or []
    }
    if redacted.intersection(normalized_columns(declaration["columns"])):
        return False
    if other_redacted.intersection(normalized_columns(declaration["other_columns"])):
        return False
    return True


def foreign_key_superseded(table, foreign_key, declarations):
    "A partial key left by an older import must give way to the full key."
    if len(foreign_key.columns) > 1:
        return False
    foreign_key_columns = normalized_columns(foreign_key.columns)
    foreign_key_signature_value = foreign_key_signature(table, foreign_key)
    if any(
        declaration_signature(declaration) == foreign_key_signature_value
        for declaration in declarations
    ):
        return False
    for declaration in declarations:
        if str(declaration["other_table"]).lower() != foreign_key.other_table.lower():
            continue
        if len(declaration["columns"]) <= 1:
            continue
        if foreign_key_columns == normalized_columns(declaration["columns"][:1]):
            return True
    return False


def reconcile_foreign_keys(db, metadata, progress):
    "Make the foreign keys in the file match the active declarations."
    actual_tables = {name.lower(): name for name in db.table_names()}
    active = {}
    inactive_signatures = set()
    for declaration in metadata["foreign_keys"]:
        signature = declaration_signature(declaration)
        if declaration_is_active(declaration, metadata, actual_tables):
            active.setdefault(signature, declaration)
        else:
            inactive_signatures.add(signature)
    inactive_signatures.difference_update(active)
    # Drop every existing foreign key for a declaration that is no longer
    # active. For a compound key this removes the constraint as a whole.
    drops_by_table = {}
    for table in actual_tables.values():
        declarations_for_table = [
            declaration
            for declaration in metadata["foreign_keys"]
            if str(declaration["table"]).lower() == table.lower()
        ]
        for foreign_key in db[table].foreign_keys:
            signature = foreign_key_signature(table, foreign_key)
            stale = signature in inactive_signatures
            if not stale:
                stale = foreign_key_superseded(
                    table, foreign_key, declarations_for_table
                )
            if not stale:
                continue
            if len(foreign_key.columns) == 1:
                spec = foreign_key.columns[0]
            else:
                spec = tuple(foreign_key.columns)
            drops_by_table.setdefault(table, set()).add(spec)
    for table, specs in drops_by_table.items():
        db[table].transform(drop_foreign_keys=list(specs))
    existing = {
        foreign_key_signature(table, foreign_key)
        for table in db.table_names()
        for foreign_key in db[table].foreign_keys
    }
    to_add = []
    for signature, declaration in active.items():
        if signature in existing:
            continue
        columns = declaration["columns"]
        other_columns = declaration["other_columns"]
        if len(columns) == 1:
            to_add.append(
                (
                    declaration["table"],
                    columns[0],
                    declaration["other_table"],
                    other_columns[0],
                )
            )
        else:
            to_add.append(
                (
                    declaration["table"],
                    tuple(columns),
                    declaration["other_table"],
                    tuple(other_columns),
                )
            )
    if not to_add:
        return
    if progress:
        click.echo(
            "\nAdding {} foreign key{}\n{}".format(
                len(to_add),
                "s" if len(to_add) != 1 else "",
                "\n".join(
                    "  {}.{} => {}.{}".format(
                        table,
                        ", ".join(columns)
                        if not isinstance(columns, str)
                        else columns,
                        other_table,
                        ", ".join(other_columns)
                        if not isinstance(other_columns, str)
                        else other_columns,
                    )
                    for table, columns, other_table, other_columns in to_add
                ),
            ),
            err=True,
        )
    db.add_foreign_keys(to_add)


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
