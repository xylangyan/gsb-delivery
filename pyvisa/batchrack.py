# -*- coding: utf-8 -*-
"""Batch notification coordination for a PyVISA instrument rack.

This module implements the *one notification -> one read-clear* claim
coordination layer used by a rack whose vendor factory-status register (FSR)
clears the group of completion bits when it is read back.  Two or more
recipients each keep their own batch manifests, so a single merged status
notification must be decoded once and its receipts fanned out without
losing reports when an individual wait times out or is cancelled.

The module is built on top of real PyVISA machinery:

* :class:`MemoryRackLibrary` is an in-memory :class:`pyvisa.highlevel.VisaLibraryBase`
  backend.  It is opened through a normal :class:`pyvisa.ResourceManager` and
  yields a real :class:`BatchRackInstrument` (a
  :class:`pyvisa.resources.MessageBasedResource`).
* Notifications arrive through the standard queue mechanism
  (``Instrument.wait_on_event(EventType.service_request, ...)``) and produce
  real :class:`pyvisa.events.Event` objects wrapped by
  :class:`NotificationEvent`.
* ``read_stb()`` is a non-destructive status-byte peek.  It is never a claim
  and never clears the factory register.
* The destructive operation is the vendor FSR read-clear
  (``BatchRackInstrument.read_clear_factory_status``), counted on the driver
  as a *register fetch*.

Protocol invariants (verified by ``batch_rack_sample.py`` and
``pyvisa/testsuite/test_batchrack.py``):

1. Every driver notification has a unique original sequence number
   (``seq``).  Two notifications with identical status words and identical
   bits are still distinct epochs with their own ``seq`` and their own
   instrument command numbers.
2. One notification epoch triggers at most one actual FSR read-clear on a
   session.  A session-wide lock plus an epoch settled-map make concurrent or
   delayed claims replay the cached receipts instead of fetching again.
3. Event identity is the driver sequence (with the driver-given bit
   position and the original instrument command number), not the bit pattern.
   A claim made through a stale event object is served from the epoch cache
   and can never read/clear a newer epoch that happens to reuse the same bit.
4. Read-clear receipts are cached per actual job source number.  A recipient
   whose wait times out after notification arrival but before result
   registration can re-claim the original batch later and receive its cached
   result with no second register fetch.
5. A disconnect after the PyVISA event was received but before the FSR
   request aborts the claim with a connection error and ends the event with
   an explicit ``disconnect`` attribution; the pending bits stay in the
   device register.
6. Reopening creates a new VISA session.  Device-side receipts remain
   queryable through the driver receipt journal; old batches without a
   retrievable receipt are reported as pending verification (待核).
7. Every external read-clear and every event ending is recorded in an
   :class:`AuditLedger` with the claim id, wait id or disconnect cause.
8. Legacy listener programs can keep using the raw
   ``Resource.wait_on_event`` API and wait on the original event without
   going through this coordinator.

The Chinese domain vocabulary used in the task maps to the API as follows:

* 仪表架 / 内存驱动 -> :class:`MemoryRackLibrary`
* 状态通知 / 原序号 -> :class:`NotificationRecord` ``seq`` /
  :class:`NotificationEvent`
* 厂态寄存器读回清位 -> ``read_factory_register`` (register fetch)
* ``read_stb`` 普通看一眼 -> :meth:`MemoryRackLibrary.read_stb`
* 两路收件员 / 批次清单 -> :class:`BatchWatch` (``recipient`` / ``lists``)
* 实际作业来源号 -> :class:`BatchResult.source_no`
* 原仪表命令编号 -> :class:`JobSpec.command_no`
* 状态字 -> :class:`BatchResult.status_word`
* 领取 -> :meth:`BatchRackDuty.claim_event` /
  :meth:`BatchRackDuty.claim_source`
* 待核 -> :class:`PendingVerification`
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple, cast

from . import constants, errors
from .highlevel import ResourceInfo, VisaLibraryBase
from .resources import MessageBasedResource
from .typing import VISARMSession, VISASession

__all__ = [
    "AuditLedger",
    "BatchDisconnected",
    "BatchRackDuty",
    "BatchRackError",
    "BatchRackInstrument",
    "BatchResult",
    "BatchResultUnavailable",
    "BatchWaitTimeout",
    "BatchWatch",
    "BitCorrelation",
    "ClaimRecord",
    "FsrEntry",
    "FsrRead",
    "JobSpec",
    "LedgerEntry",
    "LegacyRawListener",
    "MemoryRackLibrary",
    "NotificationEvent",
    "NotificationRecord",
    "PendingVerification",
    "Receipt",
    "ReconciledItem",
    "Reconciliation",
    "ReopenReport",
    "WatchState",
]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BatchRackError(Exception):
    """Base class for batch-rack coordination errors."""


class BatchWaitTimeout(BatchRackError):
    """A recipient wait did not receive all its batch results in time."""


class BatchResultUnavailable(BatchRackError):
    """A source batch has no registered receipt and cannot be re-claimed."""


class BatchDisconnected(BatchRackError):
    """The session was lost after an event was received and before the
    factory-status read-clear completed."""

    def __init__(
        self,
        message: str,
        *,
        session: int,
        event: "NotificationEvent",
        claim_id: str,
    ) -> None:
        super().__init__(message)
        self.session = session
        self.event = event
        self.claim_id = claim_id


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class LedgerKind:
    """Stable string identifiers for audit ledger entries."""

    START_COMMAND = "start_command"
    NOTIFICATION_POSTED = "notification_posted"
    EVENT_RECEIVED = "event_received"
    WAIT_REGISTERED = "wait_registered"
    WAIT_ENDED = "wait_ended"
    CLAIM_STARTED = "claim_started"
    READ_CLEAR = "external_read_clear"
    READ_CLEAR_FAILED = "read_clear_failed"
    CLAIM_CACHE_HIT = "claim_cache_hit"
    RESULT_DELIVERED = "result_delivered"
    EVENT_END = "event_end"
    DISCONNECT = "disconnect"
    SESSION_OPENED = "session_opened"
    SESSION_CLOSED = "session_closed"
    RECEIPT_QUERY = "receipt_query"
    RECONCILED = "reconciled_from_device_receipt"
    PENDING_VERIFICATION = "pending_verification"
    LEGACY_WAIT = "legacy_raw_wait"


@dataclass(frozen=True)
class LedgerEntry:
    """One audited happening.

    ``cause`` is the attribution key: a claim id (``claim:CLM-1``), a wait
    id (``watch:wait-A``), a disconnect (``disconnect:session-256``) or a
    legacy listener label.
    """

    index: int
    kind: str
    cause: str
    detail: Dict[str, Any] = field(default_factory=dict)


class AuditLedger:
    """Append-only, thread-safe trace of reads, claims, waits and endings."""

    def __init__(self) -> None:
        self._entries: List[LedgerEntry] = []
        self._lock = threading.Lock()

    def add(self, kind: str, cause: str = "", **detail: Any) -> LedgerEntry:
        with self._lock:
            entry = LedgerEntry(
                index=len(self._entries) + 1,
                kind=kind,
                cause=cause,
                detail=dict(detail),
            )
            self._entries.append(entry)
            return entry

    def entries(self) -> Tuple[LedgerEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def of_kind(self, kind: str) -> List[LedgerEntry]:
        return [e for e in self.entries() if e.kind == kind]

    def for_cause(self, cause: str) -> List[LedgerEntry]:
        return [e for e in self.entries() if e.cause == cause]

    def render(self) -> str:
        lines = []
        for entry in self.entries():
            detail = " ".join(f"{key}={value!r}" for key, value in entry.detail.items())
            lines.append(
                f"#{entry.index:02d} {entry.kind:<28} cause={entry.cause:<28} {detail}"
            )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobSpec:
    """A batch job started through an instrument command.

    Attributes
    ----------
    source_no:
        The caller-facing actual job source number (实际作业来源号), e.g. ``"A"``
        or a business source id.  Results are keyed by this identity.
    command_no:
        The original instrument command number (原仪表命令编号), e.g.
        ``"CMD-A-0001"``.  The driver correlates completion bits with it.
    batch_id:
        The batch manifest/list id this job belongs to.
    bit:
        The factory-status bit position assigned by the driver (驱动给的位置).
        Bit positions may be reused by later epochs after a read-clear.
    result_value / result_text:
        The simulated measurement receipt payload.
    """

    source_no: str
    command_no: str
    batch_id: str = ""
    bit: int = 0
    result_value: int = 0
    result_text: str = ""


@dataclass(frozen=True)
class BitCorrelation:
    """Driver-provided correlation between a status bit and a job command."""

    bit: int
    source_no: str
    command_no: str


@dataclass(frozen=True)
class NotificationRecord:
    """One driver status notification.

    ``seq`` is the driver-assigned original sequence number (原序号), unique
    per notification even when ``status_word`` and ``correlations`` repeat.
    """

    seq: int
    session: int
    status_word: int
    correlations: Tuple[BitCorrelation, ...]


@dataclass(frozen=True)
class FsrEntry:
    """One decoded bit from an FSR read-clear."""

    bit: int
    source_no: str
    command_no: str
    notification_seq: int


@dataclass(frozen=True)
class FsrRead:
    """The receipt returned by one actual factory-register read-clear."""

    fetch_no: int
    word: int
    entries: Tuple[FsrEntry, ...]


@dataclass(frozen=True)
class Receipt:
    """A device-side read-clear receipt persisted in the driver journal.

    The journal survives session reconnects and is the evidence used to
    reconcile old batches after the duty reopens.
    """

    source_no: str
    command_no: str
    batch_id: str
    bit: int
    status_word: int
    notification_seq: int
    claim_id: str
    fetch_no: int
    result_value: int
    result_text: str


@dataclass(frozen=True)
class BatchResult:
    """Caller-facing result: actual source number plus the status word."""

    source_no: str
    command_no: str
    batch_id: Optional[str]
    status_word: int
    bit: int
    notification_seq: int
    claim_id: str
    fetch_no: int
    value: int
    text: str
    served_from_cache: bool = False
    pending_verification: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "source_no": self.source_no,
            "command_no": self.command_no,
            "batch_id": self.batch_id,
            "status_word": f"0x{self.status_word:02X}",
            "bit": self.bit,
            "notification_seq": self.notification_seq,
            "claim_id": self.claim_id,
            "fetch_no": self.fetch_no,
            "value": self.value,
            "text": self.text,
            "served_from_cache": self.served_from_cache,
            "pending_verification": self.pending_verification,
        }

    def report_line(self) -> str:
        flags = []
        if self.served_from_cache:
            flags.append("cached")
        if self.pending_verification:
            flags.append("PENDING-VERIFICATION")
        suffix = f" [{','.join(flags)}]" if flags else ""
        return (
            f"source={self.source_no} "
            f"command={self.command_no} "
            f"status=0x{self.status_word:02X} "
            f"bit={self.bit} seq={self.notification_seq} "
            f"claim={self.claim_id} fetch={self.fetch_no} "
            f"value={self.value}{suffix}"
        )


@dataclass
class ClaimRecord:
    """Outcome of one :meth:`BatchRackDuty.claim_event` call."""

    claim_id: str
    epoch_seq: int
    claimant: str
    performed_fetch: bool
    fetch_no: Optional[int]
    outcomes: Dict[str, BatchResult]
    delivered_to: Dict[str, List[str]]
    cached_replay: bool = False
    ok: bool = True
    error: Optional[str] = None


@dataclass(frozen=True)
class ReconciledItem:
    """An old batch re-confirmed from a queryable device receipt."""

    source_no: str
    command_no: str
    status_word: int
    notification_seq: int
    claim_id: str
    fetch_no: int


@dataclass(frozen=True)
class PendingVerification:
    """An old batch that cannot be confirmed on the reopened session."""

    source_no: str
    command_no: Optional[str]
    status_word: Optional[int]
    notification_seq: Optional[int]
    new_session: int
    reason: str

    def report_line(self) -> str:
        word = "None" if self.status_word is None else f"0x{self.status_word:02X}"
        seq = "None" if self.notification_seq is None else self.notification_seq
        return (
            f"source={self.source_no} command={self.command_no} "
            f"last_status={word} last_seq={seq} "
            f"new_session={self.new_session} -> 待核 ({self.reason})"
        )


@dataclass(frozen=True)
class Reconciliation:
    """Result of reconciling old batches after reopening the duty."""

    old_session: int
    new_session: int
    device_receipt_count: int
    receipt_query_count: int
    adopted: Tuple[ReconciledItem, ...]
    pending: Tuple[PendingVerification, ...]


@dataclass(frozen=True)
class ReopenReport:
    """What changed when the watch duty reopened its session."""

    old_session: int
    new_session: int
    resource_name: str


# ---------------------------------------------------------------------------
# In-memory PyVISA driver
# ---------------------------------------------------------------------------


@dataclass
class _MemSession:
    session_id: int
    resource_name: str
    alive: bool = True
    events_enabled: bool = False


@dataclass
class _NotificationContext:
    """VISA event context handle carrying the driver notification record."""

    context_id: int
    session: int
    record: NotificationRecord
    alive: bool = True
    closed: bool = False


_START_COMMAND_RE = re.compile(
    r"^\s*BATCH:START\s+(?P<source>\S+)\s+(?P<command>\S+)\s+"
    r"(?:BIT)?(?P<bit>\d+)\s+(?P<value>\d+)(?:\s+(?P<batch>\S+))?\s*$",
    re.IGNORECASE,
)


class MemoryRackLibrary(VisaLibraryBase):
    """In-memory PyVISA backend modeling the instrument rack.

    The driver owns the factory status register, the job/command/bit
    correlation table, the per-session service-request event queues, the
    device receipt journal and all directly checkable counters::

        driver.fetch_count              # actual FSR read-clears
        driver.stb_peek_count           # non-destructive read_stb calls
        driver.receipt_query_count      # device receipt lookup calls
        driver.context_close_count      # viClose on event contexts

    It is a real :class:`VisaLibraryBase` subclass: pass an instance to
    ``pyvisa.ResourceManager(...)`` and open a ``MEM::...::INSTR`` resource.
    """

    def _init(self) -> None:
        # VISA handle spaces.
        self._rm_session = 0x524D  # arbitrary "RM" handle
        self._next_session = 0x100
        self._next_context = 0x2000
        self._next_seq = 1

        # Rack register state.
        self.fsr: int = 0
        self.stb_shadow: int = 0x00
        self.jobs: Dict[str, JobSpec] = {}
        self.command_index: Dict[str, str] = {}
        self.pending_bits: Dict[int, Tuple[str, str, int]] = {}

        # Durable histories / counters.
        self.notification_log: List[NotificationRecord] = []
        self.receipt_journal: List[Receipt] = []
        self.fetch_log: List[Dict[str, Any]] = []
        self.stb_peek_log: List[Dict[str, Any]] = []
        self.receipt_query_log: List[Dict[str, Any]] = []
        self.context_close_log: List[Dict[str, Any]] = []
        self.command_log: List[str] = []
        self.fetch_count = 0
        self.stb_peek_count = 0
        self.receipt_query_count = 0
        self.context_close_count = 0

        # Per-session VISA state.
        self.sessions: Dict[int, _MemSession] = {}
        self.queues: Dict[int, Deque[_NotificationContext]] = {}
        self.contexts: Dict[int, _NotificationContext] = {}
        self._last_session: Optional[int] = None
        self._lock = threading.RLock()

    # -- library basics -----------------------------------------------------

    @staticmethod
    def get_library_paths() -> Tuple[Any, ...]:
        from .util import LibraryPath

        return (LibraryPath("memory-rack"),)

    def _require_live(self, session: int) -> None:
        state = self.sessions.get(session)
        if state is None or not state.alive:
            raise errors.VisaIOError(constants.StatusCode.error_connection_lost)

    def open_default_resource_manager(
        self,
    ) -> Tuple[VISARMSession, constants.StatusCode]:
        return cast(VISARMSession, self._rm_session), constants.StatusCode.success

    def parse_resource_extended(
        self, session: int, resource_name: str
    ) -> Tuple[ResourceInfo, constants.StatusCode]:
        info = ResourceInfo(
            constants.InterfaceType.unknown, 0, None, "INSTR", resource_name
        )
        return info, constants.StatusCode.success

    def parse_resource(
        self, session: int, resource_name: str
    ) -> Tuple[ResourceInfo, constants.StatusCode]:
        return self.parse_resource_extended(session, resource_name)

    def open(
        self,
        rm_session: int,
        resource_name: str,
        access_mode: constants.AccessModes = constants.AccessModes.no_lock,
        open_timeout: int = constants.VI_TMO_IMMEDIATE,
    ) -> Tuple[VISASession, constants.StatusCode]:
        with self._lock:
            session = self._next_session
            self._next_session += 1
            self.sessions[session] = _MemSession(session, resource_name)
            self.queues[session] = Deque()
            self._last_session = session
            return cast(VISASession, session), constants.StatusCode.success

    def close(self, session: int) -> constants.StatusCode:
        """Close a resource session, an event context or the RM session."""
        with self._lock:
            context = self.contexts.get(session)
            if context is not None:
                if not context.closed:
                    context.closed = True
                    context.alive = False
                    self.context_close_count += 1
                    self.context_close_log.append(
                        {
                            "context": session,
                            "seq": context.record.seq,
                            "session": context.session,
                        }
                    )
                return constants.StatusCode.success

            if session in self.sessions:
                state = self.sessions.pop(session)
                self.queues.pop(session, None)
                if self._last_session == session:
                    self._last_session = None
                state.alive = False
                return constants.StatusCode.success

            # RM session or an already-unknown handle: close is idempotent.
            return constants.StatusCode.success

    def clear(self, session: int) -> constants.StatusCode:
        self._require_live(session)
        with self._lock:
            queue = self.queues.get(session)
            if queue is not None:
                queue.clear()
        return constants.StatusCode.success

    def get_attribute(
        self,
        session: Any,
        attribute: Any,
    ) -> Tuple[Any, constants.StatusCode]:
        # The memory backend does not model VISA attributes; return a neutral
        # zero so attribute descriptors that probe the library stay happy.
        return 0, constants.StatusCode.success

    # -- events ------------------------------------------------------------

    def enable_event(
        self,
        session: int,
        event_type: constants.EventType,
        mechanism: constants.EventMechanism,
        context: Any = None,
    ) -> constants.StatusCode:
        state = self.sessions.get(session)
        if state is not None:
            state.events_enabled = True
        return constants.StatusCode.success

    def disable_event(
        self,
        session: int,
        event_type: constants.EventType,
        mechanism: constants.EventMechanism,
    ) -> constants.StatusCode:
        state = self.sessions.get(session)
        if state is not None:
            state.events_enabled = False
        return constants.StatusCode.success

    def discard_events(
        self,
        session: int,
        event_type: constants.EventType,
        mechanism: constants.EventMechanism,
    ) -> constants.StatusCode:
        queue = self.queues.get(session)
        if queue is not None:
            queue.clear()
        return constants.StatusCode.success

    def wait_on_event(
        self,
        session: int,
        in_event_type: constants.EventType,
        timeout: int,
    ) -> Tuple[constants.EventType, Any, constants.StatusCode]:
        self._require_live(session)
        with self._lock:
            queue = self.queues.get(session)
            if queue:
                context = queue.popleft()
                return (
                    constants.EventType.service_request,
                    context.context_id,
                    constants.StatusCode.success,
                )
        raise errors.VisaIOError(constants.StatusCode.error_timeout)

    # -- message channel (original instrument commands) --------------------

    def write(self, session: int, data: bytes) -> Tuple[int, constants.StatusCode]:
        self._require_live(session)
        message = data.decode("ascii", errors="replace").strip()
        with self._lock:
            self.command_log.append(message)
            match = _START_COMMAND_RE.match(message)
            if match is not None:
                group = match.groupdict()
                self.register_job(
                    source_no=group["source"],
                    command_no=group["command"],
                    bit=int(group["bit"]),
                    batch_id=group.get("batch") or "",
                    result_value=int(group["value"]),
                )
            return len(data), constants.StatusCode.success

    # -- status byte peek (non-destructive) --------------------------------

    def read_stb(self, session: int) -> Tuple[int, constants.StatusCode]:
        """ViReadSTB equivalent: an ordinary peek that never clears FSR bits."""
        self._require_live(session)
        with self._lock:
            self.stb_peek_count += 1
            word = self.stb_shadow
            self.stb_peek_log.append(
                {"peek_no": self.stb_peek_count, "session": session, "word": word}
            )
            return word, constants.StatusCode.success

    # -- vendor factory status register (read-to-clear) --------------------

    def register_job(
        self,
        source_no: str,
        command_no: str,
        bit: int,
        batch_id: str = "",
        result_value: int = 0,
        result_text: str = "",
    ) -> JobSpec:
        """Register a started batch job and the driver-assigned status bit."""
        with self._lock:
            if source_no in self.jobs:
                raise BatchRackError(f"job source {source_no!r} already registered")
            if command_no in self.command_index:
                raise BatchRackError(f"command {command_no!r} already registered")
            if not 0 <= bit <= 15:
                raise ValueError(f"status bit must be in 0..15, got {bit}")
            spec = JobSpec(
                source_no=source_no,
                command_no=command_no,
                batch_id=batch_id,
                bit=bit,
                result_value=result_value,
                result_text=result_text or f"RESULT-{source_no}",
            )
            self.jobs[source_no] = spec
            self.command_index[command_no] = source_no
            return spec

    def post_notification(
        self,
        arrivals: Sequence[JobSpec | str],
        session: Optional[int] = None,
        *,
        status_word: Optional[int] = None,
    ) -> NotificationRecord:
        """Vendor side: merge several completed jobs into one notification.

        All completion bits are OR-ed into the FSR and a single event is
        queued.  A fresh unique ``seq`` is allocated every call, including
        when the resulting word/bits duplicate an earlier notification.
        """
        with self._lock:
            specs: List[JobSpec] = []
            for arrival in arrivals:
                if isinstance(arrival, JobSpec):
                    specs.append(arrival)
                else:
                    try:
                        specs.append(self.jobs[arrival])
                    except KeyError as exc:
                        raise BatchRackError(
                            f"cannot notify unknown job source {arrival!r}"
                        ) from exc

            seq = self._next_seq
            self._next_seq += 1
            target_session = session if session is not None else self._last_session
            if target_session is None or target_session not in self.sessions:
                raise BatchRackError("no live session to deliver notification to")

            correlations = tuple(
                BitCorrelation(spec.bit, spec.source_no, spec.command_no)
                for spec in specs
            )
            word = (
                status_word
                if status_word is not None
                else sum(1 << spec.bit for spec in specs)
            )

            self.fsr |= word
            self.stb_shadow = 0x40 | (self.fsr & 0xFF)
            for spec in specs:
                self.pending_bits[spec.bit] = (spec.source_no, spec.command_no, seq)

            record = NotificationRecord(
                seq=seq,
                session=target_session,
                status_word=word,
                correlations=correlations,
            )
            self.notification_log.append(record)

            context = _NotificationContext(
                context_id=self._next_context,
                session=target_session,
                record=record,
            )
            self._next_context += 1
            self.contexts[context.context_id] = context
            self.queues[target_session].append(context)
            return record

    def arrive(
        self,
        source_nos: Sequence[str],
        session: Optional[int] = None,
    ) -> NotificationRecord:
        """Convenience wrapper around :meth:`post_notification` by source."""
        return self.post_notification(source_nos, session=session)

    def read_factory_register(
        self,
        session: int,
        *,
        cause: str,
        claim_id: str,
    ) -> FsrRead:
        """Perform the one destructive FSR read-clear for a claim.

        Raises :class:`pyvisa.errors.VisaIOError` with
        ``error_connection_lost`` on a dead session *before* any fetch is
        counted.
        """
        self._require_live(session)
        with self._lock:
            self.fetch_count += 1
            fetch_no = self.fetch_count
            word = self.fsr

            entries: List[FsrEntry] = []
            for bit in sorted(bit for bit in range(16) if word & (1 << bit)):
                pending = self.pending_bits.get(bit)
                if pending is None:
                    entries.append(FsrEntry(bit, f"UNKNOWN-BIT-{bit}", "", -1))
                else:
                    source_no, command_no, seq = pending
                    entries.append(FsrEntry(bit, source_no, command_no, seq))

            self.fetch_log.append(
                {
                    "fetch_no": fetch_no,
                    "session": session,
                    "cause": cause,
                    "claim_id": claim_id,
                    "word": word,
                    "bits": [e.bit for e in entries],
                    "seq": [e.notification_seq for e in entries],
                }
            )

            # Read-to-clear: the group just read is cleared.
            self.fsr = 0
            for entry in entries:
                self.pending_bits.pop(entry.bit, None)
            self.stb_shadow = 0x00

            for entry in entries:
                spec = self.jobs.get(entry.source_no)
                receipt = Receipt(
                    source_no=entry.source_no,
                    command_no=entry.command_no,
                    batch_id=spec.batch_id if spec is not None else "",
                    bit=entry.bit,
                    status_word=word,
                    notification_seq=entry.notification_seq,
                    claim_id=claim_id,
                    fetch_no=fetch_no,
                    result_value=spec.result_value if spec is not None else 0,
                    result_text=spec.result_text if spec is not None else "",
                )
                self.receipt_journal.append(receipt)

            return FsrRead(fetch_no=fetch_no, word=word, entries=tuple(entries))

    def query_receipts(
        self,
        *,
        source_no: Optional[str] = None,
        command_no: Optional[str] = None,
    ) -> Tuple[Receipt, ...]:
        """Non-clearing lookup of device-side read-clear receipts."""
        with self._lock:
            self.receipt_query_count += 1
            self.receipt_query_log.append(
                {
                    "query_no": self.receipt_query_count,
                    "source_no": source_no,
                    "command_no": command_no,
                }
            )
            result = []
            for receipt in self.receipt_journal:
                if source_no is not None and receipt.source_no != source_no:
                    continue
                if command_no is not None and receipt.command_no != command_no:
                    continue
                result.append(receipt)
            return tuple(result)

    def drop_session(self, session: int) -> bool:
        """Simulate an abrupt connection loss for a session."""
        with self._lock:
            state = self.sessions.get(session)
            if state is None:
                return False
            state.alive = False
            for context in self.queues.get(session, ()):
                context.alive = False
            return True

    def reset_factory_register(self) -> None:
        """Simulate a vendor/device reset of the pending status group.

        Used by the deterministic harness when an aborted old session leaves
        stale completion bits that the reopened session must not inherit.
        It clears the FSR without producing read-clear receipts.
        """
        with self._lock:
            self.fsr = 0
            self.stb_shadow = 0x00
            self.pending_bits.clear()

    def last_notification_for_source(
        self, source_no: str
    ) -> Optional[NotificationRecord]:
        """Find the newest notification record carrying a source."""
        with self._lock:
            for record in reversed(self.notification_log):
                if any(corr.source_no == source_no for corr in record.correlations):
                    return record
        return None


# ---------------------------------------------------------------------------
# PyVISA resource subclass
# ---------------------------------------------------------------------------


class BatchRackInstrument(MessageBasedResource):
    """PyVISA message-based instrument with the vendor FSR read-clear.

    The standard PyVISA surface (``read_stb``, ``wait_on_event``,
    ``enable_event``, ``write``, ``close``) is inherited unchanged; only the
    vendor-specific destructive register fetch is added.
    """

    def read_clear_factory_status(
        self, *, cause: str = "claim", claim_id: str = ""
    ) -> FsrRead:
        """Read the factory status register and clear the reported bits."""
        return self.visalib.read_factory_register(  # type: ignore[attr-defined]
            self.session, cause=cause, claim_id=claim_id
        )

    def query_device_receipts(
        self, *, source_no: Optional[str] = None, command_no: Optional[str] = None
    ) -> Tuple[Receipt, ...]:
        """Query the device receipt journal without clearing anything."""
        return self.visalib.query_receipts(  # type: ignore[attr-defined]
            source_no=source_no, command_no=command_no
        )

    def start_batch_command(
        self,
        source_no: str,
        command_no: str,
        bit: int,
        result_value: int = 0,
        batch_id: str = "",
    ) -> str:
        """Issue the original batch-start instrument command over PyVISA."""
        message = (
            f"BATCH:START {source_no} {command_no} {bit} "
            f"{result_value} {batch_id}".rstrip()
        )
        self.write(message)
        return message


# ---------------------------------------------------------------------------
# Notification event object
# ---------------------------------------------------------------------------


class NotificationEvent:
    """Coordinator handle wrapping a real PyVISA service-request event.

    The object identity is the driver sequence ``seq``; the wrapped PyVISA
    event context is released through :meth:`close`.  ``close_count`` counts
    how many times the object was closed (the underlying VISA context is
    closed only on the first call).
    """

    def __init__(
        self,
        *,
        library: MemoryRackLibrary,
        pyvisa_event: Any,
        wait_response: Any,
        context_id: int,
        record: NotificationRecord,
        session: int,
    ) -> None:
        self._library = library
        self._pyvisa_event = pyvisa_event
        self._wait_response = wait_response
        self.context_id = context_id
        self.record = record
        self.seq = record.seq
        self.session = session
        self.close_count = 0
        self.close_reasons: List[str] = []
        self._context_released = False

    @property
    def status_word(self) -> int:
        return self.record.status_word

    @property
    def correlations(self) -> Tuple[BitCorrelation, ...]:
        return self.record.correlations

    @property
    def pyvisa_event(self) -> Any:
        """The underlying :class:`pyvisa.events.Event`."""
        return self._pyvisa_event

    @property
    def raw_wait_response(self) -> Any:
        """The underlying :class:`pyvisa.resources.WaitResponse`."""
        return self._wait_response

    def close(self, reason: str = "close") -> int:
        """Close the event object; returns the cumulative close-call count."""
        self.close_count += 1
        self.close_reasons.append(reason)
        if not self._context_released:
            self._context_released = True
            try:
                self._library.close(self.context_id)
            except errors.VisaIOError:
                # Closing an already-lost context must not mask the caller.
                pass
            if self._pyvisa_event is not None:
                self._pyvisa_event.close()
        return self.close_count

    def __repr__(self) -> str:
        return (
            f"<NotificationEvent seq={self.seq} context={self.context_id} "
            f"word=0x{self.status_word:02X} closes={self.close_count}>"
        )


# ---------------------------------------------------------------------------
# Recipient batch watch
# ---------------------------------------------------------------------------


class WatchState(str, Enum):
    WAITING = "waiting"
    DELIVERED = "delivered"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class BatchWatch:
    """A recipient's wait against its own batch manifest(s).

    The watch owns only delivery state.  Cancelling or timing out a watch
    never removes receipts from the duty cache, so reports that already
    arrived stay available for a later source-level re-claim.
    """

    def __init__(
        self,
        watch_id: str,
        recipient: str,
        lists: Dict[str, Sequence[str]],
        ledger: AuditLedger,
    ) -> None:
        self.id = watch_id
        self.recipient = recipient
        self.lists: Dict[str, Tuple[str, ...]] = {
            name: tuple(sources) for name, sources in lists.items()
        }
        self.sources: Tuple[str, ...] = tuple(
            source for sources in self.lists.values() for source in sources
        )
        self._ledger = ledger
        self.state = WatchState.WAITING
        self.reason = ""
        self.results: Dict[str, BatchResult] = {}
        self._condition = threading.Condition()
        ledger.add(
            LedgerKind.WAIT_REGISTERED,
            cause=f"watch:{self.id}",
            recipient=recipient,
            lists={k: list(v) for k, v in self.lists.items()},
            sources=list(self.sources),
        )

    def matches(self, source_no: str) -> bool:
        return source_no in self.sources

    def deliver(self, result: BatchResult) -> bool:
        """Deliver one result if this watch is still waiting."""
        with self._condition:
            if self.state is not WatchState.WAITING:
                return False
            self.results[result.source_no] = result
            self._condition.notify_all()
            if all(source in self.results for source in self.sources):
                self.state = WatchState.DELIVERED
                self._ledger.add(
                    LedgerKind.WAIT_ENDED,
                    cause=f"watch:{self.id}",
                    outcome="delivered",
                    recipient=self.recipient,
                    sources=list(self.results),
                )
            return True

    def expire(self, reason: str = "wait timeout") -> bool:
        """Deterministically expire the wait (used by the fixed-order sample)."""
        with self._condition:
            if self.state is not WatchState.WAITING:
                return False
            self.state = WatchState.TIMED_OUT
            self.reason = reason
            self._condition.notify_all()
            missing = [s for s in self.sources if s not in self.results]
        self._ledger.add(
            LedgerKind.WAIT_ENDED,
            cause=f"watch:{self.id}",
            outcome="timed_out",
            reason=reason,
            missing=missing,
        )
        return True

    def cancel(self, reason: str = "cancelled by recipient") -> bool:
        """Cancel the wait without discarding any arrived batch report."""
        with self._condition:
            if self.state is not WatchState.WAITING:
                return False
            self.state = WatchState.CANCELLED
            self.reason = reason
            self._condition.notify_all()
            missing = [s for s in self.sources if s not in self.results]
        self._ledger.add(
            LedgerKind.WAIT_ENDED,
            cause=f"watch:{self.id}",
            outcome="cancelled",
            reason=reason,
            missing=missing,
        )
        return True

    def wait(self, timeout: Optional[float] = None) -> Dict[str, BatchResult]:
        """Block until all manifest results arrive or the timeout elapses.

        A real wall-clock wait intended for threaded callers; the fixed-order
        sample instead drives :meth:`expire` at the exact scripted gate.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while self.state is WatchState.WAITING:
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.state = WatchState.TIMED_OUT
                    self.reason = f"wait timeout after {timeout}s"
                    missing = [s for s in self.sources if s not in self.results]
                    self._ledger.add(
                        LedgerKind.WAIT_ENDED,
                        cause=f"watch:{self.id}",
                        outcome="timed_out",
                        reason=self.reason,
                        missing=missing,
                    )
                    break
                self._condition.wait(remaining)
            return dict(self.results)


# ---------------------------------------------------------------------------
# Legacy raw listener
# ---------------------------------------------------------------------------


class LegacyRawListener:
    """Old-style listener that only waits on the original PyVISA event.

    It deliberately has no dependency on :class:`BatchRackDuty`: calling
    :meth:`wait_original_event` performs a plain ``wait_on_event`` and never
    reads or clears the factory register.
    """

    def __init__(self, instrument: BatchRackInstrument) -> None:
        self.instrument = instrument

    def wait_original_event(self, timeout_ms: int = 5000) -> Any:
        return self.instrument.wait_on_event(
            constants.EventType.service_request,
            timeout_ms,
            capture_timeout=True,
        )

    @staticmethod
    def close_response(response: Any) -> None:
        """Close the WaitResponse context the way PyVISA expects."""
        context = response.event._context
        visalib = response.event.visalib
        response.event.close()
        if context is not None:
            visalib.close(context)


# ---------------------------------------------------------------------------
# Coordinator / duty
# ---------------------------------------------------------------------------


class BatchRackDuty:
    """Coordinates notification reception, the single read-clear and claims.

    One duty is bound to one open PyVISA session.  Use :meth:`open` to
    create one over a :class:`MemoryRackLibrary`; use :meth:`reopen` after a
    disconnect to obtain a fresh session while keeping the audit ledger and
    the receipt cache.
    """

    def __init__(
        self,
        instrument: BatchRackInstrument,
        ledger: Optional[AuditLedger] = None,
        resource_manager: Any = None,
    ) -> None:
        self.instrument = instrument
        self.lib: MemoryRackLibrary = instrument.visalib  # type: ignore[assignment]
        self.ledger = ledger or AuditLedger()
        self.rm: Any = resource_manager or getattr(
            instrument, "_resource_manager", None
        )
        self.resource_name = getattr(instrument, "_resource_name", "MEM::RACK0::INSTR")
        self.session_id: int = instrument.session
        self.watches: Dict[str, BatchWatch] = {}
        self._receipts: Dict[str, BatchResult] = {}
        self._settled_epochs: Dict[int, ClaimRecord] = {}
        self.pending_verifications: List[PendingVerification] = []
        self._claim_counter = 0
        self._gate = threading.RLock()

    # -- construction / sessions -------------------------------------------

    @classmethod
    def open(
        cls,
        driver: MemoryRackLibrary,
        resource_name: str = "MEM::RACK0::INSTR",
        ledger: Optional[AuditLedger] = None,
    ) -> "BatchRackDuty":
        from pyvisa import ResourceManager

        resource_manager = ResourceManager(driver)
        instrument = cast(
            BatchRackInstrument,
            resource_manager.open_resource(
                resource_name, resource_pyclass=BatchRackInstrument
            ),
        )
        instrument.enable_event(
            constants.EventType.service_request, constants.EventMechanism.queue
        )
        duty = cls(instrument, ledger=ledger, resource_manager=resource_manager)
        duty.ledger.add(
            LedgerKind.SESSION_OPENED,
            cause="open",
            session=duty.session_id,
            resource=resource_name,
        )
        return duty

    def reopen(self, resource_name: Optional[str] = None) -> ReopenReport:
        """Close the current session and open a fresh one on the same driver."""
        name = resource_name or self.resource_name
        old_session = self.session_id
        try:
            self.instrument.close()
        except errors.VisaIOError:
            # The old session may already be dead; cleanup must still proceed.
            pass
        self.ledger.add(LedgerKind.SESSION_CLOSED, cause="reopen", session=old_session)

        instrument = cast(
            BatchRackInstrument,
            self.rm.open_resource(name, resource_pyclass=BatchRackInstrument),
        )
        instrument.enable_event(
            constants.EventType.service_request, constants.EventMechanism.queue
        )
        self.instrument = instrument
        self.session_id = instrument.session
        self.resource_name = name
        self.ledger.add(
            LedgerKind.SESSION_OPENED,
            cause="reopen",
            session=self.session_id,
            old_session=old_session,
        )
        return ReopenReport(
            old_session=old_session,
            new_session=self.session_id,
            resource_name=name,
        )

    def drop_connection(self, reason: str = "connection lost") -> int:
        """Simulate/observe an abrupt link loss on the current session."""
        session = self.session_id
        self.lib.drop_session(session)
        self.ledger.add(
            LedgerKind.DISCONNECT,
            cause=f"disconnect:session-{session}",
            session=session,
            reason=reason,
        )
        return session

    # -- recipient watches --------------------------------------------------

    def watch(
        self,
        watch_id: str,
        recipient: str,
        lists: Dict[str, Sequence[str]],
    ) -> BatchWatch:
        watch = BatchWatch(watch_id, recipient, lists, self.ledger)
        self.watches[watch_id] = watch
        return watch

    # -- event reception ----------------------------------------------------

    def receive_event(self, timeout_ms: int = 5000) -> NotificationEvent:
        """Wait for the next queued PyVISA service-request event.

        This only *receives* the event; it does not claim or read the
        register.
        """
        response = self.instrument.wait_on_event(
            constants.EventType.service_request,
            timeout_ms,
            capture_timeout=True,
        )
        if response.timed_out or response.event._context is None:
            raise BatchWaitTimeout(f"no service-request event within {timeout_ms} ms")
        context_id = response.event._context
        context = self.lib.contexts[context_id]
        event = NotificationEvent(
            library=self.lib,
            pyvisa_event=response.event,
            wait_response=response,
            context_id=context_id,
            record=context.record,
            session=self.session_id,
        )
        self.ledger.add(
            LedgerKind.EVENT_RECEIVED,
            cause=f"event:seq-{event.seq}",
            seq=event.seq,
            context=context_id,
            status_word=event.status_word,
            correlations=[
                (c.bit, c.source_no, c.command_no) for c in event.correlations
            ],
        )
        return event

    def close_event(self, event: NotificationEvent, cause: str) -> int:
        """Close an event object and record the ending with its cause."""
        close_count = event.close(reason=cause)
        self.ledger.add(
            LedgerKind.EVENT_END,
            cause=cause,
            seq=event.seq,
            context=event.context_id,
            close_count=close_count,
            close_reasons=list(event.close_reasons),
        )
        return close_count

    # -- claiming -----------------------------------------------------------

    def _new_claim_id(self) -> str:
        self._claim_counter += 1
        return f"CLM-{self._claim_counter:03d}"

    def claim_event(
        self,
        event: NotificationEvent,
        *,
        claimant: str,
    ) -> ClaimRecord:
        """Claim the notification carried by ``event``.

        The epoch (driver sequence) is read-cleared at most once on this
        session.  A repeated/delayed claim for an already settled epoch -
        including a claim through a stale event object - replays the cached
        receipts and performs no register fetch.
        """
        with self._gate:
            prior = self._settled_epochs.get(event.seq)
            if prior is not None:
                self.ledger.add(
                    LedgerKind.CLAIM_CACHE_HIT,
                    cause=f"claim:{claimant}",
                    seq=event.seq,
                    claimant=claimant,
                    replay_claim=prior.claim_id,
                    performed_fetch=False,
                )
                replay_outcomes = {
                    source: replace(result, served_from_cache=True)
                    for source, result in prior.outcomes.items()
                }
                return ClaimRecord(
                    claim_id=prior.claim_id,
                    epoch_seq=event.seq,
                    claimant=claimant,
                    performed_fetch=False,
                    fetch_no=prior.fetch_no,
                    outcomes=replay_outcomes,
                    delivered_to={},
                    cached_replay=True,
                )

            claim_id = self._new_claim_id()
            cause = f"claim:{claim_id}"
            self.ledger.add(
                LedgerKind.CLAIM_STARTED,
                cause=cause,
                seq=event.seq,
                claimant=claimant,
                event_context=event.context_id,
            )

            try:
                read = self.lib.read_factory_register(
                    self.session_id, cause=cause, claim_id=claim_id
                )
            except errors.VisaIOError as exc:
                if exc.error_code == constants.StatusCode.error_connection_lost:
                    self.ledger.add(
                        LedgerKind.READ_CLEAR_FAILED,
                        cause=cause,
                        seq=event.seq,
                        session=self.session_id,
                        error="connection_lost",
                    )
                    raise BatchDisconnected(
                        "factory register read-clear failed: session lost",
                        session=self.session_id,
                        event=event,
                        claim_id=claim_id,
                    ) from exc
                raise

            outcomes: Dict[str, BatchResult] = {}
            for entry in read.entries:
                spec = self.lib.jobs.get(entry.source_no)
                result = BatchResult(
                    source_no=entry.source_no,
                    command_no=entry.command_no,
                    batch_id=spec.batch_id if spec is not None else None,
                    status_word=read.word,
                    bit=entry.bit,
                    notification_seq=entry.notification_seq,
                    claim_id=claim_id,
                    fetch_no=read.fetch_no,
                    value=spec.result_value if spec is not None else 0,
                    text=spec.result_text if spec is not None else "",
                )
                outcomes[result.source_no] = result
                self._receipts[result.source_no] = result

            # Record the external read-clear before fan-out so the ledger
            # order matches the physical operation order.
            self.ledger.add(
                LedgerKind.READ_CLEAR,
                cause=cause,
                seq=event.seq,
                fetch_no=read.fetch_no,
                word=f"0x{read.word:02X}",
                sources=list(outcomes),
                bits=[entry.bit for entry in read.entries],
            )

            delivered_to = self._fan_out(outcomes, claim_id)

            record = ClaimRecord(
                claim_id=claim_id,
                epoch_seq=event.seq,
                claimant=claimant,
                performed_fetch=True,
                fetch_no=read.fetch_no,
                outcomes=outcomes,
                delivered_to=delivered_to,
            )
            self._settled_epochs[event.seq] = record
            return record

    def claim_source(
        self,
        source_no: str,
        *,
        claimant: str,
    ) -> BatchResult:
        """Re-claim one original batch by source number.

        Serves the cached read-clear receipt without any new register fetch.
        Raises :class:`BatchResultUnavailable` if the source was never
        read-cleared on this duty.
        """
        result = self._receipts.get(source_no)
        if result is None:
            raise BatchResultUnavailable(
                f"no cached receipt for source {source_no!r}; "
                "a fresh notification/read-clear is required"
            )
        cached = replace(result, served_from_cache=True)
        self.ledger.add(
            LedgerKind.CLAIM_CACHE_HIT,
            cause=f"claim-source:{claimant}",
            source=source_no,
            seq=result.notification_seq,
            original_claim=result.claim_id,
            fetch_no=result.fetch_no,
        )
        return cached

    def _fan_out(
        self,
        outcomes: Dict[str, BatchResult],
        claim_id: str,
    ) -> Dict[str, List[str]]:
        delivered: Dict[str, List[str]] = {}
        for watch in self.watches.values():
            for source_no, result in outcomes.items():
                if watch.matches(source_no) and watch.deliver(result):
                    delivered.setdefault(watch.id, []).append(source_no)
                    self.ledger.add(
                        LedgerKind.RESULT_DELIVERED,
                        cause=f"claim:{claim_id}",
                        watch=watch.id,
                        recipient=watch.recipient,
                        source=source_no,
                    )
        return delivered

    # -- reconnect reconciliation ------------------------------------------

    def reconcile(self, old_sources: Sequence[str]) -> Reconciliation:
        """Reconcile old batches against device receipts on the new session.

        Batches whose read-clear receipt is still queryable on the device are
        adopted from the journal.  Batches with no device receipt (for
        example an event received but the read-clear never sent because the
        link dropped) are marked 待核 (pending verification).
        """
        old_session = self._previous_session or self.session_id
        receipts = self.lib.query_receipts()
        self.ledger.add(
            LedgerKind.RECEIPT_QUERY,
            cause="reopen-reconcile",
            session=self.session_id,
            count=len(receipts),
            query_count=self.lib.receipt_query_count,
        )
        by_source = {receipt.source_no: receipt for receipt in receipts}

        adopted: List[ReconciledItem] = []
        pending: List[PendingVerification] = []
        for source_no in old_sources:
            receipt = by_source.get(source_no)
            if receipt is not None:
                result = BatchResult(
                    source_no=receipt.source_no,
                    command_no=receipt.command_no,
                    batch_id=receipt.batch_id or None,
                    status_word=receipt.status_word,
                    bit=receipt.bit,
                    notification_seq=receipt.notification_seq,
                    claim_id=receipt.claim_id,
                    fetch_no=receipt.fetch_no,
                    value=receipt.result_value,
                    text=receipt.result_text,
                )
                self._receipts.setdefault(source_no, result)
                adopted_item = ReconciledItem(
                    source_no=receipt.source_no,
                    command_no=receipt.command_no,
                    status_word=receipt.status_word,
                    notification_seq=receipt.notification_seq,
                    claim_id=receipt.claim_id,
                    fetch_no=receipt.fetch_no,
                )
                adopted.append(adopted_item)
                self.ledger.add(
                    LedgerKind.RECONCILED,
                    cause="reopen-reconcile",
                    source=source_no,
                    status_word=f"0x{receipt.status_word:02X}",
                    seq=receipt.notification_seq,
                    claim=receipt.claim_id,
                )
            else:
                record = self.lib.last_notification_for_source(source_no)
                pending_item = PendingVerification(
                    source_no=source_no,
                    command_no=record.correlations[0].command_no
                    if record and record.correlations
                    else None,
                    status_word=record.status_word if record else None,
                    notification_seq=record.seq if record else None,
                    new_session=self.session_id,
                    reason="no_old_device_receipt_after_reconnect",
                )
                pending.append(pending_item)
                self.pending_verifications.append(pending_item)
                self.ledger.add(
                    LedgerKind.PENDING_VERIFICATION,
                    cause="reopen-reconcile",
                    source=source_no,
                    last_seq=pending_item.notification_seq,
                    last_status=(
                        f"0x{pending_item.status_word:02X}"
                        if pending_item.status_word is not None
                        else None
                    ),
                    new_session=self.session_id,
                )

        return Reconciliation(
            old_session=old_session,
            new_session=self.session_id,
            device_receipt_count=len(receipts),
            receipt_query_count=self.lib.receipt_query_count,
            adopted=tuple(adopted),
            pending=tuple(pending),
        )

    # -- caller report ------------------------------------------------------

    def caller_report(self) -> Dict[str, Any]:
        """Return the caller-facing source/status report and pending list."""
        return {
            "results": [result.as_dict() for result in self._receipts.values()],
            "pending_verification": [
                {
                    "source_no": item.source_no,
                    "command_no": item.command_no,
                    "status_word": (
                        f"0x{item.status_word:02X}"
                        if item.status_word is not None
                        else None
                    ),
                    "notification_seq": item.notification_seq,
                    "new_session": item.new_session,
                    "reason": item.reason,
                    "verdict": "pending_verification",
                }
                for item in self.pending_verifications
            ],
        }

    @property
    def _previous_session(self) -> Optional[int]:
        opened = [
            e.detail.get("session")
            for e in self.ledger.of_kind(LedgerKind.SESSION_OPENED)
        ]
        return opened[-2] if len(opened) >= 2 else None
