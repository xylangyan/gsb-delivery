"""
Handoff view for the ``pypeln.task`` backend — return-order recycling demo.

A batch of return orders is split by an async ``flat_map`` pipeline into
recyclable material rows. Each order has a stable ``order_id`` and every
detail row carries its original ``line_no``. The optional
:class:`pypeln.task.HandoffLedger` (``handoff=``) records one receipt per
original order and distinguishes:

* 甲 (``"JIA"``): a valid order with **0** recyclable items -> one completed
  receipt and zero sub-rows;
* 乙 (``"YI"``): hands over line 1 and then its reader fails -> a failed
  receipt that names the already-delivered sub-row; the order cannot be closed;
* 丙 (``"BING"``): has two rows; the downstream closes the consumption
  iterator after receiving line 1 even though line 2 is already queued ->
  丙 is recorded as cancelled, never completed;
* re-running only 乙 with the same stable ids reconciles the delivered
  ``("YI", 1)`` identity and counts the extra ``("YI", 2)`` separately.

Run with::

    .venv/bin/python examples/handoff_return_orders.py

The script uses awaitable local async iterators with ``asyncio.Event`` gates
so the failure and cancellation paths are exercised deterministically and
independently.
"""

from __future__ import annotations

import asyncio
import dataclasses
import typing as tp

import pypeln as pl


@dataclasses.dataclass(frozen=True)
class ReturnOrder:
    order_id: str
    title: str = ""


@dataclasses.dataclass(frozen=True)
class RecycleRow:
    order_id: str
    line_no: int
    material: str


class OrderReadError(RuntimeError):
    """Raised by a local awaitable reader when an order detail read fails."""


async def wait_for(predicate: tp.Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting for handoff condition")
        await asyncio.sleep(0.005)


def print_report(title: str, ledger: pl.task.HandoffLedger) -> None:
    print(f"\n=== {title} ===")
    print(f"summary: {ledger.summary()}")
    for receipt in ledger.receipts():
        print(
            f"  receipt order={receipt.order_id!r} status={receipt.status:<9} "
            f"attempt={receipt.attempt} delivered={receipt.delivered_line_nos} "
            f"produced={receipt.produced_lines} missing={receipt.missing_lines}"
            + (f" error={receipt.error_type}: {receipt.error}" if receipt.error else "")
        )


async def run_failure_scenario() -> pl.task.HandoffLedger:
    """Three original orders interleaved; 乙 fails after delivering line 1."""
    ledger = pl.task.HandoffLedger(order_id="order_id", line_no="line_no")

    yi_fail_gate = asyncio.Event()
    bing_second_gate = asyncio.Event()
    bing_reader_finished = asyncio.Event()

    async def read_jia(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        # 甲 has zero recyclable pieces: the iterator simply ends.
        if order.order_id != "JIA":
            raise AssertionError(order)
        return
        yield  # pragma: no cover - marks this an async generator

    async def read_yi(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        yield RecycleRow("YI", 1, "bearing-B1")
        # The first sub-row has been handed downstream; the next read fails.
        await yi_fail_gate.wait()
        raise OrderReadError("YI detail read failed at line 2")

    async def read_bing(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        try:
            yield RecycleRow("BING", 1, "motor-C1")
            await bing_second_gate.wait()
            yield RecycleRow("BING", 2, "motor-C2")
        finally:
            bing_reader_finished.set()

    readers = {
        "JIA": read_jia,
        "YI": read_yi,
        "BING": read_bing,
    }

    orders = [
        ReturnOrder("JIA", "甲-零回收件"),
        ReturnOrder("YI", "乙-读取失败"),
        ReturnOrder("BING", "丙-两件"),
    ]

    stage = pl.task.flat_map(
        lambda order: readers[order.order_id](order),
        orders,
        workers=3,
        maxsize=0,
        handoff=ledger,
    )

    stream = stage.__aiter__()

    first = await stream.__anext__()
    assert (first.order_id, first.line_no) == ("YI", 1), first
    print(f"[failure] downstream received first row: {first}")

    # Let 丙 produce its second row and let its reader fully settle.
    bing_second_gate.set()
    second = await stream.__anext__()
    assert (second.order_id, second.line_no) == ("BING", 1), second
    third = await stream.__anext__()
    assert (third.order_id, third.line_no) == ("BING", 2), third
    await bing_reader_finished.wait()
    await asyncio.sleep(0.05)

    # Only now release 乙's failing read.
    yi_fail_gate.set()
    try:
        await stream.__anext__()
        raise AssertionError("expected the 乙 read failure to propagate")
    except OrderReadError as exc:
        print(f"[failure] pipeline reported the reader failure: {exc}")

    receipts = {receipt.order_id: receipt for receipt in ledger.receipts()}

    assert receipts["JIA"].status == pl.task.HandoffStatus.COMPLETED
    assert receipts["JIA"].delivered_line_nos == []
    assert receipts["YI"].status == pl.task.HandoffStatus.FAILED
    assert receipts["YI"].delivered_line_nos == [1]
    assert receipts["YI"].error_type == "OrderReadError"
    assert receipts["YI"].is_failed and not receipts["YI"].is_completed
    assert receipts["BING"].status == pl.task.HandoffStatus.COMPLETED
    assert receipts["BING"].delivered_line_nos == [1, 2]

    print_report("failure run receipts", ledger)
    return ledger


async def run_cancellation_scenario() -> pl.task.HandoffLedger:
    """Consumer closes after 丙's first row; the queued second row is not handed."""
    ledger = pl.task.HandoffLedger(order_id="order_id", line_no="line_no")

    async def read_jia(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        return
        yield  # pragma: no cover

    async def read_bing(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        yield RecycleRow("BING", 1, "pump-C1")
        # Producer keeps going and prepares the second row in the queue.
        await asyncio.sleep(0.02)
        yield RecycleRow("BING", 2, "pump-C2")

    orders = [ReturnOrder("JIA"), ReturnOrder("BING")]

    stage = pl.task.flat_map(
        lambda order: read_jia(order) if order.order_id == "JIA" else read_bing(order),
        orders,
        workers=2,
        handoff=ledger,
    )

    stream = stage.__aiter__()
    first = await stream.__anext__()
    assert (first.order_id, first.line_no) == ("BING", 1), first
    print(f"[cancel] downstream received first row and closes: {first}")

    # Wait until the producer has prepared line 2 (it is recorded as produced
    # and enqueued) before the consumer closes the iteration.
    await wait_for(lambda: 2 in ledger.receipt("BING").produced_lines)
    await asyncio.sleep(0.05)
    assert ledger.receipt("BING").produced_lines == [1, 2]

    await stream.aclose()
    print("[cancel] consumption iterator closed")

    receipts = {receipt.order_id: receipt for receipt in ledger.receipts()}

    assert receipts["JIA"].status == pl.task.HandoffStatus.COMPLETED
    assert receipts["JIA"].delivered_line_nos == []
    assert receipts["BING"].status == pl.task.HandoffStatus.CANCELLED
    assert receipts["BING"].delivered_line_nos == [1]
    assert receipts["BING"].missing_lines == [2]
    assert [row.line_no for row in ledger.rows("BING")] == [1]
    assert ledger.failed_orders == []

    print_report("cancellation run receipts", ledger)
    return ledger


async def run_redo_scenario(ledger: pl.task.HandoffLedger) -> None:
    """Re-run only 乙; stable ids reconcile the old first row and new rows."""
    ledger.begin_attempt(run_id="YI-redo")

    async def read_yi_redo(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        # Same stable order id and the same original line 1 identity as the
        # failed first attempt; line 2 is newly received in the redo.
        yield RecycleRow("YI", 1, "bearing-B1-recovered")
        yield RecycleRow("YI", 2, "bearing-B2")

    stage = pl.task.flat_map(
        read_yi_redo,
        [ReturnOrder("YI", "乙-重办")],
        workers=1,
        handoff=ledger,
    )

    rows = [row async for row in stage]
    identities = [(row.order_id, row.line_no) for row in rows]
    print(f"\n[redo] re-delivered flattened rows: {identities}")
    assert identities == [("YI", 1), ("YI", 2)]

    latest = ledger.receipt("YI")
    history = ledger.history("YI")
    reconciliation = ledger.reconcile("YI")

    assert latest.status == pl.task.HandoffStatus.COMPLETED
    assert latest.delivered_line_nos == [1, 2]
    assert len(history) == 2
    assert history[0].status == pl.task.HandoffStatus.FAILED
    assert history[0].delivered_line_nos == [1]
    assert history[1].status == pl.task.HandoffStatus.COMPLETED
    assert history[1].delivered_line_nos == [1, 2]
    assert reconciliation.matched == [("YI", 1)]
    assert reconciliation.new_rows == [("YI", 2)]

    # The redo must not change the closing state of the other original orders.
    assert ledger.receipt("JIA").status == pl.task.HandoffStatus.COMPLETED
    assert ledger.receipt("BING").status == pl.task.HandoffStatus.COMPLETED

    print_report("after YI redo (latest receipt per order)", ledger)
    print("[redo] reconciliation:", reconciliation.to_dict())


async def check_plain_flat_map_async() -> None:
    async def async_pair(x: int) -> tp.AsyncIterator[int]:
        yield x * 10

    async_out = [row async for row in pl.task.flat_map(async_pair, [1, 2])]
    assert async_out == [10, 20], async_out
    print(f"[plain] ordinary async flat_map output unchanged: {async_out}")


def check_plain_flat_map_sync() -> None:
    # The synchronous `list(stage)` path drives pypeln's own background loop
    # from the calling thread, so it must not be invoked inside a running
    # asyncio loop (the sync iterator polls while workers run on the loop).
    def pair(x: int) -> tp.Iterator[int]:
        yield x
        yield x + 1

    sync_out = list(pl.task.flat_map(pair, [1, 2], workers=1))
    assert sync_out == [1, 2, 2, 3], sync_out
    print(f"[plain] ordinary sync flat_map output unchanged: {sync_out}")


async def main_async() -> None:
    await check_plain_flat_map_async()
    ledger = await run_failure_scenario()
    await run_cancellation_scenario()
    await run_redo_scenario(ledger)
    print("\nAll handoff scenario checks passed.")


def main() -> None:
    check_plain_flat_map_sync()
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
