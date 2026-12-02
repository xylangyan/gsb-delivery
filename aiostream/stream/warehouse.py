"""Ordered, resource-bounded intake of whole booklets.

This module provides the :func:`warehouse` operator, a higher-order stream
operator designed for the scanning/warehousing workflow:

- The *pickup stream* yields one :class:`PickupOrder` per booklet, carrying
  the booklet id, the pre-approved maximum number of staged pages and an
  entry point that actually opens the booklet substream.
- A bounded number of booklet substreams are read concurrently, each with at
  most one outstanding page fetch.
- A booklet keeps its substream slot and its reserved page quota from the
  moment it is opened until its final result has been handed over in pickup
  order.
- The warehouse station receives, in pickup order, either one complete
  :class:`AcceptedBooklet` (all pages followed by a valid back-cover
  :class:`ReceiptMessage`) or one :class:`ReturnSlip` describing why the
  booklet was rejected. Partial pages are never forwarded.

The opening policy is strict about ordering: only the next pickup order is
considered, and it is opened as soon as a substream slot is free and its
declared page reservation fits in the total page quota. A single blocked
order may be peeked at; no later order is prefetched.
"""

from __future__ import annotations

import asyncio
import enum
import inspect
from dataclasses import dataclass
from typing import (
    Any,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Generic,
    TypeVar,
    cast,
)

from ..aiter_utils import anext, is_async_iterable
from ..core import Streamer, pipable_operator, streamcontext

__all__ = [
    "warehouse",
    "PickupOrder",
    "ReceiptMessage",
    "AcceptedBooklet",
    "ReturnSlip",
    "ReturnReason",
    "WarehouseDelivery",
]

BookletIdT = TypeVar("BookletIdT")
PageT = TypeVar("PageT")
SignatureT = TypeVar("SignatureT")


class ReturnReason(str, enum.Enum):
    """Reason why a booklet is turned into a return slip."""

    VOID_RECEIPT = "void_receipt"
    TOO_MANY_PAGES = "too_many_pages"
    MISSING_RECEIPT = "missing_receipt"
    READ_ERROR = "read_error"
    OPEN_ERROR = "open_error"


@dataclass(frozen=True)
class ReceiptMessage(Generic[SignatureT]):
    """Final back-cover receipt of a booklet substream.

    It is always the last protocol message of a booklet stream. ``valid`` is
    ``True`` for a good signature and ``False`` for a voided one.
    """

    valid: bool
    signature: SignatureT | None = None


WarehouseMessage = Any
"""A booklet protocol message: any page value, or a :class:`ReceiptMessage`."""


@dataclass(frozen=True)
class PickupOrder(Generic[BookletIdT, PageT, SignatureT]):
    """One entry of the pickup-order stream.

    ``booklet_id`` identifies the booklet, ``max_pages`` is the pre-approved
    maximum number of staged pages (and the reservation charged to the page
    quota), and ``open_stream`` is the entry point that opens the actual
    booklet substream. The callable may return an asynchronous iterable
    directly or an awaitable resolving to one.
    """

    booklet_id: BookletIdT
    max_pages: int
    open_stream: Callable[
        [],
        AsyncIterable[Any] | Awaitable[AsyncIterable[Any]],
    ]


@dataclass(frozen=True)
class AcceptedBooklet(Generic[BookletIdT, PageT, SignatureT]):
    """A complete valid booklet handed to the warehouse station."""

    booklet_id: BookletIdT
    pages: tuple[PageT, ...]
    receipt: ReceiptMessage[SignatureT]

    @property
    def valid(self) -> bool:
        return True


@dataclass(frozen=True)
class ReturnSlip(Generic[BookletIdT]):
    """A rejection slip handed to the warehouse station for one booklet."""

    booklet_id: BookletIdT
    reason: ReturnReason
    error: BaseException | None = None

    @property
    def valid(self) -> bool:
        return False


WarehouseDelivery = (
    AcceptedBooklet[BookletIdT, PageT, SignatureT] | ReturnSlip[BookletIdT]
)


def _coerce_order(
    item: Any,
) -> PickupOrder[Any, Any, Any]:
    """Normalize a pickup item into a :class:`PickupOrder`.

    Besides :class:`PickupOrder`, a plain ``(booklet_id, max_pages,
    open_stream)`` tuple or list is accepted for convenience.
    """
    if isinstance(item, PickupOrder):
        return item
    if isinstance(item, (tuple, list)) and len(item) == 3:
        booklet_id, max_pages, open_stream = item
        return PickupOrder(booklet_id, max_pages, open_stream)
    raise TypeError(
        "Pickup stream items must be PickupOrder instances or "
        f"(booklet_id, max_pages, open_stream) tuples, got {type(item).__name__!r}"
    )


@dataclass
class _BookletState(Generic[BookletIdT]):
    index: int
    order: PickupOrder[BookletIdT, Any, Any]
    streamer: Streamer[Any] | None = None
    close_done: bool = False
    task: asyncio.Task[None] | None = None


class _WarehouseCoordinator(Generic[BookletIdT]):
    """Drive opening, reading, ordering, accounting and cleanup."""

    def __init__(
        self,
        source: AsyncIterable[PickupOrder[BookletIdT, Any, Any]],
        max_substreams: int | None,
        max_pages: int | None,
    ) -> None:
        self.source = source
        self.max_substreams = max_substreams
        self.max_pages = max_pages

        self._condition = asyncio.Condition()
        self._capacity = asyncio.Event()

        self._order_streamer: Streamer[PickupOrder[BookletIdT, Any, Any]] | None = None
        self._scheduler: asyncio.Task[None] | None = None
        self._workers: set[asyncio.Task[None]] = set()

        # Booklets currently holding a slot and a page reservation, keyed by
        # delivery index. Entries are removed when the result is handed over.
        self._active: dict[int, _BookletState[BookletIdT]] = {}
        # Finalized results, keyed by pickup/delivery index.
        self._slots: dict[int, WarehouseDelivery[BookletIdT, Any, Any]] = {}
        # The single order that was fetched ahead but could not be opened yet.
        self._peeked: PickupOrder[BookletIdT, Any, Any] | None = None

        self._next_index = 0
        self._opened_count = 0
        self._used_pages = 0
        self._order_exhausted = False
        self._closing = False
        self._closed = False
        self._fatal: BaseException | None = None
        self.close_errors: list[BaseException] = []

    async def __aenter__(self) -> _WarehouseCoordinator[BookletIdT]:
        self._order_streamer = streamcontext(self.source)
        await self._order_streamer.__aenter__()
        self._scheduler = asyncio.create_task(
            self._schedule(), name="aiostream-warehouse-scheduler"
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: Any,
    ) -> bool:
        await self.aclose()
        return False

    def _can_open(self, order: PickupOrder[BookletIdT, Any, Any]) -> bool:
        if self.max_substreams is not None and len(self._active) >= self.max_substreams:
            return False
        if (
            self.max_pages is not None
            and self._used_pages + order.max_pages > self.max_pages
        ):
            return False
        return True

    def commit(self, index: int) -> None:
        """Release the resources of a delivery that is being handed over."""
        state = self._active.pop(index, None)
        if state is not None:
            self._used_pages -= state.order.max_pages
        self._capacity.set()

    async def wait_delivery(
        self, index: int
    ) -> WarehouseDelivery[BookletIdT, Any, Any] | None:
        async with self._condition:
            while index not in self._slots:
                if self._fatal is not None:
                    raise self._fatal
                if self._order_exhausted and index >= self._opened_count:
                    return None
                await self._condition.wait()
            return self._slots[index]

    async def _publish(
        self, index: int, delivery: WarehouseDelivery[BookletIdT, Any, Any]
    ) -> None:
        async with self._condition:
            self._slots[index] = delivery
            self._condition.notify_all()

    async def _schedule(self) -> None:
        try:
            while not self._closing:
                order = self._peeked
                if order is None:
                    if self._order_exhausted:
                        return
                    try:
                        assert self._order_streamer is not None
                        raw_order = await anext(self._order_streamer)
                        order = _coerce_order(raw_order)
                        if order.max_pages < 0:
                            raise ValueError(
                                "PickupOrder.max_pages must be non-negative"
                            )
                        if (
                            self.max_pages is not None
                            and order.max_pages > self.max_pages
                        ):
                            raise ValueError(
                                "PickupOrder.max_pages exceeds the total "
                                "reserved page quota"
                            )
                    except StopAsyncIteration:
                        self._order_exhausted = True
                        async with self._condition:
                            self._condition.notify_all()
                        return
                    except Exception as exc:
                        self._fatal = exc
                        async with self._condition:
                            self._condition.notify_all()
                        return
                    self._peeked = order

                if self._can_open(order):
                    self._peeked = None
                    state = _BookletState(index=self._next_index, order=order)
                    self._next_index += 1
                    self._opened_count += 1
                    self._active[state.index] = state
                    self._used_pages += order.max_pages

                    worker = asyncio.create_task(
                        self._run_booklet(state),
                        name=f"aiostream-warehouse-booklet-{state.index}",
                    )
                    state.task = worker
                    self._workers.add(worker)
                    worker.add_done_callback(self._workers.discard)
                    continue

                # The head order cannot be opened yet: it is the one allowed
                # peek. Wait for a delivery to free resources, without
                # fetching any further order.
                self._capacity.clear()
                if self._can_open(order):
                    continue
                await self._capacity.wait()
        except asyncio.CancelledError:
            raise

    async def _read_booklet(
        self,
        order: PickupOrder[BookletIdT, Any, Any],
        streamer: Streamer[Any],
    ) -> WarehouseDelivery[BookletIdT, Any, Any]:
        pages: list[Any] = []
        page_count = 0
        while True:
            try:
                message = await anext(streamer)
            except StopAsyncIteration:
                return ReturnSlip(order.booklet_id, ReturnReason.MISSING_RECEIPT)
            except Exception as exc:  # read error in the substream
                return ReturnSlip(order.booklet_id, ReturnReason.READ_ERROR, error=exc)

            if isinstance(message, ReceiptMessage):
                if message.valid:
                    return AcceptedBooklet(order.booklet_id, tuple(pages), message)
                return ReturnSlip(order.booklet_id, ReturnReason.VOID_RECEIPT)

            pages.append(message)
            page_count += 1
            if page_count > order.max_pages:
                return ReturnSlip(order.booklet_id, ReturnReason.TOO_MANY_PAGES)

    async def _close_state(self, state: _BookletState[BookletIdT]) -> None:
        if state.close_done:
            return
        state.close_done = True
        streamer = state.streamer
        if streamer is None:
            return
        try:
            await streamer.aclose()
        except Exception as exc:  # one close failure must not block the others
            self.close_errors.append(exc)

    async def _run_booklet(self, state: _BookletState[BookletIdT]) -> None:
        order = state.order
        streamer: Streamer[Any] | None = None
        try:
            opened = order.open_stream()
            # An aiostream Stream is both async iterable and awaitable (the
            # latter returns its last value), so only await a non-iterable
            # result such as a coroutine that resolves to the substream.
            if not is_async_iterable(opened) and inspect.isawaitable(opened):
                opened = await opened
            streamer = streamcontext(cast("AsyncIterable[Any]", opened))
            await streamer.__aenter__()
            state.streamer = streamer

            delivery = await self._read_booklet(order, streamer)
            await self._close_state(state)
            await self._publish(state.index, delivery)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if streamer is not None:
                await self._close_state(state)
            slip = ReturnSlip(order.booklet_id, ReturnReason.OPEN_ERROR, error=exc)
            await self._publish(state.index, slip)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._closing = True
        self._capacity.set()

        tasks: list[asyncio.Task[None]] = []
        if self._scheduler is not None:
            tasks.append(self._scheduler)
        tasks.extend(self._workers)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        # Close every opened booklet stream. Each close is isolated so a
        # failing stream never prevents the remaining cleanup from running.
        for state in list(self._active.values()):
            await self._close_state(state)

        if self._order_streamer is not None:
            try:
                await self._order_streamer.aclose()
            except Exception as exc:
                self.close_errors.append(exc)


@pipable_operator
async def warehouse(
    source: AsyncIterable[PickupOrder[BookletIdT, PageT, SignatureT]],
    max_substreams: int | None = None,
    max_pages: int | None = None,
) -> AsyncIterator[WarehouseDelivery[BookletIdT, PageT, SignatureT]]:
    """Receive booklet substreams in parallel and deliver whole units in order.

    The pickup source yields :class:`PickupOrder` items. Each order provides a
    booklet id, the pre-approved maximum number of pages it may contain and
    an ``open_stream`` entry point returning an asynchronous iterable of
    pages terminated by a :class:`ReceiptMessage`.

    The operator opens booklets strictly in pickup order. The next order is
    opened as soon as a substream slot is available (``max_substreams``) and
    its declared page reservation fits in the total page quota
    (``max_pages``); ``None`` means unlimited. A booklet keeps its slot and
    reservation until its result has been yielded in order, even if its
    receipt has already been read.

    Every booklet produces exactly one output, in pickup order:

    - an :class:`AcceptedBooklet` containing all collected pages when the
      final receipt is valid and the page count never exceeded the
      declaration;
    - a :class:`ReturnSlip` with one of the :class:`ReturnReason` values when
      the receipt is void, too many pages arrived before the receipt, the
      stream ended without a receipt, or reading/opening raised.

    No partial pages are ever yielded and a failure in one booklet does not
    affect the outcome of the others. Errors raised by the pickup stream
    itself are propagated, and shutting the operator down cancels all fetch
    tasks and closes every opened booklet stream and the pickup stream once.

    Example::

        from aiostream import stream
        from aiostream.stream import PickupOrder

        orders = stream.iterate([
            PickupOrder("A", 2, open_a),
            PickupOrder("B", 2, open_b),
        ])
        async with stream.warehouse(
            orders, max_substreams=3, max_pages=5
        ).stream() as station:
            async for delivery in station:
                if delivery.valid:
                    print("warehoused", delivery.booklet_id, delivery.pages)
                else:
                    print("returned", delivery.booklet_id, delivery.reason)
    """
    if max_substreams is not None and (
        isinstance(max_substreams, bool)
        or not isinstance(max_substreams, int)
        or max_substreams < 1
    ):
        raise ValueError("max_substreams must be a positive integer or None")
    if max_pages is not None and (
        isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1
    ):
        raise ValueError("max_pages must be a positive integer or None")

    async with _WarehouseCoordinator(
        source, max_substreams=max_substreams, max_pages=max_pages
    ) as coordinator:
        index = 0
        while True:
            delivery = await coordinator.wait_delivery(index)
            if delivery is None:
                return
            coordinator.commit(index)
            yield delivery
            index += 1
