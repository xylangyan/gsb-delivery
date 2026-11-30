"""Persistent state for the archive.

SQLite stores only indexes and watermarks.  Report bytes live in
content-addressed files and volume bytes live in immutable volume files, so a
large report is never loaded into memory as a whole.
"""

from __future__ import annotations

import base64
import json
import math
import os
import sqlite3
from typing import Any

from .errors import ArchiveCorruptError

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stations (
    name TEXT PRIMARY KEY,
    ordinal INTEGER NOT NULL UNIQUE,
    confirm_to TEXT,
    stream_length INTEGER NOT NULL DEFAULT 0,
    batch_count INTEGER NOT NULL DEFAULT 0,
    report_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    station TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    length INTEGER NOT NULL,
    report_count INTEGER NOT NULL,
    item_count INTEGER NOT NULL,
    accepted INTEGER NOT NULL,
    confirm_to TEXT
);

CREATE TABLE IF NOT EXISTS reports (
    sha256 TEXT PRIMARY KEY,
    length INTEGER NOT NULL,
    header_length INTEGER NOT NULL,
    item_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    station TEXT NOT NULL,
    id_json TEXT NOT NULL,
    id_sort TEXT NOT NULL,
    time_json TEXT NOT NULL,
    time_num NUMERIC,
    original_start INTEGER NOT NULL,
    original_length INTEGER NOT NULL,
    batch_start INTEGER NOT NULL,
    batch_length INTEGER NOT NULL,
    stream_start INTEGER NOT NULL,
    stream_length INTEGER NOT NULL,
    report_sha256 TEXT NOT NULL,
    report_length INTEGER NOT NULL,
    report_index INTEGER NOT NULL,
    item_index INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    raw_length INTEGER NOT NULL,
    batch_sha256 TEXT NOT NULL,
    volume_id INTEGER,
    volume_start INTEGER,
    volume_length INTEGER,
    PRIMARY KEY (station, id_json)
);

CREATE INDEX IF NOT EXISTS entries_pending
    ON entries (volume_id, time_num);
CREATE INDEX IF NOT EXISTS entries_volume
    ON entries (volume_id, volume_start);

CREATE TABLE IF NOT EXISTS volumes (
    volume_id INTEGER PRIMARY KEY,
    seal_time TEXT NOT NULL,
    path TEXT NOT NULL,
    manifest_path TEXT NOT NULL,
    size INTEGER NOT NULL,
    header_length INTEGER NOT NULL,
    member_count INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def encode_value(value: Any) -> str:
    """Encode a tag-preserving scalar as canonical JSON."""

    if isinstance(value, bool):
        raise TypeError("booleans are not valid archive scalar values")
    if isinstance(value, int):
        tagged = {"t": "i", "v": str(value)}
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite floats are not valid archive values")
        tagged = {"t": "f", "v": value.hex()}
    elif isinstance(value, str):
        tagged = {"t": "s", "v": value}
    elif isinstance(value, bytes):
        tagged = {"t": "b", "v": base64.b64encode(value).decode("ascii")}
    else:
        raise TypeError(f"unsupported archive scalar: {type(value).__name__}")
    return json.dumps(tagged, sort_keys=True, separators=(",", ":"))


def decode_value(text: str) -> Any:
    tagged = json.loads(text)
    kind = tagged["t"]
    raw = tagged["v"]
    if kind == "i":
        return int(raw)
    if kind == "f":
        return float.fromhex(raw)
    if kind == "s":
        return raw
    if kind == "b":
        return base64.b64decode(raw)
    raise ArchiveCorruptError(f"unknown encoded value type {kind!r}")


def id_sort_key(value: Any) -> tuple:
    """A deterministic total order for original ids.

    Ids in one station normally share a type.  The type rank still makes a
    mixed stream deterministic instead of raising at seal time.
    """

    if isinstance(value, int) and not isinstance(value, bool):
        return (0, value, b"")
    if isinstance(value, str):
        return (1, 0, value.encode("utf-8"))
    if isinstance(value, bytes):
        return (2, 0, value)
    raise TypeError(f"unsupported original id: {type(value).__name__}")


def time_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("time must be an integer or float")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("time must be finite")
    return float(value)


def time_db_value(value: Any):
    """Store exact ints as ints; SQLite INTEGER is 64-bit.

    Float times are kept as floats.  Values outside SQLite's range fall back to
    NULL in the numeric index column; ordering always uses the exact encoded
    value in Python, so this column is only a convenience index.
    """

    if isinstance(value, int):
        return value if -(2**63) <= value < 2**63 else None
    return float(value) if math.isfinite(float(value)) else None


class StateStore:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = FULL")
        self.conn.executescript(_SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def transaction(self):
        return _Transaction(self.conn)

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def require_schema(self) -> None:
        version = self.get_meta("schema_version")
        if version is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        elif int(version) != SCHEMA_VERSION:
            raise ArchiveCorruptError(
                f"unsupported archive schema {version}; expected {SCHEMA_VERSION}"
            )


class _Transaction:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.depth = 0

    def __enter__(self):
        if self.depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.depth -= 1
        if self.depth == 0:
            if exc_type is None:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("ROLLBACK")
        return False
