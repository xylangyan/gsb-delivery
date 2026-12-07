"""Content-addressed SQL archiving built on aiosqlite.

The service keeps one immutable copy of each archived SQL statement.  An
archive ticket scans one caller-provided ``aiosqlite.Connection`` and fans the
same shared statement blocks out to any number of receivers.  Receiver
mailboxes are bounded to two pending statements, and ticket storage is
reference counted so cancelling one ticket releases only its private pins.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import aiosqlite

DEFAULT_BUFFER_SIZE = 2
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class InventoryArchiveError(Exception):
    """Base class for inventory archive failures."""


class StagingQuotaError(InventoryArchiveError):
    """Raised when unique staged content exceeds the configured quota."""


class ReceiverClosedError(InventoryArchiveError):
    """Raised when a receiver mailbox is used after closure."""


@dataclass(frozen=True)
class StagedStatement:
    """One immutable SQL statement stored in the shared staging area."""

    digest: str
    sql: str
    size: int


def quote_identifier(identifier: str) -> str:
    if not IDENTIFIER_RE.fullmatch(identifier):
        raise ValueError(f"unsafe SQL identifier: {identifier!r}")
    return f'"{identifier}"'


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, bytes):
        return "X'" + value.hex() + "'"
    return "'" + str(value).replace("'", "''") + "'"


def render_insert(table: str, columns: tuple[str, ...], row: tuple[Any, ...]) -> str:
    quoted_table = quote_identifier(table)
    quoted_columns = ", ".join(quote_identifier(column) for column in columns)
    values = ", ".join(sql_literal(value) for value in row)
    return f"INSERT INTO {quoted_table} ({quoted_columns}) VALUES ({values});"


def statement_digest(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


class StagingStore:
    """Content-addressed, reference-counted local staging store.

    The store counts only unique SQL payload bytes.  Multiple tickets and
    receivers refer to the same :class:`StagedStatement` instead of copying a
    complete archive for every receiver.
    """

    def __init__(self, quota_bytes: Optional[int] = None) -> None:
        self.quota_bytes = quota_bytes
        self._blocks: dict[str, StagedStatement] = {}
        self._references: dict[str, int] = {}
        self._owner_references: dict[str, dict[str, int]] = {}
        self.live_bytes = 0
        self.high_water_bytes = 0
        self.total_adds = 0
        self.deduplicated_hits = 0
        self.released_bytes = 0
        self.peak_block_count = 0

    def add(self, sql: str, owner: str) -> StagedStatement:
        digest = statement_digest(sql)
        block = self._blocks.get(digest)

        if block is None:
            size = len(sql.encode("utf-8"))
            if self.quota_bytes is not None and self.live_bytes + size > self.quota_bytes:
                raise StagingQuotaError(
                    f"staging quota {self.quota_bytes} bytes exceeded: "
                    f"live={self.live_bytes}, new={size}"
                )
            block = StagedStatement(digest=digest, sql=sql, size=size)
            self._blocks[digest] = block
            self._references[digest] = 0
            self.live_bytes += size
            self.high_water_bytes = max(self.high_water_bytes, self.live_bytes)
            self.peak_block_count = max(self.peak_block_count, len(self._blocks))
        else:
            self.deduplicated_hits += 1

        self._references[digest] += 1
        owner_refs = self._owner_references.setdefault(owner, {})
        owner_refs[digest] = owner_refs.get(digest, 0) + 1
        self.total_adds += 1
        return block

    def release_owner(self, owner: str) -> int:
        """Release every pin owned by a ticket.

        Returns the number of payload bytes removed because no owner remains.
        Shared blocks stay alive while any overlapping ticket still references
        them.
        """

        owner_refs = self._owner_references.pop(owner, {})
        freed_bytes = 0

        for digest, count in owner_refs.items():
            self._references[digest] -= count
            if self._references[digest] <= 0:
                block = self._blocks.pop(digest, None)
                self._references.pop(digest, None)
                if block is not None:
                    self.live_bytes -= block.size
                    freed_bytes += block.size

        self.released_bytes += freed_bytes
        return freed_bytes

    def has(self, sql: str) -> bool:
        return statement_digest(sql) in self._blocks

    def block_count(self) -> int:
        return len(self._blocks)

    @property
    def owner_ids(self) -> set[str]:
        return set(self._owner_references)

    def owner_holds(self, owner: str, sql: str) -> bool:
        digest = statement_digest(sql)
        return digest in self._owner_references.get(owner, {})


class BoundedMailbox:
    """Small async mailbox with at most ``maxsize`` pending statements."""

    def __init__(self, name: str, maxsize: int = DEFAULT_BUFFER_SIZE) -> None:
        self.name = name
        self.maxsize = maxsize
        self._items: deque[StagedStatement] = deque()
        self._condition = asyncio.Condition()
        self.closed = False
        self.finished = False
        self.high_water_pending = 0

    async def put(self, item: StagedStatement) -> None:
        async with self._condition:
            while len(self._items) >= self.maxsize and not self.closed:
                await self._condition.wait()
            if self.closed:
                raise ReceiverClosedError(f"receiver {self.name!r} is closed")
            self._items.append(item)
            self.high_water_pending = max(self.high_water_pending, len(self._items))
            self._condition.notify_all()

    async def get(self) -> StagedStatement:
        async with self._condition:
            while not self._items and not self.closed and not self.finished:
                await self._condition.wait()
            if self._items:
                item = self._items.popleft()
                self._condition.notify_all()
                return item
            if self.closed:
                raise ReceiverClosedError(f"receiver {self.name!r} is closed")
            raise StopAsyncIteration

    async def finish(self) -> None:
        async with self._condition:
            self.finished = True
            self._condition.notify_all()

    async def close(self) -> None:
        async with self._condition:
            self.closed = True
            self._items.clear()
            self._condition.notify_all()

    def pending(self) -> int:
        return len(self._items)


class ArchiveReceiver:
    """A consumer side of a shared archive ticket."""

    def __init__(self, ticket: "ArchiveTicket", name: str, mailbox: BoundedMailbox) -> None:
        self.ticket = ticket
        self.name = name
        self.mailbox = mailbox
        self.received_count = 0
        self.closed = False

    def __aiter__(self) -> "ArchiveReceiver":
        return self

    async def __anext__(self) -> str:
        block = await self.mailbox.get()
        self.received_count += 1
        return block.sql

    async def get_sql(self) -> str:
        return await self.__anext__()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await self.ticket.remove_receiver(self.name)

    async def __aenter__(self) -> "ArchiveReceiver":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.close()


class ArchiveTicket:
    """One fixed-view archive iteration over two named tables."""

    def __init__(
        self,
        service: "ArchiveService",
        connection: aiosqlite.Connection,
        tables: tuple[str, ...],
        *,
        ticket_id: Optional[str] = None,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> None:
        self.service = service
        self.connection = connection
        self.tables = tables
        self.store = service.store
        self.buffer_size = buffer_size
        self.ticket_id = ticket_id or f"ticket-{uuid.uuid4().hex[:12]}"
        self.mailboxes: dict[str, BoundedMailbox] = {}
        self._mailbox_lock = asyncio.Lock()
        self._pump_task: Optional[asyncio.Task[None]] = None
        self._cursor: Optional[aiosqlite.Cursor] = None
        self._started = False
        self._closing = False
        self.owns_transaction = False
        self.finished = False
        self.cancelled = False
        self.error: Optional[BaseException] = None
        self.emitted_count = 0
        self.max_fetch_batch = 0
        self.max_receiver_buffer = 0

    async def wait_completed(self, timeout: Optional[float] = None) -> None:
        if self._pump_task is not None:
            await asyncio.wait_for(asyncio.shield(self._pump_task), timeout=timeout)

    async def add_receiver(self, name: Optional[str] = None) -> ArchiveReceiver:
        receiver_name = name or f"receiver-{uuid.uuid4().hex[:8]}"
        async with self._mailbox_lock:
            if receiver_name in self.mailboxes:
                raise ValueError(f"duplicate receiver name: {receiver_name}")
            mailbox = BoundedMailbox(receiver_name, self.buffer_size)
            self.mailboxes[receiver_name] = mailbox
        return ArchiveReceiver(self, receiver_name, mailbox)

    async def start(self) -> "ArchiveTicket":
        if self._started:
            return self
        self._started = True
        self.owns_transaction = not bool(self.connection.in_transaction)
        if self.owns_transaction:
            cursor = await self.connection.execute("BEGIN")
            await cursor.close()
        self._pump_task = asyncio.create_task(self._run_pump(), name=f"{self.ticket_id}-pump")
        return self

    async def remove_receiver(self, name: str) -> None:
        async with self._mailbox_lock:
            mailbox = self.mailboxes.pop(name, None)
        if mailbox is not None:
            await mailbox.close()
        if not self.mailboxes and self._started and not self.finished and not self._closing:
            await self.close(cancel=True)

    async def close(self, *, cancel: bool = False) -> None:
        if self._closing:
            return
        self._closing = True
        self.cancelled = cancel or self.cancelled

        task = self._pump_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        async with self._mailbox_lock:
            mailboxes = list(self.mailboxes.values())
            self.mailboxes.clear()
        for mailbox in mailboxes:
            await mailbox.close()

        freed = self.store.release_owner(self.ticket_id)
        self.service.record_ticket_release(self.ticket_id, freed)
        self.finished = True

    async def _table_columns(self, table: str) -> tuple[tuple[str, ...], str]:
        quoted = quote_identifier(table)
        cursor = await self.connection.execute(f"PRAGMA table_info({quoted})")
        try:
            info = await cursor.fetchall()
        finally:
            await cursor.close()

        columns = tuple(str(row[1]) for row in info)
        if not columns:
            raise InventoryArchiveError(f"table {table!r} does not exist or has no columns")
        primary_key = next((str(row[1]) for row in info if int(row[5] or 0) > 0), columns[0])
        return columns, primary_key

    async def _publish(self, block: StagedStatement) -> None:
        async with self._mailbox_lock:
            mailboxes = list(self.mailboxes.values())

        for mailbox in mailboxes:
            try:
                await mailbox.put(block)
            except ReceiverClosedError:
                async with self._mailbox_lock:
                    if mailbox.name in self.mailboxes and self.mailboxes[mailbox.name] is mailbox:
                        self.mailboxes.pop(mailbox.name)
                await mailbox.close()
            self.max_receiver_buffer = max(
                self.max_receiver_buffer,
                mailbox.high_water_pending,
            )

    async def _finish_mailboxes(self) -> None:
        async with self._mailbox_lock:
            mailboxes = list(self.mailboxes.values())
        for mailbox in mailboxes:
            await mailbox.finish()

    async def _fail_mailboxes(self, error: BaseException) -> None:
        async with self._mailbox_lock:
            mailboxes = list(self.mailboxes.values())
        for mailbox in mailboxes:
            await mailbox.close()

    async def _run_pump(self) -> None:
        try:
            for table in self.tables:
                columns, order_column = await self._table_columns(table)
                quoted_table = quote_identifier(table)
                quoted_columns = ", ".join(quote_identifier(column) for column in columns)
                quoted_order = quote_identifier(order_column)
                select_sql = (
                    f"SELECT {quoted_columns} FROM {quoted_table} "
                    f"ORDER BY {quoted_order}"
                )

                cursor = await self.connection.execute(select_sql)
                self._cursor = cursor
                try:
                    while True:
                        batch_rows = list(await cursor.fetchmany(self.buffer_size))
                        if not batch_rows:
                            break
                        self.max_fetch_batch = max(self.max_fetch_batch, len(batch_rows))
                        for row in batch_rows:
                            sql = render_insert(table, columns, tuple(row))
                            block = self.store.add(sql, owner=self.ticket_id)
                            self.emitted_count += 1
                            await self._publish(block)
                finally:
                    await cursor.close()
                    if self._cursor is cursor:
                        self._cursor = None

            self.finished = True
            await self._finish_mailboxes()
        except asyncio.CancelledError:
            self.cancelled = True
            await self._fail_mailboxes(asyncio.CancelledError())
            raise
        except BaseException as error:  # noqa: BLE001 - propagated to receiver/close diagnostics
            self.error = error
            await self._fail_mailboxes(error)
            raise
        finally:
            if self._cursor is not None:
                try:
                    await self._cursor.close()
                except Exception:
                    pass
                self._cursor = None
            if self.owns_transaction:
                try:
                    await self.connection.rollback()
                except Exception:
                    pass


class ArchiveService:
    """Factory and shared staging registry for SQL archive tickets."""

    def __init__(
        self,
        *,
        store: Optional[StagingStore] = None,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> None:
        self.store = store or StagingStore()
        self.buffer_size = buffer_size
        self.active_tickets: dict[str, ArchiveTicket] = {}
        self.released_ticket_bytes: dict[str, int] = {}

    async def open_ticket(
        self,
        connection: aiosqlite.Connection,
        tables: tuple[str, ...] | list[str] = ("a", "b"),
        *,
        ticket_id: Optional[str] = None,
        buffer_size: Optional[int] = None,
    ) -> ArchiveTicket:
        ticket = ArchiveTicket(
            self,
            connection,
            tuple(tables),
            ticket_id=ticket_id,
            buffer_size=self.buffer_size if buffer_size is None else buffer_size,
        )
        self.active_tickets[ticket.ticket_id] = ticket
        await ticket.start()
        return ticket

    def record_ticket_release(self, ticket_id: str, freed_bytes: int) -> None:
        self.released_ticket_bytes[ticket_id] = freed_bytes
        self.active_tickets.pop(ticket_id, None)


async def collect_archive(receiver: ArchiveReceiver) -> list[str]:
    """Drain a receiver into a list of SQL statements."""

    statements: list[str] = []
    async for sql in receiver:
        statements.append(sql)
    return statements


def read_back_sql(
    statements: list[str], tables: tuple[str, ...] = ("a", "b")
) -> dict[str, list[tuple[Any, ...]]]:
    """Apply archived INSERT statements to an in-memory SQLite database."""

    target = sqlite3.connect(":memory:")
    try:
        for table in tables:
            target.execute(
                f"CREATE TABLE {quote_identifier(table)} ("
                "id INTEGER PRIMARY KEY, value INTEGER NOT NULL, note TEXT NOT NULL)"
            )
        for sql in statements:
            target.execute(sql)
        result: dict[str, list[tuple[Any, ...]]] = {}
        for table in tables:
            rows = target.execute(
                f"SELECT id, value, note FROM {quote_identifier(table)} ORDER BY id"
            ).fetchall()
            result[table] = rows
        target.commit()
        return result
    finally:
        target.close()


async def configure_wal(database_path: str | Path) -> None:
    connection = await aiosqlite.connect(database_path)
    try:
        await connection.execute("PRAGMA journal_mode=WAL")
        await connection.execute("PRAGMA synchronous=NORMAL")
    finally:
        await connection.close()
