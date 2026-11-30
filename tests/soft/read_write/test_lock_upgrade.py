from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Event, Process
from typing import Final

import pytest

from filelock import Timeout
from tests.capability_marks import SKIP_ON_UNRELIABLE_PROCESS_SYNC
from tests.process_helpers import cleanup_processes

from .lock_helpers import PROCESS_DEADLINE, make_lock, read_state, wait_until, worker, writer_gets_in

pytestmark: Final[list[pytest.MarkDecorator]] = [
    pytest.mark.requires_hard_links,
    pytest.mark.usefixtures("clear_singletons"),
]


def test_nonblocking_upgrade_fails_then_succeeds_without_losing_the_read(lock_file: str) -> None:
    first = make_lock(lock_file)
    second = make_lock(lock_file)
    first.acquire_read(timeout=2)
    read_generation = first.generation
    second.acquire_read(timeout=2)

    assert first.try_upgrade_to_write(blocking=False) is False
    # The failed attempt keeps the original read window and the version it was reading.
    assert first._hold is not None and first._hold.mode == "read"
    assert first.generation == read_generation
    assert read_state(lock_file).writer is None
    assert not writer_gets_in(lock_file)

    second.release()

    assert first.try_upgrade_to_write(blocking=False) is True
    assert first._hold.mode == "write"
    assert read_state(lock_file).writer is not None
    # The write is fenced against the version the reader had been auditing.
    assert first.generation > read_generation

    first.release()
    assert writer_gets_in(lock_file)
    first.close()
    second.close()


def test_blocking_upgrade_retries_until_the_other_reader_leaves(lock_file: str) -> None:
    first = make_lock(lock_file)
    first.acquire_read(timeout=2)
    entered = threading.Event()

    def hold_then_release() -> None:
        other = make_lock(lock_file)
        try:
            other.acquire_read(timeout=2)
            entered.set()
            time.sleep(0.2)
            other.release()
        finally:
            other.close()

    thread = threading.Thread(target=hold_then_release)
    thread.start()
    assert entered.wait(PROCESS_DEADLINE)
    try:
        assert first.try_upgrade_to_write(timeout=PROCESS_DEADLINE, blocking=True) is True
    finally:
        thread.join()
    assert first._hold.mode == "write"
    first.release(force=True)
    first.close()


def test_blocking_upgrade_timeout_returns_false_and_keeps_the_read(lock_file: str) -> None:
    first = make_lock(lock_file)
    second = make_lock(lock_file)
    first.acquire_read(timeout=2)
    read_generation = first.generation
    second.acquire_read(timeout=2)

    started = time.perf_counter()
    assert first.try_upgrade_to_write(timeout=0.2, blocking=True) is False
    assert time.perf_counter() - started >= 0.15

    assert first._hold.mode == "read"
    assert first.generation == read_generation
    assert not writer_gets_in(lock_file)

    second.release()
    first.release(force=True)
    first.close()
    second.close()


def test_upgraded_write_reenters_and_releases_through_the_normal_write_path(lock_file: str) -> None:
    lock = make_lock(lock_file)
    lock.acquire_read(timeout=2)
    assert lock.try_upgrade_to_write(blocking=False) is True

    # A reentrant write after the upgrade uses the unchanged acquire_write call style.
    lock.acquire_write(timeout=2)
    assert lock._hold.level == 2 and lock._hold.mode == "write"
    assert not writer_gets_in(lock_file)

    lock.release()
    assert lock._hold is not None and lock._hold.mode == "write"
    assert not writer_gets_in(lock_file)
    lock.release()
    assert lock._hold is None
    assert writer_gets_in(lock_file)
    lock.close()


def test_nested_read_upgrade_unwinds_one_level_per_release(lock_file: str) -> None:
    lock = make_lock(lock_file)
    lock.acquire_read(timeout=2)
    lock.acquire_read(timeout=2)
    assert lock._hold.level == 2

    assert lock.try_upgrade_to_write(blocking=False) is True
    assert lock._hold.mode == "write"
    assert lock._hold.level == 2
    assert lock._hold.read_depths == {}
    assert not writer_gets_in(lock_file)

    lock.release()
    assert lock._hold is not None and lock._hold.mode == "write" and lock._hold.level == 1
    assert not writer_gets_in(lock_file)

    lock.release()
    assert lock._hold is None
    assert writer_gets_in(lock_file)
    lock.close()


def test_upgrade_refuses_while_another_thread_borrows_a_read_window(lock_file: str) -> None:
    lock = make_lock(lock_file)
    lock.acquire_read(timeout=2)
    entered = threading.Event()
    release_other = threading.Event()
    errors: list[BaseException] = []

    def other_thread() -> None:
        try:
            lock.acquire_read(timeout=2)
            entered.set()
            release_other.wait(PROCESS_DEADLINE)
            lock.release()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=other_thread)
    thread.start()
    assert entered.wait(PROCESS_DEADLINE)

    with pytest.raises(RuntimeError, match="another thread still holds a read level"):
        lock.try_upgrade_to_write(blocking=False)

    # The other borrowed window still stands and keeps writers out.
    assert lock._hold.mode == "read"
    assert not writer_gets_in(lock_file)

    release_other.set()
    thread.join(PROCESS_DEADLINE)
    assert not errors
    assert lock.try_upgrade_to_write(blocking=False) is True
    lock.release(force=True)
    lock.close()


def test_upgrade_without_a_hold_raises(lock_file: str) -> None:
    lock = make_lock(lock_file)
    with pytest.raises(RuntimeError, match="not held for reading"):
        lock.try_upgrade_to_write(blocking=False)
    lock.close()


def test_upgrade_from_a_write_hold_raises(lock_file: str) -> None:
    lock = make_lock(lock_file)
    lock.acquire_write(timeout=2)
    with pytest.raises(RuntimeError, match="only a held read lock"):
        lock.try_upgrade_to_write(blocking=False)
    lock.release(force=True)
    lock.close()


def test_upgrade_from_a_foreign_thread_raises(lock_file: str) -> None:
    lock = make_lock(lock_file)
    lock.acquire_read(timeout=2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lock.try_upgrade_to_write, blocking=False)
        with pytest.raises(RuntimeError, match="which does not hold it"):
            future.result(PROCESS_DEADLINE)
    assert lock._hold.mode == "read"
    lock.release(force=True)
    lock.close()


def test_upgrade_raises_on_invalid_arguments(lock_file: str) -> None:
    lock = make_lock(lock_file)
    lock.acquire_read(timeout=2)
    with pytest.raises(TypeError, match="blocking must be a bool"):
        lock.try_upgrade_to_write(blocking="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="negative"):
        lock.try_upgrade_to_write(timeout=-2, blocking=True)
    lock.release(force=True)
    lock.close()


@SKIP_ON_UNRELIABLE_PROCESS_SYNC
@pytest.mark.timeout(PROCESS_DEADLINE * 5)
def test_upgrade_coordinates_with_a_reader_in_another_process(lock_file: str) -> None:
    first = make_lock(lock_file)
    first.acquire_read(timeout=PROCESS_DEADLINE)
    read_generation = first.generation

    acquired, release = Event(), Event()
    peer = Process(target=worker, args=(lock_file, "read", acquired, release))
    with cleanup_processes([peer]):
        peer.start()
        assert acquired.wait(PROCESS_DEADLINE)
        wait_until(lambda: len(read_state(lock_file).readers) == 2)

        assert first.try_upgrade_to_write(blocking=False) is False
        assert first.generation == read_generation
        assert first._hold.mode == "read"

        release.set()
        peer.join(PROCESS_DEADLINE)
        assert peer.exitcode == 0

        wait_until(lambda: len(read_state(lock_file).readers) == 1)
        assert first.try_upgrade_to_write(timeout=PROCESS_DEADLINE, blocking=True) is True
        assert read_state(lock_file).writer is not None
        assert first.generation > read_generation
        first.release()

    first.close()


def test_acquire_write_still_blocks_behind_an_upgraded_writer(lock_file: str) -> None:
    writer = make_lock(lock_file)
    writer.acquire_read(timeout=2)
    assert writer.try_upgrade_to_write(blocking=False) is True

    contender = make_lock(lock_file)
    with pytest.raises(Timeout):
        contender.acquire_write(blocking=False)

    writer.release()
    contender.acquire_write(timeout=2)
    contender.release()
    contender.close()
    writer.close()
