import itertools
import os
import re

import click
from sqlalchemy import create_engine, inspect, text
from sqlite_utils import Database


# Tables on SQLite target files whose rowid is referenced by printed
# stocktaking labels. When refreshing such a table from a SQLite source the
# rows are merged (preserving rowid and local columns such as note) instead of
# being replaced.
SQLITE_ROWID_PRESERVED_TABLES = ("inventory",)

# A table is treated as a stocktaking label table when its name contains one
# of these fragments. Label tables store the rowid of a labelled inventory row.
LABEL_TABLE_NAME_FRAGMENTS = ("label", "tag", "标签")

# Tables with these fragments record history (e.g. quantity audits) and must
# not be mistaken for label tables even though they store rowid values.
AUDIT_TABLE_NAME_FRAGMENTS = ("audit", "log", "history", "审计")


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
    db.conn.execute("PRAGMA busy_timeout=5000")
    if postgres_schema:
        conn_args = {"options": "-csearch_path={}".format(postgres_schema)}
    else:
        conn_args = {}
    if connection.startswith("postgres://"):
        connection = connection.replace("postgres://", "postgresql://")
    engine = create_engine(connection, connect_args=conn_args)
    db_conn = engine.connect()
    inspector = inspect(db_conn)
    is_sqlite_source = engine.dialect.name == "sqlite"
    source_path = engine.url.database if is_sqlite_source else None
    # Figure out which tables we are copying, if any
    tables = table
    if all:
        tables = inspector.get_table_names()
    if tables:
        foreign_keys_to_add = []
        for i, table_name in enumerate(tables):
            if progress:
                click.echo("{}/{}: {}".format(i + 1, len(tables), table_name), err=True)
            if table_name in skip:
                if progress:
                    click.echo("  ... skipping", err=True)
                continue
            pk_columns = inspector.get_pk_constraint(table_name)[
                "constrained_columns"
            ]
            pks = pk_columns[0] if len(pk_columns) == 1 else pk_columns
            fks = inspector.get_foreign_keys(table_name)
            foreign_keys_to_add.extend(
                [
                    (
                        # table, column, other_table, other_column
                        table_name,
                        fk["constrained_columns"][0],
                        fk["referred_table"],
                        fk["referred_columns"][0],
                    )
                    for fk in fks
                ]
            )
            count = None
            table_quoted = db_conn.dialect.identifier_preparer.quote_identifier(
                table_name
            )
            if progress:
                count = db_conn.execute(
                    text("select count(*) from {}".format(table_quoted))
                ).fetchone()[0]
            results = db_conn.execute(
                text("select * from {}".format(table_quoted))
            )
            redact_these = redact_columns.get(table_name) or set()
            rows = (redacted_dict(r, redact_these) for r in results)
            # Make sure generator is not empty
            try:
                first = next(rows)
            except StopIteration:
                # This is an empty table - create an empty copy
                _create_empty_table(db, inspector, table_name)
                continue
            # Materialise the source snapshot before touching the target file.
            # On WAL databases this lets concurrent local writes (labels and
            # notes committed by the shop floor) be visible when the target is
            # read, while the exported source data stays a fixed snapshot.
            source_rows = list(itertools.chain([first], rows))
            if (
                is_sqlite_source
                and source_path
                and source_path != ":memory:"
                and table_name in SQLITE_ROWID_PRESERVED_TABLES
                and pk_columns
            ):
                _refresh_sqlite_rowid_table(
                    db, inspector, table_name, pk_columns, source_rows
                )
            else:
                if progress:
                    with click.progressbar(source_rows, length=count) as bar:
                        db[table_name].insert_all(bar, pk=pks, replace=True)
                else:
                    db[table_name].insert_all(source_rows, pk=pks, replace=True)
        foreign_keys_to_add_final = []
        for table_name, column, other_table, other_column in foreign_keys_to_add:
            # Make sure both tables exist and are not skipped - they may not
            # exist if they were empty and hence .insert_all() didn't have a
            # reason to create them.
            if (
                db[table_name].exists()
                and table_name not in skip
                and db[other_table].exists()
                and other_table not in skip
                # Also skip if this column is redacted
                and ((table_name, column) not in redact)
            ):
                foreign_keys_to_add_final.append(
                    (table_name, column, other_table, other_column)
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


def _quote_identifier(identifier):
    return '"' + str(identifier).replace('"', '""') + '"'


def _python_type(column):
    try:
        return column["type"].python_type
    except NotImplementedError:
        return str


def _create_empty_table(db, inspector, table_name):
    "Create an empty copy of the source table, keeping its primary key"
    if db[table_name].exists():
        return
    columns = {}
    column_order = []
    not_null = []
    for column in inspector.get_columns(table_name):
        columns[column["name"]] = _python_type(column)
        column_order.append(column["name"])
        if column.get("nullable") is False:
            not_null.append(column["name"])
    pk_columns = inspector.get_pk_constraint(table_name)["constrained_columns"]
    pks = pk_columns[0] if len(pk_columns) == 1 else (pk_columns or None)
    db[table_name].create(
        columns, pk=pks, not_null=not_null, column_order=column_order
    )


def _declared_type_to_python(declared_type):
    return {
        "INTEGER": int,
        "INT": int,
        "BIGINT": int,
        "REAL": float,
        "FLOAT": float,
        "BLOB": bytes,
        "TEXT": str,
        "VARCHAR": str,
    }.get(str(declared_type).upper(), str)


def _note_column(existing_columns):
    for column in existing_columns:
        if column.name.lower() == "note":
            return column.name
    return None


def _labeled_rowids(db, table_name, valid_rowids):
    "Rowids referenced by stocktaking label tables"
    referenced = set()
    if not valid_rowids:
        return referenced
    for other in db.tables:
        if other.name == table_name:
            continue
        lowered = other.name.lower()
        if any(fragment in lowered for fragment in AUDIT_TABLE_NAME_FRAGMENTS):
            continue
        if not any(fragment in lowered for fragment in LABEL_TABLE_NAME_FRAGMENTS):
            continue
        integer_columns = [
            column
            for column in other.columns
            if str(column.type).upper() in ("INTEGER", "INT", "BIGINT")
        ]
        # Prefer columns that look like a rowid reference so the label table's
        # own primary key is not mistaken for an inventory rowid.
        reference_hints = ("rowid", "ref", table_name.lower(), "oid")
        reference_columns = [
            column
            for column in integer_columns
            if any(hint in column.name.lower() for hint in reference_hints)
        ]
        candidate_columns = reference_columns or integer_columns
        quoted_table = _quote_identifier(other.name)
        for column in candidate_columns:
            quoted_column = _quote_identifier(column.name)
            values = {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT {} FROM {} WHERE {} IS NOT NULL".format(
                        quoted_column, quoted_table, quoted_column
                    )
                ).fetchall()
            }
            referenced |= values & valid_rowids
    return referenced


def _select_existing_rows(db, table_name):
    cursor = db.execute(
        "SELECT rowid AS __preserved_rowid__, * FROM {}".format(
            _quote_identifier(table_name)
        )
    )
    column_names = [item[0] for item in cursor.description]
    return [dict(zip(column_names, row)) for row in cursor.fetchall()]


def _save_attached_schema(db, table_name):
    "Capture triggers, indexes and views attached to the table before rebuild"
    triggers = [
        row[0]
        for row in db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
            (table_name,),
        ).fetchall()
        if row[0]
    ]
    indexes = [
        row[0]
        for row in db.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND tbl_name=? AND sql IS NOT NULL",
            (table_name,),
        ).fetchall()
        if row[0]
    ]
    pattern = re.compile(
        r"(?<![A-Za-z0-9_]){}(?![A-Za-z0-9_])".format(re.escape(table_name))
    )
    views = [
        (name, sql_text)
        for name, sql_text in db.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='view'"
        ).fetchall()
        if sql_text and pattern.search(sql_text)
    ]
    return triggers, indexes, views


def _object_name_from_sql(create_sql):
    match = re.search(
        r'(?:INDEX|TRIGGER|VIEW|TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?'
        r'("[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z0-9_]+)',
        create_sql,
        flags=re.IGNORECASE,
    )
    return _unquote_identifier(match.group(1)) if match else None


def _unquote_identifier(identifier):
    if identifier.startswith('"') and identifier.endswith('"'):
        return identifier[1:-1].replace('""', '"')
    if identifier.startswith("`") and identifier.endswith("`"):
        return identifier[1:-1]
    if identifier.startswith("[") and identifier.endswith("]"):
        return identifier[1:-1]
    return identifier


def _is_compatible_rowid_table(db, table_name, pk_columns, source_column_order):
    "True when the target table already has the right PK and all source columns"
    row = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    if not row or "without rowid" in (row[0] or "").lower():
        return False
    table = db[table_name]
    if table.pks != list(pk_columns):
        return False
    existing_names = {column.name for column in table.columns}
    return set(source_column_order) <= existing_names


def _build_merge_plan(groups, pk_columns, source_by_key, has_local_data):
    """
    Decide the future of every business key.

    Returns (plan, conflicts). Each plan item is
    (key, kept_row_or_None, source_row_or_None, delete_rowids):
      - kept_row is the existing row whose rowid must survive (or None for a
        brand new source key)
      - delete_rowids are duplicate local rows dropped for that key
    """
    conflicts = []
    plan = []
    for key in set(groups) | set(source_by_key):
        source_row = source_by_key.get(key)
        rows = groups.get(key, [])
        if not rows:
            plan.append((key, None, source_row, []))
            continue
        local_rows = [row for row in rows if has_local_data(row)]
        if len(local_rows) >= 2:
            conflicts.append(
                (key, sorted(row["__preserved_rowid__"] for row in rows))
            )
            continue
        if len(local_rows) == 1:
            kept = local_rows[0]
        else:
            kept = min(rows, key=lambda row: row["__preserved_rowid__"])
        kept_rowid = kept["__preserved_rowid__"]
        delete_rowids = [
            row["__preserved_rowid__"]
            for row in rows
            if row["__preserved_rowid__"] != kept_rowid
        ]
        plan.append((key, kept, source_row, delete_rowids))
    return plan, conflicts


def _raise_conflict(table_name, pk_columns, conflicts):
    messages = []
    for key, rowids in conflicts:
        key_text = ", ".join(
            "{}={!r}".format(name, value)
            for name, value in zip(pk_columns, key)
        )
        messages.append(
            "{} 键 ({}) 的多个本地行都带标签或备注，rowid: {}".format(
                table_name,
                key_text,
                ", ".join(str(item) for item in rowids),
            )
        )
    raise click.ClickException(
        "以下业务键存在无法同时保留的本地行，请门店先处理后重跑:\n"
        + "\n".join(messages)
    )


def _merge_in_place(
    connection, db, table_name, pk_columns, source_column_order, plan
):
    "Merge against an already-correct table, never changing a kept rowid"
    quoted_table = _quote_identifier(table_name)
    # Drop unkept duplicate rows first so later UPDATEs match exactly one row
    # and their triggers never fire for rows that are about to disappear.
    for _, _, _, delete_rowids in plan:
        for rowid in delete_rowids:
            connection.execute(
                "DELETE FROM {} WHERE rowid = ?".format(quoted_table), (rowid,)
            )
    new_insert_sql = "INSERT INTO {} ({}) VALUES ({})".format(
        quoted_table,
        ", ".join(_quote_identifier(name) for name in source_column_order),
        ", ".join("?" for _ in source_column_order),
    )
    for _, kept, source_row, _ in plan:
        if kept is None:
            connection.execute(
                new_insert_sql,
                [source_row[name] for name in source_column_order],
            )
    _apply_source_updates(
        connection, table_name, pk_columns, source_column_order, plan
    )


def _apply_source_updates(
    connection, table_name, pk_columns, source_column_order, plan
):
    "Update source-owned columns only where a value actually changed"
    non_pk_source_columns = [
        name for name in source_column_order if name not in pk_columns
    ]
    if not non_pk_source_columns:
        return
    update_sql = "UPDATE {} SET {} WHERE {}".format(
        _quote_identifier(table_name),
        ", ".join(
            "{} = ?".format(_quote_identifier(name))
            for name in non_pk_source_columns
        ),
        " AND ".join(
            "{} = ?".format(_quote_identifier(name)) for name in pk_columns
        ),
    )
    for _, kept, source_row, _ in plan:
        if kept is None or source_row is None:
            continue
        if all(
            kept.get(name) == source_row[name]
            for name in non_pk_source_columns
        ):
            continue
        parameters = [source_row[name] for name in non_pk_source_columns]
        parameters.extend(
            tuple(kept[name] for name in pk_columns)
        )
        connection.execute(update_sql, parameters)


def _refresh_sqlite_rowid_table(db, inspector, table_name, pk_columns, source_rows):
    """
    Merge a SQLite source table into the target SQLite file, preserving the
    rowid of rows that printed labels point at and keeping local columns such
    as the staff note. The rebuilt table is a regular rowid table with the
    source composite primary key (never WITHOUT ROWID, so rowid stays usable
    for the label tables).
    """
    source_columns = inspector.get_columns(table_name)
    source_column_order = [column["name"] for column in source_columns]
    source_not_null = [
        column["name"]
        for column in source_columns
        if column.get("nullable") is False
    ]
    source_types = {
        column["name"]: _python_type(column) for column in source_columns
    }
    source_by_key = {
        tuple(row[column] for column in pk_columns): row for row in source_rows
    }

    connection = db.conn
    connection.execute("BEGIN")
    try:
        if not db[table_name].exists():
            # Fresh file: create the table with the source primary key, NOT
            # NULL constraints and column order, then load the source rows.
            db[table_name].create(
                source_types,
                pk=pk_columns[0] if len(pk_columns) == 1 else pk_columns,
                not_null=source_not_null,
                column_order=source_column_order,
            )
            if source_rows:
                db[table_name].insert_all(source_rows)
            connection.commit()
            return

        existing_columns = db[table_name].columns
        existing_column_names = [column.name for column in existing_columns]
        extra_columns = [
            name for name in existing_column_names if name not in source_types
        ]
        note_column = _note_column(existing_columns)
        existing_rows = _select_existing_rows(db, table_name)
        valid_rowids = {row["__preserved_rowid__"] for row in existing_rows}
        labeled_rowids = _labeled_rowids(db, table_name, valid_rowids)

        groups = {}
        for row in existing_rows:
            key = tuple(row[column] for column in pk_columns)
            groups.setdefault(key, []).append(row)

        def has_local_data(row):
            if row["__preserved_rowid__"] in labeled_rowids:
                return True
            return note_column is not None and row.get(note_column) is not None

        plan, conflicts = _build_merge_plan(
            groups, pk_columns, source_by_key, has_local_data
        )
        if conflicts:
            _raise_conflict(table_name, pk_columns, conflicts)

        if _is_compatible_rowid_table(
            db, table_name, pk_columns, source_column_order
        ):
            _merge_in_place(
                connection,
                db,
                table_name,
                pk_columns,
                source_column_order,
                plan,
            )
            connection.commit()
            return

        all_column_order = source_column_order + extra_columns
        column_types = dict(source_types)
        for name in extra_columns:
            column = next(item for item in existing_columns if item.name == name)
            column_types[name] = _declared_type_to_python(column.type)

        triggers, index_sql, views = _save_attached_schema(db, table_name)
        old_table_name = "_old_{}_{}".format(table_name, os.urandom(6).hex())

        for sql_statement in triggers:
            connection.execute(
                "DROP TRIGGER IF EXISTS {}".format(
                    _quote_identifier(_object_name_from_sql(sql_statement))
                )
            )
        for name, _ in views:
            connection.execute(
                "DROP VIEW IF EXISTS {}".format(_quote_identifier(name))
            )
        for sql_statement in index_sql:
            connection.execute(
                "DROP INDEX IF EXISTS {}".format(
                    _quote_identifier(_object_name_from_sql(sql_statement))
                )
            )
        connection.execute(
            "ALTER TABLE {} RENAME TO {}".format(
                _quote_identifier(table_name), _quote_identifier(old_table_name)
            )
        )
        db[table_name].create(
            column_types,
            pk=pk_columns[0] if len(pk_columns) == 1 else pk_columns,
            not_null=source_not_null,
            column_order=all_column_order,
        )

        # Land every kept row at its original rowid with its OLD values.
        # Quantity changes are applied later via UPDATE so the shop's own
        # update trigger writes the audit rows itself, exactly one per row
        # whose quantity actually changed.
        kept_insert_sql = "INSERT INTO {} ({}) VALUES ({})".format(
            _quote_identifier(table_name),
            ", ".join(
                _quote_identifier(name)
                for name in (["rowid"] + all_column_order)
            ),
            ", ".join("?" for _ in range(len(all_column_order) + 1)),
        )
        new_insert_sql = "INSERT INTO {} ({}) VALUES ({})".format(
            _quote_identifier(table_name),
            ", ".join(_quote_identifier(name) for name in source_column_order),
            ", ".join("?" for _ in source_column_order),
        )
        for _, kept, source_row, _ in plan:
            if kept is None:
                connection.execute(
                    new_insert_sql,
                    [source_row[name] for name in source_column_order],
                )
            else:
                values = [kept["__preserved_rowid__"]]
                values.extend(kept.get(name) for name in all_column_order)
                connection.execute(kept_insert_sql, values)

        for sql_statement in index_sql:
            connection.execute(sql_statement)
        for sql_statement in triggers:
            connection.execute(sql_statement)
        for _, sql_statement in views:
            connection.execute(sql_statement)
        connection.execute(
            "DROP TABLE {}".format(_quote_identifier(old_table_name))
        )
        _apply_source_updates(
            connection, table_name, pk_columns, source_column_order, plan
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise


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
