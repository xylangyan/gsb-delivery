"""Indexed evidence store.

The archive is mostly read-only.  Evidence is keyed by ``(bucket, key)`` and
``version_id`` in SQLite, so asking about a handful of objects touches only
those rows even when the archive holds millions.  The schema also keeps packet
hashes and request/response JSON next to every statement, which is what makes
a signed catalog independently re-checkable.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

from .packet import Evidence

_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id   TEXT PRIMARY KEY,
    packet_id     TEXT NOT NULL,
    packet_hash   TEXT NOT NULL,
    machine       TEXT NOT NULL,
    bucket        TEXT NOT NULL,
    key           TEXT NOT NULL,
    kind          TEXT NOT NULL,
    version_id    TEXT NOT NULL,
    etag          TEXT,
    size          INTEGER,
    last_modified TEXT,
    created_low   REAL,
    created_high  REAL,
    observed_low  REAL NOT NULL,
    observed_high REAL NOT NULL,
    is_latest     INTEGER,
    delete_marker INTEGER NOT NULL DEFAULT 0,
    tags          TEXT,
    tags_clear    INTEGER NOT NULL DEFAULT 0,
    request_json  TEXT NOT NULL,
    response_json TEXT NOT NULL,
    clock_json    TEXT NOT NULL,
    status        INTEGER,
    ordinal       INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS evidence_by_object
    ON evidence (bucket, key, observed_low, observed_high);
CREATE INDEX IF NOT EXISTS evidence_by_version
    ON evidence (bucket, key, version_id);
CREATE INDEX IF NOT EXISTS evidence_by_kind
    ON evidence (kind, bucket, key);
CREATE INDEX IF NOT EXISTS evidence_by_packet
    ON evidence (packet_id);

CREATE TABLE IF NOT EXISTS packets (
    packet_order INTEGER PRIMARY KEY AUTOINCREMENT,
    packet_id    TEXT NOT NULL,
    packet_hash  TEXT NOT NULL,
    machine      TEXT NOT NULL,
    body_json    TEXT NOT NULL,
    body_sha256  TEXT NOT NULL,
    UNIQUE (packet_hash)
);

CREATE INDEX IF NOT EXISTS packets_by_id ON packets (packet_id);

CREATE TABLE IF NOT EXISTS subjects (
    bucket TEXT NOT NULL,
    key    TEXT NOT NULL,
    PRIMARY KEY (bucket, key)
);

CREATE TABLE IF NOT EXISTS meta (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_entries (
    digest   TEXT PRIMARY KEY,
    point_low  REAL NOT NULL,
    point_high REAL NOT NULL,
    entry_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_signers (
    digest   TEXT NOT NULL,
    pubkey   TEXT NOT NULL,
    signature TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    PRIMARY KEY (digest, pubkey)
);
"""

_COLUMNS = (
    "evidence_id", "packet_id", "packet_hash", "machine", "bucket", "key",
    "kind", "version_id", "etag", "size", "last_modified", "created_low",
    "created_high", "observed_low", "observed_high", "is_latest",
    "delete_marker", "tags", "tags_clear", "request_json", "response_json",
    "clock_json", "status", "ordinal",
)


class EvidenceStore:
    """SQLite-backed evidence index (or ``:memory:`` for ephemeral runs)."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.executescript(_SCHEMA)
        self._subject_cache: Optional[set[tuple[str, str]]] = None

    @classmethod
    def open(cls, path: str | Path) -> "EvidenceStore":
        """Open an existing store, failing clearly when it is empty."""
        store = cls(path)
        if not store.has_evidence():
            raise ValueError(f"no archive evidence at {path}")
        return store

    def close(self) -> None:
        """Close the database."""
        self.connection.close()

    def __enter__(self) -> "EvidenceStore":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator["EvidenceStore"]:
        """Batch writes in one transaction."""
        with self.connection:
            yield self

    def has_evidence(self) -> bool:
        """Return whether any evidence rows exist."""
        row = self.connection.execute(
            "SELECT 1 FROM evidence LIMIT 1").fetchone()
        return row is not None

    def add_packet(
            self,
            packet_id: str,
            packet_hash: str,
            machine: str,
            body: Any,
    ) -> None:
        """Remember the original packet bytes by hash."""
        import hashlib

        payload = json.dumps(
            body, sort_keys=True, ensure_ascii=False, default=str)
        body_sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        self.connection.execute(
            "INSERT OR IGNORE INTO packets "
            "(packet_id, packet_hash, machine, body_json, body_sha256) "
            "VALUES (?, ?, ?, ?, ?)",
            (packet_id, packet_hash, machine, payload, body_sha),
        )

    def packet(self, packet_hash: str) -> Optional[dict[str, Any]]:
        """Fetch the stored original packet by digest."""
        row = self.connection.execute(
            "SELECT body_json FROM packets WHERE packet_hash = ?",
            (packet_hash,),
        ).fetchone()
        return json.loads(row["body_json"]) if row else None

    def add_evidence(self, rows: Iterable[Evidence]) -> int:
        """Insert evidence rows, returning the number added."""
        added = 0
        for row in rows:
            values = row.to_row()
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO evidence ("
                + ", ".join(_COLUMNS) + ") VALUES ("
                + ", ".join("?" for _ in _COLUMNS) + ")",
                tuple(
                    int(values[name])
                    if name in ("delete_marker", "tags_clear")
                    else values[name]
                    for name in _COLUMNS
                ),
            )
            added += cursor.rowcount
            self.connection.execute(
                "INSERT OR IGNORE INTO subjects (bucket, key) VALUES (?, ?)",
                (row.bucket, row.key),
            )
        if added:
            self._subject_cache = None
        return added

    def subjects(self) -> set[tuple[str, str]]:
        """All ``(bucket, key)`` pairs present in the archive."""
        if self._subject_cache is None:
            self._subject_cache = {
                (row["bucket"], row["key"])
                for row in self.connection.execute(
                    "SELECT bucket, key FROM subjects")
            }
        return self._subject_cache

    def has_subject(self, bucket: str, key: str) -> bool:
        """Cheap existence check used by query planning."""
        row = self.connection.execute(
            "SELECT 1 FROM subjects WHERE bucket = ? AND key = ? "
            "LIMIT 1", (bucket, key),
        ).fetchone()
        return row is not None

    def evidence_for(
            self,
            bucket: str,
            key: str,
            *,
            version_id: Optional[str] = None,
            kinds: Optional[Sequence[str]] = None,
            point: Optional[tuple[float, float]] = None,
            sample: Optional[int] = None,
    ) -> list[Evidence]:
        """Read evidence for one object using the object/version indexes."""
        clauses = ["bucket = ?", "key = ?"]
        params: list[Any] = [bucket, key]
        if version_id is not None:
            clauses.append("version_id = ?")
            params.append(version_id)
        if kinds:
            clauses.append(
                "kind IN (" + ", ".join("?" for _ in kinds) + ")")
            params.extend(kinds)
        if point is not None:
            clauses.append("observed_low <= ? AND observed_high >= ?")
            params.extend([point[1], point[0]])
        sql = (
            "SELECT * FROM evidence WHERE " + " AND ".join(clauses)
            + " ORDER BY observed_low, observed_high, packet_id, ordinal"
        )
        if sample is not None:
            sql += " LIMIT ?"
            params.append(int(sample))
        return [
            _row_to_evidence(row)
            for row in self.connection.execute(sql, params)
        ]

    def evidence_for_packet(self, packet_id: str) -> list[Evidence]:
        """Read all evidence derived from one packet."""
        return [
            _row_to_evidence(row)
            for row in self.connection.execute(
                "SELECT * FROM evidence WHERE packet_id = ? "
                "ORDER BY ordinal", (packet_id,),
            )
        ]

    def packets(self) -> list[dict[str, Any]]:
        """All stored packets, in insertion order."""
        return [
            json.loads(row["body_json"])
            for row in self.connection.execute(
                "SELECT body_json FROM packets ORDER BY packet_order")
        ]

    def set_meta(self, name: str, value: Any) -> None:
        """Store a metadata value as canonical JSON."""
        self.connection.execute(
            "INSERT OR REPLACE INTO meta (name, value) VALUES (?, ?)",
            (name, json.dumps(value, sort_keys=True, default=str),
             ),
        )

    def get_meta(self, name: str, default: Any = None) -> Any:
        """Read a metadata value."""
        row = self.connection.execute(
            "SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return json.loads(row["value"]) if row else default


def _row_to_evidence(row: sqlite3.Row) -> Evidence:
    from .packet import Body  # local import avoids a cycle at module load

    return Evidence(
        evidence_id=row["evidence_id"],
        packet_id=row["packet_id"],
        packet_hash=row["packet_hash"],
        machine=row["machine"],
        bucket=row["bucket"],
        key=row["key"],
        kind=row["kind"],
        version_id=row["version_id"] or "",
        body=Body(row["etag"], row["size"], row["last_modified"]),
        created_low=row["created_low"],
        created_high=row["created_high"],
        observed_low=row["observed_low"],
        observed_high=row["observed_high"],
        is_latest=(
            None if row["is_latest"] is None else bool(row["is_latest"])
        ),
        delete_marker=bool(row["delete_marker"]),
        tags=json.loads(row["tags"]) if row["tags"] is not None else None,
        tags_clear=bool(row["tags_clear"]),
        request=json.loads(row["request_json"]),
        response=json.loads(row["response_json"]),
        clock=json.loads(row["clock_json"]),
        status=row["status"],
        ordinal=row["ordinal"],
    )
