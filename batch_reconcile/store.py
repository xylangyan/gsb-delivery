"""SQLite-backed staging, control validation, final records and receipts."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from .model import (
    BatchResult,
    ControlResult,
    DetailRow,
    Receipt,
    Summary,
    Verification,
    parse_control_row,
    parse_detail_row,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_key TEXT PRIMARY KEY,
    display_batch_no TEXT NOT NULL,
    status TEXT NOT NULL,
    detail_status TEXT NOT NULL DEFAULT 'staging',
    control_status TEXT NOT NULL DEFAULT 'pending',
    details_complete INTEGER NOT NULL DEFAULT 0,
    control_complete INTEGER NOT NULL DEFAULT 0,
    control_total INTEGER,
    control_detail_count INTEGER,
    detail_row_count INTEGER NOT NULL DEFAULT 0,
    detail_total INTEGER NOT NULL DEFAULT 0,
    detail_hash TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staging_rows (
    batch_key TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    row_key TEXT,
    amount INTEGER NOT NULL,
    received_seq INTEGER NOT NULL,
    PRIMARY KEY (batch_key, line_no)
);

CREATE UNIQUE INDEX IF NOT EXISTS staging_rows_row_key
    ON staging_rows (batch_key, row_key)
    WHERE row_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS control_observations (
    observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    expected_batch_key TEXT NOT NULL,
    received_batch_key TEXT NOT NULL,
    display_batch_no TEXT,
    control_total INTEGER NOT NULL,
    detail_count INTEGER,
    complete INTEGER NOT NULL,
    accepted INTEGER NOT NULL,
    note TEXT,
    observed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS control_observations_expected
    ON control_observations (expected_batch_key, observation_id);

CREATE TABLE IF NOT EXISTS final_details (
    batch_key TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    row_key TEXT,
    amount INTEGER NOT NULL,
    PRIMARY KEY (batch_key, line_no)
);

CREATE TABLE IF NOT EXISTS receipts (
    batch_key TEXT PRIMARY KEY,
    receipt_no TEXT NOT NULL UNIQUE,
    display_batch_no TEXT NOT NULL,
    control_total INTEGER NOT NULL,
    detail_total INTEGER NOT NULL,
    row_count INTEGER NOT NULL,
    row_hash TEXT NOT NULL,
    issued_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS result_manifests (
    batch_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    total INTEGER NOT NULL,
    row_hash TEXT NOT NULL,
    completed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipt_sequence (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_key TEXT,
    event_type TEXT NOT NULL,
    detail TEXT,
    occurred_at TEXT NOT NULL
);
"""


class ReconcileError(Exception):
    """Base error for invalid reconciliation state transitions."""


class BatchKeyMismatch(ReconcileError):
    """A control row names a different batch than the one being reconciled."""


class BatchAlreadyConfirmed(ReconcileError):
    """Raised when an operation would modify a confirmed batch."""


class DetailConflict(ReconcileError):
    """Two different rows claim the same line number or row key."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def row_hash(rows: Iterable[tuple[int, str | None, int]]) -> str:
    digest = hashlib.sha256()
    for line_no, row_key, amount in rows:
        key = "" if row_key is None else str(row_key)
        digest.update(f"{line_no}\t{key}\t{amount}\n".encode("utf-8"))
    return digest.hexdigest()


class ReconciliationStore:
    """Persistent staging and final ledger keyed by the real batch key.

    ``display_batch_no`` is never used for joins or control validation.  Two
    batches with different contents may display the same batch number.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = None if path in (None, ":memory:") else str(path)
        self._conn = sqlite3.connect(self.path or ":memory:")
        self._conn.row_factory = sqlite3.Row
        if self.path:
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO receipt_sequence (singleton, next_value) VALUES (1, 1)"
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "ReconciliationStore":
        return self

    def __exit__(self, *exc_info) -> None:
        del exc_info
        self.close()

    @contextmanager
    def transaction(self):
        try:
            yield self._conn
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def _event(self, batch_key: str | None, event_type: str, detail: str = "") -> None:
        self._conn.execute(
            "INSERT INTO events (batch_key, event_type, detail, occurred_at) VALUES (?,?,?,?)",
            (batch_key, event_type, detail, utcnow()),
        )

    # ------------------------------------------------------------------ batch
    def begin_batch(self, batch_key: str, display_batch_no: str) -> dict:
        """Create a batch or return the existing state.

        Reusing a key with a different display label is a data error; sharing a
        display label between different keys is explicitly allowed.
        """
        if not batch_key:
            raise ValueError("batch_key is required")
        row = self._conn.execute(
            "SELECT * FROM batches WHERE batch_key=?", (batch_key,)
        ).fetchone()
        if row is None:
            now = utcnow()
            with self.transaction() as conn:
                conn.execute(
                    "INSERT INTO batches "
                    "(batch_key, display_batch_no, status, created_at, updated_at) "
                    "VALUES (?,?,?,?,?)",
                    (batch_key, display_batch_no, "staging", now, now),
                )
                self._event(batch_key, "batch_opened", display_batch_no)
            return self.get_batch(batch_key)
        if row["display_batch_no"] != display_batch_no:
            raise BatchKeyMismatch(
                f"batch {batch_key!r} already uses display number "
                f"{row['display_batch_no']!r}, not {display_batch_no!r}"
            )
        return dict(row)

    def get_batch(self, batch_key: str) -> dict:
        row = self._conn.execute(
            "SELECT * FROM batches WHERE batch_key=?", (batch_key,)
        ).fetchone()
        if row is None:
            raise KeyError(batch_key)
        return dict(row)

    def batch_exists(self, batch_key: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM batches WHERE batch_key=?", (batch_key,)
            ).fetchone()
            is not None
        )

    def is_confirmed(self, batch_key: str) -> bool:
        row = self._conn.execute(
            "SELECT status FROM batches WHERE batch_key=?", (batch_key,)
        ).fetchone()
        return row is not None and row["status"] == "confirmed"

    def confirmed_batch_keys(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT batch_key FROM batches WHERE status='confirmed' ORDER BY batch_key"
        )
        return [row[0] for row in rows]

    def pending_batch_keys(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT batch_key FROM batches WHERE status!='confirmed' ORDER BY batch_key"
        )
        return [row[0] for row in rows]

    def _update_batch(self, batch_key: str, **fields) -> None:
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{name}=?" for name in fields)
        values = list(fields.values()) + [batch_key]
        self._conn.execute(
            f"UPDATE batches SET {assignments} WHERE batch_key=?", values
        )

    # ------------------------------------------------------------------ detail
    def add_detail_row(self, batch_key: str, row) -> DetailRow:
        """Stage one row immediately.

        This is O(1) in the number of rows and is safe to call while the first
        result set is still being produced.  Replaying an identical row is
        idempotent; replaying a conflicting row raises :class:`DetailConflict`.
        """
        parsed = row if isinstance(row, DetailRow) else parse_detail_row(row)
        state = self.get_batch(batch_key)
        if state["status"] == "confirmed":
            raise BatchAlreadyConfirmed(batch_key)
        existing = self._conn.execute(
            "SELECT row_key, amount FROM staging_rows WHERE batch_key=? AND line_no=?",
            (batch_key, parsed.line_no),
        ).fetchone()
        if existing is not None:
            same_key = existing["row_key"] == parsed.row_key
            if same_key and existing["amount"] == parsed.amount:
                return parsed
            raise DetailConflict(
                f"batch {batch_key!r} line {parsed.line_no} already has "
                f"amount={existing['amount']!r}, row_key={existing['row_key']!r}"
            )
        if parsed.row_key is not None:
            by_key = self._conn.execute(
                "SELECT line_no, amount FROM staging_rows "
                "WHERE batch_key=? AND row_key=?",
                (batch_key, parsed.row_key),
            ).fetchone()
            if by_key is not None:
                if by_key["amount"] == parsed.amount:
                    return parsed
                raise DetailConflict(
                    f"batch {batch_key!r} row_key {parsed.row_key!r} already "
                    f"has line {by_key['line_no']}"
                )
        seq = self._conn.execute(
            "SELECT COALESCE(MAX(received_seq), 0) + 1 FROM staging_rows "
            "WHERE batch_key=?",
            (batch_key,),
        ).fetchone()[0]
        was_complete = bool(state["details_complete"])
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO staging_rows "
                "(batch_key, line_no, row_key, amount, received_seq) "
                "VALUES (?,?,?,?,?)",
                (batch_key, parsed.line_no, parsed.row_key, parsed.amount, seq),
            )
            self._update_batch(
                batch_key,
                detail_status="staging",
                status="staging",
                details_complete=0,
                control_complete=0 if was_complete else state["control_complete"],
                detail_row_count=state["detail_row_count"] + 1,
                detail_total=state["detail_total"] + parsed.amount,
            )
            self._event(
                batch_key,
                "detail_row",
                f"line={parsed.line_no};amount={parsed.amount}",
            )
        return parsed

    def ingest_details(
        self,
        batch_key: str,
        display_batch_no: str,
        rows: Iterable,
        *,
        complete: bool = True,
        on_row: Callable[[DetailRow, Summary], None] | None = None,
    ) -> Summary:
        """Consume the first result set without buffering all rows.

        ``on_row`` receives each accepted row and the incremental staging
        summary, so a reader can observe independently addressable rows before
        the producer has finished.
        """
        self.begin_batch(batch_key, display_batch_no)
        if self.is_confirmed(batch_key):
            return self.staging_summary(batch_key)
        self._update_batch(
            batch_key,
            detail_status="streaming",
            status="staging",
            details_complete=0,
            error=None,
        )
        count = 0
        try:
            for raw in rows:
                parsed = self.add_detail_row(batch_key, raw)
                count += 1
                if on_row is not None:
                    on_row(parsed, self.streaming_summary(batch_key))
        except BaseException as exc:
            with self.transaction():
                self._update_batch(
                    batch_key,
                    detail_status="interrupted",
                    status="detail_interrupted",
                    details_complete=0,
                    error=f"{type(exc).__name__}: {exc}",
                )
                self._event(batch_key, "detail_interrupted", str(exc))
            raise
        summary = self.streaming_summary(batch_key)
        if complete:
            with self.transaction() as conn:
                self._update_batch(
                    batch_key, details_complete=1, detail_status="complete"
                )
                summary = self.staging_summary(batch_key)
                conn.execute(
                    "INSERT INTO result_manifests "
                    "(batch_key, source, row_count, total, row_hash, completed_at) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(batch_key) DO UPDATE SET "
                    "source=excluded.source, row_count=excluded.row_count, "
                    "total=excluded.total, row_hash=excluded.row_hash, "
                    "completed_at=excluded.completed_at",
                    (
                        batch_key,
                        "procedure:detail",
                        summary.row_count,
                        summary.total,
                        summary.row_hash,
                        utcnow(),
                    ),
                )
                if self._latest_accepted_control(batch_key) is None:
                    self._update_batch(batch_key, status="awaiting_control")
                else:
                    self._update_batch(batch_key, status="awaiting_finalize")
                self._event(
                    batch_key,
                    "detail_complete",
                    f"rows={summary.row_count};total={summary.total}",
                )
        return summary

    def mark_detail_interrupted(self, batch_key: str, reason: str) -> BatchResult:
        with self.transaction():
            self._update_batch(
                batch_key,
                detail_status="interrupted",
                details_complete=0,
                status="detail_interrupted",
                error=reason,
            )
            self._event(batch_key, "detail_interrupted", reason)
        return self._result_from_row(self.get_batch(batch_key), message=reason)

    def query_staging(
        self,
        batch_key: str,
        *,
        after_line: int = -1,
        limit: int | None = None,
    ) -> list[DetailRow]:
        sql = (
            "SELECT line_no, row_key, amount FROM staging_rows "
            "WHERE batch_key=? AND line_no>? ORDER BY line_no"
        )
        params: list = [batch_key, after_line]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params)
        return [DetailRow(line_no=r[0], row_key=r[1], amount=r[2]) for r in rows]

    def get_staging_row(self, batch_key: str, line_no: int) -> DetailRow | None:
        row = self._conn.execute(
            "SELECT line_no, row_key, amount FROM staging_rows "
            "WHERE batch_key=? AND line_no=?",
            (batch_key, line_no),
        ).fetchone()
        if row is None:
            return None
        return DetailRow(line_no=row[0], row_key=row[1], amount=row[2])

    def streaming_summary(self, batch_key: str) -> Summary:
        """Cheap summary for callbacks that run once per streamed row."""
        state = self.get_batch(batch_key)
        return Summary(
            row_count=state["detail_row_count"],
            total=state["detail_total"],
            row_hash="",
            complete=bool(state["details_complete"]),
        )

    def staging_summary(self, batch_key: str) -> Summary:
        state = self.get_batch(batch_key)
        return Summary(
            row_count=state["detail_row_count"],
            total=state["detail_total"],
            row_hash=self._hash_staging(batch_key),
            complete=bool(state["details_complete"]),
        )

    def _hash_staging(self, batch_key: str) -> str:
        cursor = self._conn.execute(
            "SELECT line_no, row_key, amount FROM staging_rows "
            "WHERE batch_key=? ORDER BY line_no",
            (batch_key,),
        )
        return row_hash(cursor)

    def final_summary(self, batch_key: str) -> Summary:
        row = self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM final_details "
            "WHERE batch_key=?",
            (batch_key,),
        ).fetchone()
        cursor = self._conn.execute(
            "SELECT line_no, row_key, amount FROM final_details "
            "WHERE batch_key=? ORDER BY line_no",
            (batch_key,),
        )
        return Summary(row_count=row[0], total=row[1], row_hash=row_hash(cursor))

    def query_final(
        self, batch_key: str, *, after_line: int = -1, limit: int | None = None
    ) -> list[DetailRow]:
        sql = (
            "SELECT line_no, row_key, amount FROM final_details "
            "WHERE batch_key=? AND line_no>? ORDER BY line_no"
        )
        params: list = [batch_key, after_line]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params)
        return [DetailRow(line_no=r[0], row_key=r[1], amount=r[2]) for r in rows]

    def get_final_row(self, batch_key: str, line_no: int) -> DetailRow | None:
        row = self._conn.execute(
            "SELECT line_no, row_key, amount FROM final_details "
            "WHERE batch_key=? AND line_no=?",
            (batch_key, line_no),
        ).fetchone()
        if row is None:
            return None
        return DetailRow(line_no=row[0], row_key=row[1], amount=row[2])

    # ----------------------------------------------------------------- control
    def _latest_accepted_control(self, batch_key: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM control_observations "
            "WHERE expected_batch_key=? AND accepted=1 AND complete=1 "
            "ORDER BY observation_id DESC LIMIT 1",
            (batch_key,),
        ).fetchone()

    def record_control(
        self,
        batch_key: str,
        control,
        *,
        display_batch_no: str | None = None,
        complete: bool = True,
    ) -> BatchResult:
        """Record a control row and finalize only when it is for this batch.

        Control rows naming another batch are retained as rejected
        observations and can never advance this batch's state.
        """
        parsed = (
            control
            if isinstance(control, ControlResult)
            else parse_control_row(control, expected_batch_key=batch_key)
        )
        state = self.get_batch(batch_key)
        if state["status"] == "confirmed":
            return self._duplicate_result(batch_key)
        same_batch = parsed.batch_key == batch_key
        accepted = same_batch and complete and parsed.complete
        now = utcnow()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO control_observations "
                "(expected_batch_key, received_batch_key, display_batch_no, "
                "control_total, detail_count, complete, accepted, note, observed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    batch_key,
                    parsed.batch_key,
                    parsed.display_batch_no or display_batch_no,
                    parsed.control_total,
                    parsed.detail_count,
                    int(parsed.complete and complete),
                    int(accepted),
                    "" if same_batch else "received control names another batch",
                    now,
                ),
            )
            self._event(
                batch_key,
                "control_received",
                f"received={parsed.batch_key};total={parsed.control_total};"
                f"complete={int(parsed.complete and complete)};accepted={int(accepted)}",
            )
            if not same_batch:
                self._update_batch(batch_key, error="control batch key mismatch")
            elif not complete or not parsed.complete:
                self._update_batch(
                    batch_key,
                    control_status="incomplete",
                    control_complete=0,
                    status="awaiting_control",
                    error="control result incomplete",
                )
            elif state["details_complete"]:
                self._update_batch(
                    batch_key,
                    control_status="complete",
                    control_complete=1,
                    control_total=parsed.control_total,
                    control_detail_count=parsed.detail_count,
                    status="awaiting_finalize",
                    error=None,
                )
            else:
                self._update_batch(
                    batch_key,
                    control_status="complete",
                    control_complete=1,
                    control_total=parsed.control_total,
                    control_detail_count=parsed.detail_count,
                    status="awaiting_details",
                    error=None,
                )
        if not same_batch:
            return self._result_from_row(
                self.get_batch(batch_key),
                message=(
                    f"control for {parsed.batch_key!r} ignored while reconciling "
                    f"{batch_key!r}"
                ),
            )
        if not complete or not parsed.complete:
            return self._result_from_row(
                self.get_batch(batch_key),
                message="control result is not complete; batch remains open",
            )
        return self.finalize(batch_key, control=parsed)

    def mark_control_interrupted(self, batch_key: str, reason: str) -> BatchResult:
        state = self.get_batch(batch_key)
        if state["status"] == "confirmed":
            return self._duplicate_result(batch_key)
        with self.transaction():
            self._update_batch(
                batch_key,
                control_status="interrupted",
                control_complete=0,
                status="control_interrupted",
                error=reason,
            )
            self._event(batch_key, "control_interrupted", reason)
        return self._result_from_row(
            self.get_batch(batch_key),
            message=(
                f"{reason}; details remain queryable in staging and no formal "
                "receipt was issued"
            ),
        )

    # ---------------------------------------------------------------- finalize
    def finalize(
        self, batch_key: str, *, control: ControlResult | None = None
    ) -> BatchResult:
        state = self.get_batch(batch_key)
        if state["status"] == "confirmed":
            return self._duplicate_result(batch_key)
        receipt = self._conn.execute(
            "SELECT receipt_no FROM receipts WHERE batch_key=?", (batch_key,)
        ).fetchone()
        if receipt is not None:
            return self._duplicate_result(batch_key)
        if not state["details_complete"]:
            return self._result_from_row(
                state, message="detail result set is not complete"
            )
        if not state["control_complete"]:
            status = (
                "control_interrupted"
                if state["control_status"] == "interrupted"
                else "awaiting_control"
            )
            with self.transaction():
                self._update_batch(batch_key, status=status)
            return self._result_from_row(
                self.get_batch(batch_key),
                message="control result set is not complete; batch remains open",
            )
        accepted = self._latest_accepted_control(batch_key)
        if accepted is None:
            return self._result_from_row(
                state, message="no complete same-batch control result"
            )
        if control is not None and control.batch_key != batch_key:
            return self._result_from_row(
                state, message="control result belongs to another batch"
            )
        detail = self.staging_summary(batch_key)
        control_total = accepted["control_total"]
        delta = control_total - detail.total
        notes = []
        ok = delta == 0
        if not ok:
            notes.append(
                f"control total {control_total} does not match detail total "
                f"{detail.total} (delta {delta:+d}); batch not passed"
            )
        if (
            accepted["detail_count"] is not None
            and accepted["detail_count"] != detail.row_count
        ):
            ok = False
            notes.append(
                f"control row count {accepted['detail_count']} does not match "
                f"detail row count {detail.row_count}; batch not passed"
            )
        if not ok:
            with self.transaction():
                self._update_batch(
                    batch_key,
                    status="discrepancy",
                    error="; ".join(notes),
                )
                self._event(batch_key, "discrepancy", "; ".join(notes))
            return self._result_from_row(
                self.get_batch(batch_key), message="; ".join(notes)
            )

        now = utcnow()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO final_details (batch_key, line_no, row_key, amount) "
                "SELECT batch_key, line_no, row_key, amount FROM staging_rows "
                "WHERE batch_key=?",
                (batch_key,),
            )
            final = Summary(
                row_count=conn.execute(
                    "SELECT COUNT(*) FROM final_details WHERE batch_key=?",
                    (batch_key,),
                ).fetchone()[0],
                total=conn.execute(
                    "SELECT COALESCE(SUM(amount),0) FROM final_details WHERE batch_key=?",
                    (batch_key,),
                ).fetchone()[0],
                row_hash=row_hash(
                    conn.execute(
                        "SELECT line_no,row_key,amount FROM final_details "
                        "WHERE batch_key=? ORDER BY line_no",
                        (batch_key,),
                    )
                ),
            )
            if (final.row_count, final.total, final.row_hash) != (
                detail.row_count,
                detail.total,
                detail.row_hash,
            ):
                raise ReconcileError("final records diverged from staging")
            next_no = conn.execute(
                "SELECT next_value FROM receipt_sequence WHERE singleton=1"
            ).fetchone()[0]
            receipt_no = f"RC-{next_no:06d}"
            conn.execute(
                "UPDATE receipt_sequence SET next_value=? WHERE singleton=1",
                (next_no + 1,),
            )
            conn.execute(
                "INSERT INTO receipts "
                "(batch_key, receipt_no, display_batch_no, control_total, "
                "detail_total, row_count, row_hash, issued_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    batch_key,
                    receipt_no,
                    state["display_batch_no"],
                    control_total,
                    detail.total,
                    detail.row_count,
                    detail.row_hash,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO result_manifests "
                "(batch_key, source, row_count, total, row_hash, completed_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(batch_key) DO UPDATE SET "
                "source='final', row_count=excluded.row_count, "
                "total=excluded.total, row_hash=excluded.row_hash, "
                "completed_at=excluded.completed_at",
                (
                    batch_key,
                    "final",
                    final.row_count,
                    final.total,
                    final.row_hash,
                    now,
                ),
            )
            self._update_batch(
                batch_key,
                status="confirmed",
                control_status="complete",
                control_complete=1,
                detail_status="complete",
                details_complete=1,
                detail_row_count=final.row_count,
                detail_total=final.total,
                detail_hash=final.row_hash,
                control_total=control_total,
                error=None,
            )
            self._event(
                batch_key,
                "receipt_issued",
                f"receipt={receipt_no};rows={final.row_count};total={final.total}",
            )
        return self._result_from_row(
            self.get_batch(batch_key), message="reconciliation confirmed"
        )

    # ----------------------------------------------------------------- receipt
    def get_receipt(self, batch_key: str) -> Receipt | None:
        row = self._conn.execute(
            "SELECT * FROM receipts WHERE batch_key=?", (batch_key,)
        ).fetchone()
        if row is None:
            return None
        return Receipt(
            batch_key=row["batch_key"],
            display_batch_no=row["display_batch_no"],
            receipt_no=row["receipt_no"],
            control_total=row["control_total"],
            detail_total=row["detail_total"],
            row_count=row["row_count"],
            row_hash=row["row_hash"],
            issued_at=row["issued_at"],
        )

    def _duplicate_result(self, batch_key: str) -> BatchResult:
        receipt = self.get_receipt(batch_key)
        state = self.get_batch(batch_key)
        return self._result_from_row(
            state,
            message="batch already confirmed; receipt not reissued",
            status="duplicate_skipped",
            receipt_no=None if receipt is None else receipt.receipt_no,
        )

    def existing_result(
        self,
        batch_key: str,
        *,
        message: str,
        status: str | None = None,
        receipt_no: str | None = None,
    ) -> BatchResult:
        """Build a result from current state without mutating it."""
        return self._result_from_row(
            self.get_batch(batch_key),
            message=message,
            status=status,
            receipt_no=receipt_no,
        )

    def _result_from_row(
        self,
        state,
        *,
        message: str = "",
        status: str | None = None,
        receipt_no: str | None = None,
    ) -> BatchResult:
        receipt = self.get_receipt(state["batch_key"])
        control_total = state["control_total"]
        return BatchResult(
            batch_key=state["batch_key"],
            display_batch_no=state["display_batch_no"],
            status=status or state["status"],
            ok=(status or state["status"]) == "confirmed",
            detail_total=state["detail_total"],
            row_count=state["detail_row_count"],
            control_total=control_total,
            delta=(
                None if control_total is None else control_total - state["detail_total"]
            ),
            receipt_no=receipt_no or (None if receipt is None else receipt.receipt_no),
            message=message,
            error=state["error"],
            details_complete=bool(state["details_complete"]),
            control_complete=bool(state["control_complete"]),
            staging_row_count=state["detail_row_count"],
            staging_total=state["detail_total"],
        )

    # ------------------------------------------------------------------ verify
    def verify(self, batch_key: str) -> Verification:
        state = self.get_batch(batch_key)
        staging = self.staging_summary(batch_key)
        final = self.final_summary(batch_key)
        receipt = self.get_receipt(batch_key)
        manifest_row = self._conn.execute(
            "SELECT * FROM result_manifests WHERE batch_key=?", (batch_key,)
        ).fetchone()
        checks: dict[str, bool] = {}
        notes: list[str] = []
        checks["batch_exists"] = True
        checks["staging_complete"] = bool(state["details_complete"])
        checks["staging_rows_readable"] = staging.row_count >= 0
        checks["receipt_matches_status"] = (state["status"] == "confirmed") == (
            receipt is not None
        )
        if state["status"] == "confirmed":
            checks["final_matches_staging"] = (
                final.row_count == staging.row_count
                and final.total == staging.total
                and final.row_hash == staging.row_hash
            )
            checks["receipt_matches_final"] = receipt is not None and (
                receipt.row_count == final.row_count
                and receipt.detail_total == final.total
                and receipt.row_hash == final.row_hash
            )
            checks["control_matches_final"] = receipt is not None and (
                receipt.control_total == final.total
            )
        else:
            checks["final_absent"] = final.row_count == 0 and final.total == 0
            checks["receipt_absent"] = receipt is None
        if manifest_row is None:
            checks["manifest_present"] = not state["details_complete"]
        else:
            checks["manifest_present"] = True
            checks["manifest_matches_staging"] = (
                manifest_row["row_count"] == staging.row_count
                and manifest_row["total"] == staging.total
                and manifest_row["row_hash"] == staging.row_hash
            )
        control_split = self._conn.execute(
            "SELECT COUNT(*) FROM control_observations "
            "WHERE expected_batch_key=? AND accepted=1 AND received_batch_key!=?",
            (batch_key, batch_key),
        ).fetchone()[0]
        checks["no_foreign_control_accepted"] = control_split == 0
        checks["display_number_not_used_as_key"] = all(
            row[0] == batch_key
            for row in self._conn.execute(
                "SELECT received_batch_key FROM control_observations "
                "WHERE expected_batch_key=? AND accepted=1",
                (batch_key,),
            )
        )
        if state["status"] == "discrepancy":
            checks["discrepancy_reports_delta"] = (
                state["control_total"] is not None
                and state["control_total"] != staging.total
            )
        ok = all(checks.values())
        if not ok:
            notes = [name for name, value in checks.items() if not value]
        return Verification(
            batch_key=batch_key,
            ok=ok,
            status=state["status"],
            checks=checks,
            receipt_no=None if receipt is None else receipt.receipt_no,
            staging=staging,
            final=final,
            control_total=state["control_total"],
            notes=tuple(notes),
        )

    def events(self, batch_key: str | None = None) -> list[dict]:
        if batch_key is None:
            rows = self._conn.execute("SELECT * FROM events ORDER BY event_id")
        else:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE batch_key=? ORDER BY event_id",
                (batch_key,),
            )
        return [dict(row) for row in rows]

    def control_observations(self, batch_key: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM control_observations "
            "WHERE expected_batch_key=? ORDER BY observation_id",
            (batch_key,),
        )
        return [dict(row) for row in rows]
