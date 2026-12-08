"""Helpers for selective export of SQLite generated columns.

The functions in this module deliberately work from the real SQLite schema.
SQLAlchemy's generic inspector knows about SQLite generated columns, but the
schema is re-read with ``PRAGMA table_xinfo`` so VIRTUAL/STORED is preserved.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple


# SQLite keywords which can safely be ignored while looking for column
# references.  Type names are included because they frequently occur in
# CAST(... AS TEXT) expressions.
_KEYWORDS = {
    "ABORT",
    "ACTION",
    "ADD",
    "AFTER",
    "ALL",
    "ALTER",
    "ALWAYS",
    "ANALYZE",
    "AND",
    "AS",
    "ASC",
    "ATTACH",
    "AUTOINCREMENT",
    "BEFORE",
    "BEGIN",
    "BETWEEN",
    "BLOB",
    "BY",
    "CASCADE",
    "CASE",
    "CAST",
    "CHECK",
    "COLLATE",
    "COLUMN",
    "COMMIT",
    "CONFLICT",
    "CONSTRAINT",
    "CREATE",
    "CROSS",
    "CURRENT_DATE",
    "CURRENT_TIME",
    "CURRENT_TIMESTAMP",
    "DATABASE",
    "DEFAULT",
    "DEFERRABLE",
    "DEFERRED",
    "DELETE",
    "DESC",
    "DETACH",
    "DISTINCT",
    "DO",
    "DROP",
    "EACH",
    "ELSE",
    "END",
    "ESCAPE",
    "EXCEPT",
    "EXCLUDE",
    "EXCLUSIVE",
    "EXISTS",
    "EXPLAIN",
    "FAIL",
    "FILTER",
    "FIRST",
    "FOLLOWING",
    "FOR",
    "FOREIGN",
    "FROM",
    "FULL",
    "GENERATED",
    "GLOB",
    "GROUP",
    "GROUPS",
    "HAVING",
    "IF",
    "IGNORE",
    "IMMEDIATE",
    "IN",
    "INDEX",
    "INDEXED",
    "INITIALLY",
    "INNER",
    "INSERT",
    "INSTEAD",
    "INT",
    "INTEGER",
    "INTERSECT",
    "INTO",
    "IS",
    "ISNULL",
    "JOIN",
    "KEY",
    "LAST",
    "LEFT",
    "LIKE",
    "LIMIT",
    "MATCH",
    "MATERIALIZED",
    "NATURAL",
    "NO",
    "NOT",
    "NOTHING",
    "NOTNULL",
    "NULL",
    "NULLS",
    "NUMERIC",
    "OF",
    "OFFSET",
    "ON",
    "OR",
    "ORDER",
    "OTHERS",
    "OUTER",
    "OVER",
    "PARTITION",
    "PLAN",
    "PRAGMA",
    "PRECEDING",
    "PRIMARY",
    "QUERY",
    "RAISE",
    "RANGE",
    "REAL",
    "RECURSIVE",
    "REFERENCES",
    "REGEXP",
    "REINDEX",
    "RELEASE",
    "RENAME",
    "REPLACE",
    "RESTRICT",
    "RETURNING",
    "RIGHT",
    "ROLLBACK",
    "ROW",
    "ROWS",
    "SAVEPOINT",
    "SELECT",
    "SET",
    "STORED",
    "TABLE",
    "TEMP",
    "TEMPORARY",
    "TEXT",
    "THEN",
    "TIES",
    "TO",
    "TRANSACTION",
    "TRIGGER",
    "UNBOUNDED",
    "UNION",
    "UNIQUE",
    "UPDATE",
    "USING",
    "VACUUM",
    "VALUES",
    "VIEW",
    "VIRTUAL",
    "WHEN",
    "WHERE",
    "WINDOW",
    "WITH",
    "WITHOUT",
}


_TOKEN_RE = re.compile(
    r"""
    (?P<space>\s+)
    |(?P<string>'(?:''|[^'])*')
    |(?P<qident>"(?:""|[^"])*"|`(?:``|[^`])*`|\[(?:[^\]]|\]\])*\])
    |(?P<number>
        (?:0[xX][0-9A-Fa-f]+)
        |(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?
    )
    |(?P<word>[A-Za-z_\u0080-￿][A-Za-z0-9_\u0080-￿$]*)
    |(?P<param>[:@$?][A-Za-z0-9_]*|\?)
    |(?P<punct>.)
    """,
    re.VERBOSE | re.DOTALL,
)


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    start: int
    end: int


def tokenize(expression: str) -> List[Token]:
    tokens = []
    for match in _TOKEN_RE.finditer(expression):
        kind = match.lastgroup
        if kind == "space":
            continue
        tokens.append(Token(kind, match.group(0), match.start(), match.end()))
    return tokens


def unquote_identifier(token: str) -> str:
    if token.startswith('"') and token.endswith('"'):
        return token[1:-1].replace('""', '"')
    if token.startswith("`") and token.endswith("`"):
        return token[1:-1].replace("``", "`")
    if token.startswith("[") and token.endswith("]"):
        return token[1:-1].replace("]]", "]")
    return token


def quote_identifier(name: str) -> str:
    return '"{}"'.format(name.replace('"', '""'))


def quote_literal(value: str) -> str:
    return "'{}'".format(value.replace("'", "''"))


def display_name(name: str) -> str:
    """A name as it should be shown in a diagnostic path."""
    if name and (re.search(r"\s", name) or name[0].isdigit()):
        return quote_identifier(name)
    return name


def _known_columns(columns: Iterable[str]) -> Dict[str, str]:
    return {name.casefold(): name for name in columns}


def referenced_columns(expression: str, known_columns: Iterable[str]) -> List[str]:
    """Return real column references from a SQLite expression.

    Single quoted strings and quoted words which do not name a column are
    literals, not references.  Bare identifiers followed by ``(`` are function
    names.  Unknown bare identifiers are ignored: SQLite will reject them when
    the table is created, and they are not dependencies of this table.
    """

    known = _known_columns(known_columns)
    tokens = tokenize(expression)
    found: List[str] = []
    seen: Set[str] = set()

    def add(name: str) -> None:
        if name not in seen:
            seen.add(name)
            found.append(name)

    for index, token in enumerate(tokens):
        if token.kind == "string":
            continue
        if token.kind == "qident":
            name = known.get(unquote_identifier(token.text).casefold())
            if name is not None:
                add(name)
            continue
        if token.kind != "word":
            continue
        lowered = token.text.casefold()
        if lowered in _KEYWORDS:
            continue
        # A word immediately followed by "(" is a function name.
        next_index = index + 1
        is_function = (
            next_index < len(tokens)
            and tokens[next_index].kind == "punct"
            and tokens[next_index].text == "("
        )
        if is_function:
            continue
        name = known.get(lowered)
        if name is not None:
            add(name)
    return found


def rewrite_column_references(
    expression: str,
    known_columns: Iterable[str],
    replacements: Dict[str, str],
) -> str:
    """Replace column references in an expression, leaving literals alone."""

    known = _known_columns(known_columns)
    tokens = tokenize(expression)
    pieces: List[str] = []
    cursor = 0
    for index, token in enumerate(tokens):
        name: Optional[str] = None
        if token.kind == "qident":
            candidate = known.get(unquote_identifier(token.text).casefold())
            if candidate is not None:
                name = candidate
        elif token.kind == "word":
            lowered = token.text.casefold()
            if lowered not in _KEYWORDS:
                next_index = index + 1
                is_function = (
                    next_index < len(tokens)
                    and tokens[next_index].kind == "punct"
                    and tokens[next_index].text == "("
                )
                if not is_function:
                    name = known.get(lowered)
        if name is not None and name in replacements:
            pieces.append(expression[cursor : token.start])
            pieces.append(replacements[name])
            cursor = token.end
    if cursor == 0:
        return expression
    pieces.append(expression[cursor:])
    return "".join(pieces)


@dataclass
class Column:
    name: str
    declared_type: str
    nullable: bool = True
    pk: int = 0
    generated: bool = False
    storage: Optional[str] = None  # "VIRTUAL" or "STORED"
    expression: Optional[str] = None
    hidden: bool = False

    @property
    def kind(self) -> str:
        if not self.generated:
            return "BASE"
        return self.storage or "VIRTUAL"


@dataclass
class TableSchema:
    name: str
    columns: List[Column]
    create_sql: Optional[str] = None

    @property
    def column_names(self) -> List[str]:
        return [column.name for column in self.columns]

    @property
    def column_map(self) -> Dict[str, Column]:
        return {column.name: column for column in self.columns}

    @property
    def base_columns(self) -> List[Column]:
        return [column for column in self.columns if not column.generated]

    @property
    def generated_columns(self) -> List[Column]:
        return [column for column in self.columns if column.generated]

    @property
    def primary_key(self) -> List[str]:
        ordered = sorted(
            (column for column in self.columns if column.pk),
            key=lambda column: column.pk,
        )
        if ordered:
            return [column.name for column in ordered]
        # A single INTEGER PRIMARY KEY is sometimes reported by xinfo as pk=1,
        # but if the parser could not see it fall back to SQLAlchemy's answer.
        return []


def _normalise_type(type_name: str) -> str:
    # SQLite reports "INT" for INTEGER in some pragma versions, and may
    # uppercase declared names.  Affinity matching is used only for
    # compatibility checks; the original spelling is kept for output.
    upper = re.sub(r"\s+", " ", type_name.strip().upper())
    if "(" in upper:
        upper = upper.split("(", 1)[0].strip()
    aliases = {
        "INT": "INTEGER",
        "CHAR": "TEXT",
        "CLOB": "TEXT",
        "VARCHAR": "TEXT",
        "NVARCHAR": "TEXT",
        "NCHAR": "TEXT",
        "DOUBLE": "REAL",
        "FLOAT": "REAL",
        "DECIMAL": "NUMERIC",
        "BOOLEAN": "NUMERIC",
        "DATE": "NUMERIC",
        "DATETIME": "NUMERIC",
    }
    return aliases.get(upper, upper)


def types_are_compatible(left: str, right: str) -> bool:
    return _normalise_type(left) == _normalise_type(right)


_GENERATED_RE = re.compile(
    r"\bGENERATED\s+ALWAYS\s+AS\s*(\()", re.IGNORECASE | re.DOTALL
)
_AS_RE = re.compile(r"\bAS\s*(\()", re.IGNORECASE | re.DOTALL)


def _matching_paren(sql: str, open_index: int) -> int:
    depth = 0
    in_string = False
    in_identifier = False
    index = open_index
    while index < len(sql):
        char = sql[index]
        if in_string:
            if char == "'":
                if index + 1 < len(sql) and sql[index + 1] == "'":
                    index += 2
                    continue
                in_string = False
            index += 1
            continue
        if in_identifier:
            if char == '"':
                if index + 1 < len(sql) and sql[index + 1] == '"':
                    index += 2
                    continue
                in_identifier = False
            index += 1
            continue
        if char == "'":
            in_string = True
        elif char == '"':
            in_identifier = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    raise ValueError("Unbalanced parentheses in CREATE TABLE statement")


def _split_top_level(value: str, delimiter: str = ",") -> List[str]:
    parts = []
    start = 0
    depth = 0
    in_string = False
    in_identifier = False
    index = 0
    while index < len(value):
        char = value[index]
        if in_string:
            if char == "'":
                if index + 1 < len(value) and value[index + 1] == "'":
                    index += 2
                    continue
                in_string = False
            index += 1
            continue
        if in_identifier:
            if char == '"':
                if index + 1 < len(value) and value[index + 1] == '"':
                    index += 2
                    continue
                in_identifier = False
            index += 1
            continue
        if char == "'":
            in_string = True
        elif char == '"':
            in_identifier = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == delimiter and depth == 0:
            parts.append(value[start:index].strip())
            start = index + 1
        index += 1
    parts.append(value[start:].strip())
    return parts


_CONSTRAINT_WORDS = {
    "CONSTRAINT",
    "PRIMARY",
    "NOT",
    "UNIQUE",
    "CHECK",
    "DEFAULT",
    "REFERENCES",
    "COLLATE",
    "GENERATED",
    "AS",
}


def _leading_identifier(definition: str) -> Tuple[str, int]:
    match = re.match(r"\s*", definition)
    start = match.end() if match else 0
    if start >= len(definition):
        raise ValueError("Empty column definition")
    char = definition[start]
    if char in ('"', "`", "["):
        close = {'"': '"', "`": "`", "[": "]"}[char]
        index = start + 1
        while index < len(definition):
            if definition[index] == close:
                if (
                    close != "]"
                    and index + 1 < len(definition)
                    and definition[index + 1] == close
                ):
                    index += 2
                    continue
                return unquote_identifier(definition[start : index + 1]), index + 1
            index += 1
        raise ValueError("Unterminated quoted identifier")
    match = re.match(r"[A-Za-z_\u0080-￿][A-Za-z0-9_\u0080-￿$]*", definition[start:])
    if not match:
        raise ValueError("Could not find column name")
    return match.group(0), start + match.end()


def parse_create_table(sql: str) -> Tuple[Dict[str, dict], List[str]]:
    """Parse SQLite CREATE TABLE column declarations.

    Returns ``(definitions, table_primary_key)``.  Constraint definitions are
    ignored for columns.  The parser intentionally leaves CHECK expressions
    untouched; only generated expressions are extracted.
    """

    open_index = sql.find("(")
    if open_index == -1:
        raise ValueError("No column list in CREATE TABLE statement")
    close_index = _matching_paren(sql, open_index)
    body = sql[open_index + 1 : close_index]
    definitions: Dict[str, dict] = {}
    table_pk: List[str] = []
    for definition in _split_top_level(body):
        if not definition:
            continue
        first_match = re.match(
            r'\s*(?P<word>[A-Za-z_]+)\b', definition, re.IGNORECASE
        )
        first_word = first_match.group("word").upper() if first_match else ""
        if first_word in {
            "CONSTRAINT",
            "PRIMARY",
            "UNIQUE",
            "CHECK",
            "FOREIGN",
        }:
            if first_word == "PRIMARY":
                pk_match = re.search(
                    r"PRIMARY\s+KEY\s*\(([^)]*)\)", definition, re.IGNORECASE
                )
                if pk_match:
                    table_pk = [
                        unquote_identifier(part.strip())
                        for part in _split_top_level(pk_match.group(1))
                        if part.strip()
                    ]
            continue
        name, offset = _leading_identifier(definition)
        rest = definition[offset:]
        generated_match = _GENERATED_RE.search(rest)
        if generated_match is None:
            # SQLite also accepts the short "AS (...)" generated syntax.
            as_match = _AS_RE.search(rest)
            if as_match and not re.search(r"\bDEFAULT\b", rest[: as_match.start()], re.IGNORECASE):
                generated_match = as_match
        if generated_match:
            open_at = offset + generated_match.start(1)
            close_at = _matching_paren(definition, open_at)
            expression = definition[open_at + 1 : close_at].strip()
            tail = definition[close_at + 1 :]
            storage = "STORED" if re.search(r"\bSTORED\b", tail, re.IGNORECASE) else "VIRTUAL"
            type_end = offset + generated_match.start()
            declared_type = rest[: generated_match.start()].strip()
            declared_type = re.sub(
                r"\bGENERATED\b.*$", "", declared_type, flags=re.IGNORECASE
            ).strip()
            definitions[name] = {
                "declared_type": declared_type,
                "generated": True,
                "storage": storage,
                "expression": expression,
            }
            continue
        # Type is everything before the first constraint keyword.  Type names
        # can be multi-word (DOUBLE PRECISION) and can contain parentheses.
        tokens = tokenize(rest)
        type_end = len(rest)
        depth = 0
        for token in tokens:
            if token.kind == "punct" and token.text == "(":
                depth += 1
            elif token.kind == "punct" and token.text == ")":
                depth = max(0, depth - 1)
            elif (
                depth == 0
                and token.kind == "word"
                and token.text.upper() in _CONSTRAINT_WORDS
            ):
                type_end = token.start
                break
        declared_type = rest[:type_end].strip()
        # Remove trailing comma, just in case.
        declared_type = declared_type.rstrip(",").strip()
        definitions[name] = {
            "declared_type": declared_type,
            "generated": False,
            "storage": None,
            "expression": None,
        }
        inline_pk = re.search(
            r"\bPRIMARY\s+KEY\b", rest[type_end:], re.IGNORECASE
        )
        if inline_pk:
            definitions[name]["pk"] = 1
    return definitions, table_pk


def _raw_sqlite_connection(connection):
    if isinstance(connection, sqlite3.Connection):
        return connection
    driver_connection = getattr(connection, "driver_connection", None)
    if driver_connection is not None and hasattr(driver_connection, "cursor"):
        return driver_connection
    raw = getattr(connection, "connection", None)
    if raw is not None and hasattr(raw, "cursor"):
        return raw
    return connection


def read_table_schema(connection, table_name: str) -> TableSchema:
    """Read a SQLite table schema, including generated expressions."""

    raw_connection = _raw_sqlite_connection(connection)
    cursor = raw_connection.cursor()
    try:
        cursor.execute("PRAGMA table_xinfo({})".format(quote_identifier(table_name)))
        xinfo_rows = cursor.fetchall()
        cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        )
        master_row = cursor.fetchone()
    finally:
        cursor.close()
    if not xinfo_rows:
        raise ValueError("Table {!r} does not exist".format(table_name))
    create_sql = master_row[0] if master_row else None
    parsed, table_pk = ({}, [])
    if create_sql:
        try:
            parsed, table_pk = parse_create_table(create_sql)
        except ValueError:
            parsed, table_pk = ({}, [])

    columns: List[Column] = []
    for row in xinfo_rows:
        cid, name, declared_type, notnull, default, pk, hidden = row[:7]
        definition = parsed.get(name, {})
        generated = bool(definition.get("generated")) or hidden in (2, 3)
        storage = definition.get("storage")
        if storage is None and hidden == 3:
            storage = "STORED"
        if storage is None and hidden == 2:
            storage = "VIRTUAL"
        expression = definition.get("expression")
        if generated and expression is None:
            # SQLAlchemy can parse a wider range of SQLite DDL than our small
            # parser.  This is a fallback rather than the primary path.
            expression = _reflect_expression(connection, table_name, name)
        if expression is None and generated:
            raise ValueError(
                "Could not read generated expression for {}.{}".format(
                    table_name, name
                )
            )
        pk_value = int(pk or 0)
        if not pk_value and definition.get("pk"):
            pk_value = int(definition["pk"])
        columns.append(
            Column(
                name=name,
                declared_type=definition.get("declared_type") or declared_type,
                nullable=not bool(notnull),
                pk=pk_value,
                generated=generated,
                storage=storage if generated else None,
                expression=expression,
                hidden=hidden in (1, 2, 3),
            )
        )
    if not any(column.pk for column in columns) and table_pk:
        for position, name in enumerate(table_pk, 1):
            for column in columns:
                if column.name == name:
                    column.pk = position
    return TableSchema(table_name, columns, create_sql)


def _reflect_expression(connection, table_name: str, column_name: str) -> Optional[str]:
    try:
        from sqlalchemy import inspect as sqlalchemy_inspect

        inspector = sqlalchemy_inspect(connection)
        for column in inspector.get_columns(table_name):
            if column["name"] == column_name and column.get("computed"):
                return column["computed"].get("sqltext")
    except Exception:
        return None
    return None


def dependency_graph(schema: TableSchema) -> Dict[str, List[str]]:
    known = schema.column_names
    graph: Dict[str, List[str]] = {}
    for column in schema.columns:
        if column.generated:
            graph[column.name] = referenced_columns(column.expression or "", known)
        else:
            graph[column.name] = []
    return graph


def closure_paths(
    graph: Dict[str, List[str]],
    roots: Iterable[str],
    approved: Set[str],
    column_names: Optional[Iterable[str]] = None,
) -> Tuple[Set[str], List[List[str]]]:
    """Follow approved dependencies from ``roots``.

    Returns ``(included_columns, frozen_paths)``.  A frozen path is the actual
    path from a selected column to the first dependency which was not
    approved.  Traversal stops at that dependency.
    """

    approved = set(approved)
    included: Set[str] = set()
    frozen: List[List[str]] = []
    queue: List[Tuple[str, List[str]]] = []

    def is_known(name: str) -> bool:
        return column_names is None or name in set(column_names)

    for root in roots:
        if is_known(root):
            included.add(root)
            queue.append((root, [root]))
    # Breadth-first traversal makes each reported path a shortest actual path.
    while queue:
        current, path = queue.pop(0)
        for dependency in graph.get(current, []):
            if dependency in path:
                # A real cycle would be refused by SQLite.  Do not recurse
                # forever while still reporting the offending dependency.
                frozen.append(path + [dependency])
                continue
            if dependency not in approved:
                frozen.append(path + [dependency])
                continue
            if dependency not in included:
                included.add(dependency)
            queue.append((dependency, path + [dependency]))
    return included, frozen


def format_path(path: Sequence[str], prefix: Optional[str] = None) -> str:
    rendered = " -> ".join(display_name(part) for part in path)
    if prefix:
        return "{}: {}".format(prefix, rendered)
    return rendered


def create_table_sql(
    table_name: str,
    columns: Sequence[Column],
    include_generated: bool = True,
) -> str:
    definitions: List[str] = []
    pk_columns = [column for column in columns if column.pk]
    for column in columns:
        definition = "{} {}".format(
            quote_identifier(column.name),
            column.declared_type or "TEXT",
        )
        if column.generated and include_generated:
            definition += " GENERATED ALWAYS AS ({}) {}".format(
                column.expression,
                column.storage or "VIRTUAL",
            )
        elif column.pk and len(pk_columns) == 1:
            definition += " PRIMARY KEY"
        definitions.append(definition)
    if len(pk_columns) > 1:
        definitions.append(
            "PRIMARY KEY({})".format(
                ", ".join(quote_identifier(column.name) for column in pk_columns)
            )
        )
    return "CREATE TABLE {} (\n   {}\n)".format(
        quote_identifier(table_name), ",\n   ".join(definitions)
    )


def insert_rows(
    destination: sqlite3.Connection,
    table_name: str,
    base_columns: Sequence[str],
    rows: Iterable[Sequence],
) -> int:
    if base_columns:
        sql = "INSERT INTO {} ({}) VALUES ({})".format(
            quote_identifier(table_name),
            ", ".join(quote_identifier(name) for name in base_columns),
            ", ".join("?" for _ in base_columns),
        )
    else:
        sql = "INSERT INTO {} DEFAULT VALUES".format(quote_identifier(table_name))
    count = 0
    for row in rows:
        destination.execute(sql, tuple(row))
        count += 1
    return count
