"""Multi-field transformation with plan/confirm and optimistic conflict checks.

The engine implements the read/write contract for batches that fill several
columns at once:

* The original physical rows are read once, up front.  Every output cell is
  computed from that entry-time snapshot, so a target column that shares a
  name with a source (or feeds another mapping) can never observe a partially
  applied batch.
* Rows are located through :mod:`sqlite_transform.identity` -- real rowid
  aliases when they are not shadowed, declared keys (including composite
  keys and ``WITHOUT ROWID``) otherwise.  Tables whose three rowid aliases
  are all occupied by business columns and have no declared key are refused
  before any write.
* A :class:`BatchPlan` is the frozen result of the planning phase.  It carries
  the per-row identity key, the original row fingerprint and the computed
  target values.  ``confirm_plan`` re-checks every affected row against the
  current table inside one write transaction.  If any affected row was
  externally corrected (or disappeared), the whole batch is rejected and the
  first deterministic conflict is reported; nothing is written.
* The returned :class:`Receipt` is JSON-serializable and lets an operator
  re-check every applied row through its usable original key, or read the
  exact rejection reason.

The legacy ``sqlite-transform lambda --multi`` entry shares the identity and
write helpers in :mod:`sqlite_transform.identity`; this module additionally
provides the two-phase workflow used by the ``sqlite-transform batch`` CLI.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from .identity import (
    RowIdentity,
    SqliteTransformError,
    TableNotFoundError,
    bind_value,
    quote_identifier,
    resolve_identity,
)

PLAN_FORMAT = "gsb-sqlite-transform/plan/v1"
RECEIPT_FORMAT = "gsb-sqlite-transform/receipt/v1"

BYTES_MARKER = "__gsb_bytes__"


class BatchError(SqliteTransformError):
    """Invalid batch specification or execution environment."""


class ConflictError(SqliteTransformError):
    """Raised when confirmation finds external changes to planned rows.

    The attached :attr:`receipt` has ``status == "rejected"`` and carries all
    conflicts in deterministic row order; :attr:`first_conflict` is the first
    real conflict the caller should surface.
    """

    def __init__(self, receipt: "Receipt"):
        self.receipt = receipt
        self.first_conflict = receipt.first_conflict
        message = (
            self.first_conflict["message"]
            if self.first_conflict
            else "Batch rejected because planned rows no longer match the plan."
        )
        super().__init__(message)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_jsonable(value: Any) -> Any:
    """Convert SQLite/Python values into JSON-safe data (bytes use a marker)."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return {BYTES_MARKER: base64.b64encode(raw).decode("ascii")}
    if isinstance(value, dict):
        return {str(key): normalize_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_jsonable(item) for item in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    return value


def denormalize_bind_value(value: Any) -> Any:
    """Reverse :func:`normalize_jsonable` for values bound to SQLite."""
    if isinstance(value, dict) and set(value.keys()) == {BYTES_MARKER}:
        return base64.b64decode(value[BYTES_MARKER].encode("ascii"))
    if isinstance(value, dict):
        return {key: denormalize_bind_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [denormalize_bind_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(denormalize_bind_value(item) for item in value)
    return value


def compile_value_function(code: str, imports: Sequence[str] = ()) -> Callable[[Any], Any]:
    """Compile transformation code into ``fn(value)`` using lambda conventions."""
    if "\n" not in code and not code.strip().startswith("return "):
        code = "return {}".format(code)
    function_source = ["def fn(value):"]
    for line in code.split("\n"):
        function_source.append("    {}".format(line))
    compiled = compile("\n".join(function_source), "<sqlite-transform-batch>", "exec")
    globals_dict: dict[str, Any] = {}
    locals_dict: dict[str, Any] = {}
    for import_name in imports:
        globals_dict[import_name] = __import__(import_name)
    exec(compiled, globals_dict, locals_dict)
    return locals_dict["fn"]


def suggest_column_types(all_column_types: dict[str, set[type]]) -> dict[str, type]:
    """Infer SQLite column types from the Python types of produced values.

    Kept compatible with the legacy ``_suggest_column_types`` rules.
    """
    column_types: dict[str, type] = {}
    for key, types in all_column_types.items():
        if len(types) > 1:
            types.discard(type(None))
        if {type(None)} == types:
            chosen: type = str
        elif len(types) == 1:
            chosen = list(types)[0]
            for superclass in (list, tuple, dict):
                if issubclass(chosen, superclass):
                    chosen = str
        elif {int, bool}.issuperset(types):
            chosen = int
        elif {int, float, bool}.issuperset(types):
            chosen = float
        elif {bytes, str}.issuperset(types):
            chosen = bytes
        else:
            chosen = str
        column_types[key] = chosen
    return column_types


_SQLITE_TYPE_NAMES = {
    str: "TEXT",
    int: "INTEGER",
    float: "FLOAT",
    bytes: "BLOB",
}


def sqlite_type_name(python_type: type) -> str:
    return _SQLITE_TYPE_NAMES.get(python_type, "TEXT")


@dataclass(frozen=True)
class Mapping:
    """One source-column to target-column transformation."""

    source: str
    target: str
    code: str | None = None
    func: Callable[[Any], Any] | None = None
    output_type: str | None = None
    imports: tuple[str, ...] = field(default_factory=tuple)

    def evaluator(self) -> Callable[[Any], Any]:
        if self.func is not None:
            return self.func
        if self.code is not None:
            return compile_value_function(self.code, self.imports)
        raise BatchError(
            f"Mapping {self.source!r} -> {self.target!r} requires either code or func"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "code": self.code,
            "output_type": self.output_type,
            "imports": list(self.imports),
        }


@dataclass
class RowPlan:
    """One planned physical row: identity key, entry snapshot and outputs."""

    order: int
    key: Any
    key_columns: tuple[str, ...]
    baseline: dict[str, Any]
    values: dict[str, Any]

    @property
    def key_display(self) -> Any:
        if len(self.key_columns) == 1:
            return normalize_jsonable(self.key[0])
        return [normalize_jsonable(item) for item in self.key]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "key_columns": list(self.key_columns),
            "key": normalize_jsonable(list(self.key)),
            "key_display": self.key_display,
            "baseline": normalize_jsonable(self.baseline),
            "values": normalize_jsonable(self.values),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RowPlan":
        key_columns = tuple(data["key_columns"])
        key_list = denormalize_bind_value(data["key"])
        if not isinstance(key_list, list):
            key_list = [key_list]
        return cls(
            order=int(data["order"]),
            key=tuple(key_list),
            key_columns=key_columns,
            baseline=denormalize_bind_value(data["baseline"]),
            values=denormalize_bind_value(data["values"]),
        )


@dataclass
class BatchPlan:
    """A frozen, reviewable transformation plan ready for confirmation."""

    plan_id: str
    db_path: str
    table: str
    identity: RowIdentity
    mappings: list[Mapping]
    rows: list[RowPlan]
    target_columns: list[str]
    column_types: dict[str, str]
    created_at: str = field(default_factory=utc_now_iso)
    format: str = PLAN_FORMAT

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "plan_id": self.plan_id,
            "created_at": self.created_at,
            "db_path": os.path.abspath(self.db_path),
            "table": self.table,
            "identity": self.identity.to_dict(),
            "mappings": [mapping.to_dict() for mapping in self.mappings],
            "target_columns": list(self.target_columns),
            "column_types": dict(self.column_types),
            "rows": [row.to_dict() for row in self.rows],
        }

    def save(self, path: str) -> str:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2, sort_keys=False)
        return os.path.abspath(path)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BatchPlan":
        if data.get("format") != PLAN_FORMAT:
            raise BatchError(
                f"Unsupported plan format {data.get('format')!r}; expected {PLAN_FORMAT!r}"
            )
        identity_data = data["identity"]
        identity = RowIdentity(
            table=data["table"],
            kind=identity_data["kind"],
            key_columns=tuple(identity_data["key_columns"]),
            rowid_alias=identity_data.get("rowid_alias"),
            without_rowid=bool(identity_data.get("without_rowid", False)),
        )
        mappings = [
            Mapping(
                source=item["source"],
                target=item["target"],
                code=item.get("code"),
                output_type=item.get("output_type"),
                imports=tuple(item.get("imports", ())),
            )
            for item in data.get("mappings", [])
        ]
        rows = [RowPlan.from_dict(item) for item in data.get("rows", [])]
        return cls(
            plan_id=data["plan_id"],
            db_path=data["db_path"],
            table=data["table"],
            identity=identity,
            mappings=mappings,
            rows=rows,
            target_columns=list(data.get("target_columns", [])),
            column_types=dict(data.get("column_types", {})),
            created_at=data.get("created_at", utc_now_iso()),
        )

    @classmethod
    def load(cls, path: str) -> "BatchPlan":
        with open(path, "r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))

    def confirm(self, conn: sqlite3.Connection | None = None) -> "Receipt":
        return confirm_plan(self, conn=conn)

    def run(self, conn: sqlite3.Connection | None = None) -> "Receipt":
        return confirm_plan(self, conn=conn)


@dataclass
class Receipt:
    """Outcome of a plan confirmation: applied rows or the first conflicts."""

    status: str
    plan_id: str
    db_path: str
    table: str
    identity: dict[str, Any]
    key_columns: list[str]
    rows_planned: int
    rows_applied: int
    columns: list[str]
    transaction: str
    applied: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    reason: str | None = None
    generated_at: str = field(default_factory=utc_now_iso)
    format: str = RECEIPT_FORMAT

    @property
    def first_conflict(self) -> dict[str, Any] | None:
        return self.conflicts[0] if self.conflicts else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "status": self.status,
            "plan_id": self.plan_id,
            "generated_at": self.generated_at,
            "db_path": self.db_path,
            "table": self.table,
            "identity": self.identity,
            "key_columns": self.key_columns,
            "rows_planned": self.rows_planned,
            "rows_applied": self.rows_applied,
            "columns": self.columns,
            "transaction": self.transaction,
            "reason": self.reason,
            "first_conflict": self.first_conflict,
            "applied": self.applied,
            "conflicts": self.conflicts,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


def _connect(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise TableNotFoundError(f"Database file does not exist: {db_path}")
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(
        f"PRAGMA table_info({quote_identifier(table)})"
    ).fetchall()]


def plan_transform(
    db_path: str,
    table: str,
    mappings: Sequence[Mapping | dict[str, Any]],
    *,
    plan_id: str | None = None,
) -> BatchPlan:
    """Read the original physical rows and compute every output from snapshot.

    No database writes (including column creation) happen in this phase.
    """
    mapping_objects = [_coerce_mapping(item) for item in mappings]
    if not mapping_objects:
        raise BatchError("At least one mapping is required")
    targets = [mapping.target for mapping in mapping_objects]
    if len(set(targets)) != len(targets):
        raise BatchError(f"Duplicate target columns in mappings: {targets}")

    conn = _connect(db_path)
    try:
        identity = resolve_identity(conn, table, reserved_names=targets)
        existing_columns = _table_columns(conn, table)
        existing_lower = {name.lower() for name in existing_columns}
        for mapping in mapping_objects:
            if mapping.source.lower() not in existing_lower:
                raise BatchError(
                    f"Source column '{mapping.source}' does not exist on table '{table}'"
                )

        id_fragment, id_aliases = identity.select_expressions()
        column_fragment = ", ".join(quote_identifier(name) for name in existing_columns)
        sql = (
            f"SELECT {id_fragment}, {column_fragment} "
            f"FROM {quote_identifier(table)} "
            f"ORDER BY {identity.order_by_sql()}"
        )
        cursor = conn.execute(sql)
        raw_rows = cursor.fetchall()

        evaluators = [(mapping, mapping.evaluator()) for mapping in mapping_objects]
        type_sets: dict[str, set[type]] = {target: set() for target in targets}
        row_plans: list[RowPlan] = []

        for order, raw_row in enumerate(raw_rows):
            key_values = tuple(raw_row[index] for index in range(len(id_aliases)))
            row_offset = len(id_aliases)
            snapshot = {
                name: raw_row[row_offset + index]
                for index, name in enumerate(existing_columns)
            }
            values: dict[str, Any] = {}
            for mapping, evaluator in evaluators:
                source_value = snapshot.get(mapping.source)
                produced = evaluator(source_value)
                values[mapping.target] = produced
                type_sets[mapping.target].add(type(produced))
            row_plans.append(
                RowPlan(
                    order=order,
                    key=key_values,
                    key_columns=identity.key_columns,
                    baseline=snapshot,
                    values=values,
                )
            )

        inferred = suggest_column_types(type_sets)
        column_types: dict[str, str] = {}
        target_columns: list[str] = []
        for mapping in mapping_objects:
            target = mapping.target
            target_columns.append(target)
            if target.lower() in existing_lower:
                continue
            if mapping.output_type:
                column_types[target] = mapping.output_type
            else:
                column_types[target] = sqlite_type_name(inferred.get(target, str))

        return BatchPlan(
            plan_id=plan_id or uuid.uuid4().hex,
            db_path=os.path.abspath(db_path),
            table=table,
            identity=identity,
            mappings=mapping_objects,
            rows=row_plans,
            target_columns=target_columns,
            column_types=column_types,
        )
    finally:
        conn.close()


def _coerce_mapping(item: Mapping | dict[str, Any]) -> Mapping:
    if isinstance(item, Mapping):
        return item
    if not isinstance(item, dict):
        raise BatchError(f"Mapping must be a Mapping or dict, got {type(item)!r}")
    if "source" not in item or "target" not in item:
        raise BatchError(f"Mapping requires 'source' and 'target': {item!r}")
    return Mapping(
        source=str(item["source"]),
        target=str(item["target"]),
        code=item.get("code"),
        func=item.get("func"),
        output_type=item.get("output_type"),
        imports=tuple(item.get("imports", ()) or ()),
    )


def _build_conflict(
    plan: BatchPlan,
    row_plan: RowPlan,
    index: int,
    code: str,
    message: str,
    changed: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    conflict: dict[str, Any] = {
        "index": index,
        "code": code,
        "table": plan.table,
        "key_columns": list(row_plan.key_columns),
        "key": row_plan.key_display,
        "message": message,
    }
    if changed:
        conflict["changed_columns"] = changed
    return conflict


def confirm_plan(
    plan: BatchPlan,
    *,
    conn: sqlite3.Connection | None = None,
) -> Receipt:
    """Re-check the plan against the current table and commit atomically.

    The check and all writes run in one ``BEGIN IMMEDIATE`` transaction so
    the conflict decision and the commit are not separated by a writer.
    """
    owns_connection = conn is None
    if owns_connection:
        conn = _connect(plan.db_path)
    assert conn is not None
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("BEGIN IMMEDIATE")

        # Re-resolve against the live schema: another batch may have added
        # columns (including a name that shadows the planned rowid alias).
        live_identity = resolve_identity(conn, plan.table, reserved_names=plan.target_columns)
        live_columns = _table_columns(conn, plan.table)
        live_lower = {name.lower() for name in live_columns}

        for target, type_name in plan.column_types.items():
            if target.lower() not in live_lower:
                conn.execute(
                    f"ALTER TABLE {quote_identifier(plan.table)} "
                    f"ADD COLUMN {quote_identifier(target)} {type_name}"
                )
                live_columns.append(target)
                live_lower.add(target.lower())

        conflicts: list[dict[str, Any]] = []
        applied: list[dict[str, Any]] = []

        for index, row_plan in enumerate(plan.rows):
            current_cursor = conn.execute(
                f"SELECT * FROM {quote_identifier(plan.table)} "
                f"WHERE {live_identity.where_sql()}",
                [denormalize_bind_value(key) for key in row_plan.key],
            )
            current_row = current_cursor.fetchone()
            if current_row is None:
                conflicts.append(
                    _build_conflict(
                        plan,
                        row_plan,
                        index,
                        "row_missing",
                        "Planned row with key "
                        f"{_format_key(row_plan.key_columns, row_plan.key_display)} "
                        "no longer exists in the target table.",
                    )
                )
                continue

            current = {
                str(description[0]): current_row[column_index]
                for column_index, description in enumerate(current_cursor.description)
            }
            current_json = normalize_jsonable(current)

            changed: dict[str, dict[str, Any]] = {}
            for column, expected in row_plan.baseline.items():
                actual = current_json.get(column)
                if normalize_jsonable(expected) != actual:
                    changed[column] = {
                        "expected_at_plan": normalize_jsonable(expected),
                        "current_before_commit": actual,
                    }
            if changed:
                detail = ", ".join(
                    f"{column}: {item['expected_at_plan']!r} -> {item['current_before_commit']!r}"
                    for column, item in changed.items()
                )
                conflicts.append(
                    _build_conflict(
                        plan,
                        row_plan,
                        index,
                        "externally_modified",
                        "Planned row with key "
                        f"{_format_key(row_plan.key_columns, row_plan.key_display)} "
                        "was changed externally after the plan was checked: "
                        f"{detail}.",
                        changed=changed,
                    )
                )
                continue

            update_sql = (
                f"UPDATE {quote_identifier(plan.table)} SET "
                + ", ".join(f"{quote_identifier(target)} = ?" for target in row_plan.values)
                + f" WHERE {live_identity.where_sql()}"
            )
            args = [
                bind_value(denormalize_bind_value(value))
                for value in row_plan.values.values()
            ]
            args.extend(
                bind_value(denormalize_bind_value(key)) for key in row_plan.key
            )
            update_cursor = conn.execute(update_sql, args)
            if update_cursor.rowcount not in (0, 1):
                raise BatchError(
                    f"Update for key {row_plan.key_display} matched "
                    f"{update_cursor.rowcount} rows; refusing to continue."
                )
            applied.append(
                {
                    "key_columns": list(row_plan.key_columns),
                    "key": row_plan.key_display,
                    "changes": normalize_jsonable(row_plan.values),
                }
            )

        if conflicts:
            conn.execute("ROLLBACK")
            receipt = Receipt(
                status="rejected",
                plan_id=plan.plan_id,
                db_path=plan.db_path,
                table=plan.table,
                identity=plan.identity.to_dict(),
                key_columns=list(plan.identity.key_columns),
                rows_planned=len(plan.rows),
                rows_applied=0,
                columns=list(plan.target_columns),
                transaction="rolled_back",
                conflicts=conflicts,
                reason=conflicts[0]["message"],
            )
            raise ConflictError(receipt)

        conn.execute("COMMIT")
        return Receipt(
            status="applied",
            plan_id=plan.plan_id,
            db_path=plan.db_path,
            table=plan.table,
            identity=live_identity.to_dict(),
            key_columns=list(live_identity.key_columns),
            rows_planned=len(plan.rows),
            rows_applied=len(applied),
            columns=list(plan.target_columns),
            transaction="committed",
            applied=applied,
        )
    except ConflictError:
        raise
    except Exception:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        if owns_connection:
            conn.close()


def _format_key(key_columns: Sequence[str], key_display: Any) -> str:
    if len(key_columns) == 1:
        return f"{key_columns[0]}={key_display!r}"
    pairs = ", ".join(f"{name}={value!r}" for name, value in zip(key_columns, key_display))
    return f"({pairs})"


def run_batch(
    db_path: str,
    table: str,
    mappings: Sequence[Mapping | dict[str, Any]],
    *,
    plan_id: str | None = None,
) -> Receipt:
    """Plan and immediately confirm in one process (still runs the re-check)."""
    plan = plan_transform(db_path, table, mappings, plan_id=plan_id)
    return confirm_plan(plan)
