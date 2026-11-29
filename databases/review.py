import asyncio
import contextlib
import typing
from contextvars import Token
from types import TracebackType

from databases.core import Connection, Database, Transaction, _ACTIVE_REVIEW_SCOPE


class ReviewTransactionError(Exception):
    """Raised when work cannot be attributed to a review batch or trial run."""


class TrialClosedError(ReviewTransactionError):
    """Raised when work targets a trial run that has already ended."""


class ReviewScope:
    """
    Transactional ownership shared by a review batch or one of its trial runs.

    A batch owns a dedicated connection and a root transaction. Trial runs
    reuse that same connection and open savepoints inside the batch, so every
    query attributed to a scope goes through the regular ``Connection``
    query and update entry points.
    """

    def __init__(
        self,
        database: Database,
        connection: Connection,
        kind: str,
    ) -> None:
        self._database = database
        self._connection = connection
        self.kind = kind

        self._closed = False
        self._root_transaction: typing.Optional[Transaction] = None
        self._scoped_connection: typing.Optional["_ScopedConnection"] = None

        # Batch-only bookkeeping for trial runs that are awaiting confirmation.
        self._open_trials = 0
        self._trial_waiters: typing.List[asyncio.Event] = []

    @property
    def scoped_connection(self) -> "_ScopedConnection":
        if self._scoped_connection is None:
            self._scoped_connection = _ScopedConnection(self)
        return self._scoped_connection

    def bind(self) -> Token:
        self.ensure_open()
        return _ACTIVE_REVIEW_SCOPE.set(self)

    def ensure_open(self) -> None:
        if self._closed:
            if self.kind == "trial":
                raise TrialClosedError(
                    "The trial run has ended and its SQL must not be executed."
                )
            raise ReviewTransactionError("The review batch has ended.")

    async def run(self, method: str, *args: typing.Any) -> typing.Any:
        self.ensure_open()
        if self.kind == "batch":
            # Batch work may not run while a discardable trial run is still
            # awaiting confirmation; trial work itself is never blocked.
            await self._wait_for_trials()
        return await getattr(self._connection, method)(*args)

    async def _wait_for_trials(self) -> None:
        while self._open_trials:
            waiter = asyncio.Event()
            self._trial_waiters.append(waiter)
            try:
                await waiter.wait()
            finally:
                with contextlib.suppress(ValueError):
                    self._trial_waiters.remove(waiter)

    def wake_trial_waiters(self) -> None:
        for waiter in self._trial_waiters:
            waiter.set()


class _ScopedConnection(Connection):
    """
    ``Connection`` facade that routes the regular query entries through a
    review scope, while sharing every piece of real connection state with the
    batch's long-lived connection.
    """

    def __init__(self, scope: ReviewScope) -> None:
        owner = scope._connection
        self._database = scope._database
        self._backend = owner._backend
        self._connection_lock = owner._connection_lock
        self._connection = owner._connection
        self._transaction_lock = owner._transaction_lock
        self._transaction_stack = owner._transaction_stack
        self._query_lock = owner._query_lock
        self._scope = scope
        self._owner = owner

    async def __aenter__(self) -> "_ScopedConnection":
        # The underlying connection is owned and held by the review batch,
        # so entering a query-level context block does not acquire anything.
        return self

    async def __aexit__(
        self,
        exc_type: typing.Optional[typing.Type[BaseException]] = None,
        exc_value: typing.Optional[BaseException] = None,
        traceback: typing.Optional[TracebackType] = None,
    ) -> None:
        return None

    async def fetch_all(
        self,
        query: typing.Any,
        values: typing.Optional[dict] = None,
    ) -> typing.List[typing.Any]:
        return await self._scope.run("fetch_all", query, values)

    async def fetch_one(
        self,
        query: typing.Any,
        values: typing.Optional[dict] = None,
    ) -> typing.Optional[typing.Any]:
        return await self._scope.run("fetch_one", query, values)

    async def fetch_val(
        self,
        query: typing.Any,
        values: typing.Optional[dict] = None,
        column: typing.Any = 0,
    ) -> typing.Any:
        return await self._scope.run("fetch_val", query, values, column)

    async def execute(
        self,
        query: typing.Any,
        values: typing.Optional[dict] = None,
    ) -> typing.Any:
        return await self._scope.run("execute", query, values)

    async def execute_many(self, query: typing.Any, values: list) -> None:
        await self._scope.run("execute_many", query, values)

    async def iterate(
        self,
        query: typing.Any,
        values: typing.Optional[dict] = None,
    ) -> typing.AsyncGenerator[typing.Any, None]:
        self._scope.ensure_open()
        if self._scope.kind == "batch":
            await self._scope._wait_for_trials()
        async for record in self._owner.iterate(query, values):
            yield record


class ReviewBatch:
    """
    A pre-ingestion review (预审) running on a dedicated connection inside a
    transaction that is discarded wholesale when the batch ends.

    Worker coroutines join the batch for one unit of work at a time through
    :meth:`work`, which attributes their regular ``Database`` queries to this
    batch. After finishing a unit, the same worker is free again.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self._connection = Connection(database, database._backend)
        self._scope = ReviewScope(database, self._connection, kind="batch")

    @property
    def scope(self) -> ReviewScope:
        return self._scope

    async def start(self) -> "ReviewBatch":
        transaction = self._connection.transaction(force_rollback=True)
        await transaction.start()
        self._scope._root_transaction = transaction
        return self

    def trial(self) -> "ReviewTrial":
        self._scope.ensure_open()
        return ReviewTrial(self)

    @contextlib.contextmanager
    def work(self) -> typing.Iterator["ReviewBatch"]:
        token = self._scope.bind()
        try:
            yield self
        finally:
            _ACTIVE_REVIEW_SCOPE.reset(token)

    async def rollback(self) -> None:
        if self._scope._closed:
            return
        if self._scope._open_trials:
            raise ReviewTransactionError(
                "Cannot discard a review batch while a trial run is still open."
            )
        self._scope._closed = True
        root_transaction = self._scope._root_transaction
        assert root_transaction is not None
        await root_transaction.rollback()

    async def __aenter__(self) -> "ReviewBatch":
        return await self.start()

    async def __aexit__(
        self,
        exc_type: typing.Optional[typing.Type[BaseException]] = None,
        exc_value: typing.Optional[BaseException] = None,
        traceback: typing.Optional[TracebackType] = None,
    ) -> None:
        await self.rollback()


class ReviewTrial:
    """
    A discardable trial run (试算) opened inside a review batch.

    It reuses the batch connection through a savepoint, so its tentative
    values are visible to trial work but never leak into batch or official
    queries once the trial is cancelled.
    """

    def __init__(self, batch: ReviewBatch) -> None:
        self._batch = batch
        self._scope = ReviewScope(
            batch._database,
            batch._connection,
            kind="trial",
        )

    @property
    def scope(self) -> ReviewScope:
        return self._scope

    async def start(self) -> "ReviewTrial":
        self._batch._scope.ensure_open()
        transaction = self._batch._connection.transaction(force_rollback=True)
        await transaction.start()
        self._scope._root_transaction = transaction
        self._batch._scope._open_trials += 1
        return self

    @contextlib.contextmanager
    def work(self) -> typing.Iterator["ReviewTrial"]:
        token = self._scope.bind()
        try:
            yield self
        finally:
            _ACTIVE_REVIEW_SCOPE.reset(token)

    async def rollback(self) -> None:
        if self._scope._closed:
            return
        self._scope._closed = True
        root_transaction = self._scope._root_transaction
        assert root_transaction is not None
        await root_transaction.rollback()

        batch_scope = self._batch._scope
        batch_scope._open_trials -= 1
        batch_scope.wake_trial_waiters()

    async def __aenter__(self) -> "ReviewTrial":
        return await self.start()

    async def __aexit__(
        self,
        exc_type: typing.Optional[typing.Type[BaseException]] = None,
        exc_value: typing.Optional[BaseException] = None,
        traceback: typing.Optional[TracebackType] = None,
    ) -> None:
        await self.rollback()
