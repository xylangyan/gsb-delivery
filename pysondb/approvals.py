"""Approval work orders for PysonDB.

This module implements the scenario described by the GSB1109-PERSONAL-62407
work-order contract:

1. A work order lists the originals matching a *type-strict* JSON
   condition (``false`` matches only JSON booleans, never the number
   ``0`` or a missing field) and freezes an approval ticket containing:

   * a stable request number (``request_id``);
   * the actual JSON-type condition (``condition``);
   * the identities of the originals satisfying the condition at freeze
     time (``frozen_ids``);
   * the old versions of the fields the batch is allowed to change
     (``old_values``).

2. At publish time the ticket is re-checked against the live database.
   The whole batch is rejected -- with no partial write -- when any
   frozen required field has drifted or when any record genuinely enters
   or leaves the type-strict condition set.  Changes to unrelated
   fields or to independent scopes do not conflict.

3. The request registry is idempotent: the same request number with the
   same content has exactly one effective version and a delayed receipt
   retry returns the same formal receipt.  The same request number with
   different content is a real conflict.

4. Every publish attempt is journaled.  A failed/interrupted attempt
   leaves the original database untouched (the commit is a single
   atomic file replacement) and leaves attempt information in the
   sidecar state store.  A batch whose commit landed but whose receipt
   was lost can be recovered to its formal receipt.

The original records stay in the local PysonDB JSON file; workflow
state lives in a separate sidecar file (``<db>.approvals.json``) so
that status corrections only touch the associated status state and
never rewrite or append to the original database.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Union

from filelock import FileLock

from .conditions import (
    MISSING_FIELD,
    TypeCondition,
    json_deep_equal,
    restore_snapshot_value,
    snapshot_value,
)
from .db import JsonDatabase

logger = logging.getLogger("pysondb.approvals")

STATE_SCHEMA = "pysondb-approval-state/v1"

STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_APPROVED = "approved"
STATUS_COMMITTED = "committed"
STATUS_CONFLICT = "conflict"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

TICKET_STATUSES = (
    STATUS_AWAITING_APPROVAL,
    STATUS_APPROVED,
    STATUS_COMMITTED,
    STATUS_CONFLICT,
    STATUS_FAILED,
    STATUS_CANCELLED,
)

CONFLICT_FIELD_CHANGED = "field_changed"
CONFLICT_MEMBERSHIP_ENTERED = "membership_entered"
CONFLICT_MEMBERSHIP_LEFT = "membership_left"
CONFLICT_RECORD_MISSING = "record_missing"

ATTEMPT_STARTED = "started"
ATTEMPT_COMMITTED = "committed"
ATTEMPT_CONFLICT = "conflict"
ATTEMPT_ERROR = "error"
ATTEMPT_RECOVERED = "recovered"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def atomic_json_dump(path: str, payload: Any, *, indent: int = 3) -> None:
    """Atomically write ``payload`` as JSON via temp file + ``os.replace``.

    Readers either see the previous complete file or the new complete
    file, never a half-written document.
    """
    absolute_path = os.path.abspath(path)
    directory = os.path.dirname(absolute_path) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".pysondb-tmp-", suffix=".json", dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=indent, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, absolute_path)
    except BaseException:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


class ApprovalError(Exception):
    """Base class for approval-workflow errors."""


class TicketNotFoundError(ApprovalError):
    def __init__(self, request_id: str) -> None:
        self.request_id = request_id
        super().__init__(
            "Approval ticket for request {0!r} was not found".format(request_id)
        )


class RequestIdConflictError(ApprovalError):
    """Same stable request number reused with different content."""

    def __init__(self, request_id: str, existing_hash: str, incoming_hash: str) -> None:
        self.request_id = request_id
        self.existing_content_hash = existing_hash
        self.incoming_content_hash = incoming_hash
        super().__init__(
            "Request {0!r} already exists with different content "
            "(existing hash {1}, incoming hash {2})".format(
                request_id, existing_hash, incoming_hash
            )
        )


class ApprovalBudgetError(ApprovalError):
    """A batch or status correction exceeds the configured budget."""

    def __init__(self, budget: int, actual: int, scope: str) -> None:
        self.budget = budget
        self.actual = actual
        self.scope = scope
        super().__init__(
            "{0} budget exceeded: {1} items vs budget {2}".format(scope, actual, budget)
        )


class ReceiptUnavailableError(ApprovalError):
    def __init__(self, request_id: str, reason: str = "") -> None:
        self.request_id = request_id
        self.reason = reason
        super().__init__(
            "No formal receipt is available for request {0!r}{1}".format(
                request_id, ": " + reason if reason else ""
            )
        )


class BatchConflictError(ApprovalError):
    """Raised when a batch fails the freeze-time consistency gate."""

    def __init__(self, report: "ConflictReport") -> None:
        self.report = report
        super().__init__(report.describe())

    @property
    def conflicts(self) -> List["ConflictItem"]:
        return self.report.conflicts


@dataclass
class ConflictItem:
    """One concrete consistency violation found at publish time."""

    kind: str
    record_id: Any = None
    field: Optional[str] = None
    expected: Any = None
    actual: Any = None
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "record_id": self.record_id,
            "field": self.field,
            "expected": snapshot_value(self.expected),
            "actual": snapshot_value(self.actual),
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConflictItem":
        return cls(
            kind=str(data["kind"]),
            record_id=data.get("record_id"),
            field=data.get("field"),
            expected=restore_snapshot_value(data.get("expected")),
            actual=restore_snapshot_value(data.get("actual")),
            message=str(data.get("message", "")),
        )


@dataclass
class ConflictReport:
    """Structured result of a ticket-vs-live-database consistency check."""

    request_id: str
    conflicts: List[ConflictItem] = field(default_factory=list)
    committed: bool = False

    @property
    def ok(self) -> bool:
        return not self.conflicts

    @property
    def status(self) -> str:
        return (
            "conflict"
            if self.conflicts
            else ("committed" if self.committed else "clear")
        )

    def kinds(self) -> List[str]:
        return [item.kind for item in self.conflicts]

    def records(self) -> List[Any]:
        return [item.record_id for item in self.conflicts if item.record_id is not None]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "committed": self.committed,
            "conflicts": [item.to_dict() for item in self.conflicts],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConflictReport":
        return cls(
            request_id=str(data["request_id"]),
            conflicts=[
                ConflictItem.from_dict(item) for item in data.get("conflicts", [])
            ],
            committed=bool(data.get("committed", False)),
        )

    def describe(self) -> str:
        if not self.conflicts:
            return "Request {0!r} passed the consistency check".format(self.request_id)
        lines = [
            "Batch {0!r} conflicts ({1}):".format(self.request_id, len(self.conflicts))
        ]
        for item in self.conflicts:
            lines.append(
                "  - [{0}] {1}".format(
                    item.kind, item.message or _default_message(item)
                )
            )
        return "\n".join(lines)


def _default_message(item: ConflictItem) -> str:
    if item.kind == CONFLICT_FIELD_CHANGED:
        return "field {0!r} of record {1!r} changed after freeze".format(
            item.field, item.record_id
        )
    if item.kind == CONFLICT_MEMBERSHIP_ENTERED:
        return "record {0!r} entered the condition set after freeze".format(
            item.record_id
        )
    if item.kind == CONFLICT_MEMBERSHIP_LEFT:
        return "record {0!r} left the condition set after freeze".format(item.record_id)
    if item.kind == CONFLICT_RECORD_MISSING:
        return "frozen record {0!r} no longer exists".format(item.record_id)
    return item.kind


@dataclass
class AttemptRecord:
    """One delivery/publish attempt for a request."""

    seq: int
    started_at: str
    finished_at: Optional[str] = None
    outcome: str = ATTEMPT_STARTED
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    conflict_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AttemptRecord":
        return cls(
            seq=int(data["seq"]),
            started_at=str(data["started_at"]),
            finished_at=data.get("finished_at"),
            outcome=str(data.get("outcome", ATTEMPT_STARTED)),
            error_type=data.get("error_type"),
            error_message=data.get("error_message"),
            conflict_count=int(data.get("conflict_count", 0)),
        )


@dataclass
class LifecycleEvent:
    at: str
    type: str
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"at": self.at, "type": self.type, "detail": self.detail}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LifecycleEvent":
        return cls(
            at=str(data["at"]),
            type=str(data["type"]),
            detail=dict(data.get("detail", {})),
        )


@dataclass
class Receipt:
    """The formal receipt issued after a batch is committed."""

    request_id: str
    receipt_id: str
    committed_at: str
    applied_ids: List[Any]
    changes: Dict[str, Any]
    condition: Dict[str, Any]
    frozen_ids: List[Any]
    content_hash: str
    db_path: str
    attempt_seq: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Receipt":
        return cls(
            request_id=str(data["request_id"]),
            receipt_id=str(data["receipt_id"]),
            committed_at=str(data["committed_at"]),
            applied_ids=list(data.get("applied_ids", [])),
            changes=dict(data.get("changes", {})),
            condition=dict(data.get("condition", {})),
            frozen_ids=list(data.get("frozen_ids", [])),
            content_hash=str(data.get("content_hash", "")),
            db_path=str(data.get("db_path", "")),
            attempt_seq=int(data.get("attempt_seq", 0)),
        )


@dataclass
class ApprovalTicket:
    """The frozen approval ticket (the "approval ballot")."""

    request_id: str
    content_hash: str
    condition: TypeCondition
    changes: Dict[str, Any]
    frozen_ids: List[Any]
    old_values: Dict[str, Dict[str, Any]]
    status: str = STATUS_AWAITING_APPROVAL
    budget: Optional[int] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    attempts: List[AttemptRecord] = field(default_factory=list)
    events: List[LifecycleEvent] = field(default_factory=list)
    receipt: Optional[Receipt] = None

    @property
    def is_committed(self) -> bool:
        return self.status == STATUS_COMMITTED and self.receipt is not None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "content_hash": self.content_hash,
            "condition": self.condition.to_dict(),
            "changes": self.changes,
            "frozen_ids": self.frozen_ids,
            "old_values": {
                record_id: {
                    field_name: snapshot_value(value)
                    for field_name, value in field_values.items()
                }
                for record_id, field_values in self.old_values.items()
            },
            "status": self.status,
            "budget": self.budget,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "events": [event.to_dict() for event in self.events],
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ApprovalTicket":
        condition_data = data.get("condition") or {"clauses": []}
        ticket = cls(
            request_id=str(data["request_id"]),
            content_hash=str(data.get("content_hash", "")),
            condition=TypeCondition.from_dict(condition_data),
            changes=dict(data.get("changes", {})),
            frozen_ids=list(data.get("frozen_ids", [])),
            old_values={
                str(record_id): {
                    str(field_name): restore_snapshot_value(value)
                    for field_name, value in field_values.items()
                }
                for record_id, field_values in dict(data.get("old_values", {})).items()
            },
            status=str(data.get("status", STATUS_AWAITING_APPROVAL)),
            budget=data.get("budget"),
            metadata=dict(data.get("metadata", {})),
            created_at=str(data.get("created_at", now_iso())),
            updated_at=str(data.get("updated_at", now_iso())),
            attempts=[
                AttemptRecord.from_dict(item) for item in data.get("attempts", [])
            ],
            events=[LifecycleEvent.from_dict(item) for item in data.get("events", [])],
            receipt=Receipt.from_dict(data["receipt"]) if data.get("receipt") else None,
        )
        return ticket

    def add_event(self, event_type: str, **detail: Any) -> LifecycleEvent:
        event = LifecycleEvent(at=now_iso(), type=event_type, detail=detail)
        self.events.append(event)
        self.updated_at = event.at
        return event


@dataclass
class ApprovalOutcome:
    """Non-raising result of :meth:`ApprovalWorkflow.try_approve`."""

    request_id: str
    status: str
    receipt: Optional[Receipt] = None
    report: Optional[ConflictReport] = None
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_COMMITTED and self.receipt is not None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "ok": self.ok,
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "report": self.report.to_dict() if self.report is not None else None,
            "error": self.error,
        }


class ApprovalWorkflow:
    """Coordinate type-strict work-order listing, approval and atomic publish.

    Parameters
    ----------
    database:
        A PysonDB filename (``str``) or an existing :class:`JsonDatabase`
        handle.  The original records remain in this local JSON database.
    state_file:
        Optional path for the sidecar registry holding tickets, attempts
        and receipts.  Defaults to ``<database>.approvals.json``.
    id_fieldname:
        Primary key field name used when a filename is passed.
    """

    def __init__(
        self,
        database: Union[str, JsonDatabase],
        *,
        state_file: Optional[str] = None,
        id_fieldname: str = "id",
    ) -> None:
        if isinstance(database, JsonDatabase):
            self.db = database
        else:
            self.db = JsonDatabase(str(database), id_fieldname=id_fieldname)
        self.db_path = self.db.filename
        self.id_fieldname = self.db.id_fieldname
        self.state_path = state_file or "{0}.approvals.json".format(self.db_path)
        self._state_lock = FileLock("{0}.lock".format(self.state_path))

    # ------------------------------------------------------------------ state

    def _read_state_file(self) -> Dict[str, Any]:
        if not os.path.exists(self.state_path):
            return {"schema": STATE_SCHEMA, "requests": {}}
        with open(self.state_path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        if not isinstance(state, dict):
            raise ApprovalError(
                "Approval state file {0!r} is not an object".format(self.state_path)
            )
        state.setdefault("schema", STATE_SCHEMA)
        state.setdefault("requests", {})
        if not isinstance(state["requests"], dict):
            raise ApprovalError(
                "Approval state file {0!r} has an invalid requests map".format(
                    self.state_path
                )
            )
        return state

    def _store_ticket(self, ticket: ApprovalTicket) -> None:
        with self._state_lock:
            state = self._read_state_file()
            state["schema"] = STATE_SCHEMA
            state["requests"][ticket.request_id] = ticket.to_dict()
            atomic_json_dump(self.state_path, state)

    def _load_ticket_record(self, request_id: str) -> Optional[ApprovalTicket]:
        with self._state_lock:
            state = self._read_state_file()
            record = state["requests"].get(str(request_id))
        if record is None:
            return None
        return ApprovalTicket.from_dict(record)

    def get_ticket(self, request_id: str) -> ApprovalTicket:
        ticket = self._load_ticket_record(request_id)
        if ticket is None:
            raise TicketNotFoundError(str(request_id))
        return ticket

    def find_ticket(self, request_id: str) -> Optional[ApprovalTicket]:
        return self._load_ticket_record(request_id)

    def list_tickets(self, status: Optional[str] = None) -> List[ApprovalTicket]:
        with self._state_lock:
            state = self._read_state_file()
            records = list(state["requests"].values())
        tickets = [ApprovalTicket.from_dict(record) for record in records]
        tickets.sort(key=lambda ticket: (ticket.created_at, ticket.request_id))
        if status is not None:
            tickets = [ticket for ticket in tickets if ticket.status == status]
        return tickets

    # ------------------------------------------------------------- read ports

    def read_all(self) -> List[Dict[str, Any]]:
        """Ordinary read port: the complete latest committed database."""
        return self.db.getAll()

    def read_by_query(self, query: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """Ordinary read port with the corrected JSON-type-strict matching."""
        return self.db.getByQuery(dict(query))

    def get_original(self, record_id: Any) -> Dict[str, Any]:
        return self.db.getById(record_id)

    # --------------------------------------------------------------- freezing

    @staticmethod
    def _content_hash(
        condition: TypeCondition,
        changes: Mapping[str, Any],
        budget: Optional[int],
        metadata: Optional[Mapping[str, Any]],
    ) -> str:
        payload = {
            "condition": condition.to_dict(),
            "changes": dict(changes),
            "budget": budget,
            "metadata": dict(metadata or {}),
        }
        canonical = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def list_matches(
        self, condition: Any = None, query: Optional[Mapping[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """List originals matching a type-strict condition."""
        typed_condition = TypeCondition.normalize(condition, query)
        return self.db.getByQuery(typed_condition.query)

    def freeze(
        self,
        request_id: Optional[str] = None,
        query: Optional[Mapping[str, Any]] = None,
        changes: Mapping[str, Any] = None,  # type: ignore[assignment]
        *,
        condition: Any = None,
        budget: Optional[int] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> ApprovalTicket:
        """Freeze an approval ticket for a type-strict listing.

        The returned ticket records the stable request number, the typed
        condition, the frozen matching identities and the old values of
        every field the batch will change.  Freezing only reads the
        original database; it never modifies records.

        Repeated calls with the same ``request_id`` and identical content
        return the already-frozen ticket (one effective version).  The
        same ``request_id`` with different content raises
        :class:`RequestIdConflictError`.
        """
        if changes is None or not isinstance(changes, Mapping) or len(changes) == 0:
            raise ValueError(
                "changes must be a non-empty mapping of field name to new value"
            )

        typed_condition = TypeCondition.normalize(condition, query)
        request_number = (
            str(request_id)
            if request_id is not None
            else "REQ-" + uuid.uuid4().hex[:16]
        )
        content_hash = self._content_hash(typed_condition, changes, budget, metadata)

        matches = self.db.getByQuery(typed_condition.query)
        frozen_ids = [record[self.id_fieldname] for record in matches]

        if budget is not None and len(frozen_ids) > budget:
            raise ApprovalBudgetError(
                budget=budget, actual=len(frozen_ids), scope="freeze batch"
            )

        old_values: Dict[str, Dict[str, Any]] = {}
        for record in matches:
            record_id = str(record[self.id_fieldname])
            old_values[record_id] = {
                field_name: (
                    record[field_name] if field_name in record else MISSING_FIELD
                )
                for field_name in changes
            }

        ticket = ApprovalTicket(
            request_id=request_number,
            content_hash=content_hash,
            condition=typed_condition,
            changes=dict(changes),
            frozen_ids=list(frozen_ids),
            old_values=old_values,
            status=STATUS_AWAITING_APPROVAL,
            budget=budget,
            metadata=dict(metadata or {}),
        )
        ticket.add_event(
            "frozen",
            matched_ids=list(frozen_ids),
            condition=typed_condition.to_dict(),
        )

        with self._state_lock:
            state = self._read_state_file()
            existing_record = state["requests"].get(request_number)
            if existing_record is not None:
                existing = ApprovalTicket.from_dict(existing_record)
                if existing.content_hash == content_hash:
                    return existing
                raise RequestIdConflictError(
                    request_number, existing.content_hash, content_hash
                )
            state["schema"] = STATE_SCHEMA
            state["requests"][request_number] = ticket.to_dict()
            atomic_json_dump(self.state_path, state)

        return ticket

    # Friendly aliases for the work-order vocabulary.
    create_work_order = freeze
    prepare = freeze
    create_ticket = freeze
    list_and_freeze = freeze

    def grant_approval(
        self, request_id: str, *, approver: Optional[str] = None
    ) -> ApprovalTicket:
        """Record the formal approval decision without touching records."""
        ticket = self.get_ticket(request_id)
        if ticket.status == STATUS_COMMITTED:
            return ticket
        if ticket.status not in (STATUS_AWAITING_APPROVAL, STATUS_APPROVED):
            raise ApprovalError(
                "Ticket {0!r} is in status {1!r} and cannot be approved".format(
                    request_id, ticket.status
                )
            )
        ticket.status = STATUS_APPROVED
        ticket.add_event("approval_granted", approver=approver)
        self._store_ticket(ticket)
        return ticket

    # ------------------------------------------------------------ conflict gate

    def _evaluate(
        self, ticket: ApprovalTicket, db_data: Mapping[str, Any]
    ) -> ConflictReport:
        records = list(db_data.get("data", []))
        by_id: Dict[Any, Dict[str, Any]] = {}
        for record in records:
            if self.id_fieldname in record:
                by_id[record[self.id_fieldname]] = record

        current_matches = [
            record for record in records if ticket.condition.matches(record)
        ]
        current_ids = [
            record[self.id_fieldname]
            for record in current_matches
            if self.id_fieldname in record
        ]
        current_set = set(current_ids)
        frozen_set = set(ticket.frozen_ids)

        items: List[ConflictItem] = []

        for record_id in sorted(frozen_set - current_set, key=lambda value: str(value)):
            items.append(
                ConflictItem(
                    kind=CONFLICT_MEMBERSHIP_LEFT,
                    record_id=record_id,
                    message=_default_message(
                        ConflictItem(CONFLICT_MEMBERSHIP_LEFT, record_id=record_id)
                    ),
                )
            )

        for record_id in sorted(current_set - frozen_set, key=lambda value: str(value)):
            items.append(
                ConflictItem(
                    kind=CONFLICT_MEMBERSHIP_ENTERED,
                    record_id=record_id,
                    message=_default_message(
                        ConflictItem(CONFLICT_MEMBERSHIP_ENTERED, record_id=record_id)
                    ),
                )
            )

        for record_id in ticket.frozen_ids:
            record = by_id.get(record_id)
            if record is None:
                items.append(
                    ConflictItem(
                        kind=CONFLICT_RECORD_MISSING,
                        record_id=record_id,
                        message=_default_message(
                            ConflictItem(CONFLICT_RECORD_MISSING, record_id=record_id)
                        ),
                    )
                )
                continue

            snapshot = ticket.old_values.get(str(record_id), {})
            missing_type = type(MISSING_FIELD)
            for field_name, persisted_old in snapshot.items():
                old_value = restore_snapshot_value(persisted_old)
                present = field_name in record
                if isinstance(old_value, missing_type):
                    if present:
                        items.append(
                            ConflictItem(
                                kind=CONFLICT_FIELD_CHANGED,
                                record_id=record_id,
                                field=field_name,
                                expected=MISSING_FIELD,
                                actual=record[field_name],
                                message="required field {0!r} of record {1!r} appeared after freeze".format(
                                    field_name, record_id
                                ),
                            )
                        )
                    continue
                if not present or not json_deep_equal(old_value, record[field_name]):
                    items.append(
                        ConflictItem(
                            kind=CONFLICT_FIELD_CHANGED,
                            record_id=record_id,
                            field=field_name,
                            expected=old_value,
                            actual=record.get(field_name),
                            message=_default_message(
                                ConflictItem(
                                    CONFLICT_FIELD_CHANGED,
                                    record_id=record_id,
                                    field=field_name,
                                )
                            ),
                        )
                    )

        return ConflictReport(request_id=ticket.request_id, conflicts=items)

    def check_conflicts(self, request_id: str) -> ConflictReport:
        """Evaluate a ticket against the current database without writing."""
        ticket = self.get_ticket(request_id)
        if ticket.receipt is not None:
            return ConflictReport(
                request_id=ticket.request_id, conflicts=[], committed=True
            )
        with self.db.lock:
            with open(self.db_path, "r", encoding="utf-8") as handle:
                db_data = json.load(handle)
        return self._evaluate(ticket, db_data)

    inspect = check_conflicts
    evaluate = check_conflicts

    # ---------------------------------------------------------------- publish

    def _build_receipt(
        self, ticket: ApprovalTicket, attempt_seq: int, receipt_id: Optional[str] = None
    ) -> Receipt:
        return Receipt(
            request_id=ticket.request_id,
            receipt_id=receipt_id or "RCP-" + uuid.uuid4().hex[:16],
            committed_at=now_iso(),
            applied_ids=list(ticket.frozen_ids),
            changes=dict(ticket.changes),
            condition=ticket.condition.to_dict(),
            frozen_ids=list(ticket.frozen_ids),
            content_hash=ticket.content_hash,
            db_path=os.path.abspath(self.db_path),
            attempt_seq=attempt_seq,
        )

    def _changes_already_applied(
        self, ticket: ApprovalTicket, db_data: Mapping[str, Any]
    ) -> bool:
        records = db_data.get("data", [])
        by_id: Dict[Any, Dict[str, Any]] = {}
        for record in records:
            if self.id_fieldname in record:
                by_id[record[self.id_fieldname]] = record
        for record_id in ticket.frozen_ids:
            record = by_id.get(record_id)
            if record is None:
                return False
            for field_name, new_value in ticket.changes.items():
                if field_name not in record or not json_deep_equal(
                    new_value, record[field_name]
                ):
                    return False
        return True

    def _try_recover(self, ticket: ApprovalTicket) -> Optional[Receipt]:
        """Reconstruct the formal receipt if the DB commit already landed."""
        with self.db.lock:
            with open(self.db_path, "r", encoding="utf-8") as handle:
                db_data = json.load(handle)
        if not self._changes_already_applied(ticket, db_data):
            return None

        receipt = self._build_receipt(ticket, attempt_seq=len(ticket.attempts) or 1)
        if ticket.attempts:
            last_attempt = ticket.attempts[-1]
            if last_attempt.outcome == ATTEMPT_STARTED:
                last_attempt.finished_at = receipt.committed_at
                last_attempt.outcome = ATTEMPT_RECOVERED
        ticket.status = STATUS_COMMITTED
        ticket.receipt = receipt
        ticket.add_event("receipt_recovered", receipt_id=receipt.receipt_id)
        self._store_ticket(ticket)
        logger.info("Recovered formal receipt for request %s", ticket.request_id)
        return copy.deepcopy(receipt)

    def approve(self, request_id: str) -> Receipt:
        """Approve and atomically publish a frozen ticket.

        Returns the formal :class:`Receipt` on success.  Raises
        :class:`BatchConflictError` when the freeze-time consistency gate
        fails (the whole batch is aborted, nothing is written).  Repeated
        delivery of an already-committed request returns the same receipt
        without touching the database again.
        """
        ticket = self.get_ticket(request_id)

        # A persisted formal receipt is authoritative: repeated delivery of
        # the same request (even after an associated status correction)
        # returns the single effective receipt without another DB write.
        if ticket.receipt is not None:
            return copy.deepcopy(ticket.receipt)

        recovered = self._try_recover(ticket)
        if recovered is not None:
            return recovered

        if ticket.budget is not None and len(ticket.frozen_ids) > ticket.budget:
            raise ApprovalBudgetError(
                budget=ticket.budget,
                actual=len(ticket.frozen_ids),
                scope="approval batch",
            )

        attempt = AttemptRecord(seq=len(ticket.attempts) + 1, started_at=now_iso())
        ticket.attempts.append(attempt)
        if ticket.status == STATUS_AWAITING_APPROVAL:
            ticket.status = STATUS_APPROVED
        ticket.updated_at = attempt.started_at
        self._store_ticket(ticket)

        try:
            with self.db.lock:
                with open(self.db_path, "r", encoding="utf-8") as handle:
                    db_data = json.load(handle)

                report = self._evaluate(ticket, db_data)
                if not report.ok:
                    attempt.finished_at = now_iso()
                    attempt.outcome = ATTEMPT_CONFLICT
                    attempt.conflict_count = len(report.conflicts)
                    ticket.status = STATUS_CONFLICT
                    ticket.updated_at = attempt.finished_at
                    self._store_ticket(ticket)
                    raise BatchConflictError(report)

                records = db_data["data"]
                by_id = {
                    record[self.id_fieldname]: record
                    for record in records
                    if self.id_fieldname in record
                }
                for record_id in ticket.frozen_ids:
                    by_id[record_id].update(ticket.changes)

                atomic_json_dump(self.db_path, db_data)

        except BatchConflictError:
            raise
        except Exception as exc:  # noqa: BLE001 - journal every delivery failure
            attempt.finished_at = now_iso()
            attempt.outcome = ATTEMPT_ERROR
            attempt.error_type = type(exc).__name__
            attempt.error_message = str(exc)
            ticket.status = STATUS_FAILED
            ticket.updated_at = attempt.finished_at
            try:
                self._store_ticket(ticket)
            except Exception:  # pragma: no cover - state persistence best effort
                logger.exception("Failed to persist error attempt for %s", request_id)
            raise

        # The database commit is durable at this point (single atomic file
        # replacement).  Persist the formal receipt afterwards; a failure
        # here must not roll the committed batch back, and
        # recover_receipt() can reconstruct the receipt from the database.
        receipt = self._build_receipt(ticket, attempt_seq=attempt.seq)
        attempt.finished_at = receipt.committed_at
        attempt.outcome = ATTEMPT_COMMITTED
        ticket.status = STATUS_COMMITTED
        ticket.receipt = receipt
        ticket.updated_at = receipt.committed_at
        ticket.add_event(
            "committed",
            receipt_id=receipt.receipt_id,
            applied_ids=list(ticket.frozen_ids),
        )
        try:
            self._store_ticket(ticket)
        except Exception:  # pragma: no cover - recovery path covers this
            logger.exception(
                "Request %s committed in the database but receipt state persistence failed",
                request_id,
            )
        return copy.deepcopy(receipt)

    publish = approve
    commit = approve
    apply = approve
    approve_ticket = approve

    def try_approve(self, request_id: str) -> ApprovalOutcome:
        """Publish without raising; return an :class:`ApprovalOutcome`.

        Conflict batches resolve to ``status="conflict"`` with the
        structured report; other failures resolve to ``status="failed"``
        with the error text.  Use :meth:`approve` when exceptions are
        preferred.
        """
        try:
            receipt = self.approve(request_id)
        except BatchConflictError as conflict:
            return ApprovalOutcome(
                request_id=request_id,
                status=STATUS_CONFLICT,
                report=conflict.report,
            )
        except Exception as exc:  # noqa: BLE001 - result-style entry point
            return ApprovalOutcome(
                request_id=request_id,
                status=STATUS_FAILED,
                error="{0}: {1}".format(type(exc).__name__, exc),
            )
        return ApprovalOutcome(
            request_id=request_id, status=STATUS_COMMITTED, receipt=receipt
        )

    def submit(
        self,
        request_id: str,
        query: Optional[Mapping[str, Any]] = None,
        changes: Mapping[str, Any] = None,  # type: ignore[assignment]
        *,
        condition: Any = None,
        budget: Optional[int] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Receipt:
        """One-shot freeze + approve for a request.

        Same ``request_id`` + same content is idempotent: a delayed
        receipt retry returns the single effective receipt.
        """
        ticket = self.freeze(
            request_id=request_id,
            query=query,
            condition=condition,
            changes=changes,
            budget=budget,
            metadata=metadata,
        )
        return self.approve(ticket.request_id)

    # ---------------------------------------------------------------- receipts

    def get_receipt(self, request_id: str) -> Receipt:
        ticket = self.get_ticket(request_id)
        if ticket.receipt is None:
            raise ReceiptUnavailableError(request_id, "ticket has no committed receipt")
        return copy.deepcopy(ticket.receipt)

    def recover_receipt(self, request_id: str) -> Receipt:
        """Return the formal receipt, reconstructing it after a lost reply."""
        ticket = self.get_ticket(request_id)
        if ticket.receipt is not None:
            return copy.deepcopy(ticket.receipt)
        recovered = self._try_recover(ticket)
        if recovered is None:
            raise ReceiptUnavailableError(
                request_id,
                "batch did not land in the database; only attempt information is retained",
            )
        return recovered

    def recover_all(self) -> List[Receipt]:
        """Recover every interrupted ticket whose database commit landed."""
        receipts: List[Receipt] = []
        for ticket in self.list_tickets():
            if ticket.receipt is not None:
                receipts.append(copy.deepcopy(ticket.receipt))
                continue
            recovered = self._try_recover(ticket)
            if recovered is not None:
                receipts.append(recovered)
        return receipts

    # ------------------------------------------------- status-only corrections

    def update_status(
        self,
        request_id: str,
        status: str,
        *,
        note: Optional[str] = None,
    ) -> ApprovalTicket:
        """Correct a ticket's associated status without touching originals.

        This writes only the sidecar workflow state; the original PysonDB
        database file is not read-modified-written by this operation.
        """
        if status not in TICKET_STATUSES:
            raise ValueError(
                "Unknown status {0!r}; expected one of {1}".format(
                    status, ", ".join(TICKET_STATUSES)
                )
            )
        ticket = self.get_ticket(request_id)
        previous = ticket.status
        ticket.status = status
        detail = {"previous_status": previous, "status": status}
        if note is not None:
            detail["note"] = note
        ticket.add_event("status_corrected", **detail)
        self._store_ticket(ticket)
        return ticket

    correct_status = update_status
    set_status = update_status

    def update_statuses(
        self,
        updates: Mapping[str, str],
        *,
        budget: Optional[int] = None,
        note: Optional[str] = None,
    ) -> List[ApprovalTicket]:
        """Apply a small batch of associated-status corrections.

        Within ``budget`` (when given) this performs a single sidecar
        state update touching only the named requests; the original
        database is never rewritten or appended to.
        """
        if not isinstance(updates, Mapping) or not updates:
            raise ValueError(
                "updates must be a non-empty mapping of request_id -> status"
            )
        if budget is not None and len(updates) > budget:
            raise ApprovalBudgetError(
                budget=budget, actual=len(updates), scope="status correction batch"
            )
        updated: List[ApprovalTicket] = []
        with self._state_lock:
            state = self._read_state_file()
            for request_id, status in updates.items():
                if status not in TICKET_STATUSES:
                    raise ValueError(
                        "Unknown status {0!r} for request {1!r}".format(
                            status, request_id
                        )
                    )
                record = state["requests"].get(str(request_id))
                if record is None:
                    raise TicketNotFoundError(str(request_id))
                ticket = ApprovalTicket.from_dict(record)
                previous = ticket.status
                ticket.status = status
                ticket.add_event(
                    "status_corrected",
                    previous_status=previous,
                    status=status,
                    **({"note": note} if note is not None else {}),
                )
                state["requests"][ticket.request_id] = ticket.to_dict()
                updated.append(ticket)
            state["schema"] = STATE_SCHEMA
            atomic_json_dump(self.state_path, state)
        return updated


# Descriptive aliases matching the work-order/handle vocabulary.
ApprovalManager = ApprovalWorkflow
WorkOrderManager = ApprovalWorkflow
WorkOrderHandle = ApprovalWorkflow
