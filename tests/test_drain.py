"""Tests for the stop-intake (drain) entry point of DrainableQueue."""

import asyncio
import threading
import time

import pytest

from janus import (
    DrainableQueue,
    DrainAcknowledgementError,
    DrainInstruction,
    DrainReceipt,
    DrainRejected,
    DrainState,
    DrainStateError,
)

OLD_SIZE = 2
TICKET_SIZE = 1


class DrainHarness:
    """The canonical sample: U is held, V/W are queued, X waits for a slot."""

    def __init__(self) -> None:
        self.old = DrainableQueue(maxsize=OLD_SIZE)
        self.ticket = DrainableQueue(maxsize=TICKET_SIZE)
        self.old.submit("U")
        self.old.submit("V")
        self.u = self.old.claim("old-consumer")  # U is being verified
        self.old.submit("W")
        # The re-ticketing queue is already full.
        self.ticket.submit("F")
        self.x_error: BaseException | None = None
        self.x_thread = threading.Thread(target=self._put_x)
        self.x_thread.start()

    def _put_x(self) -> None:
        try:
            self.old.submit("X")
        except DrainRejected as exc:
            self.x_error = exc

    def wait_x_blocked(self) -> None:
        while self.old._sync_not_full_waiting != 1:
            time.sleep(0.001)

    def join_x(self) -> None:
        self.x_thread.join(5)
        assert not self.x_thread.is_alive()

    def begin(self) -> None:
        self.old.begin_drain(
            {"V": DrainInstruction.TRANSFER, "W": DrainInstruction.ABOLISH},
            self.ticket,
        )

    def free_ticket_slot(self) -> None:
        filler = self.ticket.sync_q.get()
        assert filler.key == "F"
        self.ticket.sync_q.task_done()

    def assert_no_leftovers(self) -> None:
        assert self.old._sync_not_full_waiting == 0
        assert self.old._async_not_full_waiting == 0
        assert self.ticket._drain_sources == []
        assert self.old.sync_q.qsize() == 0
        assert self.old.sync_q.unfinished_tasks == 0
        assert self.ticket.sync_q.unfinished_tasks == 0


class TestDrainScenario:
    @pytest.mark.asyncio
    async def test_u_signed_first_then_v(self):
        harness = DrainHarness()
        harness.wait_x_blocked()

        harness.begin()
        harness.join_x()

        assert isinstance(harness.x_error, DrainRejected)
        assert harness.x_error.key == "X"
        assert harness.old.receipt_for("V").state is DrainState.TRANSFERRING
        assert harness.old.receipt_for("W").state is DrainState.ABOLISHED
        assert harness.old.receipt_for("U").state is DrainState.HELD
        # The old queue count is zero, yet the round cannot close: V is
        # still waiting for a re-ticketing slot and U is not signed yet.
        assert harness.old.sync_q.qsize() == 0
        assert harness.old.drain_result() is None

        harness.free_ticket_slot()
        v = harness.ticket.sync_q.get()
        assert v.key == "V"
        v_record = harness.old.receipt_for("V")
        assert v_record.state is DrainState.HELD
        assert v_record.transfer_count == 1  # transferred exactly once

        # Sign U first; the round stays open until V is really signed.
        harness.old.acknowledge(harness.u, "old-consumer")
        assert harness.old.drain_result() is None
        harness.old.acknowledge(v, "ticket-consumer")

        result = harness.old.wait_drain(5)
        assert result is not None
        assert harness.old.completion_count == 1
        assert [r.key for r in result.acknowledged] == ["U", "V"]
        assert [r.key for r in result.transferred] == ["V"]
        assert [r.key for r in result.abolished] == ["W"]
        assert [r.key for r in result.rejected] == ["X"]
        harness.assert_no_leftovers()

    @pytest.mark.asyncio
    async def test_v_signed_first_then_u(self):
        harness = DrainHarness()
        harness.wait_x_blocked()
        harness.begin()
        harness.join_x()

        harness.free_ticket_slot()
        v = harness.ticket.sync_q.get()
        harness.old.acknowledge(v, "ticket-consumer")
        assert harness.old.drain_result() is None

        harness.old.acknowledge(harness.u, "old-consumer")
        result = await harness.old.await_drain()

        assert harness.old.completion_count == 1
        assert {r.key for r in result.acknowledged} == {"U", "V"}
        assert harness.old.receipt_for("V").transfer_count == 1
        harness.assert_no_leftovers()

    @pytest.mark.asyncio
    async def test_closeout_happens_only_once(self):
        harness = DrainHarness()
        harness.wait_x_blocked()
        harness.begin()
        harness.join_x()
        harness.free_ticket_slot()

        v = harness.ticket.sync_q.get()
        harness.old.acknowledge(v)
        harness.old.acknowledge(harness.u)

        first = harness.old.wait_drain(5)
        second = await harness.old.await_drain()
        assert first is second
        assert harness.old.completion_count == 1

    @pytest.mark.asyncio
    async def test_cancelled_wait_does_not_restart_transfer(self):
        harness = DrainHarness()
        harness.wait_x_blocked()
        harness.begin()
        harness.join_x()

        waiter = asyncio.ensure_future(harness.old.await_drain())
        await asyncio.sleep(0.02)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        # The registered transfer survives the cancelled wait.
        assert harness.old.drain_result() is None
        v = harness.old.receipt_for("V")
        assert v.state is DrainState.TRANSFERRING
        assert v.transfer_count == 0

        with pytest.raises(DrainStateError):
            harness.begin()

        harness.free_ticket_slot()
        claimed_v = harness.ticket.sync_q.get()
        assert claimed_v.transfer_count == 1
        harness.old.acknowledge(claimed_v)
        harness.old.acknowledge(harness.u)

        result = await harness.old.await_drain()
        assert harness.old.completion_count == 1
        assert [r.key for r in result.transferred] == ["V"]
        harness.assert_no_leftovers()


class TestAdmission:
    @pytest.mark.asyncio
    async def test_new_work_never_enters_old_queue(self):
        harness = DrainHarness()
        harness.wait_x_blocked()
        harness.begin()
        harness.join_x()

        with pytest.raises(DrainRejected):
            harness.old.submit("Y")
        with pytest.raises(DrainRejected):
            await harness.old.asubmit("Z")
        assert harness.old.sync_q.qsize() == 0
        assert all(r.key != "Y" for r in harness.old.receipts())

    @pytest.mark.asyncio
    async def test_async_putter_gets_explicit_rejection(self):
        old = DrainableQueue(maxsize=1)
        await old.asubmit("A")
        putter = asyncio.ensure_future(old.asubmit("B"))
        await asyncio.sleep(0.02)
        assert old._async_not_full_waiting == 1

        old.begin_drain({"A": DrainInstruction.ABOLISH})
        with pytest.raises(DrainRejected):
            await putter
        assert [r.key for r in old.drain_result().rejected] == ["B"]

    @pytest.mark.asyncio
    async def test_unknown_key_defaults_to_abolish(self):
        old = DrainableQueue(maxsize=2)
        old.submit("P")
        old.submit("Q")
        old.begin_drain({"P": DrainInstruction.ABOLISH})
        result = old.wait_drain(5)
        assert {r.key for r in result.abolished} == {"P", "Q"}


class TestTransfers:
    @pytest.mark.asyncio
    async def test_transfer_waits_for_slot_and_keeps_fifo(self):
        old = DrainableQueue(maxsize=3)
        ticket = DrainableQueue(maxsize=1)
        old.submit("A")
        old.submit("B")
        old.submit("C")
        ticket.submit("F")  # target full

        old.begin_drain(
            {
                "A": DrainInstruction.TRANSFER,
                "B": DrainInstruction.TRANSFER,
                "C": DrainInstruction.TRANSFER,
            },
            ticket,
        )
        assert old.drain_result() is None
        assert ticket.sync_q.qsize() == 1

        expected_seqs = {"A": 0, "B": 1, "C": 2}
        filler = ticket.sync_q.get()
        assert filler.key == "F"
        ticket.sync_q.task_done()  # freeing F pumps A into the target

        order = []
        for expected in ("A", "B", "C"):
            # Each claim frees a slot and pumps the next pending transfer
            # in without it ever re-entering the old queue.  acknowledge()
            # performs the resident queue's task_done() itself.
            moved = ticket.sync_q.get()
            order.append(moved.key)
            assert moved.seq == expected_seqs[expected]
            old.acknowledge(moved)
        assert order == ["A", "B", "C"]
        result = old.wait_drain(5)
        assert all(r.transfer_count == 1 for r in result.transferred)
        assert old.completion_count == 1

    @pytest.mark.asyncio
    async def test_transfer_requires_target(self):
        old = DrainableQueue()
        old.submit("A")
        with pytest.raises(ValueError):
            old.begin_drain({"A": DrainInstruction.TRANSFER})

    @pytest.mark.asyncio
    async def test_target_shutdown_abolishes_pending_transfer(self):
        old = DrainableQueue(maxsize=2)
        ticket = DrainableQueue(maxsize=1)
        old.submit("A")
        ticket.submit("F")
        old.begin_drain({"A": DrainInstruction.TRANSFER}, ticket)
        ticket.close()
        await ticket.wait_closed()
        record = old.receipt_for("A")
        assert record.state is DrainState.ABOLISHED


class TestReceiptQueries:
    @pytest.mark.asyncio
    async def test_seq_stage_and_final_signoff_query(self):
        old = DrainableQueue(maxsize=2)
        first = old.submit("one")
        second = old.submit("two")
        assert first.seq == 0
        assert second.seq == 1
        held = old.claim("worker")
        assert held.state is DrainState.HELD
        old.acknowledge(held, "worker")

        record = old.receipt_for("one")
        assert record.seq == 0
        assert record.state is DrainState.ACKED
        assert record.ack_holder == "worker"
        assert record.acknowledged
        assert record.acknowledged_at is not None
        assert [r.key for r in old.receipts()] == ["one", "two"]

    @pytest.mark.asyncio
    async def test_wait_drain_timeout(self):
        old = DrainableQueue(maxsize=1)
        old.submit("A")
        old.begin_drain({"A": DrainInstruction.ABOLISH})
        # nothing pending: closes immediately
        assert old.wait_drain(0.01) is not None

        pending = DrainableQueue(maxsize=1)
        pending.submit("B")
        claimed = pending.claim("worker")
        pending.begin_drain({})
        assert pending.wait_drain(0.01) is None
        pending.acknowledge(claimed)
        assert pending.wait_drain(0.01) is not None

    @pytest.mark.asyncio
    async def test_drain_not_begun(self):
        old = DrainableQueue()
        with pytest.raises(DrainStateError):
            old.wait_drain()
        with pytest.raises(DrainStateError):
            await old.await_drain()


class TestClaims:
    @pytest.mark.asyncio
    async def test_acknowledgement_rules(self):
        old = DrainableQueue(maxsize=2)
        old.submit("A")
        old.submit("B")
        claimed = old.claim("alice")

        # A later confirmation only honours the original claim.
        with pytest.raises(DrainAcknowledgementError):
            old.acknowledge(claimed, "bob")
        old.acknowledge(claimed, "alice")
        with pytest.raises(DrainAcknowledgementError):
            old.acknowledge(claimed, "alice")

        # Queued receipts cannot be signed before being claimed.
        with pytest.raises(DrainAcknowledgementError):
            old.acknowledge(old.receipt_for("B"))

    @pytest.mark.asyncio
    async def test_unclaimed_transfer_cannot_be_signed(self):
        old = DrainableQueue(maxsize=1)
        ticket = DrainableQueue(maxsize=1)
        old.submit("A")
        old.begin_drain({"A": DrainInstruction.TRANSFER}, ticket)
        moved = old.receipt_for("A")
        assert moved.state is DrainState.TRANSFERRED
        with pytest.raises(DrainAcknowledgementError):
            old.acknowledge(moved)
        claimed = ticket.claim("ticket-worker")
        old.acknowledge(claimed, "ticket-worker")

    @pytest.mark.asyncio
    async def test_release_by_number_only(self):
        old = DrainableQueue(maxsize=1)
        old.submit("A")
        claimed = old.claim("alice")

        with pytest.raises(DrainAcknowledgementError):
            old.release(claimed, "bob")
        old.release(claimed, "alice")
        assert old.receipt_for("A").state is DrainState.QUEUED
        reclaimed = old.claim("carol")
        assert reclaimed.key == "A"
        old.acknowledge(reclaimed, "carol")

        with pytest.raises(DrainStateError):
            old.release(reclaimed, "carol")

    @pytest.mark.asyncio
    async def test_release_during_drain_follows_stop_order(self):
        old = DrainableQueue(maxsize=2)
        ticket = DrainableQueue(maxsize=1)
        old.submit("A")
        old.submit("B")
        held = old.claim("worker")
        old.begin_drain(
            {"A": DrainInstruction.TRANSFER, "B": DrainInstruction.ABOLISH},
            ticket,
        )
        # The holder explicitly returns the claimed original.
        old.release(held, "worker")
        transferred = ticket.sync_q.get()
        assert transferred.key == "A"
        old.acknowledge(transferred)
        result = old.wait_drain(5)
        assert [r.key for r in result.transferred] == ["A"]
        assert [r.key for r in result.abolished] == ["B"]

    @pytest.mark.asyncio
    async def test_transferred_receipt_never_handed_over_twice(self):
        old = DrainableQueue(maxsize=1)
        ticket = DrainableQueue(maxsize=1)
        old.submit("A")
        old.begin_drain({"A": DrainInstruction.TRANSFER}, ticket)

        claimed = ticket.claim("ticket-worker")
        assert claimed.transfer_count == 1
        old.release(claimed, "ticket-worker")  # returned by its number
        record = old.receipt_for("A")
        assert record.state is DrainState.QUEUED
        assert record.transfer_count == 1  # no second hand-over
        # It is back on the origin queue, not re-pending a transfer.
        assert "A" not in old._pending_transfers
        reclaimed = old.claim("origin-worker")
        old.acknowledge(reclaimed, "origin-worker")
        result = old.wait_drain(5)
        assert [r.key for r in result.transferred] == ["A"]


class TestAsyncBarrier:
    @pytest.mark.asyncio
    async def test_async_producer_consumer_order_and_closeout(self):
        old = DrainableQueue(maxsize=2)
        ticket = DrainableQueue(maxsize=1)
        first = await old.asubmit("A")
        second = await old.asubmit("B")
        assert (first.seq, second.seq) == (0, 1)

        held = await old.aclaim("async-worker")
        ticket.sync_q.put(DrainReceipt(key="F"))
        old.begin_drain({"B": DrainInstruction.TRANSFER}, ticket)

        ticket.sync_q.get()
        ticket.sync_q.task_done()
        moved = await ticket.aclaim("ticket-worker")
        assert moved.key == "B"
        old.acknowledge(moved, "ticket-worker")
        old.acknowledge(held, "async-worker")

        result = await old.await_drain()
        assert [r.key for r in result.acknowledged] == ["A", "B"]
        assert old.completion_count == 1


class TestQueueSemantics:
    @pytest.mark.asyncio
    async def test_shutdown_close_join_still_work(self):
        old = DrainableQueue(maxsize=2)
        ticket = DrainableQueue(maxsize=1)
        old.submit("A")
        old.submit("B")
        ticket.submit("F")

        join_thread = threading.Thread(target=old.sync_q.join)
        join_thread.start()

        old.begin_drain(
            {"A": DrainInstruction.TRANSFER, "B": DrainInstruction.ABOLISH},
            ticket,
        )
        ticket.sync_q.get()
        ticket.sync_q.task_done()
        moved = ticket.sync_q.get()
        old.acknowledge(moved)
        join_thread.join(5)
        assert not join_thread.is_alive()  # join() released at zero tasks

        old.close()
        ticket.close()
        await old.wait_closed()
        await ticket.wait_closed()
        assert old.closed and ticket.closed

    @pytest.mark.asyncio
    async def test_only_receipts_accepted(self):
        old = DrainableQueue()
        with pytest.raises(TypeError):
            old.sync_q.put(("not", "a receipt"))


class TestRepeatedRounds:
    @pytest.mark.asyncio
    async def test_independent_rounds_leave_no_waiters_or_double_handover(self):
        for _ in range(2):
            harness = DrainHarness()
            harness.wait_x_blocked()
            harness.begin()
            harness.join_x()

            # A round that has begun cannot be started a second time.
            with pytest.raises(DrainStateError):
                harness.begin()

            harness.free_ticket_slot()
            moved = harness.ticket.sync_q.get()
            assert moved.key == "V"
            assert moved.transfer_count == 1  # never handed over twice
            harness.old.acknowledge(harness.u, "old-consumer")
            harness.old.acknowledge(moved, "ticket-consumer")

            result = harness.old.wait_drain(5)
            assert result is not None
            assert harness.old.completion_count == 1
            harness.assert_no_leftovers()
            # The finished queue stays sealed against new work.
            with pytest.raises(DrainRejected):
                harness.old.submit("late")
