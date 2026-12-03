# -*- coding: utf-8; -*-
#
# Licensed to CRATE Technology GmbH ("Crate") under one or more contributor
# license agreements.  See the NOTICE file distributed with this work for
# additional information regarding copyright ownership.  Crate licenses
# this file to you under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.  You may
# obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.  See the
# License for the specific language governing permissions and limitations
# under the License.
#
# However, if you have executed another commercial license agreement
# with Crate these terms will supersede the license and you may use the
# software solely pursuant to the terms of the relevant commercial agreement.

"""
Batch conversion of pyformat-style named-parameter SQL into the limited,
typed positional parameter slots accepted by the Crate wire protocol.

The conversion is a *planning* step: nothing is sent over the wire.  A
:class:`BatchPlan` can therefore be inspected and verified before any request
is issued.

Only genuine ``%(name)s`` placeholder positions are considered.  Look-alike
text inside single-quoted string literals, double-quoted quoted identifiers
and SQL comments (``--`` line comments and ``/* ... */`` block comments) is
scanned but never treated as a placeholder, and every non-placeholder byte
of the original statement is preserved in the rewritten output.

Slot sharing rules
------------------

* Bindings of the same original parameter name always share one slot
  (including repeated placeholder positions inside one statement).
* Bindings of different names share a slot only when, for *every* row of the
  request, they carry the same approved type, the same resolved type and an
  equal value.  ``None`` is a first-class type (``NoneType``), so a typed
  null never merges into a slot holding a non-null value.
* Statements of one transaction reserve one shared group of typed slots:
  statements reusing the same slot number must bind it through the same
  original-parameter specification.
"""

import typing as t
from dataclasses import dataclass, field

from .exceptions import ProgrammingError

_NAMED_PARAM_PREFIX = "%("
_NAMED_PARAM_SUFFIX = ")s"


class _ScanState:
    """Scanner states while walking the raw bytes of an SQL statement."""

    NORMAL = "normal"
    LINE_COMMENT = "line_comment"
    BLOCK_COMMENT = "block_comment"
    STRING = "string"
    QUOTED_IDENTIFIER = "quoted_identifier"


@dataclass
class Placeholder:
    """A genuine ``%(name)s`` placeholder position inside an SQL statement."""

    name: str
    start: int
    end: int
    ordinal: int


@dataclass(frozen=True)
class TypedValue:
    """A parameter value paired with its resolved type.

    ``None`` keeps its own type (``NoneType``); it is treated as a distinct
    type rather than an untyped absence.
    """

    value: t.Any
    type_name: str


@dataclass(frozen=True)
class TypedParam:
    """One scheduled parameter name with its approved wire type."""

    name: str
    type_name: str


@dataclass
class Binding:
    """One genuine placeholder occurrence bound for a specific statement."""

    binding_id: int
    statement_index: int
    ordinal: int
    name: str
    local_slot: int
    approved_type: str


@dataclass
class StatementPlan:
    """The scanned structure of one statement in a business segment."""

    index: int
    original_sql: str
    placeholders: t.List[Placeholder]
    slot_for_name: t.Dict[str, int]
    slot_types: t.Dict[int, str]


@dataclass
class BoundRow:
    """One parameter row resolved against every statement of a segment."""

    index: int
    row: t.Dict[str, t.Any]
    values: t.Dict[str, TypedValue]
    bindings: t.List[Binding]


@dataclass
class RejectedRow:
    """A row that cannot fit into the slot limit even on its own.

    ``location`` points at the original placeholder position that would
    exceed the limit, so the caller can decide without any request having
    been sent.
    """

    row_index: int
    row: t.Dict[str, t.Any]
    required_slots: int
    slot_limit: int
    param_name: str
    location: t.Dict[str, int]
    message: str


@dataclass
class StatementRequest:
    """One statement as it goes onto the wire inside a batch request."""

    index: int
    sql: str
    bulk_args: t.List[t.List[t.Any]]


@dataclass
class BatchRequest:
    """A minimal, jointly-bindable unit ready for one wire request."""

    statements: t.List[StatementRequest]
    rows: t.List[BoundRow]
    slot_types: t.Dict[int, str]

    def payloads(
        self,
    ) -> t.List[t.Tuple[str, t.Optional[t.List[t.Any]], t.List[t.List[t.Any]]]]:
        """Return ``(stmt, args, bulk_args)`` triples for each statement.

        A statement without placeholders carries no parameters.  Each
        positional list is ordered by slot number and holds the actual
        received value for every row, in business order.
        """
        return [
            (request.sql, None, request.bulk_args)
            for request in self.statements
        ]


@dataclass
class BatchPlan:
    """The full, verifiable conversion result for one business segment."""

    requests: t.List[BatchRequest] = field(default_factory=list)
    rejected: t.Optional[RejectedRow] = None

    @property
    def sendable(self) -> bool:
        """``True`` when every row fits into the slot limit."""
        return self.rejected is None and bool(self.requests)


class _UnionFind:
    """Small union-find structure over binding ids."""

    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, node: int) -> int:
        while self.parent[node] != node:
            self.parent[node] = self.parent[self.parent[node]]
            node = self.parent[node]
        return node

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root

    def roots(self) -> t.Set[int]:
        return {self.find(node) for node in range(len(self.parent))}


def _type_name(value: t.Any) -> str:
    return type(value).__name__


def _same_typed_value(left: TypedValue, right: TypedValue) -> bool:
    """Equality on the real binding: resolved type first, then value.

    Values with exotic ``__eq__`` implementations (e.g. array-like objects)
    fall back to identity instead of raising.
    """
    if left.type_name != right.type_name:
        return False
    if left.value is None and right.value is None:
        return True
    try:
        return bool(left.value == right.value)
    except Exception:  # pragma: no cover - defensive, value type dependent
        return left.value is right.value


def scan_placeholders(sql: str) -> t.List[Placeholder]:
    """Scan ``sql`` and return its genuine placeholder positions.

    The scan honours SQL string literals (``'...'`` with doubled-quote
    escaping), quoted identifiers (``"..."``), ``--`` line comments and
    ``/* ... */`` block comments, including nested block comments.  Text in
    any of those regions is never matched as a placeholder.
    """
    placeholders: t.List[Placeholder] = []
    state = _ScanState.NORMAL
    length = len(sql)
    ordinal = 0
    position = 0
    while position < length:
        char = sql[position]
        if state == _ScanState.NORMAL:
            if sql.startswith("--", position):
                state = _ScanState.LINE_COMMENT
                position += 2
                continue
            if sql.startswith("/*", position):
                state = _ScanState.BLOCK_COMMENT
                position += 2
                continue
            if char == "'":
                state = _ScanState.STRING
                position += 1
                continue
            if char == '"':
                state = _ScanState.QUOTED_IDENTIFIER
                position += 1
                continue
            if sql.startswith(_NAMED_PARAM_PREFIX, position):
                close = sql.find(_NAMED_PARAM_SUFFIX, position + 2)
                if close == -1:
                    raise ProgrammingError(
                        f"Unterminated named parameter at position {position}"
                    )
                name = sql[position + 2 : close]
                if not name:
                    raise ProgrammingError(
                        f"Empty named parameter at position {position}"
                    )
                ordinal += 1
                placeholders.append(
                    Placeholder(
                        name=name,
                        start=position,
                        end=close + len(_NAMED_PARAM_SUFFIX),
                        ordinal=ordinal,
                    )
                )
                position = close + len(_NAMED_PARAM_SUFFIX)
                continue
            position += 1
        elif state == _ScanState.LINE_COMMENT:
            if char == "\n":
                state = _ScanState.NORMAL
            position += 1
        elif state == _ScanState.BLOCK_COMMENT:
            if sql.startswith("/*", position):
                position += 2
                continue
            if sql.startswith("*/", position):
                state = _ScanState.NORMAL
                position += 2
                continue
            position += 1
        else:
            quote = "'" if state == _ScanState.STRING else '"'
            if char == quote:
                if position + 1 < length and sql[position + 1] == quote:
                    position += 2
                    continue
                state = _ScanState.NORMAL
            position += 1
    if state in (_ScanState.STRING, _ScanState.QUOTED_IDENTIFIER):
        raise ProgrammingError("Unterminated quoted region in SQL statement")
    if state == _ScanState.BLOCK_COMMENT:
        raise ProgrammingError("Unterminated block comment in SQL statement")
    return placeholders


def rewrite_sql(
    sql: str,
    placeholders: t.Sequence[Placeholder],
    marker_for_ordinal: t.Dict[int, int],
) -> str:
    """Rewrite genuine placeholder spans to ``$slot`` markers.

    Every other byte of ``sql`` is preserved exactly.
    """
    parts: t.List[str] = []
    cursor = 0
    for placeholder in placeholders:
        parts.append(sql[cursor : placeholder.start])
        parts.append(f"${marker_for_ordinal[placeholder.ordinal]}")
        cursor = placeholder.end
    parts.append(sql[cursor:])
    return "".join(parts)


def plan_statement(
    index: int,
    sql: str,
    typed_params: t.Sequence[TypedParam],
) -> StatementPlan:
    """Scan and convert one statement without looking at any row values."""
    placeholders = scan_placeholders(sql)
    approved = {param.name: param.type_name for param in typed_params}

    slot_for_name: t.Dict[str, int] = {}
    slot_types: t.Dict[int, str] = {}
    next_slot = 1
    for placeholder in placeholders:
        name = placeholder.name
        if name not in approved:
            raise ProgrammingError(
                f"Named parameter '{name}' has no approved parameter type"
            )
        if name not in slot_for_name:
            slot_for_name[name] = next_slot
            slot_types[next_slot] = approved[name]
            next_slot += 1

    return StatementPlan(
        index=index,
        original_sql=sql,
        placeholders=placeholders,
        slot_for_name=slot_for_name,
        slot_types=slot_types,
    )


def _validate_schedule(
    statements: t.Sequence[StatementPlan],
) -> None:
    """Reject schedules that cannot share one transaction-wide slot group.

    The same original parameter name is one real binding, so its approved
    type must be identical in every statement that references it.  Slot-level
    type consistency is additionally guaranteed at planning time: two
    bindings only merge into one slot when their approved types match.
    """
    types_by_name: t.Dict[str, t.Set[str]] = {}
    for statement in statements:
        for name, slot in statement.slot_for_name.items():
            approved = statement.slot_types[slot]
            types_by_name.setdefault(name, set()).add(approved)

    for name, approved_types in types_by_name.items():
        if len(approved_types) > 1:
            raise ProgrammingError(
                f"Named parameter '{name}' is scheduled with incompatible "
                f"approved types across statements: {sorted(approved_types)}"
            )


def _bind_row(
    row_index: int,
    raw_row: t.Any,
    statements: t.Sequence[StatementPlan],
    bindings_template: t.List[Binding],
) -> BoundRow:
    """Bind one row to every statement, enforcing approved types per name."""
    if not isinstance(raw_row, dict):
        raise ProgrammingError(
            "All batch parameter rows must be dicts when SQL uses "
            "pyformat (%(name)s) placeholders; got a non-dict row"
        )

    required_names: t.List[str] = []
    seen: t.Set[str] = set()
    for statement in statements:
        for name in statement.slot_for_name:
            if name not in seen:
                seen.add(name)
                required_names.append(name)

    for name in required_names:
        if name not in raw_row:
            raise ProgrammingError(
                f"Named parameter '{name}' not found in batch row {row_index}"
            )

    values = {
        name: TypedValue(
            value=raw_row[name], type_name=_type_name(raw_row[name])
        )
        for name in required_names
    }

    for binding in bindings_template:
        typed = values[binding.name]
        if typed.type_name != binding.approved_type:
            raise ProgrammingError(
                f"Named parameter '{binding.name}' in statement "
                f"{binding.statement_index} batch row {row_index} has "
                f"resolved type {typed.type_name}, but approved type "
                f"{binding.approved_type} was scheduled"
            )

    return BoundRow(
        index=row_index,
        row=raw_row,
        values=values,
        bindings=bindings_template,
    )


def _build_bindings(
    statements: t.Sequence[StatementPlan],
) -> t.List[Binding]:
    """Create the structural binding list, one entry per real placeholder."""
    bindings: t.List[Binding] = []
    binding_id = 0
    for statement in statements:
        for placeholder in statement.placeholders:
            local_slot = statement.slot_for_name[placeholder.name]
            bindings.append(
                Binding(
                    binding_id=binding_id,
                    statement_index=statement.index,
                    ordinal=placeholder.ordinal,
                    name=placeholder.name,
                    local_slot=local_slot,
                    approved_type=statement.slot_types[local_slot],
                )
            )
            binding_id += 1
    return bindings


def _row_equivalence(row: BoundRow, size: int) -> _UnionFind:
    """Equivalence classes valid inside one single row."""
    union_find = _UnionFind(size)
    by_name: t.Dict[str, t.List[int]] = {}
    for binding in row.bindings:
        by_name.setdefault(binding.name, []).append(binding.binding_id)
    for ids in by_name.values():
        for other in ids[1:]:
            union_find.union(ids[0], other)

    for left_index in range(size):
        left = row.bindings[left_index]
        left_typed = row.values[left.name]
        for right_index in range(left_index + 1, size):
            right = row.bindings[right_index]
            if right.name == left.name:
                continue
            if right.approved_type != left.approved_type:
                continue
            right_typed = row.values[right.name]
            if _same_typed_value(left_typed, right_typed):
                union_find.union(left_index, right_index)
    return union_find


def _segment_equivalence(rows: t.Sequence[BoundRow], size: int) -> _UnionFind:
    """Equivalence classes stable across *every* row of a request segment.

    Two bindings share a slot only when they are equivalent in each row;
    equality that holds in some rows but not others cannot be merged.
    """
    union_find = _UnionFind(size)
    by_name: t.Dict[str, t.List[int]] = {}
    for binding in rows[0].bindings:
        by_name.setdefault(binding.name, []).append(binding.binding_id)
    for ids in by_name.values():
        for other in ids[1:]:
            union_find.union(ids[0], other)

    for left_index in range(size):
        left = rows[0].bindings[left_index]
        for right_index in range(left_index + 1, size):
            right = rows[0].bindings[right_index]
            if right.name == left.name:
                continue
            if right.approved_type != left.approved_type:
                continue
            if all(
                _same_typed_value(row.values[left.name], row.values[right.name])
                for row in rows
            ):
                union_find.union(left_index, right_index)
    return union_find


def _slot_assignment(
    union_find: _UnionFind, rows: t.Sequence[BoundRow]
) -> t.Dict[int, int]:
    """Order equivalence classes by earliest placeholder, number slots."""
    earliest: t.Dict[int, t.Tuple[int, int]] = {}
    for binding in rows[0].bindings:
        root = union_find.find(binding.binding_id)
        key = (binding.statement_index, binding.ordinal)
        if root not in earliest or key < earliest[root]:
            earliest[root] = key
    ordered_roots = sorted(earliest, key=lambda root: earliest[root])
    return {root: slot for slot, root in enumerate(ordered_roots, start=1)}


def _rejection_for_row(
    row: BoundRow,
    statements: t.Sequence[StatementPlan],
    union_find: _UnionFind,
    slot_limit: int,
) -> RejectedRow:
    """Locate the original placeholder that would overflow the slot limit."""
    earliest: t.Dict[int, t.Tuple[int, int]] = {}
    for binding in row.bindings:
        root = union_find.find(binding.binding_id)
        key = (binding.statement_index, binding.ordinal)
        if root not in earliest or key < earliest[root]:
            earliest[root] = key
    overflow_root = sorted(earliest, key=lambda root: earliest[root])[
        slot_limit
    ]
    overflow_binding = next(
        binding
        for binding in row.bindings
        if union_find.find(binding.binding_id) == overflow_root
    )
    statement = statements[overflow_binding.statement_index]
    placeholder = statement.placeholders[overflow_binding.ordinal - 1]
    return RejectedRow(
        row_index=row.index,
        row=row.row,
        required_slots=len(union_find.roots()),
        slot_limit=slot_limit,
        param_name=overflow_binding.name,
        location={
            "statement_index": overflow_binding.statement_index,
            "ordinal": overflow_binding.ordinal,
            "start": placeholder.start,
            "end": placeholder.end,
        },
        message=(
            f"Batch row {row.index} needs "
            f"{len(union_find.roots())} distinct parameter slots but the "
            f"limit is {slot_limit}; parameter "
            f"'{overflow_binding.name}' at statement "
            f"{overflow_binding.statement_index} placeholder #"
            f"{overflow_binding.ordinal} (bytes {placeholder.start}.."
            f"{placeholder.end}) cannot be bound"
        ),
    )


def _build_request(
    statements: t.Sequence[StatementPlan],
    rows: t.List[BoundRow],
) -> BatchRequest:
    """Materialize one jointly-bindable request and its wire payloads."""
    size = len(rows[0].bindings)
    union_find = _segment_equivalence(rows, size)
    slot_for_root = _slot_assignment(union_find, rows)
    slot_for_binding = {
        binding.binding_id: slot_for_root[union_find.find(binding.binding_id)]
        for binding in rows[0].bindings
    }

    slot_types: t.Dict[int, str] = {}
    for binding in rows[0].bindings:
        slot = slot_for_binding[binding.binding_id]
        slot_types[slot] = binding.approved_type

    statement_requests: t.List[StatementRequest] = []
    for statement in statements:
        if not statement.placeholders:
            statement_requests.append(
                StatementRequest(
                    index=statement.index,
                    sql=statement.original_sql,
                    bulk_args=[],
                )
            )
            continue

        marker_for_ordinal: t.Dict[int, int] = {}
        slot_order: t.List[int] = []
        for placeholder in statement.placeholders:
            binding = next(
                binding
                for binding in rows[0].bindings
                if binding.statement_index == statement.index
                and binding.ordinal == placeholder.ordinal
            )
            slot = slot_for_binding[binding.binding_id]
            marker_for_ordinal[placeholder.ordinal] = slot
            if slot not in slot_order:
                slot_order.append(slot)
        slot_order.sort()

        bulk_args: t.List[t.List[t.Any]] = []
        for row in rows:
            values_by_slot: t.Dict[int, t.Any] = {}
            for binding in row.bindings:
                if binding.statement_index != statement.index:
                    continue
                slot = slot_for_binding[binding.binding_id]
                values_by_slot[slot] = row.values[binding.name].value
            bulk_args.append([values_by_slot[slot] for slot in slot_order])

        statement_requests.append(
            StatementRequest(
                index=statement.index,
                sql=rewrite_sql(
                    statement.original_sql,
                    statement.placeholders,
                    marker_for_ordinal,
                ),
                bulk_args=bulk_args,
            )
        )

    return BatchRequest(
        statements=statement_requests,
        rows=list(rows),
        slot_types=dict(sorted(slot_types.items())),
    )


def plan_batch(
    statements: t.Sequence[t.Tuple[str, t.Sequence[TypedParam]]],
    rows: t.Sequence[t.Dict[str, t.Any]],
    slot_limit: int,
) -> BatchPlan:
    """Plan a business segment into the fewest jointly-bindable requests.

    ``statements`` are given in business order.  Each entry pairs the raw
    pyformat SQL with the parameter names scheduled for it and their approved
    wire types.  Rows are processed in business order; a new request is opened
    only when adding the next row would force more than ``slot_limit``
    stable slots, so ties keep the earlier segment as long as possible.

    A row that cannot fit even alone is reported via ``BatchPlan.rejected``
    with the offending original parameter name and placeholder location.  No
    sendable half-batch is emitted before a rejection; the caller decides.
    """
    if slot_limit < 1:
        raise ValueError("slot_limit must be a positive integer")

    statement_plans = [
        plan_statement(index, sql, typed_params)
        for index, (sql, typed_params) in enumerate(statements)
    ]
    _validate_schedule(statement_plans)
    bindings_template = _build_bindings(statement_plans)
    size = len(bindings_template)

    if size == 0:
        return BatchPlan(
            requests=[
                BatchRequest(
                    statements=[
                        StatementRequest(
                            index=statement.index,
                            sql=statement.original_sql,
                            bulk_args=[],
                        )
                        for statement in statement_plans
                    ],
                    rows=[],
                    slot_types={},
                )
            ],
            rejected=None,
        )

    bound_rows: t.List[BoundRow] = []
    for row_index, raw_row in enumerate(rows):
        bound = _bind_row(
            row_index, raw_row, statement_plans, bindings_template
        )
        row_classes = _row_equivalence(bound, size)
        if len(row_classes.roots()) > slot_limit:
            return BatchPlan(
                requests=[],
                rejected=_rejection_for_row(
                    bound, statement_plans, row_classes, slot_limit
                ),
            )
        bound_rows.append(bound)

    if not bound_rows:
        return BatchPlan(requests=[], rejected=None)

    requests: t.List[BatchRequest] = []
    start = 0
    while start < len(bound_rows):
        end = start + 1
        while end < len(bound_rows):
            trial = _segment_equivalence(bound_rows[start : end + 1], size)
            if len(trial.roots()) > slot_limit:
                break
            end += 1
        requests.append(_build_request(statement_plans, bound_rows[start:end]))
        start = end

    return BatchPlan(requests=requests, rejected=None)


def send_batch_plan(
    plan: BatchPlan,
    client: t.Any,
) -> t.List[t.Tuple[str, t.Optional[t.List[t.Any]], t.List[t.List[t.Any]]]]:
    """Send a verified plan through ``client.sql`` one request at a time.

    Raises ``ProgrammingError`` without sending anything when the plan
    contains a rejected row.  Returns the triples handed to the client, in
    transmission order.
    """
    if plan.rejected is not None:
        raise ProgrammingError(plan.rejected.message)

    sent: t.List[
        t.Tuple[str, t.Optional[t.List[t.Any]], t.List[t.List[t.Any]]]
    ] = []
    for request in plan.requests:
        for triple in request.payloads():
            client.sql(*triple)
            sent.append(triple)
    return sent
