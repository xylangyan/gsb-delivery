"""Identity-safe archival for process sampling rows.

A process-table row is assembled from several psutil samples.  A PID is only
a slot number: the process that owned it when the first fields were read may
exit halfway through the batch and the same PID may already belong to a
different process when the last fields are read.  This module implements the
archival rules required to keep such evidence honest:

* Process identity is ``(pid, created)`` (the same corroboration psutil uses
  in ``Process._cmp_idents``).  PID-only observations are provisional and are
  never merged with a confirmed identity that happens to share the PID.
* Sampling windows carry confirmation seals (``Seal``) over a canonical
  digest of their roster.  A CPU growth interval is certified only when both
  endpoint samples belong to sealed windows and to the same confirmed
  identity.  Unsigned endpoints stay ``unprovable``.
* Field outcomes are kept in distinct categories: genuine values (including
  a real zero), ``access_denied``, field errors/anomalies, missing evidence
  and process exit.  A permission failure is never converted into a zero.
* Parent/child relations are time-bounded edges resolved against confirmed
  parent identities, so parent exit, PID reuse and reparenting produce
  separate edges instead of one inherited ``ppid``.
* The archive is an append-only evidence log with immutable published
  versions.  Evidence arriving after a version cut (late evidence, or
  evidence targeting an already sealed window) is staged and only enters the
  next published version; previous versions remain reproducible.
* The durable archive grows with the batch.  The hot pending-match index only
  retains unresolved fragments and identities that still have unsealed
  windows, so its resident size tracks the number of unsealed active
  identities rather than the total batch length.

The core is standard-library only.  :func:`sample_from_process` and
:class:`PsutilWindowSampler` adapt duck-typed ``psutil.Process`` objects (the
real ``psutil.Process`` works directly), reading every field independently so
a mid-read exit or ``AccessDenied`` is captured as evidence instead of
aborting the row.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, Union

__all__ = [
    # errors
    "SamplingArchiveError",
    "SealedWindowError",
    "SealVerificationError",
    "UnknownWindowError",
    "AmbiguousIdentityError",
    "UnknownIdentityError",
    # enums
    "FieldCategory",
    "Lifecycle",
    "GrowthVerdict",
    "EdgeVerdict",
    "MatchState",
    # identity
    "Identity",
    "identity_compare",
    # evidence
    "FieldEvidence",
    "Sample",
    "ExitRecord",
    "StoredRecord",
    # manifest / seals
    "Seal",
    "SamplingWindow",
    "SamplingManifest",
    "Manifest",
    "Window",
    "SealRecord",
    # stores
    "EvidenceStore",
    "InMemoryEvidenceStore",
    "JsonlEvidenceStore",
    # matching
    "ActiveIdentity",
    "PendingMatcher",
    "PendingStats",
    "PendingMatchView",
    # derived results
    "ArchivedField",
    "CpuGrowth",
    "CpuDelta",
    "ParentEdge",
    "ExitNotice",
    "ProcessRow",
    "ArchiveRow",
    "ProvisionalRow",
    "ArchiveReport",
    "Report",
    "ArchiveVersion",
    "Version",
    "ReportStats",
    # archive
    "ProcessArchive",
    "SamplingArchive",
    "Archive",
    "ProcessLedger",
    "archive_samples",
    "assemble_report",
    "compute_cpu_growth",
    "canonical_json",
    # psutil adapter
    "sample_from_process",
    "collect_window_samples",
    "PsutilWindowSampler",
    "PsutilSampler",
    # aliases
    "ProcessIdentity",
    "SampleRecord",
    "Observation",
    "FieldRead",
    "ArchivedProcessRow",
    "CpuIncrease",
    "ParentLink",
    "SamplingLedger",
]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SamplingArchiveError(Exception):
    """Base class for sampling archive errors."""


class SealedWindowError(SamplingArchiveError):
    """An attempt to mutate a window that already carries a seal."""


class SealVerificationError(SamplingArchiveError):
    """A window seal does not match the current window contents."""


class UnknownWindowError(SamplingArchiveError):
    """A referenced sampling window is not registered in the manifest."""


class AmbiguousIdentityError(SamplingArchiveError):
    """A PID maps to more than one confirmed process identity."""


class UnknownIdentityError(SamplingArchiveError):
    """No archived row exists for the requested identity."""


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class FieldCategory(str, Enum):
    """Disposition of a single field reading."""

    NORMAL = "normal"
    NORMAL_ZERO = "normal_zero"
    ACCESS_DENIED = "access_denied"
    FIELD_ERROR = "field_error"
    MISSING = "missing"
    EXITED = "exited"


class Lifecycle(str, Enum):
    """Observed process lifecycle state."""

    ACTIVE = "active"
    RUNNING = "running"
    SLEEPING = "sleeping"
    ZOMBIE = "zombie"
    EXITED = "exited"
    UNKNOWN = "unknown"


class GrowthVerdict(str, Enum):
    """Certification status of a CPU growth interval."""

    CONFIRMED = "confirmed"
    NORMAL_ZERO = "normal_zero"
    UNPROVABLE = "unprovable"
    MISSING_EVIDENCE = "missing_evidence"
    ACCESS_DENIED = "access_denied"
    ANOMALY = "anomaly"
    AMBIGUOUS_IDENTITY = "ambiguous_identity"


class EdgeVerdict(str, Enum):
    """Certification status of a parent/child edge."""

    CONFIRMED = "confirmed"
    PID_ONLY = "pid_only"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"


class MatchState(str, Enum):
    """Result of matching one evidence item to an identity."""

    CONFIRMED = "confirmed"
    PROVISIONAL = "provisional"
    REUSED = "reused"
    LATE = "late"


PSUTIL_STATUS_LIFECYCLE = {
    "running": Lifecycle.RUNNING,
    "sleeping": Lifecycle.SLEEPING,
    "disk-sleep": Lifecycle.SLEEPING,
    "idle": Lifecycle.ACTIVE,
    "stopped": Lifecycle.ACTIVE,
    "tracing-stop": Lifecycle.ACTIVE,
    "wake-kill": Lifecycle.ACTIVE,
    "zombie": Lifecycle.ZOMBIE,
    "dead": Lifecycle.EXITED,
}

_ACCESS_DENIED_TYPES = {"AccessDenied", "PermissionError", "EPERM", "EACCES"}
_EXIT_ERROR_TYPES = {"NoSuchProcess", "ZombieProcess", "ProcessLookupError", "ESRCH"}

CPU_FIELD_NAMES = ("cpu_user", "cpu_system", "cpu_total")
MEMORY_FIELD_NAMES = ("memory_rss", "memory_vms")
FIELD_NAMES = CPU_FIELD_NAMES + MEMORY_FIELD_NAMES + ("status",)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def canonical_json(obj: Any) -> bytes:
    """Deterministic JSON encoding used by seal digests and persistence."""

    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    ).encode("utf-8")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, Path):
        return str(obj)
    raise TypeError(f"object of type {type(obj).__name__!r} is not JSON serializable")


def _sha256_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """A process identity corroborated by ``(pid, creation time)``.

    ``created`` is the process creation timestamp (or psutil's monotonic
    start time on platforms where it is available).  ``None`` / ``0`` means
    the corroborator could not be obtained and the identity is provisional.
    """

    pid: int
    created: float | None = None

    @property
    def key(self) -> tuple[int, float | None]:
        return (self.pid, self.created)

    @property
    def confirmed(self) -> bool:
        return self.created is not None and self.created != 0

    def label(self) -> str:
        if self.confirmed:
            return f"{self.pid}@{self.created!r}"
        return f"pid:{self.pid}?"

    def to_dict(self) -> dict[str, Any]:
        return {"pid": self.pid, "created": self.created}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Identity":
        return cls(pid=int(data["pid"]), created=data.get("created"))


ProcessIdentity = Identity


def identity_compare(first: Identity | tuple[int, float | None],
                     second: Identity | tuple[int, float | None]) -> str:
    """Compare two identities.

    Returns ``"same"``, ``"different"`` or ``"unknown"``.  ``"unknown"``
    means the PID matches but a creation-time corroborator is missing on
    either side; that is not proof of a different process and must not be
    used to stitch a continuous result.  This mirrors
    ``psutil.Process._cmp_idents``.
    """

    pid1, created1 = first.key if isinstance(first, Identity) else first
    pid2, created2 = second.key if isinstance(second, Identity) else second
    if pid1 != pid2:
        return "different"
    if not created1 or not created2:
        return "unknown"
    return "same" if created1 == created2 else "different"


# ---------------------------------------------------------------------------
# Field and sample evidence
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldEvidence:
    """One field reading with its own success/error provenance.

    A successfully read numeric value of ``0`` is a genuine zero
    (``genuine_zero`` is true).  A failed read carries ``ok=False`` and an
    error type and must never be reinterpreted as zero.
    """

    value: Any = None
    ok: bool = True
    error_type: str | None = None
    message: str | None = None

    @staticmethod
    def observed(value: Any) -> "FieldEvidence":
        return FieldEvidence(value=value, ok=True)

    @staticmethod
    def denied(message: str | None = None,
               error_type: str = "AccessDenied") -> "FieldEvidence":
        return FieldEvidence(
            value=None, ok=False, error_type=error_type, message=message
        )

    @staticmethod
    def failed(error_type: str, message: str | None = None) -> "FieldEvidence":
        return FieldEvidence(value=None, ok=False, error_type=error_type,
                             message=message)

    @property
    def genuine_zero(self) -> bool:
        return (
            self.ok
            and isinstance(self.value, (int, float))
            and not isinstance(self.value, bool)
            and self.value == 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "ok": self.ok,
            "error_type": self.error_type,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FieldEvidence":
        return cls(
            value=data.get("value"),
            ok=bool(data.get("ok", True)),
            error_type=data.get("error_type"),
            message=data.get("message"),
        )


FieldRead = FieldEvidence


def categorize_field(evidence: FieldEvidence | None) -> FieldCategory:
    """Map a raw field reading to the report's separated category."""

    if evidence is None:
        return FieldCategory.MISSING
    if evidence.ok:
        if evidence.genuine_zero:
            return FieldCategory.NORMAL_ZERO
        return FieldCategory.NORMAL
    if evidence.error_type in _ACCESS_DENIED_TYPES:
        return FieldCategory.ACCESS_DENIED
    if evidence.error_type in _EXIT_ERROR_TYPES:
        return FieldCategory.EXITED
    return FieldCategory.FIELD_ERROR


@dataclass(frozen=True)
class Sample:
    """A single psutil-style sampling observation of one PID at ``ts``."""

    window_id: str
    ts: float
    pid: int
    evidence_id: str | None = None
    created: float | None = None
    ppid: int | None = None
    ppid_created: float | None = None
    cpu_user: FieldEvidence | None = None
    cpu_system: FieldEvidence | None = None
    cpu_total: FieldEvidence | None = None
    memory_rss: FieldEvidence | None = None
    memory_vms: FieldEvidence | None = None
    status: FieldEvidence | None = None
    identity_error: str | None = None
    gone: bool = False
    gone_reason: str | None = None
    source: str = "psutil"

    def field(self, name: str) -> FieldEvidence | None:
        return getattr(self, name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "sample",
            "window_id": self.window_id,
            "ts": self.ts,
            "pid": self.pid,
            "evidence_id": self.evidence_id,
            "created": self.created,
            "ppid": self.ppid,
            "ppid_created": self.ppid_created,
            "cpu_user": self.cpu_user.to_dict() if self.cpu_user else None,
            "cpu_system": self.cpu_system.to_dict() if self.cpu_system else None,
            "cpu_total": self.cpu_total.to_dict() if self.cpu_total else None,
            "memory_rss": self.memory_rss.to_dict() if self.memory_rss else None,
            "memory_vms": self.memory_vms.to_dict() if self.memory_vms else None,
            "status": self.status.to_dict() if self.status else None,
            "identity_error": self.identity_error,
            "gone": self.gone,
            "gone_reason": self.gone_reason,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Sample":
        def field(name: str) -> FieldEvidence | None:
            raw = data.get(name)
            return FieldEvidence.from_dict(raw) if raw else None

        return cls(
            window_id=data["window_id"],
            ts=float(data["ts"]),
            pid=int(data["pid"]),
            evidence_id=data.get("evidence_id"),
            created=data.get("created"),
            ppid=data.get("ppid"),
            ppid_created=data.get("ppid_created"),
            cpu_user=field("cpu_user"),
            cpu_system=field("cpu_system"),
            cpu_total=field("cpu_total"),
            memory_rss=field("memory_rss"),
            memory_vms=field("memory_vms"),
            status=field("status"),
            identity_error=data.get("identity_error"),
            gone=bool(data.get("gone", False)),
            gone_reason=data.get("gone_reason"),
            source=data.get("source", "psutil"),
        )


SampleRecord = Sample
Observation = Sample


@dataclass(frozen=True)
class ExitRecord:
    """Evidence that a PID slot was observed gone (process exited)."""

    window_id: str
    ts: float
    pid: int
    evidence_id: str | None = None
    created: float | None = None
    reason: str = "process_gone"
    error_type: str | None = None
    source: str = "psutil"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "exit",
            "window_id": self.window_id,
            "ts": self.ts,
            "pid": self.pid,
            "evidence_id": self.evidence_id,
            "created": self.created,
            "reason": self.reason,
            "error_type": self.error_type,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExitRecord":
        return cls(
            window_id=data["window_id"],
            ts=float(data["ts"]),
            pid=int(data["pid"]),
            evidence_id=data.get("evidence_id"),
            created=data.get("created"),
            reason=data.get("reason", "process_gone"),
            error_type=data.get("error_type"),
            source=data.get("source", "psutil"),
        )


Evidence = Union[Sample, ExitRecord]


@dataclass
class StoredRecord:
    """One append-only archive log entry."""

    seq: int
    evidence_id: str
    arrival_ts: float
    kind: str
    late: bool
    evidence: Evidence

    def to_log_dict(self) -> dict[str, Any]:
        payload = self.evidence.to_dict()
        return {
            "seq": self.seq,
            "evidence_id": self.evidence_id,
            "arrival_ts": self.arrival_ts,
            "kind": self.kind,
            "late": self.late,
            "payload": payload,
        }

    @classmethod
    def from_log_dict(cls, data: dict[str, Any]) -> "StoredRecord":
        payload = data["payload"]
        kind = data.get("kind") or payload.get("kind") or "sample"
        if kind == "exit":
            evidence = ExitRecord.from_dict(payload)
        else:
            evidence = Sample.from_dict(payload)
        return cls(
            seq=int(data["seq"]),
            evidence_id=data["evidence_id"],
            arrival_ts=float(data["arrival_ts"]),
            kind=kind,
            late=bool(data.get("late", False)),
            evidence=evidence,
        )


# ---------------------------------------------------------------------------
# Seals, windows and the sampling manifest
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Seal:
    """A confirmation seal for one sampling window.

    The digest binds the seal to the exact canonical contents of the window
    at sealing time (samples and exit records).  Sealed windows are
    immutable and can be queried and verified directly.
    """

    seal_id: str
    window_id: str
    issued_at: float
    digest: str
    sample_count: int
    exit_count: int = 0
    algorithm: str = "sha256"
    issuer: str = "sampling-archive"
    note: str | None = None

    def verify_digest(self, payload: bytes) -> bool:
        return self.algorithm == "sha256" and _sha256_digest(payload) == self.digest

    def to_dict(self) -> dict[str, Any]:
        return {
            "seal_id": self.seal_id,
            "window_id": self.window_id,
            "issued_at": self.issued_at,
            "digest": self.digest,
            "sample_count": self.sample_count,
            "exit_count": self.exit_count,
            "algorithm": self.algorithm,
            "issuer": self.issuer,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Seal":
        return cls(
            seal_id=data["seal_id"],
            window_id=data["window_id"],
            issued_at=float(data["issued_at"]),
            digest=data["digest"],
            sample_count=int(data.get("sample_count", 0)),
            exit_count=int(data.get("exit_count", 0)),
            algorithm=data.get("algorithm", "sha256"),
            issuer=data.get("issuer", "sampling-archive"),
            note=data.get("note"),
        )


SealRecord = Seal


class SamplingWindow:
    """A sampling window: an ordered roster of samples plus optional seal."""

    def __init__(
        self,
        window_id: str,
        *,
        start: float | None = None,
        end: float | None = None,
        samples: Iterable[Sample] = (),
        exits: Iterable[ExitRecord] = (),
    ) -> None:
        self.id = window_id
        self.start = start
        self.end = end
        self._samples: list[Sample] = list(samples)
        self._exits: list[ExitRecord] = list(exits)
        self._seal: Seal | None = None

    @property
    def seal(self) -> Seal | None:
        """The confirmation seal attached to this window, if sealed."""

        return self._seal

    def add(self, sample: Sample) -> None:
        if self._seal is not None:
            raise SealedWindowError(
                f"window {self.id!r} is sealed; late evidence must go to the "
                "next archive version"
            )
        self._samples.append(sample)

    def add_exit(self, exit_record: ExitRecord) -> None:
        if self._seal is not None:
            raise SealedWindowError(
                f"window {self.id!r} is sealed; late exit evidence must go to "
                "the next archive version"
            )
        self._exits.append(exit_record)

    @property
    def samples(self) -> tuple[Sample, ...]:
        return tuple(self._samples)

    @property
    def exits(self) -> tuple[ExitRecord, ...]:
        return tuple(self._exits)

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    @property
    def exit_count(self) -> int:
        return len(self._exits)

    @property
    def is_sealed(self) -> bool:
        return self.seal is not None

    def canonical_payload(self) -> bytes:
        return canonical_json(
            {
                "window_id": self.id,
                "start": self.start,
                "end": self.end,
                "samples": [sample.to_dict() for sample in self._samples],
                "exits": [exit_record.to_dict() for exit_record in self._exits],
            }
        )

    def compute_digest(self) -> str:
        return _sha256_digest(self.canonical_payload())

    def apply_seal(
        self,
        *,
        seal_id: str | None = None,
        issued_at: float | None = None,
        issuer: str = "sampling-archive",
        note: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> Seal:
        if self._seal is not None:
            raise SealedWindowError(f"window {self.id!r} is already sealed")
        seal = Seal(
            seal_id=seal_id or f"seal-{uuid.uuid4().hex[:12]}",
            window_id=self.id,
            issued_at=clock() if issued_at is None else issued_at,
            digest=self.compute_digest(),
            sample_count=len(self._samples),
            exit_count=len(self._exits),
            issuer=issuer,
            note=note,
        )
        self._seal = seal
        return seal

    def verify(self) -> bool:
        if self._seal is None:
            return False
        return self._seal.verify_digest(self.canonical_payload())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start": self.start,
            "end": self.end,
            "samples": [sample.to_dict() for sample in self._samples],
            "exits": [exit_record.to_dict() for exit_record in self._exits],
            "seal": self._seal.to_dict() if self._seal else None,
        }


Window = SamplingWindow


class SamplingManifest:
    """The sampling roster (清册): all windows and their confirmation seals."""

    def __init__(self) -> None:
        self._windows: dict[str, SamplingWindow] = {}
        self._lock = threading.RLock()

    def register(
        self,
        window_id: str,
        *,
        start: float | None = None,
        end: float | None = None,
    ) -> SamplingWindow:
        with self._lock:
            window = self._windows.get(window_id)
            if window is None:
                window = SamplingWindow(window_id, start=start, end=end)
                self._windows[window_id] = window
            else:
                if start is not None and window.start is None:
                    window.start = start
                if end is not None and window.end is None:
                    window.end = end
            return window

    def add_window(self, window: SamplingWindow, *, replace: bool = False) -> None:
        with self._lock:
            if window.id in self._windows and not replace:
                raise SamplingArchiveError(f"window {window.id!r} already exists")
            self._windows[window.id] = window

    def get(self, window_id: str) -> SamplingWindow:
        with self._lock:
            try:
                return self._windows[window_id]
            except KeyError:
                raise UnknownWindowError(f"unknown sampling window {window_id!r}") from None

    def __contains__(self, window_id: object) -> bool:
        return window_id in self._windows

    def __len__(self) -> int:
        return len(self._windows)

    @property
    def window_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._windows)

    @property
    def windows(self) -> tuple[SamplingWindow, ...]:
        with self._lock:
            return tuple(self._windows.values())

    def sealed_window_ids(self) -> tuple[str, ...]:
        return tuple(w.id for w in self.windows if w.is_sealed)

    def unsealed_window_ids(self) -> tuple[str, ...]:
        return tuple(w.id for w in self.windows if not w.is_sealed)

    def seal_window(
        self,
        window_id: str,
        *,
        seal_id: str | None = None,
        issued_at: float | None = None,
        issuer: str = "sampling-archive",
        note: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> Seal:
        return self.get(window_id).apply_seal(
            seal_id=seal_id,
            issued_at=issued_at,
            issuer=issuer,
            note=note,
            clock=clock,
        )

    def verify_window(self, window_id: str) -> bool:
        return self.get(window_id).verify()

    def verify_all(self) -> dict[str, bool]:
        return {window.id: window.verify() for window in self.windows}

    def seal_coverage(self) -> dict[tuple[str, str], Seal]:
        """Map ``(window_id, evidence_id)`` to the seal covering a member."""

        coverage: dict[tuple[str, str], Seal] = {}
        for window in self.windows:
            seal = window.seal
            if seal is None:
                continue
            for sample in window.samples:
                if sample.evidence_id is not None:
                    coverage[(window.id, sample.evidence_id)] = seal
            for exit_record in window.exits:
                if exit_record.evidence_id is not None:
                    coverage[(window.id, exit_record.evidence_id)] = seal
        return coverage

    def to_dict(self) -> dict[str, Any]:
        return {"windows": [window.to_dict() for window in self.windows]}


Manifest = SamplingManifest


# ---------------------------------------------------------------------------
# Append-only evidence stores
# ---------------------------------------------------------------------------


class EvidenceStore(Protocol):
    def append(self, record: dict[str, Any]) -> None: ...

    def load(self) -> list[dict[str, Any]]: ...

    def __len__(self) -> int: ...


class InMemoryEvidenceStore:
    """In-memory append-only archive log."""

    def __init__(self) -> None:
        self._records: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def append(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._records.append(dict(record))

    def load(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(record) for record in self._records]

    def __len__(self) -> int:
        return len(self._records)


class JsonlEvidenceStore:
    """Append-only JSONL archive log backed by a file.

    The file is the long-batch archive: every ingestion appends one line and
    the file keeps growing for as long as the batch runs.
    """

    def __init__(self, path: str | os.PathLike[str], *, flush: bool = True) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._flush = flush
        self._lock = threading.RLock()
        self._count = 0
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as handle:
                self._count = sum(1 for line in handle if line.strip())

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                if self._flush:
                    handle.flush()
                    os.fsync(handle.fileno())
            self._count += 1

    def load(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        if not self.path.exists():
            return records
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    records.append(json.loads(line))
        return records

    def __len__(self) -> int:
        return self._count


# ---------------------------------------------------------------------------
# Pending matching (hot, bounded by unsealed active identities)
# ---------------------------------------------------------------------------


@dataclass
class ActiveIdentity:
    identity: Identity
    window_ids: set[str] = field(default_factory=set)
    evidence_ids: list[str] = field(default_factory=list)
    first_ts: float = float("inf")
    last_ts: float = float("-inf")

    def touch(self, window_id: str, evidence_id: str, ts: float) -> None:
        self.window_ids.add(window_id)
        self.evidence_ids.append(evidence_id)
        self.first_ts = min(self.first_ts, ts)
        self.last_ts = max(self.last_ts, ts)


@dataclass(frozen=True)
class PendingStats:
    active_identities: int
    active_window_refs: int
    unresolved_items: int
    pending_total: int


@dataclass(frozen=True)
class PendingMatchView:
    active_identities: tuple[Identity, ...]
    unresolved_pids: dict[int, tuple[str, ...]]
    stats: PendingStats


class PendingMatcher:
    """Hot matching state.

    Confirmed identities in windows that are still unsealed are tracked as
    active.  PID-only fragments are kept as unresolved because identity
    continuity cannot be certified.  Sealing a window releases its window
    references; identities with no remaining unsealed window leave the hot
    index (their evidence is already safe in the append-only archive).
    """

    def __init__(self) -> None:
        self._active: dict[tuple[int, float | None], ActiveIdentity] = {}
        self._unresolved: dict[int, list[str]] = {}
        self._lock = threading.RLock()

    def observe(self, sample: Sample, evidence_id: str) -> MatchState:
        with self._lock:
            if sample.created is None or sample.created == 0:
                self._unresolved.setdefault(sample.pid, []).append(evidence_id)
                return MatchState.PROVISIONAL
            key = (sample.pid, sample.created)
            active = self._active.get(key)
            if active is None:
                active = ActiveIdentity(identity=Identity(sample.pid, sample.created))
                self._active[key] = active
            active.touch(sample.window_id, evidence_id, sample.ts)
            return MatchState.CONFIRMED

    def seal_window(self, window_id: str) -> None:
        with self._lock:
            empty_keys: list[tuple[int, float | None]] = []
            for key, active in self._active.items():
                active.window_ids.discard(window_id)
                if not active.window_ids:
                    empty_keys.append(key)
            for key in empty_keys:
                del self._active[key]

    def drop_unresolved(self, pid: int, evidence_id: str) -> None:
        with self._lock:
            items = self._unresolved.get(pid)
            if items and evidence_id in items:
                items.remove(evidence_id)
            if items is not None and not items:
                del self._unresolved[pid]

    def stats(self) -> PendingStats:
        with self._lock:
            active_count = len(self._active)
            window_refs = sum(len(a.window_ids) for a in self._active.values())
            unresolved = sum(len(ids) for ids in self._unresolved.values())
            return PendingStats(
                active_identities=active_count,
                active_window_refs=window_refs,
                unresolved_items=unresolved,
                pending_total=active_count + unresolved,
            )

    def view(self) -> PendingMatchView:
        with self._lock:
            return PendingMatchView(
                active_identities=tuple(
                    sorted((a.identity for a in self._active.values()),
                           key=lambda ident: ident.key)
                ),
                unresolved_pids={
                    pid: tuple(ids) for pid, ids in self._unresolved.items()
                },
                stats=self.stats(),
            )


# ---------------------------------------------------------------------------
# Derived report objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchivedField:
    name: str
    value: Any
    category: FieldCategory
    evidence_id: str | None
    window_id: str | None
    sealed: bool
    error_type: str | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "category": self.category.value,
            "evidence_id": self.evidence_id,
            "window_id": self.window_id,
            "sealed": self.sealed,
            "error_type": self.error_type,
            "message": self.message,
        }


@dataclass(frozen=True)
class CpuGrowth:
    identity: Identity
    start_ts: float
    end_ts: float
    start_evidence_id: str | None
    end_evidence_id: str | None
    start_window_id: str | None
    end_window_id: str | None
    start_sealed: bool
    end_sealed: bool
    verdict: GrowthVerdict
    delta_user: float | None = None
    delta_system: float | None = None
    delta_total: float | None = None
    elapsed: float | None = None
    utilization: float | None = None
    reason: str | None = None

    @property
    def provable(self) -> bool:
        return self.verdict in (GrowthVerdict.CONFIRMED, GrowthVerdict.NORMAL_ZERO)

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "start_evidence_id": self.start_evidence_id,
            "end_evidence_id": self.end_evidence_id,
            "start_window_id": self.start_window_id,
            "end_window_id": self.end_window_id,
            "start_sealed": self.start_sealed,
            "end_sealed": self.end_sealed,
            "verdict": self.verdict.value,
            "delta_user": self.delta_user,
            "delta_system": self.delta_system,
            "delta_total": self.delta_total,
            "elapsed": self.elapsed,
            "utilization": self.utilization,
            "reason": self.reason,
            "provable": self.provable,
        }


CpuDelta = CpuGrowth
CpuIncrease = CpuGrowth


@dataclass(frozen=True)
class ParentEdge:
    child: Identity
    parent_pid: int
    parent: Identity | None
    verdict: EdgeVerdict
    valid_from: float
    valid_to: float
    evidence_ids: tuple[str, ...]
    window_ids: tuple[str, ...]
    sealed: bool
    reparented: bool = False
    parent_in_archive: bool = False
    reason: str | None = None

    def label(self) -> str:
        return f"{self.child.label()} -> {self.parent.label() if self.parent else f'pid:{self.parent_pid}?'}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "child": self.child.to_dict(),
            "parent_pid": self.parent_pid,
            "parent": self.parent.to_dict() if self.parent else None,
            "verdict": self.verdict.value,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "evidence_ids": list(self.evidence_ids),
            "window_ids": list(self.window_ids),
            "sealed": self.sealed,
            "reparented": self.reparented,
            "parent_in_archive": self.parent_in_archive,
            "reason": self.reason,
        }


ParentLink = ParentEdge


@dataclass(frozen=True)
class ExitNotice:
    exit_record: ExitRecord
    attributed_identity: Identity | None
    attribution: str
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit": self.exit_record.to_dict(),
            "attributed_identity": (
                self.attributed_identity.to_dict() if self.attributed_identity else None
            ),
            "attribution": self.attribution,
            "reason": self.reason,
        }


@dataclass
class ProcessRow:
    identity: Identity
    lifecycle: Lifecycle
    fields: dict[str, ArchivedField]
    cpu_growth: CpuGrowth | None
    sealed_cpu_growth: CpuGrowth | None
    cpu_segments: list[CpuGrowth]
    parent_edges: list[ParentEdge]
    exit_notice: ExitNotice | None
    window_ids: list[str]
    evidence_ids: list[str]
    sealed_window_ids: list[str]
    categories: list[str]
    notes: list[str] = field(default_factory=list)

    @property
    def pid(self) -> int:
        return self.identity.pid

    def field(self, name: str) -> ArchivedField | None:
        return self.fields.get(name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "confirmed",
            "pid": self.pid,
            "identity": self.identity.to_dict(),
            "identity_label": self.identity.label(),
            "lifecycle": self.lifecycle.value,
            "fields": {name: item.to_dict() for name, item in self.fields.items()},
            "cpu_growth": self.cpu_growth.to_dict() if self.cpu_growth else None,
            "sealed_cpu_growth": (
                self.sealed_cpu_growth.to_dict() if self.sealed_cpu_growth else None
            ),
            "cpu_segments": [item.to_dict() for item in self.cpu_segments],
            "parent_edges": [edge.to_dict() for edge in self.parent_edges],
            "exit_notice": self.exit_notice.to_dict() if self.exit_notice else None,
            "window_ids": list(self.window_ids),
            "evidence_ids": list(self.evidence_ids),
            "sealed_window_ids": list(self.sealed_window_ids),
            "categories": list(self.categories),
            "notes": list(self.notes),
        }


ArchiveRow = ProcessRow
ArchivedProcessRow = ProcessRow


@dataclass
class ProvisionalRow:
    """A PID group whose identity corroborator is missing."""

    pid: int
    lifecycle: Lifecycle
    fields: dict[str, ArchivedField]
    cpu_growth: CpuGrowth | None
    cpu_segments: list[CpuGrowth]
    parent_edges: list[ParentEdge]
    evidence_ids: list[str]
    window_ids: list[str]
    sealed_window_ids: list[str]
    categories: list[str]
    reason: str = "creation-time identity evidence is missing; PID continuity is unconfirmed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "provisional",
            "pid": self.pid,
            "lifecycle": self.lifecycle.value,
            "fields": {name: item.to_dict() for name, item in self.fields.items()},
            "cpu_growth": self.cpu_growth.to_dict() if self.cpu_growth else None,
            "cpu_segments": [item.to_dict() for item in self.cpu_segments],
            "parent_edges": [edge.to_dict() for edge in self.parent_edges],
            "evidence_ids": list(self.evidence_ids),
            "window_ids": list(self.window_ids),
            "sealed_window_ids": list(self.sealed_window_ids),
            "categories": list(self.categories),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReportStats:
    confirmed_identities: int
    provisional_pids: int
    total_samples: int
    total_exits: int
    sealed_windows: int
    unsealed_windows: int
    fields_by_category: dict[str, int]
    growth_by_verdict: dict[str, int]
    edges_by_verdict: dict[str, int]
    exit_notices: int
    late_records_excluded: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmed_identities": self.confirmed_identities,
            "provisional_pids": self.provisional_pids,
            "total_samples": self.total_samples,
            "total_exits": self.total_exits,
            "sealed_windows": self.sealed_windows,
            "unsealed_windows": self.unsealed_windows,
            "fields_by_category": dict(self.fields_by_category),
            "growth_by_verdict": dict(self.growth_by_verdict),
            "edges_by_verdict": dict(self.edges_by_verdict),
            "exit_notices": self.exit_notices,
            "late_records_excluded": self.late_records_excluded,
        }


@dataclass
class ArchiveReport:
    rows: list[ProcessRow]
    provisional_rows: list[ProvisionalRow]
    parent_edges: list[ParentEdge]
    cpu_segments: list[CpuGrowth]
    exit_notices: list[ExitNotice]
    stats: ReportStats
    generated_at: float
    include_late: bool = False

    def row_for(self, pid: int, created: float | None = None) -> ProcessRow:
        if created is not None:
            for row in self.rows:
                if row.pid == pid and row.identity.created == created:
                    return row
            raise UnknownIdentityError(
                f"no confirmed row for identity {pid}@{created}"
            )
        matches = [row for row in self.rows if row.pid == pid]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            labels = ", ".join(row.identity.label() for row in matches)
            raise AmbiguousIdentityError(
                f"PID {pid} maps to multiple confirmed identities: {labels}; "
                "pass created to select one"
            )
        provisional = [row for row in self.provisional_rows if row.pid == pid]
        if provisional:
            raise AmbiguousIdentityError(
                f"PID {pid} has only a provisional (creation-time missing) row"
            )
        raise UnknownIdentityError(f"no archived row for PID {pid}")

    def rows_for_pid(self, pid: int) -> list[ProcessRow]:
        return [row for row in self.rows if row.pid == pid]

    def to_table(self) -> list[dict[str, Any]]:
        """Flatten the report into process-table-like rows."""

        table: list[dict[str, Any]] = []
        for row in self.rows:
            item: dict[str, Any] = {
                "kind": "confirmed",
                "pid": row.pid,
                "created": row.identity.created,
                "identity": row.identity.label(),
                "lifecycle": row.lifecycle.value,
            }
            for name, archived in row.fields.items():
                item[name] = archived.value
                item[f"{name}__category"] = archived.category.value
                item[f"{name}__sealed"] = archived.sealed
            growth = row.cpu_growth
            item["cpu_growth_verdict"] = growth.verdict.value if growth else None
            item["cpu_delta_total"] = growth.delta_total if growth else None
            item["cpu_delta_user"] = growth.delta_user if growth else None
            item["cpu_delta_system"] = growth.delta_system if growth else None
            sealed_growth = row.sealed_cpu_growth
            item["sealed_cpu_growth_verdict"] = (
                sealed_growth.verdict.value if sealed_growth else None
            )
            item["sealed_cpu_delta_total"] = (
                sealed_growth.delta_total if sealed_growth else None
            )
            item["parent_edges"] = [edge.to_dict() for edge in row.parent_edges]
            item["categories"] = list(row.categories)
            item["evidence_ids"] = list(row.evidence_ids)
            table.append(item)
        for row in self.provisional_rows:
            item = {
                "kind": "provisional",
                "pid": row.pid,
                "created": None,
                "identity": f"pid:{row.pid}?",
                "lifecycle": row.lifecycle.value,
                "reason": row.reason,
            }
            for name, archived in row.fields.items():
                item[name] = archived.value
                item[f"{name}__category"] = archived.category.value
            item["categories"] = list(row.categories)
            table.append(item)
        return table

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "include_late": self.include_late,
            "stats": self.stats.to_dict(),
            "rows": [row.to_dict() for row in self.rows],
            "provisional_rows": [row.to_dict() for row in self.provisional_rows],
            "parent_edges": [edge.to_dict() for edge in self.parent_edges],
            "cpu_segments": [growth.to_dict() for growth in self.cpu_segments],
            "exit_notices": [notice.to_dict() for notice in self.exit_notices],
            "table": self.to_table(),
        }


Report = ArchiveReport


@dataclass(frozen=True)
class ArchiveVersion:
    number: int
    created_at: float
    report: ArchiveReport
    note: str | None = None
    seq_watermark: int = 0
    late_evidence_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "created_at": self.created_at,
            "note": self.note,
            "seq_watermark": self.seq_watermark,
            "late_evidence_ids": list(self.late_evidence_ids),
            "report": self.report.to_dict(),
        }


Version = ArchiveVersion


# ---------------------------------------------------------------------------
# CPU growth certification
# ---------------------------------------------------------------------------


def _numeric_delta(start: FieldEvidence | None, end: FieldEvidence | None):
    if start is None or end is None:
        return None, FieldCategory.MISSING, "CPU counter was not sampled at an endpoint"
    if not start.ok:
        return None, categorize_field(start), f"start endpoint read failed: {start.error_type}"
    if not end.ok:
        return None, categorize_field(end), f"end endpoint read failed: {end.error_type}"
    if not _is_number(start.value) or not _is_number(end.value):
        return None, FieldCategory.FIELD_ERROR, "CPU counter value is not numeric"
    return end.value - start.value, None, None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compute_cpu_growth(
    identity: Identity,
    start_record: StoredRecord,
    end_record: StoredRecord,
    coverage: dict[tuple[str, str], Seal] | None = None,
) -> CpuGrowth:
    """Compute the provable CPU growth between two stored samples.

    The interval is certified only when both endpoint samples are covered by
    seals.  Counter regressions and unreadable counters produce explicit
    verdicts instead of a fabricated continuous number.
    """

    coverage = coverage or {}
    start = start_record.evidence
    end = end_record.evidence
    if not isinstance(start, Sample) or not isinstance(end, Sample):
        raise SamplingArchiveError("CPU growth requires sample evidence")

    start_sealed = (start.window_id, start.evidence_id or "") in coverage
    end_sealed = (end.window_id, end.evidence_id or "") in coverage

    if not start_sealed or not end_sealed:
        missing = [
            name
            for name, sealed in (("start", start_sealed), ("end", end_sealed))
            if not sealed
        ]
        return CpuGrowth(
            identity=identity,
            start_ts=start.ts,
            end_ts=end.ts,
            start_evidence_id=start.evidence_id,
            end_evidence_id=end.evidence_id,
            start_window_id=start.window_id,
            end_window_id=end.window_id,
            start_sealed=start_sealed,
            end_sealed=end_sealed,
            verdict=GrowthVerdict.UNPROVABLE,
            reason=(
                "endpoint window(s) unsealed (" + ", ".join(missing)
                + "); unsigned endpoints cannot form a continuous result"
            ),
        )

    delta_user: float | None = None
    delta_system: float | None = None
    delta_total: float | None = None
    deltas: list[float] = []
    issues: list[tuple[FieldCategory, str]] = []

    if start.cpu_total is not None and end.cpu_total is not None:
        total_delta, issue_category, issue_detail = _numeric_delta(
            start.cpu_total, end.cpu_total
        )
        if total_delta is not None:
            delta_total = total_delta
            deltas.append(total_delta)
        if issue_category is not None:
            issues.append((issue_category, issue_detail or "cpu_total"))
    else:
        user_delta, user_issue, user_detail = _numeric_delta(
            start.cpu_user, end.cpu_user
        )
        system_delta, system_issue, system_detail = _numeric_delta(
            start.cpu_system, end.cpu_system
        )
        if user_delta is not None:
            delta_user = user_delta
            deltas.append(user_delta)
        if system_delta is not None:
            delta_system = system_delta
            deltas.append(system_delta)
        if user_delta is not None and system_delta is not None:
            delta_total = user_delta + system_delta
            deltas.append(delta_total)
        if user_issue is not None:
            issues.append((user_issue, user_detail or "cpu_user"))
        if system_issue is not None:
            issues.append((system_issue, system_detail or "cpu_system"))

    elapsed = end.ts - start.ts
    utilization = (
        delta_total / elapsed if delta_total is not None and elapsed > 0 else None
    )

    if any(category == FieldCategory.ACCESS_DENIED for category, _ in issues):
        verdict = GrowthVerdict.ACCESS_DENIED
        reason = "; ".join(detail for _, detail in issues)
    elif any(
        category in (FieldCategory.FIELD_ERROR, FieldCategory.EXITED)
        for category, _ in issues
    ):
        verdict = GrowthVerdict.ANOMALY
        reason = "; ".join(detail for _, detail in issues)
    elif any(category == FieldCategory.MISSING for category, _ in issues):
        verdict = GrowthVerdict.MISSING_EVIDENCE
        reason = "; ".join(detail for _, detail in issues)
    elif any(delta < 0 for delta in deltas):
        verdict = GrowthVerdict.ANOMALY
        reason = (
            "CPU counter regressed between same-identity samples; "
            "counter reset or mixed evidence suspected"
        )
    elif deltas and all(delta == 0 for delta in deltas):
        verdict = GrowthVerdict.NORMAL_ZERO
        reason = "CPU counters unchanged over the interval"
    else:
        verdict = GrowthVerdict.CONFIRMED
        reason = None

    return CpuGrowth(
        identity=identity,
        start_ts=start.ts,
        end_ts=end.ts,
        start_evidence_id=start.evidence_id,
        end_evidence_id=end.evidence_id,
        start_window_id=start.window_id,
        end_window_id=end.window_id,
        start_sealed=start_sealed,
        end_sealed=end_sealed,
        verdict=verdict,
        delta_user=delta_user,
        delta_system=delta_system,
        delta_total=delta_total,
        elapsed=elapsed,
        utilization=utilization,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def _latest_field(samples: list[StoredRecord], name: str) -> tuple[Sample, FieldEvidence] | None:
    for record in reversed(samples):
        sample = record.evidence
        if isinstance(sample, Sample):
            evidence = sample.field(name)
            if evidence is not None:
                return sample, evidence
    return None


def _resolve_parent(
    sample: Sample,
    pid_identities: dict[int, set[Identity]],
) -> tuple[Identity | None, EdgeVerdict, str | None]:
    ppid = sample.ppid
    if ppid is None:
        return None, EdgeVerdict.UNKNOWN, "no parent PID observed"
    if sample.ppid_created is not None and sample.ppid_created != 0:
        return (
            Identity(ppid, sample.ppid_created),
            EdgeVerdict.CONFIRMED,
            None,
        )
    candidates = pid_identities.get(ppid, set())
    if len(candidates) == 1:
        return next(iter(candidates)), EdgeVerdict.PID_ONLY, (
            "parent identity resolved from a single confirmed PID observation "
            "but the child sample did not carry the parent creation time"
        )
    if len(candidates) > 1:
        labels = ", ".join(identity.label() for identity in sorted(
            candidates, key=lambda item: item.key))
        return None, EdgeVerdict.AMBIGUOUS, (
            f"parent PID {ppid} was reused by {len(candidates)} confirmed "
            f"identities ({labels}); edge not attributed"
        )
    return None, EdgeVerdict.PID_ONLY, (
        f"parent PID {ppid} has no corroborating creation-time evidence"
    )


def _build_parent_edges(
    child: Identity,
    child_records: list[StoredRecord],
    pid_identities: dict[int, set[Identity]],
    coverage: dict[tuple[str, str], Seal],
    parent_archive_keys: set[tuple[int, float | None]],
) -> list[ParentEdge]:
    observations: list[dict[str, Any]] = []
    for record in child_records:
        sample = record.evidence
        if not isinstance(sample, Sample) or sample.ppid is None:
            continue
        parent, verdict, reason = _resolve_parent(sample, pid_identities)
        sealed = (sample.window_id, sample.evidence_id or "") in coverage
        observations.append(
            {
                "ts": sample.ts,
                "seq": record.seq,
                "ppid": sample.ppid,
                "parent": parent,
                "verdict": verdict,
                "reason": reason,
                "evidence_id": sample.evidence_id,
                "window_id": sample.window_id,
                "sealed": sealed,
            }
        )
    observations.sort(key=lambda item: (item["ts"], item["seq"]))

    groups: list[list[dict[str, Any]]] = []
    for obs in observations:
        if obs["parent"] is not None:
            group_key = ("identity", obs["parent"].key)
        elif obs["verdict"] == EdgeVerdict.AMBIGUOUS:
            group_key = ("ambiguous", obs["ppid"])
        else:
            group_key = ("pid", obs["ppid"])
        if groups and groups[-1][0]["_group_key"] == group_key:
            groups[-1].append(obs)
        else:
            groups.append([{**obs, "_group_key": group_key}])

    edges: list[ParentEdge] = []
    distinct_groups = len(groups)
    for group in groups:
        first = group[0]
        last = group[-1]
        parent = first["parent"]
        verdicts = {obs["verdict"] for obs in group}
        if EdgeVerdict.AMBIGUOUS in verdicts and parent is None:
            verdict = EdgeVerdict.AMBIGUOUS
        elif EdgeVerdict.CONFIRMED in verdicts and parent is not None:
            verdict = EdgeVerdict.CONFIRMED
        elif parent is not None:
            verdict = EdgeVerdict.PID_ONLY
        else:
            verdict = EdgeVerdict.PID_ONLY
        reasons = sorted({obs["reason"] for obs in group if obs["reason"]})
        evidence_ids = tuple(
            obs["evidence_id"] for obs in group if obs["evidence_id"]
        )
        window_ids = tuple(dict.fromkeys(obs["window_id"] for obs in group))
        sealed = all(obs["sealed"] for obs in group)
        edges.append(
            ParentEdge(
                child=child,
                parent_pid=first["ppid"],
                parent=parent,
                verdict=verdict,
                valid_from=first["ts"],
                valid_to=last["ts"],
                evidence_ids=evidence_ids,
                window_ids=window_ids,
                sealed=sealed,
                reparented=distinct_groups > 1,
                parent_in_archive=(
                    parent is not None and parent.key in parent_archive_keys
                ),
                reason="; ".join(reasons) if reasons else None,
            )
        )
    return edges


def _lifecycle_for(
    records: list[StoredRecord],
    attributed_exit: ExitNotice | None,
) -> Lifecycle:
    if attributed_exit is not None and attributed_exit.attribution != "unresolved":
        return Lifecycle.EXITED
    latest_status = _latest_field(records, "status")
    if latest_status is not None:
        _, evidence = latest_status
        if evidence.ok and isinstance(evidence.value, str):
            mapped = PSUTIL_STATUS_LIFECYCLE.get(
                evidence.value.strip().lower(), Lifecycle.ACTIVE
            )
            if mapped in (Lifecycle.ZOMBIE, Lifecycle.EXITED):
                return mapped
        elif evidence.error_type in _EXIT_ERROR_TYPES:
            return Lifecycle.EXITED
        elif evidence.error_type in _ACCESS_DENIED_TYPES:
            return Lifecycle.UNKNOWN
    if any(
        isinstance(record.evidence, Sample) and record.evidence.gone
        for record in records
    ):
        return Lifecycle.EXITED
    if latest_status is not None:
        _, evidence = latest_status
        if evidence.ok and isinstance(evidence.value, str):
            return PSUTIL_STATUS_LIFECYCLE.get(
                evidence.value.strip().lower(), Lifecycle.ACTIVE
            )
    return Lifecycle.UNKNOWN


def _uncertified_growth(
    identity: Identity,
    left: StoredRecord,
    right: StoredRecord,
    coverage: dict[tuple[str, str], Seal],
    reason: str,
) -> CpuGrowth:
    """Build a growth result that carries no numeric delta.

    Used when identity continuity itself cannot be certified (PID-only
    evidence): sealing cannot rescue a merge across an unconfirmed identity.
    """

    start = left.evidence
    end = right.evidence
    if not isinstance(start, Sample) or not isinstance(end, Sample):
        raise SamplingArchiveError("CPU growth requires sample evidence")
    return CpuGrowth(
        identity=identity,
        start_ts=start.ts,
        end_ts=end.ts,
        start_evidence_id=start.evidence_id,
        end_evidence_id=end.evidence_id,
        start_window_id=start.window_id,
        end_window_id=end.window_id,
        start_sealed=(start.window_id, start.evidence_id or "") in coverage,
        end_sealed=(end.window_id, end.evidence_id or "") in coverage,
        verdict=GrowthVerdict.AMBIGUOUS_IDENTITY,
        reason=reason,
    )


def _build_archived_fields(
    records: list[StoredRecord],
    coverage: dict[tuple[str, str], Seal],
) -> dict[str, ArchivedField]:
    fields: dict[str, ArchivedField] = {}
    for name in FIELD_NAMES:
        latest = _latest_field(records, name)
        if latest is None:
            fields[name] = ArchivedField(
                name=name,
                value=None,
                category=FieldCategory.MISSING,
                evidence_id=None,
                window_id=None,
                sealed=False,
            )
            continue
        sample, evidence = latest
        category = categorize_field(evidence)
        sealed = (sample.window_id, sample.evidence_id or "") in coverage
        fields[name] = ArchivedField(
            name=name,
            value=evidence.value if evidence.ok else None,
            category=category,
            evidence_id=sample.evidence_id,
            window_id=sample.window_id,
            sealed=sealed,
            error_type=evidence.error_type,
            message=evidence.message,
        )
    return fields


def _attribute_exits(
    exit_records: list[StoredRecord],
    confirmed_groups: dict[tuple[int, float | None], list[StoredRecord]],
) -> list[ExitNotice]:
    notices: list[ExitNotice] = []
    pid_identities: dict[int, list[Identity]] = {}
    for key in confirmed_groups:
        pid_identities.setdefault(key[0], []).append(Identity(*key))

    for record in exit_records:
        exit_record = record.evidence
        if not isinstance(exit_record, ExitRecord):
            continue
        if exit_record.created is not None and exit_record.created != 0:
            key = (exit_record.pid, exit_record.created)
            if key in confirmed_groups or any(
                identity.key == key for identities in pid_identities.values()
                for identity in identities
            ):
                notices.append(
                    ExitNotice(
                        exit_record=exit_record,
                        attributed_identity=Identity(
                            exit_record.pid, exit_record.created
                        ),
                        attribution="confirmed",
                    )
                )
                continue
            confirmed_groups.setdefault(key, []).append(record)
            notices.append(
                ExitNotice(
                    exit_record=exit_record,
                    attributed_identity=Identity(
                        exit_record.pid, exit_record.created
                    ),
                    attribution="confirmed",
                )
            )
            continue

        candidates = pid_identities.get(exit_record.pid, [])
        timed = [
            identity
            for identity in candidates
            if _identity_last_ts(identity, confirmed_groups) <= exit_record.ts + 1e-9
        ]
        if len(timed) == 1:
            notices.append(
                ExitNotice(
                    exit_record=exit_record,
                    attributed_identity=timed[0],
                    attribution="time_order",
                    reason=(
                        "exit evidence carries no creation time; attributed to the "
                        "single confirmed identity of this PID whose last sample "
                        "precedes the exit"
                    ),
                )
            )
        elif len(timed) > 1:
            notices.append(
                ExitNotice(
                    exit_record=exit_record,
                    attributed_identity=None,
                    attribution="unresolved",
                    reason=(
                        f"PID {exit_record.pid} has {len(timed)} confirmed identities "
                        "around the exit; exit not attributed"
                    ),
                )
            )
        else:
            notices.append(
                ExitNotice(
                    exit_record=exit_record,
                    attributed_identity=None,
                    attribution="unresolved",
                    reason=(
                        f"no confirmed identity for PID {exit_record.pid} precedes "
                        "the exit; missing identity evidence"
                    ),
                )
            )
    return notices


def _identity_last_ts(identity: Identity,
                      groups: dict[tuple[int, float | None], list[StoredRecord]]) -> float:
    records = groups.get(identity.key, [])
    timestamps = [
        record.evidence.ts
        for record in records
        if isinstance(record.evidence, (Sample, ExitRecord))
    ]
    return max(timestamps) if timestamps else float("inf")


def _identity_first_ts(identity: Identity,
                       groups: dict[tuple[int, float | None], list[StoredRecord]]) -> float | None:
    records = groups.get(identity.key, [])
    timestamps = [
        record.evidence.ts
        for record in records
        if isinstance(record.evidence, (Sample, ExitRecord))
    ]
    return min(timestamps) if timestamps else None


def assemble_report(
    records: list[StoredRecord],
    coverage: dict[tuple[str, str], Seal] | None = None,
    *,
    generated_at: float | None = None,
    include_late: bool = False,
    manifest: SamplingManifest | None = None,
) -> ArchiveReport:
    """Assemble the version-independent report from stored evidence.

    ``coverage`` maps sealed window members to their seals (usually obtained
    from :meth:`SamplingManifest.seal_coverage`).  Late records are excluded
    unless ``include_late`` is true.
    """

    coverage = coverage or {}
    visible = [record for record in records if include_late or not record.late]
    sample_records = [r for r in visible if r.kind == "sample"]
    exit_records = [r for r in visible if r.kind == "exit"]
    late_excluded = sum(1 for record in records if record.late and not include_late)

    confirmed_groups: dict[tuple[int, float | None], list[StoredRecord]] = {}
    provisional_groups: dict[int, list[StoredRecord]] = {}
    for record in sample_records:
        sample = record.evidence
        if not isinstance(sample, Sample):
            continue
        if sample.created is not None and sample.created != 0:
            confirmed_groups.setdefault((sample.pid, sample.created), []).append(record)
        else:
            provisional_groups.setdefault(sample.pid, []).append(record)

    exit_notices = _attribute_exits(exit_records, confirmed_groups)
    exits_by_key: dict[tuple[int, float | None], ExitNotice] = {}
    unresolved_exits: list[ExitNotice] = []
    for notice in exit_notices:
        if notice.attributed_identity is not None:
            exits_by_key[notice.attributed_identity.key] = notice
        else:
            unresolved_exits.append(notice)

    pid_identities: dict[int, set[Identity]] = {}
    for key in confirmed_groups:
        pid_identities.setdefault(key[0], set()).add(Identity(*key))
    parent_archive_keys = set(confirmed_groups)

    fields_by_category: dict[str, int] = {}
    growth_by_verdict: dict[str, int] = {}
    edges_by_verdict: dict[str, int] = {}
    all_segments: list[CpuGrowth] = []
    all_edges: list[ParentEdge] = []
    rows: list[ProcessRow] = []

    def count_category(category: FieldCategory) -> None:
        fields_by_category[category.value] = (
            fields_by_category.get(category.value, 0) + 1
        )

    for key in sorted(confirmed_groups, key=lambda item: (item[0], item[1] or 0.0)):
        group_records = sorted(
            confirmed_groups[key], key=lambda r: (r.evidence.ts, r.seq)
        )
        identity = Identity(*key)
        samples_only = [
            record for record in group_records if isinstance(record.evidence, Sample)
        ]
        fields = _build_archived_fields(group_records, coverage)
        for archived in fields.values():
            count_category(archived.category)

        segments: list[CpuGrowth] = []
        for left, right in zip(samples_only, samples_only[1:]):
            segment = compute_cpu_growth(identity, left, right, coverage)
            segments.append(segment)
            growth_by_verdict[segment.verdict.value] = (
                growth_by_verdict.get(segment.verdict.value, 0) + 1
            )
        all_segments.extend(segments)

        headline = None
        sealed_range = None
        if len(samples_only) >= 2:
            headline = compute_cpu_growth(
                identity, samples_only[0], samples_only[-1], coverage
            )
            growth_by_verdict[headline.verdict.value] = (
                growth_by_verdict.get(headline.verdict.value, 0) + 1
            )
            sealed_members = [
                record
                for record in samples_only
                if (record.evidence.window_id, record.evidence.evidence_id or "")
                in coverage
            ]
            if len(sealed_members) >= 2:
                sealed_range = compute_cpu_growth(
                    identity, sealed_members[0], sealed_members[-1], coverage
                )

        edges = _build_parent_edges(
            identity, samples_only, pid_identities, coverage, parent_archive_keys
        )
        for edge in edges:
            all_edges.append(edge)
            edges_by_verdict[edge.verdict.value] = (
                edges_by_verdict.get(edge.verdict.value, 0) + 1
            )

        notice = exits_by_key.get(key)
        lifecycle = _lifecycle_for(group_records, notice)
        window_ids = list(dict.fromkeys(
            record.evidence.window_id for record in group_records
            if isinstance(record.evidence, (Sample, ExitRecord))
        ))
        evidence_ids = [
            record.evidence_id for record in group_records if record.evidence_id
        ]
        sealed_window_ids = [
            window_id
            for window_id in window_ids
            if manifest is not None and window_id in manifest
            and manifest.get(window_id).is_sealed
        ] if manifest is not None else [
            window_id
            for window_id in window_ids
            if any(
                seal.window_id == window_id
                for seal in coverage.values()
            )
        ]
        categories = sorted({archived.category.value for archived in fields.values()})
        notes: list[str] = []
        if notice is not None and notice.attribution == "time_order":
            notes.append(notice.reason or "exit attributed by time ordering")
        if any(not archived.sealed for archived in fields.values()):
            notes.append("some field readings come from unsealed windows")

        rows.append(
            ProcessRow(
                identity=identity,
                lifecycle=lifecycle,
                fields=fields,
                cpu_growth=headline,
                sealed_cpu_growth=sealed_range,
                cpu_segments=segments,
                parent_edges=edges,
                exit_notice=notice,
                window_ids=window_ids,
                evidence_ids=evidence_ids,
                sealed_window_ids=sealed_window_ids,
                categories=categories,
                notes=notes,
            )
        )

    provisional_rows: list[ProvisionalRow] = []
    for pid in sorted(provisional_groups):
        group_records = sorted(
            provisional_groups[pid], key=lambda r: (r.evidence.ts, r.seq)
        )
        identity = Identity(pid, None)
        samples_only = [
            record for record in group_records if isinstance(record.evidence, Sample)
        ]
        fields = _build_archived_fields(group_records, coverage)
        for archived in fields.values():
            count_category(archived.category)

        segments: list[CpuGrowth] = []
        for left, right in zip(samples_only, samples_only[1:]):
            segment = _uncertified_growth(
                identity,
                left,
                right,
                coverage,
                "identity creation time missing on endpoints; same-PID "
                "continuity cannot be certified",
            )
            segments.append(segment)
            growth_by_verdict[segment.verdict.value] = (
                growth_by_verdict.get(segment.verdict.value, 0) + 1
            )
        headline = None
        if len(samples_only) >= 2:
            headline = _uncertified_growth(
                identity,
                samples_only[0],
                samples_only[-1],
                coverage,
                "provisional PID-only identity; CPU growth not certifiable",
            )
            growth_by_verdict[headline.verdict.value] = (
                growth_by_verdict.get(headline.verdict.value, 0) + 1
            )

        edges = _build_parent_edges(
            identity, samples_only, pid_identities, coverage, parent_archive_keys
        )
        for edge in edges:
            all_edges.append(edge)
            edges_by_verdict[edge.verdict.value] = (
                edges_by_verdict.get(edge.verdict.value, 0) + 1
            )

        notice = next(
            (n for n in unresolved_exits if n.exit_record.pid == pid
             and n.attributed_identity is None),
            None,
        )
        lifecycle = _lifecycle_for(group_records, notice)
        window_ids = list(dict.fromkeys(
            record.evidence.window_id for record in samples_only
        ))
        evidence_ids = [
            record.evidence_id for record in group_records if record.evidence_id
        ]
        sealed_window_ids = [
            window_id
            for window_id in window_ids
            if any(seal.window_id == window_id for seal in coverage.values())
        ]
        categories = sorted({archived.category.value for archived in fields.values()})
        provisional_rows.append(
            ProvisionalRow(
                pid=pid,
                lifecycle=lifecycle,
                fields=fields,
                cpu_growth=headline,
                cpu_segments=segments,
                parent_edges=edges,
                evidence_ids=evidence_ids,
                window_ids=window_ids,
                sealed_window_ids=sealed_window_ids,
                categories=categories,
            )
        )

    sealed_windows = len({seal.window_id for seal in coverage.values()})
    all_window_ids = set()
    for record in visible:
        evidence = record.evidence
        if isinstance(evidence, (Sample, ExitRecord)):
            all_window_ids.add(evidence.window_id)
    unsealed_windows = len(all_window_ids - set(
        seal.window_id for seal in coverage.values()
    ))

    stats = ReportStats(
        confirmed_identities=len(rows),
        provisional_pids=len(provisional_rows),
        total_samples=len(sample_records),
        total_exits=len(exit_records),
        sealed_windows=sealed_windows,
        unsealed_windows=unsealed_windows,
        fields_by_category=fields_by_category,
        growth_by_verdict=growth_by_verdict,
        edges_by_verdict=edges_by_verdict,
        exit_notices=len(exit_notices),
        late_records_excluded=late_excluded,
    )

    return ArchiveReport(
        rows=rows,
        provisional_rows=provisional_rows,
        parent_edges=all_edges,
        cpu_segments=all_segments,
        exit_notices=exit_notices,
        stats=stats,
        generated_at=generated_at if generated_at is not None else time.time(),
        include_late=include_late,
    )


# ---------------------------------------------------------------------------
# The archive
# ---------------------------------------------------------------------------


class ProcessArchive:
    """Append-only, versioned archive of process sampling evidence."""

    def __init__(
        self,
        *,
        store: EvidenceStore | None = None,
        manifest: SamplingManifest | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store: EvidenceStore = (
            store if store is not None else InMemoryEvidenceStore()
        )
        self.manifest = (
            manifest if manifest is not None else SamplingManifest()
        )
        self._clock = clock
        self._records: list[StoredRecord] = []
        self._evidence_ids: set[str] = set()
        self._seq = 0
        self._versions: list[ArchiveVersion] = []
        self.pending = PendingMatcher()
        self._lock = threading.RLock()
        self._load_store()

    def _load_store(self) -> None:
        if not isinstance(self._store, JsonlEvidenceStore):
            return
        for raw in self._store.load():
            record = StoredRecord.from_log_dict(raw)
            self._records.append(record)
            self._evidence_ids.add(record.evidence_id)
            self._seq = max(self._seq, record.seq)

    # -- ingestion ---------------------------------------------------------

    def ingest(self, evidence: Evidence, *, late: bool = False) -> str:
        """Append one sample or exit record to the archive.

        Evidence targeting an already sealed window is automatically treated
        as late: it is logged and staged but never mutates the sealed window
        and stays out of live reports until a version is published.
        """

        with self._lock:
            if evidence.evidence_id is None:
                evidence = replace(
                    evidence, evidence_id=f"ev-{self._seq + 1:08d}"
                )
            evidence_id = evidence.evidence_id
            if evidence_id in self._evidence_ids:
                raise SamplingArchiveError(
                    f"duplicate evidence_id {evidence_id!r}"
                )

            targets_sealed = evidence.window_id in self.manifest and (
                self.manifest.get(evidence.window_id).is_sealed
            )
            is_late = late or targets_sealed

            self._seq += 1
            record = StoredRecord(
                seq=self._seq,
                evidence_id=evidence_id,
                arrival_ts=self._clock(),
                kind="exit" if isinstance(evidence, ExitRecord) else "sample",
                late=is_late,
                evidence=evidence,
            )
            self._records.append(record)
            self._evidence_ids.add(evidence_id)
            self._store.append(record.to_log_dict())

            if not is_late:
                window = self.manifest.register(evidence.window_id)
                if isinstance(evidence, Sample):
                    window.add(evidence)
                    self.pending.observe(evidence, evidence_id)
                else:
                    window.add_exit(evidence)
            return evidence_id

    def receive_late(self, evidence: Evidence) -> str:
        """Explicitly ingest late evidence (only visible in the next version)."""

        return self.ingest(evidence, late=True)

    def add_sample(self, window_id: str, ts: float, pid: int, **kwargs: Any) -> str:
        return self.ingest(Sample(window_id=window_id, ts=ts, pid=pid, **kwargs))

    def record_exit(
        self,
        window_id: str,
        ts: float,
        pid: int,
        *,
        created: float | None = None,
        reason: str = "process_gone",
        error_type: str | None = None,
        evidence_id: str | None = None,
    ) -> str:
        return self.ingest(
            ExitRecord(
                window_id=window_id,
                ts=ts,
                pid=pid,
                created=created,
                reason=reason,
                error_type=error_type,
                evidence_id=evidence_id,
            )
        )

    def ingest_many(self, evidences: Iterable[Evidence]) -> list[str]:
        return [self.ingest(item) for item in evidences]

    # -- windows and seals -------------------------------------------------

    def register_window(self, window_id: str, **kwargs: Any) -> SamplingWindow:
        return self.manifest.register(window_id, **kwargs)

    def seal_window(self, window_id: str, **kwargs: Any) -> Seal:
        with self._lock:
            seal = self.manifest.seal_window(
                window_id, clock=self._clock, **kwargs
            )
            self.pending.seal_window(window_id)
            return seal

    def verify_window(self, window_id: str) -> bool:
        return self.manifest.verify_window(window_id)

    def verify_seals(self) -> dict[str, bool]:
        return self.manifest.verify_all()

    def window(self, window_id: str) -> SamplingWindow:
        return self.manifest.get(window_id)

    # -- queries -----------------------------------------------------------

    def __len__(self) -> int:
        return len(self._records)

    @property
    def records(self) -> tuple[StoredRecord, ...]:
        return tuple(self._records)

    def evidence(self, evidence_id: str) -> StoredRecord:
        for record in self._records:
            if record.evidence_id == evidence_id:
                return record
        raise UnknownWindowError(f"unknown evidence_id {evidence_id!r}")

    def late_records(self) -> tuple[StoredRecord, ...]:
        return tuple(record for record in self._records if record.late)

    def pending_stats(self) -> PendingStats:
        return self.pending.stats()

    def pending_view(self) -> PendingMatchView:
        return self.pending.view()

    def build_report(self, *, include_late: bool = False) -> ArchiveReport:
        with self._lock:
            return assemble_report(
                list(self._records),
                coverage=self.manifest.seal_coverage(),
                generated_at=self._clock(),
                include_late=include_late,
                manifest=self.manifest,
            )

    def rows(self, *, include_late: bool = False) -> list[ProcessRow]:
        return self.build_report(include_late=include_late).rows

    def provisional_rows(self, *, include_late: bool = False) -> list[ProvisionalRow]:
        return self.build_report(include_late=include_late).provisional_rows

    def row(self, pid: int, created: float | None = None,
            *, include_late: bool = False) -> ProcessRow:
        return self.build_report(include_late=include_late).row_for(pid, created)

    def rows_for_pid(self, pid: int, *, include_late: bool = False) -> list[ProcessRow]:
        return self.build_report(include_late=include_late).rows_for_pid(pid)

    def cpu_growth(
        self,
        pid: int,
        created: float | None = None,
        *,
        include_late: bool = False,
    ) -> CpuGrowth | None:
        report = self.build_report(include_late=include_late)
        row = report.row_for(pid, created)
        return row.cpu_growth

    def table(self, *, include_late: bool = False) -> list[dict[str, Any]]:
        return self.build_report(include_late=include_late).to_table()

    # -- versions ----------------------------------------------------------

    def publish_version(
        self,
        note: str | None = None,
        *,
        include_late: bool = True,
    ) -> ArchiveVersion:
        """Freeze a new immutable report version.

        By default the new version includes all evidence currently in the
        log, including staged late evidence (late evidence therefore enters
        the next version).  Previously published versions are never mutated.
        """

        with self._lock:
            report = assemble_report(
                list(self._records),
                coverage=self.manifest.seal_coverage(),
                generated_at=self._clock(),
                include_late=include_late,
                manifest=self.manifest,
            )
            late_ids = tuple(
                record.evidence_id for record in self._records if record.late
            )
            version = ArchiveVersion(
                number=len(self._versions) + 1,
                created_at=self._clock(),
                report=report,
                note=note,
                seq_watermark=len(self._records),
                late_evidence_ids=late_ids if include_late else (),
            )
            self._versions.append(version)
            return version

    @property
    def versions(self) -> tuple[ArchiveVersion, ...]:
        return tuple(self._versions)

    @property
    def latest_version(self) -> ArchiveVersion | None:
        return self._versions[-1] if self._versions else None

    def version_report(self, number: int) -> ArchiveReport:
        for version in self._versions:
            if version.number == number:
                return version.report
        raise UnknownWindowError(f"unknown archive version {number}")

    def to_dict(self) -> dict[str, Any]:
        stats = self.pending_stats()
        return {
            "evidence_count": len(self._records),
            "window_count": len(self.manifest),
            "sealed_windows": list(self.manifest.sealed_window_ids()),
            "unsealed_windows": list(self.manifest.unsealed_window_ids()),
            "versions": [version.to_dict() for version in self._versions],
            "pending": {
                "active_identities": stats.active_identities,
                "active_window_refs": stats.active_window_refs,
                "unresolved_items": stats.unresolved_items,
                "pending_total": stats.pending_total,
            },
            "manifest": self.manifest.to_dict(),
        }


SamplingArchive = ProcessArchive
Archive = ProcessArchive
ProcessLedger = ProcessArchive
SamplingLedger = ProcessArchive


def archive_samples(
    samples: Iterable[Sample],
    *,
    seals: Iterable[str] | None = None,
    late: Iterable[Evidence] | None = None,
    clock: Callable[[], float] = time.time,
) -> ArchiveReport:
    """One-shot helper: ingest samples, seal named windows, build a report.

    ``seals`` is an iterable of window ids to seal after ingestion.  Samples
    are grouped by their ``window_id``; sealing happens after every sample is
    ingested so each seal covers its full roster.
    """

    archive = ProcessArchive(clock=clock)
    sample_list = list(samples)
    window_ids = list(dict.fromkeys(sample.window_id for sample in sample_list))
    for window_id in window_ids:
        archive.register_window(window_id)
    for sample in sample_list:
        archive.ingest(sample)
    for evidence in late or ():
        archive.receive_late(evidence)
    for window_id in seals or ():
        archive.seal_window(window_id)
    return archive.build_report()


# ---------------------------------------------------------------------------
# psutil adapter
# ---------------------------------------------------------------------------


def _read_field(reader: Callable[[], Any]) -> FieldEvidence:
    try:
        return FieldEvidence.observed(reader())
    except Exception as exc:  # noqa: BLE001 - field-level capture is the point
        error_type = type(exc).__name__
        if error_type in _ACCESS_DENIED_TYPES:
            return FieldEvidence.denied(message=str(exc), error_type=error_type)
        return FieldEvidence.failed(error_type, str(exc))


def sample_from_process(
    proc: Any,
    window_id: str,
    *,
    ts: float | None = None,
    evidence_id: str | None = None,
    resolve_parent_created: bool = True,
    clock: Callable[[], float] = time.time,
) -> Sample:
    """Build a :class:`Sample` from a ``psutil.Process``-like object.

    Every attribute is read independently through :func:`_read_field`, so a
    process that exits while fields are being read produces partial field
    evidence plus a ``gone`` marker instead of losing the whole row or
    silently filling zeros.
    """

    import psutil

    timestamp = clock() if ts is None else ts
    pid = int(getattr(proc, "pid"))

    created: float | None = None
    identity_error: str | None = None
    try:
        created = float(proc.create_time())
    except Exception as exc:  # noqa: BLE001
        identity_error = f"{type(exc).__name__}: {exc}"

    cpu = _read_field(proc.cpu_times)
    if cpu.ok and hasattr(cpu.value, "user") and hasattr(cpu.value, "system"):
        cpu_user = FieldEvidence.observed(float(cpu.value.user))
        cpu_system = FieldEvidence.observed(float(cpu.value.system))
    else:
        cpu_error = cpu if not cpu.ok else FieldEvidence.failed(
            "UnsupportedCpuTimes", "cpu_times() result has no user/system fields"
        )
        cpu_user = cpu_error
        cpu_system = cpu_error

    memory = _read_field(proc.memory_info)
    memory_rss = memory_vms = None
    if memory.ok:
        if hasattr(memory.value, "rss"):
            memory_rss = FieldEvidence.observed(int(memory.value.rss))
        if hasattr(memory.value, "vms"):
            memory_vms = FieldEvidence.observed(int(memory.value.vms))
    else:
        memory_rss = memory
        memory_vms = memory

    ppid_evidence = _read_field(proc.ppid)
    ppid = int(ppid_evidence.value) if ppid_evidence.ok else None

    ppid_created: float | None = None
    if resolve_parent_created and ppid is not None:
        try:
            ppid_created = float(psutil.Process(ppid).create_time())
        except Exception:  # noqa: BLE001 - parent identity is best-effort
            ppid_created = None

    status_evidence = _read_field(proc.status)

    gone = False
    gone_reason: str | None = None
    exit_types = {"NoSuchProcess", "ZombieProcess", "ProcessLookupError"}
    failure_types = {
        item.error_type
        for item in (cpu_user, memory_rss, ppid_evidence, status_evidence)
        if item is not None and not item.ok and item.error_type
    }
    identity_failure = (identity_error or "").split(":", 1)[0]
    if identity_failure in exit_types:
        gone = True
        gone_reason = identity_error
    exit_failures = failure_types & exit_types
    if exit_failures:
        gone = True
        gone_reason = f"field read failed: {sorted(exit_failures)}"

    return Sample(
        window_id=window_id,
        ts=timestamp,
        pid=pid,
        evidence_id=evidence_id,
        created=created,
        ppid=ppid,
        ppid_created=ppid_created,
        cpu_user=cpu_user,
        cpu_system=cpu_system,
        memory_rss=memory_rss,
        memory_vms=memory_vms,
        status=status_evidence,
        identity_error=identity_error,
        gone=gone,
        gone_reason=gone_reason,
        source="psutil",
    )


def collect_window_samples(
    window_id: str,
    pids: Iterable[int] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    resolve_parent_created: bool = True,
) -> list[Sample]:
    """Sample the given PIDs (or all processes) with psutil."""

    import psutil

    if pids is None:
        processes = list(psutil.process_iter())
    else:
        processes = [psutil.Process(pid) for pid in pids]

    samples: list[Sample] = []
    for proc in processes:
        samples.append(
            sample_from_process(
                proc,
                window_id,
                clock=clock,
                resolve_parent_created=resolve_parent_created,
            )
        )
    return samples


class PsutilWindowSampler:
    """Collect psutil samples into a manifest window and optionally archive."""

    def __init__(
        self,
        archive: ProcessArchive | None = None,
        *,
        manifest: SamplingManifest | None = None,
        clock: Callable[[], float] = time.time,
        resolve_parent_created: bool = True,
    ) -> None:
        self.archive = archive
        if manifest is not None:
            self.manifest = manifest
        elif archive is not None:
            self.manifest = archive.manifest
        else:
            self.manifest = SamplingManifest()
        self._clock = clock
        self.resolve_parent_created = resolve_parent_created

    def collect(
        self,
        window_id: str,
        pids: Iterable[int] | None = None,
    ) -> SamplingWindow:
        window = self.manifest.register(window_id)
        samples = collect_window_samples(
            window_id,
            pids,
            clock=self._clock,
            resolve_parent_created=self.resolve_parent_created,
        )
        if self.archive is not None:
            for sample in samples:
                self.archive.ingest(sample)
        else:
            for sample in samples:
                window.add(sample)
        return window

    def seal(self, window_id: str, **kwargs: Any) -> Seal:
        if self.archive is not None:
            return self.archive.seal_window(window_id, **kwargs)
        return self.manifest.seal_window(window_id, clock=self._clock, **kwargs)


PsutilSampler = PsutilWindowSampler
