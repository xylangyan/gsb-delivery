from __future__ import annotations

import asyncio
import contextvars
import threading
import typing as t

import pytest

from blinker import Signal


def test_mute_is_local_to_sending_context() -> None:
    sig = Signal()
    received: list[t.Any] = []

    def receiver(sender: t.Any, **kwargs: t.Any) -> str:
        received.append(sender)
        return f"got {sender}"

    sig.connect(receiver, weak=False)

    async def drill() -> None:
        with sig.muted():
            await asyncio.sleep(0.02)
            assert sig.send("drill") == []

    async def other_task() -> list[tuple[t.Any, t.Any]]:
        await asyncio.sleep(0.01)
        return sig.send("real")

    async def main() -> None:
        drill_run = asyncio.create_task(drill())
        other_run = asyncio.create_task(other_task())
        result = await other_run
        await drill_run
        assert result == [(receiver, "got real")]

    asyncio.run(main())
    assert received == ["real"]


def test_muted_send_and_send_async_return_empty() -> None:
    sync_signal = Signal()
    async_signal = Signal()
    sync_hits: list[t.Any] = []
    async_hits: list[t.Any] = []

    def sync_receiver(sender: t.Any, **kwargs: t.Any) -> None:
        sync_hits.append(sender)

    async def async_receiver(sender: t.Any, **kwargs: t.Any) -> None:
        async_hits.append(sender)

    sync_signal.connect(sync_receiver, weak=False)
    async_signal.connect(async_receiver, weak=False)

    async def main() -> None:
        with sync_signal.muted():
            assert sync_signal.send("sync") == []
        with async_signal.muted():
            assert await async_signal.send_async("async") == []

        assert sync_signal.send("sync-later") == [(sync_receiver, None)]
        assert await async_signal.send_async("async-later") == [(async_receiver, None)]

    asyncio.run(main())
    assert sync_hits == ["sync-later"]
    assert async_hits == ["async-later"]


def test_muting_one_signal_does_not_mute_another() -> None:
    first = Signal()
    second = Signal()
    hits: list[t.Any] = []

    first.connect(lambda sender, **kw: hits.append(("first", sender)), weak=False)
    second.connect(lambda sender, **kw: hits.append(("second", sender)), weak=False)

    with first.muted():
        first.send("a")
        second.send("b")

    assert hits == [("second", "b")]


def test_nested_mute_blocks_have_independent_lifetimes() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    with sig.muted():
        with sig.muted():
            sig.send("inner")
        # Exiting the inner block must not re-enable the outer one.
        sig.send("outer-still-active")

    sig.send("after")
    assert hits == ["after"]


def test_spawned_task_inherits_open_mute() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    ready = asyncio.Event()

    async def child() -> list[t.Any]:
        ready.set()
        await asyncio.sleep(0.01)
        return sig.send("child")

    async def main() -> None:
        with sig.muted():
            task = asyncio.create_task(child())
            await ready.wait()
            assert await task == []

        assert hits == []

    asyncio.run(main())


def test_spawned_task_does_not_keep_an_ended_mute() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def child() -> list[t.Any]:
        entered.set()
        await release.wait()
        # The parent block has exited by now; the copied zone must be stale.
        return sig.send("late")

    async def drill() -> t.Any:
        with sig.muted():
            task = asyncio.create_task(child())
            await entered.wait()
            return task

    async def main() -> None:
        task = await drill()
        release.set()
        result = await task
        assert result and hits == ["late"]

    asyncio.run(main())


def test_child_inner_mute_has_its_own_lifetime() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    inner_entered = asyncio.Event()
    outer_exited = asyncio.Event()

    async def child() -> list[t.Any]:
        with sig.muted():
            inner_entered.set()
            await outer_exited.wait()
            sig.send("still-inside-inner")
        return sig.send("after-inner")

    async def main() -> None:
        with sig.muted():
            task = asyncio.create_task(child())
            await inner_entered.wait()

        outer_exited.set()
        result = await task
        assert result
        assert hits == ["after-inner"]

    asyncio.run(main())


def test_ending_one_drill_does_not_end_an_independent_drill() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    b_entered = asyncio.Event()
    a_exited = asyncio.Event()

    async def task_a() -> None:
        with sig.muted():
            sig.send("a-drill")
            a_exited.set()
            await b_entered.wait()

    async def task_b() -> list[t.Any]:
        with sig.muted():
            b_entered.set()
            await a_exited.wait()
            # A's drill has ended; B's own still-open drill must stay silent.
            return sig.send("b-still-drilling")

    async def main() -> None:
        a = asyncio.create_task(task_a())
        b = asyncio.create_task(task_b())
        assert await b == []
        await a

    asyncio.run(main())
    assert hits == []


def test_mute_is_released_when_block_raises() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    with pytest.raises(RuntimeError):
        with sig.muted():
            sig.send("inside")
            raise RuntimeError("drill aborted")

    sig.send("after")
    assert hits == ["after"]


def test_plain_thread_starts_without_the_other_context_mute() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    with sig.muted():
        result: dict[str, t.Any] = {}
        thread = threading.Thread(
            target=lambda: result.update(value=sig.send("thread"))
        )
        thread.start()
        thread.join()

    assert result["value"]
    assert hits == ["thread"]


def test_copied_context_thread_loses_mute_when_block_exits() -> None:
    sig = Signal()
    hits: list[t.Any] = []
    sig.connect(lambda sender, **kw: hits.append(sender), weak=False)

    with sig.muted():
        copied = contextvars.copy_context()
        muted_result: dict[str, t.Any] = {}
        thread = threading.Thread(
            target=lambda: copied.run(
                lambda: muted_result.update(value=sig.send("while-open"))
            )
        )
        thread.start()
        thread.join()

    assert muted_result["value"] == []

    live_result: dict[str, t.Any] = {}
    thread = threading.Thread(
        target=lambda: copied.run(
            lambda: live_result.update(value=sig.send("after-exit"))
        )
    )
    thread.start()
    thread.join()

    assert live_result["value"]
    assert hits == ["after-exit"]


def test_real_send_keeps_receiver_return_values() -> None:
    sig = Signal()

    def receiver(sender: t.Any, **kwargs: t.Any) -> int:
        return 42

    sig.connect(receiver, weak=False)

    with sig.muted():
        assert sig.send("x") == []

    assert sig.send("x") == [(receiver, 42)]
