"""Utility collections or "bricks".

:module: watchdog.utils.bricks
:author: yesudeep@google.com (Yesudeep Mangalapilly)
:author: lalinsky@gmail.com (Lukáš Lalinský)
:author: python@rcn.com (Raymond Hettinger)
:author: Mickaël Schoentgen <contact@tiger-222.fr>

Classes
=======
.. autoclass:: OrderedSetQueue
   :members:
   :show-inheritance:
   :inherited-members:

.. autoclass:: OrderedSet

"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, Self

logger = logging.getLogger(__name__)

_EMPTY = object()


class ReceiptKind(StrEnum):
    """Outcome of a single queue attempt.

    A receipt is always about one attempt, never about the queue as a whole.
    """

    ENQUEUED = "enqueued"
    """The item became a new queue entry."""

    MERGED = "merged"
    """The item equalled the current queue tail and was dropped."""

    FULL = "full"
    """The attempt did not put anything because the queue had no room."""

    NOT_ENQUEUED = "not_enqueued"
    """The attempt completed without putting anything in the queue."""

    DEQUEUED = "dequeued"
    """A queue entry was actually removed by a consumer."""


@dataclass(frozen=True)
class _EntryMeta:
    entry: int
    origin_attempt: int | None
    origin_item: Any


@dataclass(frozen=True)
class QueueReceipt:
    """Immutable record of one queue attempt.

    ``sequence`` is the receipt's position in the queue's append-only receipt
    log and is what a resuming subscriber acknowledges.  ``attempt`` is the
    number of the call that produced this receipt.  ``entry`` identifies the
    queue entry involved; it is assigned when the entry is created and is not
    reused, so enqueue, merge and dequeue receipts for the same entry agree.

    ``origin_attempt`` and ``origin_item`` identify the attempt and item that
    originally created the entry.  For a merged attempt they differ from
    ``attempt``/``item``: the merge's own call is recorded, but the entry it
    disappeared into belongs to the earlier call.  This keeps two watches that
    emit the same literal event distinguishable by their original identity.
    """

    sequence: int
    attempt: int
    kind: ReceiptKind
    entry: int | None = None
    origin_attempt: int | None = None
    item: Any = None
    origin_item: Any = None

    @property
    def queued(self) -> bool:
        """Whether the attempt refers to an entry that is, or was, in the queue."""
        return self.kind in (ReceiptKind.ENQUEUED, ReceiptKind.MERGED, ReceiptKind.DEQUEUED)

    @property
    def watch(self) -> Any:
        """The watch of the attempted ``(event, watch)`` item, if applicable."""
        return self._tuple_part(self.item, 1)

    @property
    def origin_watch(self) -> Any:
        """The watch that originally created the entry, if applicable."""
        return self._tuple_part(self.origin_item, 1)

    @staticmethod
    def _tuple_part(value: Any, index: int) -> Any:
        if isinstance(value, tuple) and len(value) > index:
            return value[index]
        return None


class QueueAttempt:
    """Handle for one attempt against a queue.

    Every :meth:`SkipRepeatsQueue.put` and :meth:`SkipRepeatsQueue.get` call
    owns a distinct attempt number.  An attempt that is still waiting for queue
    capacity has no receipt yet: its outcome is fixed only when the operation
    actually completes.  :meth:`wait` blocks until that happens (or until its
    own timeout expires, in which case it returns ``None`` without inventing an
    outcome).
    """

    __slots__ = ("_queue", "item", "number")

    def __init__(self, queue: SkipRepeatsQueue, number: int, item: Any) -> None:
        self._queue = queue
        self.number = number
        self.item = item

    def __repr__(self) -> str:
        return f"<{type(self).__name__}: number={self.number}, resolved={self.resolved}>"

    @property
    def resolved(self) -> bool:
        """Whether the queue has decided this attempt's outcome."""
        return self.number in self._queue._attempt_receipts  # noqa: SLF001

    @property
    def receipt(self) -> QueueReceipt | None:
        """The outcome, or ``None`` while the attempt is still pending."""
        return self._queue.receipt_for_attempt(self.number)

    def wait(self, timeout: float | None = None) -> QueueReceipt | None:
        """Wait for the attempt to complete and return its receipt.

        Returns ``None`` if ``timeout`` expires first.  A timed-out wait does
        not itself change the attempt: the pending call still decides its own
        outcome when it completes.
        """
        return self._queue._wait_for_attempt(self.number, timeout)  # noqa: SLF001


class ReceiptSubscription:
    """A cursor over a queue's receipt log.

    Subscriptions are read-only: creating, reading from, acknowledging,
    dropping or recreating one never changes the queue, its item count or its
    ``task_done`` accounting.  A subscriber may stop reading at any point and
    later reopen at the last acknowledged sequence to replay the receipts it
    missed.

    :param after:
        Resume strictly after this receipt sequence.  ``None`` (the default)
        starts at the current end of the log, so only new receipts are seen.
        ``-1`` replays every receipt recorded so far.
    :param handler:
        Optional callable invoked with each receipt as it becomes visible.
        The cursor advances before the callable runs, so a receipt is never
        handed out twice; reopening at the acknowledged position replays only
        receipts the handler has not confirmed yet.
    """

    __slots__ = ("_ack", "_closed", "_delivered", "_handler", "_queue")

    def __init__(
        self,
        queue: SkipRepeatsQueue,
        after: int | None = None,
        handler: Callable[[QueueReceipt], Any] | None = None,
    ) -> None:
        if not queue.receipts_enabled:
            error = "receipts are not enabled for this queue"
            raise RuntimeError(error)
        self._queue = queue
        self._closed = False
        self._delivered = queue.latest_receipt_sequence if after is None else int(after)
        self._ack = self._delivered
        self._handler = handler

    def __repr__(self) -> str:
        return f"<{type(self).__name__}: cursor={self.cursor}, acknowledged={self.acknowledged}, closed={self._closed}>"

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def handler(self) -> Callable[[QueueReceipt], Any] | None:
        return self._handler

    @property
    def cursor(self) -> int:
        """Sequence of the last receipt handed to this subscriber."""
        return self._delivered

    @property
    def acknowledged(self) -> int:
        """Sequence last confirmed by :meth:`ack`."""
        return self._ack

    def close(self) -> None:
        """Stop this subscription.

        Closing is only local bookkeeping; the receipt log stays intact so a
        new subscription can resume from an acknowledged sequence.
        """
        self._closed = True

    def poll(self) -> list[QueueReceipt]:
        """Return all receipts after the cursor without blocking."""
        return self.read(timeout=0.0)

    def read(self, timeout: float | None = None) -> list[QueueReceipt]:
        """Return receipts after the cursor, oldest first.

        With a non-zero ``timeout``, wait that long for at least one new
        receipt before returning an empty list.  Receipts already handed out
        by this subscription are never returned again.
        """
        if self._closed:
            error = "subscription is closed"
            raise ValueError(error)
        return self._queue._read_receipts(self, timeout)  # noqa: SLF001

    def next(self, timeout: float | None = None) -> QueueReceipt | None:
        """Return the next receipt, blocking up to ``timeout``."""
        receipts = self.read(timeout=timeout)
        return receipts[0] if receipts else None

    def ack(self, sequence: int | None = None) -> int:
        """Acknowledge receipts up to ``sequence`` (default: the cursor).

        Returns the acknowledged sequence.  Acknowledgement only moves this
        subscriber's replay position; it never affects the queue itself.
        """
        if self._closed:
            error = "subscription is closed"
            raise ValueError(error)
        if sequence is None:
            sequence = self._delivered
        sequence = int(sequence)
        if sequence < self._ack:
            error = "acknowledged position cannot move backwards"
            raise ValueError(error)
        if sequence > self._queue.latest_receipt_sequence:
            error = f"sequence {sequence} has not been recorded"
            raise ValueError(error)
        self._ack = sequence
        return sequence

    def resubscribe(
        self,
        handler: Callable[[QueueReceipt], Any] | None = None,
        *,
        after: int | None = None,
    ) -> ReceiptSubscription:
        """Open a new subscription from this one's acknowledged position.

        Receipts already handed to this subscription's handler are confirmed
        and are not delivered again.  Pass ``after`` to override the starting
        position explicitly.
        """
        if after is None:
            after = self._ack
        return self._queue.subscribe_receipts(handler, after=after)


class SkipRepeatsQueue(queue.Queue):
    """Thread-safe implementation of an special queue where a
    put of the last-item put'd will be dropped.

    Producers are serialized while queue operations and task accounting are
    delegated to the base class.

    Queued items must be immutable and hashable so that they can be used
    as dictionary keys. You must implement **only read-only properties** and
    the :meth:`Item.__hash__()`, :meth:`Item.__eq__()`, and
    :meth:`Item.__ne__()` methods for items to be hashable.

    An example implementation follows::

        class Item:
            def __init__(self, a, b):
                self._a = a
                self._b = b

            @property
            def a(self):
                return self._a

            @property
            def b(self):
                return self._b

            def _key(self):
                return (self._a, self._b)

            def __eq__(self, item):
                return self._key() == item._key()

            def __ne__(self, item):
                return self._key() != item._key()

            def __hash__(self):
                return hash(self._key())

    based on the OrderedSetQueue below
    """

    def __init__(self, maxsize: int = 0, *, receipts: bool = False) -> None:
        super().__init__(maxsize)
        self._last_item = _EMPTY
        self._put_lock = threading.Lock()

        # Reception receipts are opt-in.  The queue's own ordering, de-duplication
        # and task accounting never depend on whether they are enabled.
        self._receipts_enabled = bool(receipts)
        self._attempt_lock = threading.Lock()
        self._next_attempt = 0
        self._next_entry = 0
        self._next_sequence = 0
        self._receipt_log: list[QueueReceipt] = []
        self._attempt_receipts: dict[int, QueueReceipt] = {}
        self._attempt_events: dict[int, threading.Event] = {}
        # Receipt state is guarded by a reentrant lock: recording a receipt may
        # consult the latest sequence while already holding it.
        self._receipt_lock = threading.RLock()
        self._receipt_cond = threading.Condition(self._receipt_lock)
        self._subscriptions: list[ReceiptSubscription] = []
        self._pending_notifications: list[tuple[ReceiptSubscription, QueueReceipt]] = []
        self._flush_lock = threading.RLock()
        self._local = threading.local()
        # Entry identity is tracked even when receipts are disabled so that
        # enabling them later still labels the entries already in the queue.
        self._entries: deque[_EntryMeta] = deque()

    @property
    def receipts_enabled(self) -> bool:
        """Whether reception receipts are being recorded."""
        return self._receipts_enabled

    def enable_receipts(self) -> None:
        """Start recording reception receipts."""
        self._receipts_enabled = True

    def disable_receipts(self) -> None:
        """Stop recording new receipts; the existing log stays readable."""
        self._receipts_enabled = False

    @property
    def latest_receipt_sequence(self) -> int:
        """Sequence of the newest receipt, or ``-1`` when none was recorded."""
        with self._receipt_lock:
            return self._next_sequence - 1

    @property
    def receipt_log(self) -> tuple[QueueReceipt, ...]:
        """All receipts recorded so far, oldest first."""
        with self._receipt_lock:
            return tuple(self._receipt_log)

    @property
    def receipt_count(self) -> int:
        """Number of receipts recorded so far."""
        with self._receipt_lock:
            return len(self._receipt_log)

    def receipts_after(self, sequence: int) -> tuple[QueueReceipt, ...]:
        """Return receipts whose sequence is strictly greater than ``sequence``."""
        with self._receipt_lock:
            return tuple(self._receipt_log[max(0, sequence + 1) :])

    def receipt(self, sequence: int) -> QueueReceipt:
        """Return the receipt at ``sequence``."""
        with self._receipt_lock:
            return self._receipt_log[sequence]

    def receipt_for_attempt(self, number: int) -> QueueReceipt | None:
        """Return the receipt for one attempt number, if it already completed."""
        with self._receipt_lock:
            return self._attempt_receipts.get(number)

    # ``attempt`` and ``receipts`` are convenient short aliases.
    attempt = receipt_for_attempt

    def subscribe_receipts(
        self,
        handler: Callable[[QueueReceipt], Any] | None = None,
        *,
        after: int | None = None,
    ) -> ReceiptSubscription:
        """Open a receipt subscription.

        :param handler:
            Optional callable invoked with every unseen receipt.  When given,
            delivery is serialized and the subscription cursor advances before
            the callable runs, so a receipt is never handed to the handler
            twice, even after the subscription is reopened.
        :param after:
            Resume strictly after this sequence.  ``None`` starts at the end
            of the log; ``-1`` replays everything recorded so far.
        """
        self.enable_receipts()
        subscription = ReceiptSubscription(self, after=after, handler=handler)
        with self._receipt_lock:
            self._subscriptions.append(subscription)
            if handler is not None:
                for receipt in self._receipt_log:
                    if receipt.sequence > subscription.cursor:
                        subscription._delivered = receipt.sequence  # noqa: SLF001
                        subscription._ack = receipt.sequence  # noqa: SLF001
                        self._pending_notifications.append((subscription, receipt))
        self._flush_notifications()
        return subscription

    # Short alias for callers that omit "receipts".
    subscribe = subscribe_receipts

    def unsubscribe_receipts(self, subscription: ReceiptSubscription) -> None:
        """Close and forget a subscription.  The receipt log is left intact."""
        subscription.close()
        with self._receipt_lock, contextlib.suppress(ValueError):
            self._subscriptions.remove(subscription)

    unsubscribe = unsubscribe_receipts

    def put_with_receipt(
        self,
        item: Any,
        block: bool = True,  # noqa: FBT001,FBT002
        timeout: float | None = None,
    ) -> QueueAttempt:
        """Same as :meth:`put`, enabling receipts if needed so a handle is always returned."""
        self.enable_receipts()
        return self._put_with_attempt(item, block, timeout)

    def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:  # noqa: FBT001,FBT002
        """Enqueue an item, keeping the base queue's ``None`` return value.

        The call still owns a distinct attempt number; use :meth:`put_with_receipt`
        to obtain its handle as well.
        """
        self._put_with_attempt(item, block, timeout)

    def _put_with_attempt(self, item: Any, block: bool, timeout: float | None) -> QueueAttempt:  # noqa: FBT001
        """This method will be used by `eventlet`, when enabled, so we cannot use force proper keyword-only
        arguments nor touch the signature. The base queue interprets the remaining timeout.

        For bounded queues, nonblocking puts may raise Full when another
        producer holds the lock, even if the queue has space. A finite timeout
        includes time spent acquiring the producer lock; only the remaining
        budget is forwarded to the base queue. As in the base class, a negative
        timeout raises ValueError only for blocking puts to a bounded queue.
        Unbounded queues never wait for space, so the lock is always acquired
        in blocking mode there.

        Timeouts above the lock's platform limit first try acquiring an idle
        producer lock without a timed conversion. Actual waits retain the
        underlying platform's timeout limits.

        With receipts enabled, the returned :class:`QueueAttempt` identifies
        this call.  Its receipt is recorded only once the attempt really
        completes; a call still waiting for capacity has no receipt yet.
        """
        bounded = self.maxsize > 0
        if bounded and block and timeout is not None and timeout < 0:
            raise ValueError("'timeout' must be a non-negative number")

        attempt = self._begin_attempt(item)
        acquired = False
        try:
            if not bounded:
                acquired = self._put_lock.acquire()
            elif not block:
                acquired = self._put_lock.acquire(blocking=False)
            elif timeout is None:
                acquired = self._put_lock.acquire()
            else:
                if timeout > threading.TIMEOUT_MAX and self._put_lock.acquire(blocking=False):
                    acquired = True
                else:
                    deadline = monotonic() + timeout
                    acquired = self._put_lock.acquire(blocking=True, timeout=timeout)
                    if acquired:
                        timeout = max(0.0, deadline - monotonic())
            if not acquired:
                self._record_attempt_outcome(
                    attempt,
                    ReceiptKind.FULL if not block else ReceiptKind.NOT_ENQUEUED,
                )
                raise queue.Full

            try:
                with self.mutex:
                    # Let the base queue reject all puts after shutdown, including
                    # duplicates. Read shutdown and duplicate state atomically.
                    should_put = (
                        getattr(self, "is_shutdown", False) or self._last_item is _EMPTY or item != self._last_item
                    )
                    if not should_put:
                        # The attempt merges into the entry currently at the tail.
                        tail = self._entries[-1] if self._entries else None
                        self._record_attempt_outcome(
                            attempt,
                            ReceiptKind.MERGED,
                            entry=tail.entry if tail else None,
                            origin_attempt=tail.origin_attempt if tail else None,
                            origin_item=tail.origin_item if tail else None,
                        )
                if should_put:
                    super().put(item, block, timeout)
            except queue.Full:
                # A Full raised while waiting is a timed-out wait; a nonblocking
                # one is an immediate capacity failure.
                self._record_attempt_outcome(
                    attempt,
                    ReceiptKind.FULL if not block else ReceiptKind.NOT_ENQUEUED,
                )
                raise
            except Exception:
                self._record_attempt_outcome(attempt, ReceiptKind.NOT_ENQUEUED)
                raise
            return attempt
        finally:
            if acquired:
                self._put_lock.release()
            self._end_attempt()
            self._flush_notifications()

    def get(self, block: bool = True, timeout: float | None = None) -> Any:  # noqa: FBT001,FBT002
        """Remove and return an item, keeping the base queue's return value.

        The call still owns a distinct attempt number; use
        :meth:`get_with_receipt` to obtain its handle as well.
        """
        item, _ = self._get_with_attempt(block, timeout)
        return item

    def get_with_receipt(self, block: bool = True, timeout: float | None = None) -> tuple[Any, QueueAttempt]:  # noqa: FBT001,FBT002
        """Remove an item and return ``(item, attempt)`` for the same call."""
        return self._get_with_attempt(block, timeout)

    get_attempt = get_with_receipt

    def _get_with_attempt(self, block: bool, timeout: float | None) -> tuple[Any, QueueAttempt]:  # noqa: FBT001
        attempt = self._begin_attempt(None)
        try:
            item = super().get(block, timeout)
        except queue.Empty:
            self._record_attempt_outcome(attempt, ReceiptKind.NOT_ENQUEUED)
            raise
        except Exception:
            self._record_attempt_outcome(attempt, ReceiptKind.NOT_ENQUEUED)
            raise
        else:
            attempt.item = item
            return item, attempt
        finally:
            self._end_attempt()
            self._flush_notifications()

    def _begin_attempt(self, item: Any) -> QueueAttempt:
        with self._attempt_lock:
            number = self._next_attempt
            self._next_attempt += 1
        attempt = QueueAttempt(self, number, item)
        self._local.attempt = attempt
        return attempt

    def _end_attempt(self) -> None:
        self._local.attempt = None

    def _current_attempt(self) -> QueueAttempt | None:
        return getattr(self._local, "attempt", None)

    def _record_attempt_outcome(
        self,
        attempt: QueueAttempt,
        kind: ReceiptKind,
        *,
        entry: int | None = None,
        origin_attempt: int | None = None,
        origin_item: Any = None,
    ) -> None:
        self._record_receipt(
            attempt=attempt.number,
            kind=kind,
            item=attempt.item,
            entry=entry,
            origin_attempt=origin_attempt,
            origin_item=origin_item,
        )

    def _record_receipt(
        self,
        *,
        attempt: int,
        kind: ReceiptKind,
        item: Any,
        entry: int | None,
        origin_attempt: int | None,
        origin_item: Any,
    ) -> QueueReceipt | None:
        if not self._receipts_enabled:
            return None
        with self._receipt_cond:
            receipt = QueueReceipt(
                sequence=self._next_sequence,
                attempt=attempt,
                kind=kind,
                entry=entry,
                origin_attempt=origin_attempt,
                item=item,
                origin_item=origin_item,
            )
            self._next_sequence += 1
            self._receipt_log.append(receipt)
            self._attempt_receipts[attempt] = receipt
            event = self._attempt_events.get(attempt)
            if event is None:
                event = threading.Event()
                self._attempt_events[attempt] = event
            event.set()
            for subscription in self._subscriptions:
                if subscription.handler is None or subscription.closed or receipt.sequence <= subscription.cursor:
                    continue
                # Advance before handing the receipt over: once a subscriber has
                # seen a receipt, reopening from its acknowledged position must
                # not deliver that receipt again.
                subscription._delivered = receipt.sequence  # noqa: SLF001
                subscription._ack = receipt.sequence  # noqa: SLF001
                self._pending_notifications.append((subscription, receipt))
            self._receipt_cond.notify_all()
            return receipt

    def _wait_for_attempt(self, number: int, timeout: float | None) -> QueueReceipt | None:
        with self._receipt_lock:
            receipt = self._attempt_receipts.get(number)
            if receipt is not None:
                return receipt
            event = self._attempt_events.get(number)
            if event is None:
                event = threading.Event()
                self._attempt_events[number] = event
        if event.wait(timeout):
            with self._receipt_lock:
                return self._attempt_receipts.get(number)
        return None

    def _read_receipts(self, subscription: ReceiptSubscription, timeout: float | None) -> list[QueueReceipt]:
        if timeout is not None and timeout <= 0:
            with self._receipt_lock:
                return self._take_receipts_locked(subscription)
        deadline = None if timeout is None else monotonic() + timeout
        with self._receipt_cond:
            while True:
                receipts = self._take_receipts_locked(subscription)
                if receipts:
                    return receipts
                if deadline is None:
                    self._receipt_cond.wait()
                else:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return []
                    self._receipt_cond.wait(remaining)

    @staticmethod
    def _take_receipts_locked(subscription: ReceiptSubscription) -> list[QueueReceipt]:
        receipts = [
            receipt
            for receipt in subscription._queue._receipt_log  # noqa: SLF001
            if receipt.sequence > subscription.cursor
        ]
        if receipts:
            subscription._delivered = receipts[-1].sequence  # noqa: SLF001
        return receipts

    def _flush_notifications(self) -> None:
        with self._flush_lock:
            while True:
                with self._receipt_lock:
                    if not self._pending_notifications:
                        return
                    batch = self._pending_notifications
                    self._pending_notifications = []
                for subscription, receipt in batch:
                    if subscription.closed or subscription.handler is None:
                        continue
                    try:
                        subscription.handler(receipt)
                    except Exception:
                        logger.exception("Receipt subscription handler failed")

    def _put(self, item: Any) -> None:
        attempt = self._current_attempt()
        super()._put(item)
        self._last_item = item
        entry = self._next_entry
        self._next_entry += 1
        meta = _EntryMeta(entry, attempt.number if attempt else None, item)
        self._entries.append(meta)
        if self._receipts_enabled and attempt is not None:
            self._record_receipt(
                attempt=attempt.number,
                kind=ReceiptKind.ENQUEUED,
                item=item,
                entry=entry,
                origin_attempt=attempt.number,
                origin_item=item,
            )

    def _get(self) -> Any:
        attempt = self._current_attempt()
        item = super()._get()
        meta = self._entries.popleft() if self._entries else None
        if item is self._last_item:
            self._last_item = _EMPTY
        if self._receipts_enabled and attempt is not None:
            self._record_receipt(
                attempt=attempt.number,
                kind=ReceiptKind.DEQUEUED,
                item=item,
                entry=meta.entry if meta else None,
                origin_attempt=meta.origin_attempt if meta else None,
                origin_item=meta.origin_item if meta else None,
            )
        return item
