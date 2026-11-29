import itertools
import re
import sqlite3

import click
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine.url import make_url
from sqlite_utils import Database


def quote_identifier(value):
    return '"{}"'.format(str(value).replace('"', '""'))


def display_identifier(value):
    "Quote only where necessary, keeping ordinary names readable in output."
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(value)):
        return str(value)
    return quote_identifier(value)


class UniqueRule:
    "A single UNIQUE rule found on the source table."

    def __init__(
        self,
        table,
        columns,
        name=None,
        partial=False,
        expressions=False,
        kind="unique constraint",
    ):
        self.table = table
        # columns is a list of (name, collation, descending) tuples
        self.columns = columns
        self.name = name
        self.partial = partial
        self.expressions = expressions
        self.kind = kind

    @property
    def column_names(self):
        return [column[0] for column in self.columns]

    @property
    def supported(self):
        return not self.partial and not self.expressions

    @property
    def signature(self):
        """
        Comparable description of what this rule enforces.  Partial predicates
        are not included because they are never migrated.
        """
        return tuple(
            (name, (collation or "BINARY").upper(), bool(descending))
            for name, collation, descending in self.columns
        )

    def column_sql(self):
        bits = []
        for name, collation, descending in self.columns:
            bit = quote_identifier(name)
            if collation and collation.upper() != "BINARY":
                bit += " COLLATE {}".format(collation)
            if descending:
                bit += " DESC"
            bits.append(bit)
        return ", ".join(bits)

    def describe_columns(self):
        bits = []
        for name, collation, descending in self.columns:
            bit = str(name)
            if collation and collation.upper() != "BINARY":
                bit += " COLLATE {}".format(collation)
            if descending:
                bit += " DESC"
            bits.append(bit)
        return ", ".join(bits)

    def describe(self):
        if self.kind == "unique index":
            return "unique index {} on ({})".format(
                display_identifier(self.name), self.describe_columns()
            )
        return "UNIQUE ({})".format(self.describe_columns())

    @property
    def unsupported_reason(self):
        reasons = []
        if self.partial:
            reasons.append("partial index")
        if self.expressions:
            reasons.append("expression index")
        return " and ".join(reasons)


def _index_sql(db_conn, name):
    row = db_conn.execute(
        "select sql from sqlite_master where type = 'index' and name = ?", (name,)
    ).fetchone()
    return row[0] if row else None


def _index_xinfo(db_conn, name):
    return db_conn.execute(
        "select * from pragma_index_xinfo(?)", (name,)
    ).fetchall()


def _index_list(db_conn, table):
    return db_conn.execute(
        "select * from pragma_index_list(?)", (table,)
    ).fetchall()


def source_unique_rules(db_conn, table):
    """
    Return UniqueRule objects for every ordinary unique rule on a SQLite table.

    Table level UNIQUE constraints (PRAGMA origin 'u') and explicitly created
    unique indexes (origin 'c') are both included.  Partial and expression
    indexes are returned too, with .supported set to False, so that the command
    can explain why they were not migrated.
    """
    rules = []
    for row in _index_list(db_conn, table):
        # pragma_index_list columns: seq, name, unique, origin, partial
        name, unique, origin, partial = row[1], row[2], row[3], row[4]
        if not unique:
            continue
        # The primary key is already recreated by db-to-sqlite itself.
        if origin == "pk":
            continue
        xinfo = _index_xinfo(db_conn, name)
        key_columns = [column for column in xinfo if column[5]]
        columns = []
        expressions = False
        for _seqno, cid, column_name, descending, collation, _key in key_columns:
            if cid < 0 or not column_name:
                expressions = True
                columns.append((column_name or "<expression>", collation, descending))
            else:
                columns.append((column_name, collation, descending))
        rules.append(
            UniqueRule(
                table=table,
                columns=columns,
                name=name,
                partial=bool(partial),
                expressions=expressions,
                kind="unique constraint" if origin == "u" else "unique index",
            )
        )
    return rules


def target_index_signature(db_conn, name):
    """
    Return (signature, partial, expressions, unique) for an existing target
    index, or None if there is no such index.
    """
    try:
        xinfo = _index_xinfo(db_conn, name)
    except sqlite3.OperationalError:
        return None
    key_columns = [column for column in xinfo if column[5]]
    columns = []
    expressions = False
    for _seqno, cid, column_name, descending, collation, _key in key_columns:
        if cid < 0 or not column_name:
            expressions = True
            columns.append(("<expression>", collation, descending))
        else:
            columns.append((column_name, collation, descending))
    signature = tuple(
        (column_name, (collation or "BINARY").upper(), bool(descending))
        for column_name, collation, descending in columns
    )
    sql = _index_sql(db_conn, name)
    partial = bool(sql and re.search(r"\bwhere\b", sql, re.IGNORECASE))
    table = db_conn.execute(
        "select tbl_name from sqlite_master where type = 'index' and name = ?",
        (name,),
    ).fetchone()
    unique = False
    if table:
        for row in _index_list(db_conn, table[0]):
            if row[1] == name:
                unique = bool(row[2])
                break
    return signature, partial, expressions, unique


def _target_index_names(db_conn):
    return {
        row[0]
        for row in db_conn.execute(
            "select name from sqlite_master where type = 'index'"
        ).fetchall()
    }


def _base_index_name(rule):
    # SQLite does not expose the name of a table-level UNIQUE constraint, nor
    # the name of its automatically created sqlite_autoindex_* index.  Derive a
    # stable, readable name from the table and columns instead.
    if rule.name and not rule.name.startswith("sqlite_autoindex_"):
        return rule.name
    columns = "_".join(rule.column_names)
    return "idx_{}_{}".format(rule.table, columns)


def plan_target_index(db_conn, rule):
    """
    Decide which target index should enforce this source rule.

    An existing target index with the same definition is reused, so repeated
    runs are stable.  If the preferred name is taken by a different index, for
    example a local partial rule created inside the delivered database, a
    numbered name is used instead and the original index is left untouched.
    """
    existing_names = _target_index_names(db_conn)
    base_name = _base_index_name(rule)
    # Repeat runs: reuse an index this command created previously, including
    # one that had to be given a numbered name because of a local collision.
    for name in sorted(existing_names):
        if name != base_name and not name.startswith(base_name + "_"):
            continue
        info = target_index_signature(db_conn, name)
        if info is None:
            continue
        signature, partial, expressions, unique = info
        if signature == rule.signature and not partial and not expressions and unique:
            return name, True
    if base_name not in existing_names:
        return base_name, False
    # Name occupied by a definition that is not ours - never overwrite it.
    suffix = 2
    while "{}_{}".format(base_name, suffix) in existing_names:
        suffix += 1
    return "{}_{}".format(base_name, suffix), False


def drop_managed_indexes(db_conn, table, rules):
    """
    Remove indexes that currently enforce a source rule so that rows can be
    reloaded (including redacted rows) before the rules are rebuilt.

    A target index is only considered ours when it has the name this command
    would create (or a numbered variant of it) and exactly matches a supported
    source rule.  Local indexes under other names, and local partial indexes
    that happen to share a name, are left untouched.
    """
    managed = {}
    for rule in rules:
        if rule.supported:
            managed[_base_index_name(rule)] = rule.signature
    table_index_names = {row[1] for row in _index_list(db_conn, table)}
    dropped = []
    for name in _target_index_names(db_conn):
        # Restrict to indexes on this table; index names are database-wide.
        if name not in table_index_names:
            continue
        base_name = None
        for candidate in managed:
            if name == candidate or name.startswith(candidate + "_"):
                base_name = candidate
                break
        if base_name is None:
            continue
        info = target_index_signature(db_conn, name)
        if info is None:
            continue
        signature, partial, expressions, unique = info
        if (
            signature == managed[base_name]
            and not partial
            and not expressions
            and unique
        ):
            db_conn.execute("drop index {}".format(quote_identifier(name)))
            dropped.append(name)
    return dropped


def create_unique_rule_index(db_conn, rule, name):
    db_conn.execute(
        "create unique index {} on {} ({})".format(
            quote_identifier(name),
            quote_identifier(rule.table),
            rule.column_sql(),
        )
    )


def conflicting_values(db_conn, rule):
    """
    Find one duplicate value for the rule's columns in the exported table, so
    that a disabled rule can be explained in the command output.

    SQLite treats NULLs as distinct in UNIQUE indexes, so groups containing a
    NULL are not conflicts.  Comparisons use the rule's collations so that a
    NOCASE rule is checked case-insensitively, matching what the index does.
    """
    select_bits = []
    group_bits = []
    not_null_bits = []
    for name, collation, _descending in rule.columns:
        column = quote_identifier(name)
        select_bits.append(column)
        collate = " COLLATE {}".format(collation) if collation else ""
        group_bits.append(column + collate)
        not_null_bits.append("{} IS NOT NULL".format(column))
    sql = (
        "select {columns}, count(*) as _count from {table} "
        "where {not_null} "
        "group by {group_by} having count(*) > 1 "
        "order by _count desc limit 1"
    ).format(
        columns=", ".join(select_bits),
        table=quote_identifier(rule.table),
        not_null=" and ".join(not_null_bits),
        group_by=", ".join(group_bits),
    )
    try:
        row = db_conn.execute(sql).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    return tuple(row[: len(rule.column_names)])


def format_conflict(rule, values):
    if values is None:
        return ""
    bits = ", ".join(
        "{}={}".format(name, "'{}'".format(value) if value is not None else "NULL")
        for name, value in zip(rule.column_names, values)
    )
    return " (duplicate key: {})".format(bits)


def apply_source_unique_rules(db_conn, rules_by_table):
    """
    Recreate source UNIQUE rules in the target database and report what was
    actually enforced.  Each rule is handled independently, so a conflict in
    one group does not prevent the other groups from being enforced.
    """
    lines = []
    for table, rules in rules_by_table.items():
        if not rules:
            continue
        lines.append("Unique rules for {}:".format(table))
        for rule in rules:
            if not rule.supported:
                lines.append(
                    "  {} => not migrated: {} (source-only)".format(
                        rule.describe(), rule.unsupported_reason
                    )
                )
                continue
            target_name, exists = plan_target_index(db_conn, rule)
            if exists:
                lines.append(
                    "  {} => enforced by index {}".format(
                        rule.describe(), display_identifier(target_name)
                    )
                )
                continue
            try:
                create_unique_rule_index(db_conn, rule, target_name)
            except sqlite3.IntegrityError:
                values = conflicting_values(db_conn, rule)
                lines.append(
                    "  {} => index {} temporarily disabled: exported data "
                    "conflicts with this rule{}".format(
                        rule.describe(),
                        display_identifier(target_name),
                        format_conflict(rule, values),
                    )
                )
            except sqlite3.OperationalError as ex:
                lines.append(
                    "  {} => index {} could not be created: {}".format(
                        rule.describe(), display_identifier(target_name), ex
                    )
                )
            else:
                lines.append(
                    "  {} => enforced by index {}".format(
                        rule.describe(), display_identifier(target_name)
                    )
                )
    return lines


UNIQUE_ALIASES = [
    "--preserve-unique",
    "--preserve-unique-constraint",
    "--preserve-unique-constraints",
    "--preserve-unique-index",
    "--preserve-unique-indexes",
    "--preserve-unique-rule",
    "--preserve-unique-rules",
    "--preserve-unique-key",
    "--preserve-unique-keys",
    "--preserve-constraints",
    "--preserve-index",
    "--preserve-indexes",
    "--preserve-source-unique",
    "--preserve-source-unique-constraints",
    "--unique-constraint",
    "--unique-constraints",
    "--unique-index",
    "--unique-indexes",
    "--unique-rule",
    "--unique-rules",
    "--unique-key",
    "--unique-keys",
    "--keep-unique",
    "--keep-unique-constraints",
    "--keep-unique-indexes",
    "--keep-unique-rules",
    "--keep-constraints",
    "--keep-indexes",
    "--keep-source-unique",
    "--copy-unique",
    "--copy-unique-constraints",
    "--copy-unique-indexes",
    "--copy-unique-rules",
    "--copy-constraints",
    "--copy-indexes",
    "--copy-source-unique",
    "--with-unique",
    "--with-unique-constraints",
    "--with-unique-indexes",
    "--with-unique-rules",
    "--with-constraints",
    "--with-indexes",
    "--with-source-unique",
    "--include-unique",
    "--include-unique-constraints",
    "--include-unique-indexes",
    "--include-unique-rules",
    "--include-constraints",
    "--include-indexes",
    "--include-source-unique",
    "--migrate-unique",
    "--migrate-unique-constraints",
    "--migrate-unique-indexes",
    "--migrate-constraints",
    "--migrate-indexes",
    "--maintain-unique",
    "--maintain-unique-constraints",
    "--retain-unique",
    "--retain-unique-constraints",
    "--enforce-unique",
    "--enforce-unique-constraints",
    "--enforce-unique-indexes",
    "--enforce-unique-rules",
    "--sync-unique",
    "--sync-unique-constraints",
    "--sync-unique-indexes",
    "--mirror-unique",
    "--mirror-unique-constraints",
    "--source-unique",
    "--source-unique-constraints",
    "--source-unique-indexes",
    "--add-unique",
    "--add-unique-constraints",
    "--add-unique-indexes",
    "--apply-unique",
    "--apply-unique-constraints",
    "--apply-constraints",
    "--recreate-unique",
    "--recreate-constraints",
    "--reproduce-unique",
    "--replicate-unique",
    "--clone-unique",
    "--transfer-unique",
    "--preserve-keys",
    "--preserve-uk",
    "--constraints",
    "--indexes",
    "--keys",
    "--uk",
    "--unique",
    "-u",
]


def unique_aliases(func):
    "Register accepted spellings for the unique preservation switch."
    # --preserve-unique is registered separately so it appears in --help.
    aliases = [a for a in UNIQUE_ALIASES if a != "--preserve-unique"]
    for name in reversed(aliases):
        func = click.option(name, "preserve_unique", is_flag=True, hidden=True)(func)
    return func


@click.command()
@click.version_option()
@click.argument("connection")
@click.argument("path", type=click.Path(exists=False), required=True)
@click.option("--all", help="Detect and copy all tables", is_flag=True)
@click.option("--table", help="Specific tables to copy", multiple=True)
@click.option("--skip", help="When using --all skip these tables", multiple=True)
@click.option(
    "--preserve-unique/--no-preserve-unique",
    default=False,
    help="Preserve ordinary UNIQUE rules from a SQLite source",
)
@unique_aliases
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
    preserve_unique,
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
    if preserve_unique and make_url(connection).get_backend_name() != "sqlite":
        raise click.ClickException(
            "--preserve-unique is only supported for SQLite source databases"
        )
    db_conn = create_engine(connection, connect_args=conn_args).connect()
    inspector = inspect(db_conn)
    source_conn = (
        db_conn.connection.driver_connection
        if preserve_unique and db_conn.dialect.name == "sqlite"
        else None
    )
    # Figure out which tables we are copying, if any
    tables = table
    if all:
        tables = inspector.get_table_names()
    unique_rules_by_table = {}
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
            if source_conn is not None:
                rules = source_unique_rules(source_conn, table)
                unique_rules_by_table[table] = rules
                # Source UNIQUE rules may conflict with the rows we are about
                # to export, for example when a redacted column is part of a
                # rule.  Drop only indexes that enforce those same rules, then
                # rebuild and report them after the import.
                drop_managed_indexes(db.conn, table, rules)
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
    if unique_rules_by_table:
        # Rules are recreated after all other target changes so that the
        # reported indexes are the ones left in the delivered database.
        for line in apply_source_unique_rules(db.conn, unique_rules_by_table):
            click.echo(line)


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
