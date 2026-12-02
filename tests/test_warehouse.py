"""Acceptance tests for the ordered warehouse intake operator.

Every concurrency decision is driven by scripted asynchronous doubles with
explicit switches (``Switch`` gates and events) and a shared lifecycle log,
so the open / fetch / deliver / close ordering and the reservation limits
are verified without relying on timing.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any, cast

import pytest

from aiostream import Stream, pipe, stream
from aiostream.stream.warehouse import (
    AcceptedBooklet,
    PickupOrder,
    ReceiptMessage,
    ReturnReason,
    ReturnSlip,
    warehouse,
)


class Switch:
    """A controllable barrier placed inside a scripted protocol."""

    def __init__(self, name: str, events: list[tuple[Any, ...]]) -> None:
        self.name = name
        self.events = events
        self._event = asyncio.Event()
        self.entered = asyncio.Event()

    async def wait(self) -> None:
        self.entered.set()
        self.events.append(("gate-enter", self.name))
        await self._event.wait()

    def release(self) -> None:
        self._event.set()


class ScriptedBook:
    """A scripted booklet substream with fetch/close accounting."""

    def __init__(
        self,
        book_id: str,
        script: list[Any],
        events: list[tuple[Any, ...]],
        *,
        close_error: BaseException | None = None,
    ) -> None:
        self.book_id = book_id
        self.script = list(script)
        self.events = events
        self.close_error = close_error
        self.opener_called = False
        self.opened_entry = False
        self.fetch_count = 0
        self.close_count = 0
        self.last_message: Any = None
        self.opened_event = asyncio.Event()

    def __aiter__(self) -> ScriptedBook:
        return self

    async def __anext__(self) -> Any:
        self.fetch_count += 1
        self.events.append(("fetch", self.book_id, self.fetch_count))
        while self.script and isinstance(self.script[0], Switch):
            gate = self.script.pop(0)
            await gate.wait()
        if not self.script:
            raise StopAsyncIteration
        step = self.script.pop(0)
        kind = step[0]
        if kind == "page":
            self.last_message = step[1]
            return step[1]
        if kind == "sign":
            receipt = ReceiptMessage(
                valid=step[1], signature=step[2] if len(step) > 2 else None
            )
            self.last_message = receipt
            return receipt
        if kind == "end":
            raise StopAsyncIteration
        if kind == "error":
            raise step[1]
        raise AssertionError(f"Unknown script step: {step!r}")

    async def aclose(self) -> None:
        if self.close_count == 0:
            self.events.append(("close", self.book_id))
            self.close_count += 1
        if self.close_error is not None:
            raise self.close_error


class ScriptedOrders:
    """A scripted pickup-order stream with fetch/close accounting."""

    def __init__(
        self,
        orders: list[PickupOrder],
        events: list[tuple[Any, ...]],
        *,
        close_error: BaseException | None = None,
        fail_at_fetch: int | None = None,
    ) -> None:
        self.orders = orders
        self.events = events
        self.close_error = close_error
        self.fail_at_fetch = fail_at_fetch
        self.fetch_count = 0
        self.close_count = 0

    def __aiter__(self) -> ScriptedOrders:
        return self

    async def __anext__(self) -> PickupOrder:
        index = self.fetch_count
        self.fetch_count += 1
        self.events.append(("order-fetch", index))
        if self.fail_at_fetch is not None and index == self.fail_at_fetch:
            raise RuntimeError("pickup stream failed")
        if index >= len(self.orders):
            raise StopAsyncIteration
        return self.orders[index]

    async def aclose(self) -> None:
        if self.close_count == 0:
            self.events.append(("orders-close",))
            self.close_count += 1
        if self.close_error is not None:
            raise self.close_error


def sync_opener(book: ScriptedBook, events: list[tuple[Any, ...]]):
    def opener() -> ScriptedBook:
        events.append(("open", book.book_id))
        book.opener_called = True
        book.opened_entry = True
        book.opened_event.set()
        return book

    return opener


async def wait_until(predicate: Any, hops: int = 10000) -> None:
    for _ in range(hops):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("Condition was not reached before the hop limit")


async def pull(station: Any) -> Any:
    """Drive one ``__anext__`` call as a task so switches can interleave."""
    return await station.__anext__()


def assert_no_warehouse_tasks() -> None:
    pending = [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("aiostream-warehouse-") and not task.done()
    ]
    assert pending == []


def open_events(events: list[tuple[Any, ...]]) -> list[str]:
    return [entry[1] for entry in events if entry[0] == "open"]


def close_indices(events: list[tuple[Any, ...]], book_id: str) -> int:
    return next(i for i, entry in enumerate(events) if entry == ("close", book_id))


@pytest.mark.asyncio
async def test_canonical_three_book_sample() -> None:
    events: list[tuple[Any, ...]] = []
    a_block = Switch("a-block", events)
    c_mid = Switch("c-mid", events)

    book_a = ScriptedBook("A", [a_block, ("sign", False, "void-a")], events)
    book_b = ScriptedBook(
        "B",
        [("page", "b1"), ("page", "b2"), ("sign", True, "good-b")],
        events,
    )
    book_c = ScriptedBook(
        "C",
        [("page", "c1"), c_mid, ("page", "c2"), ("sign", True, "good-c")],
        events,
    )

    orders = ScriptedOrders(
        [
            PickupOrder("A", 2, sync_opener(book_a, events)),
            PickupOrder("B", 2, sync_opener(book_b, events)),
            PickupOrder("C", 2, sync_opener(book_c, events)),
        ],
        events,
    )

    async with warehouse(orders, max_substreams=3, max_pages=5).stream() as station:
        first_delivery = asyncio.create_task(pull(station))

        # A is stuck on its first waiting page fetch; B reads everything and
        # gets a good receipt. The station has not delivered anything yet and
        # C cannot be opened: A(2) + B(2) + C(2) > 5 pages.
        await a_block.entered.wait()
        await wait_until(lambda: book_b.close_count == 1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert not first_delivery.done()
        assert book_a.fetch_count == 1
        assert book_b.fetch_count == 3
        assert isinstance(book_b.last_message, ReceiptMessage)
        assert book_b.last_message.valid is True
        assert book_c.opener_called is False
        assert book_c.fetch_count == 0
        assert open_events(events) == ["A", "B"]
        assert ("close", "A") not in events
        assert close_indices(events, "B") >= 0

        # A returns with a void signature: the first delivery is A's slip.
        a_block.release()
        delivery_a = await first_delivery
        assert isinstance(delivery_a, ReturnSlip)
        assert delivery_a.booklet_id == "A"
        assert delivery_a.reason is ReturnReason.VOID_RECEIPT
        assert book_a.close_count == 1

        # A's handover frees its slot and reservation; C opens on its own,
        # while the receiver has not pulled anything else yet.
        await book_c.opened_event.wait()
        await c_mid.entered.wait()
        assert book_c.fetch_count == 2

        # The paused receiver does not stop the already-open C from running
        # through its remaining page and its good receipt.
        c_mid.release()
        await wait_until(lambda: book_c.close_count == 1)
        assert isinstance(book_c.last_message, ReceiptMessage)
        assert book_c.last_message.valid is True

        # B was already complete and ordered right after A: it is handed over
        # next, without being blocked by C's pipeline.
        delivery_b = await station.__anext__()
        assert isinstance(delivery_b, AcceptedBooklet)
        assert delivery_b.booklet_id == "B"
        assert delivery_b.pages == ("b1", "b2")
        assert delivery_b.receipt == ReceiptMessage(True, "good-b")

        delivery_c = await station.__anext__()
        assert isinstance(delivery_c, AcceptedBooklet)
        assert delivery_c.booklet_id == "C"
        assert delivery_c.pages == ("c1", "c2")
        assert delivery_c.receipt == ReceiptMessage(True, "good-c")

        with pytest.raises(StopAsyncIteration):
            await station.__anext__()

    # Every opened stream and the pickup stream were closed exactly once.
    assert orders.close_count == 1
    assert book_a.close_count == 1
    assert book_b.close_count == 1
    assert book_c.close_count == 1
    assert open_events(events) == ["A", "B", "C"]

    # Lifecycle ordering: B concluded before A; C opened only after A closed
    # and its result was handed over.
    assert close_indices(events, "B") < close_indices(events, "A")
    assert close_indices(events, "A") < events.index(("open", "C"))
    assert events.index(("close", "C")) > events.index(("open", "C"))
    assert_no_warehouse_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "declared", "expected_reason", "expected_error"),
    [
        ("void", 2, ReturnReason.VOID_RECEIPT, None),
        ("too_many_pages", 1, ReturnReason.TOO_MANY_PAGES, None),
        ("missing_signature", 2, ReturnReason.MISSING_RECEIPT, None),
        ("read_error", 2, ReturnReason.READ_ERROR, "page boom"),
        ("open_error", 2, ReturnReason.OPEN_ERROR, "open boom"),
        ("async_open_error", 2, ReturnReason.OPEN_ERROR, "async open boom"),
    ],
    ids=[
        "void",
        "too-many-pages",
        "missing-signature",
        "read-error",
        "open-error",
        "async-open-error",
    ],
)
async def test_failures_become_return_slips_without_affecting_others(
    mode: str,
    declared: int,
    expected_reason: ReturnReason,
    expected_error: str | None,
) -> None:
    events: list[tuple[Any, ...]] = []
    good_before = ScriptedBook("G0", [("page", "g0"), ("sign", True, "ok")], events)
    good_after = ScriptedBook("G2", [("page", "g2"), ("sign", True, "ok")], events)

    if mode == "void":
        bad_book = ScriptedBook("BAD", [("page", "p1"), ("sign", False, "x")], events)
        bad_opener = sync_opener(bad_book, events)
    elif mode == "too_many_pages":
        bad_book = ScriptedBook(
            "BAD",
            [("page", 1), ("page", 2), ("sign", True, "late")],
            events,
        )
        bad_opener = sync_opener(bad_book, events)
    elif mode == "missing_signature":
        bad_book = ScriptedBook("BAD", [("page", "p1"), ("end",)], events)
        bad_opener = sync_opener(bad_book, events)
    elif mode == "read_error":
        bad_book = ScriptedBook(
            "BAD", [("page", "p1"), ("error", RuntimeError("page boom"))], events
        )
        bad_opener = sync_opener(bad_book, events)
    elif mode == "open_error":
        bad_book = ScriptedBook("BAD", [], events)

        def bad_opener() -> ScriptedBook:
            events.append(("open", "BAD"))
            raise RuntimeError("open boom")

    else:
        bad_book = ScriptedBook("BAD", [], events)

        async def bad_opener() -> ScriptedBook:
            events.append(("open-entry", "BAD"))
            raise RuntimeError("async open boom")

    orders = ScriptedOrders(
        [
            PickupOrder("G0", 1, sync_opener(good_before, events)),
            PickupOrder("BAD", declared, bad_opener),
            PickupOrder("G2", 1, sync_opener(good_after, events)),
        ],
        events,
    )

    deliveries: list[Any] = []
    async with warehouse(orders, max_substreams=10, max_pages=100).stream() as station:
        async for delivery in station:
            deliveries.append(delivery)

    assert len(deliveries) == 3
    assert isinstance(deliveries[0], AcceptedBooklet)
    assert deliveries[0].booklet_id == "G0"
    assert deliveries[0].pages == ("g0",)

    bad = deliveries[1]
    assert isinstance(bad, ReturnSlip)
    assert bad.booklet_id == "BAD"
    assert bad.reason is expected_reason
    if expected_error is not None:
        assert isinstance(bad.error, RuntimeError)
        assert str(bad.error) == expected_error

    assert isinstance(deliveries[2], AcceptedBooklet)
    assert deliveries[2].booklet_id == "G2"
    assert deliveries[2].pages == ("g2",)

    assert good_before.close_count == 1
    assert good_after.close_count == 1
    assert bad_book.close_count == (
        0 if mode in {"open_error", "async_open_error"} else 1
    )
    assert orders.close_count == 1
    assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_substream_slot_limit_orders_opening() -> None:
    events: list[tuple[Any, ...]] = []
    gate_a = Switch("slot-a", events)
    gate_b = Switch("slot-b", events)
    book_a = ScriptedBook("A", [gate_a, ("sign", True, "a")], events)
    book_b = ScriptedBook("B", [gate_b, ("sign", True, "b")], events)
    book_c = ScriptedBook("C", [("page", "c"), ("sign", True, "c")], events)

    orders = ScriptedOrders(
        [
            PickupOrder("A", 1, sync_opener(book_a, events)),
            PickupOrder("B", 1, sync_opener(book_b, events)),
            PickupOrder("C", 1, sync_opener(book_c, events)),
        ],
        events,
    )

    async with warehouse(orders, max_substreams=2, max_pages=100).stream() as station:
        first = asyncio.create_task(pull(station))
        await gate_a.entered.wait()
        await gate_b.entered.wait()
        await asyncio.sleep(0)

        assert open_events(events) == ["A", "B"]
        assert book_c.opener_called is False

        # Deliver A: its slot is released and C is opened immediately.
        gate_a.release()
        delivery_a = await first
        assert isinstance(delivery_a, AcceptedBooklet)
        assert delivery_a.booklet_id == "A"
        await book_c.opened_event.wait()
        assert open_events(events) == ["A", "B", "C"]

        gate_b.release()
        delivery_b = await station.__anext__()
        delivery_c = await station.__anext__()
        with pytest.raises(StopAsyncIteration):
            await station.__anext__()

    assert [d.booklet_id for d in (delivery_a, delivery_b, delivery_c)] == [
        "A",
        "B",
        "C",
    ]
    assert all(book.close_count == 1 for book in (book_a, book_b, book_c))
    assert orders.close_count == 1
    assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_page_quota_exact_fit_after_release() -> None:
    events: list[tuple[Any, ...]] = []
    gate_a = Switch("quota-a", events)
    book_a = ScriptedBook("A", [gate_a, ("sign", False, "void-a")], events)
    book_b = ScriptedBook(
        "B", [("page", "b1"), ("page", "b2"), ("sign", True, "b")], events
    )
    book_c = ScriptedBook("C", [("page", "c"), ("sign", True, "c")], events)

    orders = ScriptedOrders(
        [
            PickupOrder("A", 2, sync_opener(book_a, events)),
            PickupOrder("B", 2, sync_opener(book_b, events)),
            PickupOrder("C", 2, sync_opener(book_c, events)),
        ],
        events,
    )

    async with warehouse(orders, max_substreams=3, max_pages=4).stream() as station:
        first = asyncio.create_task(pull(station))
        await gate_a.entered.wait()
        await wait_until(lambda: book_b.close_count == 1)
        await asyncio.sleep(0)

        # A(2) + B(2) occupy the whole quota; C(2) cannot fit.
        assert book_c.opener_called is False

        gate_a.release()
        delivery_a = await first
        assert isinstance(delivery_a, ReturnSlip)
        assert delivery_a.reason is ReturnReason.VOID_RECEIPT

        # After A is handed over only B(2) remains: C(2) fits exactly in 4.
        await book_c.opened_event.wait()
        delivery_b = await station.__anext__()
        delivery_c = await station.__anext__()
        with pytest.raises(StopAsyncIteration):
            await station.__anext__()

    assert isinstance(delivery_b, AcceptedBooklet)
    assert delivery_b.booklet_id == "B"
    assert isinstance(delivery_c, AcceptedBooklet)
    assert delivery_c.booklet_id == "C"
    assert orders.close_count == 1
    assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_only_one_blocked_order_is_peeked() -> None:
    events: list[tuple[Any, ...]] = []
    gate_a = Switch("peek-a", events)
    books = [
        ScriptedBook("A", [gate_a, ("sign", True, "a")], events),
        ScriptedBook("B", [("sign", True, "b")], events),
        ScriptedBook("C", [("sign", True, "c")], events),
        ScriptedBook("D", [("sign", True, "d")], events),
    ]
    orders = ScriptedOrders(
        [PickupOrder(book.book_id, 1, sync_opener(book, events)) for book in books],
        events,
    )

    async with warehouse(orders, max_substreams=1, max_pages=100).stream() as station:
        first = asyncio.create_task(pull(station))
        await gate_a.entered.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # The single slot is held by A; B is the one allowed peek. C and D
        # have not even been fetched from the pickup stream.
        assert orders.fetch_count == 2
        assert [entry[1] for entry in events if entry[0] == "order-fetch"] == [0, 1]
        assert open_events(events) == ["A"]

        gate_a.release()
        delivery_a = await first
        assert isinstance(delivery_a, AcceptedBooklet)
        assert delivery_a.booklet_id == "A"

        delivery_b = await station.__anext__()
        delivery_c = await station.__anext__()
        delivery_d = await station.__anext__()
        with pytest.raises(StopAsyncIteration):
            await station.__anext__()

    assert [d.booklet_id for d in (delivery_a, delivery_b, delivery_c, delivery_d)] == [
        "A",
        "B",
        "C",
        "D",
    ]
    # After B is handed over the peeked chain keeps moving; every order was
    # fetched in turn and the final probe only discovers end-of-stream.
    assert [entry[1] for entry in events if entry[0] == "order-fetch"] == [
        0,
        1,
        2,
        3,
        4,
    ]
    assert orders.fetch_count == 5
    assert all(book.close_count == 1 for book in books)
    assert orders.close_count == 1
    assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_shutdown_while_page_fetch_pending_closes_everything() -> None:
    events: list[tuple[Any, ...]] = []
    gate_a = Switch("shutdown-a", events)
    book_a = ScriptedBook("A", [gate_a, ("sign", True, "a")], events)
    book_b = ScriptedBook("B", [("page", "b1"), ("sign", True, "b")], events)
    book_c = ScriptedBook("C", [("page", "c"), ("sign", True, "c")], events)

    orders = ScriptedOrders(
        [
            PickupOrder("A", 2, sync_opener(book_a, events)),
            PickupOrder("B", 2, sync_opener(book_b, events)),
            PickupOrder("C", 2, sync_opener(book_c, events)),
        ],
        events,
    )

    async with warehouse(orders, max_substreams=3, max_pages=5).stream() as station:
        consumer = asyncio.create_task(pull(station))
        await gate_a.entered.wait()
        await wait_until(lambda: book_b.close_count == 1)
        await asyncio.sleep(0)

        # C is the blocked peek (A+B reserve 4 of 5 pages); its entry must
        # not have been called.
        assert not consumer.done()
        assert book_c.opener_called is False
        assert open_events(events) == ["A", "B"]

        # Outer work stops while A has a page fetch in flight.
        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer
        await asyncio.sleep(0)

        # No new substream was opened; every opened stream and the pickup
        # stream were closed exactly once; no fetch task survives.
        assert open_events(events) == ["A", "B"]
        assert book_a.close_count == 1
        assert book_b.close_count == 1
        assert book_c.close_count == 0
        assert book_c.fetch_count == 0
        assert orders.close_count == 1
        assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_shutdown_at_open_window_after_release() -> None:
    events: list[tuple[Any, ...]] = []
    c_open_gate = Switch("c-open-window", events)

    book_a = ScriptedBook("A", [("sign", False, "void-a")], events)
    book_b = ScriptedBook("B", [("page", "b1"), ("sign", True, "good-b")], events)
    book_c = ScriptedBook("C", [("page", "c1"), ("sign", True, "good-c")], events)
    c_open_entered = asyncio.Event()

    async def open_c() -> ScriptedBook:
        events.append(("open-entry", "C"))
        c_open_entered.set()
        await c_open_gate.wait()
        events.append(("open-return", "C"))
        return book_c

    orders = ScriptedOrders(
        [
            PickupOrder("A", 2, sync_opener(book_a, events)),
            PickupOrder("B", 2, sync_opener(book_b, events)),
            PickupOrder("C", 2, open_c),
        ],
        events,
    )

    async with warehouse(orders, max_substreams=3, max_pages=5).stream() as station:
        first = asyncio.create_task(pull(station))
        delivery_a = await first
        assert isinstance(delivery_a, ReturnSlip)

        # Release made C exactly fit; its opening entry is in flight when the
        # outer shutdown arrives.
        await c_open_entered.wait()
        await asyncio.sleep(0)
        assert book_c.fetch_count == 0
        assert book_c.close_count == 0

        await station.aclose()
        await asyncio.sleep(0)

        assert ("open-entry", "C") in events
        assert ("open-return", "C") not in events
        assert book_a.close_count == 1
        assert book_b.close_count == 1
        assert book_c.close_count == 0
        assert orders.close_count == 1
        assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_shutdown_still_closes_remaining_streams_when_one_close_fails() -> None:
    events: list[tuple[Any, ...]] = []
    gate_a = Switch("close-fail-a", events)
    book_a = ScriptedBook(
        "A",
        [gate_a, ("sign", True, "a")],
        events,
        close_error=RuntimeError("close A failed"),
    )
    book_b = ScriptedBook("B", [("page", "b1"), ("sign", True, "b")], events)

    orders = ScriptedOrders(
        [
            PickupOrder("A", 2, sync_opener(book_a, events)),
            PickupOrder("B", 2, sync_opener(book_b, events)),
        ],
        events,
    )

    async with warehouse(orders, max_substreams=3, max_pages=5).stream() as station:
        consumer = asyncio.create_task(pull(station))
        await gate_a.entered.wait()
        await wait_until(lambda: book_b.close_count == 1)

        consumer.cancel()
        with suppress(asyncio.CancelledError):
            await consumer
        await asyncio.sleep(0)

        # A's close was attempted (and raised), but B and the pickup stream
        # were still cleaned up.
        assert ("close", "A") in events
        assert book_a.close_count == 1
        assert book_b.close_count == 1
        assert orders.close_count == 1
        assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_pickup_stream_error_is_propagated_after_ordered_delivery() -> None:
    events: list[tuple[Any, ...]] = []
    book_a = ScriptedBook("A", [("page", "a"), ("sign", True, "a")], events)
    orders = ScriptedOrders(
        [PickupOrder("A", 1, sync_opener(book_a, events))],
        events,
        fail_at_fetch=1,
    )

    async with warehouse(orders, max_substreams=2, max_pages=10).stream() as station:
        delivery_a = await station.__anext__()
        assert isinstance(delivery_a, AcceptedBooklet)
        assert delivery_a.booklet_id == "A"
        with pytest.raises(RuntimeError, match="pickup stream failed"):
            await station.__anext__()

    assert book_a.close_count == 1
    assert orders.close_count == 1
    assert_no_warehouse_tasks()


@pytest.mark.asyncio
async def test_warehouse_with_assert_run_and_pipe(assert_run: Any) -> None:
    def opener_a() -> Any:
        return stream.iterate(["a1", "a2", ReceiptMessage(True, "sig-a")])

    def opener_b() -> Any:
        return stream.iterate(["b1", ReceiptMessage(False, "void-b")])

    orders_raw = stream.iterate(
        [
            PickupOrder("A", 2, opener_a),
            PickupOrder("B", 2, opener_b),
            ("C", 2, opener_a),  # plain tuple orders are accepted too
        ]
    )
    # The tuple item is normalized by the operator at runtime; the cast keeps
    # the strict static view focused on the PickupOrder protocol.
    orders = cast("Stream[PickupOrder[str, Any, Any]]", orders_raw)
    combined = warehouse(orders, max_substreams=3, max_pages=5)
    expected = [
        AcceptedBooklet("A", ("a1", "a2"), ReceiptMessage(True, "sig-a")),
        ReturnSlip("B", ReturnReason.VOID_RECEIPT),
        AcceptedBooklet("C", ("a1", "a2"), ReceiptMessage(True, "sig-a")),
    ]
    await assert_run(combined, expected)

    # Pipe form and the aiostream.pipe export are wired up.
    piped = orders | pipe.warehouse(max_substreams=3, max_pages=5)
    await assert_run(piped, expected)

    # The stream remains repeatable.
    await assert_run(combined, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_substreams": 0},
        {"max_substreams": -1},
        {"max_pages": 0},
        {"max_pages": -3},
    ],
)
async def test_invalid_limits_raise(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="must be a positive integer or None"):
        await warehouse(stream.empty(), **kwargs)


@pytest.mark.asyncio
async def test_declaration_exceeding_total_quota_is_reported() -> None:
    events: list[tuple[Any, ...]] = []
    book = ScriptedBook("A", [("page", "a"), ("sign", True, "a")], events)
    orders = ScriptedOrders([PickupOrder("A", 9, sync_opener(book, events))], events)

    async with warehouse(orders, max_substreams=2, max_pages=5).stream() as station:
        with pytest.raises(ValueError, match="exceeds the total"):
            await station.__anext__()

    assert book.opener_called is False
    assert orders.close_count == 1
    assert_no_warehouse_tasks()
