"""
Tests for the optional handoff view (交接视图) of the ``pypeln.task`` backend.

The scenario models a batch of return orders split by an async ``flat_map``
pipeline into recyclable materials. Stable ``order_id`` values and original
``line_no`` values let the handoff ledger reconcile sub-rows and closing
status across interleaved runs, failures, early consumer cancellation and a
redo of a single failed order.

The async checks use awaitable local iterators with ``asyncio.Event`` gates
so the failure and cancellation paths are deterministic and independent.
"""

import asyncio
import dataclasses
import json
import threading
import typing as tp

import pytest

import pypeln as pl
from pypeln import utils as pypeln_utils
from pypeln.task.handoff import (
    CANCELLED,
    COMPLETED,
    FAILED,
    HandoffLedger,
    HandoffStatus,
    OrderReceipt,
    Reconciliation,
    RowHandoff,
    handoff_flat_map,
    handoff_view,
)


@dataclasses.dataclass(frozen=True)
class ReturnOrder:
    order_id: str
    title: str = ""


@dataclasses.dataclass(frozen=True)
class RecycleRow:
    order_id: str
    line_no: int
    material: str = ""


class OrderReadError(RuntimeError):
    """Raised by a local awaitable reader when a detail read fails."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


async def _wait_for(predicate: tp.Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting for handoff condition")
        await asyncio.sleep(0.005)


def _receipts_by_order(ledger: HandoffLedger) -> tp.Dict[tp.Any, OrderReceipt]:
    return {receipt.order_id: receipt for receipt in ledger.receipts()}


# ---------------------------------------------------------------------------
# Ordinary flat_map behavior is unchanged when no handoff view is requested
# ---------------------------------------------------------------------------


def test_plain_flat_map_sync_flattens_as_before():
    def pair(x: int) -> tp.Iterator[int]:
        yield x
        yield x + 1

    stage = pl.task.flat_map(pair, [1, 2], workers=1)
    assert stage.handoff is None

    assert list(stage) == [1, 2, 2, 3]


@pl.task.utils.run_test_async
async def test_plain_flat_map_async_flattens_as_before():
    async def pair(x: int) -> tp.AsyncIterator[int]:
        yield x * 10
        yield x * 10 + 1

    stage = pl.task.flat_map(pair, [1, 2], workers=1)
    assert stage.handoff is None

    assert [row async for row in stage] == [10, 11, 20, 21]


@pl.task.utils.run_test_async
async def test_plain_flat_map_zero_rows_and_failure_still_propagate():
    async def empty_order(x: int) -> tp.AsyncIterator[int]:
        if x == 0:
            return
            yield  # pragma: no cover - makes this an async generator
        yield x

    assert [row async for row in pl.task.flat_map(empty_order, [0, 1])] == [1]

    async def failing(x: int) -> tp.AsyncIterator[int]:
        yield x
        raise OrderReadError(f"reader failed for {x}")

    with pytest.raises(OrderReadError):
        async for _ in pl.task.flat_map(failing, [1], workers=1):
            pass


# ---------------------------------------------------------------------------
# Ledger unit state machine (no pipeline needed)
# ---------------------------------------------------------------------------


def test_ledger_completed_zero_row_order_has_one_receipt_no_rows():
    ledger = HandoffLedger()

    order_id = ledger.start_order(ReturnOrder("JIA"))
    assert order_id == "JIA"
    ledger.note_source_finished(order_id)

    receipts = ledger.close_run()

    assert len(receipts) == 1
    receipt = ledger.receipt("JIA")
    assert receipt.status == COMPLETED
    assert receipt.delivered_line_nos == []
    assert receipt.delivered_count == 0
    assert receipt.is_completed and receipt.is_closed


def test_ledger_failed_order_names_delivered_subrow():
    ledger = HandoffLedger(order_id="order_id", line_no="line_no")

    order_id = ledger.start_order(ReturnOrder("YI"))
    row = RecycleRow("YI", 1, "bearing")
    ledger.note_produced(order_id, 1, row, (1, 0))
    ledger.note_delivered_element(pypeln_utils.Element(index=(1, 0), value=row))
    ledger.note_source_failed(order_id, OrderReadError("boom"))

    ledger.close_run()

    receipt = ledger.receipt("YI")
    assert receipt.status == FAILED
    assert receipt.is_failed and not receipt.is_completed
    assert receipt.delivered_line_nos == [1]
    assert receipt.error_type == "OrderReadError"
    assert len(ledger.failed_orders) == 1
    assert ledger.completed_orders == []


def test_ledger_cancelled_order_keeps_queued_second_row_missing():
    ledger = HandoffLedger(order_id="order_id", line_no="line_no")

    order_id = ledger.start_order(ReturnOrder("BING"))
    row1 = RecycleRow("BING", 1, "c1")
    row2 = RecycleRow("BING", 2, "c2")
    ledger.note_produced(order_id, 1, row1, (2, 0))
    ledger.note_produced(order_id, 2, row2, (2, 1))
    ledger.note_delivered_element(pypeln_utils.Element(index=(2, 0), value=row1))
    ledger.note_source_finished(order_id)

    ledger.close_run()

    receipt = ledger.receipt("BING")
    assert receipt.status == CANCELLED
    assert receipt.delivered_line_nos == [1]
    assert receipt.produced_lines == [1, 2]
    assert receipt.missing_lines == [2]
    assert [row.line_no for row in ledger.rows("BING")] == [1]
    assert ledger.cancelled_orders and ledger.failed_orders == []


def test_ledger_redo_reconciles_stable_identities_and_counts_new_rows():
    ledger = HandoffLedger(order_id="order_id", line_no="line_no")

    # Attempt 1: YI delivers line 1 then fails.
    oid = ledger.start_order(ReturnOrder("YI"))
    first = RecycleRow("YI", 1, "bearing-1")
    ledger.note_produced(oid, 1, first, (0, 0))
    ledger.note_delivered_element(pypeln_utils.Element((0, 0), first))
    ledger.note_source_failed(oid, OrderReadError("fail"))
    ledger.close_run()

    # Redo attempt 2 with the same stable ids: line 1 again plus new line 2.
    assert ledger.begin_attempt() == 2
    oid2 = ledger.start_order(ReturnOrder("YI"))
    again = RecycleRow("YI", 1, "bearing-1-recovered")
    extra = RecycleRow("YI", 2, "bearing-2")
    ledger.note_produced(oid2, 1, again, (0, 0))
    ledger.note_produced(oid2, 2, extra, (0, 1))
    ledger.note_delivered_element(pypeln_utils.Element((0, 0), again))
    ledger.note_delivered_element(pypeln_utils.Element((0, 1), extra))
    ledger.note_source_finished(oid2)
    ledger.close_run()

    history = ledger.history("YI")
    assert [r.attempt for r in history] == [1, 2]
    assert history[0].status == FAILED and history[0].delivered_line_nos == [1]
    assert history[1].status == COMPLETED and history[1].delivered_line_nos == [1, 2]

    reconciliation: Reconciliation = ledger.reconcile("YI")
    assert reconciliation.attempts == 2
    assert reconciliation.matched == [("YI", 1)]
    assert reconciliation.new_rows == [("YI", 2)]
    assert reconciliation.matched_count == 1 and reconciliation.new_count == 1

    # The stable identity index remembers the first handoff across attempts.
    assert ("YI", 1) in ledger.delivered_identities
    assert ("YI", 2) in ledger.delivered_identities

    # The report is JSON serializable for downstream reconciliation systems.
    report = ledger.report()
    json.dumps(report)
    assert report["summary"]["orders"] == 1
    assert report["summary"]["completed"] == 1


# ---------------------------------------------------------------------------
# Synchronous iteration path with the handoff view (threaded backend loop)
# ---------------------------------------------------------------------------


def test_handoff_sync_happy_path_records_zero_row_and_two_row_orders():
    ledger = HandoffLedger(order_id="order_id", line_no="line_no")

    def read(order: ReturnOrder) -> tp.Iterator[RecycleRow]:
        if order.order_id == "JIA":
            return
            yield  # pragma: no cover
        yield RecycleRow("BING", 1, "c1")
        yield RecycleRow("BING", 2, "c2")

    stage = pl.task.flat_map(
        read,
        [ReturnOrder("JIA"), ReturnOrder("BING")],
        workers=2,
        handoff=ledger,
    )

    rows = list(stage)
    assert {(row.order_id, row.line_no) for row in rows} == {("BING", 1), ("BING", 2)}

    receipts = _receipts_by_order(ledger)
    assert receipts["JIA"].status == COMPLETED
    assert receipts["JIA"].delivered_line_nos == []
    assert receipts["BING"].status == COMPLETED
    assert receipts["BING"].delivered_line_nos == [1, 2]


def test_handoff_sync_failure_receipt_keeps_already_delivered_row():
    gate = threading.Event()
    ledger = HandoffLedger(order_id="order_id", line_no="line_no")

    def read(order: ReturnOrder) -> tp.Iterator[RecycleRow]:
        if order.order_id == "JIA":
            return
            yield  # pragma: no cover
        yield RecycleRow("YI", 1, "bearing")
        # Block the local reader until the consumer has taken line 1.
        assert gate.wait(timeout=5)
        raise OrderReadError("sync detail read failed")

    stage = pl.task.flat_map(
        read,
        [ReturnOrder("JIA"), ReturnOrder("YI")],
        workers=2,
        handoff=ledger,
    )

    iterator = iter(stage)
    first = next(iterator)
    assert (first.order_id, first.line_no) == ("YI", 1)

    gate.set()
    with pytest.raises(OrderReadError):
        next(iterator)

    receipts = _receipts_by_order(ledger)
    # The zero-row order is settled by its own completion, never by YI failure.
    assert receipts["JIA"].status == COMPLETED
    assert receipts["JIA"].delivered_line_nos == []
    assert receipts["YI"].status == FAILED
    assert receipts["YI"].delivered_line_nos == [1]


def test_flat_map_ledger_kwarg_sync_dict_rows():
    # The plain flat_map call accepts ``ledger=`` as an alias of ``handoff=``.
    ledger = HandoffLedger(order_id="order_id", line_no="line_no")

    def sync_read(order: tp.Dict[str, str]) -> tp.Iterator[tp.Dict[str, tp.Any]]:
        yield {"order_id": "YI", "line_no": 1}

    stage = pl.task.flat_map(sync_read, [{"order_id": "YI"}], ledger=ledger)
    assert stage.handoff is ledger
    assert list(stage) == [{"order_id": "YI", "line_no": 1}]
    assert ledger.receipt("YI").status == COMPLETED
    assert ledger.receipt("YI").delivered_line_nos == [1]


# ---------------------------------------------------------------------------
# Async scenario: three original orders interleaved, failure path
# ---------------------------------------------------------------------------


async def _run_failure_scenario(
    ledger: tp.Optional[HandoffLedger] = None,
) -> HandoffLedger:
    """JIA=0 rows (completion receipt); YI=1 row then read failure; BING=2 rows."""
    ledger = ledger or HandoffLedger(order_id="order_id", line_no="line_no")

    yi_fail_gate = asyncio.Event()
    bing_second_gate = asyncio.Event()
    bing_reader_finished = asyncio.Event()

    async def read_jia(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        assert order.order_id == "JIA"
        return
        yield  # pragma: no cover - async generator with zero yields

    async def read_yi(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        yield RecycleRow("YI", 1, "bearing-B1")
        await yi_fail_gate.wait()
        raise OrderReadError("YI detail read failed at line 2")

    async def read_bing(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        try:
            yield RecycleRow("BING", 1, "motor-C1")
            await bing_second_gate.wait()
            yield RecycleRow("BING", 2, "motor-C2")
        finally:
            bing_reader_finished.set()

    readers = {"JIA": read_jia, "YI": read_yi, "BING": read_bing}
    orders = [ReturnOrder("JIA"), ReturnOrder("YI"), ReturnOrder("BING")]

    stage = pl.task.flat_map(
        lambda order: readers[order.order_id](order),
        orders,
        workers=3,
        maxsize=0,
        handoff=ledger,
    )

    stream = stage.__aiter__()

    first = await stream.__anext__()
    assert (first.order_id, first.line_no) == ("YI", 1)

    # Let BING produce and hand over both rows before releasing YI's failure.
    bing_second_gate.set()
    second = await stream.__anext__()
    assert (second.order_id, second.line_no) == ("BING", 1)
    third = await stream.__anext__()
    assert (third.order_id, third.line_no) == ("BING", 2)

    await bing_reader_finished.wait()
    await asyncio.sleep(0.05)

    yi_fail_gate.set()
    with pytest.raises(OrderReadError):
        await stream.__anext__()

    return ledger


@pl.task.utils.run_test_async
async def test_handoff_failure_interleaved_three_orders():
    ledger = await _run_failure_scenario()
    receipts = _receipts_by_order(ledger)

    # 甲: valid order with zero recyclable pieces -> one completion receipt,
    # zero sub-rows, and it is not closed by 乙's failure.
    assert set(receipts) == {"JIA", "YI", "BING"}
    assert receipts["JIA"].status == COMPLETED
    assert receipts["JIA"].delivered_line_nos == []

    # 乙: first sub-row already handed downstream; receipt names it and the
    # order stays failed (cannot be closed as complete).
    assert receipts["YI"].status == FAILED
    assert receipts["YI"].delivered_line_nos == [1]
    assert receipts["YI"].error_type == "OrderReadError"
    assert not receipts["YI"].is_completed

    # 丙: both rows handed before the failure; its receipt is unaffected.
    assert receipts["BING"].status == COMPLETED
    assert receipts["BING"].delivered_line_nos == [1, 2]

    assert ledger.summary() == {
        "orders": 3,
        "completed": 2,
        "failed": 1,
        "cancelled": 0,
        "rows_delivered": 3,
    }


# ---------------------------------------------------------------------------
# Async scenario: consumer cancellation after BING's first row
# ---------------------------------------------------------------------------


async def _run_cancellation_scenario(
    ledger: tp.Optional[HandoffLedger] = None,
) -> HandoffLedger:
    ledger = ledger or HandoffLedger(order_id="order_id", line_no="line_no")

    async def read_jia(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        return
        yield  # pragma: no cover

    async def read_bing(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        yield RecycleRow("BING", 1, "pump-C1")
        # Producer prepares the second row while the consumer is still alive.
        await asyncio.sleep(0.02)
        yield RecycleRow("BING", 2, "pump-C2")

    stage = pl.task.flat_map(
        lambda order: read_jia(order) if order.order_id == "JIA" else read_bing(order),
        [ReturnOrder("JIA"), ReturnOrder("BING")],
        workers=2,
        handoff=ledger,
    )

    stream = stage.__aiter__()
    first = await stream.__anext__()
    assert (first.order_id, first.line_no) == ("BING", 1)

    # The second row is produced and queued before the consumer closes.
    await _wait_for(lambda: 2 in ledger.receipt("BING").produced_lines)
    await asyncio.sleep(0.05)
    assert ledger.receipt("BING").produced_lines == [1, 2]

    # Downstream closes the consumption iterator right after the first row.
    await stream.aclose()

    return ledger


@pl.task.utils.run_test_async
async def test_handoff_cancellation_after_first_row_does_not_complete_bing():
    ledger = await _run_cancellation_scenario()
    receipts = _receipts_by_order(ledger)

    # 甲 still gets its zero-row completion receipt; cancellation of the
    # consumer must not close or fail any other original order.
    assert receipts["JIA"].status == COMPLETED
    assert receipts["JIA"].delivered_line_nos == []

    # 丙: line 1 was handed, line 2 was already queued but never consumed;
    # the handoff account must not mark 丙 complete.
    assert receipts["BING"].status == CANCELLED
    assert receipts["BING"].delivered_line_nos == [1]
    assert receipts["BING"].produced_lines == [1, 2]
    assert receipts["BING"].missing_lines == [2]
    assert [row.line_no for row in ledger.rows("BING")] == [1]

    assert ledger.failed_orders == []
    assert [r.order_id for r in ledger.cancelled_orders] == ["BING"]


# ---------------------------------------------------------------------------
# Redo of YI only: stable ids reconcile across attempts
# ---------------------------------------------------------------------------


@pl.task.utils.run_test_async
async def test_handoff_redo_yi_reconciles_stable_identities():
    ledger = await _run_failure_scenario()

    # Re-run only 乙 with the same stable original order id and line numbers.
    assert ledger.begin_attempt(run_id="YI-redo") == 2

    async def read_yi_redo(order: ReturnOrder) -> tp.AsyncIterator[RecycleRow]:
        yield RecycleRow("YI", 1, "bearing-B1-recovered")
        yield RecycleRow("YI", 2, "bearing-B2")

    stage = pl.task.flat_map(
        read_yi_redo,
        [ReturnOrder("YI", "乙-重办")],
        workers=1,
        handoff=ledger,
    )

    rows = [row async for row in stage]
    assert [(row.order_id, row.line_no) for row in rows] == [("YI", 1), ("YI", 2)]

    latest = ledger.receipt("YI")
    history = ledger.history("YI")
    reconciliation = ledger.reconcile("YI")

    assert latest.status == COMPLETED
    assert latest.attempt == 2
    assert latest.delivered_line_nos == [1, 2]

    assert len(history) == 2
    assert history[0].status == FAILED
    assert history[0].delivered_line_nos == [1]
    assert history[1].status == COMPLETED
    assert history[1].delivered_line_nos == [1, 2]

    # The already-delivered first item keeps its identity; the extra row is
    # counted separately as a new handoff.
    assert reconciliation.matched == [("YI", 1)]
    assert reconciliation.new_rows == [("YI", 2)]

    # The redo does not alter the closing state of 甲 and 丙 from run one.
    assert ledger.receipt("JIA").status == COMPLETED
    assert ledger.receipt("JIA").delivered_line_nos == []
    assert ledger.receipt("BING").status == COMPLETED
    assert ledger.receipt("BING").delivered_line_nos == [1, 2]


# ---------------------------------------------------------------------------
# API surface: factory, helper, keyword aliases and dict-style payloads
# ---------------------------------------------------------------------------


def test_handoff_public_api_aliases_and_factory():
    assert pl.task.HandoffLedger is HandoffLedger
    assert pl.task.HandoffView is HandoffLedger
    assert pl.task.HandoffTracker is HandoffLedger
    assert pl.task.HandoffRecorder is HandoffLedger
    assert pl.task.HandoffBook is HandoffLedger
    assert pl.task.OrderReceipt is OrderReceipt
    assert pl.task.RowHandoff is RowHandoff
    assert pl.task.Reconciliation is Reconciliation
    assert pl.task.HandoffStatus is HandoffStatus
    assert callable(pl.task.handoff_view)
    assert callable(pl.task.handoff_flat_map)

    view = handoff_view(order_id="order_id", line_no="line_no")
    assert isinstance(view, HandoffLedger)

    existing = HandoffLedger()
    assert handoff_view(ledger=existing) is existing


@pl.task.utils.run_test_async
async def test_handoff_flat_map_helper_with_dict_rows():
    # Dict payloads with string key accessors exercise the mapping path and
    # the dedicated handoff_flat_map helper.
    ledger = handoff_view(order_id="order_id", line_no="line_no")

    async def read_rows(order: tp.Dict[str, str]) -> tp.AsyncIterator[tp.Dict[str, tp.Any]]:
        if order["order_id"] == "JIA":
            return
            yield  # pragma: no cover
        yield {"order_id": "BING", "line_no": 1, "material": "a"}
        yield {"order_id": "BING", "line_no": 2, "material": "b"}

    stage = handoff_flat_map(
        read_rows,
        [{"order_id": "JIA"}, {"order_id": "BING"}],
        ledger=ledger,
        workers=2,
    )
    assert stage.handoff is ledger

    rows = [row async for row in stage]
    assert {(row["order_id"], row["line_no"]) for row in rows} == {
        ("BING", 1),
        ("BING", 2),
    }

    receipts = _receipts_by_order(ledger)
    assert receipts["JIA"].status == COMPLETED
    assert receipts["JIA"].delivered_line_nos == []
    assert receipts["BING"].status == COMPLETED
    assert receipts["BING"].delivered_line_nos == [1, 2]
