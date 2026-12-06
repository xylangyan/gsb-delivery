"""Deterministic dual-source isolation verification for SchedulerLoop.

These tests drive the real ``SchedulerLoop.run`` with two local in-process
schedule sources and a controlled clock. Interleaving is synchronized with
gates and events on a controllable broker sender — no fixed sleeps are used
to guess ordering (short real sleeps only back polling with hard timeouts).

Coverage mirrors the task specification:

* Two sources may both name a registration ``daily``; each source's own
  per-tick readiness and skip-while-sending rules stay independent.
* A stuck send of source A's old generation only skips A's registration;
  source B's same-numbered ``daily`` keeps dispatching.
* After a refresh removes A's old registration and hands out a same-numbered
  new generation, the new registration dispatches immediately and can be
  blocked independently. The old send completing last writes through its
  original source but must not release the new generation's in-flight slot
  or rewrite its last-run time; the next tick must not duplicate the new
  send.
* A send timeout frees the source-scoped slot and lets the next tick retry,
  while the other source keeps its cadence.
* ``skip_first_run`` marks each source's own cron state and both sources
  judge from their own last state, including when their cron expressions
  differ.
"""

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from taskiq.abc.broker import AsyncBroker
from taskiq.abc.schedule_source import ScheduleSource
from taskiq.cli.scheduler import run as run_module
from taskiq.cli.scheduler.run import (
    ScheduleKey,
    SchedulerLoop,
    discard_running_schedule,
    schedule_generation_of,
)
from taskiq.message import BrokerMessage
from taskiq.scheduler.scheduled_task import ScheduledTask
from taskiq.scheduler.scheduler import TaskiqScheduler

REAL_SLEEP = asyncio.sleep

T0 = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
EVERY_MINUTE = "* * * * *"
HALF_PAST = "30 * * * *"

RUN_LOGGER_NAME = "taskiq.cli.scheduler.run"


class ControlledClock:
    """Clock whose ``now`` is advanced explicitly by the test."""

    def __init__(self, start: datetime = T0) -> None:
        self.current = start

    def now(self, tz: timezone | None = None) -> datetime:
        if tz is None:
            return self.current
        return self.current.astimezone(tz)

    def advance_minutes(self, minutes: int = 1) -> datetime:
        self.current += timedelta(minutes=minutes)
        return self.current


class ListLogHandler(logging.Handler):
    """Collect formatted log messages for skip-reason assertions."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextlib.contextmanager
def capture_run_logs() -> Any:
    handler = ListLogHandler()
    logger = logging.getLogger(RUN_LOGGER_NAME)
    logger.addHandler(handler)
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


class EventRecorder:
    """Records sender start/end/cancel events and holds per-task gates.

    Gates are ``asyncio.Event``s rather than shared futures: when a send is
    cancelled by a timeout, asyncio cancels the event's per-waiter future
    but the event itself stays usable for the next retry of the same
    registration (mirroring a stalled socket that a timeout aborts).
    """

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.start_events: dict[str, asyncio.Event] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.kick_counts: dict[str, int] = {}

    def record(self, kind: str, **fields: Any) -> None:
        self.events.append({"kind": kind, **fields})

    def start_event(self, task_id: str) -> asyncio.Event:
        return self.start_events.setdefault(task_id, asyncio.Event())

    def gate_for(self, task_id: str) -> asyncio.Event:
        return self.gates.setdefault(task_id, asyncio.Event())

    def release(self, task_id: str) -> None:
        gate = self.gates.get(task_id)
        if gate is not None:
            gate.set()

    def has_event(self, kind: str, task_id: str) -> bool:
        return any(
            event["kind"] == kind and event["task_id"] == task_id
            for event in self.events
        )


class GateBroker(AsyncBroker):
    """Broker whose ``kick`` is the controllable sender.

    A gate registered for a ``task_id`` makes the kick suspend until the
    test releases it, modeling a sender stuck inside the broker write.
    """

    def __init__(self, recorder: EventRecorder) -> None:
        super().__init__()
        self.recorder = recorder

    async def kick(self, message: BrokerMessage) -> None:
        task_id = message.task_id
        labels = message.labels
        self.recorder.kick_counts[task_id] = (
            self.recorder.kick_counts.get(task_id, 0) + 1
        )
        self.recorder.record(
            "sender_start",
            task_id=task_id,
            schedule_id=labels.get("schedule_id"),
            source=labels.get("source"),
            generation=labels.get("generation"),
        )
        self.recorder.start_event(task_id).set()

        gate = self.recorder.gates.get(task_id)
        if gate is not None:
            try:
                await gate.wait()
            except asyncio.CancelledError:
                self.recorder.record("sender_cancelled", task_id=task_id)
                raise

        self.recorder.record(
            "sender_end",
            task_id=task_id,
            schedule_id=labels.get("schedule_id"),
            source=labels.get("source"),
            generation=labels.get("generation"),
        )

    async def listen(self) -> Any:  # pragma: no cover - unused by scheduler loop
        raise RuntimeError("GateBroker cannot listen")
        yield  # pragma: no cover


class HandoverSource(ScheduleSource):
    """Local source double modeling one supplier's stable registration.

    ``schedule_id`` stays ``daily`` across recreations; each published
    registration carries an explicit generation (the source's actual
    creation epoch).
    """

    def __init__(self, name: str, recorder: EventRecorder) -> None:
        self.name = name
        self.recorder = recorder
        self._tasks: list[ScheduledTask] = []
        self.refresh_calls = 0
        self.posts: list[dict[str, Any]] = []

    def publish_daily(
        self,
        *,
        generation: int,
        task_id: str | None = None,
        cron: str = EVERY_MINUTE,
    ) -> ScheduledTask:
        task = ScheduledTask(
            task_name=f"{self.name.lower()}.daily",
            labels={"source": self.name, "generation": str(generation)},
            args=[],
            kwargs={},
            schedule_id="daily",
            schedule_generation=generation,
            task_id=task_id or f"{self.name.lower()}-daily-gen{generation}",
            cron=cron,
        )
        self._tasks = [task]
        return task

    async def get_schedules(self) -> list[ScheduledTask]:
        self.refresh_calls += 1
        return list(self._tasks)

    def post_send(self, task: ScheduledTask) -> None:
        entry = {
            "source": self.name,
            "schedule_id": task.schedule_id,
            "generation": task.schedule_generation,
            "task_id": task.task_id,
        }
        self.posts.append(entry)
        self.recorder.record("post_send", **entry)


@pytest.fixture
def controlled_clock(monkeypatch: pytest.MonkeyPatch) -> ControlledClock:
    clock = ControlledClock()
    monkeypatch.setattr(run_module, "datetime", clock)

    async def _yield_only(delay: float = 0) -> None:
        await REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", _yield_only)
    return clock


async def wait_until(
    predicate: Any,
    *,
    timeout: float = 4.0,
    message: str = "",
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(message or "condition was not met before timeout")
        await REAL_SLEEP(0.01)


def start_loop(
    scheduler: TaskiqScheduler,
    *,
    skip_first_run: bool = False,
    send_timeout: float | None = None,
    update_interval: timedelta = timedelta(seconds=60),
) -> tuple[SchedulerLoop, asyncio.Task[None]]:
    loop = SchedulerLoop(scheduler, event_loop=asyncio.get_running_loop())
    task = asyncio.create_task(
        loop.run(
            update_interval=update_interval,
            loop_interval=timedelta(seconds=1),
            skip_first_run=skip_first_run,
            send_timeout=send_timeout,
        ),
        name="scheduler-loop-under-test",
    )
    return loop, task


async def stop_loop(
    task: asyncio.Task[None],
    recorder: EventRecorder | None = None,
) -> None:
    if recorder is not None:
        for gate in recorder.gates.values():
            gate.set()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)


def skip_messages(
    logs: ListLogHandler,
    *,
    source: str | None = None,
    generation: str | None = None,
) -> list[str]:
    result = []
    for message in logs.messages:
        if "Skipping schedule daily" not in message:
            continue
        if source is not None and f"HandoverSource({source!r})" not in message:
            continue
        if generation is not None and f"(generation={generation})" not in message:
            continue
        result.append(message)
    return result


async def test_dual_source_same_daily_isolated_across_rebuild(  # noqa: PLR0915
    controlled_clock: ControlledClock,
) -> None:
    recorder = EventRecorder()
    broker = GateBroker(recorder)
    source_a = HandoverSource("A", recorder)
    source_b = HandoverSource("B", recorder)

    old_a = source_a.publish_daily(generation=1, task_id="a-daily-gen1")
    source_b.publish_daily(generation=1, task_id="b-daily-gen1")
    recorder.gate_for("a-daily-gen1")

    scheduler = TaskiqScheduler(broker, [source_a, source_b])
    loop, loop_task = start_loop(scheduler)

    with capture_run_logs() as logs:
        try:
            # Minute 0: both dailies are due at the same instant. A's send
            # blocks in the controllable sender; B's send completes.
            await asyncio.wait_for(
                recorder.start_event("a-daily-gen1").wait(),
                timeout=2,
            )
            await asyncio.wait_for(
                recorder.start_event("b-daily-gen1").wait(),
                timeout=2,
            )
            await wait_until(
                lambda: len(source_b.posts) == 1,
                message="B first post_send",
            )

            assert recorder.kick_counts["a-daily-gen1"] == 1
            assert not recorder.has_event("sender_end", "a-daily-gen1")
            assert source_a.posts == []
            assert source_b.posts == [
                {
                    "source": "B",
                    "schedule_id": "daily",
                    "generation": 1,
                    "task_id": "b-daily-gen1",
                },
            ]

            start_order = [
                event["task_id"]
                for event in recorder.events
                if event["kind"] == "sender_start"
            ]
            assert start_order[:2] == ["a-daily-gen1", "b-daily-gen1"]

            # Minutes 1..3: A's original registration remains stuck, so only
            # A's gen1 is skipped with a reason; B dispatches every minute.
            for minute in (1, 2, 3):
                controlled_clock.advance_minutes(1)
                await wait_until(
                    lambda minute=minute: len(source_b.posts) == minute + 1,
                    message=f"B posts for minute {minute}",
                )
                await wait_until(
                    lambda minute=minute: (
                        len(skip_messages(logs, source="A", generation="1")) >= minute
                    ),
                    message=f"A gen1 skip reason at minute {minute}",
                )

            assert recorder.kick_counts["a-daily-gen1"] == 1
            assert recorder.kick_counts["b-daily-gen1"] == 4
            assert [post["task_id"] for post in source_b.posts] == ["b-daily-gen1"] * 4
            assert len(skip_messages(logs, source="A", generation="1")) >= 3
            assert skip_messages(logs, source="B") == []

            # Refresh at the minute-4 boundary: A withdraws gen1 and receives
            # a brand-new same-numbered registration, generation 2, due now.
            new_a = source_a.publish_daily(generation=2, task_id="a-daily-gen2")
            recorder.gate_for("a-daily-gen2")

            controlled_clock.advance_minutes(1)

            await asyncio.wait_for(
                recorder.start_event("a-daily-gen2").wait(),
                timeout=3,
            )
            await REAL_SLEEP(0.05)
            assert recorder.kick_counts["a-daily-gen2"] == 1
            assert not recorder.has_event("sender_end", "a-daily-gen2")
            assert source_a.posts == []

            key_a_old = ScheduleKey(source_a, "daily", "1")
            key_a_new = ScheduleKey(source_a, "daily", "2")
            assert key_a_old not in loop.cron_tasks_last_run
            last_run_new_before_old_completion = loop.cron_tasks_last_run[key_a_new]
            assert last_run_new_before_old_completion == T0 + timedelta(minutes=4)

            start_new_index = next(
                index
                for index, event in enumerate(recorder.events)
                if event["kind"] == "sender_start"
                and event["task_id"] == "a-daily-gen2"
            )

            # Let A's OLD send complete only after the new send is pending.
            recorder.release("a-daily-gen1")
            await wait_until(
                lambda: any(
                    post["task_id"] == "a-daily-gen1" for post in source_a.posts
                ),
                message="A old post_send",
            )

            old_end_index = next(
                index
                for index, event in enumerate(recorder.events)
                if event["kind"] == "sender_end" and event["task_id"] == "a-daily-gen1"
            )
            assert old_end_index > start_new_index

            # The old send wrote through its original source/registration.
            assert source_a.posts == [
                {
                    "source": "A",
                    "schedule_id": "daily",
                    "generation": 1,
                    "task_id": "a-daily-gen1",
                },
            ]
            assert old_a.schedule_id == new_a.schedule_id == "daily"
            assert old_a.schedule_generation != new_a.schedule_generation

            # The stale completion must not rewrite the new generation's time.
            await REAL_SLEEP(0.05)
            assert (
                loop.cron_tasks_last_run[key_a_new]
                == last_run_new_before_old_completion
            )

            # Next minute: A's new registration is still blocked and must be
            # skipped by its own protection; the old completion must not have
            # opened a duplicate new send. B stays independently on cadence.
            controlled_clock.advance_minutes(1)
            await wait_until(
                lambda: len(source_b.posts) == 6,
                message="B posts through minute 5",
            )
            await wait_until(
                lambda: len(skip_messages(logs, source="A", generation="2")) >= 1,
                message="A gen2 skip at minute 5",
            )
            await REAL_SLEEP(0.05)

            assert recorder.kick_counts["a-daily-gen2"] == 1
            assert recorder.kick_counts["a-daily-gen1"] == 1
            assert recorder.kick_counts["b-daily-gen1"] == 6
            assert source_a.posts == [
                {
                    "source": "A",
                    "schedule_id": "daily",
                    "generation": 1,
                    "task_id": "a-daily-gen1",
                },
            ]
            assert len(skip_messages(logs, source="A", generation="2")) >= 1
            assert len(source_b.posts) == 6
        finally:
            await stop_loop(loop_task, recorder)


async def test_refresh_with_unchanged_registrations_keeps_scoped_identity(
    controlled_clock: ControlledClock,
) -> None:
    recorder = EventRecorder()
    broker = GateBroker(recorder)
    source_a = HandoverSource("A", recorder)
    source_b = HandoverSource("B", recorder)
    source_a.publish_daily(generation=1, task_id="a-stable")
    source_b.publish_daily(generation=1, task_id="b-stable")

    scheduler = TaskiqScheduler(broker, [source_a, source_b])
    loop, loop_task = start_loop(scheduler)
    try:
        await wait_until(
            lambda: len(source_a.posts) == 1 and len(source_b.posts) == 1,
            message="initial dual dispatch",
        )

        for minute in (1, 2):
            controlled_clock.advance_minutes(1)
            await wait_until(
                lambda minute=minute: (
                    len(source_a.posts) == minute + 1
                    and len(source_b.posts) == minute + 1
                ),
                message=f"stable dispatch at minute {minute}",
            )

        assert recorder.kick_counts == {"a-stable": 3, "b-stable": 3}
        assert source_a.refresh_calls == 3
        assert source_b.refresh_calls == 3
        assert set(loop.cron_tasks_last_run) == {
            ScheduleKey(source_a, "daily", "1"),
            ScheduleKey(source_b, "daily", "1"),
        }
    finally:
        await stop_loop(loop_task, recorder)


async def test_dual_source_timeout_releases_scoped_slot_and_retries(
    controlled_clock: ControlledClock,
) -> None:
    recorder = EventRecorder()
    broker = GateBroker(recorder)
    source_a = HandoverSource("A", recorder)
    source_b = HandoverSource("B", recorder)
    source_a.publish_daily(generation=1, task_id="a-timeout")
    source_b.publish_daily(generation=1, task_id="b-timeout")
    recorder.gate_for("a-timeout")

    scheduler = TaskiqScheduler(broker, [source_a, source_b])
    _loop, loop_task = start_loop(
        scheduler,
        send_timeout=0.15,
        update_interval=timedelta(hours=1),
    )

    with capture_run_logs() as logs:
        try:
            await asyncio.wait_for(recorder.start_event("a-timeout").wait(), timeout=2)
            await wait_until(
                lambda: any(
                    "timed out" in message and "daily" in message
                    for message in logs.messages
                ),
                message="timeout warning for A",
            )

            assert recorder.has_event("sender_cancelled", "a-timeout")
            assert not recorder.has_event("sender_end", "a-timeout")
            assert any("timed out" in message for message in logs.messages)

            await wait_until(lambda: len(source_b.posts) == 1, message="B initial post")

            # Advancing one controlled minute retries A only because the
            # timeout callback freed A's source-scoped slot.
            controlled_clock.advance_minutes(1)
            await wait_until(
                lambda: recorder.kick_counts.get("a-timeout", 0) >= 2,
                message="A retry after timeout",
            )
            await wait_until(
                lambda: len(source_b.posts) == 2,
                message="B next-minute post",
            )
            await wait_until(
                lambda: sum("timed out" in message for message in logs.messages) >= 2,
                message="second A timeout warning",
            )

            assert recorder.kick_counts["a-timeout"] == 2
            assert recorder.kick_counts["b-timeout"] == 2
            assert [post["task_id"] for post in source_b.posts] == [
                "b-timeout",
                "b-timeout",
            ]
        finally:
            await stop_loop(loop_task, recorder)


async def test_skip_first_run_dual_source_uses_own_last_state(
    controlled_clock: ControlledClock,
) -> None:
    recorder = EventRecorder()
    broker = GateBroker(recorder)
    source_a = HandoverSource("A", recorder)
    source_b = HandoverSource("B", recorder)
    source_a.publish_daily(generation=1, task_id="a-skip-first")
    source_b.publish_daily(generation=1, task_id="b-skip-first")

    scheduler = TaskiqScheduler(broker, [source_a, source_b])
    loop, loop_task = start_loop(
        scheduler,
        skip_first_run=True,
        update_interval=timedelta(hours=1),
    )
    try:
        await REAL_SLEEP(0.2)

        assert recorder.kick_counts == {}
        assert source_a.posts == []
        assert source_b.posts == []
        assert loop.cron_tasks_last_run[ScheduleKey(source_a, "daily", "1")] == T0
        assert loop.cron_tasks_last_run[ScheduleKey(source_b, "daily", "1")] == T0

        controlled_clock.advance_minutes(1)
        await wait_until(
            lambda: len(source_a.posts) == 1 and len(source_b.posts) == 1,
            message="both sources fire at next minute",
        )
        assert recorder.kick_counts == {"a-skip-first": 1, "b-skip-first": 1}

        controlled_clock.advance_minutes(1)
        await wait_until(
            lambda: len(source_a.posts) == 2 and len(source_b.posts) == 2,
            message="both sources fire at second minute",
        )
        assert recorder.kick_counts == {"a-skip-first": 2, "b-skip-first": 2}
    finally:
        await stop_loop(loop_task, recorder)


async def test_skip_first_run_dual_source_different_crons_judge_independently(
    controlled_clock: ControlledClock,
) -> None:
    recorder = EventRecorder()
    broker = GateBroker(recorder)
    source_a = HandoverSource("A", recorder)
    source_b = HandoverSource("B", recorder)
    source_a.publish_daily(generation=1, task_id="a-every-minute", cron=EVERY_MINUTE)
    source_b.publish_daily(generation=1, task_id="b-at-half-past", cron=HALF_PAST)

    scheduler = TaskiqScheduler(broker, [source_a, source_b])
    _loop, loop_task = start_loop(
        scheduler,
        skip_first_run=True,
        update_interval=timedelta(hours=1),
    )
    try:
        await REAL_SLEEP(0.2)
        assert recorder.kick_counts == {}

        # 10:01: the every-minute source fires; the half-past source does not.
        controlled_clock.advance_minutes(1)
        await wait_until(lambda: len(source_a.posts) == 1, message="A fires at 10:01")
        await REAL_SLEEP(0.05)
        assert source_b.posts == []
        assert recorder.kick_counts == {"a-every-minute": 1}

        # 10:30: B's own cron matches; A matches as well.
        controlled_clock.advance_minutes(29)
        await wait_until(lambda: len(source_b.posts) == 1, message="B fires at 10:30")
        await wait_until(lambda: len(source_a.posts) == 2, message="A fires at 10:30")

        assert recorder.kick_counts["b-at-half-past"] == 1
        assert recorder.kick_counts["a-every-minute"] == 2
    finally:
        await stop_loop(loop_task, recorder)


async def test_stale_generation_callback_keeps_current_slot() -> None:
    source = HandoverSource("A", EventRecorder())
    loop = asyncio.get_running_loop()

    async def _noop() -> None:
        return None

    old_send = loop.create_task(_noop(), name="old-generation-send")
    new_send = loop.create_task(_noop(), name="new-generation-send")
    await asyncio.gather(old_send, new_send)

    key_old = ScheduleKey(source, "daily", "1")
    key_new = ScheduleKey(source, "daily", "2")
    running = {key_old: old_send, key_new: new_send}

    discard_running_schedule(running, key_old, old_send)

    assert key_old not in running
    assert running[key_new] is new_send

    # A late callback for an old send must not evict a newer task that now
    # owns the same key (defensive identity check).
    same_key_running = {key_old: new_send}
    discard_running_schedule(same_key_running, key_old, old_send)
    assert same_key_running[key_old] is new_send


def test_generation_alias_and_attribute_resolution() -> None:
    by_alias = ScheduledTask(
        task_name="t",
        labels={},
        args=[],
        kwargs={},
        cron=EVERY_MINUTE,
        schedule_id="daily",
        generation=3,
    )
    assert schedule_generation_of(by_alias) == "3"

    by_field = ScheduledTask(
        task_name="t",
        labels={},
        args=[],
        kwargs={},
        cron=EVERY_MINUTE,
        schedule_id="daily",
        schedule_generation="epoch-2",
    )
    assert schedule_generation_of(by_field) == "epoch-2"

    legacy = ScheduledTask(
        task_name="t",
        labels={},
        args=[],
        kwargs={},
        cron=EVERY_MINUTE,
        schedule_id="daily",
    )
    assert schedule_generation_of(legacy) == ""

    key = ScheduleKey(source=None, schedule_id="daily")  # type: ignore[arg-type]
    assert key == (None, "daily", "")
    assert key.generation == ""
