#!/usr/bin/env python3
"""End-to-end acceptance scenario for GSB1109-PERSONAL-62267.

Run with the project virtualenv:

    .venv/bin/python verify_inventory_archive.py

The script builds a WAL database with two tables and enough unchanged ordinary
rows to make the staging quota meaningful, then exercises every ordering and
lifecycle rule in the task description.  It exits non-zero on any failed
assertion.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import aiosqlite

from inventory_archive import (
    ArchiveService,
    StagingStore,
    collect_archive,
    read_back_sql,
    render_insert,
)

TABLES = ("a", "b")
COLUMNS = ("id", "value", "note")
NORMAL_ROWS_PER_TABLE = 220
BUFFER_SIZE = 2
WAIT_TIMEOUT = 10.0


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def wait_event(event: asyncio.Event, label: str) -> None:
    try:
        await asyncio.wait_for(event.wait(), timeout=WAIT_TIMEOUT)
    except asyncio.TimeoutError as exc:
        raise AssertionError(f"timed out waiting for {label}") from exc


async def wait_until(predicate: Any, label: str) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_TIMEOUT
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"timed out waiting for {label}")
        await asyncio.sleep(0.01)


async def execute_sql(connection: aiosqlite.Connection, sql: str) -> None:
    async with connection.execute(sql):
        pass


async def fetch_scalar(connection: aiosqlite.Connection, sql: str) -> Any:
    async with connection.execute(sql) as cursor:
        row = await cursor.fetchone()
    return None if row is None else row[0]


def ordinary_note(table: str, row_id: int) -> str:
    return f"ordinary-{table}-{row_id:04d}-" + ("x" * 48)


def make_rows() -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    a_rows: list[tuple[Any, ...]] = [(1, 3, "anchor-a")]
    b_rows: list[tuple[Any, ...]] = [(1, 5, "anchor-b")]
    for row_id in range(2, NORMAL_ROWS_PER_TABLE + 2):
        a_rows.append((row_id, 1000 + row_id, ordinary_note("a", row_id)))
        b_rows.append((row_id, 2000 + row_id, ordinary_note("b", row_id)))
    return a_rows, b_rows


def b_anchor_sql(value: int) -> str:
    return render_insert("b", COLUMNS, (1, value, "anchor-b"))


async def run_cancellation_probe(
    source: aiosqlite.Connection, report: dict[str, Any]
) -> None:
    store = StagingStore()
    service = ArchiveService(store=store, buffer_size=BUFFER_SIZE)
    ticket = await service.open_ticket(source, TABLES, ticket_id="cancel-probe")
    receiver = await ticket.add_receiver("cancel-reader")

    first_received = asyncio.Event()
    hold_reader = asyncio.Event()
    received: list[str] = []

    async def reader() -> None:
        async with receiver:
            async for sql in receiver:
                received.append(sql)
                first_received.set()
                await hold_reader.wait()

    reader_task = asyncio.create_task(reader(), name="cancel-reader-task")
    await wait_event(first_received, "cancellation probe first statement")
    await wait_until(
        lambda: receiver.mailbox.high_water_pending == BUFFER_SIZE,
        "cancellation probe two-row buffer",
    )

    async def normal_query() -> list[Any]:
        return list(await source.execute_fetchall("SELECT 42 AS answer"))

    reader_task.cancel()
    normal_task = asyncio.create_task(normal_query(), name="queued-normal-query")
    started = time.perf_counter()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(reader_task, timeout=WAIT_TIMEOUT)
    normal_rows = await asyncio.wait_for(normal_task, timeout=WAIT_TIMEOUT)
    elapsed = time.perf_counter() - started

    check(normal_rows[0][0] == 42, "normal query queued behind cancellation returned 42")
    check(elapsed < 2.0, f"cancellation blocked normal query for {elapsed:.3f}s")
    check(not reader_task.done() or reader_task.cancelled(), "reader task was cancelled")

    second = await asyncio.wait_for(
        fetch_scalar(source, "SELECT 7 AS usable"), timeout=WAIT_TIMEOUT
    )
    check(second == 7, "source connection remains usable after receiver cancellation")
    await ticket.close()

    report["cancellation_probe"] = {
        "first_sql": received[0],
        "max_mailbox_pending": receiver.mailbox.high_water_pending,
        "normal_query_answer": normal_rows[0][0],
        "normal_query_wait_seconds": round(elapsed, 6),
        "store_high_water_bytes": store.high_water_bytes,
        "store_live_bytes_after_close": store.live_bytes,
        "ticket_closed": ticket._closing,
    }


async def main() -> None:
    a_rows, b_rows = make_rows()
    baseline_sql = [render_insert("a", COLUMNS, row) for row in a_rows]
    baseline_sql.extend(render_insert("b", COLUMNS, row) for row in b_rows)
    base_bytes = sum(len(sql.encode("utf-8")) for sql in baseline_sql)

    delta_5 = b_anchor_sql(5)
    delta_9 = b_anchor_sql(9)
    delta_7 = b_anchor_sql(7)
    delta_8 = b_anchor_sql(8)
    correction_bytes = len(delta_7.encode("utf-8"))
    quota_bytes = base_bytes + 2 * correction_bytes
    total_statements = len(baseline_sql)

    report: dict[str, Any] = {
        "table_count": len(TABLES),
        "normal_rows_per_table": NORMAL_ROWS_PER_TABLE,
        "sql_statements_per_archive": total_statements,
        "baseline_shared_bytes": base_bytes,
        "small_correction_bytes_each": correction_bytes,
        "staging_quota_bytes": quota_bytes,
        "buffer_limit_rows": BUFFER_SIZE,
        "key_sql": {
            "initial_b5": delta_5,
            "external_b9": delta_9,
            "outer_tx_b7": delta_7,
            "savepoint_b8": delta_8,
        },
    }

    with tempfile.TemporaryDirectory(prefix="gsb1109-personal-62267-") as temporary:
        database_path = Path(temporary) / "inventory-wal.sqlite3"

        async with aiosqlite.connect(database_path) as setup:
            async with setup.execute("PRAGMA journal_mode=WAL") as cursor:
                mode = await cursor.fetchone()
            check(mode is not None and mode[0].lower() == "wal", "WAL journal mode enabled")
            async with setup.execute("PRAGMA synchronous=NORMAL"):
                pass
            async with setup.execute(
                "CREATE TABLE a ("
                "id INTEGER PRIMARY KEY, value INTEGER NOT NULL, note TEXT NOT NULL)"
            ):
                pass
            async with setup.execute(
                "CREATE TABLE b ("
                "id INTEGER PRIMARY KEY, value INTEGER NOT NULL, note TEXT NOT NULL)"
            ):
                pass
            await setup.executemany(
                "INSERT INTO a (id, value, note) VALUES (?, ?, ?)", a_rows
            )
            await setup.executemany(
                "INSERT INTO b (id, value, note) VALUES (?, ?, ?)", b_rows
            )
            await setup.commit()

        source = await aiosqlite.connect(database_path)
        other = await aiosqlite.connect(database_path)
        store = StagingStore(quota_bytes=quota_bytes)
        service = ArchiveService(store=store, buffer_size=BUFFER_SIZE)

        try:
            # Phase 1: old ticket pins the initial V0 snapshot and stalls after a=3.
            old_ticket = await service.open_ticket(source, TABLES, ticket_id="old-v0")
            old_receiver = await old_ticket.add_receiver("old-reader")
            old_statements: list[str] = []
            old_a_received = asyncio.Event()
            resume_old = asyncio.Event()

            async def old_reader() -> None:
                async with old_receiver:
                    async for sql in old_receiver:
                        old_statements.append(sql)
                        if len(old_statements) == 1:
                            old_a_received.set()
                            await resume_old.wait()

            old_task = asyncio.create_task(old_reader(), name="old-reader")
            await wait_event(old_a_received, "old archive first table-a statement")
            check(old_statements[0] == render_insert("a", COLUMNS, a_rows[0]),
                  "old ticket first statement is a=3")
            await wait_until(
                lambda: old_receiver.mailbox.high_water_pending == BUFFER_SIZE,
                "old ticket two-statement buffer",
            )
            old_buffer_metrics = {
                "mailbox_high_water_rows": old_receiver.mailbox.high_water_pending,
                "mailbox_current_pending_rows": old_receiver.mailbox.pending(),
                "source_fetch_batch_high_water": old_ticket.max_fetch_batch,
                "emitted_statements": old_ticket.emitted_count,
            }
            check(old_buffer_metrics["mailbox_high_water_rows"] <= BUFFER_SIZE,
                  "old receiver buffers at most two statements")
            check(old_buffer_metrics["source_fetch_batch_high_water"] <= BUFFER_SIZE,
                  "source fetch batches contain at most two rows")

            # External committed change b=9 must not move the pinned old snapshot.
            await execute_sql(other, "UPDATE b SET value = 9 WHERE id = 1")
            await other.commit()
            check(await fetch_scalar(other, "SELECT value FROM b WHERE id = 1") == 9,
                  "other connection observes committed b=9")

            resume_old.set()
            await asyncio.wait_for(old_task, timeout=WAIT_TIMEOUT)
            await old_ticket.wait_completed(WAIT_TIMEOUT)
            check(not old_task.exception(), "old reader completed without error")
            check(delta_5 in old_statements, "old ticket resumes and delivers pinned b=5")
            check(delta_9 not in old_statements, "old ticket does not see later b=9")
            old_readback = read_back_sql(old_statements, TABLES)
            check(old_readback["a"][0] == (1, 3, "anchor-a"), "old SQL readback a=3")
            check(old_readback["b"][0] == (1, 5, "anchor-b"), "old SQL readback b=5")
            check(len(old_readback["a"]) == NORMAL_ROWS_PER_TABLE + 1, "old readback a row count")
            check(len(old_readback["b"]) == NORMAL_ROWS_PER_TABLE + 1, "old readback b row count")
            report["old_archive"] = {
                **old_buffer_metrics,
                "special_a_readback": old_readback["a"][0],
                "special_b_readback": old_readback["b"][0],
                "statement_count": len(old_statements),
                "sql_contains_pinned_b5": delta_5 in old_statements,
            }

            # Phase 2: a new ticket after the external commit sees b=9.
            new_ticket = await service.open_ticket(source, TABLES, ticket_id="new-v9")
            new_receiver = await new_ticket.add_receiver("new-reader")
            new_statements = await collect_archive(new_receiver)
            await new_receiver.close()
            await new_ticket.wait_completed(WAIT_TIMEOUT)
            new_readback = read_back_sql(new_statements, TABLES)
            check(delta_9 in new_statements, "new ticket sees committed b=9")
            check(new_readback["b"][0] == (1, 9, "anchor-b"), "new SQL readback b=9")
            await new_ticket.close()
            check(service.released_ticket_bytes["new-v9"] == correction_bytes,
                  "closing completed new ticket releases only its b=9 correction")
            check(store.live_bytes == base_bytes,
                  "shared baseline remains one copy after new ticket release")
            report["new_archive_v9"] = {
                "special_b_readback": new_readback["b"][0],
                "released_unique_bytes": service.released_ticket_bytes["new-v9"],
                "store_live_bytes": store.live_bytes,
            }

            # Phase 3: caller-owned outer transaction sets b=7.
            await execute_sql(source, "BEGIN")
            await execute_sql(source, "UPDATE b SET value = 7 WHERE id = 1")
            check(source.in_transaction is True, "caller owns the outer transaction")

            ticket_a = await service.open_ticket(source, TABLES, ticket_id="jia-v7")
            receiver_a = await ticket_a.add_receiver("jia-reader")
            statements_a: list[str] = []
            a_saw_b7 = asyncio.Event()
            pause_a = asyncio.Event()

            async def reader_a() -> None:
                async with receiver_a:
                    async for sql in receiver_a:
                        statements_a.append(sql)
                        if sql == delta_7:
                            a_saw_b7.set()
                            await pause_a.wait()

            task_a = asyncio.create_task(reader_a(), name="jia-reader")
            await wait_event(a_saw_b7, "ticket A fixed view b=7")
            await wait_until(lambda: store.has(delta_7), "ticket A b=7 staging block")
            check(ticket_a.owns_transaction is False,
                  "service does not take over caller transaction")
            check(store.live_bytes == base_bytes + correction_bytes,
                  "ticket A adds only the small b=7 correction to shared baseline")

            # Caller's savepoint changes b=8 after ticket A started.
            savepoint_name = "sp_inventory_62267"
            await execute_sql(source, f"SAVEPOINT {savepoint_name}")
            await execute_sql(source, "UPDATE b SET value = 8 WHERE id = 1")

            # Ticket B has one shared version and two receivers.
            ticket_b = await service.open_ticket(source, TABLES, ticket_id="yi-v8")
            receiver_b1 = await ticket_b.add_receiver("yi-reader-1")
            receiver_b2 = await ticket_b.add_receiver("yi-reader-2")
            statements_b1: list[str] = []
            statements_b2: list[str] = []
            b1_saw_b8 = asyncio.Event()
            b2_saw_b8 = asyncio.Event()
            resume_b2 = asyncio.Event()

            async def reader_b1() -> None:
                async with receiver_b1:
                    async for sql in receiver_b1:
                        statements_b1.append(sql)
                        if sql == delta_8:
                            b1_saw_b8.set()
                            return

            async def reader_b2() -> None:
                async with receiver_b2:
                    async for sql in receiver_b2:
                        statements_b2.append(sql)
                        if sql == delta_8:
                            b2_saw_b8.set()
                            await resume_b2.wait()

            task_b1 = asyncio.create_task(reader_b1(), name="yi-reader-1")
            task_b2 = asyncio.create_task(reader_b2(), name="yi-reader-2")
            await wait_event(b1_saw_b8, "B receiver one receives b=8")
            await wait_event(b2_saw_b8, "B receiver two receives b=8")
            await asyncio.wait_for(task_b1, timeout=WAIT_TIMEOUT)
            check(task_b1.exception() is None, "B reader one exits cleanly after b=8")
            await wait_until(lambda: store.live_bytes == quota_bytes,
                            "quota high-water with baseline plus b=7 and b=8")
            check(store.high_water_bytes == quota_bytes,
                  "high-water staging equals one complete baseline plus two corrections")
            check(store.block_count() == total_statements + 2,
                  "overlapping archives share all unchanged blocks; only two b corrections are unique")
            check(ticket_b.max_receiver_buffer <= BUFFER_SIZE, "B fan-out buffer limit")
            check(receiver_b2.mailbox.high_water_pending <= BUFFER_SIZE,
                  "B surviving receiver buffer limit")
            check(ticket_b.max_fetch_batch <= BUFFER_SIZE, "B source fetch batch limit")
            check(len(ticket_b.mailboxes) == 1 and "yi-reader-2" in ticket_b.mailboxes,
                  "exited B reader is removed while the other remains")

            b_metrics = {
                "unique_blocks": store.block_count(),
                "store_live_bytes": store.live_bytes,
                "store_high_water_bytes": store.high_water_bytes,
                "quota_bytes": quota_bytes,
                "deduplicated_statement_adds": store.deduplicated_hits,
                "b1_received_statements": len(statements_b1),
                "b2_buffered_high_water_rows": receiver_b2.mailbox.high_water_pending,
                "ticket_max_fetch_batch": ticket_b.max_fetch_batch,
                "ticket_max_receiver_buffer_rows": ticket_b.max_receiver_buffer,
                "same_version_receiver_count": 2,
            }

            # Cancel A first; its owner release must remove only A's private b=7 pin.
            task_a.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task_a, timeout=WAIT_TIMEOUT)
            await ticket_a.close(cancel=True)
            check(service.released_ticket_bytes["jia-v7"] == correction_bytes,
                  "cancelling A releases exactly A's private correction bytes")
            check(not store.has(delta_7), "A-only b=7 staging block is removed")
            check(store.has(delta_8), "B b=8 staging remains after A cancellation")
            check(store.live_bytes == quota_bytes - correction_bytes,
                  "shared baseline and B correction survive A release")
            check({"old-v0", "yi-v8"}.issubset(store.owner_ids),
                  "overlapping shared history remains pinned by surviving tickets")
            report["jia_cancellation"] = {
                "released_unique_bytes": service.released_ticket_bytes["jia-v7"],
                "store_live_bytes_after_release": store.live_bytes,
                "a_b7_block_removed": not store.has(delta_7),
                "b_b8_block_retained": store.has(delta_8),
            }

            # Withdraw the caller's savepoint: outer b=7 remains uncommitted.
            await execute_sql(source, f"ROLLBACK TO SAVEPOINT {savepoint_name}")
            await execute_sql(source, f"RELEASE SAVEPOINT {savepoint_name}")
            check(await fetch_scalar(source, "SELECT value FROM b WHERE id = 1") == 7,
                  "savepoint rollback restores outer transaction b=7")

            resume_b2.set()
            await asyncio.wait_for(task_b2, timeout=WAIT_TIMEOUT)
            await ticket_b.wait_completed(WAIT_TIMEOUT)
            check(task_b2.exception() is None, "surviving B reader continues after peer exit")
            check(delta_8 in statements_b1 and delta_8 in statements_b2,
                  "both same-version B receivers delivered b=8")
            check(delta_7 not in statements_b2 and delta_9 not in statements_b2,
                  "B archive is fixed at savepoint b=8")
            b_readback = read_back_sql(statements_b2, TABLES)
            check(b_readback["b"][0] == (1, 8, "anchor-b"), "B SQL readback b=8")
            check(len(b_readback["a"]) == NORMAL_ROWS_PER_TABLE + 1, "B readback unchanged a rows")
            report["yi_shared_archive"] = {
                **b_metrics,
                "b1_special_readback": read_back_sql(statements_b1, TABLES)["b"][0],
                "b2_special_readback": b_readback["b"][0],
                "b2_statement_count": len(statements_b2),
            }

            # A third ticket started after savepoint withdrawal sees outer b=7.
            ticket_c = await service.open_ticket(source, TABLES, ticket_id="third-v7")
            receiver_c = await ticket_c.add_receiver("third-reader")
            statements_c = await collect_archive(receiver_c)
            await receiver_c.close()
            await ticket_c.wait_completed(WAIT_TIMEOUT)
            c_readback = read_back_sql(statements_c, TABLES)
            check(delta_7 in statements_c, "third ticket after rollback delivers outer b=7")
            check(c_readback["b"][0] == (1, 7, "anchor-b"), "third SQL readback b=7")
            check(store.live_bytes == quota_bytes,
                  "third ticket reuses shared history and restores quota high-water")
            check(store.high_water_bytes == quota_bytes,
                  "quota high-water never exceeds one baseline plus two corrections")
            report["third_archive_v7"] = {
                "special_b_readback": c_readback["b"][0],
                "store_live_bytes": store.live_bytes,
                "store_high_water_bytes": store.high_water_bytes,
                "unique_blocks": store.block_count(),
            }

            # An independent connection cannot see the uncommitted outer transaction.
            check(await fetch_scalar(other, "SELECT value FROM b WHERE id = 1") == 9,
                  "independent connection still sees committed b=9")
            report["independent_connection_final_b"] = await fetch_scalar(
                other, "SELECT value FROM b WHERE id = 1"
            )

            for ticket in (old_ticket, ticket_b, ticket_c):
                await ticket.close()
            check(store.live_bytes == 0, "all ticket pins released after scenario cleanup")

            # End the caller-owned outer transaction before the cancellation probe.
            await execute_sql(source, "ROLLBACK")

            await run_cancellation_probe(source, report)
        finally:
            await source.close()
            await other.close()

    report["result"] = "PASS"
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    print("\nACCEPTANCE SCENARIO PASSED")


if __name__ == "__main__":
    asyncio.run(main())
