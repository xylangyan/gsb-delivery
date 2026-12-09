"""Core domain records and state enumerations for Cangpan."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from .paths import DOTTED, LIST, PathRef, parse_path


class ObjectState(str, Enum):
    ACTIVE = "active"
    DELETED = "deleted"


class MoveState(str, Enum):
    """Cross-table move lifecycle.

    The three public states required by the status query are
    :attr:`RETURNED` (退回), :attr:`IN_TRANSIT` (在途) and
    :attr:`FORMAL` (正式).
    """

    RETURNED = "returned"
    IN_TRANSIT = "in_transit"
    FORMAL = "formal"
    PENDING = "pending"


class ReferenceState(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"
    INVALID = "invalid"


class SignDecision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"
    RETURNED = "returned"


class SignRole(str, Enum):
    SOURCE = "source"
    TARGET = "target"


ROLE_ALIASES: Dict[str, str] = {
    "source": SignRole.SOURCE.value,
    "src": SignRole.SOURCE.value,
    "from": SignRole.SOURCE.value,
    "源": SignRole.SOURCE.value,
    "源表": SignRole.SOURCE.value,
    "来源表": SignRole.SOURCE.value,
    "target": SignRole.TARGET.value,
    "dst": SignRole.TARGET.value,
    "to": SignRole.TARGET.value,
    "目标": SignRole.TARGET.value,
    "目标表": SignRole.TARGET.value,
    "目的表": SignRole.TARGET.value,
}


DECISION_ALIASES: Dict[str, str] = {
    "approve": SignDecision.APPROVED.value,
    "approved": SignDecision.APPROVED.value,
    "confirm": SignDecision.APPROVED.value,
    "confirmed": SignDecision.APPROVED.value,
    "ok": SignDecision.APPROVED.value,
    "yes": SignDecision.APPROVED.value,
    "签": SignDecision.APPROVED.value,
    "同意": SignDecision.APPROVED.value,
    "通过": SignDecision.APPROVED.value,
    "reject": SignDecision.REJECTED.value,
    "rejected": SignDecision.REJECTED.value,
    "deny": SignDecision.REJECTED.value,
    "denied": SignDecision.REJECTED.value,
    "return": SignDecision.RETURNED.value,
    "returned": SignDecision.RETURNED.value,
    "退回": SignDecision.RETURNED.value,
    "驳回": SignDecision.RETURNED.value,
    "拒绝": SignDecision.REJECTED.value,
}


def normalize_role(role: Any) -> str:
    if isinstance(role, SignRole):
        return role.value
    text = str(role).strip().lower()
    if text in ROLE_ALIASES:
        return ROLE_ALIASES[text]
    if text in (SignRole.SOURCE.value, SignRole.TARGET.value):
        return text
    raise ValueError(f"unknown signing role: {role!r}")


def normalize_decision(decision: Any) -> str:
    if isinstance(decision, SignDecision):
        return decision.value
    text = str(decision).strip().lower()
    if text in DECISION_ALIASES:
        return DECISION_ALIASES[text]
    if text in (SignDecision.APPROVED.value, SignDecision.REJECTED.value, SignDecision.RETURNED.value):
        return text
    raise ValueError(f"unknown signature decision: {decision!r}")


@dataclass
class Location:
    """A positional location inside a table document."""

    table: str
    segments: Tuple[Any, ...] = ()
    style: str = LIST

    @classmethod
    def create(cls, table: str, path: Any = None) -> "Location":
        if path is None:
            return cls(table=table, segments=(), style=LIST)
        ref = parse_path(path)
        return cls(table=table, segments=tuple(ref.segments), style=ref.style)

    def path_ref(self) -> PathRef:
        return PathRef(segments=tuple(self.segments), style=self.style)

    @property
    def path(self) -> List[Any]:
        return list(self.segments)

    @property
    def source_key(self) -> Tuple[str, Tuple[Any, ...]]:
        return (self.style, tuple(self.segments))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "table": self.table,
            "path": list(self.segments),
            "style": self.style,
            "text": self.path_ref().text,
        }


@dataclass
class ObjectRecord:
    """Stable object identity.  Identity survives positional moves."""

    object_id: str
    name: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    state: str = ObjectState.ACTIVE.value
    location: Optional[Location] = None
    batch_no: Optional[str] = None
    created_version: int = 0
    deleted_version: Optional[int] = None
    history: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def is_active(self) -> bool:
        return self.state == ObjectState.ACTIVE.value

    @property
    def current_location(self) -> Optional[Location]:
        return self.location

    def display_document(self) -> Dict[str, Any]:
        """Plain mapping placed into table documents for positional reads."""
        document = dict(self.payload or {})
        document.setdefault("id", self.object_id)
        document.setdefault("object_id", self.object_id)
        if self.name and "name" not in document:
            document["name"] = self.name
        return document

    def to_dict(self) -> Dict[str, Any]:
        return {
            "object_id": self.object_id,
            "id": self.object_id,
            "name": self.name,
            "payload": dict(self.payload or {}),
            "state": self.state,
            "location": self.location.to_dict() if self.location else None,
            "batch_no": self.batch_no,
            "created_version": self.created_version,
            "deleted_version": self.deleted_version,
            "history": list(self.history),
        }


@dataclass
class Signature:
    """One table's confirmation for a batch move."""

    role: str
    table: str
    batch_no: str
    decision: str = SignDecision.APPROVED.value
    signer: Optional[str] = None
    version: int = 0
    timestamp: float = field(default_factory=time.time)
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "table": self.table,
            "batch_no": self.batch_no,
            "decision": self.decision,
            "signer": self.signer,
            "version": self.version,
            "timestamp": self.timestamp,
            "note": self.note,
        }


@dataclass
class MoveOrder:
    """A cross-table move tied to one batch number and dual signatures."""

    batch_no: str
    object_id: str
    source_table: str
    target_table: str
    status: str = MoveState.IN_TRANSIT.value
    source_path: Optional[List[Any]] = None
    target_path: Optional[List[Any]] = None
    signatures: List[Signature] = field(default_factory=list)
    created_version: int = 0
    committed_version: Optional[int] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    rejection: Optional[Dict[str, Any]] = None
    id: Optional[str] = None

    def signature_for(self, role: str) -> Optional[Signature]:
        normalized = normalize_role(role)
        for signature in self.signatures:
            if signature.role == normalized:
                return signature
        return None

    def approval_for(self, role: str) -> Optional[Signature]:
        signature = self.signature_for(role)
        if signature is not None and signature.decision == SignDecision.APPROVED.value:
            return signature
        return None

    @property
    def signed_roles(self) -> List[str]:
        return [signature.role for signature in self.signatures]

    @property
    def is_dual_signed(self) -> bool:
        return (
            self.approval_for(SignRole.SOURCE.value) is not None
            and self.approval_for(SignRole.TARGET.value) is not None
        )

    @property
    def signature_count(self) -> int:
        return len(self.signatures)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id or self.batch_no,
            "batch_no": self.batch_no,
            "object_id": self.object_id,
            "source_table": self.source_table,
            "target_table": self.target_table,
            "status": self.status,
            "state": self.status,
            "source_path": list(self.source_path) if self.source_path is not None else None,
            "target_path": list(self.target_path) if self.target_path is not None else None,
            "signatures": [signature.to_dict() for signature in self.signatures],
            "signed_roles": self.signed_roles,
            "signature_count": self.signature_count,
            "dual_signed": self.is_dual_signed,
            "created_version": self.created_version,
            "committed_version": self.committed_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "rejection": self.rejection,
        }


@dataclass
class PublicReference:
    """A public citation bound to a stable object identity at publication."""

    reference_id: str
    page: str
    object_id: str
    status: str = ReferenceState.ACTIVE.value
    publisher: Optional[str] = None
    note: str = ""
    created_version: int = 0
    created_at: float = field(default_factory=time.time)
    resolved_object_id: Optional[str] = None
    invalidated_at: Optional[float] = None
    revoked_at: Optional[float] = None
    reason: Optional[str] = None

    @property
    def is_live(self) -> bool:
        return self.status == ReferenceState.ACTIVE.value

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reference_id": self.reference_id,
            "id": self.reference_id,
            "page": self.page,
            "object_id": self.object_id,
            "status": self.status,
            "state": self.status,
            "publisher": self.publisher,
            "note": self.note,
            "created_version": self.created_version,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
            "invalidated_at": self.invalidated_at,
            "reason": self.reason,
            "live": self.is_live,
        }


@dataclass
class SourceRecord:
    """One verified query in the signed source register."""

    seq: int
    style: str
    segments: Tuple[Any, ...]
    text: str
    version: int
    table: Optional[str] = None
    object_id: Optional[str] = None
    value: Any = None
    location: Optional[Dict[str, Any]] = None
    timestamp: float = field(default_factory=time.time)
    verified: bool = False
    verifier: Optional[str] = None
    label: Optional[str] = None

    @property
    def source_key(self) -> Tuple[str, Tuple[Any, ...]]:
        return (self.style, tuple(self.segments))

    def to_dict(self, include_value: bool = False) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "seq": self.seq,
            "style": self.style,
            "segments": list(self.segments),
            "text": self.text,
            "source_key": [self.style, list(self.segments)],
            "table": self.table,
            "object_id": self.object_id,
            "version": self.version,
            "timestamp": self.timestamp,
            "verified": self.verified,
            "verifier": self.verifier,
            "label": self.label,
            "location": self.location,
        }
        if include_value:
            result["value"] = self.value
        return result


@dataclass
class ProvenanceEvent:
    """An entry in the official lineage/provenance ledger."""

    seq: int
    version: int
    event_type: str
    object_id: str
    timestamp: float = field(default_factory=time.time)
    batch_no: Optional[str] = None
    from_location: Optional[Dict[str, Any]] = None
    to_location: Optional[Dict[str, Any]] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "version": self.version,
            "event_type": self.event_type,
            "object_id": self.object_id,
            "timestamp": self.timestamp,
            "batch_no": self.batch_no,
            "from_location": self.from_location,
            "to_location": self.to_location,
            "detail": dict(self.detail),
        }


@dataclass
class ReportEntry:
    """A single captured report line bound to a catalog version."""

    entry_id: str
    label: str
    path: Any
    style: str
    segments: List[Any]
    table: Optional[str]
    version: int
    value: Any = None
    object_id: Optional[str] = None
    source_key: Optional[List[Any]] = None
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "label": self.label,
            "path": self.path,
            "style": self.style,
            "segments": list(self.segments),
            "table": self.table,
            "version": self.version,
            "value": self.value,
            "object_id": self.object_id,
            "source_key": self.source_key,
            "note": self.note,
        }


@dataclass
class Report:
    """A report frozen against the catalog version current at creation."""

    report_id: str
    title: str
    version: int
    entries: List[ReportEntry] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "report_id": self.report_id,
            "id": self.report_id,
            "title": self.title,
            "version": self.version,
            "catalog_version": self.version,
            "created_at": self.created_at,
            "entries": [entry.to_dict() for entry in self.entries],
            "metadata": dict(self.metadata),
        }


Clock = Callable[[], float]
