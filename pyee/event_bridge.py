from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
import threading
import time
from typing import Any
import uuid

from pyee.base import EventEmitter, PyeeError


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class EventBridgeError(PyeeError):
    """Base class for errors raised by the verifiable event bridge."""


BridgeError = EventBridgeError
EventBridgeException = EventBridgeError


class BridgePermissionDenied(EventBridgeError):
    """Raised when an event lacks the receive permission granted to a cabinet."""


PermissionDenied = BridgePermissionDenied
ReceivePermissionDenied = BridgePermissionDenied
EventPermissionDenied = BridgePermissionDenied
AuthorizationError = BridgePermissionDenied


class RegistrationRestrictionError(EventBridgeError):
    """Raised when an item violates the active registration restriction."""


PolicyViolation = RegistrationRestrictionError
RegistrationRejected = RegistrationRestrictionError


class StagingError(EventBridgeError):
    """Raised while staging an incoming item for a batch."""


StageError = StagingError


class GateTimeout(EventBridgeError):
    """Raised when a dispatch gate is not released before its timeout."""


class EventKind(str, Enum):
    """The identity class of a bridged event."""

    ORIGINAL = "original"
    RECEIPT = "receipt"


_RECEIPT_KIND_WORDS = {
    "receipt",
    "ack",
    "acknowledgement",
    "acknowledgment",
    "return_receipt",
    "correlation_receipt",
}


def normalize_kind(kind: Any) -> str:
    """Return the canonical ``original`` or ``receipt`` kind for ``kind``."""
    if isinstance(kind, EventKind):
        return kind.value
    if kind is None:
        return EventKind.ORIGINAL.value
    text = str(kind).strip().lower().replace("-", "_").replace(" ", "_")
    if text in _RECEIPT_KIND_WORDS:
        return EventKind.RECEIPT.value
    return EventKind.ORIGINAL.value


class DeliveryOutcome(str, Enum):
    """The outcome of routing one event through one bridge."""

    DELIVERED = "delivered"
    HANDLED = "handled"
    DUPLICATE = "duplicate"
    RECEIPT = "receipt"
    DENIED = "denied"
    REJECTED = "rejected"
    FAILED = "failed"
    BLOCKED = "blocked"


DeliveryStatus = DeliveryOutcome
Outcome = DeliveryOutcome


class ReceivePermission:
    """Named reception permissions checked independently per event kind."""

    ORIGINAL = "original"
    RECEIPT = "receipt"
    WILDCARD = "*"

    @classmethod
    def for_kind(cls, kind: Any) -> str:
        """Return the permission normally required by ``kind``."""
        if normalize_kind(kind) == EventKind.RECEIPT.value:
            return cls.RECEIPT
        return cls.ORIGINAL


class PermissionSet:
    """An immutable-ish grant set used by a cabinet's receive license."""

    def __init__(self, grants: Iterable[str] | None = None) -> None:
        self._lock = threading.RLock()
        self._grants: frozenset[str] = frozenset(grants or ())

    @property
    def grants(self) -> frozenset[str]:
        """The granted permission names."""
        return self._grants

    def allows(self, permission: str | None, kind: Any = None) -> bool:
        """Return whether ``permission`` (or the event ``kind``) is granted."""
        with self._lock:
            grants = self._grants
            if ReceivePermission.WILDCARD in grants:
                return True
            if permission is not None and permission in grants:
                return True
            if kind is not None and normalize_kind(kind) in grants:
                return True
            return False

    def grant(self, permission: str) -> None:
        """Add a permission grant."""
        with self._lock:
            self._grants = self._grants | {permission}

    def revoke(self, permission: str) -> None:
        """Remove a permission grant."""
        with self._lock:
            self._grants = self._grants - {permission}

    def __contains__(self, item: object) -> bool:
        return item in self._grants

    def __repr__(self) -> str:
        return f"PermissionSet({sorted(self._grants)!r})"

    @classmethod
    def original_only(cls) -> "PermissionSet":
        """Build a license that only accepts original events."""
        return cls({ReceivePermission.ORIGINAL})

    @classmethod
    def receipt_only(cls) -> "PermissionSet":
        """Build a license that only accepts correlation receipts."""
        return cls({ReceivePermission.RECEIPT})

    @classmethod
    def both(cls) -> "PermissionSet":
        """Build a license granting both event-kind permissions."""
        return cls({ReceivePermission.ORIGINAL, ReceivePermission.RECEIPT})

    @classmethod
    def all(cls) -> "PermissionSet":
        """Build a license granting every permission."""
        return cls({ReceivePermission.WILDCARD})


Permissions = PermissionSet
ReceivePermissions = PermissionSet
PermissionGrant = PermissionSet


def normalize_permissions(value: Any) -> PermissionSet:
    """Coerce common permission configurations into a :class:`PermissionSet`."""
    if value is None:
        return PermissionSet.both()
    if isinstance(value, PermissionSet):
        return value
    if isinstance(value, str):
        return PermissionSet({value})
    if isinstance(value, Mapping):
        if "grants" in value:
            return normalize_permissions(value["grants"])
        if "permissions" in value:
            return normalize_permissions(value["permissions"])
        return PermissionSet(str(key) for key, enabled in value.items() if enabled)
    if isinstance(value, Iterable):
        return PermissionSet(str(item) for item in value)
    return PermissionSet({str(value)})


_EVENT_ID_ALIASES = (
    "event_id",
    "id",
    "eid",
    "uid",
    "message_id",
    "msg_id",
    "eventId",
    "messageId",
)
_EVENT_TYPE_ALIASES = (
    "event_type",
    "event_name",
    "eventName",
    "type",
    "name",
    "topic",
)
_DATA_ALIASES = ("data", "payload", "body", "value", "message")
_KIND_ALIASES = ("kind", "event_kind", "eventKind", "category", "event_category")
_CORRELATION_ALIASES = (
    "correlation_id",
    "correlationId",
    "correlated_id",
    "related_id",
    "reply_to",
    "in_reply_to",
)
_ORIGIN_ALIASES = ("origin", "source", "sender", "from_node", "node")
_PERMISSION_ALIASES = (
    "required_permission",
    "receive_permission",
    "permission",
    "license",
)
_ALL_ALIAS_KEYS = frozenset(
    _EVENT_ID_ALIASES
    + _EVENT_TYPE_ALIASES
    + _DATA_ALIASES
    + _KIND_ALIASES
    + _CORRELATION_ALIASES
    + _ORIGIN_ALIASES
    + _PERMISSION_ALIASES
)


def _first_present(obj: Any, names: Sequence[str]) -> Any:
    for name in names:
        if isinstance(obj, Mapping):
            if name in obj and obj[name] is not None:
                return obj[name]
        elif hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return None


def _fingerprint(obj: Any) -> str:
    import hashlib
    import json

    try:
        encoded = json.dumps(obj, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        encoded = repr(obj)
    return hashlib.sha1(encoded.encode("utf-8")).hexdigest()[:16]


class Event:
    """An identified event carried by a bridge.

    Every event has a stable ``event_id``. Original events and correlation
    receipts are both :class:`Event` instances, distinguished by ``kind``; a
    receipt additionally carries ``correlation_id`` pointing at the original
    event it answers.

    Args:
        event_id: Stable identity of this event. Generated when omitted.
        event_type: pyee event name used when the cabinet fans the event out.
        data: The event payload.
        kind: ``"original"`` or ``"receipt"`` (an :class:`EventKind` is fine).
        correlation_id: Identity of the original event for a receipt.
        origin: The originating node, for example ``"A"``.
        required_permission: The receive permission this event requires.
        metadata: Extra structured attributes visible to policies and receivers.
    """

    def __init__(
        self,
        event_id: str | None = None,
        event_type: str = "event",
        data: Any = None,
        kind: str | EventKind = EventKind.ORIGINAL,
        correlation_id: str | None = None,
        origin: str | None = None,
        required_permission: str | None = None,
        metadata: dict[str, Any] | None = None,
        *,
        id: str | None = None,
        type: str | None = None,
        payload: Any = None,
        permission: str | None = None,
        correlation: str | None = None,
        **extra: Any,
    ) -> None:
        self.event_id: str = event_id or id or _new_id("evt")
        self.event_type: str = type or (
            event_type if event_type != "event" else "event"
        )
        if payload is not None and data is None:
            data = payload
        self.data: Any = data
        self.kind: str = normalize_kind(kind)
        self.correlation_id: str | None = correlation_id or correlation
        self.origin: str | None = origin
        if permission is not None and required_permission is None:
            required_permission = permission
        self.required_permission: str | None = required_permission
        merged_metadata: dict[str, Any] = dict(metadata or {})
        merged_metadata.update(extra)
        self.metadata: dict[str, Any] = merged_metadata

    @property
    def kind_value(self) -> str:
        """The canonical string kind of the event."""
        return self.kind

    @property
    def is_original(self) -> bool:
        """Whether this event is an original incoming item."""
        return self.kind == EventKind.ORIGINAL.value

    @property
    def is_receipt(self) -> bool:
        """Whether this event is a correlation receipt."""
        return self.kind == EventKind.RECEIPT.value

    def get(self, key: str, default: Any = None) -> Any:
        """Return a metadata value, falling back to an attribute."""
        if key in self.metadata:
            return self.metadata[key]
        return getattr(self, key, default)

    def __getitem__(self, key: str) -> Any:
        return self.metadata[key]

    def __contains__(self, key: object) -> bool:
        return key in self.metadata or hasattr(self, str(key))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to a plain dictionary."""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "data": self.data,
            "kind": self.kind,
            "correlation_id": self.correlation_id,
            "origin": self.origin,
            "required_permission": self.required_permission,
            "metadata": dict(self.metadata),
        }

    def __repr__(self) -> str:
        return (
            f"Event(event_id={self.event_id!r}, kind={self.kind!r}, "
            f"event_type={self.event_type!r}, correlation_id={self.correlation_id!r})"
        )

    @classmethod
    def original(
        cls,
        event_id: str | None = None,
        data: Any = None,
        event_type: str = "event",
        **kwargs: Any,
    ) -> "Event":
        """Build an original event.

        The first positional argument is the event identity. A non-string first
        argument is treated as the payload for convenience.
        """
        if event_id is not None and not isinstance(event_id, str):
            data = event_id
            event_id = None
        return cls(
            event_id=event_id,
            event_type=event_type,
            data=data,
            kind=EventKind.ORIGINAL,
            **kwargs,
        )

    @classmethod
    def receipt(
        cls,
        correlation_id: str,
        data: Any = None,
        event_id: str | None = None,
        event_type: str = "receipt",
        **kwargs: Any,
    ) -> "Event":
        """Build a correlation receipt with its own identity and permission."""
        kwargs.setdefault("kind", EventKind.RECEIPT)
        kwargs.setdefault("required_permission", ReceivePermission.RECEIPT)
        return cls(
            event_id=event_id or _new_id("rcpt"),
            event_type=event_type,
            data=data,
            correlation_id=correlation_id,
            **kwargs,
        )


IdentifiedEvent = Event
BridgeEvent = Event
TrackedEvent = Event
Message = Event
IncomingItem = Event
Item = Event


class Receipt(Event):
    """A correlation receipt: a distinct identified event tied to an original."""

    def __init__(
        self,
        correlation_id: str | None = None,
        event_id: str | None = None,
        *,
        data: Any = None,
        event_type: str = "receipt",
        origin: str | None = None,
        required_permission: str | None = ReceivePermission.RECEIPT,
        metadata: dict[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(
            event_id=event_id or _new_id("rcpt"),
            event_type=event_type,
            data=data,
            kind=EventKind.RECEIPT,
            correlation_id=correlation_id,
            origin=origin,
            required_permission=required_permission,
            metadata=metadata,
            **extra,
        )

    @classmethod
    def for_event(cls, original: Event, **kwargs: Any) -> "Receipt":
        """Create a receipt correlated with ``original``."""
        return cls(
            correlation_id=original.event_id,
            origin=original.origin,
            data=kwargs.pop("data", original.data),
            **kwargs,
        )


CorrelationReceipt = Receipt
CorrelatedReceipt = Receipt
ReturnReceipt = Receipt
UpstreamReceipt = Receipt


def coerce_event(obj: Any, event_type: str | None = None) -> Event:
    """Coerce an event-like object, mapping/dict or raw payload into an :class:`Event`.

    Identity is taken from common id aliases; content-less raw values receive a
    stable content fingerprint so repeated delivery of the same payload still
    deduplicates.
    """
    if isinstance(obj, Event):
        return obj

    if isinstance(obj, Mapping):
        event_id = _first_present(obj, _EVENT_ID_ALIASES)
        type_value = _first_present(obj, _EVENT_TYPE_ALIASES)
        data = _first_present(obj, _DATA_ALIASES)
        if data is None:
            data = dict(obj)
        kind = _first_present(obj, _KIND_ALIASES) or EventKind.ORIGINAL
        correlation_id = _first_present(obj, _CORRELATION_ALIASES)
        origin = _first_present(obj, _ORIGIN_ALIASES)
        permission = _first_present(obj, _PERMISSION_ALIASES)
        metadata = {
            str(key): value
            for key, value in obj.items()
            if str(key) not in _ALL_ALIAS_KEYS
        }
        return Event(
            event_id=str(event_id)
            if event_id is not None
            else f"fp-{_fingerprint(obj)}",
            event_type=str(type_value or event_type or "event"),
            data=data,
            kind=kind,
            correlation_id=str(correlation_id) if correlation_id is not None else None,
            origin=str(origin) if origin is not None else None,
            required_permission=str(permission) if permission is not None else None,
            metadata=metadata,
        )

    if hasattr(obj, "event_id") or hasattr(obj, "id") or hasattr(obj, "kind"):
        event_id = _first_present(obj, _EVENT_ID_ALIASES)
        type_value = _first_present(obj, _EVENT_TYPE_ALIASES)
        data = _first_present(obj, _DATA_ALIASES)
        if data is None:
            data = obj
        kind = _first_present(obj, _KIND_ALIASES) or EventKind.ORIGINAL
        correlation_id = _first_present(obj, _CORRELATION_ALIASES)
        origin = _first_present(obj, _ORIGIN_ALIASES)
        permission = _first_present(obj, _PERMISSION_ALIASES)
        return Event(
            event_id=str(event_id)
            if event_id is not None
            else f"fp-{_fingerprint(obj)}",
            event_type=str(type_value or event_type or "event"),
            data=data,
            kind=kind,
            correlation_id=str(correlation_id) if correlation_id is not None else None,
            origin=str(origin) if origin is not None else None,
            required_permission=str(permission) if permission is not None else None,
        )

    return Event(
        event_id=f"fp-{_fingerprint(obj)}",
        event_type=event_type or "event",
        data=obj,
        kind=EventKind.ORIGINAL,
    )


@dataclass(frozen=True)
class LedgerEntry:
    """One append-only fact in the verifiable event ledger."""

    seq: int
    kind: str
    event_id: str | None = None
    correlation_id: str | None = None
    bridge_id: str | None = None
    cabinet_id: str | None = None
    status: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    recorded_at: float = field(default_factory=time.monotonic)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly snapshot of the entry."""
        return {
            "seq": self.seq,
            "kind": self.kind,
            "event_id": self.event_id,
            "correlation_id": self.correlation_id,
            "bridge_id": self.bridge_id,
            "cabinet_id": self.cabinet_id,
            "status": self.status,
            "detail": dict(self.detail),
            "recorded_at": self.recorded_at,
        }


class EventLedger:
    """Thread-safe append-only event account book.

    Entries are never updated or removed. Deregistering a route or changing a
    registration only appends new facts, so completed event accounts remain
    auditable forever.
    """

    def __init__(self) -> None:
        self._entries: list[LedgerEntry] = []
        self._lock = threading.RLock()
        self._seq = 0

    def append(
        self,
        kind: str,
        *,
        event_id: str | None = None,
        correlation_id: str | None = None,
        bridge_id: str | None = None,
        cabinet_id: str | None = None,
        status: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> LedgerEntry:
        """Append one ledger fact and return it."""
        with self._lock:
            self._seq += 1
            entry = LedgerEntry(
                seq=self._seq,
                kind=kind,
                event_id=event_id,
                correlation_id=correlation_id,
                bridge_id=bridge_id,
                cabinet_id=cabinet_id,
                status=status,
                detail=dict(detail or {}),
            )
            self._entries.append(entry)
            return entry

    @property
    def entries(self) -> tuple[LedgerEntry, ...]:
        """All ledger entries in append order."""
        with self._lock:
            return tuple(self._entries)

    def query(
        self,
        *,
        kind: str | None = None,
        event_id: str | None = None,
        correlation_id: str | None = None,
        bridge_id: str | None = None,
        cabinet_id: str | None = None,
    ) -> list[LedgerEntry]:
        """Return entries matching every supplied filter."""
        with self._lock:
            result = list(self._entries)
        if kind is not None:
            result = [entry for entry in result if entry.kind == kind]
        if event_id is not None:
            result = [entry for entry in result if entry.event_id == event_id]
        if correlation_id is not None:
            result = [
                entry
                for entry in result
                if entry.correlation_id == correlation_id
                or entry.event_id == correlation_id
            ]
        if bridge_id is not None:
            result = [entry for entry in result if entry.bridge_id == bridge_id]
        if cabinet_id is not None:
            result = [entry for entry in result if entry.cabinet_id == cabinet_id]
        return result

    def for_event(self, event_id: str) -> list[LedgerEntry]:
        """Return every ledger fact touching ``event_id``."""
        return self.query(event_id=event_id)

    def receipts(self, correlation_id: str | None = None) -> list[LedgerEntry]:
        """Return receipt-related ledger facts, optionally for one correlation."""
        receipt_kinds = {"completion_receipt", "receipt_issued", "receipt"}
        entries = [entry for entry in self.entries if entry.kind in receipt_kinds]
        if correlation_id is not None:
            entries = [
                entry
                for entry in entries
                if entry.correlation_id == correlation_id
                or entry.event_id == correlation_id
            ]
        return entries

    def snapshot(self) -> list[dict[str, Any]]:
        """Return a JSON-friendly copy of the whole ledger."""
        return [entry.to_dict() for entry in self.entries]

    audit = snapshot

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __iter__(self) -> Any:
        return iter(self.entries)


Ledger = EventLedger
EventAccountBook = EventLedger
AccountBook = EventLedger
AuditLedger = EventLedger
EventJournal = EventLedger
Journal = EventLedger


@dataclass
class RouteSource:
    """One approved route that delivered an event to a cabinet."""

    bridge_id: str
    seq: int
    outcome: str
    duplicate: bool = False
    recorded_at: float = field(default_factory=time.monotonic)


@dataclass
class AckRecord:
    """A confirmed invocation of one receiver, kept separate by listener kind."""

    seq: int
    listener_kind: str
    listener: str
    event_id: str | None
    succeeded: bool
    error: str | None = None
    recorded_at: float = field(default_factory=time.monotonic)


Acknowledgement = AckRecord
Ack = AckRecord
Confirmation = AckRecord
ReceiverAcknowledgement = AckRecord


@dataclass
class CompletionReceipt:
    """A per-route completion receipt for a delivered event."""

    receipt_id: str
    event_id: str
    bridge_id: str
    cabinet_id: str
    seq: int
    outcome: str
    correlation_id: str | None = None
    status: str = "completed"
    recorded_at: float = field(default_factory=time.monotonic)


DeliveryReceipt = CompletionReceipt
RouteReceipt = CompletionReceipt
CompletionAck = CompletionReceipt


@dataclass
class EventAccount:
    """The cabinet's account for one identified event.

    Original events are deduplicated by identity across routes; receipts keep
    their own account keyed by their own identity.
    """

    event_id: str
    kind: str
    event_type: str
    cabinet_id: str
    correlation_id: str | None = None
    origin: str | None = None
    policy_version: int | str | None = None
    status: str = "received"
    sources: list[RouteSource] = field(default_factory=list)
    acks: list[AckRecord] = field(default_factory=list)
    completion_receipts: list[CompletionReceipt] = field(default_factory=list)
    first_seq: int | None = None
    handled_seq: int | None = None

    def source_bridge_ids(self) -> list[str]:
        """Return the bridge ids of every route that delivered this event."""
        return [source.bridge_id for source in self.sources]

    def ordinary_acknowledgements(self) -> list[AckRecord]:
        """Return confirmed records from persistent ``on`` receivers."""
        return [ack for ack in self.acks if ack.listener_kind == "ordinary"]

    def one_shot_acknowledgements(self) -> list[AckRecord]:
        """Return confirmed records from one-shot ``once`` callbacks."""
        return [ack for ack in self.acks if ack.listener_kind == "one_shot"]


Account = EventAccount
CabinetAccount = EventAccount
EventRecord = EventAccount


@dataclass
class DeliveryResult:
    """The outcome of routing one event through one bridge."""

    event: Event
    outcome: str
    handled: bool = False
    duplicate: bool = False
    account: EventAccount | None = None
    receipt: CompletionReceipt | None = None
    error: BaseException | None = None
    policy_version: int | str | None = None

    @property
    def ok(self) -> bool:
        """Whether the route completed without denial, rejection or failure."""
        return self.error is None and self.outcome not in {
            DeliveryOutcome.DENIED.value,
            DeliveryOutcome.REJECTED.value,
            DeliveryOutcome.FAILED.value,
        }


class RegistrationPolicy:
    """A versioned registration rule set applied when an item starts dispatch.

    The policy object is captured by an in-flight item, so approving a new
    version never retroactively changes items that already started.
    """

    def __init__(
        self,
        version: int = 1,
        *,
        name: str = "registration",
        allowed_kinds: Iterable[str] | None = None,
        required_permissions: Iterable[str] | None = None,
        required_metadata: Iterable[str] | None = None,
        required_fields: Iterable[str] | None = None,
        required_values: Mapping[str, Any] | None = None,
        predicate: Callable[[Event], bool] | None = None,
        restrictions: Mapping[str, Any] | None = None,
        description: str = "",
    ) -> None:
        self.version: int = int(version)
        self.name: str = name
        self.allowed_kinds: frozenset[str] | None = (
            frozenset(normalize_kind(kind) for kind in allowed_kinds)
            if allowed_kinds is not None
            else None
        )
        self.required_permissions: frozenset[str] = frozenset(
            required_permissions or ()
        )
        self.required_metadata: frozenset[str] = frozenset(
            required_metadata or required_fields or ()
        )
        self.required_values: Mapping[str, Any] = dict(required_values or {})
        self.predicate: Callable[[Event], bool] | None = predicate
        self.restrictions: dict[str, Any] = dict(restrictions or {})
        self.description: str = description

    @classmethod
    def original(cls) -> "RegistrationPolicy":
        """Build the original, unrestricted registration version."""
        return cls(
            version=1,
            name="original-registration",
            description="Rules in force at start.",
        )

    def check(self, event: Event) -> list[str]:
        """Return a list of human-readable violations for ``event``."""
        violations: list[str] = []
        if (
            self.allowed_kinds is not None
            and normalize_kind(event.kind) not in self.allowed_kinds
        ):
            violations.append(
                f"kind {event.kind!r} not in allowed kinds {sorted(self.allowed_kinds)!r}"
            )
        for permission in self.required_permissions:
            if event.required_permission != permission and permission not in {
                ReceivePermission.ORIGINAL,
                ReceivePermission.RECEIPT,
            }:
                violations.append(f"missing required permission {permission!r}")
        for key in self.required_metadata:
            if key not in event.metadata and not hasattr(event, key):
                violations.append(f"missing required registration field {key!r}")
        for key, expected in self.required_values.items():
            actual = event.metadata.get(key, getattr(event, key, None))
            if actual != expected:
                violations.append(
                    f"registration field {key!r} must equal {expected!r}, got {actual!r}"
                )
        if self.predicate is not None and not self.predicate(event):
            violations.append("custom registration predicate rejected the event")
        return violations

    def allows(self, event: Event) -> bool:
        """Return whether ``event`` satisfies this policy."""
        return not self.check(event)

    def __repr__(self) -> str:
        return f"RegistrationPolicy(version={self.version!r}, name={self.name!r})"


Registration = RegistrationPolicy
PolicyVersion = RegistrationPolicy
RegistrationVersion = RegistrationPolicy
RegistrationRule = RegistrationPolicy
RuleVersion = RegistrationPolicy


@dataclass
class RegistrationChange:
    """An approved registration change bound to a round and policy version."""

    version: int
    policy: RegistrationPolicy
    round: int = 0
    approved_by: str | None = None
    seq: int | None = None
    approved_at: float = field(default_factory=time.monotonic)


PolicyChange = RegistrationChange
RegistrationUpdate = RegistrationChange
RegistrationApproval = RegistrationChange
Approval = RegistrationChange


class RegistrationRegistry:
    """Keeps the ordered registration versions and the current active policy."""

    def __init__(self, policy: RegistrationPolicy | None = None) -> None:
        self._lock = threading.RLock()
        self._versions: list[RegistrationPolicy] = []
        self._changes: list[RegistrationChange] = []
        self._current: RegistrationPolicy | None = None
        self.round = 0
        self.add(policy or RegistrationPolicy.original(), activate=True)

    def add(
        self,
        policy: RegistrationPolicy,
        *,
        activate: bool = True,
        approved_by: str | None = None,
    ) -> RegistrationChange:
        """Register a policy version, optionally making it current."""
        with self._lock:
            self._versions.append(policy)
            change = RegistrationChange(
                version=policy.version,
                policy=policy,
                round=self.round,
                approved_by=approved_by,
            )
            self._changes.append(change)
            if activate or self._current is None:
                self._current = policy
            return change

    def approve_change(
        self,
        policy: RegistrationPolicy | None = None,
        *,
        approved_by: str | None = None,
        **kwargs: Any,
    ) -> RegistrationPolicy:
        """Approve a new registration version and make it current."""
        with self._lock:
            if policy is None:
                next_version = (self._current.version + 1) if self._current else 1
                policy = RegistrationPolicy(version=next_version, **kwargs)
            elif kwargs:
                policy = RegistrationPolicy(
                    version=policy.version,
                    name=policy.name,
                    allowed_kinds=policy.allowed_kinds,
                    required_permissions=policy.required_permissions,
                    required_metadata=policy.required_metadata,
                    predicate=policy.predicate,
                    restrictions=policy.restrictions,
                    description=policy.description,
                )
                for key, value in kwargs.items():
                    setattr(policy, key, value)
            self.add(policy, activate=True, approved_by=approved_by)
            return policy

    def begin_round(self) -> int:
        """Advance the staff approval round and return its number."""
        with self._lock:
            self.round += 1
            return self.round

    new_round = begin_round
    next_round = begin_round

    def register(self, policy: RegistrationPolicy, **kwargs: Any) -> RegistrationChange:
        """Alias for :meth:`add`."""
        return self.add(policy, **kwargs)

    def approve(
        self, policy: RegistrationPolicy | None = None, **kwargs: Any
    ) -> RegistrationPolicy:
        """Alias for :meth:`approve_change`."""
        return self.approve_change(policy, **kwargs)

    def bind(self) -> RegistrationPolicy:
        """Capture the currently active policy for an item starting dispatch."""
        with self._lock:
            assert self._current is not None
            return self._current

    @property
    def current(self) -> RegistrationPolicy:
        """The policy active for items registered from now on."""
        assert self._current is not None
        return self._current

    @property
    def current_version(self) -> int:
        """Version number of the current policy."""
        return self.current.version

    @property
    def versions(self) -> tuple[RegistrationPolicy, ...]:
        """All registered policy versions in order."""
        with self._lock:
            return tuple(self._versions)

    @property
    def changes(self) -> tuple[RegistrationChange, ...]:
        """All approved registration changes in order."""
        with self._lock:
            return tuple(self._changes)

    def policy_for(self, version: int | str | None) -> RegistrationPolicy | None:
        """Look up a registered policy by version number."""
        if version is None:
            return None
        try:
            target = int(version)
        except (TypeError, ValueError):
            return None
        with self._lock:
            return next(
                (policy for policy in self._versions if policy.version == target), None
            )


RegistrationManager = RegistrationRegistry
PolicyRegistry = RegistrationRegistry
RegistrationBook = RegistrationRegistry
Registrar = RegistrationRegistry


class DispatchGate:
    """A controllable block placed on one bridge's dispatch path.

    Arming a gate makes the next dispatch entering it wait until
    :meth:`release`; the dispatch-started fact is already recorded, matching a
    route that was blocked after dispatch began.
    """

    def __init__(self, *, armed: bool = False, timeout: float | None = None) -> None:
        self._open = threading.Event()
        if not armed:
            self._open.set()
        self._condition = threading.Condition()
        self._active = 0
        self._blocked = threading.Event()
        self.timeout = timeout

    def arm(self) -> None:
        """Block subsequent dispatch entries."""
        self._open.clear()

    def release(self) -> None:
        """Release every dispatch currently waiting on the gate."""
        self._open.set()

    resume = release
    unblock = release
    open_gate = release

    def close(self) -> None:
        """Arm the gate (close the dispatch path)."""
        self.arm()

    @property
    def armed(self) -> bool:
        """Whether the gate currently blocks dispatch."""
        return not self._open.is_set()

    @property
    def active_count(self) -> int:
        """Number of dispatch calls currently inside the gate."""
        with self._condition:
            return self._active

    def wait_blocked(self, timeout: float | None = None) -> bool:
        """Wait until at least one dispatch has entered an armed gate."""
        return self._blocked.wait(timeout)

    def enter(self, event: Event | None = None, timeout: float | None = None) -> None:
        """Enter the gate, blocking while it is armed."""
        with self._condition:
            self._active += 1
            if self.armed:
                self._blocked.set()
        try:
            if not self._open.wait(timeout if timeout is not None else self.timeout):
                raise GateTimeout("dispatch gate was not released in time")
        finally:
            with self._condition:
                self._active -= 1
                if self._active == 0:
                    self._blocked.clear()


Gate = DispatchGate
Blocker = DispatchGate
BlockingGate = DispatchGate
DispatchBlocker = DispatchGate


@dataclass
class StagingOutcome:
    """The result of staging one raw batch item."""

    index: int
    raw: Any
    event: Event | None
    error: Exception | None = None


class StagingArea:
    """Isolated staging step for incoming batch items.

    A custom ``stager`` callable receives ``(item, index)`` (or just ``item``)
    and returns an :class:`Event`; raising marks that item failed without
    affecting sibling items.
    """

    def __init__(self, stager: Callable[..., Any] | None = None) -> None:
        self.stager = stager

    def stage(self, item: Any, index: int = 0, event_type: str | None = None) -> Event:
        """Stage one raw item into an identified event."""
        if self.stager is None:
            return coerce_event(item, event_type=event_type)
        try:
            staged = self.stager(item, index)
        except TypeError:
            staged = self.stager(item)
        if isinstance(staged, Event):
            return staged
        return coerce_event(staged, event_type=event_type)


StageBuffer = StagingArea
Stager = StagingArea


@dataclass
class BatchItemResult:
    """Per-item result of a long batch ingestion."""

    index: int
    raw: Any
    event: Event | None
    staged: bool
    deliveries: list[DeliveryResult] = field(default_factory=list)
    error: Exception | None = None

    @property
    def ok(self) -> bool:
        """Whether staging and every route delivery succeeded."""
        return self.error is None and all(result.ok for result in self.deliveries)


BatchItemOutcome = BatchItemResult


@dataclass
class BatchReport:
    """Aggregated result of ingesting a long batch."""

    total: int
    results: list[BatchItemResult] = field(default_factory=list)

    @property
    def succeeded(self) -> list[BatchItemResult]:
        """Results for items fully processed."""
        return [result for result in self.results if result.ok]

    @property
    def failed(self) -> list[BatchItemResult]:
        """Results for items whose staging or dispatch failed."""
        return [result for result in self.results if not result.ok]

    @property
    def ok_count(self) -> int:
        """Number of successful items."""
        return len(self.succeeded)

    @property
    def failed_count(self) -> int:
        """Number of failed items."""
        return len(self.failed)

    def __iter__(self) -> Any:
        return iter(self.results)

    def __len__(self) -> int:
        return len(self.results)


BatchResult = BatchReport
BatchOutcome = BatchReport


class Cabinet(EventEmitter):
    """The receiving counter/柜 with identity dedup, permissions and accounts.

    The cabinet is itself a pyee :class:`EventEmitter`: attach ordinary
    receivers with :meth:`on` and one-shot callbacks with :meth:`once`. Their
    confirmed invocations are recorded in separate acknowledgement streams so
    the two kinds of records never mix.

    Args:
        cabinet_id: Stable identity of this cabinet (part of the dedup key).
        ledger: Shared immutable ledger; a private one is created when omitted.
        permissions: Receive license, as a :class:`PermissionSet`, permission
            names, or ``None`` to grant both original and receipt permissions.
        registry: Optional registration registry used for policy lookups.
    """

    def __init__(
        self,
        cabinet_id: str = "cabinet",
        *,
        ledger: EventLedger | None = None,
        permissions: Any = None,
        registry: RegistrationRegistry | None = None,
    ) -> None:
        super().__init__()
        self.cabinet_id: str = cabinet_id
        self.ledger: EventLedger = ledger if ledger is not None else EventLedger()
        self.permissions: PermissionSet = normalize_permissions(permissions)
        self.registry = registry
        self._state_lock = threading.RLock()
        self._accounts: dict[str, EventAccount] = {}
        self._by_event_id: dict[str, EventAccount] = {}
        self._acks: list[AckRecord] = []
        self._handler_kind: dict[int, str] = {}
        self._handler_original: dict[int, Callable[..., Any]] = {}
        self._current_event: ContextVar[Any] = ContextVar(
            f"cabinet-{cabinet_id}-current-event", default=None
        )
        self.ledger.append(
            "cabinet_created",
            cabinet_id=cabinet_id,
            detail={"permissions": sorted(self.permissions.grants)},
        )

    def _add_event_handler(
        self, event: str, k: Callable[..., Any], v: Callable[..., Any]
    ) -> None:
        listener_kind = "one_shot" if k is not v else "ordinary"
        self._handler_kind[id(v)] = listener_kind
        self._handler_original[id(v)] = k
        super()._add_event_handler(event, k, v)

    def emit(self, event: str, *args: Any, **kwargs: Any) -> bool:
        token = self._current_event.set(args[0] if args else None)
        try:
            return super().emit(event, *args, **kwargs)
        finally:
            self._current_event.reset(token)

    def _emit_run(
        self,
        f: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        listener_kind = self._handler_kind.get(id(f), "ordinary")
        listener = self._handler_original.get(id(f), f)
        current = self._current_event.get()
        event_id = getattr(current, "event_id", None)
        if event_id is None and isinstance(current, str):
            event_id = current
        try:
            super()._emit_run(f, args, kwargs)
        except Exception as exc:
            self._record_ack(event_id, listener_kind, listener, False, exc)
            raise
        self._record_ack(event_id, listener_kind, listener, True, None)

    def _record_ack(
        self,
        event_id: str | None,
        listener_kind: str,
        listener: Callable[..., Any],
        succeeded: bool,
        error: BaseException | None,
    ) -> None:
        listener_name = getattr(listener, "__name__", None) or repr(listener)
        entry = self.ledger.append(
            "acknowledgement",
            event_id=event_id,
            cabinet_id=self.cabinet_id,
            status="confirmed" if succeeded else "failed",
            detail={
                "listener_kind": listener_kind,
                "listener": listener_name,
                "error": str(error) if error is not None else None,
            },
        )
        record = AckRecord(
            seq=entry.seq,
            listener_kind=listener_kind,
            listener=listener_name,
            event_id=event_id,
            succeeded=succeeded,
            error=str(error) if error is not None else None,
        )
        with self._state_lock:
            self._acks.append(record)
            account = self._by_event_id.get(event_id) if event_id else None
            if account is not None:
                account.acks.append(record)

    def authorize(self, event: Event) -> str:
        """Check the event's receive permission against the cabinet license."""
        permission = event.required_permission or ReceivePermission.for_kind(event.kind)
        if not self.permissions.allows(permission, event.kind):
            raise BridgePermissionDenied(
                f"cabinet {self.cabinet_id!r} does not grant permission "
                f"{permission!r} for {event.kind!r} event {event.event_id!r}"
            )
        return permission

    def grant(self, permission: str) -> None:
        """Grant a receive permission and record the fact."""
        self.permissions.grant(permission)
        self.ledger.append(
            "permission_granted",
            cabinet_id=self.cabinet_id,
            detail={
                "permission": permission,
                "grants": sorted(self.permissions.grants),
            },
        )

    def revoke(self, permission: str) -> None:
        """Revoke a receive permission and record the fact."""
        self.permissions.revoke(permission)
        self.ledger.append(
            "permission_revoked",
            cabinet_id=self.cabinet_id,
            detail={
                "permission": permission,
                "grants": sorted(self.permissions.grants),
            },
        )

    def ensure_registry(self) -> RegistrationRegistry:
        """Return the registration registry, creating a private one if needed."""
        if self.registry is None:
            self.registry = RegistrationRegistry()
        return self.registry

    def approve_registration_change(
        self,
        policy: RegistrationPolicy | None = None,
        *,
        approved_by: str | None = None,
        **kwargs: Any,
    ) -> RegistrationPolicy:
        """Approve a registration change through the cabinet's registry."""
        registry = self.ensure_registry()
        new_policy = registry.approve_change(policy, approved_by=approved_by, **kwargs)
        self.ledger.append(
            "registration_change_approved",
            cabinet_id=self.cabinet_id,
            detail={"version": new_policy.version, "name": new_policy.name},
        )
        return new_policy

    update_registration = approve_registration_change
    change_registration = approve_registration_change

    @property
    def current_policy(self) -> RegistrationPolicy:
        """The registration policy currently active for new items."""
        return self.ensure_registry().current

    @staticmethod
    def _account_key(event: Event) -> str:
        return f"{normalize_kind(event.kind)}:{event.event_id}"

    def _store_rejected(
        self,
        event: Event,
        bridge_id: str | None,
        policy: RegistrationPolicy | None,
        status: str,
        reason: str,
    ) -> EventAccount:
        key = self._account_key(event)
        with self._state_lock:
            account = self._accounts.get(key)
            if account is None:
                account = EventAccount(
                    event_id=event.event_id,
                    kind=event.kind,
                    event_type=event.event_type,
                    cabinet_id=self.cabinet_id,
                    correlation_id=event.correlation_id,
                    origin=event.origin,
                    policy_version=getattr(policy, "version", None),
                    status=status,
                )
                self._accounts[key] = account
                self._by_event_id[event.event_id] = account
            account.status = status
            entry = self.ledger.append(
                "route_delivery",
                event_id=event.event_id,
                correlation_id=event.correlation_id,
                bridge_id=bridge_id,
                cabinet_id=self.cabinet_id,
                status=status,
                detail={"reason": reason},
            )
            account.sources.append(
                RouteSource(bridge_id or "unknown", entry.seq, status, duplicate=False)
            )
            return account

    def _record_completion(
        self,
        event: Event,
        account: EventAccount,
        bridge_id: str | None,
        *,
        outcome: str,
        status: str,
    ) -> CompletionReceipt:
        entry = self.ledger.append(
            "completion_receipt",
            event_id=event.event_id,
            correlation_id=event.correlation_id,
            bridge_id=bridge_id,
            cabinet_id=self.cabinet_id,
            status=status,
            detail={"outcome": outcome},
        )
        receipt = CompletionReceipt(
            receipt_id=_new_id("rcpt"),
            event_id=event.event_id,
            bridge_id=bridge_id or "unknown",
            cabinet_id=self.cabinet_id,
            seq=entry.seq,
            outcome=outcome,
            correlation_id=event.correlation_id,
            status=status,
        )
        with self._state_lock:
            account.completion_receipts.append(receipt)
        return receipt

    def deliver(
        self,
        event: Any,
        *,
        bridge: "Bridge | None" = None,
        bridge_id: str | None = None,
        policy: RegistrationPolicy | None = None,
        strict: bool = True,
        emit_listeners: bool = True,
        fanout_name: str | None = None,
    ) -> DeliveryResult:
        """Deliver one identified event to this cabinet.

        Original events with the same identity are handled once; every approved
        route still adds a source and a completion receipt. Receipts use their
        own identity and permission and never merge into the original account.

        Args:
            event: An :class:`Event`, event-like mapping or raw payload.
            bridge: The route delivering the event (used for provenance).
            bridge_id: Alternative route identity when ``bridge`` is omitted.
            policy: The registration policy captured when dispatch started.
            strict: When true, permission/policy rejection raises; when false a
                :class:`DeliveryResult` with a denied/rejected outcome is returned.
            emit_listeners: Whether to fan the accepted event to pyee receivers.
        """
        delivery = coerce_event(event)
        route_id = getattr(bridge, "bridge_id", None) or bridge_id
        policy_version = getattr(policy, "version", None)

        try:
            self.authorize(delivery)
        except BridgePermissionDenied as exc:
            self.ledger.append(
                "permission_denied",
                event_id=delivery.event_id,
                correlation_id=delivery.correlation_id,
                bridge_id=route_id,
                cabinet_id=self.cabinet_id,
                status="denied",
                detail={
                    "kind": delivery.kind,
                    "permission": delivery.required_permission
                    or ReceivePermission.for_kind(delivery.kind),
                    "grants": sorted(self.permissions.grants),
                },
            )
            account = self._store_rejected(
                delivery, route_id, policy, "denied", str(exc)
            )
            result = DeliveryResult(
                event=delivery,
                outcome=DeliveryOutcome.DENIED.value,
                account=account,
                error=exc,
                policy_version=policy_version,
            )
            if strict:
                raise
            return result

        if policy is not None:
            violations = policy.check(delivery)
            if violations:
                error = RegistrationRestrictionError(
                    f"registration policy v{policy.version} rejected "
                    f"{delivery.event_id}: {'; '.join(violations)}"
                )
                self.ledger.append(
                    "registration_rejected",
                    event_id=delivery.event_id,
                    correlation_id=delivery.correlation_id,
                    bridge_id=route_id,
                    cabinet_id=self.cabinet_id,
                    status="rejected",
                    detail={
                        "violations": violations,
                        "policy_version": policy.version,
                    },
                )
                account = self._store_rejected(
                    delivery, route_id, policy, "rejected", "; ".join(violations)
                )
                result = DeliveryResult(
                    event=delivery,
                    outcome=DeliveryOutcome.REJECTED.value,
                    account=account,
                    error=error,
                    policy_version=policy.version,
                )
                if strict:
                    raise error
                return result

        key = self._account_key(delivery)
        with self._state_lock:
            existing = self._accounts.get(key)
            if existing is not None and existing.status in {"dispatching", "handled"}:
                account = existing
                duplicate = True
                source_entry = self.ledger.append(
                    "route_delivery",
                    event_id=delivery.event_id,
                    correlation_id=delivery.correlation_id,
                    bridge_id=route_id,
                    cabinet_id=self.cabinet_id,
                    status="duplicate",
                )
                account.sources.append(
                    RouteSource(
                        route_id or "unknown", source_entry.seq, "duplicate", True
                    )
                )
            else:
                duplicate = False
                if existing is None:
                    account = EventAccount(
                        event_id=delivery.event_id,
                        kind=delivery.kind,
                        event_type=delivery.event_type,
                        cabinet_id=self.cabinet_id,
                        correlation_id=delivery.correlation_id,
                        origin=delivery.origin,
                        policy_version=policy_version,
                        status="dispatching",
                    )
                    self._accounts[key] = account
                    self._by_event_id[delivery.event_id] = account
                else:
                    account = existing
                    account.status = "dispatching"
                    account.policy_version = policy_version
                source_entry = self.ledger.append(
                    "route_delivery",
                    event_id=delivery.event_id,
                    correlation_id=delivery.correlation_id,
                    bridge_id=route_id,
                    cabinet_id=self.cabinet_id,
                    status="dispatched",
                )
                account.first_seq = account.first_seq or source_entry.seq
                account.sources.append(
                    RouteSource(
                        route_id or "unknown", source_entry.seq, "delivered", False
                    )
                )

        if duplicate:
            receipt = self._record_completion(
                delivery,
                account,
                route_id,
                outcome=DeliveryOutcome.DUPLICATE.value,
                status="duplicate",
            )
            return DeliveryResult(
                event=delivery,
                outcome=DeliveryOutcome.DUPLICATE.value,
                handled=False,
                duplicate=True,
                account=account,
                receipt=receipt,
                policy_version=policy_version,
            )

        if emit_listeners:
            try:
                self.emit(fanout_name or delivery.event_type, delivery)
            except Exception as exc:
                with self._state_lock:
                    account.status = "failed"
                self.ledger.append(
                    "event_handling_failed",
                    event_id=delivery.event_id,
                    bridge_id=route_id,
                    cabinet_id=self.cabinet_id,
                    status="failed",
                    detail={"error_type": type(exc).__name__, "error": str(exc)},
                )
                raise

        with self._state_lock:
            account.status = "handled"
            handled_entry = self.ledger.append(
                "event_handled",
                event_id=delivery.event_id,
                correlation_id=delivery.correlation_id,
                bridge_id=route_id,
                cabinet_id=self.cabinet_id,
                status="handled",
            )
            account.handled_seq = handled_entry.seq

        receipt = self._record_completion(
            delivery,
            account,
            route_id,
            outcome=DeliveryOutcome.DELIVERED.value,
            status="completed",
        )
        return DeliveryResult(
            event=delivery,
            outcome=DeliveryOutcome.DELIVERED.value,
            handled=True,
            duplicate=False,
            account=account,
            receipt=receipt,
            policy_version=policy_version,
        )

    def process(self, event: Any, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`deliver`."""
        return self.deliver(event, **kwargs)

    def handle(self, event: Any, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`deliver`."""
        return self.deliver(event, **kwargs)

    def receive(self, event: Any, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`deliver`."""
        return self.deliver(event, **kwargs)

    def accept(self, event: Any, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`deliver`."""
        return self.deliver(event, **kwargs)

    def ingest(self, event: Any, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`deliver`."""
        return self.deliver(event, **kwargs)

    def record_event(self, event: Any, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`deliver`."""
        return self.deliver(event, **kwargs)

    def issue_correlation_receipt(
        self,
        original: Any,
        *,
        bridge: "Bridge | None" = None,
        bridge_id: str | None = None,
        data: Any = None,
    ) -> Receipt:
        """Create a distinct, identified receipt correlated with ``original``."""
        source_event = coerce_event(original)
        receipt = Receipt.for_event(
            source_event,
            data=data if data is not None else source_event.data,
        )
        route_id = getattr(bridge, "bridge_id", None) or bridge_id
        self.ledger.append(
            "receipt_issued",
            event_id=receipt.event_id,
            correlation_id=source_event.event_id,
            bridge_id=route_id,
            cabinet_id=self.cabinet_id,
            status="issued",
        )
        return receipt

    def account(self, event_id: str) -> EventAccount | None:
        """Return the account for an event's own identity, if any."""
        with self._state_lock:
            return self._by_event_id.get(event_id)

    def accounts(self) -> tuple[EventAccount, ...]:
        """Return all event accounts."""
        with self._state_lock:
            return tuple(self._accounts.values())

    def records(self) -> tuple[EventAccount, ...]:
        """Alias for :meth:`accounts`."""
        return self.accounts()

    @property
    def log(self) -> EventLedger:
        """The cabinet's append-only event ledger."""
        return self.ledger

    @property
    def seen_event_ids(self) -> list[str]:
        """Identities of every event this cabinet has an account for."""
        with self._state_lock:
            return list(self._by_event_id.keys())

    @property
    def handled_event_ids(self) -> list[str]:
        """Identities of events that were handled exactly once."""
        with self._state_lock:
            return [
                account.event_id
                for account in self._accounts.values()
                if account.status == "handled"
            ]

    def sources(self, event_id: str) -> list[str]:
        """Return the ordered valid source bridge ids for one event."""
        account = self.account(event_id)
        return account.source_bridge_ids() if account is not None else []

    def completion_receipts(
        self,
        event_id: str | None = None,
        *,
        bridge_id: str | None = None,
    ) -> list[CompletionReceipt]:
        """Return per-route completion receipts, optionally filtered."""
        receipts: list[CompletionReceipt] = []
        for account in self.accounts():
            for receipt in account.completion_receipts:
                if event_id is not None and receipt.event_id != event_id:
                    continue
                if bridge_id is not None and receipt.bridge_id != bridge_id:
                    continue
                receipts.append(receipt)
        return receipts

    def correlation_receipts(
        self,
        event_id: str,
        *,
        status: str | None = None,
    ) -> list[EventAccount]:
        """Return receipt accounts correlated with ``event_id``."""
        return [
            account
            for account in self.accounts()
            if account.kind == EventKind.RECEIPT.value
            and account.correlation_id == event_id
            and (status is None or account.status == status)
        ]

    def receipts_for(self, event_id: str) -> list[Any]:
        """Return every receipt fact observable for an original event."""
        combined: list[Any] = list(self.completion_receipts(event_id))
        combined.extend(self.correlation_receipts(event_id))
        return combined

    def acknowledgements(
        self,
        event_id: str | None = None,
        listener_kind: str | None = None,
    ) -> list[AckRecord]:
        """Return acknowledgement records filtered by event and listener kind."""
        with self._state_lock:
            records = list(self._acks)
        if event_id is not None:
            records = [record for record in records if record.event_id == event_id]
        if listener_kind is not None:
            records = [
                record for record in records if record.listener_kind == listener_kind
            ]
        return records

    def ordinary_acknowledgements(self, event_id: str | None = None) -> list[AckRecord]:
        """Return confirmed records for persistent ``on`` receivers."""
        return self.acknowledgements(event_id, listener_kind="ordinary")

    def one_shot_acknowledgements(self, event_id: str | None = None) -> list[AckRecord]:
        """Return confirmed records for one-shot ``once`` callbacks."""
        return self.acknowledgements(event_id, listener_kind="one_shot")

    @property
    def acks(self) -> tuple[AckRecord, ...]:
        """All acknowledgement records in confirmation order."""
        with self._state_lock:
            return tuple(self._acks)

    @property
    def ordinary_acks(self) -> list[AckRecord]:
        """All ordinary-receiver acknowledgement records."""
        return self.ordinary_acknowledgements()

    @property
    def one_shot_acks(self) -> list[AckRecord]:
        """All one-shot-callback acknowledgement records."""
        return self.one_shot_acknowledgements()


Counter = Cabinet
EventCabinet = Cabinet
Sink = Cabinet
TargetCabinet = Cabinet


class Bridge:
    """One approved route carrying pyee events from a source emitter to a cabinet.

    A bridge subscribes a forwarding handler to the source's event names and
    routes each event through :meth:`dispatch`, which captures the active
    registration policy before any gate or cabinet work.
    """

    def __init__(
        self,
        source: EventEmitter | None = None,
        cabinet: Cabinet | EventEmitter | None = None,
        *,
        bridge_id: str | None = None,
        name: str | None = None,
        approved: bool = False,
        event_name: str = "event",
        event_names: Iterable[str] | None = None,
        ledger: EventLedger | None = None,
        registry: RegistrationRegistry | None = None,
        gate: DispatchGate | threading.Event | Callable[[Event], None] | None = None,
        blocker: Any = None,
        executor: ThreadPoolExecutor | None = None,
        target: Cabinet | EventEmitter | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.bridge_id: str = bridge_id or name or _new_id("bridge")
        self.name: str = name or self.bridge_id
        self.source: EventEmitter | None = source
        self.cabinet: Cabinet | EventEmitter | None = (
            cabinet if cabinet is not None else target
        )
        cabinet_ledger = (
            getattr(self.cabinet, "ledger", None) if self.cabinet is not None else None
        )
        if ledger is not None:
            self.ledger: EventLedger = ledger
        elif cabinet_ledger is not None:
            self.ledger = cabinet_ledger
        else:
            self.ledger = EventLedger()
        self.registry = registry
        self.approved: bool = bool(approved)
        self.deregistered: bool = False
        names = (
            tuple(event_names) if event_names is not None else (event_name or "event",)
        )
        self.event_names: tuple[str, ...] = names
        self.gate = gate if gate is not None else blocker
        self.executor = executor
        self.metadata: dict[str, Any] = dict(metadata or {})
        self._listeners: list[tuple[str, Callable[..., Any]]] = []
        self._lock = threading.RLock()
        self.deliveries: list[DeliveryResult] = []
        self.completed_receipts: list[CompletionReceipt] = []
        self.stats: dict[str, int] = {
            "dispatched": 0,
            "handled": 0,
            "duplicate": 0,
            "denied": 0,
            "rejected": 0,
            "failed": 0,
        }

    def _make_forwarder(self, event_name: str) -> Callable[..., DeliveryResult | None]:
        def forwarder(*args: Any, **kwargs: Any) -> DeliveryResult | None:
            if not self.approved or self.deregistered:
                return None
            payload = args[0] if args else None
            return self.dispatch(payload, fanout_name=event_name)

        forwarder.__name__ = f"bridge_forward_{self.bridge_id}_{event_name}"
        return forwarder

    def connect(self) -> "Bridge":
        """Subscribe the bridge's forwarders to the source emitter."""
        if self.source is None:
            raise EventBridgeError(f"bridge {self.bridge_id!r} has no source emitter")
        for event_name in self.event_names:
            forwarder = self._make_forwarder(event_name)
            self.source.on(event_name, forwarder)
            self._listeners.append((event_name, forwarder))
        return self

    def disconnect(self) -> "Bridge":
        """Remove all forwarders from the source emitter."""
        if self.source is not None:
            for event_name, forwarder in self._listeners:
                self.source.remove_listener(event_name, forwarder)
        self._listeners.clear()
        return self

    def approve(self, *, approved_by: str | None = None) -> "Bridge":
        """Mark this route approved and record the approval."""
        with self._lock:
            self.approved = True
        self.ledger.append(
            "bridge_approved",
            bridge_id=self.bridge_id,
            detail={"name": self.name, "approved_by": approved_by},
        )
        return self

    def deregister(self, *, reason: str | None = None) -> "Bridge":
        """Stop routing through this bridge without touching past accounts."""
        self.disconnect()
        with self._lock:
            self.deregistered = True
        self.ledger.append(
            "bridge_deregistered",
            bridge_id=self.bridge_id,
            detail={
                "reason": reason,
                "was_approved": self.approved,
                "completed_receipts": len(self.completed_receipts),
                "stats": dict(self.stats),
            },
        )
        return self

    def _enter_gate(self, event: Event) -> None:
        gate = self.gate
        if gate is None:
            return
        if isinstance(gate, DispatchGate):
            gate.enter(event)
        elif isinstance(gate, threading.Event):
            gate.wait()
        elif callable(gate):
            gate(event)
        else:
            raise EventBridgeError(f"unsupported dispatch gate: {gate!r}")

    def dispatch(
        self,
        event: Any = None,
        *,
        policy: RegistrationPolicy | None = None,
        fanout_name: str | None = None,
    ) -> DeliveryResult:
        """Route one event through this bridge and return its delivery result."""
        delivery = coerce_event(event)
        bound_policy = (
            policy
            if policy is not None
            else (self.registry.bind() if self.registry is not None else None)
        )
        policy_version = getattr(bound_policy, "version", None)
        cabinet_id = getattr(self.cabinet, "cabinet_id", None)
        self.ledger.append(
            "dispatch_started",
            event_id=delivery.event_id,
            correlation_id=delivery.correlation_id,
            bridge_id=self.bridge_id,
            cabinet_id=cabinet_id,
            detail={"policy_version": policy_version},
        )
        self.stats["dispatched"] += 1

        try:
            self._enter_gate(delivery)
        except Exception as exc:
            result = DeliveryResult(
                event=delivery,
                outcome=DeliveryOutcome.FAILED.value,
                error=exc,
                policy_version=policy_version,
            )
            self.ledger.append(
                "route_delivery",
                event_id=delivery.event_id,
                bridge_id=self.bridge_id,
                cabinet_id=cabinet_id,
                status="failed",
                detail={"stage": "gate", "error": str(exc)},
            )
            self._record_result(result)
            return result

        try:
            if isinstance(self.cabinet, Cabinet):
                result = self.cabinet.deliver(
                    delivery,
                    bridge=self,
                    policy=bound_policy,
                    strict=False,
                    fanout_name=fanout_name,
                )
            elif self.cabinet is not None and hasattr(self.cabinet, "deliver"):
                result = self.cabinet.deliver(
                    delivery,
                    bridge=self,
                    policy=bound_policy,
                    strict=False,
                    fanout_name=fanout_name,
                )
            elif self.cabinet is not None:
                self.cabinet.emit(fanout_name or delivery.event_type, delivery)
                result = DeliveryResult(
                    event=delivery,
                    outcome=DeliveryOutcome.DELIVERED.value,
                    handled=True,
                    policy_version=policy_version,
                )
                self.ledger.append(
                    "route_delivery",
                    event_id=delivery.event_id,
                    bridge_id=self.bridge_id,
                    cabinet_id=getattr(self.cabinet, "cabinet_id", None),
                    status="delivered",
                )
            else:
                raise EventBridgeError(f"bridge {self.bridge_id!r} has no cabinet")
        except Exception as exc:
            result = DeliveryResult(
                event=delivery,
                outcome=DeliveryOutcome.FAILED.value,
                error=exc,
                policy_version=policy_version,
            )
            self.ledger.append(
                "route_delivery",
                event_id=delivery.event_id,
                bridge_id=self.bridge_id,
                cabinet_id=cabinet_id,
                status="failed",
                detail={"error_type": type(exc).__name__, "error": str(exc)},
            )

        self._record_result(result)
        return result

    def _record_result(self, result: DeliveryResult) -> None:
        outcome = result.outcome
        if outcome == DeliveryOutcome.HANDLED.value or (
            outcome == DeliveryOutcome.DELIVERED.value and result.handled
        ):
            self.stats["handled"] += 1
        elif outcome == DeliveryOutcome.DUPLICATE.value:
            self.stats["duplicate"] += 1
        elif outcome == DeliveryOutcome.DENIED.value:
            self.stats["denied"] += 1
        elif outcome == DeliveryOutcome.REJECTED.value:
            self.stats["rejected"] += 1
        elif outcome == DeliveryOutcome.FAILED.value:
            self.stats["failed"] += 1
        with self._lock:
            self.deliveries.append(result)
            if result.receipt is not None:
                self.completed_receipts.append(result.receipt)

    def send(self, event: Any = None, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`dispatch`."""
        return self.dispatch(event, **kwargs)

    def publish(self, event: Any = None, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`dispatch`."""
        return self.dispatch(event, **kwargs)

    def forward(self, event: Any = None, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`dispatch`."""
        return self.dispatch(event, **kwargs)

    def route(self, event: Any = None, **kwargs: Any) -> DeliveryResult:
        """Alias for :meth:`dispatch`."""
        return self.dispatch(event, **kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> DeliveryResult:
        payload = args[0] if args else None
        return self.dispatch(coerce_event(payload))


BridgeRoute = Bridge
Route = Bridge
BridgePath = Bridge
Path = Bridge
RouteBridge = Bridge


class EventBridge:
    """The verifiable event-bridge system: source ``A``, approved routes, cabinet.

    The facade owns the shared ledger, registration version registry and
    cabinet. Two approved :class:`Bridge` instances may carry the same original
    event from the source emitter ``A`` to one :class:`Cabinet`; the cabinet
    handles the original once while keeping both route sources and receipts.
    """

    def __init__(
        self,
        source: EventEmitter | None = None,
        cabinet: Cabinet | EventEmitter | None = None,
        *,
        ledger: EventLedger | None = None,
        registry: RegistrationRegistry | None = None,
        policy: RegistrationPolicy | None = None,
        permissions: Any = None,
        name: str = "event-bridge",
        event_name: str = "event",
        event_names: Iterable[str] | None = None,
        executor: ThreadPoolExecutor | None = None,
        target: Cabinet | EventEmitter | None = None,
        sink: Cabinet | EventEmitter | None = None,
        default_approved: bool = False,
        auto_connect: bool = True,
    ) -> None:
        self.name: str = name
        self.source: EventEmitter = source or EventEmitter()
        self.event_names: tuple[str, ...] = tuple(
            event_names if event_names is not None else (event_name or "event",)
        )
        self.default_approved: bool = default_approved
        self.auto_connect: bool = auto_connect
        self._lock = threading.RLock()
        self._executor: ThreadPoolExecutor | None = executor
        self._bridges: dict[str, Bridge] = {}

        provided_target = (
            cabinet if cabinet is not None else (target if target is not None else sink)
        )
        if ledger is not None:
            self.ledger: EventLedger = ledger
        elif isinstance(provided_target, Cabinet):
            self.ledger = provided_target.ledger
        else:
            self.ledger = EventLedger()

        if isinstance(provided_target, Cabinet):
            self.cabinet: Cabinet | EventEmitter = provided_target
            provided_target.ledger = self.ledger
            if permissions is not None:
                provided_target.permissions = normalize_permissions(permissions)
        elif provided_target is not None:
            self.cabinet = provided_target
        else:
            self.cabinet = Cabinet(
                cabinet_id=f"{name}-cabinet",
                ledger=self.ledger,
                permissions=permissions,
            )

        self.registry: RegistrationRegistry = registry or RegistrationRegistry(policy)
        if isinstance(self.cabinet, Cabinet):
            self.cabinet.registry = self.registry

        self.ledger.append(
            "bridge_system_created",
            detail={
                "name": name,
                "source": type(self.source).__name__,
                "cabinet": getattr(
                    self.cabinet, "cabinet_id", type(self.cabinet).__name__
                ),
            },
        )

    def add_bridge(
        self,
        bridge: Bridge | None = None,
        *,
        bridge_id: str | None = None,
        approved: bool | None = None,
        auto_connect: bool | None = None,
        event_name: str | None = None,
        event_names: Iterable[str] | None = None,
        gate: Any = None,
        blocker: Any = None,
        source: EventEmitter | None = None,
        cabinet: Cabinet | EventEmitter | None = None,
        target: Cabinet | EventEmitter | None = None,
        executor: ThreadPoolExecutor | None = None,
        **kwargs: Any,
    ) -> Bridge:
        """Register a route (constructing one when ``bridge`` is omitted)."""
        should_connect = self.auto_connect if auto_connect is None else auto_connect
        if bridge is None:
            route_target = cabinet if cabinet is not None else target
            route = Bridge(
                source=source or self.source,
                cabinet=route_target if route_target is not None else self.cabinet,
                bridge_id=bridge_id,
                approved=self.default_approved if approved is None else approved,
                event_name=event_name
                or (self.event_names[0] if self.event_names else "event"),
                event_names=event_names
                if event_names is not None
                else self.event_names,
                ledger=self.ledger,
                registry=self.registry,
                gate=gate,
                blocker=blocker,
                executor=executor,
                **kwargs,
            )
        else:
            route = bridge
            if bridge.ledger is None:
                bridge.ledger = self.ledger
            if bridge.registry is None:
                bridge.registry = self.registry
            if bridge.source is None:
                bridge.source = source or self.source
            if bridge.cabinet is None:
                bridge.cabinet = (
                    cabinet if cabinet is not None else (target or self.cabinet)
                )
            if approved is not None:
                bridge.approved = approved
            if bridge_id is not None:
                bridge.bridge_id = bridge_id
            if gate is not None:
                bridge.gate = gate
            if blocker is not None:
                bridge.gate = blocker
        with self._lock:
            self._bridges[route.bridge_id] = route
        self.ledger.append(
            "bridge_registered",
            bridge_id=route.bridge_id,
            detail={"approved": route.approved, "event_names": list(route.event_names)},
        )
        if route.approved:
            self.ledger.append(
                "bridge_approved",
                bridge_id=route.bridge_id,
                detail={"name": route.name},
            )
        if should_connect and route.source is not None and not route._listeners:
            route.connect()
        return route

    register_bridge = add_bridge
    attach_bridge = add_bridge
    connect_bridge = add_bridge
    wire_bridge = add_bridge
    add_route = add_bridge
    add_path = add_bridge

    def get_bridge(self, bridge_id: str) -> Bridge | None:
        """Return a registered route by id."""
        with self._lock:
            return self._bridges.get(bridge_id)

    @property
    def bridges(self) -> tuple[Bridge, ...]:
        """All registered routes."""
        with self._lock:
            return tuple(self._bridges.values())

    @property
    def routes(self) -> tuple[Bridge, ...]:
        """Alias for :attr:`bridges`."""
        return self.bridges

    @property
    def log(self) -> EventLedger:
        """The shared append-only event ledger."""
        return self.ledger

    def records(self) -> tuple[EventAccount, ...]:
        """Return all cabinet accounts."""
        return self.accounts()

    def approved_bridges(self) -> tuple[Bridge, ...]:
        """Return routes that are approved and not deregistered."""
        return tuple(
            route for route in self.bridges if route.approved and not route.deregistered
        )

    def approve_bridge(
        self, bridge_id: str, *, approved_by: str | None = None
    ) -> Bridge:
        """Approve a registered route."""
        route = self.get_bridge(bridge_id)
        if route is None:
            raise EventBridgeError(f"unknown bridge {bridge_id!r}")
        route.approve(approved_by=approved_by)
        return route

    approve = approve_bridge

    def deregister_bridge(
        self, bridge_id: str, *, reason: str | None = None
    ) -> Bridge | None:
        """Deregister a route without modifying any completed event account."""
        with self._lock:
            route = self._bridges.pop(bridge_id, None)
        if route is None:
            return None
        route.deregister(reason=reason)
        return route

    remove_bridge = deregister_bridge
    unregister_bridge = deregister_bridge
    deregister = deregister_bridge

    def emit(self, event_name: str, *args: Any, **kwargs: Any) -> bool:
        """Emit a pyee event on the source node ``A``."""
        return self.source.emit(event_name, *args, **kwargs)

    def _routes_for(self, bridge_ids: Iterable[str] | None) -> list[Bridge]:
        if bridge_ids is None:
            return list(self.approved_bridges())
        wanted = frozenset(bridge_ids)
        with self._lock:
            return [
                route
                for bridge_id, route in self._bridges.items()
                if bridge_id in wanted
            ]

    def publish(
        self,
        event: Any = None,
        *,
        bridge_ids: Iterable[str] | None = None,
        concurrent: bool = False,
        timeout: float | None = None,
    ) -> list[DeliveryResult]:
        """Route one identified event through the selected approved bridges."""
        delivery = coerce_event(event)
        routes = self._routes_for(bridge_ids)
        if concurrent and len(routes) > 1:
            with ThreadPoolExecutor(
                max_workers=len(routes),
                thread_name_prefix="gsb-event-bridge",
            ) as pool:
                futures = {
                    pool.submit(route.dispatch, delivery): route for route in routes
                }
                return [future.result(timeout) for future in futures]
        return [route.dispatch(delivery) for route in routes]

    route_event = publish
    send_event = publish
    dispatch_event = publish

    def publish_async(
        self,
        event: Any = None,
        *,
        bridge_ids: Iterable[str] | None = None,
    ) -> list[Any]:
        """Dispatch routes on a shared pool and return their futures."""
        delivery = coerce_event(event)
        routes = self._routes_for(bridge_ids)
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, len(routes)),
                thread_name_prefix="gsb-event-bridge-pool",
            )
        return [self._executor.submit(route.dispatch, delivery) for route in routes]

    def begin_round(self) -> int:
        """Start a new staff approval round."""
        round_number = self.registry.begin_round()
        self.ledger.append("round_begun", detail={"round": round_number})
        return round_number

    def approve_registration_change(
        self,
        policy: RegistrationPolicy | None = None,
        *,
        approved_by: str | None = None,
        **kwargs: Any,
    ) -> RegistrationPolicy:
        """Approve a registration change effective for items started afterwards."""
        new_policy = self.registry.approve_change(
            policy, approved_by=approved_by, **kwargs
        )
        change = self.registry.changes[-1]
        change.seq = self.ledger.append(
            "registration_change_approved",
            detail={
                "version": new_policy.version,
                "name": new_policy.name,
                "round": self.registry.round,
                "approved_by": approved_by,
                "allowed_kinds": sorted(new_policy.allowed_kinds or []),
                "required_metadata": sorted(new_policy.required_metadata),
                "required_values": dict(new_policy.required_values),
            },
        ).seq
        return new_policy

    update_registration = approve_registration_change
    change_registration = approve_registration_change
    apply_registration_change = approve_registration_change
    approve_policy = approve_registration_change

    @property
    def current_policy(self) -> RegistrationPolicy:
        """The registration policy currently active for new items."""
        return self.registry.current

    def grant_permission(self, permission: str) -> None:
        """Grant a receive permission on the shared cabinet."""
        if isinstance(self.cabinet, Cabinet):
            self.cabinet.grant(permission)

    def revoke_permission(self, permission: str) -> None:
        """Revoke a receive permission on the shared cabinet."""
        if isinstance(self.cabinet, Cabinet):
            self.cabinet.revoke(permission)

    def stage_batch(
        self,
        items: Iterable[Any],
        *,
        stager: Callable[..., Any] | None = None,
        staging_area: StagingArea | None = None,
        event_name: str | None = None,
    ) -> list[StagingOutcome]:
        """Stage every batch item with per-item exception isolation."""
        area = staging_area or StagingArea(stager)
        effective_name = event_name or (
            self.event_names[0] if self.event_names else "event"
        )
        outcomes: list[StagingOutcome] = []
        for index, raw in enumerate(items):
            try:
                staged = area.stage(raw, index, event_type=effective_name)
            except Exception as exc:
                self.ledger.append(
                    "batch_stage_failed",
                    detail={
                        "index": index,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                )
                outcomes.append(
                    StagingOutcome(index=index, raw=raw, event=None, error=exc)
                )
            else:
                outcomes.append(StagingOutcome(index=index, raw=raw, event=staged))
        return outcomes

    def ingest_batch(
        self,
        items: Iterable[Any],
        *,
        stager: Callable[..., Any] | None = None,
        staging_area: StagingArea | None = None,
        bridge_ids: Iterable[str] | None = None,
        concurrent: bool = False,
        event_name: str | None = None,
    ) -> BatchReport:
        """Stage and route a long batch without letting one item block others."""
        materialized = list(items)
        outcomes = self.stage_batch(
            materialized,
            stager=stager,
            staging_area=staging_area,
            event_name=event_name,
        )
        report = BatchReport(total=len(materialized))
        for outcome in outcomes:
            item_result = BatchItemResult(
                index=outcome.index,
                raw=outcome.raw,
                event=outcome.event,
                staged=outcome.error is None,
                error=outcome.error,
            )
            if outcome.event is not None:
                try:
                    item_result.deliveries = self.publish(
                        outcome.event,
                        bridge_ids=bridge_ids,
                        concurrent=concurrent,
                    )
                except Exception as exc:
                    item_result.error = exc
                    self.ledger.append(
                        "batch_dispatch_failed",
                        event_id=outcome.event.event_id,
                        detail={"index": outcome.index, "error": str(exc)},
                    )
            report.results.append(item_result)
        self.ledger.append(
            "batch_completed",
            detail={
                "total": report.total,
                "succeeded": report.ok_count,
                "failed": report.failed_count,
            },
        )
        return report

    process_batch = ingest_batch
    run_batch = ingest_batch
    add_batch = ingest_batch

    def account(self, event_id: str) -> EventAccount | None:
        """Return the cabinet account for an event."""
        if isinstance(self.cabinet, Cabinet):
            return self.cabinet.account(event_id)
        return None

    def accounts(self) -> tuple[EventAccount, ...]:
        """Return all cabinet accounts."""
        if isinstance(self.cabinet, Cabinet):
            return self.cabinet.accounts()
        return ()

    def sources_of(self, event_id: str) -> list[str]:
        """Return the two (or more) valid source bridge ids for one event."""
        if isinstance(self.cabinet, Cabinet):
            return self.cabinet.sources(event_id)
        return []

    def sources(self, event_id: str) -> list[str]:
        """Alias for :meth:`sources_of`."""
        return self.sources_of(event_id)

    def receipts_for(self, event_id: str) -> list[Any]:
        """Return completion receipts and correlated receipt events."""
        if isinstance(self.cabinet, Cabinet):
            return self.cabinet.receipts_for(event_id)
        return []

    def completion_receipts(
        self, event_id: str | None = None
    ) -> list[CompletionReceipt]:
        """Return per-route completion receipts."""
        if isinstance(self.cabinet, Cabinet):
            return self.cabinet.completion_receipts(event_id)
        return []

    def acknowledgements(
        self, event_id: str | None = None, listener_kind: str | None = None
    ):
        """Return separated receiver acknowledgement records."""
        if isinstance(self.cabinet, Cabinet):
            return self.cabinet.acknowledgements(event_id, listener_kind)
        return []

    def audit(self) -> list[dict[str, Any]]:
        """Return a JSON-friendly snapshot of the whole event ledger."""
        return self.ledger.snapshot()

    def verify(self) -> dict[str, Any]:
        """Check the bridge's accounting invariants and return a report.

        The report records, per event, its status, valid source routes, handled
        count, completion receipts and separated acknowledgement counts, plus
        any structural ``issues`` (non-contiguous ledger sequence or an
        original event handled more than once).
        """
        issues: list[str] = []
        entries = self.ledger.entries
        expected_seq = 1
        for entry in entries:
            if entry.seq != expected_seq:
                issues.append(
                    f"ledger sequence gap: expected {expected_seq}, found {entry.seq}"
                )
                break
            expected_seq += 1

        event_reports: list[dict[str, Any]] = []
        if isinstance(self.cabinet, Cabinet):
            handled_counts: dict[str, int] = {}
            for entry in self.ledger.query(kind="event_handled"):
                if entry.event_id is not None:
                    handled_counts[entry.event_id] = (
                        handled_counts.get(entry.event_id, 0) + 1
                    )

            for account in self.cabinet.accounts():
                handled_count = handled_counts.get(account.event_id, 0)
                if (
                    account.kind == EventKind.ORIGINAL.value
                    and account.status == "handled"
                ):
                    if handled_count != 1:
                        issues.append(
                            f"original event {account.event_id!r} handled {handled_count} "
                            "times; expected exactly once"
                        )
                    if not account.sources:
                        issues.append(f"event {account.event_id!r} has no source route")
                if (
                    account.kind == EventKind.RECEIPT.value
                    and not account.correlation_id
                ):
                    issues.append(f"receipt {account.event_id!r} lacks correlation_id")
                event_reports.append(
                    {
                        "event_id": account.event_id,
                        "kind": account.kind,
                        "status": account.status,
                        "policy_version": account.policy_version,
                        "sources": account.source_bridge_ids(),
                        "handled_count": handled_count,
                        "completion_receipts": len(account.completion_receipts),
                        "ordinary_acks": len(account.ordinary_acknowledgements()),
                        "one_shot_acks": len(account.one_shot_acknowledgements()),
                    }
                )

        return {"ok": not issues, "issues": issues, "events": event_reports}

    def assert_verified(self) -> dict[str, Any]:
        """Run :meth:`verify` and raise :class:`EventBridgeError` on issues."""
        report = self.verify()
        if not report["ok"]:
            raise EventBridgeError(
                "event bridge verification failed: " + "; ".join(report["issues"])
            )
        return report

    def close(self) -> None:
        """Shut down the optional shared dispatch pool."""
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None


EventBridgeSystem = EventBridge
BridgeSystem = EventBridge
VerifiableEventBridge = EventBridge
EventBridgeRegistry = EventBridge


class Collector(EventBridge):
    """The collection program: a bridge system with batch collection shortcuts."""

    def collect(self, item: Any = None, **kwargs: Any) -> list[DeliveryResult]:
        """Collect and route one incoming item."""
        return self.publish(item, **kwargs)

    def collect_batch(self, items: Iterable[Any], **kwargs: Any) -> BatchReport:
        """Collect a long batch with staging isolation."""
        return self.ingest_batch(items, **kwargs)


CollectionProgram = Collector
CollectorProgram = Collector


def create_event_bridge(**kwargs: Any) -> EventBridge:
    """Construct an :class:`EventBridge` with the given configuration."""
    return EventBridge(**kwargs)


build_event_bridge = create_event_bridge


Router = EventBridge
EventRouter = EventBridge
BridgeHub = EventBridge
BridgeManager = EventBridge
EventBus = EventBridge
BridgeFacade = EventBridge
Packet = Event
IncomingMessage = Event
Policy = RegistrationPolicy
AuditTrail = EventLedger
LedgerBook = EventLedger
CounterCabinet = Cabinet


__all__ = [
    "AckRecord",
    "Acknowledgement",
    "Approval",
    "BatchItemResult",
    "BatchItemOutcome",
    "BatchReport",
    "BatchResult",
    "BatchOutcome",
    "Bridge",
    "BridgeError",
    "BridgePath",
    "BridgePermissionDenied",
    "BridgeRoute",
    "BridgeSystem",
    "Cabinet",
    "CabinetAccount",
    "Collector",
    "CollectionProgram",
    "CompletionAck",
    "CompletionReceipt",
    "CorrelationReceipt",
    "DeliveryOutcome",
    "DeliveryReceipt",
    "DeliveryResult",
    "DeliveryStatus",
    "DispatchGate",
    "Event",
    "EventAccount",
    "EventAccountBook",
    "EventBridge",
    "EventBridgeError",
    "EventBridgeException",
    "EventBridgeSystem",
    "EventKind",
    "EventLedger",
    "EventPermissionDenied",
    "EventRecord",
    "Gate",
    "GateTimeout",
    "IdentifiedEvent",
    "Ledger",
    "LedgerEntry",
    "Message",
    "PermissionSet",
    "Permissions",
    "Path",
    "Receipt",
    "ReceivePermission",
    "ReceivePermissionDenied",
    "ReceivePermissions",
    "Registration",
    "RegistrationApproval",
    "RegistrationChange",
    "RegistrationPolicy",
    "RegistrationRegistry",
    "RegistrationRestrictionError",
    "RegistrationUpdate",
    "Route",
    "RouteReceipt",
    "RouteSource",
    "StagingArea",
    "StagingError",
    "StagingOutcome",
    "Stager",
    "StageBuffer",
    "TrackedEvent",
    "Counter",
    "create_event_bridge",
    "coerce_event",
    "normalize_kind",
    "normalize_permissions",
    "Router",
    "EventRouter",
    "BridgeHub",
    "BridgeManager",
    "EventBus",
    "BridgeFacade",
    "Packet",
    "IncomingMessage",
    "Policy",
    "AuditTrail",
    "LedgerBook",
    "CounterCabinet",
]
