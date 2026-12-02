"""
Execution-window semantics verified against a local, in-memory Redis double and a fully
controllable clock, so no running Redis (or Docker) is required.

The double implements only the surface the Worker uses to read jobs and write results.
"""

import asyncio
from collections import defaultdict
from datetime import timedelta
from typing import Any, Optional

import pytest

from arq.connections import ArqRedis
from arq.constants import (
    default_queue_name,
    expires_extra_ms,
    in_progress_key_prefix,
    job_key_prefix,
    result_key_prefix,
)
from arq.jobs import deserialize_job_raw, deserialize_result, serialize_job
from arq.utils import ms_to_datetime
from arq.worker import JobWindowExceeded, Retry, Worker, func


class FakeClock:
    """Stand-in for arq.utils.timestamp_ms with a hand-controlled millisecond clock."""

    def __init__(self, start_ms: int):
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, ms: int) -> None:
        self.now_ms += ms


class FakePipeline:
    """
    Mirrors redis-py: while WATCHing (before MULTI) commands run immediately and are awaited;
    after MULTI, commands append to a stack and are applied together on execute().
    """

    def __init__(self, redis: 'FakeRedis', transaction: bool):
        self.redis = redis
        self.transaction = transaction
        self.watching = False
        self.explicit_transaction = False
        self.stack: list[Any] = []

    async def __aenter__(self) -> 'FakePipeline':
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def _immediate(self) -> bool:
        return self.watching and not self.explicit_transaction

    def _dispatch(self, apply: Any) -> Any:
        if self._immediate():

            async def immediate() -> Any:
                return apply()

            return immediate()
        self.stack.append(apply)
        return self

    async def watch(self, *keys: str) -> bool:
        self.watching = True
        return True

    def multi(self) -> None:
        self.explicit_transaction = True

    async def reset(self) -> None:
        self.watching = False
        self.explicit_transaction = False
        self.stack = []

    async def execute(self) -> list[Any]:
        results = [apply() for apply in self.stack]
        self.stack = []
        self.watching = False
        self.explicit_transaction = False
        return results

    def exists(self, *keys: str) -> Any:
        return self._dispatch(lambda: sum(1 for key in keys if key in self.redis.strings))

    def get(self, key: str) -> Any:
        return self._dispatch(lambda: self.redis.strings.get(key))

    def set(self, key: str, value: bytes, px: Optional[int] = None, nx: bool = False) -> Any:
        def apply() -> Optional[bytes]:
            if nx and key in self.redis.strings:
                return None
            self.redis.strings[key] = value
            return b'OK'

        return self._dispatch(apply)

    def setex(self, key: str, seconds: int, value: bytes) -> Any:
        return self._psetex(key, seconds * 1000, value)

    def psetex(self, key: str, milliseconds: int, value: bytes) -> Any:
        return self._psetex(key, milliseconds, value)

    def _psetex(self, key: str, milliseconds: int, value: bytes) -> Any:
        return self._dispatch(lambda: self.redis.strings.__setitem__(key, value) or b'OK')

    def incr(self, key: str) -> Any:
        def apply() -> int:
            value = int(self.redis.strings.get(key, b'0')) + 1
            self.redis.strings[key] = str(value).encode()
            return value

        return self._dispatch(apply)

    def expire(self, key: str, seconds: int) -> Any:
        return self._dispatch(lambda: 1 if key in self.redis.strings else 0)

    def pexpire(self, key: str, milliseconds: int) -> Any:
        return self._dispatch(lambda: 1 if key in self.redis.strings else 0)

    def delete(self, *keys: str) -> Any:
        def apply() -> int:
            return sum(1 for key in keys if self.redis.strings.pop(key, None) is not None)

        return self._dispatch(apply)

    def zadd(self, name: str, mapping: dict[str, float]) -> Any:
        def apply() -> int:
            added = 0
            for member, score in mapping.items():
                if member not in self.redis.zsets[name]:
                    added += 1
                self.redis.zsets[name][member] = float(score)
            return added

        return self._dispatch(apply)

    def zscore(self, name: str, member: str) -> Any:
        return self._dispatch(lambda: self.redis.zsets.get(name, {}).get(member))

    def zincrby(self, name: str, amount: float, member: str) -> Any:
        def apply() -> float:
            zset = self.redis.zsets[name]
            zset[member] = zset.get(member, 0.0) + amount
            return zset[member]

        return self._dispatch(apply)

    def zrem(self, name: str, *members: str) -> Any:
        def apply() -> int:
            zset = self.redis.zsets.get(name, {})
            removed = 0
            for member in members:
                if member in zset:
                    del zset[member]
                    removed += 1
            return removed

        return self._dispatch(apply)


class FakeRedis(ArqRedis):
    """ArqRedis subclass whose storage is an in-process dict instead of a real Redis."""

    def __init__(self) -> None:
        self.job_serializer = None
        self.job_deserializer = None
        self.default_queue_name = default_queue_name
        self.expires_extra_ms = expires_extra_ms
        self.strings: dict[str, bytes] = {}
        self.zsets: dict[str, dict[str, float]] = defaultdict(dict)

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self, transaction)

    async def get(self, key: str) -> Optional[bytes]:
        return self.strings.get(key)

    async def set(self, key: str, value: bytes, px: Optional[int] = None, nx: bool = False) -> Optional[bytes]:
        if nx and key in self.strings:
            return None
        self.strings[key] = value
        return b'OK'

    async def delete(self, *keys: str) -> int:
        count = 0
        for key in keys:
            if self.strings.pop(key, None) is not None:
                count += 1
        return count

    async def incr(self, key: str) -> int:
        value = int(self.strings.get(key, b'0')) + 1
        self.strings[key] = str(value).encode()
        return value

    async def zadd(self, name: str, mapping: dict[str, float]) -> int:
        added = 0
        for member, score in mapping.items():
            if member not in self.zsets[name]:
                added += 1
            self.zsets[name][member] = float(score)
        return added

    async def zscore(self, name: str, member: str) -> Optional[float]:
        return self.zsets.get(name, {}).get(member)

    async def flushall(self) -> None:
        self.strings.clear()
        self.zsets.clear()

    async def close(self, close_connection_pool: Optional[bool] = None) -> None:
        return None

    async def info(self, section: Optional[str] = None) -> dict[str, str]:
        return {'redis_version': 'fake'}

    async def dbsize(self) -> int:
        return len(self.strings)

    async def zcard(self, name: str) -> int:
        return len(self.zsets.get(name, {}))

    async def zrangebyscore(
        self,
        name: str,
        min: float,
        max: float,
        start: int = 0,
        num: Optional[int] = None,
    ) -> list[bytes]:
        members = [
            member.encode()
            for member, score in sorted(self.zsets.get(name, {}).items(), key=lambda item: item[1])
            if min <= score <= max
        ]
        return members[start : start + num] if num is not None else members[start:]

    async def keys(self, pattern: str) -> list[bytes]:
        prefix = pattern.rstrip('*')
        return [key.encode() for key in self.strings if key.startswith(prefix)]


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    base_ms = 1_900_000_000_000
    fake = FakeClock(base_ms)
    monkeypatch.setattr('arq.worker.timestamp_ms', fake)
    monkeypatch.setattr('arq.connections.timestamp_ms', fake)
    return fake


@pytest.fixture
async def fake_redis(clock) -> FakeRedis:
    redis = FakeRedis()
    await redis.flushall()
    return redis


async def _drain(worker: Worker) -> None:
    await asyncio.gather(*list(worker.tasks.values()))


async def _result(redis: FakeRedis, job_id: str):
    raw = redis.strings[result_key_prefix + job_id]
    return deserialize_result(raw)


async def test_window_stored_in_payload_and_legacy_job_has_none(fake_redis, clock):
    window_end = ms_to_datetime(clock.now_ms + 128)
    await fake_redis.enqueue_job('fetch', _job_id='windowed', _window_until=window_end)
    await fake_redis.enqueue_job('fetch', _job_id='legacy')

    _, _, _, _, _, windowed_end = deserialize_job_raw(fake_redis.strings[job_key_prefix + 'windowed'])
    assert windowed_end == clock.now_ms + 128

    _, _, _, _, _, legacy_end = deserialize_job_raw(fake_redis.strings[job_key_prefix + 'legacy'])
    assert legacy_end is None


async def test_retry_landing_after_window_terminates_with_receipt(fake_redis, clock, worker_factory):
    fetch_calls = 0

    async def fetch(ctx):
        nonlocal fetch_calls
        fetch_calls += 1
        raise Retry(defer=0.010)

    worker = worker_factory(fake_redis, fetch)
    window_end = ms_to_datetime(clock.now_ms + 128)
    job = await fake_redis.enqueue_job('fetch', _job_id='pickup-1', _window_until=window_end)
    original_score = await fake_redis.zscore(default_queue_name, 'pickup-1')
    assert original_score == clock.now_ms

    clock.advance(120)
    await worker.start_jobs([b'pickup-1'])
    await _drain(worker)

    assert fetch_calls == 1
    assert (worker.jobs_complete, worker.jobs_retried, worker.jobs_failed) == (0, 0, 1)
    # the job is not left in the queue at score + backoff
    assert await fake_redis.zscore(default_queue_name, 'pickup-1') is None

    info = await job.result_info()
    assert info is not None
    assert info.success is False
    assert isinstance(info.result, JobWindowExceeded)
    assert info.job_try == 1
    assert info.job_id == 'pickup-1'
    # job bookkeeping keys are cleaned up
    assert job_key_prefix + 'pickup-1' not in fake_redis.strings
    assert 'arq:retry:pickup-1' not in fake_redis.strings
    assert in_progress_key_prefix + 'pickup-1' not in fake_redis.strings


async def test_retry_inside_window_keeps_job_runnable_at_real_backoff_score(fake_redis, clock, worker_factory):
    attempts = 0

    async def fetch(ctx):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise Retry(defer=0.007)
        return 'delivered'

    worker = worker_factory(fake_redis, fetch)
    window_end = ms_to_datetime(clock.now_ms + 128)
    job = await fake_redis.enqueue_job('fetch', _job_id='pickup-2', _window_until=window_end)
    enqueue_score = await fake_redis.zscore(default_queue_name, 'pickup-2')

    clock.advance(120)
    await worker.start_jobs([b'pickup-2'])
    await _drain(worker)

    assert attempts == 1
    assert worker.jobs_retried == 1
    assert worker.jobs_failed == 0
    # the backoff restarts from the late finish time (120 + 7), keeping the job runnable at 127
    assert await fake_redis.zscore(default_queue_name, 'pickup-2') == enqueue_score + 120 + 7
    assert result_key_prefix + 'pickup-2' not in fake_redis.strings

    clock.advance(7)
    await worker.start_jobs([b'pickup-2'])
    await _drain(worker)

    assert attempts == 2
    assert worker.jobs_complete == 1
    assert await job.result(poll_delay=0) == 'delivered'


async def test_worker_picking_after_window_rejects_without_calling_function(
    fake_redis, clock, worker_factory
):
    fetch_calls = 0

    async def fetch(ctx):
        nonlocal fetch_calls
        fetch_calls += 1
        return 'delivered'

    slow_worker = worker_factory(fake_redis, fetch)
    window_end = ms_to_datetime(clock.now_ms + 128)
    job = await fake_redis.enqueue_job('fetch', _job_id='pickup-3', _window_until=window_end)

    clock.advance(129)
    await slow_worker.start_jobs([b'pickup-3'])
    await _drain(slow_worker)

    assert fetch_calls == 0
    assert slow_worker.jobs_failed == 1
    assert slow_worker.jobs_retried == 0
    assert await fake_redis.zscore(default_queue_name, 'pickup-3') is None
    info = await job.result_info()
    assert isinstance(info.result, JobWindowExceeded)
    assert info.job_try == 1


async def test_pick_exactly_at_window_end_is_rejected(fake_redis, clock, worker_factory):
    fetch_calls = 0

    async def fetch(ctx):
        nonlocal fetch_calls
        fetch_calls += 1

    worker = worker_factory(fake_redis, fetch)
    await fake_redis.enqueue_job('fetch', _job_id='edge-pick', _window_until=ms_to_datetime(clock.now_ms + 128))

    clock.advance(128)  # the window end is exclusive
    await worker.start_jobs([b'edge-pick'])
    await _drain(worker)

    assert fetch_calls == 0
    assert worker.jobs_failed == 1


async def test_retry_landing_exactly_at_window_end_terminates_one_ms_inside_runs(
    fake_redis, clock, worker_factory
):
    attempts = 0

    async def fetch_terminates(ctx):
        nonlocal attempts
        attempts += 1
        raise Retry(defer=0.008)  # picked at 120 -> next runnable at 128 == window end

    terminating = worker_factory(fake_redis, fetch_terminates)
    await fake_redis.enqueue_job(
        'fetch_terminates', _job_id='edge-retry-out', _window_until=ms_to_datetime(clock.now_ms + 128)
    )
    clock.advance(120)
    await terminating.start_jobs([b'edge-retry-out'])
    await _drain(terminating)

    assert attempts == 1
    assert terminating.jobs_failed == 1
    assert terminating.jobs_retried == 0
    assert await fake_redis.zscore(default_queue_name, 'edge-retry-out') is None
    assert isinstance((await _result(fake_redis, 'edge-retry-out')).result, JobWindowExceeded)

    async def fetch_survives(ctx):
        nonlocal attempts
        attempts += 1
        raise Retry(defer=0.007)  # picked at 120 -> next runnable at 127, still inside the window

    surviving = worker_factory(fake_redis, fetch_survives)
    await fake_redis.enqueue_job(
        'fetch_survives', _job_id='edge-retry-in', _window_until=ms_to_datetime(clock.now_ms + 128)
    )
    await surviving.start_jobs([b'edge-retry-in'])
    await _drain(surviving)

    assert surviving.jobs_retried == 1
    assert surviving.jobs_failed == 0
    assert await fake_redis.zscore(default_queue_name, 'edge-retry-in') == clock.now_ms + 7


async def test_legacy_job_without_window_keeps_original_retry_policy(fake_redis, clock, worker_factory):
    attempts = 0

    async def fetch(ctx):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise Retry(defer=0.010)
        return 'delivered'

    worker = worker_factory(fake_redis, fetch)
    job = await fake_redis.enqueue_job('fetch', _job_id='legacy-job')
    original_score = await fake_redis.zscore(default_queue_name, 'legacy-job')

    clock.advance(120)
    await worker.start_jobs([b'legacy-job'])
    await _drain(worker)

    assert worker.jobs_retried == 1
    assert worker.jobs_failed == 0
    # legacy jobs keep the original retry policy regardless of how late the finish happens
    assert await fake_redis.zscore(default_queue_name, 'legacy-job') == original_score + 120 + 10
    assert result_key_prefix + 'legacy-job' not in fake_redis.strings

    clock.advance(10)
    await worker.start_jobs([b'legacy-job'])
    await _drain(worker)
    assert attempts == 2
    assert await job.result(poll_delay=0) == 'delivered'


async def test_duplicate_readback_keeps_receipt_of_original_id_and_attempt(
    fake_redis, clock, worker_factory
):
    fetch_calls = 0

    async def fetch(ctx):
        nonlocal fetch_calls
        fetch_calls += 1
        raise Retry(defer=0.010)

    worker = worker_factory(fake_redis, fetch)
    window_end_ms = clock.now_ms + 128
    window_end = ms_to_datetime(window_end_ms)
    await fake_redis.enqueue_job('fetch', _job_id='dup', _window_until=window_end)

    clock.advance(120)
    await worker.start_jobs([b'dup'])
    await _drain(worker)

    first_receipt = await _result(fake_redis, 'dup')
    assert first_receipt.job_try == 1
    assert isinstance(first_receipt.result, JobWindowExceeded)

    # another real pickup request with the same id is refused while a result already exists
    assert await fake_redis.enqueue_job('fetch', _job_id='dup', _window_until=window_end) is None

    # the terminated job is read back a second time carrying the original, now-closed window
    redelivered = serialize_job('fetch', (), {}, None, clock.now_ms, window_end_ms=window_end_ms)
    fake_redis.strings[job_key_prefix + 'dup'] = redelivered
    await fake_redis.zadd(default_queue_name, {'dup': float(clock.now_ms)})

    clock.advance(9)  # another worker really gets to it at 129, past the 128 window
    await worker.start_jobs([b'dup'])
    await _drain(worker)

    assert fetch_calls == 1
    second_receipt = await _result(fake_redis, 'dup')
    # the original receipt (id + attempt) survives the duplicate read-back
    assert second_receipt.job_try == first_receipt.job_try == 1
    assert isinstance(second_receipt.result, JobWindowExceeded)
    assert second_receipt.enqueue_time == first_receipt.enqueue_time
    assert await fake_redis.zscore(default_queue_name, 'dup') is None


async def test_window_and_result_retention_are_independent(fake_redis, clock, worker_factory):
    async def fetch(ctx):
        raise Retry(defer=0.010)

    worker = worker_factory(fake_redis, fetch, keep_result=3600)
    window_end = ms_to_datetime(clock.now_ms + 128)
    await fake_redis.enqueue_job('fetch', _job_id='retention', _window_until=window_end, _expires=timedelta(hours=2))

    clock.advance(120)
    await worker.start_jobs([b'retention'])
    await _drain(worker)

    receipt = await _result(fake_redis, 'retention')
    assert isinstance(receipt.result, JobWindowExceeded)
    # the receipt follows the normal keep_result policy, unrelated to the execution window
    assert receipt.queue_name == default_queue_name


@pytest.fixture
async def worker_factory():
    created: list[Worker] = []

    def create(redis: FakeRedis, coroutine, **kwargs):
        worker = Worker(
            functions=[func(coroutine, name=coroutine.__name__)],
            redis_pool=redis,
            burst=True,
            poll_delay=0,
            handle_signals=False,
            **kwargs,
        )
        created.append(worker)
        return worker

    yield create

    for worker in created:
        await worker.close()
