"""Behavioral coverage for the delivery receipt subsystem.

These tests exercise the contract described by the task:

* one full destination and one filtered quality destination, each confirmed by
  its own filter decision and real write result (including async sinks);
* point-in-time (watermark) receipts that wait for a specified range, with
  out-of-order completion;
* event identity: identical literal text are distinct events, while the same
  ``event_id`` is recognised as a redelivery;
* multiple independent waiters, cancellation of one waiter, re-waiting on the
  same batch and inspection of original records vs still-pending results;
* destination failure reporting and recovery through the same redelivery id;
* explicit back-pressure (defer / block / raise) with no silent loss and
  bounded control-process memory when the quality destination is blocked;
* full-destination throughput staying at >= 70% of the unblocked baseline;
* real multiprocessing (spawn and fork) with asynchronous destinations and a
  cross-process journal receipt.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import resource
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import loguru
from loguru import logger
from loguru._receipt import (
    DEFERRED,
    DELIVERED,
    FAILED,
    FILTERED,
    PENDING,
    BackpressureDeferred,
    DeliveryTracker,
    JournalBroker,
    ReceiptCancelled,
)
from loguru.receipt import (
    Ack,
    ReceiptTracker,
    DeliveryReceipt,
)

WORKSPACE = Path(loguru.__file__).resolve().parent.parent
MIB = 1024 * 1024


@pytest.fixture
def trackers():
    created = []

    def make(*args, **kwargs):
        tracker = DeliveryTracker(*args, **kwargs)
        created.append(tracker)
        return tracker

    yield make

    for tracker in created:
        try:
            tracker.close(timeout=10)
        except Exception:
            pass


def test_public_api_is_exported_from_multiple_paths():
    assert ReceiptTracker is DeliveryTracker
    assert DeliveryReceipt is loguru.Receipt
    assert Ack is loguru.Receipt
    assert loguru.DeliveryTracker is DeliveryTracker
    assert loguru.ReceiptResult is not None
    assert loguru.JournalBroker is JournalBroker


def test_equal_literal_text_are_distinct_events_but_same_id_is_redelivery(trackers):
    tracker = trackers(max_events=1000)
    tracker.add_destination("full", lambda message: None)
    tracker.add_destination("quality", lambda message: None)

    first = tracker.emit("identical business line")
    second = tracker.emit("identical business line")

    assert first.event.event_id != second.event.event_id
    assert first.event.seq != second.event.seq
    assert first.event.message == second.event.message == "identical business line"

    redelivery = tracker.emit("identical business line", event_id=first.event.event_id)
    assert redelivery.redelivered is True
    assert redelivery.event.seq == first.event.seq
    assert redelivery.event.event_id == first.event.event_id
    assert redelivery.event.deliveries == 2

    records = list(tracker._events.values())
    assert len(records) == 2
    same_id_records = [record for record in records if record.event_id == first.event.event_id]
    assert len(same_id_records) == 1
    assert same_id_records[0].deliveries == 2

    result = tracker.receipt(up_to=2).wait(timeout=5)
    assert result.complete and result.ok
    assert [event.event_id for event in result.events] == [
        first.event.event_id,
        second.event.event_id,
    ]


def test_receipt_confirms_each_destination_by_its_filter_and_write_result(trackers):
    full_written = []
    quality_written = []
    quality_errors = []

    async def quality_sink(message):
        await asyncio.sleep(0.01)
        quality_written.append(message)

    tracker = trackers()
    tracker.add_destination("full", full_written.append)
    tracker.add_destination(
        "quality",
        quality_sink,
        filter=lambda record: record["extra"].get("tier") == "quality",
    )

    events = [
        ("all-1", None),
        ("q-1", {"tier": "quality"}),
        ("all-2", None),
        ("q-2", {"tier": "quality"}),
        ("all-3", {"tier": "other"}),
    ]
    for message, extra in events:
        tracker.emit(message, extra=extra)

    result = tracker.wait_for(up_to=5, timeout=10)

    assert result.complete and result.ok
    full_report = result.destinations["full"]
    quality_report = result.destinations["quality"]
    assert full_report.delivered == 5
    assert quality_report.delivered == 2
    assert quality_report.filtered == 3
    assert full_written == [message for message, _ in events]
    assert quality_written == ["q-1", "q-2"]
    assert quality_errors == []

    assert quality_report.states[1] == FILTERED
    assert quality_report.states[2] == DELIVERED
    assert quality_report.states[3] == FILTERED
    assert quality_report.states[4] == DELIVERED
    assert quality_report.states[5] == FILTERED


def test_async_destination_confirms_real_completion_and_out_of_order(trackers):
    completion_order = []

    async def reordering_sink(message):
        delays = {"slow-first": 0.25, "middle-second": 0.05, "fast-third": 0.01}
        await asyncio.sleep(delays[message])
        completion_order.append(message)

    tracker = trackers()
    tracker.add_destination("full", lambda message: None)
    tracker.add_destination("quality", reordering_sink, concurrency=8)

    started = time.perf_counter()
    tracker.emit("slow-first")
    tracker.emit("middle-second")
    tracker.emit("fast-third")
    result = tracker.receipt(up_to=3, destinations=["quality"]).wait(timeout=10)
    elapsed = time.perf_counter() - started

    assert result.complete and result.ok
    assert completion_order == ["fast-third", "middle-second", "slow-first"]
    assert elapsed >= 0.22


def test_watermark_receipt_is_a_point_in_time_boundary(trackers):
    full_written = []
    tracker = trackers()
    tracker.add_destination("full", full_written.append)

    tracker.emit("before-1")
    tracker.emit("before-2")
    watermark = tracker.mark()
    assert watermark == 2

    receipt = tracker.receipt(up_to=watermark)
    first_result = receipt.wait(timeout=5)
    assert first_result.complete
    assert [event.message for event in first_result.events] == ["before-1", "before-2"]
    assert first_result.to_seq == 2

    tracker.emit("after-1")
    tracker.emit("after-2")

    assert receipt.result is first_result
    assert len(receipt.result.events) == 2

    later = tracker.receipt().wait(timeout=5)
    assert later.to_seq == 4
    assert [event.message for event in later.events] == [
        "before-1",
        "before-2",
        "after-1",
        "after-2",
    ]


def test_cancel_one_waiter_others_complete_and_same_batch_rewaits(trackers):
    gate = threading.Event()
    quality_written = []

    def blocking_quality(message):
        gate.wait(10)
        quality_written.append(message)

    tracker = trackers(max_pending_items=100)
    tracker.add_destination("full", lambda message: None)
    tracker.add_destination("quality", blocking_quality)

    for index in range(3):
        tracker.emit("batch-event-%d" % index)

    receipt = tracker.receipt(up_to=3)
    cancelled_waiter = receipt.waiter()
    surviving_waiter = receipt.waiter()
    boxes = {}

    def wait_in_thread(waiter, key):
        try:
            boxes[key] = ("result", waiter.wait(timeout=15))
        except BaseException as exc:  # noqa: BLE001 - recorded for assertions
            boxes[key] = ("error", exc)

    thread_cancel = threading.Thread(target=wait_in_thread, args=(cancelled_waiter, "cancel"))
    thread_survive = threading.Thread(target=wait_in_thread, args=(surviving_waiter, "survive"))
    thread_cancel.start()
    thread_survive.start()

    time.sleep(0.3)
    cancelled_waiter.cancel()
    thread_cancel.join(5)
    assert not thread_cancel.is_alive()
    assert boxes["cancel"][0] == "error"
    assert isinstance(boxes["cancel"][1], ReceiptCancelled)

    assert thread_survive.is_alive()
    gate.set()
    thread_survive.join(5)
    assert not thread_survive.is_alive()
    assert boxes["survive"][0] == "result"
    surviving_result = boxes["survive"][1]
    assert surviving_result.complete and surviving_result.ok

    rewaited = receipt.wait(timeout=5)
    assert rewaited is receipt.result
    assert rewaited.complete
    assert receipt.waiter().wait(timeout=1).complete is True

    assert quality_written == ["batch-event-0", "batch-event-1", "batch-event-2"]


def test_destination_failure_reports_records_pending_and_recovery(trackers):
    gate = threading.Event()
    full_written = []
    quality_written = []
    failure_attempts = {"bad": 0}

    def flaky_quality(message):
        if message == "bad":
            failure_attempts["bad"] += 1
            if failure_attempts["bad"] == 1:
                raise RuntimeError("quality write boom")
        if message == "hold":
            gate.wait(10)
        quality_written.append(message)

    tracker = trackers(max_pending_items=100)
    tracker.add_destination("full", full_written.append)
    tracker.add_destination("quality", flaky_quality)

    tracker.emit("ok-1")
    tracker.emit("bad", event_id="evt-bad")
    tracker.emit("hold")

    receipt = tracker.receipt(up_to=3)
    partial = receipt.wait(timeout=1.0)
    assert partial.complete is False
    assert partial.ok is False

    assert [event.message for event in partial.events] == ["ok-1", "bad", "hold"]
    assert [(item.seq, item.destination, item.state) for item in partial.pending] == [
        (3, "quality", PENDING)
    ]
    assert len(partial.failures) == 1
    failure = partial.failures[0]
    assert (failure.seq, failure.event_id, failure.destination) == (2, "evt-bad", "quality")
    assert failure.error_type == "RuntimeError"
    assert "quality write boom" in failure.error_message
    assert partial.destinations["full"].delivered == 3
    assert partial.destinations["quality"].failed == 1
    assert partial.destinations["quality"].pending == 1
    report_text = partial.report()
    assert "FAILED" in report_text and "PENDING" in report_text

    gate.set()
    settled = receipt.wait(timeout=10)
    assert settled.complete is True
    assert settled.ok is False
    assert settled.destinations["quality"].counts == {
        DELIVERED: 2,
        FAILED: 1,
    }

    recovery = tracker.redeliver("evt-bad", destinations=["quality"])
    assert recovery.redelivered is True
    assert recovery.admissions["quality"].state == PENDING
    recovered = tracker.receipt(up_to=3).wait(timeout=10)
    assert recovered.complete and recovered.ok
    assert recovered.destinations["quality"].delivered == 3
    assert failure_attempts["bad"] == 2

    assert receipt.result.ok is False
    assert receipt.result.destinations["quality"].failed == 1


def test_backpressure_gives_explicit_defer_and_retry_delivers_everything(trackers):
    gate = threading.Event()
    quality_written = []

    def blocked_quality(message):
        gate.wait(10)
        quality_written.append(message)

    tracker = trackers(backpressure="defer", max_events=100000)
    tracker.add_destination("full", lambda message: None, max_pending_items=10000)
    tracker.add_destination(
        "quality",
        blocked_quality,
        max_pending_items=4,
        max_pending_bytes=64 * MIB,
    )

    deferred_ids = []
    for index in range(60):
        result = tracker.emit("bp-%d" % index)
        if result.deferred:
            deferred_ids.append(result.event.event_id)

    assert len(deferred_ids) > 0
    assert len(set(deferred_ids)) == len(deferred_ids)
    quality_stats = tracker.stats()["destinations"]["quality"]
    assert quality_stats["outstanding"] <= 4
    assert quality_stats["queue_size"] <= 4
    assert tracker.deferred_items()
    assert tracker.stats()["deferred_total"] >= len(deferred_ids)

    gate.set()

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        stats = tracker.stats()["destinations"]["quality"]
        if stats["outstanding"] == 0 and stats["queue_size"] == 0:
            break
        time.sleep(0.02)

    for _round in range(30):
        if not tracker.deferred_items():
            break
        tracker.retry_deferred(destinations=["quality"])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            stats = tracker.stats()["destinations"]["quality"]
            if stats["outstanding"] == 0:
                break
            time.sleep(0.02)
        time.sleep(0.02)

    assert tracker.deferred_items() == []
    result = tracker.receipt(up_to=60).wait(timeout=15)
    assert result.complete and result.ok
    assert result.destinations["quality"].delivered == 60
    expected = {"bp-%d" % index for index in range(60)}
    assert len(quality_written) == 60
    assert set(quality_written) == expected


def test_raise_policy_surfaces_backpressure_to_caller(trackers):
    gate = threading.Event()

    def blocked_quality(message):
        gate.wait(10)

    tracker = trackers()
    tracker.add_destination("full", lambda message: None)
    tracker.add_destination(
        "quality",
        blocked_quality,
        backpressure="raise",
        max_pending_items=2,
        max_pending_bytes=64 * MIB,
    )

    tracker.emit("raise-1")
    tracker.emit("raise-2")
    with pytest.raises(BackpressureDeferred) as exc_info:
        tracker.emit("raise-3")
    assert exc_info.value.destination == "quality"
    assert exc_info.value.event_id is not None
    assert tracker._find_event_by_id(exc_info.value.event_id) is not None

    recovered = tracker.try_emit("raise-4")
    assert recovered.deferred.get("quality") is not None

    gate.set()


def test_block_policy_waits_for_capacity_and_times_out_to_defer(trackers):
    gate = threading.Event()
    written = []

    def gated_writer(message):
        gate.wait(10)
        written.append(message)

    tracker = trackers()
    tracker.add_destination("full", lambda message: None)
    tracker.add_destination(
        "quality",
        gated_writer,
        backpressure="block",
        block_timeout=None,
        max_pending_items=1,
        max_pending_bytes=64 * MIB,
    )

    tracker.emit("block-1")
    thread_result = {}

    def emit_second():
        thread_result["result"] = tracker.emit("block-2")

    thread = threading.Thread(target=emit_second)
    thread.start()
    time.sleep(0.3)
    assert thread.is_alive()
    gate.set()
    thread.join(5)
    assert not thread.is_alive()
    assert thread_result["result"].admissions["quality"].accepted

    result = tracker.receipt(up_to=2).wait(timeout=5)
    assert result.complete and result.ok
    assert sorted(written) == ["block-1", "block-2"]

    gate2 = threading.Event()
    timeout_tracker = trackers()
    timeout_tracker.add_destination("full", lambda message: None)
    timeout_tracker.add_destination(
        "quality",
        lambda message: gate2.wait(10),
        backpressure="block",
        block_timeout=0.2,
        max_pending_items=1,
        max_pending_bytes=64 * MIB,
    )
    timeout_tracker.emit("timeout-1")
    started = time.perf_counter()
    deferred_result = timeout_tracker.emit("timeout-2")
    elapsed = time.perf_counter() - started
    assert elapsed >= 0.15
    assert deferred_result.admissions["quality"].state == DEFERRED
    gate2.set()


_MEMORY_CHILD_CODE = r"""
import gc
import json
import resource
import sys
import threading

sys.path.insert(0, %r)

from loguru import DeliveryTracker

MIB = 1024 * 1024
is_darwin = sys.platform == "darwin"

def rss_mib():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value / MIB if is_darwin else value / 1024.0

gate = threading.Event()
tracker = DeliveryTracker(name="memory-sla", max_events=2048, backpressure="defer")
tracker.add_destination("full", lambda message: None, max_pending_items=4096,
                        max_pending_bytes=64 * MIB)
tracker.add_destination("quality", lambda message: gate.wait(30),
                        max_pending_items=128, max_pending_bytes=2 * MIB)

gc.collect()
rss_import = rss_mib()
count = 40000
deferred = 0
for index in range(count):
    emit_result = tracker.emit("memory pressure business event %%d" %% index)
    if emit_result.deferred:
        deferred += 1
gc.collect()
rss_peak = rss_mib()
print("MEMRESULT " + json.dumps({
    "rss_import_mib": round(rss_import, 2),
    "rss_peak_mib": round(rss_peak, 2),
    "extra_mib": round(rss_peak - rss_import, 2),
    "deferred": deferred,
    "registry_events": len(tracker._events),
    "leg_keys": len(tracker._legs),
    "quality_outstanding": tracker.stats()["destinations"]["quality"]["outstanding"],
}))
gate.set()
tracker.close(timeout=10)
""" % str(WORKSPACE)


def test_memory_extra_is_within_64_mib_when_quality_blocked():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(WORKSPACE) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", _MEMORY_CHILD_CODE],
        cwd=str(WORKSPACE),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    mem_line = next(line for line in completed.stdout.splitlines() if line.startswith("MEMRESULT "))
    metrics = json.loads(mem_line[len("MEMRESULT "):])

    assert metrics["registry_events"] <= 2048
    assert metrics["leg_keys"] <= 2048
    assert metrics["quality_outstanding"] <= 128
    assert metrics["deferred"] > 0
    assert metrics["extra_mib"] <= 64.0, metrics


def _throughput_phase(blocked, count):
    gate = threading.Event()
    delivered = []

    def full_writer(message):
        delivered.append(message)

    def quality_writer(message):
        if blocked:
            gate.wait(30)

    tracker = DeliveryTracker(name="throughput", max_events=count + 10, backpressure="defer")
    tracker.add_destination(
        "full", full_writer, max_pending_items=count + 10, max_pending_bytes=256 * MIB
    )
    tracker.add_destination(
        "quality",
        quality_writer,
        max_pending_items=64 if blocked else count + 10,
        max_pending_bytes=4 * MIB if blocked else 256 * MIB,
    )

    receipt = tracker.receipt(up_to=count, destinations=["full"])
    started = time.perf_counter()
    for index in range(count):
        tracker.emit("throughput-event-%d" % index)
    result = receipt.wait(timeout=30)
    elapsed = time.perf_counter() - started
    rate = count / elapsed
    deferred_quality = len(tracker.deferred_items())
    if blocked:
        gate.set()
    tracker.close(timeout=10)
    return rate, result.complete, result.destinations["full"].delivered, deferred_quality


def test_full_destination_throughput_is_at_least_70_percent_of_baseline():
    count = 12000
    baseline_trials = [_throughput_phase(False, count) for _ in range(2)]
    blocked_trials = [_throughput_phase(True, count) for _ in range(3)]

    for rate, complete, full_count, _deferred in baseline_trials:
        assert complete and full_count == count
    for rate, complete, full_count, deferred in blocked_trials:
        assert complete and full_count == count
        assert deferred > 0

    baseline_rate = statistics.median(trial[0] for trial in baseline_trials)
    blocked_rate = statistics.median(trial[0] for trial in blocked_trials)
    ratio = blocked_rate / baseline_rate
    assert ratio >= 0.70, (
        "full throughput ratio %.3f below 0.70 "
        "(baseline median %.0f evt/s, blocked median %.0f evt/s)"
        % (ratio, baseline_rate, blocked_rate)
    )


def test_loguru_native_add_uses_real_filters_and_sinks(trackers):
    full_written = []
    quality_written = []

    tracker = trackers()
    tracker.add_destination("full", full_written.append)
    tracker.add_destination(
        "quality",
        quality_written.append,
        filter=lambda record: record["extra"].get("tier") == "quality",
    )
    handler_ids = tracker.attach_logger(logger, format="{message}")
    try:
        logger.info("native full one")
        logger.info("native quality one", tier="quality")
        logger.info("native full two")
        logger.info("native quality two", tier="quality")
        logger.info("same literal")
        logger.info("same literal")

        result = tracker.receipt().wait(timeout=10)
        assert result.complete and result.ok
        assert result.destinations["full"].delivered == 6
        assert result.destinations["quality"].delivered == 2
        assert result.destinations["quality"].filtered == 4

        assert "native full one\n" in full_written
        assert "native full two\n" in full_written
        assert "native quality one\n" in quality_written
        assert "native quality two\n" in quality_written

        same_text = [
            event for event in tracker._events.values() if event.message == "same literal"
        ]
        assert len(same_text) == 2
        assert len({event.event_id for event in same_text}) == 2
    finally:
        for handler_id in handler_ids:
            logger.remove(handler_id)


def _mp_receipt_worker(config):
    sys.path.insert(0, config["workspace"])
    from loguru import DeliveryTracker, FileSequence, Journal

    sequence = FileSequence(config["seq_file"])
    journal = Journal(config["journal_file"])
    full_handle = open(config["full_log"], "a", encoding="utf-8")
    quality_handle = open(config["quality_log"], "a", encoding="utf-8")

    def full_writer(message, handle=full_handle):
        handle.write(message.rstrip("\n") + "\n")
        handle.flush()

    async def quality_writer(message):
        await asyncio.sleep(config["delay"])
        quality_handle.write(message.rstrip("\n") + "\n")
        quality_handle.flush()

    tracker = DeliveryTracker(
        name="mp-child-%d" % config["pid"],
        seq_allocator=sequence,
        journal=journal,
        max_events=100000,
    )
    tracker.add_destination("full", full_writer, max_pending_items=100000)
    tracker.add_destination(
        "quality", quality_writer, max_pending_items=100000, concurrency=16
    )
    for index in range(config["count"]):
        tracker.emit("mp-%d-event-%d" % (config["pid"], index))
    tracker.close(timeout=20)
    full_handle.close()
    quality_handle.close()
    journal.close()
    sequence.close()


@pytest.mark.parametrize("start_method", ["spawn", "fork"])
def test_multiprocessing_with_async_destinations_and_journal_receipt(
    tmp_path, start_method
):
    if start_method == "fork" and os.name == "nt":
        pytest.skip("fork is not available on Windows")

    process_count = 2
    events_per_process = 8
    total = process_count * events_per_process
    context = mp.get_context(start_method)

    base_config = {
        "workspace": str(WORKSPACE),
        "seq_file": str(tmp_path / "sequence.txt"),
        "journal_file": str(tmp_path / "receipt-journal.jsonl"),
        "full_log": str(tmp_path / "full.log"),
        "quality_log": str(tmp_path / "quality.log"),
        "count": events_per_process,
        "delay": 0.01,
    }

    processes = []
    for pid in range(process_count):
        config = dict(base_config, pid=pid)
        process = context.Process(target=_mp_receipt_worker, args=(config,))
        process.start()
        processes.append(process)

    for process in processes:
        process.join(60)
    for process in processes:
        assert process.exitcode == 0, (
            "child process failed with exitcode %s" % process.exitcode
        )

    broker = JournalBroker(base_config["journal_file"])
    result = broker.wait_receipt(
        total, destinations=("full", "quality"), timeout=30, poll_interval=0.02
    )
    assert result.complete and result.ok
    assert result.destinations["full"].delivered == total
    assert result.destinations["quality"].delivered == total

    full_lines = Path(base_config["full_log"]).read_text(encoding="utf-8").splitlines()
    quality_lines = Path(base_config["quality_log"]).read_text(encoding="utf-8").splitlines()
    assert len(full_lines) == total
    assert len(quality_lines) == total
    assert sorted(full_lines) == sorted(
        "mp-%d-event-%d" % (pid, index)
        for pid in range(process_count)
        for index in range(events_per_process)
    )
