"""Stop-intake ("drain") support on top of :class:`janus.Queue`.

The module implements a work-order change-over flow for a bounded Janus
queue: producer threads hand in numbered original receipts while an async
consumer persists and acknowledges them.  When intake has to stop,
:meth:`DrainableQueue.begin_drain` decides per receipt whether an admitted
receipt is transferred to a sibling re-ticketing queue (waiting for a free
slot without ever re-entering the old queue) or abolished by permit, gives
an explicit rejection to every thread still waiting for a slot, and keeps
the authoritative close-out until every transferred item is really signed
for.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from typing import Any

import janus

__all__ = (
    "DrainState",
    "DrainInstruction",
    "DrainReceipt",
    "DrainResult",
    "DrainableQueue",
    "DrainError",
    "DrainRejected",
    "DrainStateError",
    "DrainAcknowledgementError",
)


class DrainState(StrEnum):
    """Execution stage of an original receipt."""

    QUEUED = "queued"
    HELD = "held"
    TRANSFERRING = "transferring"
    TRANSFERRED = "transferred"
    ACKED = "acked"
    ABOLISHED = "abolished"


class DrainInstruction(StrEnum):
    """Per-receipt instruction carried by a stop-intake order."""

    TRANSFER = "transfer"
    ABOLISH = "abolish"


_TERMINAL_STATES = frozenset((DrainState.ACKED, DrainState.ABOLISHED))


class DrainError(Exception):
    """Base class for drain related failures."""


class DrainRejected(DrainError):
    """Raised in a producer thread whose work was never admitted.

    Only puts that had been accepted before ``begin_drain()`` belong to the
    drained round; a thread that was still waiting for a free slot receives
    this explicit conclusion instead.
    """

    def __init__(self, key: Any, seq: int | None = None) -> None:
        self.key = key
        self.seq = seq
        super().__init__(f"receipt {key!r} was not admitted before the drain")


class DrainStateError(DrainError):
    """Raised when a drain operation is requested in the wrong state."""


class DrainAcknowledgementError(DrainStateError, ValueError):
    """Raised for duplicate, foreign or otherwise invalid acknowledgements."""


@dataclass
class DrainReceipt:
    """An original item together with its drain bookkeeping.

    ``seq`` is the original enqueue occurrence number (``None`` while the
    producing thread is still waiting for a slot), ``state`` is the live
    execution stage and ``ack_holder`` records the final sign-off.
    """

    key: Any
    payload: Any = None
    seq: int | None = None
    state: DrainState = DrainState.QUEUED
    claim_holder: Any = None
    ack_holder: Any = None
    transfer_count: int = 0
    origin: DrainableQueue | None = None
    enqueued_at: float = field(default_factory=monotonic)
    acknowledged_at: float | None = None

    @property
    def acknowledged(self) -> bool:
        return self.state is DrainState.ACKED

    @property
    def terminal(self) -> bool:
        return self.state in _TERMINAL_STATES


@dataclass(frozen=True)
class DrainResult:
    """The actual business disposition receipt of a drain round."""

    admitted: tuple[DrainReceipt, ...]
    transferred: tuple[DrainReceipt, ...]
    abolished: tuple[DrainReceipt, ...]
    acknowledged: tuple[DrainReceipt, ...]
    rejected: tuple[DrainReceipt, ...]

    @property
    def receipts(self) -> tuple[DrainReceipt, ...]:
        return self.admitted + self.rejected


class DrainableQueue(janus.Queue[DrainReceipt]):
    """A bounded Janus queue with a stop-intake entry point.

    Every item must be a :class:`DrainReceipt`; use :meth:`submit` (sync
    producer threads) or :meth:`asubmit` (async producers) to create one.
    """

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        self._draining = False
        self._seq_counter = 0
        self._drain_records: dict[Any, DrainReceipt] = {}
        self._rejected: list[DrainReceipt] = []
        self._pending_transfers: set[Any] = set()
        self._drain_instructions: dict[Any, DrainInstruction] = {}
        self._drain_target: DrainableQueue | None = None
        self._drain_sources: list[DrainableQueue] = []
        self._drain_result: DrainResult | None = None
        self._drain_done = threading.Event()
        self._async_waiters: deque[asyncio.Future[DrainResult]] = deque()
        self._completion_count = 0

    # ------------------------------------------------------------------
    # Producer side
    # ------------------------------------------------------------------
    def submit(self, key: Any, payload: Any = None) -> DrainReceipt:
        """Create a receipt and put it through the sync proxy."""
        receipt = DrainReceipt(key=key, payload=payload)
        self.sync_q.put(receipt)
        return receipt

    async def asubmit(self, key: Any, payload: Any = None) -> DrainReceipt:
        """Create a receipt and put it through the async proxy."""
        receipt = DrainReceipt(key=key, payload=payload)
        await self.async_q.put(receipt)
        return receipt

    def _admission_gate_locked(self, item: DrainReceipt) -> BaseException | None:
        if self._draining:
            if not any(item is rejected for rejected in self._rejected):
                self._rejected.append(item)
            # The last unwoken producer has now received its explicit
            # conclusion; it may be the trigger that closes the round out.
            if self._sync_not_full_waiting == 0 and self._async_not_full_waiting == 0:
                self._maybe_complete_locked()
            return DrainRejected(item.key, item.seq)
        return None

    def _put_internal(self, item: DrainReceipt) -> None:
        if not isinstance(item, DrainReceipt):
            raise TypeError("DrainableQueue accepts only DrainReceipt items")
        if self._draining:
            raise DrainRejected(item.key, item.seq)
        if item.seq is None:
            item.seq = self._seq_counter
            self._seq_counter += 1
            item.state = DrainState.QUEUED
            item.origin = self
            self._drain_records[item.key] = item
        super()._put_internal(item)

    def _after_get_locked(self, item: DrainReceipt) -> tuple[Any, ...]:
        if isinstance(item, DrainReceipt) and item.state in (
            DrainState.QUEUED,
            DrainState.TRANSFERRED,
        ):
            item.state = DrainState.HELD
        # A freed slot in a transfer target may unblock registered
        # transfers; the proxy invokes these callbacks once the mutex is
        # released so no two queue locks are ever held together.
        return tuple(self._drain_sources)

    # ------------------------------------------------------------------
    # Consumer side
    # ------------------------------------------------------------------
    def claim(
        self,
        holder: Any = None,
        block: bool = True,
        timeout: float | None = None,
    ) -> DrainReceipt:
        """Claim the next receipt through the sync proxy and record holder."""
        receipt = self.sync_q.get(block=block, timeout=timeout)
        with self._sync_mutex:
            receipt.claim_holder = holder
        return receipt

    async def aclaim(self, holder: Any = None) -> DrainReceipt:
        """Claim the next receipt through the async proxy and record holder."""
        receipt = await self.async_q.get()
        with self._sync_mutex:
            receipt.claim_holder = holder
        return receipt

    def acknowledge(
        self, receipt: DrainReceipt | Any, holder: Any = None
    ) -> DrainReceipt:
        """Record the final sign-off for a claimed receipt.

        A later confirmation only honours the original claim: duplicate
        acknowledgements, or acknowledgements for receipts nobody currently
        holds (queued, still transferring or already abolished) fail.
        """
        owner = self._owner_of(receipt)
        if owner is not self:
            return owner.acknowledge(receipt, holder)
        with self._sync_mutex:
            record = self._resolve_locked(receipt)
            if record.state is DrainState.ACKED:
                raise DrainAcknowledgementError(
                    f"receipt {record.key!r} was already acknowledged"
                )
            if record.state is not DrainState.HELD:
                raise DrainAcknowledgementError(
                    f"receipt {record.key!r} has no outstanding claim "
                    f"(stage={record.state.value})"
                )
            if (
                holder is not None
                and record.claim_holder is not None
                and record.claim_holder != holder
            ):
                raise DrainAcknowledgementError(
                    f"receipt {record.key!r} is bound to the original claim "
                    f"of {record.claim_holder!r}, not {holder!r}"
                )
            record.state = DrainState.ACKED
            record.ack_holder = holder
            record.acknowledged_at = monotonic()
            resident = self._resident_queue_locked(record)
        # task_done() takes the resident queue's own lock; never hold two
        # queue mutexes at the same time.
        resident.sync_q.task_done()
        with self._sync_mutex:
            self._maybe_complete_locked()
        return record

    def release(self, receipt: DrainReceipt | Any, holder: Any = None) -> None:
        """Return a claimed receipt to its origin queue by its number.

        Only the current holder may release a receipt.  If a drain round is
        active, the returned receipt immediately follows the stop order.
        """
        owner = self._owner_of(receipt)
        if owner is not self:
            owner.release(receipt, holder)
            return
        with self._sync_mutex:
            record = self._resolve_locked(receipt)
            if record.state is not DrainState.HELD:
                raise DrainStateError(
                    f"receipt {record.key!r} is not held (stage={record.state.value})"
                )
            if record.claim_holder is not None and record.claim_holder != holder:
                raise DrainAcknowledgementError(
                    f"receipt {record.key!r} belongs to another holder"
                )
            record.state = DrainState.QUEUED
            record.claim_holder = None
            # The original task is still unfinished; re-queue without
            # raising the unfinished-task counter a second time.
            self._put(record)
            if self._sync_not_empty_waiting:
                self._sync_not_empty.notify()
            if self._async_not_empty_waiting:
                self._notify_async(self._async_not_empty.notify)
            if self._draining:
                if record.transfer_count:
                    # Already handed over once; a returned original is
                    # re-queued for re-claim on the origin but never
                    # transferred a second time.
                    self._maybe_complete_locked()
                else:
                    self._apply_order_locked(record)
                    self._pump_transfers_locked()
                    self._maybe_complete_locked()

    # ------------------------------------------------------------------
    # Stop-intake entry point
    # ------------------------------------------------------------------
    def begin_drain(
        self,
        instructions: dict[Any, DrainInstruction],
        target: DrainableQueue | None = None,
    ) -> None:
        """Stop intake and dispose of every currently admitted receipt.

        ``instructions`` maps a receipt key to
        :attr:`DrainInstruction.TRANSFER` (the receipt is moved into
        ``target`` once a slot exists, exactly once) or
        :attr:`DrainInstruction.ABOLISH`.  Threads blocked on a full queue
        are woken and fail with :class:`DrainRejected`.  New puts can never
        enter the queue again afterwards.
        """
        if target is not None and not isinstance(target, DrainableQueue):
            raise TypeError("transfer target must be a DrainableQueue")
        if target is self:
            raise ValueError("a drain queue cannot transfer into itself")
        transfer_requested = any(
            instruction is DrainInstruction.TRANSFER
            for instruction in instructions.values()
        )
        if transfer_requested and target is None:
            raise ValueError("a transfer target is required for TRANSFER orders")

        with self._sync_mutex:
            if self._draining:
                raise DrainStateError("a drain round is already in progress")
            self._draining = True
            self._drain_instructions = dict(instructions)
            self._drain_target = target

            queued = [item for item in self._queue if isinstance(item, DrainReceipt)]
            # Give every thread waiting for a slot its explicit conclusion.
            if self._sync_not_full_waiting:
                self._sync_not_full.notify_all()
            if self._async_not_full_waiting:
                self._notify_async(self._async_not_full.notify_all)

            for receipt in queued:
                self._apply_order_locked(receipt)

            if target is not None:
                with target._sync_mutex:
                    target._drain_sources.append(self)
            self._pump_transfers_locked()
            # Detaching the queued receipts freed slots; wake the putters a
            # second time so they leave the full-queue loop and hit the
            # admission gate instead of falling asleep again.
            if self._sync_not_full_waiting:
                self._sync_not_full.notify_all()
            if self._async_not_full_waiting:
                self._notify_async(self._async_not_full.notify_all)
            self._maybe_complete_locked()

    # ------------------------------------------------------------------
    # Close-out and queries
    # ------------------------------------------------------------------
    def wait_drain(self, timeout: float | None = None) -> DrainResult | None:
        """Block the calling thread until the drain round closes out.

        Returns the business disposition receipt, or ``None`` if the timeout
        elapsed first.
        """
        if not self._draining:
            raise DrainStateError("no drain round has been begun")
        self._drain_done.wait(timeout)
        return self._drain_result

    async def await_drain(self) -> DrainResult:
        """Wait for the drain round close-out from the event loop.

        Cancelling the awaiting task only cancels this particular wait; the
        registered transfers and the underlying drain round keep running.
        """
        if not self._draining:
            raise DrainStateError("no drain round has been begun")
        if self._drain_result is not None:
            return self._drain_result
        waiter: asyncio.Future[DrainResult] = asyncio.get_running_loop().create_future()
        with self._sync_mutex:
            self._get_loop()
            if self._drain_result is not None:
                return self._drain_result
            self._async_waiters.append(waiter)
        try:
            return await waiter
        finally:
            with self._sync_mutex:
                try:
                    self._async_waiters.remove(waiter)
                except ValueError:
                    pass

    def drain_result(self) -> DrainResult | None:
        """Return the close-out receipt once the round finished."""
        return self._drain_result

    def receipts(self) -> list[DrainReceipt]:
        """Return all admitted receipts ordered by enqueue occurrence."""
        with self._sync_mutex:
            return sorted(
                self._drain_records.values(),
                key=lambda record: record.seq if record.seq is not None else -1,
            )

    def receipt_for(self, key: Any) -> DrainReceipt:
        """Look up a receipt (original seq, stage, final sign-off) by key."""
        owner = self._owner_of(key)
        with owner._sync_mutex:
            return owner._resolve_locked(key)

    @property
    def draining(self) -> bool:
        """Whether intake has been stopped."""
        return self._draining

    @property
    def completion_count(self) -> int:
        """Number of close-outs performed (one round closes out once)."""
        return self._completion_count

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def shutdown(self, immediate: bool = False) -> None:
        super().shutdown(immediate)
        # A closed target can never accept the pending transfers; let the
        # registered sources abolish them and finish their rounds.
        for source in list(self._drain_sources):
            source._on_target_space()

    def _owner_of(self, receipt: DrainReceipt | Any) -> DrainableQueue:
        if isinstance(receipt, DrainReceipt) and receipt.origin is not None:
            return receipt.origin
        return self

    def _resolve_locked(self, receipt: DrainReceipt | Any) -> DrainReceipt:
        key = receipt.key if isinstance(receipt, DrainReceipt) else receipt
        record = self._drain_records.get(key)
        if record is None:
            raise DrainStateError(f"unknown receipt {receipt!r}")
        return record

    def _resident_queue_locked(self, record: DrainReceipt) -> DrainableQueue:
        if record.transfer_count and self._drain_target is not None:
            return self._drain_target
        return self

    def _consume_unfinished_locked(self) -> None:
        if self._unfinished_tasks > 0:
            self._unfinished_tasks -= 1
        if self._unfinished_tasks == 0:
            if self._sync_tasks_done_waiting:
                self._sync_tasks_done.notify_all()
            if self._async_tasks_done_waiting:
                self._notify_async(self._async_tasks_done.notify_all)

    def _detach_locked(self, receipt: DrainReceipt) -> None:
        self._queue.remove(receipt)
        self._consume_unfinished_locked()

    def _apply_order_locked(self, receipt: DrainReceipt) -> None:
        instruction = self._drain_instructions.get(
            receipt.key, DrainInstruction.ABOLISH
        )
        if instruction is DrainInstruction.TRANSFER:
            self._detach_locked(receipt)
            receipt.state = DrainState.TRANSFERRING
            self._pending_transfers.add(receipt.key)
        else:
            self._abolish_locked(receipt)

    def _abolish_locked(self, receipt: DrainReceipt) -> None:
        self._detach_locked(receipt)
        receipt.state = DrainState.ABOLISHED

    def _pump_transfers_locked(self) -> None:
        target = self._drain_target
        while self._pending_transfers:
            # Pending receipts were admitted, so they always carry a seq.
            receipt = min(
                (self._drain_records[key] for key in self._pending_transfers),
                key=lambda record: record.seq if record.seq is not None else -1,
            )
            if target is None:
                raise DrainStateError(
                    "a transfer target is required for TRANSFER orders"
                )
            with target._sync_mutex:
                if target._is_shutdown or target._draining:
                    # The re-ticketing side can no longer accept the
                    # receipt; the permit cannot be fulfilled, so abolish it.
                    self._pending_transfers.discard(receipt.key)
                    receipt.state = DrainState.ABOLISHED
                    continue
                if 0 < target._maxsize and target._qsize() >= target._maxsize:
                    return
                target._put_internal(receipt)
            receipt.transfer_count += 1
            receipt.state = DrainState.TRANSFERRED
            self._pending_transfers.discard(receipt.key)
            with target._sync_mutex:
                if target._sync_not_empty_waiting:
                    target._sync_not_empty.notify()
                if target._async_not_empty_waiting:
                    target._notify_async(target._async_not_empty.notify)

    def _on_target_space(self) -> None:
        if self._drain_result is not None:
            return
        with self._sync_mutex:
            self._pump_transfers_locked()
            self._maybe_complete_locked()

    def _maybe_complete_locked(self) -> None:
        if not self._draining or self._drain_result is not None:
            return
        if self._pending_transfers:
            return
        # Producers still waiting for a slot must first get their explicit
        # rejection conclusion; the last gate call re-enters this check.
        if self._sync_not_full_waiting or self._async_not_full_waiting:
            return
        if any(not record.terminal for record in self._drain_records.values()):
            return
        target = self._drain_target
        if target is not None:
            with target._sync_mutex:
                try:
                    target._drain_sources.remove(self)
                except ValueError:
                    pass
        transferred = tuple(
            record for record in self._drain_records.values() if record.transfer_count
        )
        abolished = tuple(
            record
            for record in self._drain_records.values()
            if record.state is DrainState.ABOLISHED
        )
        acknowledged = tuple(
            record
            for record in self._drain_records.values()
            if record.state is DrainState.ACKED
        )
        result = DrainResult(
            admitted=tuple(self._drain_records.values()),
            transferred=transferred,
            abolished=abolished,
            acknowledged=acknowledged,
            rejected=tuple(self._rejected),
        )
        self._drain_result = result
        self._completion_count += 1
        self._drain_done.set()
        waiters = list(self._async_waiters)
        self._async_waiters.clear()
        loop = self._loop
        if waiters and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._resolve_async_waiters, waiters, result)

    def _resolve_async_waiters(
        self,
        waiters: list[asyncio.Future[DrainResult]],
        result: DrainResult,
    ) -> None:
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(result)
