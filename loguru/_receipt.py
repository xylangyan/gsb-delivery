"""Point-in-time delivery receipts for the destinations attached to Loguru.

The module implements a small delivery ledger used to answer a question that
ordinary ``logger.complete()`` cannot answer: *"up to this point in the event
stream, has every event really reached every configured destination, according
to that destination's own filter and write result?"*

Main concepts
-------------

Event identity
    Every received business event gets a monotonic sequence number and a unique
    ``event_id``. Two log calls containing the exact same literal text are two
    distinct events. Re-delivering the same event (same ``event_id``) is
    recognised as a new delivery attempt of the *same* canonical record.

Destinations
    A :class:`Destination` wraps one real writer (a sync callable, a file-like
    object or an async coroutine function) together with its own filter and a
    bounded delivery pipeline (worker thread + bounded queue). Each leg of an
    event at a destination ends in one of the terminal states
    ``delivered``, ``filtered`` or ``failed``; ``deferred`` is an explicit
    back-pressure admission result, never a silent drop.

Receipts
    :meth:`DeliveryTracker.receipt` creates a reusable :class:`Receipt` bound to
    an inclusive sequence range (a point-in-time watermark). It can be waited
    upon from any thread, supports several independent :class:`Waiter` handles
    (one may be cancelled without affecting the others or the receipt itself),
    and can be waited on again after completion to retrieve the same snapshot.

Cross-process
    A :class:`Journal` (append-only JSONL status log) combined with a
    :class:`FileSequence` (cross-process monotonic allocator) lets several
    processes report into a shared :class:`JournalBroker`, which produces the
    same kind of watermark receipt across processes.

The module only depends on the Python standard library and is intentionally
independent from the Loguru handler internals: it can drive its own pipelines
directly, and it also provides thin ``filter`` / ``sink`` adapters so that
ordinary ``logger.add(...)`` calls are observed with their real filters and
write calls.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import queue
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

try:  # POSIX only; the journal locking is best-effort on other platforms.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:  # asyncio.to_thread was added in Python 3.9.
    _asyncio_to_thread = asyncio.to_thread
except AttributeError:  # pragma: no cover - Python 3.8

    async def _asyncio_to_thread(function: Callable[..., Any], *args: Any) -> Any:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, lambda: function(*args))

__all__ = [
    "PENDING",
    "DELIVERED",
    "FILTERED",
    "FAILED",
    "DEFERRED",
    "TERMINAL_STATES",
    "DEFER",
    "BLOCK",
    "RAISE",
    "BackpressurePolicy",
    "DeliveryStatus",
    "BackpressureDeferred",
    "ReceiptCancelled",
    "ReceiptError",
    "EventRecord",
    "LegState",
    "LegOutcome",
    "PendingItem",
    "LegFailure",
    "DestinationReport",
    "ReceiptResult",
    "Admission",
    "EmitResult",
    "Waiter",
    "Receipt",
    "Destination",
    "DeliveryTracker",
    "Journal",
    "FileSequence",
    "JournalBroker",
]

# Delivery states for a single (event, destination) leg.
PENDING = "pending"
DELIVERED = "delivered"
FILTERED = "filtered"
FAILED = "failed"
DEFERRED = "deferred"

TERMINAL_STATES = frozenset((DELIVERED, FILTERED, FAILED))

# Back-pressure policies applied when a destination pipeline is saturated.
DEFER = "defer"  # Return an explicit deferred admission to the caller.
BLOCK = "block"  # Wait for capacity, optionally up to ``block_timeout``.
RAISE = "raise"  # Raise :class:`BackpressureDeferred` at the calling site.

_VALID_POLICIES = frozenset((DEFER, BLOCK, RAISE))


class DeliveryStatus:
    """Namespace for the per-leg delivery state constants."""

    PENDING = PENDING
    DELIVERED = DELIVERED
    FILTERED = FILTERED
    FAILED = FAILED
    DEFERRED = DEFERRED
    TERMINAL_STATES = TERMINAL_STATES


class BackpressurePolicy:
    """Namespace for the back-pressure policy constants."""

    DEFER = DEFER
    BLOCK = BLOCK
    RAISE = RAISE

# Reserved keys injected into ``record["extra"]`` by the Loguru adapter.
RCPT_EVENT_ID_KEY = "_loguru_receipt_event_id"
RCPT_SEQ_KEY = "_loguru_receipt_seq"

_MIB = 1024 * 1024


class ReceiptError(Exception):
    """Base class for receipt subsystem errors."""


class BackpressureDeferred(ReceiptError):
    """Raised (policy ``raise``) or returned as an admission when saturated.

    The event itself has already been recorded by the tracker; only the
    affected destination leg was not admitted. The caller is expected to
    retry the same ``event_id`` once capacity is available.
    """

    def __init__(
        self,
        destination: str,
        event_id: Optional[str],
        *,
        outstanding: int = 0,
        pending_bytes: int = 0,
        reason: str = "destination pipeline saturated",
    ) -> None:
        self.destination = destination
        self.event_id = event_id
        self.outstanding = outstanding
        self.pending_bytes = pending_bytes
        self.reason = reason
        super().__init__(
            "Event %r was explicitly deferred by destination %r: %s "
            "(outstanding=%d, pending_bytes=%d)"
            % (event_id, destination, reason, outstanding, pending_bytes)
        )


class ReceiptCancelled(ReceiptError):
    """Raised by a :class:`Waiter` whose cancellation was requested."""


@dataclass
class EventRecord:
    """The canonical record of one received business event.

    Equal literal text produces different ``EventRecord`` instances unless the
    same ``event_id`` is supplied, in which case the existing record is reused
    and its ``deliveries`` counter is incremented for every re-delivery.
    """

    event_id: str
    seq: int
    message: str
    created_at: float
    pid: int
    process_name: str
    thread_id: int
    extra: Dict[str, Any] = field(default_factory=dict)
    deliveries: int = 1
    redelivered_from: Optional[str] = None
    tracker_id: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "seq": self.seq,
            "message": self.message,
            "created_at": self.created_at,
            "pid": self.pid,
            "process_name": self.process_name,
            "thread_id": self.thread_id,
            "extra": dict(self.extra),
            "deliveries": self.deliveries,
            "redelivered_from": self.redelivered_from,
            "tracker_id": self.tracker_id,
        }


class LegState:
    """Mutable state of one event leg at one destination."""

    __slots__ = (
        "state",
        "attempts",
        "error_type",
        "error_message",
        "traceback",
        "updated_at",
        "detail",
    )

    def __init__(self, state: str = PENDING, detail: str = "") -> None:
        self.state = state
        self.attempts = 0
        self.error_type: Optional[str] = None
        self.error_message: Optional[str] = None
        self.traceback: Optional[str] = None
        self.updated_at = time.time()
        self.detail = detail

    def mark_attempt(self) -> None:
        self.attempts += 1
        self.updated_at = time.time()

    def mark_delivered(self) -> None:
        self.mark_attempt()
        self.state = DELIVERED
        self.error_type = None
        self.error_message = None
        self.traceback = None
        self.detail = ""

    def mark_filtered(self) -> None:
        self.mark_attempt()
        self.state = FILTERED
        self.detail = "rejected by destination filter"

    def mark_failed(self, exc: BaseException, tb: Optional[str] = None) -> None:
        self.mark_attempt()
        self.state = FAILED
        self.error_type = type(exc).__name__
        self.error_message = str(exc)
        self.traceback = tb
        self.detail = ""

    def mark_deferred(self, detail: str) -> None:
        self.state = DEFERRED
        self.detail = detail
        self.updated_at = time.time()

    def as_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "attempts": self.attempts,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "traceback": self.traceback,
            "updated_at": self.updated_at,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PendingItem:
    """An event leg that has not reached a terminal state yet."""

    seq: int
    event_id: Optional[str]
    destination: str
    state: str
    detail: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "destination": self.destination,
            "state": self.state,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class LegFailure:
    """A destination leg whose write (or filter) raised."""

    seq: int
    event_id: Optional[str]
    destination: str
    error_type: str
    error_message: str
    traceback: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "destination": self.destination,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "traceback": self.traceback,
        }


@dataclass
class DestinationReport:
    """Per-destination breakdown of a receipt range."""

    name: str
    counts: Dict[str, int]
    states: Dict[int, str]
    failures: List[LegFailure]

    @property
    def delivered(self) -> int:
        return self.counts.get(DELIVERED, 0)

    @property
    def filtered(self) -> int:
        return self.counts.get(FILTERED, 0)

    @property
    def failed(self) -> int:
        return self.counts.get(FAILED, 0)

    @property
    def pending(self) -> int:
        return self.counts.get(PENDING, 0) + self.counts.get(DEFERRED, 0)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "counts": dict(self.counts),
            "states": {str(seq): state for seq, state in sorted(self.states.items())},
            "failures": [failure.as_dict() for failure in self.failures],
        }


@dataclass
class ReceiptResult:
    """Immutable snapshot of a receipt range at a given moment."""

    receipt_id: str
    name: str
    from_seq: int
    to_seq: int
    complete: bool
    ok: bool
    events: Tuple[EventRecord, ...]
    destinations: Dict[str, DestinationReport]
    pending: Tuple[PendingItem, ...]
    failures: Tuple[LegFailure, ...]
    generated_at: float

    def event_by_id(self, event_id: str) -> Optional[EventRecord]:
        for event in self.events:
            if event.event_id == event_id:
                return event
        return None

    def outcome(
        self, event_id_or_seq: Union[str, int], destination: Optional[str] = None
    ) -> Union[Dict[str, str], str, None]:
        """Return the state of one event (optionally at one destination)."""
        if isinstance(event_id_or_seq, int):
            seq = event_id_or_seq
        else:
            match = next((event for event in self.events if event.event_id == event_id_or_seq), None)
            if match is None:
                return None
            seq = match.seq
        if destination is not None:
            report = self.destinations.get(destination)
            if report is None:
                return None
            return report.states.get(seq)
        return {name: report.states.get(seq, PENDING) for name, report in self.destinations.items()}

    def as_dict(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "name": self.name,
            "from_seq": self.from_seq,
            "to_seq": self.to_seq,
            "complete": self.complete,
            "ok": self.ok,
            "generated_at": self.generated_at,
            "events": [event.as_dict() for event in self.events],
            "destinations": {name: report.as_dict() for name, report in self.destinations.items()},
            "pending": [item.as_dict() for item in self.pending],
            "failures": [failure.as_dict() for failure in self.failures],
        }

    def to_json(self, indent: Optional[int] = 2, ensure_ascii: bool = False) -> str:
        return json.dumps(self.as_dict(), indent=indent, ensure_ascii=ensure_ascii, default=str)

    def report(self) -> str:
        """Human-readable report that keeps queued and landed states separate."""
        lines = [
            "Receipt %s [%d..%d] complete=%s ok=%s"
            % (self.name, self.from_seq, self.to_seq, self.complete, self.ok)
        ]
        for name, report in self.destinations.items():
            lines.append(
                "  - destination %-12s delivered=%d filtered=%d failed=%d pending/deferred=%d"
                % (name, report.delivered, report.filtered, report.failed, report.pending)
            )
            for failure in report.failures:
                lines.append(
                    "      FAILED seq=%s event=%s %s: %s"
                    % (failure.seq, failure.event_id, failure.error_type, failure.error_message)
                )
        for item in self.pending:
            lines.append(
                "  - PENDING seq=%s event=%s destination=%s state=%s %s"
                % (item.seq, item.event_id, item.destination, item.state, item.detail)
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class Admission:
    """Admission decision for one destination leg of an emitted event."""

    destination: str
    state: str  # one of PENDING (admitted/queued), FILTERED, DEFERRED

    @property
    def accepted(self) -> bool:
        return self.state == PENDING


@dataclass
class EmitResult:
    """Result of :meth:`DeliveryTracker.emit`."""

    event: EventRecord
    admissions: Dict[str, Admission]
    redelivered: bool = False

    @property
    def deferred(self) -> Dict[str, Admission]:
        return {name: admission for name, admission in self.admissions.items() if admission.state == DEFERRED}

    @property
    def filtered(self) -> Dict[str, Admission]:
        return {name: admission for name, admission in self.admissions.items() if admission.state == FILTERED}

    @property
    def accepted_destinations(self) -> List[str]:
        return [name for name, admission in self.admissions.items() if admission.accepted]


class Waiter:
    """An independent, cancellable waiter on a :class:`Receipt`.

    Cancelling a waiter only wakes that waiter with
    :class:`ReceiptCancelled`; the receipt, its other waiters and the underlying
    delivery progress are unaffected.
    """

    def __init__(self, receipt: "Receipt") -> None:
        self._receipt = receipt
        self._cancel_event = threading.Event()

    def wait(self, timeout: Optional[float] = None) -> ReceiptResult:
        return self._receipt.wait(timeout=timeout, cancel_token=self._cancel_event)

    def cancel(self) -> None:
        self._cancel_event.set()
        self._receipt._notify()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()


class Receipt:
    """A waitable acknowledgement for an inclusive sequence range.

    A receipt is created by :meth:`DeliveryTracker.receipt` and remains valid
    after completion: repeated :meth:`wait` calls return the same final
    :class:`ReceiptResult`.
    """

    def __init__(
        self,
        tracker: "DeliveryTracker",
        *,
        from_seq: int,
        to_seq: int,
        dest_names: Sequence[str],
        name: str = "",
    ) -> None:
        self._tracker = tracker
        self.from_seq = int(from_seq)
        self.to_seq = int(to_seq)
        self.dest_names: Tuple[str, ...] = tuple(dest_names)
        self.name = name or "receipt-%d-%d" % (self.from_seq, self.to_seq)
        self.receipt_id = uuid.uuid4().hex
        self._cond = threading.Condition()
        self._done = False
        self._result: Optional[ReceiptResult] = None
        self._pending_pairs: set = set()
        self._tracker._register_receipt(self)

    def wait(
        self,
        timeout: Optional[float] = None,
        *,
        cancel_token: Optional[threading.Event] = None,
    ) -> ReceiptResult:
        """Wait until the range is fully acknowledged or ``timeout`` elapses.

        On timeout the current partial :class:`ReceiptResult` (with
        ``complete=False``) is returned. If ``cancel_token`` is set while
        waiting, :class:`ReceiptCancelled` is raised.
        """
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            with self._cond:
                if self._done:
                    assert self._result is not None
                    return self._result
                if cancel_token is not None and cancel_token.is_set():
                    raise ReceiptCancelled("Waiter for receipt %r was cancelled" % self.name)
                remaining = None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                self._cond.wait(remaining)
                if self._done:
                    assert self._result is not None
                    return self._result
                if cancel_token is not None and cancel_token.is_set():
                    raise ReceiptCancelled("Waiter for receipt %r was cancelled" % self.name)
                if deadline is not None and time.monotonic() >= deadline:
                    break
        return self._tracker.build_result(self)

    async def wait_async(self, timeout: Optional[float] = None) -> ReceiptResult:
        """Asynchronous variant of :meth:`wait` (runs the blocking wait in a thread)."""
        return await _asyncio_to_thread(self.wait, timeout)

    def waiter(self) -> Waiter:
        """Create an independent :class:`Waiter` handle for this receipt."""
        return Waiter(self)

    def snapshot(self) -> ReceiptResult:
        """Return the current (possibly incomplete) snapshot without waiting."""
        if self._done and self._result is not None:
            return self._result
        return self._tracker.build_result(self)

    @property
    def done(self) -> bool:
        return self._done

    @property
    def result(self) -> Optional[ReceiptResult]:
        return self._result

    def close(self) -> None:
        """Release the range pin held by this receipt (does not cancel delivery)."""
        self._tracker._unregister_receipt(self)

    def _notify(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def _complete(self, result: ReceiptResult) -> None:
        self._result = result
        self._done = True
        self._pending_pairs.clear()
        self._notify()

    def __repr__(self) -> str:
        return "<Receipt %s [%d..%d] destinations=%s done=%s>" % (
            self.name,
            self.from_seq,
            self.to_seq,
            ",".join(self.dest_names),
            self._done,
        )


class _Job:
    __slots__ = ("seq", "event_id", "text", "size", "attempt")

    def __init__(self, seq: int, event_id: str, text: str, size: int, attempt: int) -> None:
        self.seq = seq
        self.event_id = event_id
        self.text = text
        self.size = size
        self.attempt = attempt


_STOP_JOB = object()


class Destination:
    """One named destination with its filter, writer and bounded pipeline."""

    def __init__(
        self,
        tracker: "DeliveryTracker",
        name: str,
        writer: Any,
        filter_func: Optional[Callable[[Dict[str, Any]], bool]],
        levelno: int,
        max_pending_items: int,
        max_pending_bytes: int,
        policy: str,
        block_timeout: Optional[float],
        concurrency: int,
    ) -> None:
        self._tracker = tracker
        self.name = name
        self._writer = writer
        self._filter = filter_func
        self.levelno = levelno
        self.max_pending_items = max(1, int(max_pending_items))
        self.max_pending_bytes = max(1, int(max_pending_bytes))
        self.policy = policy
        self.block_timeout = block_timeout
        self.concurrency = max(1, int(concurrency))

        self.is_async = inspect.iscoroutinefunction(writer) or inspect.iscoroutinefunction(
            getattr(writer, "__call__", None)
        )
        self._write_callable: Optional[Callable[[str], Any]]
        if self.is_async:
            self._write_callable = None
        elif hasattr(writer, "write") and callable(getattr(writer, "write")):
            self._write_callable = writer.write
            self._flush = callable(getattr(writer, "flush", None))
        elif callable(writer):
            self._write_callable = writer
            self._flush = False
        else:
            raise TypeError(
                "Destination %r writer must be a callable, a file-like object with "
                "a write() method or a coroutine function, got %r" % (name, type(writer))
            )

        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=self.max_pending_items)
        self._admit_cond = threading.Condition()
        self._drain_cond = threading.Condition()
        self._pending_bytes = 0
        self._outstanding = 0
        self._active = 0
        self._slots = threading.Semaphore(self.concurrency)
        self._stop_event = threading.Event()
        self._backpressure_event = threading.Event()
        self._worker = threading.Thread(
            target=self._worker_loop, name="loguru-receipt-dest-%s" % name, daemon=True
        )

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._loop_ready = threading.Event()
        if self.is_async:
            self._loop_thread = threading.Thread(
                target=self._loop_main, name="loguru-receipt-async-%s" % name, daemon=True
            )
            self._loop_thread.start()
            if not self._loop_ready.wait(timeout=5.0):  # pragma: no cover - defensive
                raise RuntimeError("Could not start async event loop for destination %r" % name)

        self._worker.start()

    # -- admission ---------------------------------------------------------

    def admit(self, job: _Job) -> bool:
        """Apply the bounded budget and enqueue ``job``.

        Returns ``True`` when admitted, ``False`` when explicitly deferred
        under the ``defer``/timed-out ``block`` policy. Raises
        :class:`BackpressureDeferred` under the ``raise`` policy.
        """
        with self._admit_cond:
            while True:
                if (
                    self._outstanding < self.max_pending_items
                    and self._pending_bytes + job.size <= self.max_pending_bytes
                ):
                    self._outstanding += 1
                    self._pending_bytes += job.size
                    break
                if self.policy == RAISE:
                    raise BackpressureDeferred(
                        self.name,
                        job.event_id,
                        outstanding=self._outstanding,
                        pending_bytes=self._pending_bytes,
                    )
                if self.policy == DEFER:
                    return False
                if not self._admit_cond.wait(timeout=self.block_timeout):
                    if self.block_timeout is not None:
                        return False
            self._queue.put_nowait(job)
        return True

    def release(self, job: _Job) -> None:
        with self._admit_cond:
            self._outstanding = max(0, self._outstanding - 1)
            self._pending_bytes = max(0, self._pending_bytes - job.size)
            self._admit_cond.notify_all()
        with self._drain_cond:
            self._active = max(0, self._active - 1)
            self._drain_cond.notify_all()

    def backpressure_event(self) -> threading.Event:
        """Event set whenever an admission is deferred (for monitoring)."""
        return self._backpressure_event

    # -- worker ------------------------------------------------------------

    def _loop_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()

    def _worker_loop(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=0.05)
            except queue.Empty:
                if self._stop_event.is_set() and self._queue.empty():
                    continue
                continue
            if job is _STOP_JOB:
                self._queue.task_done()
                break
            with self._drain_cond:
                self._active += 1
            self._slots.acquire()
            if self.is_async:
                self._submit_async(job)
            else:
                try:
                    self._write_sync(job)
                except Exception as exc:  # noqa: BLE001 - reported into ledger
                    self._tracker._report_terminal(self, job, FAILED, exc=exc)
                else:
                    self._tracker._report_terminal(self, job, DELIVERED)
                finally:
                    self._slots.release()
                    self.release(job)
                self._queue.task_done()

    def _write_sync(self, job: _Job) -> None:
        assert self._write_callable is not None
        self._write_callable(job.text)
        if self._flush:
            flush = getattr(self._writer, "flush", None)
            if callable(flush):
                flush()

    def _submit_async(self, job: _Job) -> None:
        assert self._loop is not None

        async def runner() -> None:
            try:
                coroutine = self._writer(job.text)
                await coroutine
            except Exception as exc:  # noqa: BLE001 - reported into ledger
                self._tracker._report_terminal(self, job, FAILED, exc=exc)
            else:
                self._tracker._report_terminal(self, job, DELIVERED)
            finally:
                self._slots.release()
                self.release(job)

        future = asyncio.run_coroutine_threadsafe(runner(), self._loop)
        # The concurrent future is only used to surface scheduling errors; the
        # runner reports completion itself after the real coroutine settles.
        future.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
        self._queue.task_done()

    def shutdown(self, timeout: Optional[float] = 30.0) -> None:
        self._stop_event.set()
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._drain_cond:
            while self._active > 0:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._drain_cond.wait(remaining)
        try:
            self._queue.put_nowait(_STOP_JOB)
        except queue.Full:
            pass
        self._worker.join(timeout)
        if self._loop is not None and self._loop_thread is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout)


class DeliveryTracker:
    """Coordinate event identity, per-destination delivery and watermark receipts.

    Parameters
    ----------
    name
        Human-readable tracker name (also used in generated event ids).
    max_pending_items / max_pending_bytes
        Default bounded pipeline budget per destination. A saturated
        destination applies its ``backpressure`` policy instead of growing
        unbounded queues.
    max_events
        Maximum number of canonical event records kept in the hot registry.
        Oldest events outside an active receipt pin are evicted together with
        their leg states. ``None`` keeps everything.
    backpressure
        Default policy for saturated destinations: ``"defer"`` (explicit
        :class:`Admission`), ``"block"`` or ``"raise"``.
    block_timeout
        Maximum time ``"block"`` waits for capacity before deferring.
    journal / seq_allocator
        Optional cross-process :class:`Journal` and :class:`FileSequence`.
    """

    def __init__(
        self,
        *,
        name: str = "delivery-tracker",
        max_pending_items: int = 4096,
        max_pending_bytes: int = 16 * _MIB,
        max_events: Optional[int] = 65536,
        backpressure: str = DEFER,
        block_timeout: Optional[float] = None,
        journal: Optional["Journal"] = None,
        seq_allocator: Optional[Any] = None,
    ) -> None:
        if backpressure not in _VALID_POLICIES:
            raise ValueError("Invalid backpressure policy: %r" % (backpressure,))
        self.name = name
        self.tracker_id = uuid.uuid4().hex[:10]
        self._default_max_items = max_pending_items
        self._default_max_bytes = max_pending_bytes
        self._max_events = max_events
        self._default_policy = backpressure
        self._block_timeout = block_timeout
        self._journal = journal
        self._seq_allocator = seq_allocator

        self._lock = threading.RLock()
        self._events: Dict[int, EventRecord] = {}
        self._id_index: Dict[str, int] = {}
        self._legs: Dict[int, Dict[str, LegState]] = {}
        self._destinations: Dict[str, Destination] = {}
        self._receipts: List[Receipt] = []
        self._pins: List[Tuple[int, int, str]] = []
        self._local_seq = 0
        self._closed = False
        self._deferred_count = 0

    # ------------------------------------------------------------------ setup

    def add_destination(
        self,
        name: str,
        writer: Any,
        *,
        filter: Optional[Callable[[Dict[str, Any]], bool]] = None,
        level: Union[int, str] = 0,
        max_pending_items: Optional[int] = None,
        max_pending_bytes: Optional[int] = None,
        backpressure: Optional[str] = None,
        block_timeout: Optional[float] = None,
        concurrency: int = 64,
    ) -> Destination:
        """Register a named destination with its writer and optional filter."""
        if self._closed:
            raise ReceiptError("Tracker %r is closed" % self.name)
        if name in self._destinations:
            raise ValueError("Destination %r already registered" % name)
        levelno = self._resolve_level(level)
        policy = backpressure or self._default_policy
        destination = Destination(
            tracker=self,
            name=name,
            writer=writer,
            filter_func=filter,
            levelno=levelno,
            max_pending_items=self._default_max_items if max_pending_items is None else max_pending_items,
            max_pending_bytes=self._default_max_bytes if max_pending_bytes is None else max_pending_bytes,
            policy=policy,
            block_timeout=self._block_timeout if block_timeout is None else block_timeout,
            concurrency=concurrency,
        )
        with self._lock:
            self._destinations[name] = destination
        return destination

    def destination(self, name: str) -> Destination:
        with self._lock:
            return self._destinations[name]

    @property
    def destination_names(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(self._destinations)

    def attach_logger(
        self,
        logger: Any,
        *,
        format: str = "{message}",
        level: Union[int, str] = "DEBUG",
        enqueue: bool = False,
        **add_kwargs: Any,
    ) -> List[int]:
        """Attach one Loguru handler per registered destination.

        The handlers use the destination's own filter and tracked sink, so the
        receipt ledger observes the real Loguru filter decision and the real
        write completion (including asynchronous sinks driven by the
        destination pipeline). A record patcher stamps every log record with a
        tracker event identity unless the caller already bound one.
        """
        handler_ids: List[int] = []
        with self._lock:
            destinations = list(self._destinations.values())
        for destination in destinations:
            tracked_filter = _TrackedFilter(self, destination.name)
            tracked_sink = _TrackedSink(self, destination.name)
            handler_id = logger.add(
                tracked_sink,
                filter=tracked_filter,
                format=format,
                level=level if destination.levelno == 0 else destination.levelno,
                enqueue=enqueue,
                catch=False,
                **add_kwargs,
            )
            handler_ids.append(handler_id)
        self._install_stamp_patcher(logger)
        return handler_ids

    def _install_stamp_patcher(self, logger: Any) -> None:
        core = logger._core
        existing = getattr(core, "patcher", None)

        def stamp(record: Dict[str, Any]) -> None:
            if existing is not None:
                try:
                    existing(record)
                except Exception:  # noqa: BLE001 - never break logging setup
                    pass
            self._stamp_record(record)

        with core.lock:
            core.patcher = stamp

    def _stamp_record(self, record: Dict[str, Any]) -> None:
        extra = record.setdefault("extra", {})
        explicit_id = extra.get(RCPT_EVENT_ID_KEY)
        message = record.get("message", "")
        clean_extra = {
            key: value
            for key, value in extra.items()
            if key not in (RCPT_EVENT_ID_KEY, RCPT_SEQ_KEY)
        }
        event = self._register(
            message=message,
            event_id=explicit_id if isinstance(explicit_id, str) and explicit_id else None,
            extra=clean_extra,
            pid=os.getpid(),
            process_name=getattr(record.get("process"), "name", "") or "",
            thread_id=getattr(record.get("thread"), "id", threading.get_ident()),
        )
        extra[RCPT_EVENT_ID_KEY] = event.event_id
        extra[RCPT_SEQ_KEY] = event.seq

    # ------------------------------------------------------------- ingestion

    def mark(self) -> int:
        """Return the current high-water sequence (a point-in-time marker)."""
        with self._lock:
            return max(self._events.keys(), default=0)

    def emit(
        self,
        message: str,
        *,
        event_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
        level: Union[int, str] = 0,
        destinations: Optional[Sequence[str]] = None,
    ) -> EmitResult:
        """Register a business event and drive every (or selected) destination.

        This is the tracker-native entry point. It applies each destination's
        filter and bounded pipeline directly. For Loguru-native logging use
        :meth:`attach_logger` and call ``logger.info`` (optionally with
        ``logger.bind(_loguru_receipt_event_id=...)`` for redelivery).
        """
        event = self._register(
            message=str(message),
            event_id=event_id,
            extra=dict(extra or {}),
            pid=os.getpid(),
            process_name=threading.current_process().name if hasattr(threading, "current_process") else "",
            thread_id=threading.get_ident(),
        )
        redelivered = event.deliveries > 1
        target_names = self._select_destination_names(destinations)
        event_levelno = self._resolve_level(level) if level else 20
        record = self._business_record(event, event_levelno)
        admissions: Dict[str, Admission] = {}
        for name in target_names:
            destination = self._destinations[name]
            if event_levelno < destination.levelno:
                self._report_terminal_by_name(name, event.seq, event.event_id, FILTERED)
                admissions[name] = Admission(name, FILTERED)
                continue
            if not self._passes_filter(destination, record):
                self._report_terminal_by_name(name, event.seq, event.event_id, FILTERED)
                admissions[name] = Admission(name, FILTERED)
                continue
            job = _Job(
                seq=event.seq,
                event_id=event.event_id,
                text=event.message,
                size=len(event.message.encode("utf-8")),
                attempt=event.deliveries,
            )
            self._set_leg_state(name, event.seq, event.event_id, PENDING, detail="queued")
            try:
                admitted = destination.admit(job)
            except BackpressureDeferred as exc:
                self._note_deferred(name, event, "policy=raise: %s" % exc.reason)
                admissions[name] = Admission(name, DEFERRED)
                exc.event_record = event  # type: ignore[attr-defined]
                raise
            if not admitted:
                self._note_deferred(name, event, "destination pipeline saturated")
                admissions[name] = Admission(name, DEFERRED)
                continue
            admissions[name] = Admission(name, PENDING)
        return EmitResult(event=event, admissions=admissions, redelivered=redelivered)

    def try_emit(self, *args: Any, **kwargs: Any) -> EmitResult:
        """Like :meth:`emit`, but converts ``raise``-policy deferrals into a result."""
        try:
            return self.emit(*args, **kwargs)
        except BackpressureDeferred as exc:
            event = getattr(exc, "event_record", None)
            if event is None and exc.event_id is not None:
                event = self._find_event_by_id(exc.event_id)
            if event is None:
                raise
            names = self._select_destination_names(kwargs.get("destinations"))
            admissions = {}
            for name in names:
                leg = self._leg_state(name, event.seq)
                state = leg.state if leg is not None else DEFERRED
                admissions[name] = Admission(name, state if state in (PENDING, FILTERED, DEFERRED) else PENDING)
            return EmitResult(event=event, admissions=admissions, redelivered=event.deliveries > 1)

    def redeliver(
        self,
        event_id: str,
        *,
        destinations: Optional[Sequence[str]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> EmitResult:
        """Re-drive an existing event identity (same redelivery)."""
        event = self._find_event_by_id(event_id)
        if event is None:
            raise KeyError("Unknown event_id: %r" % event_id)
        return self.emit(event.message, event_id=event_id, extra=extra or dict(event.extra), destinations=destinations)

    def deferred_items(self) -> List[Tuple[int, str, str]]:
        """Return currently deferred legs as ``(seq, event_id, destination)``."""
        with self._lock:
            items: List[Tuple[int, str, str]] = []
            for seq, legs in self._legs.items():
                event = self._events.get(seq)
                event_id = event.event_id if event is not None else None
                for name, leg in legs.items():
                    if leg.state == DEFERRED:
                        items.append((seq, event_id or str(seq), name))
            return items

    def retry_deferred(self, *, destinations: Optional[Sequence[str]] = None) -> List[EmitResult]:
        """Re-drive events whose legs are currently deferred (explicit retry).

        Under the non-blocking ``defer`` policy a retry burst can itself be
        deferred again if the pipeline is still saturated; call
        :meth:`deferred_items` and repeat once capacity drains, or use a
        destination configured with ``backpressure="block"`` for retries.
        """
        with self._lock:
            deferred = [
                (seq, name)
                for seq, legs in self._legs.items()
                for name, leg in legs.items()
                if leg.state == DEFERRED
            ]
        results: List[EmitResult] = []
        for seq, name in deferred:
            if destinations is not None and name not in destinations:
                continue
            event = self._events.get(seq)
            if event is None:
                continue
            results.append(self.redeliver(event.event_id, destinations=[name]))
        return results

    # ------------------------------------------------------------- receipts

    def receipt(
        self,
        up_to: Optional[Union[int, EventRecord, Receipt, "ReceiptToken"]] = None,
        *,
        from_seq: int = 1,
        destinations: Optional[Sequence[str]] = None,
        name: str = "",
    ) -> Receipt:
        """Create a reusable watermark receipt for ``[from_seq, up_to]``.

        ``up_to`` may be an integer sequence, an :class:`EventRecord`, or a
        marker returned by :meth:`mark`. When ``None`` it defaults to the
        current high-water sequence.
        """
        to_seq = self._resolve_watermark(up_to)
        names = self._select_destination_names(destinations)
        return Receipt(
            self, from_seq=from_seq, to_seq=to_seq, dest_names=names, name=name
        )

    def wait_for(
        self,
        up_to: Optional[Union[int, EventRecord, Receipt, "ReceiptToken"]] = None,
        *,
        timeout: Optional[float] = None,
        from_seq: int = 1,
        destinations: Optional[Sequence[str]] = None,
    ) -> ReceiptResult:
        """Convenience: create a receipt and wait for it once."""
        return self.receipt(up_to, from_seq=from_seq, destinations=destinations).wait(timeout=timeout)

    def build_result(self, receipt: Receipt) -> ReceiptResult:
        with self._lock:
            return self._build_result_locked(receipt)

    def snapshot(self, *, up_to: Optional[int] = None, destinations: Optional[Sequence[str]] = None) -> ReceiptResult:
        """Build a one-off snapshot without registering a reusable receipt."""
        to_seq = self._resolve_watermark(up_to)
        names = self._select_destination_names(destinations)
        transient = Receipt.__new__(Receipt)
        transient._tracker = self
        transient.from_seq = 1
        transient.to_seq = to_seq
        transient.dest_names = tuple(names)
        transient.name = "snapshot-%d" % to_seq
        transient.receipt_id = uuid.uuid4().hex
        return self.build_result(transient)

    # ------------------------------------------------------------- lifecycle

    def close(self, timeout: Optional[float] = 30.0) -> None:
        """Stop all destination pipelines after letting in-flight jobs settle."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            destinations = list(self._destinations.values())
        for destination in destinations:
            destination.shutdown(timeout=timeout)

    def __enter__(self) -> "DeliveryTracker":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------- internals

    def _resolve_level(self, level: Union[int, str]) -> int:
        if isinstance(level, int):
            return level
        if isinstance(level, str):
            names = {
                "TRACE": 5,
                "DEBUG": 10,
                "INFO": 20,
                "SUCCESS": 25,
                "WARNING": 30,
                "ERROR": 40,
                "CRITICAL": 50,
            }
            try:
                return names[level.upper()]
            except KeyError:
                raise ValueError("Unknown level: %r" % level) from None
        raise TypeError("Invalid level: %r" % (level,))

    def _resolve_watermark(self, up_to: Any) -> int:
        if up_to is None:
            return self.mark()
        if isinstance(up_to, bool):
            return int(up_to)
        if isinstance(up_to, int):
            return up_to
        if isinstance(up_to, EventRecord):
            return up_to.seq
        if isinstance(up_to, Receipt):
            return up_to.to_seq
        seq = getattr(up_to, "seq", None)
        if isinstance(seq, int):
            return seq
        raise TypeError("Invalid watermark: %r" % (up_to,))

    def _select_destination_names(self, destinations: Optional[Sequence[str]]) -> List[str]:
        with self._lock:
            if destinations is None:
                return list(self._destinations)
            names = list(destinations)
            unknown = [name for name in names if name not in self._destinations]
            if unknown:
                raise KeyError("Unknown destination(s): %s" % ", ".join(map(repr, unknown)))
            return names

    def _business_record(self, event: EventRecord, levelno: int) -> Dict[str, Any]:
        return {
            "message": event.message,
            "template": event.message,
            "extra": dict(event.extra),
            "level": {"name": "INFO" if levelno == 20 else str(levelno), "no": levelno},
            "process": {"id": event.pid, "name": event.process_name},
            "thread": {"id": event.thread_id, "name": ""},
            "time": None,
        }

    @staticmethod
    def _passes_filter(destination: Destination, record: Dict[str, Any]) -> bool:
        if destination._filter is None:
            return True
        try:
            return bool(destination._filter(record))
        except Exception:  # noqa: BLE001 - a failing filter is an observable leg failure
            return False

    def _register(
        self,
        *,
        message: str,
        event_id: Optional[str],
        extra: Dict[str, Any],
        pid: int,
        process_name: str,
        thread_id: int,
    ) -> EventRecord:
        with self._lock:
            if event_id is not None and event_id in self._id_index:
                seq = self._id_index[event_id]
                event = self._events[seq]
                event.deliveries += 1
                if extra:
                    event.extra.update(extra)
                self._journal_append(
                    {
                        "kind": "redelivery",
                        "tracker": self.tracker_id,
                        "pid": pid,
                        "seq": seq,
                        "event_id": event.event_id,
                        "deliveries": event.deliveries,
                        "message": message,
                    }
                )
                return event
            if self._seq_allocator is not None:
                seq = int(self._seq_allocator.next())
            else:
                self._local_seq += 1
                seq = self._local_seq
            if event_id is None:
                event_id = "%s-%x-%s-%d" % (
                    self.tracker_id,
                    pid & 0xFFFFFFFF,
                    uuid.uuid4().hex[:8],
                    seq,
                )
            event = EventRecord(
                event_id=event_id,
                seq=seq,
                message=message,
                created_at=time.time(),
                pid=pid,
                process_name=process_name,
                thread_id=thread_id,
                extra=dict(extra or {}),
                tracker_id=self.tracker_id,
            )
            self._events[seq] = event
            self._id_index[event_id] = seq
            self._journal_append(
                {
                    "kind": "event",
                    "tracker": self.tracker_id,
                    "pid": pid,
                    "process": process_name,
                    "seq": seq,
                    "event_id": event_id,
                    "message": message,
                    "extra": event.extra,
                }
            )
            self._evict_locked()
            return event

    def _was_redelivery(self, event: EventRecord) -> bool:
        return event.deliveries > 1

    def _find_event_by_id(self, event_id: str) -> Optional[EventRecord]:
        with self._lock:
            seq = self._id_index.get(event_id)
            return self._events.get(seq) if seq is not None else None

    def _leg_state(self, name: str, seq: int) -> Optional[LegState]:
        with self._lock:
            return self._legs.get(seq, {}).get(name)

    def _set_leg_state(
        self, name: str, seq: int, event_id: str, state: str, *, detail: str = ""
    ) -> LegState:
        with self._lock:
            legs = self._legs.setdefault(seq, {})
            leg = legs.get(name)
            if leg is None:
                leg = LegState(state=state, detail=detail)
                legs[name] = leg
            else:
                leg.state = state
                leg.detail = detail
                leg.updated_at = time.time()
            return leg

    def _note_deferred(self, name: str, event: EventRecord, detail: str) -> None:
        with self._lock:
            if event.seq not in self._events:
                return
            legs = self._legs.setdefault(event.seq, {})
            leg = legs.get(name)
            if leg is None:
                leg = LegState()
                legs[name] = leg
            leg.mark_deferred(detail)
            self._deferred_count += 1
            self._journal_append(
                {
                    "kind": "leg",
                    "tracker": self.tracker_id,
                    "pid": os.getpid(),
                    "seq": event.seq,
                    "event_id": event.event_id,
                    "destination": name,
                    "state": DEFERRED,
                    "detail": detail,
                }
            )
        destination = self._destinations.get(name)
        monitor = getattr(destination, "_backpressure_event", None)
        if monitor is not None:
            monitor.set()

    def _report_terminal_by_name(
        self, name: str, seq: int, event_id: str, state: str
    ) -> None:
        with self._lock:
            if seq not in self._events:
                # Event was evicted from the hot registry; no active receipt can
                # reference it (receipt ranges are pinned against eviction).
                return
            legs = self._legs.setdefault(seq, {})
            leg = legs.get(name)
            if leg is None:
                leg = LegState()
                legs[name] = leg
            if state == FILTERED:
                leg.mark_filtered()
            else:
                leg.state = state
            self._journal_append(
                {
                    "kind": "leg",
                    "tracker": self.tracker_id,
                    "pid": os.getpid(),
                    "seq": seq,
                    "event_id": event_id,
                    "destination": name,
                    "state": state,
                    "attempts": leg.attempts,
                }
            )
            self._on_leg_terminal_locked(seq, name)

    def _report_terminal(
        self,
        destination: Destination,
        job: _Job,
        state: str,
        *,
        exc: Optional[BaseException] = None,
    ) -> None:
        tb = None
        if exc is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        with self._lock:
            if job.seq not in self._events:
                # The canonical record was evicted while the job was in flight;
                # its accounting is still released by the worker, but the leg
                # state no longer has any receipt to answer to.
                return
            legs = self._legs.setdefault(job.seq, {})
            leg = legs.get(destination.name)
            if leg is None:
                leg = LegState()
                legs[destination.name] = leg
            if state == DELIVERED:
                leg.mark_delivered()
            elif state == FAILED and exc is not None:
                leg.mark_failed(exc, tb)
            else:
                leg.state = state
            self._journal_append(
                {
                    "kind": "leg",
                    "tracker": self.tracker_id,
                    "pid": os.getpid(),
                    "seq": job.seq,
                    "event_id": job.event_id,
                    "destination": destination.name,
                    "state": state,
                    "attempts": leg.attempts,
                    "error_type": leg.error_type,
                    "error_message": leg.error_message,
                }
            )
            self._on_leg_terminal_locked(job.seq, destination.name)

    def _register_receipt(self, receipt: Receipt) -> None:
        with self._lock:
            self._receipts.append(receipt)
            self._pins.append((receipt.from_seq, receipt.to_seq, receipt.receipt_id))
            pending: set = set()
            for seq in range(receipt.from_seq, receipt.to_seq + 1):
                legs = self._legs.get(seq, {})
                for name in receipt.dest_names:
                    leg = legs.get(name)
                    if leg is None or leg.state not in TERMINAL_STATES:
                        pending.add((seq, name))
            receipt._pending_pairs = pending
            if not pending:
                result = self._build_result_locked(receipt)
                receipt._complete(result)
                if receipt in self._receipts:
                    self._receipts.remove(receipt)
                self._pins = [pin for pin in self._pins if pin[2] != receipt.receipt_id]
                self._evict_locked()

    def _unregister_receipt(self, receipt: Receipt) -> None:
        with self._lock:
            if receipt in self._receipts:
                self._receipts.remove(receipt)
            self._pins = [pin for pin in self._pins if pin[2] != receipt.receipt_id]
            self._evict_locked()

    def _on_leg_terminal_locked(self, seq: int, name: str) -> None:
        for receipt in list(self._receipts):
            if receipt._done:
                continue
            if not (receipt.from_seq <= seq <= receipt.to_seq):
                continue
            if name not in receipt.dest_names:
                continue
            receipt._pending_pairs.discard((seq, name))
            if not receipt._pending_pairs:
                result = self._build_result_locked(receipt)
                receipt._complete(result)
                if receipt in self._receipts:
                    self._receipts.remove(receipt)
                self._pins = [pin for pin in self._pins if pin[2] != receipt.receipt_id]
                self._evict_locked()

    def _build_result_locked(self, receipt: Receipt) -> ReceiptResult:
        events: List[EventRecord] = []
        for seq in range(receipt.from_seq, receipt.to_seq + 1):
            event = self._events.get(seq)
            if event is not None:
                events.append(event)

        reports: Dict[str, DestinationReport] = {}
        pending: List[PendingItem] = []
        failures: List[LegFailure] = []
        for name in receipt.dest_names:
            counts: Dict[str, int] = {}
            states: Dict[int, str] = {}
            dest_failures: List[LegFailure] = []
            for seq in range(receipt.from_seq, receipt.to_seq + 1):
                leg = self._legs.get(seq, {}).get(name)
                state = leg.state if leg is not None else PENDING
                states[seq] = state
                counts[state] = counts.get(state, 0) + 1
                event = self._events.get(seq)
                event_id = event.event_id if event is not None else None
                if state in (PENDING, DEFERRED):
                    detail = leg.detail if leg is not None else "not yet dispatched"
                    pending.append(PendingItem(seq, event_id, name, state, detail))
                elif state == FAILED and leg is not None:
                    failure = LegFailure(
                        seq=seq,
                        event_id=event_id,
                        destination=name,
                        error_type=leg.error_type or "Error",
                        error_message=leg.error_message or "",
                        traceback=leg.traceback,
                    )
                    dest_failures.append(failure)
                    failures.append(failure)
            reports[name] = DestinationReport(name=name, counts=counts, states=states, failures=dest_failures)

        complete = not pending
        ok = complete and not failures
        return ReceiptResult(
            receipt_id=receipt.receipt_id,
            name=receipt.name,
            from_seq=receipt.from_seq,
            to_seq=receipt.to_seq,
            complete=complete,
            ok=ok,
            events=tuple(events),
            destinations=reports,
            pending=tuple(pending),
            failures=tuple(failures),
            generated_at=time.time(),
        )

    def _is_pinned_seq_locked(self, seq: int) -> bool:
        for lo, hi, _rid in self._pins:
            if lo <= seq <= hi:
                return True
        return False

    def _pop_event_locked(self, seq: int) -> None:
        event = self._events.pop(seq, None)
        if event is not None:
            self._id_index.pop(event.event_id, None)
        self._legs.pop(seq, None)

    def _evict_locked(self) -> None:
        # Dict insertion order follows monotonic sequence allocation, so the
        # oldest event is always the first key. Evict in O(evicted) without
        # sorting. A pinned oldest event (an active receipt needs its range)
        # stops eviction so correctness never trades away history.
        if self._max_events is None:
            return
        while len(self._events) > self._max_events:
            oldest_seq = next(iter(self._events))
            if self._is_pinned_seq_locked(oldest_seq):
                break
            self._pop_event_locked(oldest_seq)

    def _journal_append(self, record: Dict[str, Any]) -> None:
        if self._journal is None:
            return
        try:
            self._journal.append(record)
        except Exception:  # noqa: BLE001 - journaling must never break delivery
            pass

    # ------------------------------------------------------------- inspection

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            per_destination = {}
            for name in self._destinations:
                counts: Dict[str, int] = {}
                for legs in self._legs.values():
                    leg = legs.get(name)
                    if leg is None:
                        continue
                    counts[leg.state] = counts.get(leg.state, 0) + 1
                destination = self._destinations[name]
                per_destination[name] = {
                    "legs": counts,
                    "outstanding": destination._outstanding,
                    "pending_bytes": destination._pending_bytes,
                    "queue_size": destination._queue.qsize(),
                    "backpressure_events": 1 if destination._backpressure_event.is_set() else 0,
                }
            return {
                "tracker_id": self.tracker_id,
                "events": len(self._events),
                "deferred_total": self._deferred_count,
                "receipts_active": len(self._receipts),
                "destinations": per_destination,
            }


class _TrackedFilter:
    """Loguru filter adapter recording the per-destination filter decision."""

    def __init__(self, tracker: DeliveryTracker, destination_name: str) -> None:
        self._tracker = tracker
        self._destination_name = destination_name

    def __call__(self, record: Dict[str, Any]) -> bool:
        extra = record.get("extra", {})
        event_id = extra.get(RCPT_EVENT_ID_KEY)
        seq = extra.get(RCPT_SEQ_KEY)
        destination = self._tracker._destinations.get(self._destination_name)
        if destination is None:
            return True
        if destination._filter is None:
            accepted = True
        else:
            accepted = self._tracker._passes_filter(destination, record)
        if not accepted and isinstance(seq, int):
            self._tracker._report_terminal_by_name(
                self._destination_name, seq, event_id if isinstance(event_id, str) else None, FILTERED
            )
        return accepted


class _TrackedSink:
    """Loguru sink adapter forwarding formatted messages to a destination pipeline."""

    def __init__(self, tracker: DeliveryTracker, destination_name: str) -> None:
        self._tracker = tracker
        self._destination_name = destination_name

    def write(self, message: Any) -> None:
        record = getattr(message, "record", None)
        extra = record.get("extra", {}) if isinstance(record, dict) else {}
        event_id = extra.get(RCPT_EVENT_ID_KEY)
        seq = extra.get(RCPT_SEQ_KEY)
        text = str(message)
        if not isinstance(seq, int):
            # Defensive fallback for logs emitted without the stamp patcher.
            event = self._tracker._register(
                message=record.get("message", text) if isinstance(record, dict) else text,
                event_id=None,
                extra={},
                pid=os.getpid(),
                process_name="",
                thread_id=threading.get_ident(),
            )
            seq = event.seq
            event_id = event.event_id
        event = self._tracker._events.get(seq)
        if event is None:
            event = self._tracker._register(
                message=text, event_id=event_id if isinstance(event_id, str) else None,
                extra={}, pid=os.getpid(), process_name="", thread_id=threading.get_ident(),
            )
            seq = event.seq
            event_id = event.event_id
        destination = self._tracker._destinations[self._destination_name]
        job = _Job(
            seq=seq,
            event_id=event_id if isinstance(event_id, str) else event.event_id,
            text=text,
            size=len(text.encode("utf-8")),
            attempt=event.deliveries,
        )
        self._tracker._set_leg_state(
            self._destination_name, seq, job.event_id, PENDING, detail="queued"
        )
        try:
            admitted = destination.admit(job)
        except BackpressureDeferred:
            self._tracker._note_deferred(self._destination_name, event, "policy=raise")
            raise
        if not admitted:
            self._tracker._note_deferred(self._destination_name, event, "destination pipeline saturated")
            return

    def stop(self) -> None:
        # The pipeline lifecycle is owned by the DeliveryTracker; Loguru only
        # asks its sink to stop when the handler is removed.
        return None


class FileSequence:
    """Cross-process monotonic integer allocator backed by a locked file."""

    def __init__(self, path: Union[str, "os.PathLike[str]"]) -> None:
        self.path = os.fspath(path)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
            try:
                self._fh.seek(0)
                content = self._fh.read().strip()
                if not content:
                    self._fh.seek(0)
                    self._fh.write("0")
                    self._fh.flush()
            finally:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
            try:
                self._fh.seek(0)
                content = self._fh.read().strip()
                value = int(content) if content else 0
                value += 1
                self._fh.seek(0)
                self._fh.truncate()
                self._fh.write(str(value))
                self._fh.flush()
                os.fsync(self._fh.fileno())
                return value
            finally:
                if fcntl is not None:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:  # noqa: BLE001
            pass


class Journal:
    """Append-only JSONL status journal shared by several processes."""

    def __init__(self, path: Union[str, "os.PathLike[str]"]) -> None:
        self.path = os.fspath(path)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._fh = open(self.path, "a", encoding="utf-8")

    def append(self, record: Dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str, sort_keys=True) + "\n"
        data = line.encode("utf-8")
        with self._lock:
            if fcntl is not None:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
            try:
                self._fh.write(line)
                self._fh.flush()
                os.fsync(self._fh.fileno())
            finally:
                if fcntl is not None:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass


class JournalBroker:
    """Read-side coordinator for a :class:`Journal` produced by multiple processes."""

    def __init__(self, path: Union[str, "os.PathLike[str]"]) -> None:
        self.path = os.fspath(path)
        self._offset = 0
        self.events: Dict[int, Dict[str, Any]] = {}
        self.legs: Dict[Tuple[int, str], Dict[str, Any]] = {}
        self.redeliveries: List[Dict[str, Any]] = []

    def poll(self) -> int:
        """Read the journal and ingest every complete JSON line.

        Ingestion is idempotent (state is keyed by sequence and destination),
        so re-reading the whole file on each poll stays simple and tolerates
        a line being observed while it is still being appended.
        """
        if not os.path.exists(self.path):
            return 0
        count = 0
        with open(self.path, "r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._ingest(record)
                count += 1
        return count

    def _ingest(self, record: Dict[str, Any]) -> None:
        kind = record.get("kind")
        seq = record.get("seq")
        if kind == "event" and isinstance(seq, int):
            self.events[seq] = record
        elif kind == "redelivery":
            self.redeliveries.append(record)
        elif kind == "leg" and isinstance(seq, int):
            destination = record.get("destination")
            if destination is not None:
                self.legs[(seq, destination)] = record

    def wait_receipt(
        self,
        up_to: int,
        *,
        destinations: Optional[Sequence[str]] = None,
        timeout: Optional[float] = 30.0,
        poll_interval: float = 0.01,
    ) -> ReceiptResult:
        """Wait until every seq ``1..up_to`` is terminal at all destinations."""
        names = tuple(destinations) if destinations is not None else self._known_destinations()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self.poll()
            if destinations is None:
                names = self._known_destinations()
            result = self._build_result(up_to, names)
            if result.complete:
                return result
            if deadline is not None and time.monotonic() >= deadline:
                return result
            time.sleep(poll_interval)

    def _known_destinations(self) -> Tuple[str, ...]:
        names = {key[1] for key in self.legs}
        return tuple(sorted(names))

    def _build_result(self, up_to: int, names: Tuple[str, ...]) -> ReceiptResult:
        events = tuple(
            EventRecord(
                event_id=self.events[seq].get("event_id", "?"),
                seq=seq,
                message=self.events[seq].get("message", ""),
                created_at=time.time(),
                pid=self.events[seq].get("pid", 0),
                process_name=self.events[seq].get("process", ""),
                thread_id=0,
                extra=self.events[seq].get("extra", {}) or {},
            )
            for seq in sorted(self.events)
            if seq <= up_to
        )
        reports: Dict[str, DestinationReport] = {}
        pending: List[PendingItem] = []
        failures: List[LegFailure] = []
        for name in names:
            counts: Dict[str, int] = {}
            states: Dict[int, str] = {}
            dest_failures: List[LegFailure] = []
            for seq in range(1, up_to + 1):
                leg_record = self.legs.get((seq, name))
                state = leg_record.get("state", PENDING) if leg_record else PENDING
                states[seq] = state
                counts[state] = counts.get(state, 0) + 1
                event_record = self.events.get(seq, {})
                event_id = event_record.get("event_id")
                if state in (PENDING, DEFERRED):
                    pending.append(
                        PendingItem(seq, event_id, name, state, (leg_record or {}).get("detail", ""))
                    )
                elif state == FAILED:
                    failure = LegFailure(
                        seq=seq,
                        event_id=event_id,
                        destination=name,
                        error_type=(leg_record or {}).get("error_type", "Error"),
                        error_message=(leg_record or {}).get("error_message", ""),
                        traceback=(leg_record or {}).get("traceback"),
                    )
                    dest_failures.append(failure)
                    failures.append(failure)
            reports[name] = DestinationReport(name=name, counts=counts, states=states, failures=dest_failures)
        complete = bool(names) and not pending and all(
            seq in self.events for seq in range(1, up_to + 1)
        )
        return ReceiptResult(
            receipt_id=uuid.uuid4().hex,
            name="journal-%d" % up_to,
            from_seq=1,
            to_seq=up_to,
            complete=complete,
            ok=complete and not failures,
            events=events,
            destinations=reports,
            pending=tuple(pending),
            failures=tuple(failures),
            generated_at=time.time(),
        )
