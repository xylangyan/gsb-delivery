import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
from taskiq_dependencies import Depends

from taskiq import (
    ConnectionLease,
    Context,
    InMemoryBroker,
    TaskiqDepends,
    TaskiqMiddleware,
)
from taskiq.message import TaskiqMessage
from taskiq.receiver import Receiver
from taskiq.result import TaskiqResult


@dataclass
class FakeConnection:
    """Controllable feed connection."""

    source: str
    version: str
    batch: str
    closed: bool = False


class ControlledProvider:
    """Provider with manually released open and close operations."""

    def __init__(self) -> None:
        self.versions: dict[str, str] = {}
        self.opened: list[tuple[str, str, asyncio.Future[FakeConnection]]] = []
        self.closed: list[FakeConnection] = []
        self.open_count = 0

    def get_version(self, source: str) -> str:
        return self.versions[source]

    def switch(self, source: str, version: str) -> None:
        self.versions[source] = version

    def open(self, source: str, version: str) -> "asyncio.Future[FakeConnection]":
        future: asyncio.Future[FakeConnection] = (
            asyncio.get_running_loop().create_future()
        )
        self.open_count += 1
        self.opened.append((source, version, future))
        return future

    async def close(
        self,
        source: str,
        version: str,
        connection: FakeConnection,
    ) -> None:
        connection.closed = True
        self.closed.append(connection)


def build_message(
    task_name: str,
    labels: dict[str, Any],
    task_id: str = "task-id",
) -> TaskiqMessage:
    return TaskiqMessage(
        task_id=task_id,
        task_name=task_name,
        labels=labels,
        args=[],
        kwargs={},
    )


async def dump(broker: InMemoryBroker, message: TaskiqMessage) -> bytes:
    return broker.formatter.dumps(message).message


def make_receiver(broker: InMemoryBroker) -> Receiver:
    return Receiver(broker, run_startup=False)


async def wait_until(predicate: Any, timeout: float = 1.0) -> None:
    """Yield to the event loop until a predicate holds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition was not met in time")
        await asyncio.sleep(0)


async def test_lease_is_shared_and_released_once() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")

    @broker.task
    async def collect(context: Context = TaskiqDepends()) -> str:
        assert context.connection_version == "v1"
        return context.connection.batch

    payload = await dump(
        broker,
        build_message(
            collect.task_name,
            {"shared_connection": "true", "connection_source": "feeds"},
        ),
    )
    receiver = make_receiver(broker)
    callback = asyncio.create_task(receiver.callback(payload))
    await wait_until(lambda: provider.open_count == 1)

    assert provider.open_count == 1
    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await callback

    result = await broker.result_backend.get_result("task-id")
    assert result.return_value == "batch-v1"
    assert provider.closed[0].batch == "batch-v1"


async def test_cancel_does_not_cancel_shared_open() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")
    started = asyncio.Event()

    @broker.task
    async def collect() -> str:
        started.set()
        return "ok"

    labels = {"shared_connection": "true", "source": "feeds"}
    first = make_receiver(broker)
    second = make_receiver(broker)
    first_payload = await dump(broker, build_message(collect.task_name, labels, "A"))
    second_payload = await dump(
        broker,
        build_message(collect.task_name, labels, "B"),
    )
    first_callback = asyncio.create_task(first.callback(first_payload))
    second_callback = asyncio.create_task(second.callback(second_payload))
    await wait_until(lambda: provider.open_count == 1)

    assert provider.open_count == 1
    first_callback.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_callback

    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await second_callback

    assert started.is_set()
    assert len(provider.closed) == 1
    assert provider.closed[0].batch == "batch-v1"
    assert (await broker.result_backend.get_result("B")).return_value == "ok"


async def test_new_version_does_not_wait_for_old_batch() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")

    @broker.task
    async def collect() -> str:
        return "ok"

    labels = {"shared_connection": "true", "connection_source": "feeds"}
    receiver = make_receiver(broker)
    old_payload = await dump(
        broker,
        build_message(collect.task_name, labels, "A"),
    )
    old_callback = asyncio.create_task(receiver.callback(old_payload))
    await wait_until(lambda: provider.open_count == 1)
    assert provider.open_count == 1

    provider.switch("feeds", "v2")
    new_payload = await dump(
        broker,
        build_message(collect.task_name, labels, "C"),
    )
    new_callback = asyncio.create_task(receiver.callback(new_payload))
    await wait_until(lambda: provider.open_count == 2)
    assert provider.open_count == 2

    provider.opened[1][2].set_result(FakeConnection("feeds", "v2", "batch-v2"))
    await new_callback
    assert not provider.opened[0][2].done()

    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await old_callback
    assert [item.batch for item in provider.closed] == ["batch-v2", "batch-v1"]


async def test_same_version_opens_once_for_concurrent_waiters() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")

    @broker.task
    async def collect() -> str:
        return "ok"

    labels = {"shared_connection": "true", "connection_source": "feeds"}
    receiver = make_receiver(broker)
    payloads = [
        await dump(broker, build_message(collect.task_name, labels, str(index)))
        for index in range(3)
    ]
    callbacks = [
        asyncio.create_task(receiver.callback(payload)) for payload in payloads
    ]
    await wait_until(lambda: provider.open_count == 1)
    assert provider.open_count == 1

    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await asyncio.gather(*callbacks)
    assert len(provider.closed) == 1


async def test_open_failure_reaches_all_waiters_and_retry_works() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")
    executions = 0

    @broker.task
    async def collect() -> int:
        nonlocal executions
        executions += 1
        return executions

    labels = {"shared_connection": "true", "connection_source": "feeds"}
    receiver = make_receiver(broker)
    payloads = [
        await dump(broker, build_message(collect.task_name, labels, str(index)))
        for index in range(2)
    ]
    callbacks = [
        asyncio.create_task(receiver.callback(payload)) for payload in payloads
    ]
    await wait_until(lambda: provider.open_count == 1)
    error = RuntimeError("cannot connect")
    provider.opened[0][2].set_exception(error)
    results = await asyncio.gather(*callbacks, return_exceptions=True)
    assert all(result is error for result in results)
    assert executions == 0

    retry_payload = await dump(
        broker,
        build_message(collect.task_name, labels, "retry"),
    )
    retry_callback = asyncio.create_task(receiver.callback(retry_payload))
    await wait_until(lambda: provider.open_count == 2)
    assert provider.open_count == 2
    provider.opened[1][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await retry_callback
    assert (await broker.result_backend.get_result("retry")).return_value == 1


async def test_release_runs_after_post_save_errors() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")
    closed_at_save: list[bool] = []

    class ClosingCheck(TaskiqMiddleware):
        def post_save(
            self,
            message: TaskiqMessage,
            result: TaskiqResult[Any],
        ) -> None:
            closed_at_save.append(bool(provider.closed))
            assert message.connection_batch == "batch-v1"
            raise RuntimeError("post save failed")

    broker.add_middlewares(ClosingCheck())

    @broker.task
    async def collect() -> str:
        return "ok"

    labels = {"shared_connection": "true", "connection_source": "feeds"}
    payload = await dump(broker, build_message(collect.task_name, labels))
    receiver = make_receiver(broker)
    callback = asyncio.create_task(receiver.callback(payload, raise_err=True))
    await wait_until(lambda: provider.open_count == 1)
    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))

    with pytest.raises(RuntimeError, match="post save failed"):
        await callback
    assert closed_at_save == [False]
    assert len(provider.closed) == 1


async def test_dependency_gets_bound_lease() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")
    seen: list[Any] = []

    def feed_batch(lease: ConnectionLease = Depends()) -> Any:
        return lease.batch

    @broker.task
    async def collect(batch: Any = TaskiqDepends(feed_batch)) -> Any:
        seen.append(batch)
        return batch

    labels = {"shared_connection": "true", "connection_source": "feeds"}
    payload = await dump(broker, build_message(collect.task_name, labels))
    receiver = make_receiver(broker)
    callback = asyncio.create_task(receiver.callback(payload))
    await wait_until(lambda: provider.open_count == 1)
    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await callback

    assert seen == ["batch-v1"]


async def test_task_without_opt_in_uses_normal_flow() -> None:
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")

    @broker.task
    async def collect(context: Context = TaskiqDepends()) -> None:
        assert context.connection_lease is None

    payload = await dump(
        broker,
        build_message(collect.task_name, {"source": "feeds"}),
    )
    receiver = make_receiver(broker)
    await receiver.callback(payload)
    assert provider.open_count == 0


async def test_feeds_switch_scenario() -> None:
    """A cancelled waiter must not disturb B's batch after a version switch."""
    provider = ControlledProvider()
    broker = InMemoryBroker().with_connection_leases(provider)
    provider.switch("feeds", "v1")
    events: list[str] = []
    running: dict[str, ConnectionLease] = {}

    class Audit(TaskiqMiddleware):
        def post_save(
            self,
            message: TaskiqMessage,
            result: TaskiqResult[Any],
        ) -> None:
            lease = message.connection_lease
            assert lease is not None
            audit = getattr(lease.connection, "audit_batch", None)
            if audit is not None:
                audit("save")
            events.append(f"save:{message.labels['delivery']}:{lease.version}")

    broker.add_middlewares(Audit())

    @broker.task
    async def collect(context: Context = TaskiqDepends()) -> str:
        events.append(f"run:{context.message.labels['delivery']}")
        lease = context.connection_lease
        assert lease is not None
        running[context.message.labels["delivery"]] = lease
        context.message.labels["connection_source"] = "other"
        return f"{lease.version}:{lease.batch}"

    def labels(delivery: str) -> dict[str, Any]:
        return {
            "shared_connection": "true",
            "connection_source": "feeds",
            "delivery": delivery,
        }

    first = make_receiver(broker)
    second = make_receiver(broker)
    third = make_receiver(broker)
    a_payload = await dump(broker, build_message(collect.task_name, labels("A"), "A"))
    b_payload = await dump(broker, build_message(collect.task_name, labels("B"), "B"))
    a_callback = asyncio.create_task(first.callback(a_payload))
    b_callback = asyncio.create_task(second.callback(b_payload))
    await wait_until(lambda: provider.open_count == 1)

    a_callback.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a_callback

    provider.switch("feeds", "v2")
    c_payload = await dump(broker, build_message(collect.task_name, labels("C"), "C"))
    c_callback = asyncio.create_task(third.callback(c_payload))
    await wait_until(lambda: provider.open_count == 2)

    provider.opened[1][2].set_result(FakeConnection("feeds", "v2", "batch-v2"))
    await c_callback
    assert not provider.opened[0][2].done()
    assert provider.opened[0][1] == "v1"

    provider.opened[0][2].set_result(FakeConnection("feeds", "v1", "batch-v1"))
    await b_callback

    assert running["B"].version == "v1"
    assert running["C"].version == "v2"
    assert "A" not in running
    assert (await broker.result_backend.get_result("B")).return_value == "v1:batch-v1"
    assert (await broker.result_backend.get_result("C")).return_value == "v2:batch-v2"
    assert [item.batch for item in provider.closed] == ["batch-v2", "batch-v1"]
    assert events.count("save:B:v1") == 1
    assert events.count("save:C:v2") == 1
