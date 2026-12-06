# SPDX-FileCopyrightText: 2022 Hynek Schlawack <hs@ox.cx>
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio

from contextlib import asynccontextmanager

import pytest

import stamina

from stamina.instrumentation import RetryDetails, set_on_retry_hooks


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    """
    These lifecycle tests use asyncio's explicit task cancellation.
    """
    return "asyncio"


class VirtualClock:
    """
    Deterministic stand-in for the backoff sleep.

    Instead of sleeping in real time, it records the requested delay, signals
    that a wait for that delay started, and blocks until the test releases it
    -- a local barrier that makes every scheduling point explicit.
    """

    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self.timeline: list[str] = []
        self._started: dict[float, asyncio.Event] = {}
        self._release: dict[float, asyncio.Event] = {}

    def _event(
        self, events: dict[float, asyncio.Event], delay: float
    ) -> asyncio.Event:
        if delay not in events:
            events[delay] = asyncio.Event()

        return events[delay]

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.timeline.append(f"sleep-{delay}")
        self._event(self._started, delay).set()

        await self._event(self._release, delay).wait()

    async def wait_until_sleeping(self, delay: float) -> None:
        await self._event(self._started, delay).wait()

    def release(self, delay: float) -> None:
        self._event(self._release, delay).set()


@pytest.fixture
def clock(monkeypatch):
    c = VirtualClock()
    monkeypatch.setattr(stamina._core, "_smart_sleep", c.sleep)

    return c


class RecordingCM:
    """
    Context manager that records entering, exiting, and the exception that
    was passed into `__exit__`.
    """

    def __init__(self, name: str, timeline: list[str]) -> None:
        self.name = name
        self.timeline = timeline
        self.exit_exc = None

    def __enter__(self):
        self.timeline.append(f"{self.name}-enter")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.timeline.append(f"{self.name}-exit")
        self.exit_exc = exc


class AsyncRecordingCM:
    __slots__ = ("enter_gate", "exit_gate", "name", "timeline")

    def __init__(
        self,
        name: str,
        timeline: list[str],
        enter_gate: asyncio.Event | None = None,
        exit_gate: asyncio.Event | None = None,
    ) -> None:
        self.name = name
        self.timeline = timeline
        self.enter_gate = enter_gate
        self.exit_gate = exit_gate

    async def __aenter__(self):
        self.timeline.append(f"{self.name}-enter-start")

        if self.enter_gate is not None:
            await self.enter_gate.wait()

        self.timeline.append(f"{self.name}-enter")

        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.timeline.append(f"{self.name}-exit-start")

        if self.exit_gate is not None:
            await self.exit_gate.wait()

        self.timeline.append(f"{self.name}-exit")


class TestCancellationDuringEntry:
    async def test_only_entered_observers_are_exited(self):
        """
        If a cancellation interrupts the second, async observer's entry, only
        the first observer -- the one that actually entered -- is exited.
        """
        timeline: list[str] = []
        async_enter_started = asyncio.Event()
        never = asyncio.Event()

        sync_cm = RecordingCM("sync", timeline)

        def sync_hook(details):
            return sync_cm

        async_cm = AsyncRecordingCM("async", timeline, enter_gate=never)

        def async_hook(details):
            async_enter_started.set()
            return async_cm

        set_on_retry_hooks([sync_hook, async_hook])

        @stamina.retry(on=ValueError, wait_max=0)
        async def f():
            raise ValueError

        task = asyncio.create_task(f())
        await async_enter_started.wait()

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert ["sync-enter", "async-enter-start", "sync-exit"] == timeline
        # The first observer saw the cancellation passed through.
        assert isinstance(sync_cm.exit_exc, asyncio.CancelledError)


class TestCancellationDuringExit:
    async def test_close_finishes_before_cancellation_is_raised(self, clock):
        """
        A second external cancellation while an async observer is exiting
        doesn't cut the close short. The original cancellation is delivered
        only after every observer is closed.

        A second retry instance that shares the same configuration keeps
        waiting undisturbed -- its observer window is independent.
        """
        timeline: list[str] = []
        release_first_exit = asyncio.Event()
        second_entered = asyncio.Event()
        first_exit_started = asyncio.Event()

        class FirstAsyncCM(AsyncRecordingCM):
            async def __aexit__(self, exc_type, exc, tb):
                timeline.append(f"{self.name}-exit-start")
                first_exit_started.set()
                await release_first_exit.wait()
                timeline.append(f"{self.name}-exit")

        def sync_observer(details):
            if details.name.endswith("f_first"):
                return RecordingCM("sync", timeline)

            return None

        def async_observer(details):
            if details.name.endswith("f_first"):
                return FirstAsyncCM("async", timeline)

            second_entered.set()

            return AsyncRecordingCM("second", timeline)

        set_on_retry_hooks([sync_observer, async_observer])

        @stamina.retry(
            on=ValueError,
            wait_initial=0.1,
            wait_max=0.1,
            wait_jitter=0,
            attempts=2,
        )
        async def f_first():
            raise ValueError

        @stamina.retry(
            on=ValueError,
            wait_initial=0.25,
            wait_max=0.25,
            wait_jitter=0,
            attempts=2,
        )
        async def f_second():
            raise ValueError

        # The first instance schedules a retry; its window is open while it
        # waits.
        task = asyncio.create_task(f_first())
        await clock.wait_until_sleeping(0.1)

        # A second instance with the same configuration enters its own
        # observer window and blocks in its own (virtual) backoff.
        second = asyncio.create_task(f_second())
        await second_entered.wait()
        await clock.wait_until_sleeping(0.25)

        # Let the first instance's wait finish. Its retry fails again, which
        # closes the window -- and the async observer blocks in its exit.
        clock.release(0.1)
        await first_exit_started.wait()
        await asyncio.sleep(0)

        # First external cancellation.
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "close must not have been cut short"

        # A second external cancellation arrives while the async exit waits
        # for local persistence.
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "close must still not have been cut short"

        # B's window is independent and still open while it waits.
        assert not second.done()
        assert "second-enter" in timeline
        assert "second-exit" not in timeline

        release_first_exit.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        first_events = [
            e for e in timeline if not e.startswith("second-")
        ]

        assert [
            "sync-enter",
            "async-enter-start",
            "async-enter",
            "async-exit-start",
            "async-exit",
            "sync-exit",
        ] == first_events

        # B is still waiting in its own window.
        assert not second.done()
        assert "second-exit" not in timeline

        # Let B's backoff finish: it retries, fails again, and finally gives
        # up. Its own window is exited -- untouched by the first instance's
        # cancellation.
        clock.release(0.25)

        with pytest.raises(ValueError):
            await second

        assert "second-exit" in timeline
        assert [0.1, 0.25] == clock.sleeps






class TestAsyncGeneratorLifecycle:
    async def test_cancelled_while_waiting_closes_window_and_generator(
        self, clock
    ):
        """
        Cancelling the task that pulls the next item from a decorated async
        generator while stamina waits to retry closes the wait, the wrapped
        generator, and the observer window. The canceled retry yields no stale
        item, and RetryDetails records the planned wait.
        """
        timeline: list[str] = []
        details: list[RetryDetails] = []
        cm = RecordingCM("observer", timeline)

        set_on_retry_hooks([lambda d: details.append(d) or cm])

        @stamina.retry(
            on=ValueError,
            wait_initial=0.5,
            wait_max=1,
            wait_jitter=0,
            attempts=3,
        )
        async def gen():
            timeline.append("gen-start")
            try:
                yield 1
                timeline.append("gen-fail")
                raise ValueError("temporarily unavailable")
            finally:
                timeline.append("gen-closed")

        agen = gen()

        assert 1 == await anext(agen)
        assert ["gen-start"] == timeline

        task = asyncio.create_task(agen.__anext__())
        await clock.wait_until_sleeping(0.5)

        assert [
            "gen-start",
            "gen-fail",
            "gen-closed",
            "observer-enter",
        ] == timeline
        assert [0.5] == clock.sleeps

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert [
            "gen-start",
            "gen-fail",
            "gen-closed",
            "observer-enter",
            "observer-exit",
        ] == timeline

        # The observer window and the wrapped generator are already closed;
        # an explicit close is a no-op and the generator stays exhausted.
        await agen.aclose()

        with pytest.raises(StopAsyncIteration):
            await agen.__anext__()

        assert 1 == details[0].retry_num
        assert 0.5 == details[0].wait_for
        assert 0.0 == details[0].waited_so_far
        assert isinstance(details[0].caused_by, ValueError)
        assert "gen-restart" not in timeline
        assert timeline.count("gen-closed") == 1


class TestNormalLifecycleParity:
    async def test_sync_and_async_agree_on_attempts_cause_and_wait(
        self, clock
    ):
        """
        The sync and async entry points report the same attempt numbers,
        causes, planned waits, and hook order. The observer window closes
        right before the next attempt, in both.
        """
        sync_events: list[str] = []
        sync_details: list[RetryDetails] = []
        sync_cms = []

        @stamina.retry(
            on=ValueError,
            attempts=3,
            wait_initial=0.05,
            wait_max=0.05,
            wait_jitter=0,
        )
        def sync_f():
            sync_events.append("attempt")
            if len([e for e in sync_events if e == "attempt"]) < 3:
                raise ValueError("sync")

            return 42

        async_events: list[str] = []
        async_details: list[RetryDetails] = []
        async_cms = []

        @stamina.retry(
            on=ValueError,
            attempts=3,
            wait_initial=0.5,
            wait_max=0.5,
            wait_jitter=0,
        )
        async def async_f():
            async_events.append("attempt")
            if len([e for e in async_events if e == "attempt"]) < 3:
                raise ValueError("async")

            return 42

        def make_hooks(events, details, cms):
            def hook(d):
                details.append(d)
                events.append(f"hook-{d.retry_num}")
                cm = RecordingCM(f"cm-{d.retry_num}", events)
                cms.append(cm)

                return cm

            return [hook]

        set_on_retry_hooks(make_hooks(sync_events, sync_details, sync_cms))

        # Sync path sleeps for 0.05 seconds for real; that's short enough.
        assert 42 == sync_f()

        set_on_retry_hooks(make_hooks(async_events, async_details, async_cms))
        clock.release(0.5)

        assert 42 == await async_f()

        assert [1, 2] == [d.retry_num for d in sync_details]
        assert [1, 2] == [d.retry_num for d in async_details]

        assert [ValueError, ValueError] == [
            type(d.caused_by) for d in sync_details
        ] == [type(d.caused_by) for d in async_details]

        assert [0.05, 0.05] == [d.wait_for for d in sync_details]
        assert [0.5, 0.5] == [d.wait_for for d in async_details]

        # Hooks run before the wait; observers are exited before the next
        # attempt executes.
        assert [
            "attempt",
            "hook-1",
            "cm-1-enter",
            "cm-1-exit",
            "attempt",
            "hook-2",
            "cm-2-enter",
            "cm-2-exit",
            "attempt",
        ] == sync_events
        assert [
            "attempt",
            "hook-1",
            "cm-1-enter",
            "cm-1-exit",
            "attempt",
            "hook-2",
            "cm-2-enter",
            "cm-2-exit",
            "attempt",
        ] == async_events

    async def test_async_observer_may_await_local_record_keeping(self):
        """
        Async observers can await asynchronous work on both enter and exit in
        the normal, non-cancelled path.
        """
        timeline = []
        entered = asyncio.Event()
        exit_released = asyncio.Event()

        @asynccontextmanager
        async def observer(details):
            timeline.append("enter-start")
            entered.set()
            timeline.append("enter-end")
            yield
            timeline.append("exit-start")
            await exit_released.wait()
            timeline.append("exit-end")

        set_on_retry_hooks([observer])

        calls = 0

        @stamina.retry(on=ValueError, wait_max=0)
        async def f():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError

            return 42

        task = asyncio.create_task(f())
        await entered.wait()
        await asyncio.sleep(0)

        exit_released.set()

        assert 42 == await task
        assert [
            "enter-start",
            "enter-end",
            "exit-start",
            "exit-end",
        ] == timeline


class TestCancellationDuringRetryClose:
    async def test_cancellation_while_closing_before_retry_wins(self):
        """
        If an observer is being exited in preparation for the next attempt and
        the caller is canceled, the caller receives the cancellation -- not
        the failure that caused the retry.
        """
        entered = asyncio.Event()
        exit_gate = asyncio.Event()
        exited = []

        class CM:
            async def __aenter__(self):
                entered.set()

            async def __aexit__(self, *_):
                await exit_gate.wait()
                exited.append("exit")

        set_on_retry_hooks([lambda details: CM()])

        @stamina.retry(on=ValueError, attempts=3, wait_max=0)
        async def f():
            raise ValueError("original")

        task = asyncio.create_task(f())
        await entered.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "the close must finish despite the cancel"

        exit_gate.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert ["exit"] == exited


class TestAllAsyncEntryPoints:
    @staticmethod
    def _async_observer(events: list[str]):
        class CM:
            async def __aenter__(self):
                events.append("enter")

            async def __aexit__(self, *_):
                events.append("exit")

        return CM()

    async def test_async_retry_context_awaits_async_observers(self, clock):
        """
        The async retry_context iterator enters and exits asynchronous
        observers around each wait.
        """
        events: list[str] = []
        calls = 0

        set_on_retry_hooks(
            [lambda details: self._async_observer(events)]
        )
        clock.release(0.5)

        async for attempt in stamina.retry_context(
            on=ValueError,
            attempts=2,
            wait_initial=0.5,
            wait_max=0.5,
            wait_jitter=0,
        ):
            with attempt:
                calls += 1
                if calls == 1:
                    raise ValueError

        assert ["enter", "exit"] == events

    async def test_async_retrying_caller_awaits_async_observers(self, clock):
        """
        AsyncRetryingCaller enters and exits asynchronous observers around
        each wait.
        """
        events: list[str] = []
        calls = 0

        set_on_retry_hooks(
            [lambda details: self._async_observer(events)]
        )

        caller = stamina.AsyncRetryingCaller(
            attempts=2, wait_initial=0.5, wait_max=0.5, wait_jitter=0
        )

        async def flaky():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError

            return 42

        clock.release(0.5)

        assert 42 == await caller.on(ValueError)(flaky)
        assert ["enter", "exit"] == events

    def test_sync_entry_still_accepts_sync_observers(self):
        """
        Synchronous entry points keep accepting synchronous observers. Their
        windows are closed before the next attempt and when retries end.
        """
        events: list[str] = []
        calls = 0

        def sync_observer(details):
            class CM:
                def __enter__(self):
                    events.append("sync-enter")

                def __exit__(self, *_):
                    events.append("sync-exit")

            return CM()

        set_on_retry_hooks([sync_observer])

        @stamina.retry(on=ValueError, attempts=2, wait_max=0)
        def f():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError

            return 42

        assert 42 == f()
        assert ["sync-enter", "sync-exit"] == events

    def test_sync_generator_entry_closes_observers(self):
        """
        Sync generator functions also close their observer window before the
        retried restart and when they finish.
        """
        events: list[str] = []
        calls = 0

        def sync_observer(details):
            class CM:
                def __enter__(self):
                    events.append("enter")

                def __exit__(self, *_):
                    events.append("exit")

            return CM()

        set_on_retry_hooks([sync_observer])

        @stamina.retry(on=ValueError, attempts=2, wait_max=0)
        def gen():
            nonlocal calls
            calls += 1
            yield calls
            if calls == 1:
                raise ValueError

        assert [1, 2] == list(gen())
        # One window per scheduled retry, each closed before the retry.
        assert ["enter", "exit"] == events

    def test_window_does_not_leak_into_later_call(self):
        """
        A window left behind by one call is not seen -- or later closed
        twice -- by the next call of the same decorated function.
        """
        events: list[str] = []

        def sync_observer(details):
            class CM:
                def __enter__(self):
                    events.append("enter")

                def __exit__(self, *_):
                    events.append("exit")

            return CM()

        set_on_retry_hooks([sync_observer])

        @stamina.retry(on=ValueError, attempts=2, wait_max=0)
        def f():
            raise ValueError

        with pytest.raises(ValueError):
            f()
        with pytest.raises(ValueError):
            f()

        # Exactly one window per call, closed exactly once.
        assert ["enter", "exit", "enter", "exit"] == events


class TestWindowsNotOpened:
    async def test_exhausted_attempts_never_open_a_window(self):
        """
        If the last attempt fails, no retry is scheduled, so no observer is
        entered for the attempt that never happens.
        """
        entered = []

        def hook(details):
            entered.append(details.retry_num)

            class CM:
                def __enter__(self):
                    entered.append("enter")

                def __exit__(self, *_):
                    entered.append("exit")

            return CM()

        set_on_retry_hooks([hook])

        @stamina.retry(on=ValueError, attempts=1, wait_max=0)
        async def f():
            raise ValueError

        with pytest.raises(ValueError):
            await f()

        assert [] == entered

    async def test_next_attempt_past_timeout_never_opens_a_window(self, clock):
        """
        If the upcoming wait would exceed the timeout, stamina gives up before
        scheduling the retry, so no observer is entered.
        """
        entered = []

        def hook(details):
            entered.append(details.retry_num)

            return None

        set_on_retry_hooks([hook])

        @stamina.retry(
            on=ValueError, timeout=0.01, wait_initial=5, wait_jitter=0
        )
        async def f():
            raise ValueError

        with pytest.raises(ValueError):
            await f()

        assert [] == entered
        assert [] == clock.sleeps


class TestExitErrorsAndMidEntryFailures:
    def test_sync_mid_entry_failure_exits_earlier_observers(self):
        """
        If a later hook raises while the window is being entered, everything
        that already entered is exited in reverse order.
        """
        timeline = []

        def first(details):
            return RecordingCM("first", timeline)

        def boom(details):
            timeline.append("boom")
            raise RuntimeError("hook failed")

        set_on_retry_hooks([first, boom])

        @stamina.retry(on=ValueError, attempts=3, wait_max=0)
        def f():
            raise ValueError

        with pytest.raises(RuntimeError, match="hook failed"):
            f()

        assert ["first-enter", "boom", "first-exit"] == timeline

    def test_sync_exit_error_keeps_original_failure_and_closes_rest(self):
        """
        An observer that raises on exit doesn't keep the remaining observers
        open, and doesn't replace the failure that caused the retry.
        """
        timeline = []
        exits = []

        class BoomOnExit(RecordingCM):
            def __exit__(self, *exc_info):
                exits.append(self.name)
                super().__exit__(*exc_info)
                raise RuntimeError(f"{self.name} failed to exit")

        class CM(RecordingCM):
            def __exit__(self, *exc_info):
                exits.append(self.name)
                super().__exit__(*exc_info)

        def outer(details):
            return CM("outer", timeline)

        def inner(details):
            return BoomOnExit("inner", timeline)

        set_on_retry_hooks([outer, inner])

        raised = []

        @stamina.retry(on=ValueError, attempts=2, wait_max=0)
        def f():
            raised.append(ValueError("original"))
            raise raised[-1]

        with pytest.raises(ValueError, match="original") as ei:
            f()

        # Reverse order: inner exits (and raises) first, outer still closes.
        assert ["inner", "outer"] == exits

        # The original failure is preserved, not displaced. The exit error is
        # diagnosable as a note on the exception whose retry was scheduled.
        assert ei.value is raised[-1]
        notes = getattr(raised[0], "__notes__", ())
        assert any("failed to exit" in note for note in notes)

    async def test_async_mid_entry_failure_exits_entered_observers(self):
        """
        If entering a later async observer fails, everything that already
        entered is exited in reverse order; the entry failure propagates.
        """
        timeline = []

        class FailingCM:
            async def __aenter__(self):
                timeline.append("failing-enter-start")
                raise RuntimeError("entry failed")

            async def __aexit__(self, *_):  # pragma: no cover
                timeline.append("failing-exit")

        set_on_retry_hooks(
            [
                lambda d: RecordingCM("first", timeline),
                lambda d: AsyncRecordingCM("second", timeline),
                lambda d: FailingCM(),
            ]
        )

        @stamina.retry(on=ValueError, wait_max=0, attempts=2)
        async def f():
            raise ValueError

        with pytest.raises(RuntimeError, match="entry failed"):
            await f()

        assert [
            "first-enter",
            "second-enter-start",
            "second-enter",
            "failing-enter-start",
            "second-exit-start",
            "second-exit",
            "first-exit",
        ] == timeline

    async def test_async_mid_entry_cancellation_exits_entered_observers(self):
        """
        A cancellation in the middle of entering an async observer exits the
        observers that already entered, in reverse order, and the caller still
        receives the cancellation.
        """
        timeline = []
        never = asyncio.Event()

        set_on_retry_hooks(
            [
                lambda d: RecordingCM("first", timeline),
                lambda d: RecordingCM("second", timeline),
                lambda d: AsyncRecordingCM(
                    "third", timeline, enter_gate=never
                ),
            ]
        )

        @stamina.retry(on=ValueError, wait_max=0)
        async def f():
            raise ValueError

        task = asyncio.create_task(f())
        while "third-enter-start" not in timeline:
            await asyncio.sleep(0)

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert [
            "first-enter",
            "second-enter",
            "third-enter-start",
            "second-exit",
            "first-exit",
        ] == timeline
