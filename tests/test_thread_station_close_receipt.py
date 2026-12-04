"""
Acceptance tests for the optional thread-station closure receipt (工位收口回单).

The scenarios use two real local stations: two ``pypeln.thread`` worker
threads, each opening its own temporary intake directory and a run-unique
credential in ``on_start``.  Controllable ``threading.Event`` signals script
the processing and return points; every assertion is backed by real start
signals, original results/errors and actual close confirmation.

Covered acceptance runs:

1. Consumer reads one successful record (station A) and closes the iteration
   while station B is parked at a cooperative endable point.  Before B's
   gated return is released only "close requested" is observable; after the
   release both credentials are returned exactly once and receipts carry the
   real station, credential and reason.
2. B raises its original processing error while A's return action is still
   blocked before its receipt.  The original ``BoomError`` reaches the
   consumer and is attached to B's receipt; A is never declared closed from
   worker counters -- its receipt appears only after its real return finishes.
3. B's ``on_start`` fails to return a valid credential (either raises or
   returns ``None``): B is listed separately as a startup failure with an
   explicit ``StationStartupError``, while A's registered resource is still
   returned once with a receipt.

Normal completion, plain-list/callable sinks, alias parameters and the legacy
``on_done`` hook / plain reads are covered as well.
"""

import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import pytest

import pypeln as pl
from pypeln.thread import CloseReason, ClosureTracker, StationStartupError

WAIT_TIMEOUT = 10.0


class BoomError(Exception):
    """The original processing error raised by station B."""


def wait_event(event: threading.Event, timeout: float = WAIT_TIMEOUT) -> bool:
    if not event.wait(timeout):
        raise AssertionError(f"timed out waiting for signal: {event!r}")
    return True


@dataclass
class StationControl:
    name: str
    started: threading.Event = field(default_factory=threading.Event)
    startup_entered: threading.Event = field(default_factory=threading.Event)
    processing_entered: threading.Event = field(default_factory=threading.Event)
    record_ready: threading.Event = field(default_factory=threading.Event)
    close_entered: threading.Event = field(default_factory=threading.Event)
    close_done: threading.Event = field(default_factory=threading.Event)
    release_park: threading.Event = field(default_factory=threading.Event)
    release_close: threading.Event = field(default_factory=threading.Event)
    release_error: threading.Event = field(default_factory=threading.Event)
    release_startup: threading.Event = field(default_factory=threading.Event)
    gate_close: bool = False
    close_count: int = 0
    close_reason: Optional[str] = None
    close_lock: threading.Lock = field(default_factory=threading.Lock)
    result: Any = None


@dataclass
class Credential:
    station: str
    token: str
    directory: str
    control: StationControl
    closed: bool = False


class Board:
    """Real local station resources: private temp intake dirs + credentials."""

    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="gsb60035-intake-")
        self.controls = {}
        self.credentials = {}
        self._lock = threading.Lock()

    def control(self, name: str) -> StationControl:
        if name not in self.controls:
            self.controls[name] = StationControl(name=name)
        return self.controls[name]

    def open_station(self, name: str) -> dict:
        ctl = self.control(name)
        directory = tempfile.mkdtemp(prefix=f"intake-{name}-", dir=self.root)
        marker = os.path.join(directory, "incoming.dat")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("intake batch")
        credential = Credential(
            station=name,
            token=f"{name}-{uuid.uuid4().hex}",
            directory=directory,
            control=ctl,
        )
        with self._lock:
            self.credentials[name] = credential
        ctl.started.set()
        return {"credential": credential, "station_name": name}

    def close_station(self, credential: Credential, worker_info=None, close_reason=None):
        """The station's real return action: hand back the credential/dir."""
        ctl = credential.control
        ctl.close_entered.set()
        if ctl.gate_close:
            wait_event(ctl.release_close)
        with ctl.close_lock:
            ctl.close_count += 1
            ctl.close_reason = close_reason
            credential.closed = True
        shutil.rmtree(credential.directory)
        ctl.close_done.set()

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


@pytest.fixture
def board():
    board = Board()
    try:
        yield board
    finally:
        board.cleanup()


def tick_stream():
    """Slow infinite source so both stations stay alive at controlled points."""
    while True:
        yield 0
        time.sleep(0.005)


def make_on_start(board: Board, b_startup: Optional[str] = None):
    def on_start(worker_info):
        name = "A" if worker_info.index == 0 else "B"
        if name == "B" and b_startup is not None:
            ctl = board.control("B")
            ctl.startup_entered.set()
            ctl.started.set()
            # Hold the startup failure until the test has observed A's record.
            wait_event(ctl.release_startup)
            if b_startup == "raise":
                raise StationStartupError(
                    "station B on_start failed before returning a credential"
                )
            # b_startup == "empty": initialization returns no credential.
            return None
        return board.open_station(name)

    return on_start


def make_process(mode: str, board: Board):
    def process(item, credential: Credential):
        ctl = credential.control

        if credential.station == "A":
            if not ctl.record_ready.is_set():
                ctl.result = f"A-RECORD:{credential.token[:12]}"
                ctl.record_ready.set()
                return ctl.result
            # Cooperative idle point: short waits make the thread responsive to
            # the async stop within a small segment.
            while not ctl.release_park.wait(timeout=0.01):
                pass
            return "A-idle"

        ctl.processing_entered.set()

        if mode == "early_close":
            while not ctl.release_park.wait(timeout=0.01):
                pass
            return "B-done"

        if mode == "b_error":
            # Park at an endable processing point until the test releases it.
            while not ctl.release_error.wait(timeout=0.01):
                pass
            raise BoomError("B processing boom")

        if mode == "b_startup":
            return "B-should-never-run"

        raise AssertionError(f"unknown mode {mode!r}")

    return process


class Consumer:
    """Runs the consuming iteration on a real thread so shutdown can block on
    a gated station return while the test thread inspects intermediate state."""

    def __init__(self):
        self.thread: Optional[threading.Thread] = None
        self.value = None
        self.rest = None
        self.error: Optional[BaseException] = None
        self.got_a = threading.Event()
        self.done = threading.Event()
        self.close_gate = threading.Event()
        self.closed_iter = threading.Event()


def start_early_close_consumer(stage, consumer: Consumer) -> Consumer:
    def target():
        try:
            iterator = iter(stage)
            consumer.value = next(iterator)
            consumer.got_a.set()
            wait_event(consumer.close_gate)
            iterator.close()
            consumer.closed_iter.set()
        except BaseException as exc:  # noqa: BLE001 - asserted by the test
            consumer.error = exc
        finally:
            consumer.done.set()

    consumer.thread = threading.Thread(
        target=target, name="acceptance-consumer-early-close", daemon=True
    )
    consumer.thread.start()
    return consumer


def start_drain_consumer(stage, consumer: Consumer) -> Consumer:
    def target():
        try:
            iterator = iter(stage)
            consumer.value = next(iterator)
            consumer.got_a.set()
            consumer.rest = list(iterator)
        except BaseException as exc:  # noqa: BLE001 - asserted by the test
            consumer.error = exc
        finally:
            consumer.done.set()

    consumer.thread = threading.Thread(
        target=target, name="acceptance-consumer-drain", daemon=True
    )
    consumer.thread.start()
    return consumer


def join_consumer(consumer: Consumer, timeout: float = WAIT_TIMEOUT):
    consumer.thread.join(timeout)
    assert not consumer.thread.is_alive(), "consumer thread did not finish in time"


# ---------------------------------------------------------------------------
# Scenario 1: consumer early close; B's gated return confirms ordering.
# ---------------------------------------------------------------------------


def test_scenario_1_early_close_receipt_only_after_real_return(board):
    tracker = ClosureTracker()
    a_ctl = board.control("A")
    b_ctl = board.control("B")
    b_ctl.gate_close = True

    stage = pl.thread.map(
        make_process("early_close", board),
        tick_stream(),
        workers=2,
        on_start=make_on_start(board),
        on_close=board.close_station,
        close_receipts=tracker,
    )

    consumer = start_early_close_consumer(stage, Consumer())

    wait_event(a_ctl.started)
    wait_event(b_ctl.started)
    cred_a = board.credentials["A"]
    cred_b = board.credentials["B"]
    assert cred_a.directory != cred_b.directory
    assert cred_a.token != cred_b.token
    assert os.path.isdir(cred_a.directory)
    assert os.path.isdir(cred_b.directory)

    # A gives one successful record which the shift worker reads.
    wait_event(consumer.got_a)
    assert consumer.value == a_ctl.result
    assert isinstance(consumer.value, str)
    assert consumer.value.startswith("A-RECORD:")

    # B is parked at an endable processing point.
    wait_event(b_ctl.processing_entered)

    # The consumer now closes the iteration.
    consumer.close_gate.set()

    # Only "close requested" can be known for B ...
    lease_b = tracker.wait_close_requested(timeout=WAIT_TIMEOUT, station_name="B")
    assert lease_b.station_index == 1
    # ... and B must not be signed closed before its return action finishes.
    wait_event(b_ctl.close_entered)
    assert b_ctl.close_done.is_set() is False
    assert b_ctl.close_count == 0
    assert os.path.isdir(cred_b.directory)
    assert tracker.latest_receipt(station_name="B") is None
    with pytest.raises(TimeoutError):
        tracker.wait_receipt(timeout=0.3, station_name="B")
    assert consumer.done.wait(0.2) is False
    assert consumer.error is None

    # Release B's wrap-up; the receipt is published only after the real return.
    b_ctl.release_close.set()

    receipt_b = tracker.wait_receipt(timeout=WAIT_TIMEOUT, station_name="B")
    wait_event(b_ctl.close_done)
    assert receipt_b.station_index == 1
    assert receipt_b.station_name == "B"
    assert receipt_b.credential is cred_b
    assert receipt_b.reason == CloseReason.CONSUMER_CLOSED
    assert receipt_b.close_error is None

    receipt_a = tracker.wait_receipt(timeout=WAIT_TIMEOUT, station_name="A")
    wait_event(a_ctl.close_done)
    assert receipt_a.station_index == 0
    assert receipt_a.station_name == "A"
    assert receipt_a.credential is cred_a
    assert receipt_a.reason == CloseReason.CONSUMER_CLOSED
    assert receipt_a.close_error is None

    wait_event(consumer.done)
    join_consumer(consumer)
    assert consumer.error is None
    assert consumer.closed_iter.is_set()

    # Both unique credentials were returned exactly once and dirs removed.
    assert a_ctl.close_count == 1
    assert b_ctl.close_count == 1
    assert cred_a.closed is True
    assert cred_b.closed is True
    assert not os.path.exists(cred_a.directory)
    assert not os.path.exists(cred_b.directory)

    receipts = tracker.receipts
    assert {receipt.station_name for receipt in receipts} == {"A", "B"}
    assert len(receipts) == 2
    assert all(receipt.reason == CloseReason.CONSUMER_CLOSED for receipt in receipts)
    assert [receipt.sequence for receipt in receipts] == sorted(
        receipt.sequence for receipt in receipts
    )


# ---------------------------------------------------------------------------
# Scenario 2: B processing error; original error stays B's; A closes after gate.
# ---------------------------------------------------------------------------


def test_scenario_2_b_error_original_propagates_and_a_waits_for_return(board):
    tracker = ClosureTracker()
    a_ctl = board.control("A")
    a_ctl.gate_close = True
    b_ctl = board.control("B")

    stage = pl.thread.map(
        make_process("b_error", board),
        tick_stream(),
        workers=2,
        on_start=make_on_start(board),
        on_close=board.close_station,
        close_receipts=tracker,
    )

    consumer = start_drain_consumer(stage, Consumer())

    wait_event(board.controls["A"].started)
    wait_event(board.controls["B"].started)
    cred_a = board.credentials["A"]
    cred_b = board.credentials["B"]

    wait_event(consumer.got_a)
    assert consumer.value == a_ctl.result
    wait_event(a_ctl.record_ready)

    wait_event(b_ctl.processing_entered)
    # Release B's processing point so it raises its original exception.
    b_ctl.release_error.set()

    # B's receipt carries the original processing error (the same object the
    # worker raised) and B's own resource is returned.
    receipt_b = tracker.wait_receipt(timeout=WAIT_TIMEOUT, station_name="B")
    assert receipt_b.reason == CloseReason.PROCESSING_ERROR
    assert isinstance(receipt_b.error, BoomError)
    assert str(receipt_b.error) == "B processing boom"
    assert receipt_b.credential is cred_b
    assert receipt_b.close_error is None
    wait_event(b_ctl.close_done)
    assert b_ctl.close_count == 1
    assert not os.path.exists(cred_b.directory)

    # A's return action has entered but is still waiting before its receipt.
    # Worker counters / completion counts must not declare A returned.
    wait_event(a_ctl.close_entered)
    assert tracker.latest_receipt(station_name="A") is None
    with pytest.raises(TimeoutError):
        tracker.wait_receipt(timeout=0.3, station_name="A")
    assert a_ctl.close_count == 0
    assert os.path.isdir(cred_a.directory)
    # The consumer is blocked in shutdown behind A's return; B's error has
    # not been delivered to the consumer thread yet.
    assert consumer.done.wait(0.2) is False
    assert consumer.error is None

    # Release A's real return.
    a_ctl.release_close.set()

    receipt_a = tracker.wait_receipt(timeout=WAIT_TIMEOUT, station_name="A")
    wait_event(a_ctl.close_done)
    assert receipt_a.station_name == "A"
    assert receipt_a.credential is cred_a
    assert receipt_a.reason == CloseReason.STOPPED
    assert receipt_a.error is None
    assert receipt_a.close_error is None
    assert a_ctl.close_reason == CloseReason.STOPPED

    wait_event(consumer.done)
    join_consumer(consumer)

    # The bad station's original error is handed back to the consumer.
    assert isinstance(consumer.error, BoomError)
    assert "B processing boom" in str(consumer.error)

    # A's registered resource also closed, exactly once.
    assert a_ctl.close_count == 1
    assert not os.path.exists(cred_a.directory)

    by_name = {receipt.station_name: receipt for receipt in tracker.receipts}
    assert set(by_name) == {"A", "B"}
    assert isinstance(by_name["B"].error, BoomError)
    assert by_name["A"].error is None


# ---------------------------------------------------------------------------
# Scenario 3: B startup failure without a valid credential is listed alone.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("b_startup", ["empty", "raise"])
def test_scenario_3_b_startup_failure_is_isolated_and_a_still_closes(
    board, b_startup
):
    tracker = ClosureTracker()
    a_ctl = board.control("A")
    b_ctl = board.control("B")

    stage = pl.thread.map(
        make_process("b_startup", board),
        tick_stream(),
        workers=2,
        on_start=make_on_start(board, b_startup=b_startup),
        on_close=board.close_station,
        close_receipts=tracker,
    )

    consumer = start_drain_consumer(stage, Consumer())

    wait_event(a_ctl.started)
    wait_event(b_ctl.started)
    wait_event(b_ctl.startup_entered)
    cred_a = board.credentials["A"]

    # A's successful record is produced while B is still inside its failed
    # startup gate.
    wait_event(consumer.got_a)
    assert consumer.value == a_ctl.result
    wait_event(a_ctl.record_ready)

    # Let B's initialization fail without returning a credential.
    b_ctl.release_startup.set()

    wait_event(consumer.done)
    join_consumer(consumer)

    # Only the B station (worker index 1 in this harness) gets the explicit
    # startup error.
    assert isinstance(consumer.error, StationStartupError)
    if b_startup == "raise":
        assert "B" in str(consumer.error)
    else:
        assert "valid credential" in str(consumer.error)

    startup_failures = tracker.startup_failures
    assert len(startup_failures) == 1
    startup_receipt = startup_failures[0]
    assert startup_receipt.station_index == 1
    assert startup_receipt.worker_info is not None
    assert startup_receipt.worker_info.index == 1
    # No credential bundle was returned, so no name can be derived; the real
    # worker index/WorkerInfo is the station identity on this record.
    assert startup_receipt.station_name is None
    assert startup_receipt.reason == CloseReason.STARTUP_FAILED
    assert startup_receipt.credential is None
    assert isinstance(startup_receipt.error, StationStartupError)

    # A, the other registered resource, still closes exactly once with a
    # receipt carrying its real credential.
    receipt_a = tracker.wait_receipt(timeout=WAIT_TIMEOUT, station_name="A")
    wait_event(a_ctl.close_done)
    assert receipt_a.credential is cred_a
    assert receipt_a.station_name == "A"
    assert receipt_a.worker_info.index == 0
    assert a_ctl.close_count == 1
    assert not os.path.exists(cred_a.directory)

    # B never registered a resource and therefore never ran a return action.
    assert "B" not in board.credentials
    assert b_ctl.close_count == 0
    b_records = [receipt for receipt in tracker.receipts if receipt.station_index == 1]
    assert len(b_records) == 1
    assert b_records[0].reason == CloseReason.STARTUP_FAILED


# ---------------------------------------------------------------------------
# Compatibility: normal completion receipts, sink forms, legacy on_done.
# ---------------------------------------------------------------------------


def test_normal_completion_receipts_list_sink_and_legacy_on_done(board):
    receipts_sink = []
    on_done_indices = []
    on_done_lock = threading.Lock()

    def on_start(worker_info):
        name = "A" if worker_info.index == 0 else "B"
        return board.open_station(name)

    def on_done(worker_info, stage_status):
        with on_done_lock:
            on_done_indices.append(worker_info.index)

    def process(item, credential: Credential):
        return f"ok-{item}-{credential.station}"

    stage = pl.thread.map(
        process,
        range(6),
        workers=2,
        on_start=on_start,
        on_done=on_done,
        on_close=board.close_station,
        close_receipts=receipts_sink,
    )

    results = list(stage)
    assert len(results) == 6
    assert all(result.startswith("ok-") for result in results)
    assert set(on_done_indices) == {0, 1}

    # The list sink received exactly one receipt per station.
    assert len(receipts_sink) == 2
    by_name = {receipt.station_name: receipt for receipt in receipts_sink}
    assert set(by_name) == {"A", "B"}
    for name, receipt in by_name.items():
        assert receipt.reason == CloseReason.COMPLETED
        assert receipt.credential is board.credentials[name]
        assert receipt.close_error is None
        assert board.controls[name].close_count == 1
        assert not os.path.exists(board.credentials[name].directory)


def test_callable_sink_and_on_shutdown_alias(board):
    collected = []

    def on_start(worker_info):
        return board.open_station("A")

    def on_close(credential, close_reason):
        board.close_station(credential, close_reason=close_reason)

    stage = pl.thread.map(
        lambda x, credential: x + 1,
        range(3),
        workers=1,
        on_start=on_start,
        on_shutdown=on_close,
        close_receipts=collected.append,
    )

    assert list(stage) == [1, 2, 3]

    assert len(collected) == 1
    receipt = collected[0]
    assert receipt.station_name == "A"
    assert receipt.reason == CloseReason.COMPLETED
    assert receipt.credential is board.credentials["A"]
    assert board.controls["A"].close_count == 1
    assert not os.path.exists(board.credentials["A"].directory)

    # The tracker alias is the same collector type and works directly too.
    tracker_alias = pl.thread.CloseReceiptTracker()
    stage2 = pl.thread.map(
        lambda x, credential: x,
        range(2),
        workers=1,
        on_start=lambda worker_info: board.open_station("B"),
        on_close=board.close_station,
        close_tracker=tracker_alias,
    )
    assert list(stage2) == [0, 1]
    receipt_b = tracker_alias.wait_receipt(timeout=WAIT_TIMEOUT, station_name="B")
    assert receipt_b.reason == CloseReason.COMPLETED
    assert board.controls["B"].close_count == 1
    assert not os.path.exists(board.credentials["B"].directory)


def test_plain_read_without_closure_options_unchanged():
    stage = pl.thread.map(lambda x: x * 2, range(5), workers=2)
    assert list(stage) == [0, 2, 4, 6, 8]

    stage = pl.thread.filter(lambda x: x % 2 == 0, range(10), workers=2)
    assert sorted(stage) == [0, 2, 4, 6, 8]
