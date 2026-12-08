"""Merge aligned SQLite inventories into one editable generated-column table."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import generated


class MergeError(Exception):
    pass


@dataclass
class MergeSource:
    code: str
    path: str
    table: str
    requested: Optional[List[str]] = None
    approved: Optional[List[str]] = None


@dataclass
class PreparedSource:
    source: MergeSource
    schema: generated.TableSchema
    approved: Set[str]
    included: Set[str]


def _codes_compatible(left: str, right: str) -> bool:
    return generated.types_are_compatible(left, right)


def _source_code_literal(code: str) -> str:
    return generated.quote_literal(code)


def _case_expression(
    source_code_column: str,
    branches: Sequence[Tuple[str, str]],
    fallback: str = "NULL",
) -> str:
    pieces = ["CASE {}".format(generated.quote_identifier(source_code_column))]
    for code, expression in branches:
        pieces.append(
            "WHEN {} THEN ({})".format(_source_code_literal(code), expression)
        )
    pieces.append("ELSE {}".format(fallback))
    pieces.append("END")
    return " ".join(pieces)


def _find_cycle(graph: Dict[str, List[str]]) -> Optional[List[str]]:
    visiting: Set[str] = set()
    visited: Set[str] = set()
    stack: List[str] = []

    def visit(node: str) -> Optional[List[str]]:
        if node in visited:
            return None
        if node in visiting:
            index = stack.index(node)
            return stack[index:] + [node]
        visiting.add(node)
        stack.append(node)
        for dependency in graph.get(node, []):
            if dependency not in graph:
                continue
            result = visit(dependency)
            if result is not None:
                return result
        stack.pop()
        visiting.remove(node)
        visited.add(node)
        return None

    for node in graph:
        result = visit(node)
        if result is not None:
            return result
    return None


def _cast_expression(expression: str, declared_type: str) -> str:
    """Inline a generated expression while preserving SQLite affinity.

    Reading a generated column applies its declared affinity.  A simple
    textual substitution would lose that step, which matters for expressions
    using ``typeof()`` or ``length()``.  A CAST reproduces the affinity of the
    original column for the INTEGER/TEXT declarations supported here.
    """

    if not declared_type:
        return "({})".format(expression)
    return "CAST(({}) AS {})".format(expression, declared_type)


def prepare_sources(sources: Sequence[MergeSource]) -> List[PreparedSource]:
    prepared = []
    for source in sources:
        connection = sqlite3.connect(source.path)
        try:
            schema = generated.read_table_schema(connection, source.table)
        except ValueError as ex:
            raise MergeError("{}: {}".format(source.code, ex))
        finally:
            connection.close()
        if source.requested:
            requested = list(source.requested)
            # An explicit request is always approved by its caller.
            approved = set(source.approved or []) | set(requested)
        elif source.approved:
            requested = [
                column.name
                for column in schema.columns
                if column.name in set(source.approved)
            ]
            approved = set(source.approved)
        else:
            raise MergeError(
                "Source {} must specify requested columns or --allow columns".format(
                    source.code
                )
            )
        graph = generated.dependency_graph(schema)
        included, frozen = generated.closure_paths(
            graph, requested, approved, schema.column_names
        )
        if frozen:
            messages = [
                generated.format_path(path, prefix=source.code)
                for path in frozen
            ]
            raise MergeError(
                "Refusing to merge source {}; missing dependency approval:\n{}".format(
                    source.code, "\n".join(messages)
                )
            )
        prepared.append(
            PreparedSource(
                source=source, schema=schema, approved=approved, included=included
            )
        )
    return prepared


def _validate_and_build(
    prepared: Sequence[PreparedSource],
    source_code_column: str,
):
    all_columns: List[str] = []
    seen = set()
    for item in prepared:
        for column in item.schema.columns:
            if column.name in item.included and column.name not in seen:
                seen.add(column.name)
                all_columns.append(column.name)
    # Keep column order from the first source, then any extras from later
    # sources in their own order.
    if prepared:
        first_names = prepared[0].schema.column_names
        all_columns = [name for name in first_names if name in seen] + [
            name for name in all_columns if name not in first_names
        ]

    if source_code_column in seen:
        raise MergeError(
            "Source code column {!r} collides with an existing column".format(
                source_code_column
            )
        )

    column_defs: Dict[str, generated.Column] = {}
    generated_columns: List[str] = []
    for item in prepared:
        missing_source = [
            name for name in all_columns if name not in item.schema.column_map
        ]
        if missing_source:
            raise MergeError(
                "Source {} does not contain column{} {}".format(
                    item.source.code,
                    "" if len(missing_source) == 1 else "s",
                    ", ".join(generated.display_name(n) for n in missing_source),
                )
            )
        missing_permission = [
            name for name in all_columns if name not in item.included
        ]
        if missing_permission:
            raise MergeError(
                "Source {} has not approved column{} {}".format(
                    item.source.code,
                    "" if len(missing_permission) == 1 else "s",
                    ", ".join(generated.display_name(n) for n in missing_permission),
                )
            )
        for name in all_columns:
            column = item.schema.column_map[name]
            if name not in column_defs:
                column_defs[name] = column
                if column.generated:
                    generated_columns.append(name)
            else:
                existing = column_defs[name]
                if existing.generated != column.generated:
                    raise MergeError(
                        "Column {} is generated in some sources and not others".format(
                            generated.display_name(name)
                        )
                    )
                if not _codes_compatible(
                    existing.declared_type, column.declared_type
                ):
                    raise MergeError(
                        "Column {} has incompatible declared types: {} and {}".format(
                            generated.display_name(name),
                            existing.declared_type,
                            column.declared_type,
                        )
                    )
                if column.generated and existing.storage != column.storage:
                    raise MergeError(
                        "Column {} has incompatible storage classes: {} and {}".format(
                            generated.display_name(name),
                            existing.storage,
                            column.storage,
                        )
                    )
    return all_columns, column_defs, generated_columns


def build_merge(
    prepared: Sequence[PreparedSource],
    source_code_column: str = "source",
    primary_key: str = "id",
) -> Dict[str, object]:
    all_columns, column_defs, generated_columns = _validate_and_build(
        prepared, source_code_column
    )
    existing_names = set(all_columns) | {source_code_column}
    for item in prepared:
        existing_names.add(item.source.code)

    # Per-source expressions for each generated column.
    source_expressions: Dict[str, Dict[str, str]] = {
        name: {} for name in generated_columns
    }
    for item in prepared:
        for name in generated_columns:
            source_expressions[name][item.source.code] = (
                item.schema.column_map[name].expression
            )

    public_expressions: Dict[str, str] = {}
    for name in generated_columns:
        branches = []
        for item in prepared:
            expression = source_expressions[name][item.source.code]
            branches.append((item.source.code, expression))
        public_expressions[name] = _case_expression(
            source_code_column, branches
        )

    known = set(all_columns) | set(generated_columns)

    def references(expression: str) -> List[str]:
        return [
            dependency
            for dependency in generated.referenced_columns(expression, known)
            if dependency in generated_columns
        ]

    public_branches: Dict[str, Dict[str, str]] = {
        name: {
            item.source.code: source_expressions[name][item.source.code]
            for item in prepared
        }
        for name in generated_columns
    }

    def public_expression(name: str) -> str:
        return _case_expression(
            source_code_column,
            [
                (item.source.code, public_branches[name][item.source.code])
                for item in prepared
            ],
        )

    # Break merged cycles by inlining one side of an offending edge inside the
    # branch which consumes it.  This is exactly the per-source formula, and
    # the CAST preserves the referenced column's declared affinity.  Prefer
    # branches which do not feed a typeof() check, so the original type
    # semantics are untouched (notably A's typeof(gross) in the sample).
    for _ in range(len(generated_columns) * 2 + 1):
        graph = {
            name: sorted(set(
                dependency
                for expression in public_branches[name].values()
                for dependency in references(expression)
            ))
            for name in generated_columns
        }
        cycle = _find_cycle(graph)
        if cycle is None:
            break
        candidates = []
        for left, right in zip(cycle, cycle[1:]):
            if left not in generated_columns or right not in generated_columns:
                continue
            affected = [
                item.source.code
                for item in prepared
                if right in references(public_branches[left][item.source.code])
            ]
            if not affected:
                continue
            typeof_branches = sum(
                1
                for code in affected
                if re.search(
                    r"\btypeof\s*\(",
                    public_branches[left][code],
                    re.IGNORECASE,
                )
            )
            candidates.append(
                (typeof_branches, len(affected), left, right, affected)
            )
        if not candidates:
            raise MergeError(
                "Merged generated-column cycle: {}".format(
                    " -> ".join(generated.display_name(part) for part in cycle)
                )
            )
        _, _, left, right, affected = min(candidates)
        replacement_type = column_defs[right].declared_type
        for code in affected:
            replacement = _cast_expression(
                public_branches[right][code], replacement_type
            )
            public_branches[left][code] = generated.rewrite_column_references(
                public_branches[left][code],
                known,
                {right: replacement},
            )
    else:
        raise MergeError("Could not resolve merged generated-column cycles")

    public_expressions = {
        name: public_expression(name) for name in generated_columns
    }

    # Collect target columns and definitions.  Column order follows the first
    # source.  There are no extra public columns: every target generated
    # column corresponds to an original inventory column.
    target_columns: List[generated.Column] = []
    for name in all_columns:
        column = column_defs[name]
        if name in generated_columns:
            column = generated.Column(
                name=column.name,
                declared_type=column.declared_type,
                nullable=column.nullable,
                pk=column.pk,
                generated=True,
                storage=column.storage,
                expression=public_expressions[name],
            )
        target_columns.append(column)

    return {
        "all_columns": all_columns,
        "column_defs": column_defs,
        "generated_columns": generated_columns,
        "helper_columns": [],
        "public_expressions": public_expressions,
        "target_columns": target_columns,
        "source_code_column": source_code_column,
        "primary_key": primary_key,
        "prepared": prepared,
    }


def create_target(
    connections: Dict[str, sqlite3.Connection],
    target: sqlite3.Connection,
    built: Dict[str, object],
    table_name: str,
) -> None:
    all_columns = built["all_columns"]
    generated_columns = set(built["generated_columns"])
    source_code_column = built["source_code_column"]
    primary_key = built["primary_key"]
    prepared = built["prepared"]
    target_columns = built["target_columns"]

    if primary_key not in all_columns:
        raise MergeError(
            "Primary key column {!r} is not present in every source".format(
                primary_key
            )
        )
    if primary_key in generated_columns:
        raise MergeError("Generated columns cannot be part of the primary key")

    defs = []
    source_mode = {}
    for item in prepared:
        source_mode[item.source.code] = item
    source_column = generated.Column(
        name=source_code_column,
        declared_type="TEXT",
        nullable=False,
        pk=1,
    )
    pk_column = built["column_defs"][primary_key]
    pk_column.pk = 2

    ordered = [source_column]
    for column in target_columns:
        if column.name == primary_key:
            column.pk = 2
        ordered.append(column)

    definition_sql = generated.create_table_sql(table_name, ordered)

    target.execute(definition_sql)
    for item in prepared:
        code = item.source.code
        columns = []
        select_parts = []
        for name in all_columns:
            if name in generated_columns:
                continue
            columns.append(name)
            select_parts.append(
                "{}".format(generated.quote_identifier(name))
            )
        parameters = []
        insert_columns = [source_code_column] + columns
        placeholders = ["?"] + ["?" for _ in columns]
        for row in connections[code].execute(
            "SELECT {} FROM {}".format(
                ", ".join(select_parts),
                generated.quote_identifier(item.source.table),
            )
        ):
            target.execute(
                "INSERT INTO {} ({}) VALUES ({})".format(
                    generated.quote_identifier(table_name),
                    ", ".join(
                        generated.quote_identifier(name)
                        for name in insert_columns
                    ),
                    ", ".join(placeholders),
                ),
                (code,) + tuple(row),
            )
    target.commit()


def _parse_source_spec(value: str) -> MergeSource:
    """Parse ``CODE=PATH:TABLE[::COL,...]`` source specifications.

    ``:TABLE`` defaults to the source file's basename without its extension.
    Columns after ``::`` are the requested columns; approval is supplied
    separately with ``--allow CODE COLUMNS``.
    """

    if "=" not in value:
        raise MergeError(
            "Source must be CODE=PATH:TABLE, got {!r}".format(value)
        )
    code, rest = value.split("=", 1)
    code = code.strip()
    if not code:
        raise MergeError("Source code cannot be empty")
    requested = None
    if "::" in rest:
        rest, requested_part = rest.split("::", 1)
        requested = [
            part.strip()
            for part in requested_part.split(",")
            if part.strip()
        ]
    if ":" in rest:
        path, table = rest.rsplit(":", 1)
    else:
        path, table = rest, None
    path = path.strip()
    if not path:
        raise MergeError("Source {} has no path".format(code))
    if table is None or not table.strip():
        base = path.rsplit("/", 1)[-1]
        table = base.rsplit(".", 1)[0] if "." in base else base
    return MergeSource(
        code=code,
        path=path,
        table=table.strip(),
        requested=requested,
    )


def merge_sources(
    target_path: str,
    sources: Sequence[MergeSource],
    table_name: str = "merged",
    source_code_column: str = "source",
    primary_key: str = "id",
) -> Dict[str, object]:
    if not sources:
        raise MergeError("At least one --source is required")
    codes = [source.code for source in sources]
    if len(set(codes)) != len(codes):
        raise MergeError("Source codes must be unique")
    prepared = prepare_sources(sources)
    built = build_merge(prepared, source_code_column, primary_key)
    connections = {}
    for source in sources:
        connections[source.code] = sqlite3.connect(source.path)
    target = sqlite3.connect(target_path)
    try:
        if target.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone():
            raise MergeError(
                "Target table {!r} already exists".format(table_name)
            )
        create_target(connections, target, built, table_name)
    finally:
        target.close()
        for connection in connections.values():
            connection.close()
    return built
