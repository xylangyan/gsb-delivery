"""Byte-budgeted, recoverable batch writes for PyMySQL.

The regular :meth:`pymysql.cursors.Cursor.execute` entry keeps its original
single-statement behaviour and return format.  This module adds an additive
batch entry point for repository imports that hand incoming rows to a batch
writer in fixed-size chunks.

The receiver enforces a maximum size for *one* write's SQL body.  That limit
is measured on the UTF-8 encoded SQL text that would actually hit the wire
(after MySQL escaping), never on Python character counts: an emoji is four
UTF-8 bytes and escaping a quote or newline adds bytes as well.

Rows are packed greedily into multi-row ``INSERT`` statements without ever
exceeding the configured byte budget.  A row whose singleton statement is
already too large is never sent; it is recorded as an explicit
:class:`Rejection` carrying its original business key and reason, while later
rows continue to be processed.

Every executed batch produces a :class:`WriteReceipt` with the actual body
length and the committed progress.  A :class:`BatchLedger` (SQLite, in-memory
by default) keeps receipts, rejection records and the latest durable view of
each business key.  :meth:`BatchWriter.recover` replays an incoming archive in
its original order, reconciles acknowledgements lost on disconnected
connections against the durable business records, and applies a monotonic
revision guard so a late redelivery of an older revision can never roll a
current record backwards.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .converters import escape_item, escape_str

DEFAULT_MAX_SQL_BYTES = 1_048_576

REASON_BODY_TOO_LARGE = "sql_body_exceeds_receive_limit"
REASON_STALE_REVISION = "stale_revision_redelivery"
REASON_REVISION_CONFLICT = "same_revision_conflicting_payload"

STATUS_COMMITTED = "committed"
STATUS_RECOVERED = "recovered_confirmed"
STATUS_COMPLETED = "completed"
STATUS_INTERRUPTED = "interrupted"

KEY_ALIASES = (
    "key",
    "business_key",
    "biz_key",
    "businesskey",
    "record_key",
    "id",
    "pk",
    "业务键",
    "主键",
    "键",
    "物料键",
)
REMARK_ALIASES = (
    "remark",
    "remarks",
    "note",
    "notes",
    "comment",
    "comments",
    "value",
    "remark_text",
    "备注",
    "备注内容",
    "备注信息",
    "说明",
)
REVISION_ALIASES = (
    "revision",
    "rev",
    "version",
    "version_no",
    "修订",
    "修订号",
    "版本",
    "版本号",
)

_MISSING = object()
_INT_RE = re.compile(r"-?\d+")


def ut8_byte_length(text: str) -> int:
    """Return the UTF-8 byte length of ``text``."""
    return len(text.encode("utf-8"))


utf8_byte_length = ut8_byte_length


def sql_body_byte_length(sql: str) -> int:
    """Return the actual wire byte length of a complete SQL body."""
    return ut8_byte_length(sql)


def body_byte_length(sql: str) -> int:
    return sql_body_byte_length(sql)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def normalize_key(key: Any) -> Any:
    """Normalize business keys so integer keys compare equal across stores."""
    if isinstance(key, bool):
        return int(key)
    if isinstance(key, int):
        return key
    if isinstance(key, str):
        stripped = key.strip()
        if _INT_RE.fullmatch(stripped):
            try:
                return int(stripped)
            except ValueError:
                pass
    return key


def _pick(
    mapping: Mapping[str, Any], aliases: Sequence[str], default: Any = _MISSING
) -> Any:
    for alias in aliases:
        if alias in mapping:
            return mapping[alias]
    lowered = {str(name).lower(): value for name, value in mapping.items()}
    for alias in aliases:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    if default is _MISSING:
        raise KeyError(f"none of the expected fields is present: {aliases}")
    return default


def _coerce_revision(value: Any) -> int:
    if value is None or value == "":
        return 1
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    match = _INT_RE.search(str(value).strip())
    return int(match.group(0)) if match else 1


def render_literal(value: Any) -> str:
    """Render a Python value as a MySQL SQL literal using PyMySQL escaping."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, str):
        return escape_str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return escape_item(value)
    if isinstance(value, (bytes, bytearray)):
        return "_binary X'%s'" % bytes(value).hex()
    return escape_str(str(value))


def quote_identifier(name: Any) -> str:
    return "`" + str(name).replace("`", "``") + "`"


@dataclass
class BatchItem:
    """One incoming business row with original key, revision and remark."""

    key: Any
    remark: Any = ""
    revision: int = 1
    seq: int = -1
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def business_key(self) -> Any:
        return self.key

    @property
    def original_key(self) -> Any:
        return self.key

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "business_key": self.key,
            "revision": self.revision,
            "remark": self.remark,
            "seq": self.seq,
            "extra": self.extra,
        }


def coerce_item(raw: Any, seq: int = 0) -> BatchItem:
    """Convert a mapping, tuple, object or :class:`BatchItem` into an item."""
    if isinstance(raw, BatchItem):
        if raw.seq < 0:
            raw.seq = seq
        return raw

    if isinstance(raw, Mapping):
        key = _pick(raw, KEY_ALIASES)
        remark = _pick(raw, REMARK_ALIASES, default="")
        revision = _coerce_revision(_pick(raw, REVISION_ALIASES, default=1))
        known = {
            alias.lower()
            for alias in (*KEY_ALIASES, *REMARK_ALIASES, *REVISION_ALIASES)
        }
        extra = {
            str(name): value
            for name, value in raw.items()
            if str(name).lower() not in known
        }
        return BatchItem(
            key=normalize_key(key),
            remark=remark,
            revision=revision,
            seq=seq,
            extra=extra,
        )

    if isinstance(raw, (list, tuple)):
        if len(raw) == 2:
            key, remark = raw
            revision = 1
        elif len(raw) >= 3:
            key, revision, remark = raw[0], raw[1], raw[2]
        else:
            raise ValueError(f"batch row must have at least key and remark: {raw!r}")
        return BatchItem(
            key=normalize_key(key),
            remark=remark,
            revision=_coerce_revision(revision),
            seq=seq,
        )

    key = getattr(raw, "key", None)
    if key is None:
        key = getattr(
            raw,
            "business_key",
            getattr(raw, "biz_key", getattr(raw, "id", None)),
        )
    if key is None:
        raise TypeError(f"cannot derive a business key from row {raw!r}")
    remark = getattr(raw, "remark", getattr(raw, "note", getattr(raw, "comment", "")))
    revision = getattr(raw, "revision", getattr(raw, "rev", getattr(raw, "version", 1)))
    return BatchItem(
        key=normalize_key(key),
        remark=remark,
        revision=_coerce_revision(revision),
        seq=seq,
    )


def load_records(source: Any) -> list[Any]:
    """Load records from a path (JSON/JSONL/CSV) or pass collections through."""
    if source is None:
        return []
    if isinstance(source, (BatchItem, Mapping)):
        return [source]
    if isinstance(source, (list, tuple)):
        return list(source)
    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"incoming archive not found: {path}")
        suffix = path.suffix.lower()
        text = path.read_text(encoding="utf-8")
        if suffix in (".jsonl", ".ndjson"):
            records = []
            for line_number, line in enumerate(text.splitlines(), 1):
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError as exc:
                        raise ValueError(
                            f"invalid JSONL on line {line_number} of {path}"
                        ) from exc
            return records
        if suffix == ".csv":
            return list(csv.DictReader(io.StringIO(text)))
        data = json.loads(text)
        if isinstance(data, list):
            return data
        if isinstance(data, Mapping):
            for field_name in ("records", "rows", "items", "incoming", "data"):
                if isinstance(data.get(field_name), list):
                    return data[field_name]
        raise ValueError(f"unsupported archive structure in {path}")
    if isinstance(source, Iterable):
        return list(source)
    raise TypeError(f"unsupported incoming records source: {type(source)!r}")


@dataclass
class BatchPlan:
    """A packed, ready-to-execute multi-row INSERT."""

    sql: str
    body_length: int
    items: list[BatchItem]
    fragments: list[str]
    batch_seq: int


@dataclass
class PackMeter:
    """Tracks the resident size of the streaming packer buffers."""

    peak_pending_bytes: int = 0
    peak_candidate_bytes: int = 0

    def observe_pending(self, size: int) -> None:
        self.peak_pending_bytes = max(self.peak_pending_bytes, size)

    def observe_candidate(self, size: int) -> None:
        self.peak_candidate_bytes = max(self.peak_candidate_bytes, size)


class BytePacker:
    """Greedy byte-budget packer that keeps only one batch resident."""

    def __init__(
        self,
        *,
        max_sql_bytes: int,
        table: str,
        key_column: str = "key",
        remark_column: str = "remark",
        revision_column: str | None = None,
        quote_identifiers: bool = False,
        meter: PackMeter | None = None,
        batch_seq_start: int = 0,
    ) -> None:
        if max_sql_bytes <= 0:
            raise ValueError("max_sql_bytes must be positive")
        self.max_sql_bytes = int(max_sql_bytes)
        self.table = table
        self.key_column = key_column
        self.remark_column = remark_column
        self.revision_column = revision_column
        self.quote_identifiers = quote_identifiers
        self.meter = meter or PackMeter()
        self.batch_seq = batch_seq_start
        identifier = quote_identifier if quote_identifiers else lambda name: str(name)
        columns = [key_column]
        if revision_column is not None:
            columns.append(revision_column)
        columns.append(remark_column)
        column_list = "(" + ",".join(identifier(column) for column in columns) + ")"
        self.prefix = f"INSERT INTO {identifier(table)} {column_list} VALUES "
        self._items: list[BatchItem] = []
        self._fragments: list[str] = []
        self._bytes = 0

    def fragment_for(self, item: BatchItem) -> str:
        values = [render_literal(item.key)]
        if self.revision_column is not None:
            values.append(render_literal(item.revision))
        values.append(render_literal(item.remark))
        return "(" + ",".join(values) + ")"

    def rejection_for(self, item: BatchItem, body_length: int) -> Rejection:
        return Rejection(
            business_key=item.key,
            reason=REASON_BODY_TOO_LARGE,
            body_length=body_length,
            limit=self.max_sql_bytes,
            seq=item.seq,
            revision=item.revision,
            detail=(
                f"singleton SQL body is {body_length} UTF-8 bytes; "
                f"receive limit is {self.max_sql_bytes} bytes"
            ),
        )

    def _plan(self) -> BatchPlan:
        sql = self.prefix + ",".join(self._fragments)
        plan = BatchPlan(
            sql=sql,
            body_length=sql_body_byte_length(sql),
            items=list(self._items),
            fragments=list(self._fragments),
            batch_seq=self.batch_seq,
        )
        self.batch_seq += 1
        return plan

    def _reset(self) -> None:
        self._items = []
        self._fragments = []
        self._bytes = 0

    def add(self, item: BatchItem) -> tuple[Rejection | None, BatchPlan | None]:
        """Add an item; return its oversized rejection and any flushed plan."""
        fragment = self.fragment_for(item)
        singleton_length = ut8_byte_length(self.prefix + fragment)
        if singleton_length > self.max_sql_bytes:
            return self.rejection_for(item, singleton_length), None

        flushed: BatchPlan | None = None
        fragment_bytes = ut8_byte_length(fragment)
        if self._fragments:
            candidate_bytes = self._bytes + 1 + fragment_bytes
            self.meter.observe_candidate(candidate_bytes)
            if candidate_bytes > self.max_sql_bytes:
                flushed = self._plan()
                self._reset()
        self._items.append(item)
        self._fragments.append(fragment)
        self._bytes = (
            singleton_length if not self._bytes else self._bytes + 1 + fragment_bytes
        )
        self.meter.observe_pending(self._bytes)
        return None, flushed

    def finish(self) -> BatchPlan | None:
        if not self._fragments:
            return None
        plan = self._plan()
        self._reset()
        return plan

    def singleton_plan(self, item: BatchItem) -> BatchPlan:
        """Build a one-row plan for ``item`` without touching the buffer."""
        fragment = self.fragment_for(item)
        sql = self.prefix + fragment
        return BatchPlan(
            sql=sql,
            body_length=sql_body_byte_length(sql),
            items=[item],
            fragments=[fragment],
            batch_seq=self.batch_seq,
        )


def pack_batches(
    records: Iterable[Any],
    *,
    max_sql_bytes: int,
    table: str,
    key_column: str = "key",
    remark_column: str = "remark",
    revision_column: str | None = None,
    quote_identifiers: bool = False,
) -> tuple[list[BatchPlan], list[Rejection]]:
    """Materialize packed plans and rejections for records (inspection helper)."""
    packer = BytePacker(
        max_sql_bytes=max_sql_bytes,
        table=table,
        key_column=key_column,
        remark_column=remark_column,
        revision_column=revision_column,
        quote_identifiers=quote_identifiers,
    )
    plans: list[BatchPlan] = []
    rejections: list[Rejection] = []
    for input_seq, raw in enumerate(records):
        item = coerce_item(raw, input_seq)
        rejection, flushed = packer.add(item)
        if rejection is not None:
            rejections.append(rejection)
        if flushed is not None:
            plans.append(flushed)
    final_plan = packer.finish()
    if final_plan is not None:
        plans.append(final_plan)
    return plans, rejections


@dataclass
class WriteReceipt:
    """Receipt for one executed (or durably confirmed) write batch."""

    receipt_id: str
    job_id: str
    batch_seq: int
    body_length: int
    row_count: int
    keys: list[Any]
    revisions: list[int]
    committed_progress: int
    status: str = STATUS_COMMITTED
    recovered: bool = False
    created_at: str = field(default_factory=_now)

    @property
    def actual_body_length(self) -> int:
        return self.body_length

    @property
    def sql_body_bytes(self) -> int:
        return self.body_length

    @property
    def body_bytes(self) -> int:
        return self.body_length

    @property
    def byte_length(self) -> int:
        return self.body_length

    @property
    def length(self) -> int:
        return self.body_length

    @property
    def size(self) -> int:
        return self.body_length

    @property
    def committed(self) -> int:
        return self.committed_progress

    @property
    def progress(self) -> int:
        return self.committed_progress

    @property
    def committed_count(self) -> int:
        return self.committed_progress

    @property
    def committed_rows(self) -> int:
        return self.committed_progress

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "job_id": self.job_id,
            "batch_seq": self.batch_seq,
            "body_length": self.body_length,
            "actual_body_length": self.body_length,
            "sql_body_bytes": self.body_length,
            "row_count": self.row_count,
            "keys": list(self.keys),
            "revisions": list(self.revisions),
            "committed_progress": self.committed_progress,
            "committed": self.committed_progress,
            "progress": self.committed_progress,
            "status": self.status,
            "recovered": self.recovered,
            "created_at": self.created_at,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclass
class Rejection:
    """An explicitly rejected incoming row with its original business key."""

    business_key: Any
    reason: str
    body_length: int
    limit: int
    seq: int = -1
    revision: int = 1
    detail: str = ""
    job_id: str | None = None
    created_at: str = field(default_factory=_now)

    @property
    def key(self) -> Any:
        return self.business_key

    @property
    def original_key(self) -> Any:
        return self.business_key

    @property
    def actual_body_length(self) -> int:
        return self.body_length

    @property
    def sql_body_bytes(self) -> int:
        return self.body_length

    @property
    def byte_limit(self) -> int:
        return self.limit

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.business_key,
            "business_key": self.business_key,
            "original_key": self.business_key,
            "reason": self.reason,
            "body_length": self.body_length,
            "actual_body_length": self.body_length,
            "sql_body_bytes": self.body_length,
            "limit": self.limit,
            "byte_limit": self.limit,
            "seq": self.seq,
            "revision": self.revision,
            "detail": self.detail,
            "job_id": self.job_id,
            "created_at": self.created_at,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclass
class StaleRecord:
    """A redelivery blocked by the revision guard from regressing a record."""

    business_key: Any
    incoming_revision: int
    current_revision: int
    seq: int
    reason: str = REASON_STALE_REVISION
    current_remark: Any = None
    created_at: str = field(default_factory=_now)

    @property
    def key(self) -> Any:
        return self.business_key

    @property
    def revision(self) -> int:
        return self.incoming_revision

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.business_key,
            "business_key": self.business_key,
            "incoming_revision": self.incoming_revision,
            "revision": self.incoming_revision,
            "current_revision": self.current_revision,
            "current_remark": self.current_remark,
            "seq": self.seq,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass
class BatchResult:
    """Outcome of a batch write or recovery run."""

    job_id: str
    status: str = STATUS_COMPLETED
    total: int = 0
    legal: int = 0
    written_items: int = 0
    batches: int = 0
    recovered_batches: int = 0
    receipts: list[WriteReceipt] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)
    superseded: list[StaleRecord] = field(default_factory=list)
    committed_progress: int = 0
    error: str | None = None
    interrupted_batch_seq: int | None = None

    @property
    def completed(self) -> bool:
        return self.status == STATUS_COMPLETED and self.error is None

    @property
    def rejected_count(self) -> int:
        return len(self.rejections)

    @property
    def rejected(self) -> list[Rejection]:
        return self.rejections

    @property
    def round_trips(self) -> int:
        return self.batches

    @property
    def batch_count(self) -> int:
        return self.batches

    @property
    def write_count(self) -> int:
        return self.batches

    @property
    def committed(self) -> int:
        return self.committed_progress

    @property
    def progress(self) -> int:
        return self.committed_progress

    @property
    def processed(self) -> int:
        return self.total

    @property
    def written_count(self) -> int:
        return self.written_items

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "completed": self.completed,
            "total": self.total,
            "processed": self.total,
            "legal": self.legal,
            "written_items": self.written_items,
            "written_count": self.written_items,
            "batches": self.batches,
            "batch_count": self.batches,
            "round_trips": self.batches,
            "write_count": self.batches,
            "recovered_batches": self.recovered_batches,
            "receipts": [receipt.to_dict() for receipt in self.receipts],
            "receipt_count": len(self.receipts),
            "rejections": [rejection.to_dict() for rejection in self.rejections],
            "rejected": [rejection.to_dict() for rejection in self.rejections],
            "rejected_count": len(self.rejections),
            "superseded": [stale.to_dict() for stale in self.superseded],
            "stale_count": len(self.superseded),
            "committed_progress": self.committed_progress,
            "committed": self.committed_progress,
            "progress": self.committed_progress,
            "error": self.error,
            "interrupted_batch_seq": self.interrupted_batch_seq,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


class BatchLedger:
    """Durable audit ledger for receipts, rejections and current business view.

    SQLite keeps rejection records and their reasons queryable after the
    importing process has exited.  ``path=None`` uses a private in-memory
    database.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.path = str(path) if path is not None else ":memory:"
        self._clock = clock or _now
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._create_schema()

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS batch_jobs (
                job_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL DEFAULT 'write',
                status TEXT NOT NULL,
                max_sql_bytes INTEGER,
                table_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS write_receipts (
                receipt_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                batch_seq INTEGER NOT NULL,
                body_length INTEGER NOT NULL,
                row_count INTEGER NOT NULL,
                keys_json TEXT NOT NULL,
                revisions_json TEXT NOT NULL,
                committed_progress INTEGER NOT NULL,
                status TEXT NOT NULL,
                recovered INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rejections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT,
                input_seq INTEGER,
                business_key TEXT NOT NULL,
                revision INTEGER,
                reason TEXT NOT NULL,
                body_length INTEGER NOT NULL,
                byte_limit INTEGER NOT NULL,
                detail TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS business_current (
                table_name TEXT NOT NULL,
                business_key TEXT NOT NULL,
                revision INTEGER NOT NULL,
                remark TEXT,
                input_seq INTEGER,
                receipt_id TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (table_name, business_key)
            );
            CREATE TABLE IF NOT EXISTS batch_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> BatchLedger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def ensure_job(
        self,
        job_id: str,
        *,
        kind: str = "write",
        status: str = STATUS_COMPLETED,
        max_sql_bytes: int | None = None,
        table: str | None = None,
        detail: str | None = None,
    ) -> None:
        timestamp = self._clock()
        self._conn.execute(
            """
            INSERT INTO batch_jobs (job_id, kind, status, max_sql_bytes, table_name,
                                     created_at, updated_at, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at,
                detail = COALESCE(excluded.detail, batch_jobs.detail)
            """,
            (
                job_id,
                kind,
                status,
                max_sql_bytes,
                table,
                timestamp,
                timestamp,
                detail,
            ),
        )
        self._conn.commit()

    def set_job_status(
        self, job_id: str, status: str, detail: str | None = None
    ) -> None:
        self._conn.execute(
            "UPDATE batch_jobs SET status = ?, updated_at = ?, "
            "detail = COALESCE(?, detail) WHERE job_id = ?",
            (status, self._clock(), detail, job_id),
        )
        self._conn.commit()

    def add_event(
        self, job_id: str | None, kind: str, payload: Mapping[str, Any]
    ) -> None:
        self._conn.execute(
            "INSERT INTO batch_events (job_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                job_id,
                kind,
                json.dumps(payload, ensure_ascii=False, default=str),
                self._clock(),
            ),
        )
        self._conn.commit()

    def add_receipt(self, receipt: WriteReceipt) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO write_receipts
                (receipt_id, job_id, batch_seq, body_length, row_count, keys_json,
                 revisions_json, committed_progress, status, recovered, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.receipt_id,
                receipt.job_id,
                receipt.batch_seq,
                receipt.body_length,
                receipt.row_count,
                json.dumps(list(receipt.keys), ensure_ascii=False, default=str),
                json.dumps(list(receipt.revisions)),
                receipt.committed_progress,
                receipt.status,
                1 if receipt.recovered else 0,
                receipt.created_at,
            ),
        )
        self._conn.commit()

    def record_rejection(self, rejection: Rejection) -> None:
        self._conn.execute(
            """
            INSERT INTO rejections
                (job_id, input_seq, business_key, revision, reason, body_length,
                 byte_limit, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rejection.job_id,
                rejection.seq,
                str(rejection.business_key),
                rejection.revision,
                rejection.reason,
                rejection.body_length,
                rejection.limit,
                rejection.detail,
                rejection.created_at,
            ),
        )
        self._conn.commit()

    def upsert_current(
        self,
        key: Any,
        revision: int,
        remark: Any,
        *,
        table_name: str = "material",
        seq: int = -1,
        receipt_id: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO business_current (table_name, business_key, revision, remark,
                                          input_seq, receipt_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(table_name, business_key) DO UPDATE SET
                revision = excluded.revision,
                remark = excluded.remark,
                input_seq = excluded.input_seq,
                receipt_id = excluded.receipt_id,
                updated_at = excluded.updated_at
            WHERE excluded.revision >= business_current.revision
            """,
            (
                table_name,
                str(key),
                int(revision),
                None if remark is None else str(remark),
                seq,
                receipt_id,
                self._clock(),
            ),
        )
        self._conn.commit()

    def current(self, table_name: str | None = None) -> dict[Any, tuple[int, Any]]:
        if table_name is None:
            rows = self._conn.execute(
                "SELECT business_key, revision, remark FROM business_current"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT business_key, revision, remark FROM business_current "
                "WHERE table_name = ?",
                (table_name,),
            ).fetchall()
        return {
            normalize_key(row["business_key"]): (
                int(row["revision"]),
                row["remark"],
            )
            for row in rows
        }

    def receipts(self, job_id: str | None = None) -> list[dict[str, Any]]:
        if job_id is None:
            rows = self._conn.execute(
                "SELECT * FROM write_receipts ORDER BY rowid"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM write_receipts WHERE job_id = ? ORDER BY rowid",
                (job_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["keys"] = json.loads(item.pop("keys_json"))
            item["revisions"] = json.loads(item.pop("revisions_json"))
            item["recovered"] = bool(item["recovered"])
            result.append(item)
        return result

    def rejections(self, job_id: str | None = None) -> list[dict[str, Any]]:
        if job_id is None:
            rows = self._conn.execute("SELECT * FROM rejections ORDER BY id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM rejections WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
        return [dict(row) for row in rows]


class _SinkAdapter:
    """Adapt a connection/cursor, a duck-typed receiver or an execute callable."""

    _METHOD_NAMES = ("execute", "execute_sql", "submit", "send")

    def __init__(
        self,
        target: Any = None,
        *,
        executor: Callable[..., Any] | None = None,
        cursor: Any = None,
        connection: Any = None,
        receiver: Any = None,
    ) -> None:
        target = target if target is not None else receiver
        self._cursor: Any = None
        self._connection: Any = None
        if executor is not None:
            self.execute = executor
        elif cursor is not None:
            self._cursor = cursor
            self.execute = cursor.execute
        elif connection is not None:
            self._connection = connection
            self._cursor = connection.cursor()
            self.execute = self._cursor.execute
        elif target is None:
            raise TypeError(
                "BatchWriter requires a cursor, connection or execute callable as target"
            )
        elif callable(target) and not hasattr(target, "execute"):
            self.execute = target
        elif hasattr(target, "execute"):
            self._cursor = target
            self.execute = target.execute
        elif hasattr(target, "cursor"):
            self._connection = target
            self._cursor = target.cursor()
            self.execute = self._cursor.execute
        else:
            for method_name in self._METHOD_NAMES[1:]:
                method = getattr(target, method_name, None)
                if callable(method):
                    self.execute = method
                    break
            else:
                raise TypeError(
                    f"unsupported batch target {type(target)!r}: expected a Connection, "
                    "Cursor, receiver with execute(), or execute callable"
                )

    @property
    def supports_fetch(self) -> bool:
        return self._cursor is not None and hasattr(self._cursor, "fetchall")

    def commit(self) -> None:
        connection = getattr(self._cursor, "connection", None) or self._connection
        if connection is not None and hasattr(connection, "commit"):
            connection.commit()

    def fetch_current(
        self,
        *,
        table: str,
        key_column: str,
        remark_column: str,
        revision_column: str | None,
        quote_identifiers: bool,
    ) -> list[tuple[Any, ...]] | None:
        if not self.supports_fetch:
            return None
        identifier = quote_identifier if quote_identifiers else lambda name: str(name)
        columns = [identifier(key_column)]
        if revision_column is not None:
            columns.append(identifier(revision_column))
        columns.append(identifier(remark_column))
        sql = f"SELECT {','.join(columns)} FROM {identifier(table)}"
        self.execute(sql)
        return list(self._cursor.fetchall())


def _normalize_state_value(value: Any) -> tuple[int, Any]:
    if isinstance(value, BatchItem):
        return value.revision, value.remark
    if isinstance(value, Mapping):
        revision = _coerce_revision(_pick(value, REVISION_ALIASES, default=1))
        remark = _pick(value, REMARK_ALIASES, default=None)
        return revision, remark
    if isinstance(value, (list, tuple)):
        if len(value) >= 2:
            return _coerce_revision(value[0]), value[1]
        return 1, value[0] if value else None
    return 1, value


def _normalize_state_mapping(raw: Any) -> dict[Any, tuple[int, Any]]:
    if raw is None:
        return {}
    if callable(raw):
        raw = raw()
    if isinstance(raw, Mapping):
        return {
            normalize_key(key): _normalize_state_value(value)
            for key, value in raw.items()
        }
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        state: dict[Any, tuple[int, Any]] = {}
        for row in raw:
            if isinstance(row, Mapping):
                key = normalize_key(_pick(row, KEY_ALIASES))
                state[key] = _normalize_state_value(row)
            elif isinstance(row, (list, tuple)) and row:
                key = normalize_key(row[0])
                if len(row) >= 3:
                    state[key] = (_coerce_revision(row[1]), row[2])
                elif len(row) == 2:
                    state[key] = _normalize_state_value(row[1])
                else:
                    state[key] = (1, row[0])
            else:
                raise TypeError(f"cannot interpret durable state row {row!r}")
        return state
    raise TypeError(f"unsupported durable state provider: {type(raw)!r}")


class BatchWriter:
    """Byte-budgeted, recoverable batch write entry point.

    ``target`` is a PyMySQL connection/cursor, a duck-typed receiver with
    ``execute(sql)`` (and optionally ``fetchall()``), or a plain execute
    callable.  ``max_sql_bytes`` is the inclusive UTF-8 byte ceiling for one
    executed SQL body; exactly the limit is accepted.
    """

    def __init__(
        self,
        target: Any = None,
        max_sql_bytes: int | None = None,
        *,
        table: str = "material",
        table_name: str | None = None,
        key_column: str = "key",
        biz_key_column: str | None = None,
        remark_column: str = "remark",
        note_column: str | None = None,
        revision_column: str | None = None,
        revision_column_name: str | None = None,
        quote_identifiers: bool = False,
        ledger: BatchLedger | None = None,
        ledger_path: str | Path | None = None,
        state: Any = None,
        state_provider: Any = None,
        executor: Callable[..., Any] | None = None,
        cursor: Any = None,
        connection: Any = None,
        receiver: Any = None,
        clock: Callable[[], str] | None = None,
        job_id: str | None = None,
        commit_each_batch: bool = True,
        raise_on_error: bool = False,
        max_bytes: int | None = None,
        max_body_bytes: int | None = None,
        byte_limit: int | None = None,
        limit: int | None = None,
        max_sql_length: int | None = None,
        bytes_limit: int | None = None,
        max_body_size: int | None = None,
        max_statement_bytes: int | None = None,
    ) -> None:
        limit_value = first_not_none(
            max_sql_bytes,
            max_bytes,
            max_body_bytes,
            byte_limit,
            limit,
            max_sql_length,
            bytes_limit,
            max_body_size,
            max_statement_bytes,
        )
        if limit_value is None:
            limit_value = DEFAULT_MAX_SQL_BYTES
        if int(limit_value) <= 0:
            raise ValueError("max_sql_bytes must be a positive integer")
        self.max_sql_bytes = int(limit_value)
        self.table = table_name or table
        self.key_column = biz_key_column or key_column
        self.remark_column = note_column or remark_column
        self.revision_column = revision_column_name or revision_column
        self.quote_identifiers = quote_identifiers
        self.clock = clock or _now
        self.job_id = job_id or _new_id("batch")
        self.commit_each_batch = commit_each_batch
        self.raise_on_error = raise_on_error
        self.meter = PackMeter()
        self.peak_resident_bytes = 0

        self.sink = _SinkAdapter(
            target,
            executor=executor,
            cursor=cursor,
            connection=connection,
            receiver=receiver,
        )
        if ledger is not None:
            self.ledger = ledger
        elif ledger_path is not None:
            self.ledger = BatchLedger(ledger_path, clock=self.clock)
        else:
            self.ledger = BatchLedger(clock=self.clock)
        self._state_provider = state_provider if state_provider is not None else state
        self._committed_items = 0

    def _new_job_id(self, suffix: str) -> str:
        return f"{self.job_id}-{suffix}-{uuid.uuid4().hex[:8]}"

    def _record_rejection(
        self,
        rejection: Rejection,
        result: BatchResult,
    ) -> Rejection:
        rejection.job_id = result.job_id
        result.rejections.append(rejection)
        self.ledger.record_rejection(rejection)
        self.ledger.add_event(result.job_id, REASON_BODY_TOO_LARGE, rejection.to_dict())
        return rejection

    def _execute_plan(
        self,
        plan: BatchPlan,
        result: BatchResult,
        *,
        recovered: bool = False,
        raise_on_error: bool | None = None,
    ) -> WriteReceipt | None:
        strict = self.raise_on_error if raise_on_error is None else raise_on_error
        if recovered:
            receipt = WriteReceipt(
                receipt_id=_new_id("rcpt"),
                job_id=result.job_id,
                batch_seq=plan.batch_seq,
                body_length=plan.body_length,
                row_count=len(plan.items),
                keys=[item.key for item in plan.items],
                revisions=[item.revision for item in plan.items],
                committed_progress=self._durable_key_count(),
                status=STATUS_RECOVERED,
                recovered=True,
                created_at=self.clock(),
            )
            result.receipts.append(receipt)
            result.recovered_batches += 1
            self.ledger.add_receipt(receipt)
            for item in plan.items:
                self.ledger.upsert_current(
                    item.key,
                    item.revision,
                    item.remark,
                    seq=item.seq,
                    receipt_id=receipt.receipt_id,
                )
            return receipt

        try:
            self.sink.execute(plan.sql)
            if self.commit_each_batch:
                self.sink.commit()
        except Exception as exc:
            result.status = STATUS_INTERRUPTED
            result.error = f"{type(exc).__name__}: {exc}"
            result.interrupted_batch_seq = plan.batch_seq
            self.ledger.set_job_status(
                result.job_id, STATUS_INTERRUPTED, detail=result.error
            )
            self.ledger.add_event(
                result.job_id,
                "write_failed",
                {
                    "batch_seq": plan.batch_seq,
                    "body_length": plan.body_length,
                    "keys": [item.key for item in plan.items],
                    "error": result.error,
                },
            )
            if strict:
                raise
            return None

        self._committed_items += len(plan.items)
        receipt = WriteReceipt(
            receipt_id=_new_id("rcpt"),
            job_id=result.job_id,
            batch_seq=plan.batch_seq,
            body_length=plan.body_length,
            row_count=len(plan.items),
            keys=[item.key for item in plan.items],
            revisions=[item.revision for item in plan.items],
            committed_progress=self._committed_items,
            status=STATUS_COMMITTED,
            created_at=self.clock(),
        )
        result.receipts.append(receipt)
        result.batches += 1
        result.written_items += len(plan.items)
        self.ledger.add_receipt(receipt)
        for item in plan.items:
            self.ledger.upsert_current(
                item.key,
                item.revision,
                item.remark,
                table_name=self.table,
                seq=item.seq,
                receipt_id=receipt.receipt_id,
            )
        self._apply_explicit_state(plan.items)
        self.peak_resident_bytes = max(
            self.peak_resident_bytes,
            self.meter.peak_pending_bytes,
            self.meter.peak_candidate_bytes,
            plan.body_length,
        )
        return receipt

    def _apply_explicit_state(self, items: list[BatchItem]) -> None:
        provider = self._state_provider
        if isinstance(provider, Mapping):
            for item in items:
                provider[normalize_key(item.key)] = (item.revision, item.remark)

    def _read_durable_state(self) -> dict[Any, tuple[int, Any]]:
        if self._state_provider is not None:
            return _normalize_state_mapping(self._state_provider)
        if self.sink.supports_fetch:
            try:
                rows = self.sink.fetch_current(
                    table=self.table,
                    key_column=self.key_column,
                    remark_column=self.remark_column,
                    revision_column=self.revision_column,
                    quote_identifiers=self.quote_identifiers,
                )
            except Exception:
                rows = None
            if rows is not None:
                state: dict[Any, tuple[int, Any]] = {}
                for row in rows:
                    if self.revision_column is not None:
                        key, revision, remark = row[0], row[1], row[2]
                    else:
                        key, remark = row[0], row[1]
                        revision = 1
                    state[normalize_key(key)] = (
                        _coerce_revision(revision),
                        remark,
                    )
                return state
        return self.ledger.current(self.table)

    def _durable_key_count(self) -> int:
        return len(self._read_durable_state())

    def write(
        self,
        records: Any,
        *,
        job_id: str | None = None,
        raise_on_error: bool | None = None,
    ) -> BatchResult:
        """Write records in input order under the byte budget.

        Over-quota rows become :class:`Rejection` records and processing
        continues.  A transport/receiver failure stops the run and returns a
        result with ``status="interrupted"`` instead of reporting completion;
        pass ``raise_on_error=True`` to let the exception propagate.
        """
        raw_records = (
            load_records(records) if isinstance(records, (str, Path)) else records
        )
        result_job_id = job_id or self._new_job_id("write")
        result = BatchResult(job_id=result_job_id)
        self.ledger.ensure_job(
            result_job_id,
            kind="write",
            status=STATUS_COMPLETED,
            max_sql_bytes=self.max_sql_bytes,
            table=self.table,
        )
        packer = BytePacker(
            max_sql_bytes=self.max_sql_bytes,
            table=self.table,
            key_column=self.key_column,
            remark_column=self.remark_column,
            revision_column=self.revision_column,
            quote_identifiers=self.quote_identifiers,
            meter=self.meter,
        )
        strict = self.raise_on_error if raise_on_error is None else raise_on_error

        for input_seq, raw in enumerate(raw_records):
            result.total += 1
            item = coerce_item(raw, input_seq)
            rejection, flushed = packer.add(item)
            if flushed is not None:
                self._execute_plan(flushed, result, raise_on_error=strict)
                if result.status == STATUS_INTERRUPTED:
                    break
            if rejection is not None:
                self._record_rejection(rejection, result)

        if result.status != STATUS_INTERRUPTED:
            final_plan = packer.finish()
            if final_plan is not None:
                self._execute_plan(final_plan, result, raise_on_error=strict)
            if result.status != STATUS_INTERRUPTED:
                result.status = STATUS_COMPLETED
                result.legal = result.written_items
                result.committed_progress = self._progress_from_durable(result)
                self.ledger.set_job_status(result_job_id, STATUS_COMPLETED)
        else:
            result.committed_progress = self._committed_items
        self.peak_resident_bytes = max(
            self.peak_resident_bytes,
            self.meter.peak_pending_bytes,
            self.meter.peak_candidate_bytes,
        )
        return result

    def _progress_from_durable(self, result: BatchResult) -> int:
        if self._state_provider is not None or self.sink.supports_fetch:
            try:
                return len(self._read_durable_state())
            except Exception:
                return result.written_items
        return result.written_items

    def recover(
        self,
        archive: Any = None,
        *,
        records: Any = None,
        archive_path: str | Path | None = None,
        job_id: str | None = None,
        raise_on_error: bool | None = None,
    ) -> BatchResult:
        """Recover an incoming archive in its original order.

        Durable business records are reconciled before writing.  Items already
        stored at the same revision and remark produce recovery receipts
        without another write; older revisions arriving as late redeliveries
        are superseded and never overwrite the current record.  Missing or
        newer items are packed and written under the same byte budget.
        """
        source = archive if archive is not None else records
        if archive_path is not None:
            source = archive_path
        raw_records = load_records(source)

        result_job_id = job_id or self._new_job_id("recover")
        result = BatchResult(job_id=result_job_id)
        self.ledger.ensure_job(
            result_job_id,
            kind="recovery",
            status=STATUS_COMPLETED,
            max_sql_bytes=self.max_sql_bytes,
            table=self.table,
        )
        durable = self._read_durable_state()
        self.ledger.add_event(
            result_job_id,
            "recovery_started",
            {"durable_keys": sorted(str(key) for key in durable)},
        )

        write_packer = BytePacker(
            max_sql_bytes=self.max_sql_bytes,
            table=self.table,
            key_column=self.key_column,
            remark_column=self.remark_column,
            revision_column=self.revision_column,
            quote_identifiers=self.quote_identifiers,
            meter=self.meter,
        )
        confirm_packer = BytePacker(
            max_sql_bytes=self.max_sql_bytes,
            table=self.table,
            key_column=self.key_column,
            remark_column=self.remark_column,
            revision_column=self.revision_column,
            quote_identifiers=self.quote_identifiers,
            meter=self.meter,
        )
        strict = self.raise_on_error if raise_on_error is None else raise_on_error

        for input_seq, raw in enumerate(raw_records):
            item = coerce_item(raw, input_seq)
            result.total += 1
            current = durable.get(normalize_key(item.key))
            if current is not None:
                current_revision, current_remark = current
                if item.revision < current_revision:
                    stale = StaleRecord(
                        business_key=item.key,
                        incoming_revision=item.revision,
                        current_revision=current_revision,
                        seq=item.seq,
                        current_remark=current_remark,
                        created_at=self.clock(),
                    )
                    result.superseded.append(stale)
                    self.ledger.add_event(
                        result_job_id, REASON_STALE_REVISION, stale.to_dict()
                    )
                    continue
                if item.revision == current_revision and item.remark == current_remark:
                    plan = confirm_packer.singleton_plan(item)
                    self._execute_plan(
                        plan, result, recovered=True, raise_on_error=strict
                    )
                    continue
                if item.revision == current_revision:
                    conflict = Rejection(
                        business_key=item.key,
                        reason=REASON_REVISION_CONFLICT,
                        body_length=0,
                        limit=self.max_sql_bytes,
                        seq=item.seq,
                        revision=item.revision,
                        detail=(
                            f"durable revision {current_revision} has remark "
                            f"{current_remark!r}; incoming remark {item.remark!r}"
                        ),
                        created_at=self.clock(),
                    )
                    self._record_rejection(conflict, result)
                    continue

            rejection, flushed = write_packer.add(item)
            if flushed is not None:
                self._execute_plan(flushed, result, raise_on_error=strict)
                if result.status == STATUS_INTERRUPTED:
                    break
                for committed_item in flushed.items:
                    durable[normalize_key(committed_item.key)] = (
                        committed_item.revision,
                        committed_item.remark,
                    )
            if rejection is not None:
                self._record_rejection(rejection, result)

        if result.status != STATUS_INTERRUPTED:
            write_final = write_packer.finish()
            if write_final is not None:
                self._execute_plan(write_final, result, raise_on_error=strict)
                if result.status != STATUS_INTERRUPTED:
                    for committed_item in write_final.items:
                        durable[normalize_key(committed_item.key)] = (
                            committed_item.revision,
                            committed_item.remark,
                        )
            result.status = STATUS_COMPLETED
            result.legal = (
                result.total - len(result.rejections) - len(result.superseded)
            )
            result.committed_progress = len(self._read_durable_state())
            self.ledger.set_job_status(result_job_id, STATUS_COMPLETED)
            self.ledger.add_event(
                result_job_id,
                "recovery_completed",
                {"committed_progress": result.committed_progress},
            )
        else:
            result.committed_progress = self._committed_items
        self.peak_resident_bytes = max(
            self.peak_resident_bytes,
            self.meter.peak_pending_bytes,
            self.meter.peak_candidate_bytes,
        )
        return result

    def replay(self, archive: Any = None, **kwargs: Any) -> BatchResult:
        """Alias for :meth:`recover` (replay an incoming sample/archive)."""
        return self.recover(archive, **kwargs)

    def rejections(self, job_id: str | None = None) -> list[dict[str, Any]]:
        """Return persisted rejection records with their reasons."""
        return self.ledger.rejections(job_id)

    def receipts(self, job_id: str | None = None) -> list[dict[str, Any]]:
        """Return persisted receipt records."""
        return self.ledger.receipts(job_id)

    def current_records(self) -> dict[Any, tuple[int, Any]]:
        """Return the durable current business view used for progress counts."""
        return self._read_durable_state()

    def close(self) -> None:
        self.ledger.close()

    run = write
    write_batch = write
    process = write
    import_rows = write
    write_rows = write
    batch_write_rows = write
    ingest = write
    resume = recover
    restore = recover


BatchImporter = BatchWriter
BatchImport = BatchWriter
BatchBatcher = BatchWriter
ByteBudgetBatchWriter = BatchWriter
BatchWriteEntry = BatchWriter

BatchReceipt = WriteReceipt
Receipt = WriteReceipt
BatchRejection = Rejection
BatchOutcome = BatchResult
ImportResult = BatchResult
WriteLedger = BatchLedger
BatchStore = BatchLedger


def batch_write(
    target: Any,
    records: Any,
    *,
    max_sql_bytes: int = DEFAULT_MAX_SQL_BYTES,
    table: str = "material",
    **options: Any,
) -> BatchResult:
    """Create a :class:`BatchWriter` and write ``records``."""
    writer = BatchWriter(target, max_sql_bytes, table=table, **options)
    return writer.write(records)


write_batch = batch_write
batch_import = batch_write
import_batch = batch_write
run_batch = batch_write
batch_write_rows = batch_write
write_rows = batch_write
import_rows = batch_write


def recover_batch(
    target: Any,
    archive: Any,
    *,
    max_sql_bytes: int = DEFAULT_MAX_SQL_BYTES,
    table: str = "material",
    **options: Any,
) -> BatchResult:
    """Create a :class:`BatchWriter` and recover/replay ``archive``."""
    writer = BatchWriter(target, max_sql_bytes, table=table, **options)
    return writer.recover(archive)


replay_batch = recover_batch
recover_import = recover_batch


__all__ = [
    "DEFAULT_MAX_SQL_BYTES",
    "REASON_BODY_TOO_LARGE",
    "REASON_STALE_REVISION",
    "REASON_REVISION_CONFLICT",
    "STATUS_COMMITTED",
    "STATUS_RECOVERED",
    "STATUS_COMPLETED",
    "STATUS_INTERRUPTED",
    "KEY_ALIASES",
    "REMARK_ALIASES",
    "REVISION_ALIASES",
    "BatchItem",
    "BatchPlan",
    "PackMeter",
    "BytePacker",
    "WriteReceipt",
    "BatchReceipt",
    "Receipt",
    "Rejection",
    "BatchRejection",
    "StaleRecord",
    "BatchResult",
    "BatchOutcome",
    "ImportResult",
    "BatchLedger",
    "WriteLedger",
    "BatchStore",
    "BatchWriter",
    "BatchImporter",
    "BatchImport",
    "BatchBatcher",
    "ByteBudgetBatchWriter",
    "BatchWriteEntry",
    "coerce_item",
    "load_records",
    "pack_batches",
    "render_literal",
    "quote_identifier",
    "normalize_key",
    "sql_body_byte_length",
    "body_byte_length",
    "ut8_byte_length",
    "utf8_byte_length",
    "first_not_none",
    "batch_write",
    "write_batch",
    "batch_import",
    "import_batch",
    "run_batch",
    "batch_write_rows",
    "write_rows",
    "import_rows",
    "recover_batch",
    "replay_batch",
    "recover_import",
]
