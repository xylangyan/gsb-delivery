"""SQLite-backed record index for scoped, streaming reconciliation.

The index is the scale boundary for the "new signing only touches actually
connected records" requirement.  Bulk ingestion writes normalized records once;
a re-run after a signing queries only the affected entity / concept / period
coordinates through indexed columns and reads rows in chunks, so growing an
unrelated archived corpus by ten times does not change the number of records
touched by the scoped reconciliation or its peak memory.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from xbrl.reconcile.model import FactRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    ticket_id TEXT,
    book TEXT,
    qname TEXT,
    namespace TEXT,
    local_name TEXT,
    approved INTEGER,
    period_type TEXT,
    entity TEXT,
    entity_raw TEXT,
    entity_scheme TEXT,
    period_key TEXT,
    period_kind TEXT,
    period_date TEXT,
    period_start TEXT,
    period_end TEXT,
    dimensions_key TEXT,
    unit_key TEXT,
    state TEXT,
    value TEXT,
    decimals INTEGER,
    precision INTEGER,
    duplicate_group TEXT,
    signing_id TEXT,
    submission_kind TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_book ON records(book);
CREATE INDEX IF NOT EXISTS idx_records_entity ON records(entity);
CREATE INDEX IF NOT EXISTS idx_records_qname ON records(qname);
CREATE INDEX IF NOT EXISTS idx_records_period ON records(period_key);
CREATE INDEX IF NOT EXISTS idx_records_ticket ON records(ticket_id);
"""


class RecordIndex:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = str(path) if path is not None else ":memory:"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def upsert(self, record: FactRecord) -> None:
        data = record.to_dict()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO records (
                record_id, ticket_id, book, qname, namespace, local_name, approved,
                period_type, entity, entity_raw, entity_scheme, period_key, period_kind,
                period_date, period_start, period_end, dimensions_key, unit_key, state,
                value, decimals, precision, duplicate_group, signing_id, submission_kind, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.record_id,
                record.source.ticket_id,
                record.source.book,
                record.catalog_qname or record.qname,
                record.namespace,
                record.local_name,
                1 if record.approved else 0,
                record.period_type.value if record.period_type else record.period.kind.value,
                record.real_entity,
                record.entity,
                record.entity_scheme,
                record.period.key,
                record.period.kind.value,
                record.period.date,
                record.period.start,
                record.period.end,
                record.dimensions_key,
                record.unit_key,
                record.state.value,
                str(record.value) if record.value is not None else None,
                record.decimals,
                record.precision,
                record.source.duplicate_group,
                record.source.signing_id,
                record.source.submission_kind,
                json.dumps(data, ensure_ascii=False),
            ),
        )

    def upsert_many(self, records: Sequence[FactRecord]) -> int:
        for record in records:
            self.upsert(record)
        self.conn.commit()
        return len(records)

    def count(self, where: str = "", params: Sequence[Any] = ()) -> int:
        query = "SELECT COUNT(*) FROM records" + (f" WHERE {where}" if where else "")
        return int(self.conn.execute(query, params).fetchone()[0])

    def all_records(self, chunk_size: int = 500) -> Iterator[FactRecord]:
        cursor = self.conn.execute("SELECT payload FROM records ORDER BY record_id")
        while True:
            rows = cursor.fetchmany(chunk_size)
            if not rows:
                break
            for row in rows:
                yield FactRecord.from_dict(json.loads(row["payload"]))

    def scoped(
        self,
        *,
        entities: set[str] | None = None,
        qnames: set[str] | None = None,
        period_keys: set[str] | None = None,
        books: set[str] | None = None,
        ticket_ids: set[str] | None = None,
        chunk_size: int = 500,
    ) -> Iterator[FactRecord]:
        """Yield only rows matching the impact closure filters, in chunks."""
        clauses: list[str] = []
        params: list[Any] = []
        if entities:
            clauses.append(f"entity IN ({','.join('?' for _ in entities)})")
            params.extend(sorted(entities))
        if qnames:
            clauses.append(f"qname IN ({','.join('?' for _ in qnames)})")
            params.extend(sorted(qnames))
        if period_keys:
            clauses.append(f"period_key IN ({','.join('?' for _ in period_keys)})")
            params.extend(sorted(period_keys))
        if books:
            clauses.append(f"book IN ({','.join('?' for _ in books)})")
            params.extend(sorted(books))
        if ticket_ids:
            clauses.append(f"ticket_id IN ({','.join('?' for _ in ticket_ids)})")
            params.extend(sorted(ticket_ids))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self.conn.execute(f"SELECT payload FROM records{where} ORDER BY record_id", params)
        while True:
            rows = cursor.fetchmany(chunk_size)
            if not rows:
                break
            for row in rows:
                yield FactRecord.from_dict(json.loads(row["payload"]))

    def scoped_count(
        self,
        *,
        entities: set[str] | None = None,
        qnames: set[str] | None = None,
        period_keys: set[str] | None = None,
        books: set[str] | None = None,
        ticket_ids: set[str] | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if entities:
            clauses.append(f"entity IN ({','.join('?' for _ in entities)})")
            params.extend(sorted(entities))
        if qnames:
            clauses.append(f"qname IN ({','.join('?' for _ in qnames)})")
            params.extend(sorted(qnames))
        if period_keys:
            clauses.append(f"period_key IN ({','.join('?' for _ in period_keys)})")
            params.extend(sorted(period_keys))
        if books:
            clauses.append(f"book IN ({','.join('?' for _ in books)})")
            params.extend(sorted(books))
        if ticket_ids:
            clauses.append(f"ticket_id IN ({','.join('?' for _ in ticket_ids)})")
            params.extend(sorted(ticket_ids))
        return self.count(" AND ".join(clauses), params)

    def distinct_periods(self) -> dict[str, Any]:
        """Return ``period_key -> PeriodCoord`` for every indexed period."""
        from xbrl.reconcile.model import PeriodCoord, PeriodKind

        result: dict[str, PeriodCoord] = {}
        rows = self.conn.execute(
            "SELECT DISTINCT period_key, period_kind, period_date, period_start, period_end FROM records"
        ).fetchall()
        for row in rows:
            result[row["period_key"]] = PeriodCoord(
                kind=PeriodKind(row["period_kind"]),
                date=row["period_date"],
                start=row["period_start"],
                end=row["period_end"],
            )
        return result

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> RecordIndex:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
