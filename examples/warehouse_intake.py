"""Warehouse intake example: ordered whole-booklet delivery.

Reproduces the small acceptance scenario from the task description:

- limits: 3 concurrent substreams, 5 reserved pages total;
- pickup order A (2 pages), B (2), C (2);
- A blocks, B finishes with a good receipt while nothing is delivered yet
  and C cannot open (A+B already reserve 4 of 5 pages);
- A then returns a void receipt: the station receives A's return slip
  first, then B's complete booklet;
- A's handover frees enough quota for C, which runs to its own receipt
  even though the receiver pauses before pulling B.

Run with:  python examples/warehouse_intake.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiostream import Stream, stream
from aiostream.stream.warehouse import (
    AcceptedBooklet,
    PickupOrder,
    ReceiptMessage,
    ReturnSlip,
    warehouse,
)


class Switch:
    """A manual gate used to script concurrency without timing."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._event = asyncio.Event()
        self.entered = asyncio.Event()

    async def wait(self) -> None:
        self.entered.set()
        print(f"  [switch] {self.name} reached")
        await self._event.wait()

    def release(self) -> None:
        self._event.set()
        print(f"  [switch] {self.name} released")


class ScriptedBook:
    """A booklet substream driven by a script of pages/signs/switches."""

    def __init__(self, book_id: str, script: list[Any], trace: list[str]) -> None:
        self.book_id = book_id
        self.script = script
        self.trace = trace
        self.closed = False
        self.closed_event = asyncio.Event()

    def __aiter__(self) -> ScriptedBook:
        return self

    async def __anext__(self) -> Any:
        self.trace.append(f"fetch {self.book_id}")
        while self.script and isinstance(self.script[0], Switch):
            gate = self.script.pop(0)
            await gate.wait()
        if not self.script:
            raise StopAsyncIteration
        return self.script.pop(0)

    async def aclose(self) -> None:
        if not self.closed:
            self.closed = True
            self.trace.append(f"close {self.book_id}")
            self.closed_event.set()
            print(f"  [close] substream {self.book_id} closed once")


async def _run() -> None:
    trace: list[str] = []
    a_block = Switch("A-block")
    c_mid = Switch("C-mid")

    book_a = ScriptedBook(
        "A", [a_block, ReceiptMessage(valid=False, signature="void-A")], trace
    )
    book_b = ScriptedBook(
        "B",
        ["b-page-1", "b-page-2", ReceiptMessage(valid=True, signature="good-B")],
        trace,
    )
    book_c = ScriptedBook(
        "C",
        [
            "c-page-1",
            c_mid,
            "c-page-2",
            ReceiptMessage(valid=True, signature="good-C"),
        ],
        trace,
    )

    def open_a() -> ScriptedBook:
        print("  [open] substream A")
        trace.append("open A")
        return book_a

    def open_b() -> ScriptedBook:
        print("  [open] substream B")
        trace.append("open B")
        return book_b

    def open_c() -> ScriptedBook:
        print("  [open] substream C")
        trace.append("open C")
        return book_c

    order_list: list[PickupOrder[str, Any, Any]] = [
        PickupOrder("A", 2, open_a),
        PickupOrder("B", 2, open_b),
        PickupOrder("C", 2, open_c),
    ]
    orders: Stream[PickupOrder[str, Any, Any]] = stream.iterate(order_list)
    intake = warehouse(orders, max_substreams=3, max_pages=5)

    print("== Phase 1: first pull waits for the ordered head (A) ==")
    async with intake.stream() as station:

        async def first_pull() -> Any:
            return await station.__anext__()

        first = asyncio.create_task(first_pull())

        await a_block.entered.wait()
        await book_b.closed_event.wait()
        await asyncio.sleep(0)
        print(f"  first delivery ready? {first.done()}")
        print(f"  C opened? {'open C' in trace}")

        print("== Phase 2: A gets a void signature ==")
        a_block.release()
        delivery_a = await first
        assert isinstance(delivery_a, ReturnSlip)
        print(
            f"  station received: {delivery_a.booklet_id} -> {delivery_a.reason.value}"
        )

        print("== Phase 3: receiver pauses; C opens and runs to its receipt ==")
        await c_mid.entered.wait()
        print("  C opened after A handover and is waiting at its mid-page gate")
        c_mid.release()
        await book_c.closed_event.wait()
        print("  C reached its good receipt while the receiver was paused")

        print("== Phase 4: receiver pulls the ordered B then C ==")
        delivery_b = await station.__anext__()
        delivery_c = await station.__anext__()
        try:
            await station.__anext__()
        except StopAsyncIteration:
            pass
        else:  # pragma: no cover
            raise AssertionError("warehouse stream should be exhausted")

    for delivery in (delivery_a, delivery_b, delivery_c):
        if isinstance(delivery, AcceptedBooklet):
            print(
                f"  delivered booklet {delivery.booklet_id}: "
                f"pages={delivery.pages} receipt_valid={delivery.receipt.valid}"
            )
        else:
            print(
                f"  delivered return slip {delivery.booklet_id}: "
                f"reason={delivery.reason.value}"
            )

    print("== Lifecycle trace ==")
    for event in trace:
        print(f"  {event}")

    assert isinstance(delivery_a, ReturnSlip) and delivery_a.booklet_id == "A"
    assert isinstance(delivery_b, AcceptedBooklet) and delivery_b.booklet_id == "B"
    assert delivery_b.pages == ("b-page-1", "b-page-2")
    assert isinstance(delivery_c, AcceptedBooklet) and delivery_c.booklet_id == "C"
    assert delivery_c.pages == ("c-page-1", "c-page-2")
    assert trace.index("open B") < trace.index("close B")
    assert trace.index("close B") < trace.index("close A")
    assert trace.index("close A") < trace.index("open C")
    assert book_a.closed and book_b.closed and book_c.closed
    print("All scenario assertions passed.")


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
