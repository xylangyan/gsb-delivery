"""Durable storage for the revisioned ledger.

The store is intentionally small and stdlib-only.  Every ingestion page is
committed in one transaction: source versions (append-only history),
idempotency events, the source-read receipt and the resume checkpoint become
visible together, so a reopen can never observe a half-applied page.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .dates import DateProvenance
from .model import ReadReceipt, SourceRevision

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_version (
    scope           TEXT NOT NULL,
    record_key      TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    identity        TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    date_raw        TEXT,
    date_kind       TEXT NOT NULL,
    business_day    TEXT,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    revision_token  TEXT,
    confirmation_id TEXT,
    confirmed_by    TEXT,
    observed_at     TEXT,
    note            TEXT,
    received_at     TEXT NOT NULL,
    receipt_id      TEXT,
    PRIMARY KEY (scope, record_key, revision)
);

CREATE TABLE IF NOT EXISTS ledger_event (
    event_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope            TEXT NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    record_key       TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    identity         TEXT NOT NULL,
    event_type       TEXT NOT NULL,
    receipt_id       TEXT,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS read_receipt (
    receipt_id       TEXT PRIMARY KEY,
    scope            TEXT NOT NULL,
    page_token       TEXT NOT NULL,
    page_no          INTEGER NOT NULL,
    position         INTEGER NOT NULL,
    delivered_json   TEXT NOT NULL,
    next_token       TEXT,
    has_next         INTEGER NOT NULL,
    complete         INTEGER NOT NULL,
    revision_max     INTEGER,
    received_at      TEXT NOT NULL,
    note             TEXT
);

CREATE TABLE IF NOT EXISTS resume_checkpoint (
    scope            TEXT PRIMARY KEY,
    next_token       TEXT,
    page_token       TEXT,
    position         INTEGER NOT NULL DEFAULT 0,
    receipt_id       TEXT,
    updated_at       TEXT NOT NULL,
    note             TEXT
);

CREATE TABLE IF NOT EXISTS version_confirmation (
    scope            TEXT NOT NULL,
    record_key       TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    confirmation_id  TEXT NOT NULL,
    confirmed_by     TEXT,
    confirmed_at     TEXT NOT NULL,
    note             TEXT,
    PRIMARY KEY (scope, record_key, revision)
);

CREATE INDEX IF NOT EXISTS idx_source_version_day
    ON source_version(scope, business_day);
CREATE INDEX IF NOT EXISTS idx_source_version_key
    ON source_version(scope, record_key, revision);
CREATE INDEX IF NOT EXISTS idx_receipt_scope_time
    ON read_receipt(scope, received_at);
"""


class LedgerStore:
    """SQLite-backed ledger; ``path`` may be ``":memory:"``."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "LedgerStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    @contextmanager
    def _write_connection(
        self, conn: sqlite3.Connection | None
    ) -> Iterator[sqlite3.Connection]:
        if conn is not None:
            yield conn
        else:
            with self.transaction() as shared:
                yield shared

    # ------------------------------------------------------------------ ingest

    def apply_revision(
        self,
        revision: SourceRevision,
        *,
        scope: str,
        receipt_id: str,
        received_at: str,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        """Insert a source version and its idempotency event.

        Returns ``True`` when the revision was newly recorded and ``False``
        when the same ``(scope, key, revision)`` had already been applied.
        Pass ``conn`` to participate in one caller-owned page transaction.
        """
        source_date = revision.source_date
        idempotency_key = f"{scope}:{revision.identity}"
        with self._write_connection(conn) as write_conn:
            existing = write_conn.execute(
                "SELECT 1 FROM source_version WHERE scope=? AND record_key=? "
                "AND revision=?",
                (scope, revision.key, revision.revision),
            ).fetchone()
            if existing is not None:
                return False

            write_conn.execute(
                """
                INSERT INTO source_version (
                    scope, record_key, revision, identity, seq, date_raw,
                    date_kind, business_day, payload_json, revision_token,
                    confirmation_id, confirmed_by, observed_at, note,
                    received_at, receipt_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope,
                    revision.key,
                    revision.revision,
                    revision.identity,
                    revision.seq,
                    _raw_to_text(revision.date_value),
                    source_date.kind.value,
                    source_date.business_day,
                    json.dumps(revision.payload, ensure_ascii=False, sort_keys=True),
                    revision.revision_token,
                    revision.confirmation_id,
                    revision.confirmed_by,
                    revision.observed_at,
                    revision.note,
                    received_at,
                    receipt_id,
                ),
            )
            write_conn.execute(
                """
                INSERT OR IGNORE INTO ledger_event (
                    scope, idempotency_key, record_key, revision, identity,
                    event_type, receipt_id, created_at
                ) VALUES (?, ?, ?, ?, ?, 'revision_applied', ?, ?)
                """,
                (
                    scope,
                    idempotency_key,
                    revision.key,
                    revision.revision,
                    revision.identity,
                    receipt_id,
                    received_at,
                ),
            )
            return True

    def record_receipt(
        self, receipt: ReadReceipt, conn: sqlite3.Connection | None = None
    ) -> None:
        with self._write_connection(conn) as write_conn:
            write_conn.execute(
                """
                INSERT INTO read_receipt (
                    receipt_id, scope, page_token, page_no, position,
                    delivered_json, next_token, has_next, complete,
                    revision_max, received_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(receipt_id) DO UPDATE SET
                    delivered_json=excluded.delivered_json,
                    next_token=excluded.next_token,
                    has_next=excluded.has_next,
                    complete=excluded.complete,
                    revision_max=excluded.revision_max
                """,
                (
                    receipt.receipt_id,
                    receipt.scope,
                    receipt.page_token,
                    receipt.page_no,
                    receipt.position,
                    json.dumps(list(receipt.delivered_refs), ensure_ascii=False),
                    receipt.next_token,
                    int(receipt.has_next),
                    int(receipt.complete),
                    receipt.revision_max,
                    receipt.received_at,
                    receipt.note,
                ),
            )

    def save_checkpoint(
        self,
        *,
        scope: str,
        next_token: str | None,
        page_token: str,
        position: int,
        receipt_id: str,
        updated_at: str,
        note: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        with self._write_connection(conn) as write_conn:
            write_conn.execute(
                """
                INSERT INTO resume_checkpoint (
                    scope, next_token, page_token, position, receipt_id,
                    updated_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    next_token=excluded.next_token,
                    page_token=excluded.page_token,
                    position=excluded.position,
                    receipt_id=excluded.receipt_id,
                    updated_at=excluded.updated_at,
                    note=excluded.note
                """,
                (
                    scope,
                    next_token,
                    page_token,
                    position,
                    receipt_id,
                    updated_at,
                    note,
                ),
            )

    def clear_checkpoint(self, scope: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM resume_checkpoint WHERE scope=?", (scope,))

    def confirm_version(
        self,
        *,
        scope: str,
        record_key: str,
        revision: int,
        confirmation_id: str,
        confirmed_by: str | None,
        confirmed_at: str,
        note: str | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO version_confirmation (
                    scope, record_key, revision, confirmation_id,
                    confirmed_by, confirmed_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, record_key, revision) DO UPDATE SET
                    confirmation_id=excluded.confirmation_id,
                    confirmed_by=excluded.confirmed_by,
                    confirmed_at=excluded.confirmed_at,
                    note=excluded.note
                """,
                (
                    scope,
                    record_key,
                    revision,
                    confirmation_id,
                    confirmed_by,
                    confirmed_at,
                    note,
                ),
            )

    # ------------------------------------------------------------------ reads

    def get_checkpoint(self, scope: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM resume_checkpoint WHERE scope=?", (scope,)
        ).fetchone()

    def latest_receipt(self, scope: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM read_receipt WHERE scope=? ORDER BY rowid DESC LIMIT 1",
            (scope,),
        ).fetchone()

    def get_receipt(self, receipt_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM read_receipt WHERE receipt_id=?", (receipt_id,)
        ).fetchone()

    def list_versions(self, scope: str, record_key: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM source_version WHERE scope=? AND record_key=? "
            "ORDER BY revision ASC, seq ASC",
            (scope, record_key),
        ).fetchall()
        return [self._version_row_to_dict(row) for row in rows]

    def list_day_versions(self, scope: str, day: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM source_version WHERE scope=? AND business_day=? "
            "ORDER BY record_key ASC, revision ASC",
            (scope, day),
        ).fetchall()
        return [self._version_row_to_dict(row) for row in rows]

    def latest_version(self, scope: str, record_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM source_version WHERE scope=? AND record_key=? "
            "ORDER BY revision DESC, seq DESC LIMIT 1",
            (scope, record_key),
        ).fetchone()
        return self._version_row_to_dict(row) if row else None

    def all_keys(self, scope: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT record_key FROM source_version WHERE scope=? "
            "ORDER BY record_key ASC",
            (scope,),
        ).fetchall()
        return [row["record_key"] for row in rows]

    def confirmation_for(
        self, scope: str, record_key: str, revision: int
    ) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM version_confirmation WHERE scope=? AND record_key=? "
            "AND revision=?",
            (scope, record_key, revision),
        ).fetchone()
        return dict(row) if row else None

    def confirmed_version(self, scope: str, record_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT v.* FROM source_version v
            JOIN version_confirmation c
              ON c.scope=v.scope AND c.record_key=v.record_key
             AND c.revision=v.revision
            WHERE v.scope=? AND v.record_key=?
            ORDER BY v.revision DESC LIMIT 1
            """,
            (scope, record_key),
        ).fetchone()
        return self._version_row_to_dict(row) if row else None

    def event_count(self, scope: str | None = None) -> int:
        if scope is None:
            return self.conn.execute("SELECT COUNT(*) FROM ledger_event").fetchone()[0]
        return self.conn.execute(
            "SELECT COUNT(*) FROM ledger_event WHERE scope=?", (scope,)
        ).fetchone()[0]

    def events_for_identity(self, scope: str, identity: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM ledger_event WHERE scope=? AND identity=? ORDER BY event_id",
            (scope, identity),
        ).fetchall()
        return [dict(row) for row in rows]

    def receipt_count(self, scope: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM read_receipt WHERE scope=?", (scope,)
        ).fetchone()[0]

    @staticmethod
    def _version_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = json.loads(data.pop("payload_json") or "{}")
        kind = DateProvenance(data["date_kind"])
        if kind is DateProvenance.SQL_NULL:
            data["raw_date"] = None
        elif kind is DateProvenance.VALID_DATE:
            data["raw_date"] = data["date_raw"]
        else:
            data["raw_date"] = data["date_raw"]
        data["provenance"] = kind.value
        return data


def _raw_to_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("ascii", errors="replace")
    return str(value)
