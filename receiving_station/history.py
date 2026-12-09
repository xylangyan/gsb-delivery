"""Append-only durable history for the receiving station.

The formal active window holds at most ``MAX_ACTIVE_ORDERS`` (128) live order
states.  Everything outside that window -- registered specs, every receipt
seen (including duplicates and receipts arriving after withdrawal), confirmed
stage links, deliveries and events -- is persisted to a SQLite database and
never retained as growing Python lists.  Growing the archived material by 10x
therefore grows the database file / page cache but not the station's Python
heap.

A single guarded connection is used with ``check_same_thread=False`` because
the pypeln worker threads and the caller threads all settle receipts through
the same station.  All access is serialized by :attr:`HistoryStore.lock`.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import typing as tp

from .domain import (
    Delivery,
    OrderStatus,
    Receipt,
    ReceiptDisposition,
    StageConfirmation,
    WorkOrder,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id       TEXT PRIMARY KEY,
    status         TEXT NOT NULL,
    spec_json      TEXT NOT NULL,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_id     TEXT PRIMARY KEY,
    order_id       TEXT NOT NULL,
    item_id        TEXT NOT NULL,
    stage_id       TEXT NOT NULL,
    source_id      TEXT NOT NULL,
    valid          INTEGER NOT NULL,
    disposition    TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    arrived_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_order ON receipts(order_id);
CREATE INDEX IF NOT EXISTS idx_receipts_disposition ON receipts(disposition);

CREATE TABLE IF NOT EXISTS stage_confirmations (
    order_id     TEXT NOT NULL,
    item_id      TEXT NOT NULL,
    stage_id     TEXT NOT NULL,
    receipt_id   TEXT NOT NULL,
    source_id    TEXT NOT NULL,
    sequence     INTEGER NOT NULL,
    confirmed_at REAL NOT NULL,
    PRIMARY KEY (order_id, item_id, stage_id)
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id  TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    delivered_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,
    order_id   TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);
"""


class HistoryStore:
    """Thread-safe SQLite ledger."""

    def __init__(self, path: tp.Union[str, "os.PathLike[str]"] = ":memory:", *, clock: tp.Callable[[], float] = time.time):
        self.path = os.fspath(path)
        self.clock = clock
        self.lock = threading.RLock()
        self._temporary_file = False
        if self.path == ":memory:":
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL") if self.path != ":memory:" else None
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        with self.lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # -- construction helpers -------------------------------------------------

    @classmethod
    def temporary(cls, *, prefix: str = "gsb-receiving-station-", clock: tp.Callable[[], float] = time.time) -> "HistoryStore":
        fd, path = tempfile.mkstemp(prefix=prefix, suffix=".db")
        os.close(fd)
        store = cls(path, clock=clock)
        store._temporary_file = True
        return store

    def close(self, *, unlink: bool = True) -> None:
        with self.lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
        if unlink and self._temporary_file and self.path != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(self.path + suffix)
                except OSError:
                    pass

    def __enter__(self) -> "HistoryStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- low level ------------------------------------------------------------

    def _now(self) -> float:
        return float(self.clock())

    def event(self, kind: str, order_id: tp.Optional[str] = None, detail: tp.Optional[dict] = None) -> int:
        with self.lock:
            cur = self._conn.execute(
                "INSERT INTO events(ts, kind, order_id, detail_json) VALUES (?, ?, ?, ?)",
                (self._now(), kind, order_id, json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    # -- orders ---------------------------------------------------------------

    def upsert_order(self, order: WorkOrder, status: OrderStatus) -> bool:
        """Insert the order spec. Returns True if newly inserted."""
        ts = self._now()
        with self.lock:
            exists = self._conn.execute(
                "SELECT 1 FROM orders WHERE order_id=?", (order.order_id,)
            ).fetchone()
            if exists:
                return False
            self._conn.execute(
                "INSERT INTO orders(order_id, status, spec_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (order.order_id, status.value, json.dumps(order.to_dict(), ensure_ascii=False), ts, ts),
            )
            self._conn.commit()
            return True

    def set_order_status(self, order_id: str, status: OrderStatus) -> None:
        with self.lock:
            self._conn.execute(
                "UPDATE orders SET status=?, updated_at=? WHERE order_id=?",
                (status.value, self._now(), order_id),
            )
            self._conn.commit()

    def get_order_row(self, order_id: str) -> tp.Optional[dict[str, tp.Any]]:
        with self.lock:
            row = self._conn.execute(
                "SELECT order_id, status, spec_json, created_at, updated_at FROM orders WHERE order_id=?",
                (order_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_work_order(self, order_id: str) -> tp.Optional[WorkOrder]:
        row = self.get_order_row(order_id)
        if row is None:
            return None
        return WorkOrder.coerce(json.loads(row["spec_json"]))

    def list_order_ids(self, status: tp.Optional[OrderStatus] = None) -> list[str]:
        with self.lock:
            if status is None:
                rows = self._conn.execute("SELECT order_id FROM orders ORDER BY rowid").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT order_id FROM orders WHERE status=? ORDER BY rowid", (status.value,)
                ).fetchall()
        return [row["order_id"] for row in rows]

    # -- receipts ledger ------------------------------------------------------

    def record_receipt(self, receipt: Receipt, disposition: ReceiptDisposition) -> bool:
        """Append a receipt. Receipt identity is primary key; False = replay."""
        with self.lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO receipts(receipt_id, order_id, item_id, stage_id, source_id,
                                         valid, disposition, payload_json, arrived_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt.receipt_id,
                        receipt.order_id,
                        receipt.item_id,
                        receipt.stage_id,
                        receipt.source_id,
                        1 if receipt.valid else 0,
                        disposition.value,
                        json.dumps(receipt.payload, ensure_ascii=False, sort_keys=True, default=str),
                        receipt.arrived_at if receipt.arrived_at is not None else self._now(),
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def receipt_exists(self, receipt_id: str) -> bool:
        with self.lock:
            row = self._conn.execute(
                "SELECT 1 FROM receipts WHERE receipt_id=?", (receipt_id,)
            ).fetchone()
        return row is not None

    def get_receipt(self, receipt_id: str) -> tp.Optional[dict[str, tp.Any]]:
        with self.lock:
            row = self._conn.execute(
                "SELECT * FROM receipts WHERE receipt_id=?", (receipt_id,)
            ).fetchone()
        return dict(row) if row else None

    def receipts_for_order(self, order_id: str) -> list[dict[str, tp.Any]]:
        with self.lock:
            rows = self._conn.execute(
                "SELECT * FROM receipts WHERE order_id=? ORDER BY rowid", (order_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def receipts_by_disposition(self, disposition: ReceiptDisposition) -> list[dict[str, tp.Any]]:
        with self.lock:
            rows = self._conn.execute(
                "SELECT * FROM receipts WHERE disposition=? ORDER BY rowid", (disposition.value,)
            ).fetchall()
        return [dict(row) for row in rows]

    # -- confirmed stage links (idempotent) ----------------------------------

    def confirm_stage(self, order_id: str, confirmation: StageConfirmation) -> bool:
        """Insert the durable stage confirmation. False if already confirmed."""
        with self.lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO stage_confirmations(order_id, item_id, stage_id, receipt_id,
                                                    source_id, sequence, confirmed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        confirmation.item_id,
                        confirmation.stage_id,
                        confirmation.receipt_id,
                        confirmation.source_id,
                        confirmation.sequence,
                        confirmation.confirmed_at,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def is_stage_confirmed(self, order_id: str, item_id: str, stage_id: str) -> bool:
        with self.lock:
            row = self._conn.execute(
                "SELECT 1 FROM stage_confirmations WHERE order_id=? AND item_id=? AND stage_id=?",
                (order_id, item_id, stage_id),
            ).fetchone()
        return row is not None

    def confirmed_stages(self, order_id: str) -> list[StageConfirmation]:
        with self.lock:
            rows = self._conn.execute(
                """
                SELECT order_id, item_id, stage_id, receipt_id, source_id, sequence, confirmed_at
                FROM stage_confirmations WHERE order_id=? ORDER BY sequence, rowid
                """,
                (order_id,),
            ).fetchall()
        return [
            StageConfirmation(
                item_id=row["item_id"],
                stage_id=row["stage_id"],
                receipt_id=row["receipt_id"],
                source_id=row["source_id"],
                sequence=row["sequence"],
                confirmed_at=row["confirmed_at"],
            )
            for row in rows
        ]

    def confirmed_map(self, order_id: str) -> dict[tuple[str, str], StageConfirmation]:
        return {(c.item_id, c.stage_id): c for c in self.confirmed_stages(order_id)}

    # -- deliveries -----------------------------------------------------------

    def save_delivery(self, delivery: Delivery) -> bool:
        with self.lock:
            try:
                self._conn.execute(
                    "INSERT INTO deliveries(delivery_id, order_id, payload_json, delivered_at) VALUES (?, ?, ?, ?)",
                    (
                        delivery.delivery_id,
                        delivery.order_id,
                        json.dumps(delivery.to_dict(), ensure_ascii=False, sort_keys=True),
                        delivery.delivered_at,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def get_delivery(self, order_id: str) -> tp.Optional[dict[str, tp.Any]]:
        with self.lock:
            row = self._conn.execute(
                "SELECT delivery_id, order_id, payload_json, delivered_at FROM deliveries WHERE order_id=?",
                (order_id,),
            ).fetchone()
        return dict(row) if row else None

    def all_deliveries(self) -> list[dict[str, tp.Any]]:
        with self.lock:
            rows = self._conn.execute(
                "SELECT delivery_id, order_id, delivered_at FROM deliveries ORDER BY rowid"
            ).fetchall()
        return [dict(row) for row in rows]

    # -- events / stats -------------------------------------------------------

    def events(self, order_id: tp.Optional[str] = None, kind: tp.Optional[str] = None, limit: tp.Optional[int] = None) -> list[dict[str, tp.Any]]:
        sql = "SELECT id, ts, kind, order_id, detail_json FROM events WHERE 1=1"
        params: list[tp.Any] = []
        if order_id is not None:
            sql += " AND order_id=?"
            params.append(order_id)
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY id"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        with self.lock:
            rows = self._conn.execute(sql, params).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["detail"] = json.loads(item.pop("detail_json") or "{}")
            except json.JSONDecodeError:
                item["detail"] = {}
                item["detail_json"] = row["detail_json"]
            out.append(item)
        return out

    def counts(self) -> dict[str, int]:
        with self.lock:
            def scalar(query: str) -> int:
                return int(self._conn.execute(query).fetchone()[0])

            return {
                "orders": scalar("SELECT COUNT(*) FROM orders"),
                "orders_active": scalar(
                    "SELECT COUNT(*) FROM orders WHERE status IN ('registered','in_progress')"
                ),
                "orders_delivered": scalar("SELECT COUNT(*) FROM orders WHERE status='delivered'"),
                "orders_withdrawn": scalar("SELECT COUNT(*) FROM orders WHERE status='withdrawn'"),
                "receipts": scalar("SELECT COUNT(*) FROM receipts"),
                "receipts_applied": scalar(
                    "SELECT COUNT(*) FROM receipts WHERE disposition='applied'"
                ),
                "receipts_late_after_withdrawal": scalar(
                    "SELECT COUNT(*) FROM receipts WHERE disposition='late_after_withdrawal'"
                ),
                "receipts_duplicate": scalar(
                    "SELECT COUNT(*) FROM receipts WHERE disposition IN ('duplicate_receipt','duplicate_stage')"
                ),
                "stage_confirmations": scalar("SELECT COUNT(*) FROM stage_confirmations"),
                "deliveries": scalar("SELECT COUNT(*) FROM deliveries"),
                "events": scalar("SELECT COUNT(*) FROM events"),
            }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<HistoryStore path={self.path!r} counts={self.counts()}>"
