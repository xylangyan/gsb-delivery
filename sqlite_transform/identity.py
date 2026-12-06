"""Stable row identity resolution for multi-field transformations.

A row in a SQLite table can be located through one of three mechanisms:

1. Explicitly declared primary key columns (including composite keys and
   ``INTEGER PRIMARY KEY`` rowid aliases).  ``WITHOUT ROWID`` tables always
   have such a key.
2. The table's implicit rowid, reachable through one of the special aliases
   ``rowid``, ``_rowid_`` or ``oid`` -- but only when no business column with
   a case-insensitively matching name shadows that alias.
3. Nothing usable: every alias is occupied by a business column and the table
   has no declared primary key.  Transformations must refuse before writing.

The classic bug was falling back to the name ``rowid`` blindly, so a business
column literally called ``rowid`` (with duplicated values) was treated as the
row identity and several physical rows were updated through the same key.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Sequence

ROWID_ALIASES: tuple[str, ...] = ("rowid", "_rowid_", "oid")


class SqliteTransformError(Exception):
    """Base class for expected, user-facing transformation errors."""


class TableNotFoundError(SqliteTransformError):
    """The named table does not exist in the database."""


class IdentityUnavailable(SqliteTransformError):
    """No stable row identity can be resolved for the table.

    The ``reason`` attribute carries the exact, reviewable explanation that
    is surfaced to the caller and embedded in rejection receipts.
    """

    code = "ROW_IDENTITY_UNAVAILABLE"

    def __init__(self, table: str, reason: str):
        super().__init__(reason)
        self.table = table
        self.reason = reason


def quote_identifier(name: str) -> str:
    """Quote a SQL identifier (table or column) using double quotes."""
    return '"' + str(name).replace('"', '""') + '"'


@dataclass(frozen=True)
class RowIdentity:
    """Resolved locating strategy for one table.

    ``kind`` is ``"primary_key"`` when declared key columns locate rows and
    ``"rowid"`` when a free rowid alias exposes the physical row number.
    ``key_columns`` holds the SQL identifier names to use in ``WHERE``
    predicates (one alias for ``rowid``, the declared PK columns otherwise).
    """

    table: str
    kind: str
    key_columns: tuple[str, ...]
    rowid_alias: str | None = None
    without_rowid: bool = False

    @property
    def is_rowid(self) -> bool:
        return self.kind == "rowid"

    def select_expressions(self, identity_alias_prefix: str = "__gsb_id") -> tuple[str, tuple[str, ...]]:
        """Return ``(select_sql_fragment, output_aliases)`` for identity values.

        The fragment selects each locating column under a generated output
        alias so callers can read key values positionally even when the same
        column is also a transformation source.
        """
        fragments = []
        output_aliases = []
        for index, column_name in enumerate(self.key_columns):
            output_alias = f"{identity_alias_prefix}_{index}"
            fragments.append(
                f"{quote_identifier(column_name)} AS {quote_identifier(output_alias)}"
            )
            output_aliases.append(output_alias)
        return ", ".join(fragments), tuple(output_aliases)

    def order_by_sql(self) -> str:
        return ", ".join(quote_identifier(column_name) for column_name in self.key_columns)

    def where_sql(self) -> str:
        return " AND ".join(
            f"{quote_identifier(column_name)} = ?" for column_name in self.key_columns
        )

    def key_from_row(self, row: Sequence[Any], offset: int = 0) -> tuple[Any, ...]:
        """Extract the key tuple from a row whose identity columns come first."""
        return tuple(row[offset + index] for index in range(len(self.key_columns)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key_columns": list(self.key_columns),
            "rowid_alias": self.rowid_alias,
            "without_rowid": self.without_rowid,
        }


def _table_exists(conn: Any, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _table_create_sql(conn: Any, table: str) -> str | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if row is None:
        return None
    return row[0]


def _table_columns(conn: Any, table: str) -> list[tuple[Any, ...]]:
    cursor = conn.execute(f"PRAGMA table_info({quote_identifier(table)})")
    return list(cursor.fetchall())


def resolve_identity(
    conn: Any,
    table: str,
    reserved_names: Sequence[str] | None = None,
) -> RowIdentity:
    """Resolve how rows of ``table`` should be located.

    :param conn: a DB-API sqlite connection (or sqlite-utils connection-like
        object exposing ``execute``).
    :param table: exact table name.
    :param reserved_names: target column names that a pending transformation
        will create.  A rowid alias whose name is reserved for a new column
        cannot be used as the locator because the new business column would
        shadow the alias once the ``ALTER TABLE`` runs.
    :raises TableNotFoundError: if the table does not exist.
    :raises IdentityUnavailable: if no usable identity exists.
    """
    if not _table_exists(conn, table):
        raise TableNotFoundError(f"Table '{table}' does not exist in the database")

    columns = _table_columns(conn, table)
    create_sql = _table_create_sql(conn, table) or ""
    without_rowid = bool(
        re.search(r"\bWITHOUT\s+ROWID\b", create_sql, flags=re.IGNORECASE)
    )
    # PRAGMA table_info rows: (cid, name, type, notnull, dflt_value, pk)
    pk_columns = sorted(
        ((int(column[5]), str(column[1])) for column in columns if column[5]),
        key=lambda item: item[0],
    )
    if pk_columns:
        return RowIdentity(
            table=table,
            kind="primary_key",
            key_columns=tuple(name for _, name in pk_columns),
            without_rowid=without_rowid,
        )

    if without_rowid:
        raise IdentityUnavailable(
            table,
            f"Table '{table}' is a WITHOUT ROWID table but declares no PRIMARY KEY; "
            "SQLite cannot locate its rows without a key.",
        )

    declared_lower = {str(column[1]).lower() for column in columns}
    reserved_lower = {str(name).lower() for name in (reserved_names or ()) if name}

    for alias in ROWID_ALIASES:
        if alias.lower() not in declared_lower and alias.lower() not in reserved_lower:
            return RowIdentity(
                table=table,
                kind="rowid",
                key_columns=(alias,),
                rowid_alias=alias,
                without_rowid=False,
            )

    occupied = [alias for alias in ROWID_ALIASES if alias.lower() in declared_lower]
    if len(occupied) == len(ROWID_ALIASES):
        reason = (
            f"Table '{table}' has no declared primary key and all rowid aliases "
            f"({', '.join(ROWID_ALIASES)}) are occupied by business columns "
            f"(occupied: {', '.join(occupied)}). The real row number is not "
            "reachable under any alias, so rows cannot be located safely. "
            "Declare a PRIMARY KEY (or free one of the rowid alias names) "
            "before running the transformation."
        )
    else:
        blocked = [
            alias
            for alias in ROWID_ALIASES
            if alias.lower() in declared_lower or alias.lower() in reserved_lower
        ]
        reason = (
            f"Table '{table}' has no declared primary key and no free rowid alias "
            f"remains (blocked names: {', '.join(blocked)}). The transformation "
            "would create a column that shadows the only usable row identity. "
            "Use a declared PRIMARY KEY or choose target names that do not "
            "occupy the rowid aliases."
        )
    raise IdentityUnavailable(table, reason)


def bind_value(value: Any) -> Any:
    """Normalize a computed Python value for binding to a SQLite statement.

    Mirrors sqlite-utils' ``jsonify_if_needed`` so list/dict/tuple results are
    stored as JSON text, decimals/dates get their usual representations and
    bytes pass through as BLOB.
    """
    import datetime
    import decimal
    import json
    import uuid

    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, default=repr, ensure_ascii=False)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (datetime.timedelta, uuid.UUID)):
        return str(value)
    return value


def locate_and_update(
    conn: Any,
    table: str,
    identity: RowIdentity,
    key_values: Sequence[Any],
    updates: dict[str, Any],
) -> int:
    """Apply one row's updates using the resolved identity predicate.

    Returns the number of located rows (always exactly one for a safe plan).
    Uses ``UPDATE ... RETURNING`` when the SQLite build supports it so a
    no-op update still proves the predicate hit exactly one physical row.
    """
    if not updates:
        return 0
    set_sql = ", ".join(f"{quote_identifier(name)} = ?" for name in updates)
    where_sql = identity.where_sql()
    args = [bind_value(value) for value in updates.values()]
    args.extend(bind_value(key) for key in key_values)
    base_sql = f"UPDATE {quote_identifier(table)} SET {set_sql} WHERE {where_sql}"

    sqlite_version = getattr(sqlite3, "sqlite_version", None)
    supports_returning = True
    if sqlite_version is not None:
        try:
            parts = tuple(int(part) for part in str(sqlite_version).split(".")[:2])
            supports_returning = parts >= (3, 35)
        except ValueError:
            supports_returning = True

    if supports_returning:
        returning = ", ".join(quote_identifier(col) for col in identity.key_columns)
        cursor = conn.execute(f"{base_sql} RETURNING {returning}", args)
        located = cursor.fetchall()
        if len(located) != 1:
            raise SqliteTransformError(
                f"Expected to locate exactly one row in '{table}' with key "
                f"{dict(zip(identity.key_columns, key_values))}; "
                f"located {len(located)} row(s)."
            )
        return len(located)

    cursor = conn.execute(base_sql, args)
    if cursor.rowcount != 1:
        raise SqliteTransformError(
            f"Expected to update exactly one row in '{table}' with key "
            f"{dict(zip(identity.key_columns, key_values))}; "
            f"rowcount={cursor.rowcount}."
        )
    return cursor.rowcount
