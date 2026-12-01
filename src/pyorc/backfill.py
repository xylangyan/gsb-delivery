"""Observation-level backfill queries for patrol-station ORC archives.

A patrol parent record (one station reading) carries a group of observations
in a list of structs, for example::

    struct<parent_id:int, status:string, body:string,
           observations:array<struct<temp:int, qc:string>>>

Temperature and the quality flag live in the *same* list element.  A backfill
hit is therefore a parent record for which at least one concrete observation
satisfies every condition on that one element, and the result keeps the
original position of that observation inside the list so the record can be
looked back up.

Archives can exist in two schema generations.  The legacy tables declare the
observation list with temperature but without the whole-column quality field
(``observations.qc``).  A missing declared field is *evidence that the branch
cannot be evaluated* -- it must never be reported as the old source having
explicitly rejected every observation.  When a combined query has another
branch that a top-level parent column can satisfy on its own (for example
``status == 'verified'``), parents confirmed by that branch are still
delivered even though the same-element branch lacks its column.

The reader strategy reuses pyorc's unchanged facilities:

* :class:`pyorc.Reader` column projection keeps irrelevant wide columns
  (such as a large ``body`` text) out of the read path;
* stripe and row-index-group statistics (``Stripe.statistics``) prune whole
  stripes or row groups whose column bounds make a branch impossible;
* statistics only prove single-leaf impossibility.  They cannot establish a
  same-element conjunction, so every group that may contain a candidate is
  read back through the projected columns and evaluated exactly in Python.

Every result and audit entry preserves the original file label, the 0-based
parent counting position (and the 1-based human position), the stripe and
row-group coordinates, and the original 0-based observation list index.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Callable, Iterable, Mapping, Sequence, Union

from .enums import TypeKind
from .reader import Reader, Stripe
from .typedescription import Array, Struct, TypeDescription

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Evaluation branch that ties several leaf conditions to one list element.
BRANCH_SAME_ELEMENT = "same_element"
#: Evaluation branch made solely from top-level parent columns.
BRANCH_TOP_LEVEL = "top_level"

#: Per-parent audit verdicts.
VERDICT_HIT_SAME_ELEMENT = "hit_same_element"
VERDICT_HIT_TOP_LEVEL = "hit_top_level"
VERDICT_EMPTY_OBSERVATIONS = "empty_observations"
VERDICT_NO_SAME_ELEMENT_MATCH = "no_same_element_match"
VERDICT_MISSING_FIELD_EVIDENCE = "missing_field_evidence"
VERDICT_NO_MATCH = "no_match"

#: Schema evidence status for a source file.
EVIDENCE_COMPLETE = "complete"
EVIDENCE_MISSING_FIELDS = "missing_field_evidence"

#: Branch tri-state outcomes.
STATE_MATCHED = "matched"
STATE_NOT_MATCHED = "not_matched"
STATE_UNEVALUABLE = "unevaluable"
STATE_NOT_REQUESTED = "not_requested"

#: Row-group scan decisions.
DECISION_SCAN = "scan"
DECISION_SKIP = "skip_stats"

#: Boolean combination of the two query branches.
COMBINE_OR = "or"
COMBINE_AND = "and"


class Operator:
    """Comparison operators supported by :class:`Condition`."""

    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LE = "le"
    GT = "gt"
    GE = "ge"

    SYMBOLS: Mapping[str, str] = {
        EQ: "==",
        NE: "!=",
        LT: "<",
        LE: "<=",
        GT: ">",
        GE: ">=",
    }

    ORDERED: frozenset[str] = frozenset({LT, LE, GT, GE})


Source = Union[str, "os.PathLike[str]", BinaryIO]
ReaderFactory = Callable[..., Reader[Any]]


# ---------------------------------------------------------------------------
# Query model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Condition:
    """One predicate on a column.

    For :attr:`BackfillQuery.same_element` the ``field`` is a field of the
    observation element struct (for example ``temp`` or ``qc``); for
    :attr:`BackfillQuery.top_level` it is a top-level parent column (for
    example ``status``).
    """

    field: str
    operator: str
    value: Any

    def __post_init__(self) -> None:
        if self.operator not in Operator.SYMBOLS:
            raise ValueError(
                "Unsupported operator {!r}; expected one of {}".format(
                    self.operator, sorted(Operator.SYMBOLS)
                )
            )
        if not isinstance(self.field, str) or not self.field:
            raise ValueError("Condition field must be a non-empty string")

    def describe(self) -> str:
        return "{}{}{!r}".format(
            self.field, Operator.SYMBOLS[self.operator], self.value
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "operator": self.operator,
            "value": self.value,
            "expression": self.describe(),
        }


def eq(field: str, value: Any) -> Condition:
    return Condition(field, Operator.EQ, value)


def ne(field: str, value: Any) -> Condition:
    return Condition(field, Operator.NE, value)


def lt(field: str, value: Any) -> Condition:
    return Condition(field, Operator.LT, value)


def le(field: str, value: Any) -> Condition:
    return Condition(field, Operator.LE, value)


def gt(field: str, value: Any) -> Condition:
    return Condition(field, Operator.GT, value)


def ge(field: str, value: Any) -> Condition:
    return Condition(field, Operator.GE, value)


@dataclass
class BackfillQuery:
    """A backfill query over parent records with nested observation lists.

    ``same_element`` conditions are combined with logical AND and must all
    hold on the *same* observation list element.  ``top_level`` conditions
    are combined with logical AND over the parent row itself.  The two
    branches are combined according to ``combine`` (``"or"`` by default, which
    is the shape that lets a top-level status branch rescue an archive whose
    nested quality column is missing).
    """

    same_element: Sequence[Condition] = field(default_factory=tuple)
    top_level: Sequence[Condition] = field(default_factory=tuple)
    combine: str = COMBINE_OR
    list_field: str = "observations"
    parent_id_field: str | None = "parent_id"

    def __post_init__(self) -> None:
        self.same_element = tuple(self.same_element)
        self.top_level = tuple(self.top_level)
        if self.combine not in (COMBINE_OR, COMBINE_AND):
            raise ValueError(
                "combine must be {!r} or {!r}".format(COMBINE_OR, COMBINE_AND)
            )
        if not self.same_element and not self.top_level:
            raise ValueError(
                "BackfillQuery requires at least one same_element or top_level condition"
            )
        if not isinstance(self.list_field, str) or not self.list_field:
            raise ValueError("list_field must be a non-empty string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "combine": self.combine,
            "list_field": self.list_field,
            "parent_id_field": self.parent_id_field,
            "same_element": [cond.to_dict() for cond in self.same_element],
            "top_level": [cond.to_dict() for cond in self.top_level],
        }


# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------


@dataclass
class ObservationCheck:
    """Exact evaluation of one observation list element."""

    index: int
    values: dict[str, Any]
    matched: bool
    failed: list[str]


@dataclass
class BackfillHit:
    """One delivered backfill result.

    A same-element hit carries ``observation_index`` (the original 0-based
    position inside the parent's observation list) and the matched element
    values.  A top-level branch hit has ``observation_index=None``.
    """

    file: str
    parent_index: int
    parent_number: int
    parent_id: Any
    stripe_index: int
    row_group: int | None
    branch: str
    satisfied: list[str]
    observation_index: int | None = None
    observation_number: int | None = None
    observation: dict[str, Any] | None = None


@dataclass
class ParentAudit:
    """Per-parent accounting used by the audit trail."""

    file: str
    parent_index: int
    parent_number: int
    parent_id: Any
    stripe_index: int
    row_group: int | None
    verdict: str
    nested_state: str
    top_state: str
    observation_count: int | None
    observations_null: bool
    hit_observation_indexes: list[int]
    checks: list[ObservationCheck]
    notes: list[str]
    observation_snapshots: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class GroupScan:
    """Statistics-based decision for one row-index group of one stripe."""

    stripe_index: int
    group_index: int
    parent_start: int
    parent_count: int
    decision: str
    reasons: list[str]


@dataclass
class PruningReport:
    """Read-reduction accounting for one source file."""

    row_index_stride: int
    stripes_total: int
    row_groups_total: int
    groups_scanned: int
    groups_skipped: int
    parents_in_skipped_groups: int
    projected_columns: list[str]
    groups: list[GroupScan]


@dataclass
class SourceReport:
    """Audit and hits for one ORC source file."""

    file: str
    ok: bool
    schema_text: str
    list_field: str | None
    element_fields: list[str]
    column_ids: dict[str, int]
    missing_fields: list[str]
    evidence_status: str
    parent_count: int
    stripe_count: int
    pruning: PruningReport | None
    hits: list[BackfillHit]
    parents: list[ParentAudit]
    summary: dict[str, int]
    errors: list[str]


@dataclass
class BackfillReport:
    """Aggregated backfill result over every queried source."""

    query: dict[str, Any]
    combine: str
    sources: list[SourceReport]

    @property
    def hits(self) -> list[BackfillHit]:
        result: list[BackfillHit] = []
        for source in self.sources:
            result.extend(source.hits)
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "combine": self.combine,
            "hit_count": len(self.hits),
            "sources": [_source_to_dict(source) for source in self.sources],
        }

    def to_json(self, indent: int | None = 2) -> str:
        import json

        return json.dumps(
            self.to_dict(), indent=indent, default=str, ensure_ascii=False
        )

    def audit_text(self) -> str:
        return render_audit_text(self)


def _observation_check_to_dict(check: ObservationCheck) -> dict[str, Any]:
    return {
        "index": check.index,
        "values": check.values,
        "matched": check.matched,
        "failed": check.failed,
    }


def _hit_to_dict(hit: BackfillHit) -> dict[str, Any]:
    return {
        "file": hit.file,
        "parent_index": hit.parent_index,
        "parent_number": hit.parent_number,
        "parent_id": hit.parent_id,
        "stripe_index": hit.stripe_index,
        "row_group": hit.row_group,
        "branch": hit.branch,
        "observation_index": hit.observation_index,
        "observation_number": hit.observation_number,
        "observation": hit.observation,
        "satisfied": hit.satisfied,
    }


def _parent_audit_to_dict(audit: ParentAudit) -> dict[str, Any]:
    return {
        "file": audit.file,
        "parent_index": audit.parent_index,
        "parent_number": audit.parent_number,
        "parent_id": audit.parent_id,
        "stripe_index": audit.stripe_index,
        "row_group": audit.row_group,
        "verdict": audit.verdict,
        "nested_state": audit.nested_state,
        "top_state": audit.top_state,
        "observation_count": audit.observation_count,
        "observations_null": audit.observations_null,
        "hit_observation_indexes": audit.hit_observation_indexes,
        "checks": [_observation_check_to_dict(check) for check in audit.checks],
        "notes": audit.notes,
        "observation_snapshots": audit.observation_snapshots,
    }


def _group_scan_to_dict(scan: GroupScan) -> dict[str, Any]:
    return {
        "stripe_index": scan.stripe_index,
        "group_index": scan.group_index,
        "parent_start": scan.parent_start,
        "parent_count": scan.parent_count,
        "decision": scan.decision,
        "reasons": scan.reasons,
    }


def _pruning_to_dict(pruning: PruningReport) -> dict[str, Any]:
    return {
        "row_index_stride": pruning.row_index_stride,
        "stripes_total": pruning.stripes_total,
        "row_groups_total": pruning.row_groups_total,
        "groups_scanned": pruning.groups_scanned,
        "groups_skipped": pruning.groups_skipped,
        "parents_in_skipped_groups": pruning.parents_in_skipped_groups,
        "projected_columns": pruning.projected_columns,
        "groups": [_group_scan_to_dict(scan) for scan in pruning.groups],
    }


def _source_to_dict(source: SourceReport) -> dict[str, Any]:
    return {
        "file": source.file,
        "ok": source.ok,
        "schema_text": source.schema_text,
        "list_field": source.list_field,
        "element_fields": source.element_fields,
        "column_ids": source.column_ids,
        "missing_fields": source.missing_fields,
        "evidence_status": source.evidence_status,
        "parent_count": source.parent_count,
        "stripe_count": source.stripe_count,
        "pruning": _pruning_to_dict(source.pruning) if source.pruning else None,
        "hits": [_hit_to_dict(hit) for hit in source.hits],
        "parents": [_parent_audit_to_dict(audit) for audit in source.parents],
        "summary": source.summary,
        "errors": source.errors,
    }


# ---------------------------------------------------------------------------
# Schema resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ColumnRef:
    path: str
    column_id: int
    kind: TypeKind


@dataclass
class _SchemaInfo:
    schema_text: str
    list_name: str | None
    list_column_id: int | None
    element_field_names: tuple[str, ...]
    column_ids: dict[str, int]
    nested_refs: dict[str, _ColumnRef]
    top_refs: dict[str, _ColumnRef]
    parent_id_ref: _ColumnRef | None
    missing_nested: list[str]
    missing_top: list[str]
    projected_names: list[str]


def _resolve_schema(schema: TypeDescription, query: BackfillQuery) -> _SchemaInfo:
    if not isinstance(schema, Struct):
        raise ValueError("Expected the ORC root schema to be a struct")
    top_fields: Mapping[str, TypeDescription] = schema.fields
    column_ids: dict[str, int] = {
        name: child.column_id for name, child in top_fields.items()
    }

    list_name: str | None = None
    list_column_id: int | None = None
    element_field_names: tuple[str, ...] = ()
    element_fields: Mapping[str, TypeDescription] = {}

    list_type = top_fields.get(query.list_field)
    if isinstance(list_type, Array) and isinstance(list_type.type, Struct):
        list_name = query.list_field
        list_column_id = list_type.column_id
        element_struct = list_type.type
        element_fields = element_struct.fields
        element_field_names = tuple(element_fields.keys())
        for element_name, element_description in element_fields.items():
            column_ids["{}.{}".format(query.list_field, element_name)] = (
                element_description.column_id
            )
    elif list_type is not None:
        raise ValueError(
            "Field {!r} is {} but must be array<struct<...>>".format(
                query.list_field, list_type.name
            )
        )

    nested_refs: dict[str, _ColumnRef] = {}
    missing_nested: list[str] = []
    for condition in query.same_element:
        element_type = element_fields.get(condition.field)
        dotted = "{}.{}".format(query.list_field, condition.field)
        if element_type is None:
            missing_nested.append(dotted)
        else:
            nested_refs[condition.field] = _ColumnRef(
                path=dotted,
                column_id=element_type.column_id,
                kind=TypeKind(element_type.kind),
            )

    top_refs: dict[str, _ColumnRef] = {}
    missing_top: list[str] = []
    for condition in query.top_level:
        top_type = top_fields.get(condition.field)
        if top_type is None:
            missing_top.append(condition.field)
        else:
            top_refs[condition.field] = _ColumnRef(
                path=condition.field,
                column_id=top_type.column_id,
                kind=TypeKind(top_type.kind),
            )

    parent_id_ref: _ColumnRef | None = None
    if query.parent_id_field is not None:
        parent_type = top_fields.get(query.parent_id_field)
        if parent_type is not None:
            parent_id_ref = _ColumnRef(
                path=query.parent_id_field,
                column_id=parent_type.column_id,
                kind=TypeKind(parent_type.kind),
            )

    projected: list[str] = []
    if parent_id_ref is not None:
        projected.append(parent_id_ref.path)
    for ref in top_refs.values():
        if ref.path not in projected:
            projected.append(ref.path)
    if query.same_element and list_name is not None and list_name not in projected:
        projected.append(list_name)

    return _SchemaInfo(
        schema_text=str(schema),
        list_name=list_name,
        list_column_id=list_column_id,
        element_field_names=element_field_names,
        column_ids=column_ids,
        nested_refs=nested_refs,
        top_refs=top_refs,
        parent_id_ref=parent_id_ref,
        missing_nested=missing_nested,
        missing_top=missing_top,
        projected_names=projected,
    )


# ---------------------------------------------------------------------------
# Exact condition evaluation and statistics pruning
# ---------------------------------------------------------------------------


def _ordered_compare(actual: Any, expected: Any) -> int | None:
    """Return -1/0/1 for ordered comparable values, else None."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return None
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return (actual > expected) - (actual < expected)
    if isinstance(actual, str) and isinstance(expected, str):
        return (actual > expected) - (actual < expected)
    return None


def condition_holds(condition: Condition, actual: Any) -> bool:
    if actual is None or condition.value is None:
        return False
    try:
        operator = condition.operator
        expected = condition.value
        if operator == Operator.EQ:
            return bool(actual == expected)
        if operator == Operator.NE:
            return bool(actual != expected)
        comparison = _ordered_compare(actual, expected)
        if comparison is None:
            return False
        if operator == Operator.LT:
            return comparison < 0
        if operator == Operator.LE:
            return comparison <= 0
        if operator == Operator.GT:
            return comparison > 0
        if operator == Operator.GE:
            return comparison >= 0
    except TypeError:
        return False
    return False


def stats_prune_reason(condition: Condition, stats: Mapping[str, Any]) -> str | None:
    """Return a reason when row-group statistics prove the condition false.

    This is deliberately conservative: it only uses single-column bounds and
    never infers a correlation between two leaves of the same element.
    """
    number_of_values = stats.get("number_of_values")
    if isinstance(number_of_values, int) and number_of_values == 0:
        return "column {} has zero non-null values in this row group".format(
            condition.field
        )

    minimum = stats.get("minimum")
    maximum = stats.get("maximum")
    expected = condition.value
    operator = condition.operator

    if operator == Operator.EQ:
        if maximum is not None and _ordered_compare(maximum, expected) == -1:
            return "max {!r} < {!r}".format(maximum, expected)
        if minimum is not None and _ordered_compare(minimum, expected) == 1:
            return "min {!r} > {!r}".format(minimum, expected)
    elif operator == Operator.NE:
        if (
            minimum is not None
            and maximum is not None
            and minimum == maximum
            and _ordered_compare(minimum, expected) == 0
        ):
            return "all values equal {!r}".format(expected)
    elif operator == Operator.LT:
        if minimum is not None and _ordered_compare(minimum, expected) in (0, 1):
            return "min {!r} >= {!r}".format(minimum, expected)
    elif operator == Operator.LE:
        if minimum is not None and _ordered_compare(minimum, expected) == 1:
            return "min {!r} > {!r}".format(minimum, expected)
    elif operator == Operator.GT:
        if maximum is not None and _ordered_compare(maximum, expected) in (-1, 0):
            return "max {!r} <= {!r}".format(maximum, expected)
    elif operator == Operator.GE:
        if maximum is not None and _ordered_compare(maximum, expected) == -1:
            return "max {!r} < {!r}".format(maximum, expected)
    return None


def _group_statistics(
    stripe: Stripe[Any], column_id: int
) -> tuple[dict[str, Any], ...]:
    try:
        raw = stripe._statistics(column_id)
    except (IndexError, ValueError):
        return ()
    return tuple(dict(statistics) for statistics in raw)


def _element_to_dict(element: Any, field_names: Sequence[str]) -> dict[str, Any]:
    if isinstance(element, Mapping):
        return {name: element.get(name) for name in field_names}
    if isinstance(element, (list, tuple)):
        return {
            name: (element[index] if index < len(element) else None)
            for index, name in enumerate(field_names)
        }
    return {name: None for name in field_names}


def render_audit_text(report: BackfillReport) -> str:
    lines: list[str] = []
    lines.append(
        "Backfill audit: {} source(s), {} delivered hit(s), combine={}".format(
            len(report.sources), len(report.hits), report.combine
        )
    )
    for source in report.sources:
        lines.append("")
        lines.append("=" * 78)
        evidence = source.evidence_status
        lines.append(
            "Source: {}  [{}]  parents={} stripes={}".format(
                source.file, evidence, source.parent_count, source.stripe_count
            )
        )
        lines.append("Schema: {}".format(source.schema_text))
        if source.missing_fields:
            lines.append(
                "MISSING FIELD EVIDENCE: declared schema has no column(s): {}".format(
                    ", ".join(source.missing_fields)
                )
            )
            lines.append(
                "  -> the affected branch is unevaluable here; observations are "
                "not counted as rejected by the old source"
            )
        if source.pruning is not None:
            pruning = source.pruning
            lines.append(
                "Projection: {}".format(", ".join(pruning.projected_columns) or "<all>")
            )
            lines.append(
                "Row-group pruning: {} group(s) total, {} scanned, {} skipped "
                "({} parent rows excluded by statistics)".format(
                    pruning.row_groups_total,
                    pruning.groups_scanned,
                    pruning.groups_skipped,
                    pruning.parents_in_skipped_groups,
                )
            )
            for scan in pruning.groups:
                if scan.decision == DECISION_SKIP:
                    lines.append(
                        "  skip stripe={} group={} parents=[{}, {}) reasons: {}".format(
                            scan.stripe_index,
                            scan.group_index,
                            scan.parent_start,
                            scan.parent_start + scan.parent_count,
                            "; ".join(scan.reasons),
                        )
                    )
        for hit in source.hits:
            position = "parent #{} (index={}, id={})".format(
                hit.parent_number, hit.parent_index, hit.parent_id
            )
            if hit.branch == BRANCH_SAME_ELEMENT:
                position += " observation #{} (list index={})".format(
                    hit.observation_number, hit.observation_index
                )
                lines.append(
                    "HIT  {} via {}: {} values={} satisfied=[{}]".format(
                        hit.file,
                        BRANCH_SAME_ELEMENT,
                        position,
                        hit.observation,
                        ", ".join(hit.satisfied),
                    )
                )
            else:
                lines.append(
                    "HIT  {} via {}: {} satisfied=[{}]".format(
                        hit.file,
                        BRANCH_TOP_LEVEL,
                        position,
                        ", ".join(hit.satisfied),
                    )
                )
        for audit in source.parents:
            detail = "parent #{} (index={}, id={}) stripe={} group={}".format(
                audit.parent_number,
                audit.parent_index,
                audit.parent_id,
                audit.stripe_index,
                audit.row_group,
            )
            lines.append(
                "AUDIT {}: verdict={} nested={} top={} observations={}".format(
                    detail,
                    audit.verdict,
                    audit.nested_state,
                    audit.top_state,
                    audit.observation_count,
                )
            )
            for note in audit.notes:
                lines.append("    note: {}".format(note))
            for check in audit.checks:
                outcome = "MATCH" if check.matched else "not matched"
                failed = (
                    " failed=[{}]".format(", ".join(check.failed))
                    if check.failed
                    else ""
                )
                lines.append(
                    "    obs[{}] {} values={}{}".format(
                        check.index, outcome, check.values, failed
                    )
                )
            for index, snapshot in enumerate(audit.observation_snapshots):
                lines.append(
                    "    obs[{}] present values={} (branch unevaluable: missing "
                    "declared field evidence; not a rejection)".format(index, snapshot)
                )
        for error in source.errors:
            lines.append("ERROR: {}".format(error))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class BackfillService:
    """Run :class:`BackfillQuery` instances against local ORC sources."""

    def __init__(self, reader_factory: ReaderFactory = Reader) -> None:
        self._reader_factory = reader_factory

    def query(
        self,
        sources: Union[Source, Iterable[Source]],
        query: BackfillQuery,
    ) -> BackfillReport:
        source_list = _normalize_sources(sources)
        source_reports = [self._query_source(source, query) for source in source_list]
        return BackfillReport(
            query=query.to_dict(),
            combine=query.combine,
            sources=source_reports,
        )

    def query_paths(
        self, paths: Iterable[str | os.PathLike[str]], query: BackfillQuery
    ) -> BackfillReport:
        return self.query(list(paths), query)

    def _query_source(self, source: Source, query: BackfillQuery) -> SourceReport:
        if isinstance(source, (str, os.PathLike)):
            path = os.fspath(source)
            try:
                with open(path, "rb") as file_object:
                    return self._query_stream(path, file_object, query)
            except Exception as exc:  # noqa: BLE001 - one bad source must not sink batch
                return _error_source_report(path, query, exc)
        label = getattr(source, "name", None)
        if not isinstance(label, str) or not label:
            label = "<stream>"
        return self._query_stream(label, source, query)

    def _query_stream(
        self,
        file_label: str,
        file_object: BinaryIO,
        query: BackfillQuery,
    ) -> SourceReport:
        try:
            file_object.seek(0)
            meta_reader = self._reader_factory(file_object)
            info = _resolve_schema(meta_reader.schema, query)
            parent_count = len(meta_reader)
            stripe_count = meta_reader.num_of_stripes
            row_index_stride = meta_reader.row_index_stride
            del meta_reader

            file_object.seek(0)
            reader = self._reader_factory(
                file_object, column_names=info.projected_names
            )
            selected_schema = reader.selected_schema
            if not isinstance(selected_schema, Struct):
                raise TypeError("Selected ORC schema root must be a struct")
            selected_names = list(selected_schema.fields.keys())
            column_position = {name: index for index, name in enumerate(selected_names)}
            return self._scan_with_reader(
                file_label=file_label,
                query=query,
                info=info,
                reader=reader,
                column_position=column_position,
                parent_count=parent_count,
                stripe_count=stripe_count,
                row_index_stride=row_index_stride,
            )
        except Exception as exc:  # noqa: BLE001 - one bad source must not sink batch
            return _error_source_report(file_label, query, exc)

    def _scan_with_reader(
        self,
        file_label: str,
        query: BackfillQuery,
        info: _SchemaInfo,
        reader: Reader[Any],
        column_position: Mapping[str, int],
        parent_count: int,
        stripe_count: int,
        row_index_stride: int,
    ) -> SourceReport:
        pruning_groups: list[GroupScan] = []
        hits: list[BackfillHit] = []
        audits: list[ParentAudit] = []
        summary: dict[str, int] = {}
        groups_scanned = 0
        groups_skipped = 0
        parents_in_skipped = 0

        nested_requested = bool(query.same_element)
        top_requested = bool(query.top_level)
        nested_unevaluable = nested_requested and bool(info.missing_nested)
        top_unevaluable = top_requested and bool(info.missing_top)
        evidence_status = (
            EVIDENCE_MISSING_FIELDS
            if info.missing_nested or info.missing_top
            else EVIDENCE_COMPLETE
        )

        def count_verdict(verdict: str) -> None:
            summary[verdict] = summary.get(verdict, 0) + 1

        for stripe_index in range(stripe_count):
            stripe = reader.read_stripe(stripe_index)
            stripe_length = len(stripe)
            stripe_start = int(stripe.row_offset)

            stats_by_column: dict[int, tuple[dict[str, Any], ...]] = {}
            needed_columns = {ref.column_id for ref in info.nested_refs.values()} | {
                ref.column_id for ref in info.top_refs.values()
            }
            for column_id in needed_columns:
                stats_by_column[column_id] = _group_statistics(stripe, column_id)

            group_count = max(
                (len(group_stats) for group_stats in stats_by_column.values()),
                default=0,
            )
            step = (
                row_index_stride
                if row_index_stride and row_index_stride > 0
                else stripe_length
            )
            if group_count == 0:
                group_count = (
                    max(1, (stripe_length + step - 1) // step)
                    if stripe_length > 0
                    else 1
                )

            for group_index in range(group_count):
                local_start = group_index * step
                if local_start >= stripe_length:
                    break
                group_size = min(step, stripe_length - local_start)
                global_start = stripe_start + local_start

                nested_reasons: list[str] = []
                if nested_requested and not nested_unevaluable:
                    for condition in query.same_element:
                        ref = info.nested_refs.get(condition.field)
                        if ref is None:
                            continue
                        group_stats = stats_by_column.get(ref.column_id, ())
                        stats = (
                            group_stats[group_index]
                            if group_index < len(group_stats)
                            else {}
                        )
                        reason = stats_prune_reason(condition, stats)
                        if reason is not None:
                            nested_reasons.append(
                                "same-element branch impossible for {}: {} (stats {})".format(
                                    condition.describe(), ref.path, reason
                                )
                            )
                            break

                top_reasons: list[str] = []
                if top_requested and not top_unevaluable:
                    for condition in query.top_level:
                        ref = info.top_refs.get(condition.field)
                        if ref is None:
                            continue
                        group_stats = stats_by_column.get(ref.column_id, ())
                        stats = (
                            group_stats[group_index]
                            if group_index < len(group_stats)
                            else {}
                        )
                        reason = stats_prune_reason(condition, stats)
                        if reason is not None:
                            top_reasons.append(
                                "top-level branch impossible for {}: {} (stats {})".format(
                                    condition.describe(), ref.path, reason
                                )
                            )
                            break

                active_branches = [
                    name
                    for name, requested in (
                        (BRANCH_SAME_ELEMENT, nested_requested),
                        (BRANCH_TOP_LEVEL, top_requested),
                    )
                    if requested
                ]
                blocked = {
                    BRANCH_SAME_ELEMENT: bool(nested_reasons),
                    BRANCH_TOP_LEVEL: bool(top_reasons),
                }
                if query.combine == COMBINE_AND:
                    skip_group = any(blocked[name] for name in active_branches)
                else:
                    skip_group = all(blocked[name] for name in active_branches)

                if skip_group:
                    groups_skipped += 1
                    parents_in_skipped += group_size
                    reasons = nested_reasons + top_reasons
                    pruning_groups.append(
                        GroupScan(
                            stripe_index=stripe_index,
                            group_index=group_index,
                            parent_start=global_start,
                            parent_count=group_size,
                            decision=DECISION_SKIP,
                            reasons=reasons or ["statistics pruned row group"],
                        )
                    )
                    continue

                groups_scanned += 1
                pruning_groups.append(
                    GroupScan(
                        stripe_index=stripe_index,
                        group_index=group_index,
                        parent_start=global_start,
                        parent_count=group_size,
                        decision=DECISION_SCAN,
                        reasons=[],
                    )
                )

                stripe.seek(local_start)
                rows = stripe.read(group_size)
                for offset, row_tuple in enumerate(rows):
                    parent_index = global_start + offset
                    self._evaluate_parent(
                        file_label=file_label,
                        query=query,
                        info=info,
                        row_tuple=row_tuple,
                        column_position=column_position,
                        parent_index=parent_index,
                        stripe_index=stripe_index,
                        group_index=group_index,
                        hits=hits,
                        audits=audits,
                        count_verdict=count_verdict,
                    )

        pruning = PruningReport(
            row_index_stride=row_index_stride,
            stripes_total=stripe_count,
            row_groups_total=len(pruning_groups),
            groups_scanned=groups_scanned,
            groups_skipped=groups_skipped,
            parents_in_skipped_groups=parents_in_skipped,
            projected_columns=list(info.projected_names),
            groups=pruning_groups,
        )
        return SourceReport(
            file=file_label,
            ok=True,
            schema_text=info.schema_text,
            list_field=info.list_name,
            element_fields=list(info.element_field_names),
            column_ids=dict(info.column_ids),
            missing_fields=list(info.missing_nested + info.missing_top),
            evidence_status=evidence_status,
            parent_count=parent_count,
            stripe_count=stripe_count,
            pruning=pruning,
            hits=hits,
            parents=audits,
            summary=summary,
            errors=[],
        )

    def _evaluate_parent(
        self,
        file_label: str,
        query: BackfillQuery,
        info: _SchemaInfo,
        row_tuple: Sequence[Any],
        column_position: Mapping[str, int],
        parent_index: int,
        stripe_index: int,
        group_index: int,
        hits: list[BackfillHit],
        audits: list[ParentAudit],
        count_verdict: Callable[[str], None],
    ) -> None:
        row: dict[str, Any] = {}
        for name, position in column_position.items():
            row[name] = row_tuple[position] if position < len(row_tuple) else None

        parent_id = (
            row.get(info.parent_id_ref.path) if info.parent_id_ref is not None else None
        )
        parent_number = parent_index + 1
        notes: list[str] = []
        checks: list[ObservationCheck] = []
        snapshots: list[dict[str, Any]] = []
        hit_indexes: list[int] = []
        nested_hits: list[BackfillHit] = []
        observation_count: int | None = None
        observations_null = False

        nested_state = STATE_NOT_REQUESTED
        if query.same_element:
            observations = row.get(query.list_field)
            observations_null = observations is None
            if observations is None:
                element_values: list[Any] = []
            elif isinstance(observations, (list, tuple)):
                element_values = list(observations)
            else:
                element_values = []
                notes.append(
                    "observations column has unexpected type {}".format(
                        type(observations).__name__
                    )
                )
            observation_count = len(element_values)

            if info.missing_nested or info.list_name is None:
                nested_state = STATE_UNEVALUABLE
                missing = ", ".join(
                    info.missing_nested
                    or [
                        "{}.{}".format(query.list_field, condition.field)
                        for condition in query.same_element
                    ]
                )
                notes.append(
                    "same-element branch not evaluable: declared schema is missing "
                    "column(s) {}; this parent carries {} observation element(s), "
                    "none of which is treated as rejected".format(
                        missing, observation_count
                    )
                )
                for element in element_values:
                    snapshots.append(
                        _element_to_dict(element, info.element_field_names)
                    )
            else:
                nested_state = STATE_NOT_MATCHED
                for observation_index, element in enumerate(element_values):
                    element_dict = _element_to_dict(element, info.element_field_names)
                    failed = [
                        condition.describe()
                        for condition in query.same_element
                        if not condition_holds(
                            condition, element_dict.get(condition.field)
                        )
                    ]
                    matched = not failed
                    checks.append(
                        ObservationCheck(
                            index=observation_index,
                            values=element_dict,
                            matched=matched,
                            failed=failed,
                        )
                    )
                    if matched:
                        nested_state = STATE_MATCHED
                        hit_indexes.append(observation_index)
                        satisfied = [
                            condition.describe() for condition in query.same_element
                        ]
                        nested_hits.append(
                            BackfillHit(
                                file=file_label,
                                parent_index=parent_index,
                                parent_number=parent_number,
                                parent_id=parent_id,
                                stripe_index=stripe_index,
                                row_group=group_index,
                                branch=BRANCH_SAME_ELEMENT,
                                satisfied=satisfied,
                                observation_index=observation_index,
                                observation_number=observation_index + 1,
                                observation=element_dict,
                            )
                        )

        top_state = STATE_NOT_REQUESTED
        top_matched = False
        if query.top_level:
            if info.missing_top:
                top_state = STATE_UNEVALUABLE
                notes.append(
                    "top-level branch not evaluable: missing column(s) {}".format(
                        ", ".join(info.missing_top)
                    )
                )
            else:
                failed_top = [
                    condition.describe()
                    for condition in query.top_level
                    if not condition_holds(condition, row.get(condition.field))
                ]
                top_matched = not failed_top
                top_state = STATE_MATCHED if top_matched else STATE_NOT_MATCHED

        nested_confirmed = bool(nested_hits)
        top_confirmed = top_matched
        if query.combine == COMBINE_AND:
            deliver_nested = nested_confirmed and top_confirmed
            deliver_top = False
        else:
            deliver_nested = nested_confirmed
            deliver_top = top_confirmed and not nested_confirmed

        if deliver_nested:
            verdict = VERDICT_HIT_SAME_ELEMENT
            hits.extend(nested_hits)
            if top_confirmed:
                if query.combine == COMBINE_AND:
                    notes.append(
                        "top-level branch also satisfied; AND combination confirmed"
                    )
                else:
                    notes.append("top-level branch also satisfied independently")
        elif deliver_top:
            verdict = VERDICT_HIT_TOP_LEVEL
            hits.append(
                BackfillHit(
                    file=file_label,
                    parent_index=parent_index,
                    parent_number=parent_number,
                    parent_id=parent_id,
                    stripe_index=stripe_index,
                    row_group=group_index,
                    branch=BRANCH_TOP_LEVEL,
                    satisfied=[condition.describe() for condition in query.top_level],
                )
            )
        elif query.same_element and nested_state == STATE_UNEVALUABLE:
            verdict = VERDICT_MISSING_FIELD_EVIDENCE
        elif query.same_element and nested_state == STATE_NOT_MATCHED and not checks:
            verdict = VERDICT_EMPTY_OBSERVATIONS
            notes.append(
                "observations list is {}".format(
                    "null" if row.get(query.list_field) is None else "empty"
                )
            )
        elif query.same_element and nested_state == STATE_NOT_MATCHED:
            verdict = VERDICT_NO_SAME_ELEMENT_MATCH
        elif query.top_level and top_state == STATE_NOT_MATCHED:
            verdict = VERDICT_NO_MATCH
        else:
            verdict = VERDICT_NO_MATCH

        count_verdict(verdict)
        audits.append(
            ParentAudit(
                file=file_label,
                parent_index=parent_index,
                parent_number=parent_number,
                parent_id=parent_id,
                stripe_index=stripe_index,
                row_group=group_index,
                verdict=verdict,
                nested_state=nested_state,
                top_state=top_state,
                observation_count=observation_count,
                observations_null=observations_null,
                hit_observation_indexes=hit_indexes,
                checks=checks,
                notes=notes,
                observation_snapshots=snapshots,
            )
        )


def _normalize_sources(
    sources: Union[Source, Iterable[Source]],
) -> list[Source]:
    if isinstance(sources, (str, os.PathLike)) or hasattr(sources, "read"):
        return [sources]  # type: ignore[list-item]
    return list(sources)


def _error_source_report(
    file_label: str, query: BackfillQuery, exc: Exception
) -> SourceReport:
    return SourceReport(
        file=file_label,
        ok=False,
        schema_text="",
        list_field=query.list_field,
        element_fields=[],
        column_ids={},
        missing_fields=[],
        evidence_status=EVIDENCE_MISSING_FIELDS,
        parent_count=0,
        stripe_count=0,
        pruning=None,
        hits=[],
        parents=[],
        summary={},
        errors=["{}: {}".format(type(exc).__name__, exc)],
    )


def backfill(
    sources: Union[Source, Iterable[Source]],
    query: BackfillQuery,
    *,
    reader_factory: ReaderFactory = Reader,
) -> BackfillReport:
    """Run a backfill query with the default :class:`BackfillService`."""
    return BackfillService(reader_factory=reader_factory).query(sources, query)


def example_queries() -> tuple[BackfillQuery, BackfillQuery]:
    """Return the two queries used by the patrol example.

    The first is the strict same-element conjunction ``temp > 10`` and
    ``qc == 'pass'``.  The second adds an independently satisfiable top-level
    branch ``status == 'verified'`` combined with OR.
    """
    same_element = (gt("temp", 10), eq("qc", "pass"))
    strict = BackfillQuery(same_element=same_element, combine=COMBINE_OR)
    with_status = BackfillQuery(
        same_element=same_element,
        top_level=(eq("status", "verified"),),
        combine=COMBINE_OR,
    )
    return strict, with_status
