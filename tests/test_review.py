import asyncio
import os
import typing

import pytest

from databases import Database, ReviewBatch, TrialClosedError

DATABASE_URL = "sqlite:///test_review.db"

SUM_SQL = "SELECT COALESCE(SUM(value), 0) FROM ledger"
UPDATE_SQL = "UPDATE ledger SET value = :value WHERE key = :key"


async def sum_values(database: Database) -> int:
    return await database.fetch_val(SUM_SQL)


async def set_value(database: Database, key: str, value: int) -> typing.Any:
    return await database.execute(UPDATE_SQL, {"key": key, "value": value})


class WorkerPool:
    """
    Long-lived worker coroutines that take turns running ordinary queries and
    work attributed to review batches or trial runs through one ``Database``.
    """

    def __init__(self, database: Database, size: int = 2) -> None:
        self._database = database
        self._queue: asyncio.Queue = asyncio.Queue()
        self._workers = [asyncio.create_task(self._run()) for _ in range(size)]

    def submit(
        self,
        scope: typing.Any,
        func: typing.Callable,
        *args: typing.Any,
    ) -> asyncio.Future:
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._queue.put_nowait((future, scope, func, args))
        return future

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            future, scope, func, args = item
            try:
                if scope is None:
                    result = await func(self._database, *args)
                else:
                    with scope.work():
                        result = await func(self._database, *args)
                future.set_result(result)
            except BaseException as exc:  # pragma: no cover - surfaced via future
                future.set_exception(exc)
            finally:
                self._queue.task_done()

    async def close(self) -> None:
        for _ in self._workers:
            self._queue.put_nowait(None)
        await asyncio.gather(*self._workers)


@pytest.fixture()
def database():
    if os.path.exists("test_review.db"):
        os.remove("test_review.db")
    db = Database(DATABASE_URL)
    yield db
    if os.path.exists("test_review.db"):
        os.remove("test_review.db")


async def build_database(database: Database) -> Database:
    await database.connect()
    await database.execute(
        "CREATE TABLE ledger (key TEXT PRIMARY KEY, value INTEGER)"
    )
    await database.execute("INSERT INTO ledger VALUES ('A', 10), ('B', 20)")
    return database


def run(coro: typing.Any) -> typing.Any:
    return asyncio.run(coro)


def test_review_batch_trial_and_worker_attribution(database):
    async def scenario():
        await build_database(database)
        workers = WorkerPool(database)

        # First review batch: A is tentatively changed to 11.
        batch1 = await ReviewBatch(database).start()
        with batch1.work():
            await set_value(database, "A", 11)

        # A worker querying the total inside batch 1 reads 31.
        assert await workers.submit(batch1, sum_values) == 31

        # A discardable trial run inside batch 1 tentatively changes B to 99.
        trial = batch1.trial()
        await trial.start()
        with trial.work():
            await set_value(database, "B", 99)

        # A worker attributed to the trial reads 110.
        assert await workers.submit(trial, sum_values) == 110

        async def batch_update_then_sum(db: Database) -> int:
            await set_value(db, "A", 12)
            return await sum_values(db)

        # Batch work that follows may wait for the trial, but must never run
        # inside the trial's savepoint.
        blocked = workers.submit(batch1, batch_update_then_sum)
        await asyncio.sleep(0.05)
        assert not blocked.done()

        # Official queries that never joined a review still read 30.
        assert await sum_values(database) == 30

        # Cancel the trial run. The previously blocked batch job now finishes
        # and reads 32; the batch itself reads 32 as well.
        await trial.rollback()
        assert await blocked == 32
        with batch1.work():
            assert await sum_values(database) == 32

        # A second batch may start before the first one ends.
        batch2 = await ReviewBatch(database).start()

        # The first batch is discarded wholesale, restoring official values.
        await batch1.rollback()
        assert await sum_values(database) == 30

        # Batch 2 starts from the official base and only changes B to 25.
        with batch2.work():
            await set_value(database, "B", 25)
        assert await workers.submit(batch2, sum_values) == 35

        # A late update attached to the cancelled trial is rejected explicitly
        # and its SQL is never executed.
        late_update = workers.submit(trial, set_value, "B", 777)
        with pytest.raises(TrialClosedError):
            await late_update

        # The same worker then serves an ordinary query reading 30.
        assert await workers.submit(None, sum_values) == 30

        # Batch 2 is unaffected and still reads 35.
        with batch2.work():
            assert await sum_values(database) == 35

        # Batch 2 exits without touching official values.
        await batch2.rollback()
        rows = await database.fetch_all(
            "SELECT key, value FROM ledger ORDER BY key"
        )
        assert [(row["key"], row["value"]) for row in rows] == [
            ("A", 10),
            ("B", 20),
        ]

        # The same Database keeps serving further batches.
        batch3 = await ReviewBatch(database).start()
        with batch3.work():
            await set_value(database, "A", 13)
            assert await sum_values(database) == 33
        await batch3.rollback()
        assert await sum_values(database) == 30

        await workers.close()
        await database.disconnect()

    run(scenario())


def test_iterate_through_review_scope(database):
    async def scenario():
        await build_database(database)
        batch = await ReviewBatch(database).start()
        with batch.work():
            await set_value(database, "A", 11)
            values = [
                row["value"]
                async for row in database.iterate(
                    "SELECT value FROM ledger ORDER BY key"
                )
            ]
        assert values == [11, 20]
        await batch.rollback()
        await database.disconnect()

    run(scenario())


def test_ordinary_transactions_are_unaffected(database):
    async def scenario():
        await build_database(database)
        async with database.transaction(force_rollback=True):
            await set_value(database, "A", 40)
            assert await sum_values(database) == 60
        assert await sum_values(database) == 30
        await database.disconnect()

    run(scenario())


def test_closed_trial_rejects_direct_work(database):
    async def scenario():
        await build_database(database)
        batch = await ReviewBatch(database).start()
        trial = batch.trial()
        await trial.start()
        await trial.rollback()

        with pytest.raises(TrialClosedError):
            with trial.work():
                await sum_values(database)

        await batch.rollback()
        await database.disconnect()

    run(scenario())


def test_worker_reuses_between_scopes_and_official_queries(database):
    async def scenario():
        await build_database(database)
        workers = WorkerPool(database, size=1)
        batch = await ReviewBatch(database).start()

        assert await workers.submit(None, sum_values) == 30
        with batch.work():
            await set_value(database, "B", 22)
        assert await workers.submit(batch, sum_values) == 32
        assert await workers.submit(None, sum_values) == 30

        await batch.rollback()
        assert await workers.submit(None, sum_values) == 30
        await workers.close()
        await database.disconnect()

    run(scenario())
