"""Regression tests for the GSB1109-PERSONAL-62331 PriorityQueue fixes.

Covers:
* transactional insertion when a rich comparison raises mid-sift;
* capacity / unfinished-task accounting after a failed insert;
* atomic in-place replacement that preserves occupancy and obligations;
* waiter wake-up semantics around replacement, cancellation and shutdown;
* repeated sync/async interleaving at scale and the 8 MiB failure overhead.
"""

import asyncio
import random
import threading
import tracemalloc

import pytest

import janus


class FailingComparator:
    """Item whose ``__lt__`` raises after ``fail_on`` comparisons.

    With a very small priority the item bubbles to the top of the heap, so
    the configured number of successful swaps happens before the raise.
    """

    def __init__(self, fail_on: int = 2):
        self.priority = -(10**18)
        self.fail_on = fail_on
        self.calls = 0

    @staticmethod
    def _priority(other):
        if isinstance(other, tuple):
            return other[0]
        return getattr(other, "priority", other)

    def __lt__(self, other):
        self.calls += 1
        if self.calls >= self.fail_on:
            raise RuntimeError("comparison failed mid-insertion")
        return self.priority < self._priority(other)

    def __repr__(self):
        return "FailingComparator"


def heap_is_valid(heap) -> bool:
    for index in range(len(heap)):
        left = index * 2 + 1
        right = left + 1
        if left < len(heap) and heap[left] < heap[index]:
            return False
        if right < len(heap) and heap[right] < heap[index]:
            return False
    return True


async def wait_for_waiters(parent, sync_count, async_count, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if (
            parent._sync_not_full_waiting == sync_count
            and parent._async_not_full_waiting == async_count
        ):
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(
                f"waiter counts never reached "
                f"sync={parent._sync_not_full_waiting}/{sync_count} "
                f"async={parent._async_not_full_waiting}/{async_count}"
            )
        await asyncio.sleep(0.005)


class TestComparatorRollback:
    @pytest.mark.asyncio
    async def test_failed_insert_rolls_back_heap_sync_side(self):
        q = janus.PriorityQueue()
        for value in range(1, 20):
            q.sync_q.put_nowait((value, value))
        before = list(q._heap_queue)

        with pytest.raises(RuntimeError, match="mid-insertion"):
            q.sync_q.put_nowait(FailingComparator(fail_on=2))

        assert q._heap_queue == before
        assert heap_is_valid(q._heap_queue)
        assert q.sync_q.qsize() == 19
        assert q.sync_q.unfinished_tasks == 19

        ordered = [q.sync_q.get_nowait()[0] for _ in range(19)]
        assert ordered == list(range(1, 20))
        for _ in range(19):
            q.sync_q.task_done()
        assert q.sync_q.unfinished_tasks == 0
        q.close()
        await q.wait_closed()

    @pytest.mark.asyncio
    async def test_failed_insert_rolls_back_heap_async_side(self):
        q = janus.PriorityQueue()
        for value in [5, 1, 4, 2, 3]:
            await q.async_q.put((value, value))
        before = list(q._heap_queue)

        with pytest.raises(RuntimeError, match="mid-insertion"):
            await q.async_q.put(FailingComparator(fail_on=2))

        assert q._heap_queue == before
        assert heap_is_valid(q._heap_queue)
        assert q.async_q.qsize() == 5
        assert q.async_q.unfinished_tasks == 5

        items = []
        while True:
            try:
                items.append(q.async_q.get_nowait()[0])
            except janus.AsyncQueueEmpty:
                break
        assert items == [1, 2, 3, 4, 5]
        for _ in range(5):
            q.async_q.task_done()
        await q.aclose()

    @pytest.mark.asyncio
    async def test_failed_insert_does_not_consume_capacity(self):
        q = janus.PriorityQueue(maxsize=3)
        q.sync_q.put_nowait((1, 1))
        q.sync_q.put_nowait((2, 2))

        with pytest.raises(RuntimeError):
            q.sync_q.put_nowait(FailingComparator(fail_on=1))

        assert q.sync_q.qsize() == 2
        assert not q.sync_q.full()
        # A real producer acquires the freed slot immediately.
        q.sync_q.put((3, 3), block=True, timeout=2)
        assert q.sync_q.full()
        with pytest.raises(janus.SyncQueueFull):
            q.sync_q.put_nowait((4, 4))

        assert [q.sync_q.get_nowait()[0] for _ in range(3)] == [1, 2, 3]
        q.close()
        await q.wait_closed()


class TestAtomicReplace:
    @pytest.mark.asyncio
    async def test_replace_priority_reorders_and_transfers_obligation(self):
        q = janus.PriorityQueue(maxsize=4)
        orders = [(1, "a"), (2, "b"), (3, "c"), (4, "d")]
        for order in orders:
            q.sync_q.put_nowait(order)

        q.sync_q.replace((2, "b"), (0, "new"))

        assert q.sync_q.qsize() == 4
        assert q.sync_q.unfinished_tasks == 4
        assert heap_is_valid(q._heap_queue)

        got = [q.sync_q.get_nowait() for _ in range(4)]
        assert got == [(0, "new"), (1, "a"), (3, "c"), (4, "d")]
        for _ in range(4):
            q.sync_q.task_done()
        assert q.sync_q.unfinished_tasks == 0
        q.close()
        await q.wait_closed()

    @pytest.mark.asyncio
    async def test_async_replace_and_aliases(self):
        q = janus.PriorityQueue()
        await q.async_q.put((2, "old"))
        await q.async_q.put((1, "keep"))

        await q.async_q.replace((2, "old"), (0, "new"))
        assert q.async_q.qsize() == 2
        assert q.async_q.get_nowait() == (0, "new")
        q.async_q.task_done()

        q.async_q.replace_nowait((1, "keep"), (-1, "kept"))
        assert q.async_q.get_nowait() == (-1, "kept")
        q.async_q.task_done()

        q.sync_q.put_nowait(("x", 1))
        q.sync_q.replace_item(("x", 1), ("y", 2))
        assert q.sync_q.get_nowait() == ("y", 2)
        q.sync_q.task_done()

        q.sync_q.put_nowait(("z", 3))
        q.sync_q.swap(("z", 3), ("w", 4))
        assert q.sync_q.get_nowait() == ("w", 4)
        q.sync_q.task_done()

        await q.aclose()

    @pytest.mark.asyncio
    async def test_replace_missing_and_closed_are_normal_errors(self):
        q = janus.Queue()
        q.sync_q.put_nowait(1)
        with pytest.raises(ValueError):
            q.sync_q.replace(2, 3)
        assert q.sync_q.qsize() == 1

        q.close()
        with pytest.raises(janus.SyncQueueShutDown):
            q.sync_q.replace(1, 2)
        with pytest.raises(janus.AsyncQueueShutDown):
            await q.async_q.replace(1, 2)
        with pytest.raises(janus.AsyncQueueShutDown):
            q.async_q.replace_nowait(1, 2)
        await q.wait_closed()

    @pytest.mark.asyncio
    async def test_replace_does_not_wake_slot_or_join_waiters(self):
        q = janus.PriorityQueue(maxsize=2)
        q.sync_q.put_nowait((1, "old1"))
        q.sync_q.put_nowait((2, "old2"))

        sync_put_done = threading.Event()
        sync_put_error = []

        def sync_putter():
            try:
                q.sync_q.put((9, "sync-new"), timeout=5)
                sync_put_done.set()
            except BaseException as exc:  # noqa: BLE001
                sync_put_error.append(exc)

        thread = threading.Thread(target=sync_putter)
        thread.start()

        async_put_done = asyncio.Event()
        async_put_error = []

        async def async_putter():
            try:
                await q.async_q.put((8, "async-new"))
                async_put_done.set()
            except BaseException as exc:  # noqa: BLE001
                async_put_error.append(exc)

        put_task = asyncio.create_task(async_putter())

        sync_join_done = threading.Event()

        def sync_joiner():
            q.sync_q.join()
            sync_join_done.set()

        join_thread = threading.Thread(target=sync_joiner)
        join_thread.start()
        async_join_task = asyncio.create_task(q.async_q.join())

        await wait_for_waiters(q, sync_count=1, async_count=1)
        for _ in range(100):
            if q._sync_tasks_done_waiting == 1 and q._async_tasks_done_waiting == 1:
                break
            await asyncio.sleep(0.005)
        assert q._sync_tasks_done_waiting == 1
        assert q._async_tasks_done_waiting == 1

        await asyncio.sleep(0.05)
        assert not sync_put_done.is_set()
        assert not async_put_done.is_set()
        assert not sync_join_done.is_set()
        assert not async_join_task.done()

        # The exchange commits with occupancy and obligations unchanged.
        await q.async_q.replace((2, "old2"), (0, "replaced"))
        assert q.sync_q.qsize() == 2
        assert q.sync_q.unfinished_tasks == 2

        # Give any spurious wakeup a chance to surface.  Replace sends no
        # capacity/completion notification, so every real waiter stays put.
        await asyncio.sleep(0.3)
        assert not sync_put_done.is_set()
        assert not async_put_done.is_set()
        assert not sync_join_done.is_set()
        assert not async_join_task.done()
        assert q._sync_not_full_waiting == 1
        assert q._async_not_full_waiting == 1

        # A genuine removal frees one slot; one putter wins it.
        first = q.sync_q.get_nowait()
        assert first == (0, "replaced")
        q.sync_q.task_done()
        await asyncio.sleep(0.3)
        assert sync_put_done.is_set() or async_put_done.is_set()

        second_item = q.async_q.get_nowait()
        assert second_item == (1, "old1")
        q.async_q.task_done()
        await asyncio.sleep(0.3)
        assert sync_put_done.is_set() and async_put_done.is_set()
        thread.join(5)
        assert not thread.is_alive()
        await put_task
        assert not sync_put_error and not async_put_error

        while True:
            try:
                q.sync_q.get_nowait()
            except janus.SyncQueueEmpty:
                break
            q.sync_q.task_done()

        q.sync_q.join()
        await q.async_q.join()
        for _ in range(200):
            if sync_join_done.is_set() and async_join_task.done():
                break
            await asyncio.sleep(0.01)
        assert sync_join_done.is_set()
        assert async_join_task.done()
        join_thread.join(5)
        assert not join_thread.is_alive()
        await q.aclose()


class TestInterleavedStress:
    @pytest.mark.asyncio
    async def test_repeated_two_side_interleaving_with_failure_and_cancel(self):
        rng = random.Random(62331)  # noqa: S311 - deterministic test data
        for round_id in range(4):
            await self._run_stress_round(round_id, rng)

    async def _run_stress_round(self, round_id: int, rng: random.Random) -> None:
        wave_items = 3000
        preload_items = 1000
        q = janus.PriorityQueue(maxsize=5000)
        loop = asyncio.get_running_loop()
        consumed = []
        consumed_lock = threading.Lock()
        errors = []
        expected = []

        # Pre-populate a deep heap so the injected comparator is always
        # exercised (an empty/single-entry heap needs no comparison).
        for index in range(preload_items):
            payload = (round_id, 10_000 + index)
            q.sync_q.put_nowait((rng.randrange(0, 9000), payload))
            expected.append(payload)

        # Both faces see a comparison failure against the deep heap before
        # the interleaved swarm starts; the queue must stay usable.
        with pytest.raises(RuntimeError, match="mid-insertion"):
            await q.async_q.put(FailingComparator(fail_on=1))
        with pytest.raises(RuntimeError, match="mid-insertion"):
            q.sync_q.put_nowait(FailingComparator(fail_on=1))

        def producer(start: int, count: int) -> None:
            try:
                for index in range(start, start + count):
                    priority = index if index % 2 == 0 else wave_items - index
                    q.sync_q.put((priority, (round_id, index)))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        half = wave_items // 2
        producer_futures = [
            loop.run_in_executor(None, producer, 0, half),
            loop.run_in_executor(None, producer, half, wave_items - half),
        ]
        expected.extend((round_id, index) for index in range(wave_items))

        async def consumer() -> None:
            while True:
                item = await q.async_q.get()
                with consumed_lock:
                    consumed.append(item[1])
                q.async_q.task_done()

        consumers = [asyncio.create_task(consumer()) for _ in range(4)]

        await asyncio.gather(*producer_futures)
        await asyncio.wait_for(q.async_q.join(), timeout=30)

        for task in consumers:
            task.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)

        assert not errors, errors
        assert q.sync_q.qsize() == 0
        assert q.sync_q.unfinished_tasks == 0
        assert heap_is_valid(q._heap_queue)
        assert len(consumed) == preload_items + wave_items
        assert sorted(consumed) == sorted(expected)
        await q.aclose()

    @pytest.mark.asyncio
    async def test_shutdown_releases_all_waiters(self):
        q_full = janus.PriorityQueue(maxsize=1)
        q_full.sync_q.put_nowait((1, "only"))
        loop = asyncio.get_running_loop()

        sync_put = loop.run_in_executor(
            None, lambda: q_full.sync_q.put((2,), timeout=5)
        )
        sync_join = loop.run_in_executor(None, q_full.sync_q.join)
        await asyncio.sleep(0.1)

        async_put = asyncio.create_task(q_full.async_q.put((2, "a")))
        async_join = asyncio.create_task(q_full.async_q.join())
        await asyncio.sleep(0.1)

        q_full.close()
        with pytest.raises(janus.SyncQueueShutDown):
            await asyncio.wait_for(sync_put, timeout=5)
        await asyncio.wait_for(sync_join, timeout=5)
        with pytest.raises(janus.AsyncQueueShutDown):
            await asyncio.wait_for(async_put, timeout=5)
        await asyncio.wait_for(async_join, timeout=5)
        await q_full.wait_closed()
        assert q_full.closed

        q_empty = janus.PriorityQueue()
        sync_get = loop.run_in_executor(None, lambda: q_empty.sync_q.get(timeout=5))
        async_get = asyncio.create_task(q_empty.async_q.get())
        await asyncio.sleep(0.1)
        q_empty.close()
        with pytest.raises(janus.SyncQueueShutDown):
            await asyncio.wait_for(sync_get, timeout=5)
        with pytest.raises(janus.AsyncQueueShutDown):
            await asyncio.wait_for(async_get, timeout=5)
        await q_empty.wait_closed()
        assert q_empty.closed

    @pytest.mark.asyncio
    async def test_cancelled_waiter_does_not_lose_item(self):
        q = janus.PriorityQueue()
        first = asyncio.create_task(q.async_q.get())
        second = asyncio.create_task(q.async_q.get())
        for _ in range(200):
            if q._async_not_empty_waiting == 2:
                break
            await asyncio.sleep(0.005)
        assert q._async_not_empty_waiting == 2

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert first.done()

        q.sync_q.put_nowait("a")
        q.async_q.put_nowait("b")

        assert await second == "a"
        q.async_q.task_done()
        assert q.async_q.get_nowait() == "b"
        q.async_q.task_done()
        await q.aclose()


class TestMemoryBound:
    @pytest.mark.asyncio
    async def test_hundred_thousand_one_failure_extra_peak_under_8mib(self):
        items = 100_000
        limit = 8 * 1024 * 1024

        tracemalloc.start(25)
        q = janus.PriorityQueue()
        for index in range(items):
            q.sync_q.put_nowait(index)

        before = tracemalloc.take_snapshot()
        with pytest.raises(RuntimeError):
            q.sync_q.put_nowait(FailingComparator(fail_on=2))
        after = tracemalloc.take_snapshot()

        positive = sum(
            stat.size_diff
            for stat in after.compare_to(before, "lineno")
            if stat.size_diff > 0
        )
        largest = max(
            (stat.size_diff for stat in after.compare_to(before, "lineno")),
            default=0,
        )

        assert q.sync_q.qsize() == items
        assert q.sync_q.unfinished_tasks == items
        assert positive < limit, f"failure-window extra allocations: {positive} bytes"
        assert largest < 1 * 1024 * 1024, f"single O(n) block: {largest} bytes"

        assert q.sync_q.get_nowait() == 0
        q.sync_q.task_done()
        q.close()
        await q.wait_closed()
        tracemalloc.stop()
