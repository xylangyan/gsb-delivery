from __future__ import annotations

import queue
import threading
from time import monotonic

import pytest

from watchdog.events import FileModifiedEvent
from watchdog.observers.api import EventQueue, ObservedWatch
from watchdog.utils.bricks import QueueAttempt, ReceiptKind

W = ObservedWatch("/first", recursive=False)
W2 = ObservedWatch("/second", recursive=False)


def _event(name: str) -> FileModifiedEvent:
    return FileModifiedEvent(name)


def test_plain_put_keeps_base_queue_return_value():
    q = EventQueue(receipts=True)
    assert q.put(("p", W)) is None
    assert q.put_nowait(("p", W)) is None
    # Attempts are still numbered even though no handle is returned.
    assert q.receipt_for_attempt(0).kind is ReceiptKind.ENQUEUED
    assert q.receipt_for_attempt(1).kind is ReceiptKind.MERGED
    assert q.get() == ("p", W)
    assert q.receipt_count == 3


def test_put_nowait_reports_full_without_enqueuing():
    q = EventQueue(maxsize=1, receipts=True)
    q.put(("first", W))
    with pytest.raises(queue.Full):
        q.put_nowait(("second", W))
    receipt = q.receipt_for_attempt(1)
    assert receipt.kind is ReceiptKind.FULL
    assert receipt.entry is None
    assert q.receipt_count == 2


def test_get_empty_records_not_enqueued():
    q = EventQueue(receipts=True)
    with pytest.raises(queue.Empty):
        q.get_nowait()
    receipt = q.receipt_for_attempt(0)
    assert receipt is not None
    assert receipt.kind is ReceiptKind.NOT_ENQUEUED
    assert receipt.entry is None


def test_event_queue_exposes_the_same_receipt_surface():
    q = EventQueue(receipts=True)
    p = q.put_with_receipt(("p", W))
    assert q.receipt(0) == p.receipt
    assert q.receipt(-1) == p.receipt
    assert q.receipts_after(-1) == (p.receipt,)
    assert q.receipts_after(p.receipt.sequence) == ()
    assert q.attempt(p.number) == p.receipt
    q.get()
    assert q.receipt_count == 2


def test_receipts_are_opt_in():
    q = EventQueue()
    assert not q.receipts_enabled
    assert q.put(("item", W)) is None
    assert q.get() == ("item", W)
    assert q.receipt_log == ()
    q.enable_receipts()
    assert q.receipts_enabled


def test_enqueue_and_dequeue_share_identity():
    q = EventQueue(receipts=True)
    attempt = q.put_with_receipt(("p", W))
    enqueued = attempt.receipt
    assert enqueued.kind is ReceiptKind.ENQUEUED
    assert enqueued.attempt == attempt.number
    assert enqueued.origin_attempt == attempt.number
    assert enqueued.entry is not None

    item, consumer = q.get_with_receipt()
    assert item == ("p", W)
    dequeued = consumer.receipt
    assert dequeued.kind is ReceiptKind.DEQUEUED
    assert dequeued.entry == enqueued.entry
    assert dequeued.origin_attempt == enqueued.origin_attempt
    assert dequeued.item == enqueued.item


def test_each_call_has_its_own_attempt_number():
    q = EventQueue(receipts=True)
    first = q.put_with_receipt(("p", W))
    second = q.put_with_receipt(("p", W))
    assert first.number != second.number
    assert first.receipt.attempt != second.receipt.attempt
    _, third = q.get_with_receipt()
    assert len({first.number, second.number, third.number}) == 3


def test_consecutive_duplicate_merges_into_tail():
    q = EventQueue(receipts=True)
    p = _event("/p")
    original = q.put_with_receipt((p, W))
    merged = q.put_with_receipt((p, W))

    assert original.receipt.kind is ReceiptKind.ENQUEUED
    assert merged.receipt.kind is ReceiptKind.MERGED
    assert merged.receipt.entry == original.receipt.entry
    assert merged.receipt.origin_attempt == original.number
    assert merged.receipt.origin_item == (p, W)
    assert q.qsize() == q.unfinished_tasks == 1


def test_same_literal_event_from_another_watch_keeps_its_own_identity():
    """W2 emitting the same literal event must not collapse onto W's entry."""
    q = EventQueue(receipts=True)
    literal = _event("/same")
    first = q.put_with_receipt((literal, W))
    second = q.put_with_receipt((literal, W2))

    assert first.receipt.kind is ReceiptKind.ENQUEUED
    assert first.receipt.origin_watch == W
    assert second.receipt.kind is ReceiptKind.ENQUEUED
    assert second.receipt.origin_watch == W2
    assert second.receipt.origin_attempt == second.number
    # Distinct queue entries, so the two watches stay distinguishable.
    assert first.receipt.entry != second.receipt.entry
    assert q.qsize() == q.unfinished_tasks == 2

    # The same watch repeating the literal event still merges.
    third = q.put_with_receipt((literal, W2))
    assert third.receipt.kind is ReceiptKind.MERGED
    assert third.receipt.entry == second.receipt.entry
    assert q.qsize() == q.unfinished_tasks == 2


def test_merge_decision_follows_real_order_of_queued_tail():
    """The second producer's outcome depends on what is really queued when it runs.

    Capacity is 1.  ``p`` is dequeued but not ``task_done`` yet (so it does not
    affect capacity).  A first ``q`` producer enqueues; then a consumer takes
    that ``q`` while the second producer is still outside the producer lock.
    When the second producer finally runs, the queue no longer holds ``q``, so
    it must get its own new entry instead of merging.
    """
    q = EventQueue(maxsize=1, receipts=True)
    p = _event("/p")
    qq = _event("/q")

    q.put((p, W))
    item, consumer_p = q.get_with_receipt()
    assert item == (p, W)
    assert consumer_p.receipt.kind is ReceiptKind.DEQUEUED

    first_q = q.put_with_receipt((qq, W))
    assert first_q.receipt.kind is ReceiptKind.ENQUEUED
    assert first_q.receipt.entry is not None
    item, consumer_q = q.get_with_receipt()
    assert item == (qq, W)
    assert consumer_q.receipt.entry == first_q.receipt.entry

    # Only now does the second producer run.
    second_q = q.put_with_receipt((qq, W))
    assert second_q.receipt.kind is ReceiptKind.ENQUEUED
    assert second_q.receipt.entry != first_q.receipt.entry
    assert q.qsize() == 1

    # And when the queue really still holds q, the next producer merges.
    third_q = q.put_with_receipt((qq, W))
    assert third_q.receipt.kind is ReceiptKind.MERGED
    assert third_q.receipt.entry == second_q.receipt.entry
    assert third_q.receipt.origin_attempt == second_q.number


def test_dequeued_receipt_is_not_reoffered_after_resubscribe():
    q = EventQueue(receipts=True)
    delivered = []

    def handler(receipt):
        delivered.append(receipt)

    q.put(("p", W))
    q.put(("p", W))
    item, _consumer = q.get_with_receipt()
    assert item == ("p", W)

    subscription = q.subscribe_receipts(handler, after=0)
    # Receipt 0 (the enqueue) is behind the start position; the merge and the
    # dequeue are both delivered exactly once.
    assert [receipt.sequence for receipt in delivered] == [1, 2]
    assert [receipt.kind for receipt in delivered] == [ReceiptKind.MERGED, ReceiptKind.DEQUEUED]
    subscription.close()

    reopened = q.subscribe_receipts(handler, after=subscription.acknowledged)
    assert reopened.poll() == []
    assert len(delivered) == 2
    reopened.close()


def test_full_queue_attempt_is_not_enqueued():
    q = EventQueue(maxsize=1, receipts=True)
    q.put(("first", W))
    with pytest.raises(queue.Full):
        q.put(("second", W), block=False)
    receipt = q.receipt_for_attempt(1)
    assert receipt is not None
    assert receipt.kind is ReceiptKind.FULL
    assert receipt.entry is None
    assert q.qsize() == 1


def test_timed_out_put_is_only_not_enqueued():
    q = EventQueue(maxsize=1, receipts=True)
    q.put(("first", W))
    with pytest.raises(queue.Full):
        q.put(("second", W), timeout=0.01)
    receipt = q.receipt_for_attempt(1)
    assert receipt is not None
    assert receipt.kind is ReceiptKind.NOT_ENQUEUED
    assert receipt.entry is None
    # Nothing was enqueued and queue accounting is untouched.
    assert q.qsize() == q.unfinished_tasks == 1


def test_pending_attempt_gets_receipt_only_on_completion():
    q = EventQueue(maxsize=1, receipts=True)
    q.put(("first", W))
    started = threading.Event()
    result = {}

    def produce() -> None:
        started.set()
        result["attempt"] = q.put_with_receipt(("second", W), timeout=5)

    worker = threading.Thread(target=produce)
    worker.start()
    assert started.wait(5)
    # Wait until the producer owns an attempt number, still blocked on capacity.
    for _ in range(2000):
        if q._next_attempt == 2:  # noqa: SLF001
            break
        threading.Event().wait(0.001)
    attempt_number = 1
    assert q.receipt_for_attempt(attempt_number) is None

    handle = QueueAttempt(q, attempt_number, ("second", W))
    assert handle.wait(0.01) is None
    # A timed-out wait does not resolve the attempt by itself.
    assert q.receipt_for_attempt(attempt_number) is None

    q.get_nowait()
    q.task_done()
    worker.join(5)
    assert not worker.is_alive()
    assert q.receipt_for_attempt(attempt_number).kind is ReceiptKind.ENQUEUED
    assert handle.wait(0) is not None
    assert handle.receipt.kind is ReceiptKind.ENQUEUED
    assert q.qsize() == 1
    assert [r.kind for r in q.receipt_log] == [
        ReceiptKind.ENQUEUED,
        ReceiptKind.DEQUEUED,
        ReceiptKind.ENQUEUED,
    ]


def test_subscription_replays_without_touching_queue_counts():
    q = EventQueue(receipts=True)
    p = q.put_with_receipt(("p", W))
    merged = q.put_with_receipt(("p", W))
    item, consumer = q.get_with_receipt()
    assert item == ("p", W)

    subscription = q.subscribe_receipts(after=-1)
    replayed = subscription.poll()
    assert [receipt.sequence for receipt in replayed] == [0, 1, 2]
    assert replayed[0] == p.receipt
    assert replayed[1] == merged.receipt
    assert replayed[2] == consumer.receipt
    subscription.close()

    assert q.qsize() == 0
    assert q.unfinished_tasks == 1
    assert q.receipt_count == 3
    q.task_done()
    assert q.unfinished_tasks == 0


def test_subscription_close_and_resume_keeps_acknowledged_position():
    q = EventQueue(receipts=True)
    first = q.put_with_receipt(("p", W))
    subscription = q.subscribe_receipts(after=-1)
    [receipt] = subscription.read()
    assert receipt == first.receipt
    acknowledged = subscription.ack()
    assert acknowledged == receipt.sequence
    subscription.close()

    assert q.qsize() == 1
    assert q.unfinished_tasks == 1
    assert q.receipt_count == 1

    reopened = q.subscribe_receipts(after=acknowledged)
    assert reopened.poll() == []

    second = q.put_with_receipt(("q", W2))
    assert reopened.poll() == [second.receipt]
    reopened.close()


def test_handler_is_not_offered_a_dequeued_receipt_twice():
    q = EventQueue(receipts=True)
    delivered = []

    def handler(receipt):
        delivered.append(receipt)

    q.put(("p", W))
    q.put(("p", W))
    q.get_nowait()

    subscription = q.subscribe_receipts(handler, after=0)
    assert [receipt.sequence for receipt in delivered] == [1, 2]
    assert subscription.acknowledged == 2
    subscription.close()

    # Reopening at the confirmed position must not replay receipt 1 or 2.
    reopened = q.subscribe_receipts(handler, after=subscription.acknowledged)
    assert reopened.poll() == []
    assert len(delivered) == 2
    reopened.close()


def test_subscription_does_not_change_receipt_identity_or_counts():
    q = EventQueue(receipts=True)
    p = q.put_with_receipt(("p", W))
    entry = p.receipt.entry
    subscription = q.subscribe_receipts(after=-1)
    assert subscription.poll() == [p.receipt]
    subscription.close()
    assert q.receipt_count == 1
    assert q.receipt_log[0].entry == entry
    assert q.qsize() == q.unfinished_tasks == 1


def test_ack_validation():
    q = EventQueue(receipts=True)
    subscription = q.subscribe_receipts(after=-1)
    with pytest.raises(ValueError, match="not been recorded"):
        subscription.ack(0)
    q.put(("p", W))
    assert subscription.ack(0) == 0
    with pytest.raises(ValueError, match="backwards"):
        subscription.ack(-1)
    subscription.close()
    with pytest.raises(ValueError, match="closed"):
        subscription.ack()


def test_blocking_read_wakes_on_new_receipt():
    q = EventQueue(receipts=True)
    subscription = q.subscribe_receipts(after=-1)
    started = monotonic()
    result = {}

    def produce() -> None:
        while monotonic() - started < 0.1:
            threading.Event().wait(0.001)
        result["receipt"] = q.put_with_receipt(("p", W)).receipt

    worker = threading.Thread(target=produce)
    worker.start()
    receipts = subscription.read(timeout=5)
    worker.join(5)
    assert len(receipts) == 1
    assert receipts[0].kind is ReceiptKind.ENQUEUED
    assert receipts[0].sequence == result["receipt"].sequence
    subscription.close()
