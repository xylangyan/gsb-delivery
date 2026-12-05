
"""Correction orders (更正单) for :class:`redbird.repos.CSVFileRepo`.

The ordinary query path can skip records that fail model conversion
(``errors_query="discard"``), but the classic update path converts *every*
row back into the item model before rewriting the file.  A single bad row
therefore makes a whole update fail even though the bad row should simply
be left untouched.

This module gives correction orders a submission path that works on the
raw CSV text:

* A correction order references the ledger version it was opened against
  (``base_version``), the 1-based CSV *logical* record number
  (``record_no``; quoted real newlines do not create new records) and the
  fields signed at claim time (``signed``).
* Resolution is identity based: the lineage journal records where every
  original record and every approved insert came from.  A later insert at
  the front shifts positions but the original occurrence is found by
  following the confirmed insert records -- never by matching field
  values, so a coincidentally equal row cannot become the target.
* Signed fields are checked against the current raw record.  Another
  writer changing only unsigned fields merges with this order; changing a
  signed dependency rejects the whole order before anything is written.
* Publication is atomic (temp file + ``os.replace``) and the order index
  makes resubmission idempotent: a repeated ``order_id`` replays the
  stored receipt with zero additional changes.

Unchanged records -- including bad records such as a non-integer ``qty``
and their embedded newlines -- are copied verbatim from the original
file text.
"""

from dataclasses import dataclass
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import csv
from pydantic import BaseModel, Field

try:  # pragma: no cover - typing fallback for old Python
    from typing import Literal
except ImportError:  # pragma: no cover
    from typing_extensions import Literal


FAULT_PRE_REPLACE = "pre_replace"
FAULT_POST_COMMIT = "post_commit"


class CorrectionError(Exception):
    """Base class for correction-order failures."""


class CorrectionRejected(CorrectionError):
    """The correction order is invalid or cannot be published."""


class CorrectionConflict(CorrectionRejected):
    """A signed field no longer matches the current ledger.

    The entire order is returned (rejected) and no part of it is written.
    """

    def __init__(self, message: str = "Correction order conflicts with the ledger",
                 order_id: Optional[str] = None, conflicts: Optional[List[dict]] = None):
        super().__init__(message)
        self.order_id = order_id
        self.conflicts = conflicts or []

    @property
    def field(self) -> Optional[str]:
        """First conflicting field name (the conflict field)."""
        return self.conflicts[0]["field"] if self.conflicts else None

    def __str__(self) -> str:
        if self.conflicts:
            conflict = self.conflicts[0]
            return (
                f"Correction {self.order_id!r} rejected: signed field "
                f"{conflict['field']!r} expected {conflict['expected']!r} but the "
                f"current logical record {conflict.get('record_no')} has "
                f"{conflict['actual']!r}"
            )
        return super().__str__()


class CorrectionNotFound(CorrectionRejected):
    """The referenced logical record or its lineage cannot be located."""


class SessionInterrupted(RuntimeError):
    """Fault-injection signal: the submitting session died at a hook point.

    This is raised by test/demo fault hooks to simulate a process or
    session interruption around the commit.  It is not a ledger error.
    """


@dataclass
class LogicalRecord:
    """One CSV logical record (a quoted field may span several physical lines)."""

    record_no: int
    fields: Dict[str, Optional[str]]
    text: str
    start: int
    end: int
    physical_start_line: int
    physical_end_line: int


def scan_logical_spans(text: str) -> List[Tuple[int, int]]:
    """Return ``(start, end)`` character spans of every CSV logical record.

    The scanner is quote aware: line breaks inside quoted fields (real
    newlines) are part of the same logical record.  ``""`` is treated as
    an escaped quote.  Spans include the record terminator when present.
    """
    spans: List[Tuple[int, int]] = []
    length = len(text)
    pos = 0
    while pos < length:
        start = pos
        in_quotes = False
        terminated = False
        while pos < length:
            char = text[pos]
            if in_quotes:
                if char == '"':
                    if pos + 1 < length and text[pos + 1] == '"':
                        pos += 2
                        continue
                    in_quotes = False
                    pos += 1
                    continue
                pos += 1
                continue
            if char == '"':
                in_quotes = True
                pos += 1
                continue
            if char == "\r":
                pos += 1
                if pos < length and text[pos] == "\n":
                    pos += 1
                spans.append((start, pos))
                terminated = True
                break
            if char == "\n":
                pos += 1
                spans.append((start, pos))
                terminated = True
                break
            pos += 1
        if not terminated:
            spans.append((start, length))
    return spans


def read_logical_records(filename: Union[str, "os.PathLike"],
                         headers: Optional[Sequence[str]] = None,
                         kwds_csv: Optional[dict] = None,
                         encoding: str = "utf-8") -> Tuple[str, List[LogicalRecord]]:
    """Read a CSV file into raw :class:`LogicalRecord` objects.

    Returns the verbatim header text (including its terminator) and the
    data records numbered from 1 in logical-record order.  The file is
    read as bytes and decoded without newline translation so that the
    original line endings and quoted newlines are represented exactly.
    """
    path = Path(filename)
    text = path.read_bytes().decode(encoding)
    spans = scan_logical_spans(text)
    if not spans:
        return "", []

    header_start, header_end = spans[0]
    header_text = text[header_start:header_end]
    csv_options = dict(kwds_csv or {})
    if headers is None:
        header_row = next(csv.reader(io.StringIO(header_text), **csv_options))
        headers = header_row
    headers = list(headers)

    records: List[LogicalRecord] = []
    for record_number, (start, end) in enumerate(spans[1:], start=1):
        record_text = text[start:end]
        reader = csv.DictReader(
            io.StringIO(record_text), fieldnames=headers, **csv_options
        )
        try:
            fields = dict(next(reader))
        except StopIteration:
            fields = {header: None for header in headers}
        records.append(LogicalRecord(
            record_no=record_number,
            fields=fields,
            text=record_text,
            start=start,
            end=end,
            physical_start_line=text.count("\n", 0, start) + 1,
            physical_end_line=text.count("\n", 0, end),
        ))
    return header_text, records


def detect_line_terminator(header_text: str) -> str:
    """Detect the record terminator used by the file from its header span."""
    if header_text.endswith("\r\n"):
        return "\r\n"
    if header_text.endswith("\r"):
        return "\r"
    return "\n"


def serialize_record(headers: Sequence[str], values: Mapping[str, Any],
                      kwds_csv: Optional[dict] = None,
                      lineterminator: Optional[str] = None) -> str:
    """Serialize one record with the CSV dialect options of the repo."""
    options = dict(kwds_csv or {})
    if lineterminator is not None:
        options["lineterminator"] = lineterminator
    else:
        options.setdefault("lineterminator", "\n")
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(headers), **options)
    row = {}
    for header in headers:
        value = values.get(header, "")
        row[header] = "" if value is None else value
    writer.writerow(row)
    return buffer.getvalue()


def to_raw_value(value: Any) -> str:
    """Render a submitted value the same way the CSV writer would."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def normalize_signed_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def values_match(expected: Any, actual: Any) -> bool:
    """Compare a signed value with a raw CSV field value.

    String equality is the primary rule (signatures are over the raw
    CSV text); a numeric fallback tolerates ``4`` versus ``"4.0"``.
    """
    expected_raw = normalize_signed_value(expected)
    actual_raw = "" if actual is None else str(actual)
    if expected_raw == actual_raw:
        return True
    try:
        return float(expected_raw) == float(actual_raw)
    except (ValueError, TypeError):
        return False


class CorrectionOrder(BaseModel):
    """A correction order (更正单) for one ledger mutation.

    Parameters
    ----------
    order_id : str
        Stable, caller-chosen identifier.  Resubmitting the same
        ``order_id`` is idempotent.
    base_version : int
        Ledger version opened/claimed when the order was signed.
    record_no : int, optional
        1-based CSV logical record number in ``base_version``.  Required
        for ``action="update"``.
    signed : dict
        Signed fields mapped to the expected raw values at claim time
        (the row's 已签字段).  Every entry is a precondition.
    changes : dict
        Fields to write.  Only these fields are changed; all other raw
        fields of the target record are preserved.
    action : {'update', 'insert'}
        ``update`` corrects the referenced record; ``insert`` adds a
        record (see ``item`` and ``position``).
    item : dict, optional
        Payload for an insert order (falls back to ``changes``).
    position : int or str, optional
        Insert position: ``'front'`` (default for inserts here is
        ``'end'`` unless given), ``'end'``, or a 1-based logical record
        number before which the row is inserted.
    writer, note : str, optional
        Human metadata recorded in the journal and receipt.
    """

    order_id: str
    base_version: int = Field(..., ge=1)
    record_no: Optional[int] = Field(default=None, ge=1)
    signed: Dict[str, Any] = Field(default_factory=dict)
    changes: Dict[str, Any] = Field(default_factory=dict)
    action: Literal["update", "insert"] = "update"
    item: Optional[Dict[str, Any]] = None
    position: Optional[Union[int, str]] = None
    writer: Optional[str] = None
    note: Optional[str] = None

    class Config:
        extra = "ignore"


class CorrectionReceipt(BaseModel):
    """Outcome of submitting a correction order."""

    order_id: str
    status: Literal["applied", "replayed"] = "applied"
    action: str = "update"
    base_version: int
    from_version: int = 1
    version: int = 1
    original_record_no: Optional[int] = None
    resolved_record_no: Optional[int] = None
    record_no: Optional[int] = None
    inserted_record_no: Optional[int] = None
    changed_fields: List[str] = Field(default_factory=list)
    actual_changes: int = 1
    replayed: bool = False
    sha256: Optional[str] = None
    writer: Optional[str] = None
    note: Optional[str] = None

    @property
    def original_position(self) -> Optional[int]:
        """Claimed logical record position in the base ledger version."""
        return self.original_record_no

    @property
    def new_position(self) -> Optional[int]:
        """Logical record position in the published ledger."""
        return self.record_no


_ORDER_ALIASES: Dict[str, List[str]] = {
    "order_id": ["order_id", "correction_id", "order_no", "cid", "id"],
    "base_version": ["base_version", "ledger_version", "version", "revision",
                     "base_revision", "opened_version"],
    "record_no": ["record_no", "logical_record_no", "logical_no", "row_no",
                  "row_number", "record_index", "line_no", "logical_row"],
    "signed": ["signed", "signed_fields", "signature", "signatures", "signed_values",
               "expected", "expected_values", "conditions"],
    "changes": ["changes", "values", "updates", "update_values", "fields",
                "new_values", "patch", "set_values"],
    "action": ["action", "type", "kind", "op", "operation"],
    "item": ["item", "insert_item", "row", "new_item", "record"],
    "position": ["position", "insert_position", "at", "place"],
    "writer": ["writer", "author", "submitter", "by", "operator"],
    "note": ["note", "comment", "reason", "memo", "description"],
}

_ACTION_ALIASES = {
    "update": "update", "edit": "update", "modify": "update", "change": "update",
    "correct": "update", "correction": "update",
    "insert": "insert", "add": "insert", "create": "insert", "append": "insert",
    "insert_row": "insert", "new": "insert",
}


def coerce_order(data: Union[CorrectionOrder, BaseModel, Mapping, Any]) -> CorrectionOrder:
    """Normalize a flexible order mapping (or model) into a CorrectionOrder.

    Accepts the canonical field names as well as common aliases used by
    callers and verification scripts.
    """
    if isinstance(data, CorrectionOrder):
        return data
    if isinstance(data, BaseModel):
        data = data.dict()
    if not isinstance(data, Mapping):
        fields = CorrectionOrder.__fields__
        data = {name: getattr(data, name, None) for name in fields}
    raw = dict(data)

    canonical: Dict[str, Any] = {}
    for canonical_name, aliases in _ORDER_ALIASES.items():
        for alias in aliases:
            if alias in raw and raw[alias] is not None:
                canonical[canonical_name] = raw[alias]
                break

    signed = canonical.get("signed")
    if isinstance(signed, (list, tuple)):
        merged: Dict[str, Any] = {}
        for entry in signed:
            if isinstance(entry, Mapping):
                key = entry.get("field") or entry.get("name") or entry.get("key")
                value = entry.get("expected", entry.get("value", entry.get("signed")))
                if key is not None:
                    merged[str(key)] = value
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                merged[str(entry[0])] = entry[1]
        canonical["signed"] = merged
    elif signed is None:
        canonical["signed"] = {}

    action = canonical.get("action")
    if isinstance(action, str):
        canonical["action"] = _ACTION_ALIASES.get(action.strip().lower(), action)

    for number_field in ("base_version", "record_no"):
        value = canonical.get(number_field)
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            canonical[number_field] = int(value.strip())

    if "order_id" not in canonical or canonical["order_id"] is None:
        raise CorrectionRejected("Correction order requires an order_id")
    if "base_version" not in canonical or canonical["base_version"] is None:
        raise CorrectionRejected("Correction order requires base_version")

    return CorrectionOrder(**canonical)


@dataclass
class _Workspace:
    header_text: str
    records: List[LogicalRecord]
    rows: List[Dict[str, Any]]
    state: Dict[str, Any]

    @property
    def version(self) -> int:
        return int(self.state["version"])

    @property
    def next_row_seq(self) -> int:
        return int(self.state.get("next_row_seq", len(self.rows) + 1))


class CorrectionLedger:
    """File-backed versioned ledger that applies :class:`CorrectionOrder`."""

    def __init__(self, repo: Any):
        self.repo = repo
        self.filename = Path(repo.filename)
        self.headers: List[str] = list(repo.get_headers())
        self.kwds_csv: dict = dict(getattr(repo, "kwds_csv", None) or {})
        self.ledger_dir = Path(str(self.filename) + ".ledger")
        self.snapshots_dir = self.ledger_dir / "snapshots"
        self.state_path = self.ledger_dir / "state.json"
        self.journal_path = self.ledger_dir / "journal.jsonl"
        self.orders_index_path = self.ledger_dir / "orders.json"
        self.lineage_prefix = "lineage-"

    # ------------------------------------------------------------------ paths
    def current_version(self) -> int:
        if self.state_path.exists():
            return int(json.loads(self.state_path.read_text(encoding="utf-8"))["version"])
        return 1

    def latest_snapshot(self) -> Optional[Path]:
        snapshots = sorted(self.snapshots_dir.glob("version-*.csv")) if self.snapshots_dir.is_dir() else []
        return snapshots[-1] if snapshots else None

    def journal_events(self) -> List[dict]:
        if not self.journal_path.exists():
            return []
        events = []
        for line in self.journal_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        return events

    def get_receipt(self, order_id: str) -> Optional[dict]:
        return self._load_orders_index().get(order_id)

    # ------------------------------------------------------------------ io
    def _atomic_write_bytes(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        self._atomic_write_bytes(
            path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8")
        )

    def _append_journal(self, event: dict) -> None:
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        with open(self.journal_path, "a", encoding="utf-8", newline="") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _load_orders_index(self) -> Dict[str, dict]:
        if not self.orders_index_path.exists():
            return {}
        return json.loads(self.orders_index_path.read_text(encoding="utf-8"))

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        try:
            descriptor = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            pass

    def _file_sha256(self) -> str:
        return hashlib.sha256(self.filename.read_bytes()).hexdigest()

    # ------------------------------------------------------------- ledger init
    def ensure_ledger(self) -> None:
        """Register the current CSV as ledger version 1 (idempotent)."""
        if self.state_path.exists():
            return
        self.ledger_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        if not self.filename.exists():
            self.repo.create(if_exists="ignore")
        data = self.filename.read_bytes()
        _, records = read_logical_records(
            self.filename, headers=self.headers, kwds_csv=self.kwds_csv
        )
        rows = []
        sequence = 1
        for record in records:
            rows.append({
                "row_id": f"row-{sequence:06d}",
                "origin_version": 1,
                "origin_record_no": record.record_no,
                "kind": "original",
            })
            sequence += 1
        state = {
            "ledger_id": hashlib.sha256(str(self.filename).encode("utf-8")).hexdigest()[:16],
            "version": 1,
            "sha256": hashlib.sha256(data).hexdigest(),
            "next_row_seq": sequence,
            "rows": rows,
        }
        self._atomic_write_json(self.state_path, state)
        self._atomic_write_bytes(self.snapshots_dir / "version-000001.csv", data)
        self._atomic_write_json(self.snapshots_dir / "lineage-000001.json", rows)
        self._atomic_write_json(self.orders_index_path, {})
        self._append_journal({
            "event": "ledger_registered",
            "version": 1,
            "sha256": state["sha256"],
            "logical_records": len(records),
        })

    def _load_workspace(self) -> _Workspace:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        header_text, records = read_logical_records(
            self.filename, headers=self.headers, kwds_csv=self.kwds_csv
        )
        current_sha = hashlib.sha256(self.filename.read_bytes()).hexdigest()
        if state.get("sha256") and state["sha256"] != current_sha:
            raise CorrectionError(
                f"Ledger file {self.filename} was modified outside the correction "
                "entry; refusing to resolve corrections against an unknown state."
            )
        return _Workspace(
            header_text=header_text,
            records=records,
            rows=list(state.get("rows", [])),
            state=state,
        )

    def _load_lineage(self, version: int) -> List[Dict[str, Any]]:
        if version == self.current_version() and self.state_path.exists():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            return list(state.get("rows", []))
        path = self.snapshots_dir / f"lineage-{version:06d}.json"
        if not path.exists():
            raise CorrectionNotFound(
                f"Ledger version {version} has no confirmed lineage record"
            )
        return json.loads(path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------- planning
    def _resolve_target(self, workspace: _Workspace, order: CorrectionOrder) -> Tuple[int, LogicalRecord, dict]:
        if order.base_version > workspace.version:
            raise CorrectionRejected(
                f"Order {order.order_id} references base version "
                f"{order.base_version} but the ledger is at version {workspace.version}"
            )
        if order.record_no is None:
            raise CorrectionRejected(
                f"Update order {order.order_id} must reference record_no"
            )
        base_rows = self._load_lineage(order.base_version)
        if order.record_no > len(base_rows):
            raise CorrectionNotFound(
                f"Order {order.order_id} references logical record "
                f"{order.record_no} of version {order.base_version}, which only has "
                f"{len(base_rows)} records"
            )
        origin = base_rows[order.record_no - 1]
        row_id = origin["row_id"]
        positions = {entry["row_id"]: index for index, entry in enumerate(workspace.rows)}
        if row_id not in positions:
            raise CorrectionNotFound(
                f"Original record {order.record_no} of ledger version "
                f"{order.base_version} (row {row_id}) cannot be found in the "
                "confirmed current lineage"
            )
        resolved_index = positions[row_id]
        if resolved_index >= len(workspace.records):
            raise CorrectionNotFound(
                f"Lineage for row {row_id} points beyond the current CSV records"
            )
        return resolved_index, workspace.records[resolved_index], origin

    def _check_signed(self, order: CorrectionOrder, record: LogicalRecord,
                      resolved_record_no: int) -> None:
        conflicts = []
        for field, expected in order.signed.items():
            if field not in self.headers:
                raise CorrectionRejected(
                    f"Order {order.order_id} signs unknown CSV field {field!r}; "
                    f"known fields: {self.headers}"
                )
            actual = record.fields.get(field)
            if not values_match(expected, actual):
                conflicts.append({
                    "field": field,
                    "expected": _json_safe(expected),
                    "actual": actual,
                    "record_no": resolved_record_no,
                })
        if conflicts:
            raise CorrectionConflict(
                order_id=order.order_id, conflicts=conflicts
            )

    @staticmethod
    def _normalize_position(position: Union[int, str, None], current_count: int) -> int:
        """Return the 1-based record number *before* which to insert."""
        if position is None:
            return current_count + 1
        if isinstance(position, bool):
            raise CorrectionRejected("Invalid insert position")
        if isinstance(position, int):
            before = position
        elif isinstance(position, str):
            token = position.strip().lower()
            if token in ("front", "begin", "beginning", "first", "head", "top"):
                return 1
            if token in ("end", "last", "tail", "bottom"):
                return current_count + 1
            if token.lstrip("-").isdigit():
                before = int(token)
            else:
                raise CorrectionRejected(f"Unrecognized insert position: {position!r}")
        else:
            raise CorrectionRejected(f"Unrecognized insert position: {position!r}")
        if not 1 <= before <= current_count + 1:
            raise CorrectionRejected(
                f"Insert position {before} is out of range for {current_count} records"
            )
        return before

    def _apply_update(self, workspace: _Workspace, order: CorrectionOrder) -> dict:
        resolved_index, target, _origin = self._resolve_target(workspace, order)
        resolved_record_no = resolved_index + 1
        self._check_signed(order, target, resolved_record_no)
        if not order.changes:
            raise CorrectionRejected(f"Update order {order.order_id} has no changes")
        unknown = [field for field in order.changes if field not in self.headers]
        if unknown:
            raise CorrectionRejected(
                f"Order {order.order_id} changes unknown fields {unknown}; "
                f"known fields: {self.headers}"
            )

        merged = dict(target.fields)
        for field, value in order.changes.items():
            merged[field] = to_raw_value(value)
        terminator = detect_line_terminator(workspace.header_text)
        new_text = serialize_record(
            self.headers, merged, kwds_csv=self.kwds_csv, lineterminator=terminator
        )
        raw_fields = {header: to_raw_value(merged.get(header, "")) for header in self.headers}
        workspace.records[resolved_index] = LogicalRecord(
            record_no=resolved_record_no,
            fields=raw_fields,
            text=new_text,
            start=0,
            end=len(new_text),
            physical_start_line=0,
            physical_end_line=0,
        )
        lineage_entry = workspace.rows[resolved_index]
        lineage_entry["last_order_id"] = order.order_id
        lineage_entry["last_changed_fields"] = list(order.changes.keys())

        return {
            "original_record_no": order.record_no,
            "resolved_record_no": resolved_record_no,
            "record_no": resolved_record_no,
            "inserted_record_no": None,
            "changed_fields": list(order.changes.keys()),
        }

    def _apply_insert(self, workspace: _Workspace, order: CorrectionOrder) -> dict:
        payload = order.item if order.item is not None else order.changes
        if not payload:
            raise CorrectionRejected(f"Insert order {order.order_id} has no item payload")
        unknown = [field for field in payload if field not in self.headers]
        if unknown:
            raise CorrectionRejected(
                f"Insert order {order.order_id} sets unknown fields {unknown}; "
                f"known fields: {self.headers}"
            )
        before_no = self._normalize_position(order.position, len(workspace.records))
        insert_index = before_no - 1

        raw_fields = {header: to_raw_value(payload.get(header, "")) for header in self.headers}
        terminator = detect_line_terminator(workspace.header_text)
        new_text = serialize_record(
            self.headers, raw_fields, kwds_csv=self.kwds_csv, lineterminator=terminator
        )
        new_record = LogicalRecord(
            record_no=before_no,
            fields=raw_fields,
            text=new_text,
            start=0,
            end=len(new_text),
            physical_start_line=0,
            physical_end_line=0,
        )
        row_id = f"row-{workspace.next_row_seq:06d}"
        workspace.state["next_row_seq"] = workspace.next_row_seq + 1
        lineage_entry = {
            "row_id": row_id,
            "origin_version": None,
            "origin_record_no": before_no,
            "kind": "inserted",
            "order_id": order.order_id,
        }
        workspace.records.insert(insert_index, new_record)
        workspace.rows.insert(insert_index, lineage_entry)
        for index, record in enumerate(workspace.records, start=1):
            record.record_no = index

        return {
            "original_record_no": None,
            "resolved_record_no": None,
            "record_no": before_no,
            "inserted_record_no": before_no,
            "changed_fields": list(payload.keys()),
        }

    def _apply_order(self, workspace: _Workspace, order: CorrectionOrder) -> dict:
        if order.action == "insert":
            return self._apply_insert(workspace, order)
        return self._apply_update(workspace, order)

    def _render(self, workspace: _Workspace) -> str:
        return workspace.header_text + "".join(record.text for record in workspace.records)

    # ------------------------------------------------------------- publishing
    def _publish(self, workspace: _Workspace,
                 submissions: List[Tuple[CorrectionOrder, dict]],
                 fault: Optional[Callable[[str, dict], None]]) -> List[CorrectionReceipt]:
        new_version = workspace.version + 1
        rendered = self._render(workspace)
        data = rendered.encode("utf-8")
        sha = hashlib.sha256(data).hexdigest()

        self.filename.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{self.filename.name}.", suffix=".tmp",
            dir=str(self.filename.parent),
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if fault is not None:
                fault(FAULT_PRE_REPLACE, {
                    "stage": FAULT_PRE_REPLACE,
                    "order_ids": [order.order_id for order, _ in submissions],
                    "temp_path": temporary,
                    "target": str(self.filename),
                })
            os.replace(temporary, self.filename)
            self._fsync_directory(self.filename.parent)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

        rows: List[Dict[str, Any]] = []
        for index, entry in enumerate(workspace.rows, start=1):
            entry = dict(entry)
            if entry.get("origin_version") is None:
                entry["origin_version"] = new_version
                entry["origin_record_no"] = index
            rows.append(entry)

        self._atomic_write_bytes(self.snapshots_dir / f"version-{new_version:06d}.csv", data)
        self._atomic_write_json(self.snapshots_dir / f"lineage-{new_version:06d}.json", rows)
        new_state = {
            "ledger_id": workspace.state.get("ledger_id"),
            "version": new_version,
            "sha256": sha,
            "next_row_seq": workspace.state.get("next_row_seq", 1),
            "rows": rows,
        }
        self._atomic_write_json(self.state_path, new_state)

        index = self._load_orders_index()
        receipts: List[CorrectionReceipt] = []
        for order, info in submissions:
            receipt = CorrectionReceipt(
                order_id=order.order_id,
                status="applied",
                action=order.action,
                base_version=order.base_version,
                from_version=workspace.version,
                version=new_version,
                original_record_no=info["original_record_no"],
                resolved_record_no=info["resolved_record_no"],
                record_no=info["record_no"],
                inserted_record_no=info["inserted_record_no"],
                changed_fields=info["changed_fields"],
                actual_changes=1,
                replayed=False,
                sha256=sha,
                writer=order.writer,
                note=order.note,
            )
            receipts.append(receipt)
            index[order.order_id] = receipt.dict()
            self._append_journal({
                "event": "order_published",
                "version": new_version,
                "order": order.dict(),
                "receipt": receipt.dict(),
            })
        self._atomic_write_json(self.orders_index_path, index)
        self._append_journal({
            "event": "ledger_published",
            "version": new_version,
            "sha256": sha,
            "order_ids": [order.order_id for order, _ in submissions],
        })

        if fault is not None:
            fault(FAULT_POST_COMMIT, {
                "stage": FAULT_POST_COMMIT,
                "order_ids": [order.order_id for order, _ in submissions],
                "version": new_version,
                "receipts": [receipt.dict() for receipt in receipts],
            })
        return receipts

    # ------------------------------------------------------------------ entry
    def _replay(self, stored: dict) -> CorrectionReceipt:
        receipt = CorrectionReceipt(**stored)
        return receipt.model_copy(update={
            "status": "replayed",
            "replayed": True,
            "actual_changes": 0,
        }) if hasattr(receipt, "model_copy") else CorrectionReceipt(
            **{**stored, "status": "replayed", "replayed": True, "actual_changes": 0}
        )

    def submit(self, order: Union[CorrectionOrder, Mapping, Any],
               fault: Optional[Callable[[str, dict], None]] = None) -> CorrectionReceipt:
        """Submit one correction order through the unified entry.

        Returns the :class:`CorrectionReceipt`.  A repeated ``order_id``
        whose commit is durable replays the original receipt without any
        additional file change.  Validation conflicts raise
        :class:`CorrectionConflict` before the file is touched.
        """
        order = coerce_order(order)
        index = self._load_orders_index()
        stored = index.get(order.order_id)
        if stored is not None and stored.get("status") == "applied":
            return self._replay(stored)

        self.ensure_ledger()
        workspace = self._load_workspace()
        info = self._apply_order(workspace, order)
        receipts = self._publish(workspace, [(order, info)], fault=fault)
        return receipts[0]

    def submit_batch(self, orders: Sequence[Union[CorrectionOrder, Mapping, Any]],
                     fault: Optional[Callable[[str, dict], None]] = None) -> List[CorrectionReceipt]:
        """Submit several orders as one atomic publication.

        All orders are planned against the evolving in-memory ledger; if
        any order is rejected (e.g. a signed-field conflict) no file is
        written and the last complete ledger stays in place.
        """
        normalized = [coerce_order(order) for order in orders]
        self.ensure_ledger()
        workspace = self._load_workspace()

        submissions: List[Tuple[CorrectionOrder, dict]] = []
        index = self._load_orders_index()
        replays: Dict[str, CorrectionReceipt] = {}
        for order in normalized:
            stored = index.get(order.order_id)
            if stored is not None and stored.get("status") == "applied":
                replays[order.order_id] = self._replay(stored)
                continue
            info = self._apply_order(workspace, order)
            submissions.append((order, info))

        receipts = self._publish(workspace, submissions, fault=fault) if submissions else []
        result: List[CorrectionReceipt] = []
        for order in normalized:
            if order.order_id in replays:
                result.append(replays[order.order_id])
            else:
                result.append(next(receipt for receipt in receipts if receipt.order_id == order.order_id))
        return result


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)
