import itertools
import json

import click
from sqlalchemy import create_engine, inspect, text
from sqlite_utils import Database

from .review import ReviewError, build_review, describe_review, load_config


CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


class DbToSqliteGroup(click.Group):
    """Allow the historical ``db-to-sqlite CONNECTION PATH`` invocation."""

    default_command = "export"

    def parse_args(self, ctx, args):
        if args and not args[0].startswith("-") and args[0] not in self.commands:
            args.insert(0, self.default_command)
        return super().parse_args(ctx, args)


@click.group(
    cls=DbToSqliteGroup, invoke_without_command=True, context_settings=CONTEXT_SETTINGS
)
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

    Use "export" for the classic export, or "review-build" to publish a
    redacted review snapshot with opaque, stable ticket surrogates.
    "review-inspect" describes a published snapshot.
    """


@cli.command(name="export")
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
def export_command(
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


def _review_command(name, help_text, takes_manifest=False):
    @click.command(name=name, help=help_text)
    @click.argument("target", type=click.Path(dir_okay=False), required=False)
    @click.option(
        "--manifest", type=click.Path(exists=True, dir_okay=False), help="JSON manifest"
    )
    @click.option(
        "--source",
        type=click.Path(exists=True, dir_okay=False),
        help="Source SQLite database",
    )
    @click.option(
        "--state", type=click.Path(dir_okay=False), help="Sidecar state database"
    )
    @click.option("--delivery-id", help="Delivery number that scopes surrogates")
    @click.option("--batch-id", help="Batch version identifier")
    @click.option(
        "--permissions",
        type=click.Path(exists=True, dir_okay=False),
        help="JSON permission list",
    )
    @click.option("--ticket-table", help="Work ticket table")
    @click.option("--ticket-pk", help="Work ticket primary key column")
    @click.option("--allowance-table", help="Allowance detail table")
    @click.option("--allowance-pk", help="Allowance detail primary key column")
    @click.option(
        "--allowance-fk", help="Column in the detail table that refers to a ticket"
    )
    @click.option(
        "--surrogate-column",
        default="ticket_key",
        show_default=True,
        help="Published surrogate column",
    )
    @click.option(
        "--status-column",
        default="ticket_ref_status",
        show_default=True,
        help="Published link status column",
    )
    @click.option(
        "--redact",
        nargs=2,
        type=str,
        multiple=True,
        help="Extra (table, column) visible redactions",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print a JSON summary")
    def command(**kwargs):
        as_json = kwargs.pop("as_json")
        batch_id = kwargs.pop("batch_id")
        target = kwargs.pop("target")
        overrides = {key: value for key, value in kwargs.items() if value is not None}
        if overrides.get("redact"):
            overrides["redact"] = tuple(overrides["redact"])
        if target:
            overrides["target"] = target
        try:
            config = load_config(overrides.pop("manifest", None), **overrides)
            result = build_review(config, batch_id=batch_id)
        except ReviewError as ex:
            raise click.ClickException(str(ex))
        if as_json:
            click.echo(json.dumps(result, indent=2, sort_keys=True))
        else:
            click.echo(
                "delivery {delivery_id}: {ticket_rows} ticket(s), "
                "{allowance_rows} detail(s), {linked} linked, {pending} pending".format(
                    **result
                )
            )

    return command


review_build = _review_command(
    "review-build",
    "Build an externally reviewable SQLite snapshot with opaque ticket surrogates.",
)


@click.command(
    name="review-inspect",
    help="Inspect review metadata and pending details in a published snapshot.",
)
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option("--json", "as_json", is_flag=True, help="Print JSON")
def review_inspect(path, as_json):
    try:
        result = describe_review(path)
    except Exception as ex:
        raise click.ClickException(str(ex))
    if as_json:
        click.echo(json.dumps(result, indent=2, sort_keys=True))
    else:
        for key, value in sorted(result["meta"].items()):
            click.echo("{}: {}".format(key, value))
        for row in result["pending"]:
            click.echo(
                "{}: {} ({})".format(row["detail_key"], row["status"], row["reason"])
            )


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


cli.add_command(review_build)
cli.add_command(review_inspect)


if __name__ == "__main__":
    cli()
