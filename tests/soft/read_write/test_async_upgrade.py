from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

import pytest

from filelock import SoftReadWriteLock
from tests.capability_marks import XFAIL_WITHOUT_COROUTINE_CANCELLATION

from .async_helpers import TASK_WAIT, BackendGate, make_async_lock, writer_gets_in

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture

pytestmark: Final[list[pytest.MarkDecorator]] = [
    pytest.mark.requires_hard_links,
    pytest.mark.usefixtures("clear_singletons"),
]


@pytest.mark.asyncio
async def test_async_upgrade_promotes_a_single_task_read(tmp_path: Path) -> None:
    lock = make_async_lock(tmp_path)
    await lock.acquire_read(timeout=TASK_WAIT)
    read_generation = lock.generation

    assert await lock.try_upgrade_to_write(blocking=False) is True
    assert lock._lock._hold is not None and lock._lock._hold.mode == "write"
    assert lock.generation > read_generation

    await lock.release()
    assert await asyncio.to_thread(writer_gets_in, tmp_path)
    await lock.close()


@pytest.mark.asyncio
async def test_async_upgrade_is_refused_while_another_task_shares_the_read(tmp_path: Path) -> None:
    lock = make_async_lock(tmp_path)
    ready = asyncio.Event()
    proceed = asyncio.Event()
    await lock.acquire_read(timeout=TASK_WAIT)

    async def second_reader() -> None:
        await lock.acquire_read(timeout=TASK_WAIT)
        ready.set()
        await proceed.wait()
        await lock.release()

    task = asyncio.create_task(second_reader())
    await ready.wait()
    assert len(lock._owners._holds) == 2

    with pytest.raises(RuntimeError, match="another task still holds a read level"):
        await lock.try_upgrade_to_write(blocking=False)

    proceed.set()
    await task
    assert len(lock._owners._holds) == 1
    assert await lock.try_upgrade_to_write(blocking=False) is True
    await lock.release(force=True)
    await lock.close()


@pytest.mark.asyncio
async def test_async_contended_upgrade_returns_false_and_keeps_the_read(tmp_path: Path) -> None:
    first = make_async_lock(tmp_path)
    second = make_async_lock(tmp_path)
    await first.acquire_read(timeout=TASK_WAIT)
    read_generation = first.generation
    await second.acquire_read(timeout=TASK_WAIT)

    assert await first.try_upgrade_to_write(blocking=False) is False
    assert first._lock._hold is not None and first._lock._hold.mode == "read"
    assert first.generation == read_generation
    assert not await asyncio.to_thread(writer_gets_in, tmp_path)

    await second.release()
    assert await first.try_upgrade_to_write(blocking=False) is True
    await first.release()
    await first.close()
    await second.close()


@pytest.mark.asyncio
async def test_async_blocking_upgrade_retries_until_the_other_reader_leaves(tmp_path: Path) -> None:
    first = make_async_lock(tmp_path)
    ready = asyncio.Event()
    await first.acquire_read(timeout=TASK_WAIT)

    async def peer_reader() -> None:
        other = make_async_lock(tmp_path)
        await other.acquire_read(timeout=TASK_WAIT)
        ready.set()
        await asyncio.sleep(0.2)
        await other.release()
        await other.close()

    task = asyncio.create_task(peer_reader())
    await ready.wait()
    try:
        assert await first.try_upgrade_to_write(timeout=TASK_WAIT, blocking=True) is True
    finally:
        await task
    assert first._lock._hold.mode == "write"
    await first.release(force=True)
    await first.close()


@pytest.mark.asyncio
async def test_async_nested_read_upgrade_unwinds_one_level_per_release(tmp_path: Path) -> None:
    lock = make_async_lock(tmp_path)
    await lock.acquire_read(timeout=TASK_WAIT)
    await lock.acquire_read(timeout=TASK_WAIT)
    assert list(lock._owners._holds.values())[0].depths[lock._via] == 2

    assert await lock.try_upgrade_to_write(blocking=False) is True
    assert lock._lock._hold.mode == "write"
    assert lock._owners._mode == "write"
    assert list(lock._owners._holds.values())[0].depths[lock._via] == 2

    await lock.release()
    assert lock._lock._hold is not None and lock._owners._mode == "write"
    assert not await asyncio.to_thread(writer_gets_in, tmp_path)
    await lock.release()
    assert lock._lock._hold is None
    assert await asyncio.to_thread(writer_gets_in, tmp_path)
    await lock.close()


@pytest.mark.asyncio
async def test_async_upgrade_without_a_hold_raises(tmp_path: Path) -> None:
    lock = make_async_lock(tmp_path)
    with pytest.raises(RuntimeError, match="not held by this task"):
        await lock.try_upgrade_to_write(blocking=False)
    await lock.close()


@pytest.mark.asyncio
async def test_async_upgrade_from_a_write_hold_raises(tmp_path: Path) -> None:
    lock = make_async_lock(tmp_path)
    await lock.acquire_write(timeout=TASK_WAIT)
    with pytest.raises(RuntimeError, match="only a held read lock"):
        await lock.try_upgrade_to_write(blocking=False)
    await lock.release(force=True)
    await lock.close()


@pytest.mark.asyncio
@XFAIL_WITHOUT_COROUTINE_CANCELLATION
async def test_async_canceled_blocking_upgrade_keeps_the_read(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    lock = make_async_lock(tmp_path)
    ready = asyncio.Event()
    proceed = asyncio.Event()

    async def peer_reader() -> None:
        other = make_async_lock(tmp_path)
        await other.acquire_read(timeout=TASK_WAIT)
        ready.set()
        await proceed.wait()
        await other.release()
        await other.close()

    async def read_then_upgrade() -> bool:
        await lock.acquire_read(timeout=TASK_WAIT)
        return await lock.try_upgrade_to_write(timeout=2, blocking=True)

    peer = asyncio.create_task(peer_reader())
    gate = BackendGate(mocker, "_try_upgrade", SoftReadWriteLock._try_upgrade)
    upgrading = asyncio.create_task(read_then_upgrade())
    await ready.wait()
    await gate.started.wait()

    upgrading.cancel()
    gate.resume()
    with pytest.raises(asyncio.CancelledError):
        await upgrading

    # The cancellation never released the read, so a writer still cannot enter.
    assert lock._lock._hold is not None and lock._lock._hold.mode == "read"
    assert not await asyncio.to_thread(writer_gets_in, tmp_path)

    proceed.set()
    await peer
    await lock.close()
