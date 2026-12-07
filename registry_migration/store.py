"""Native reopenable SQLite index stores, one file per reading end.

Each store is a self-describing SQLite database.  It keeps every archive
version so old revisions stay reopenable and re-checkable, the URL equality
keys with their queryable components, the actual member registrations of
each key, the single published entry for clean keys, and the conflict
records for keys whose members confirm different real files.

The database file itself is the deliverable index: it can be reopened with
the standard ``sqlite3`` CLI, any SQLite driver, or this package's query
helpers.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from yarl import __version__ as yarl_version

from .model import ReaderMode, Registration, VersionState
from .reading import ClassifiedGroup

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS versions (
    seq                INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id         TEXT NOT NULL UNIQUE,
    label              TEXT NOT NULL,
    parent_version_id  TEXT,
    origin             TEXT NOT NULL,
    revision_json      TEXT,
    note               TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    active_count       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS registrations (
    version_id  TEXT NOT NULL,
    reg_id      TEXT NOT NULL,
    uri_text    TEXT NOT NULL,
    file_no     TEXT NOT NULL,
    segment_id  TEXT NOT NULL,
    line_no     INTEGER NOT NULL,
    ordinal     INTEGER NOT NULL,
    PRIMARY KEY (version_id, reg_id)
);

CREATE TABLE IF NOT EXISTS keys (
    key_signature TEXT PRIMARY KEY,
    mode          TEXT NOT NULL,
    key_text      TEXT NOT NULL,
    scheme        TEXT NOT NULL,
    netloc        TEXT NOT NULL,
    path          TEXT NOT NULL,
    query         TEXT NOT NULL,
    fragment      TEXT NOT NULL,
    empty_flag    INTEGER NOT NULL,
    first_version_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS key_members (
    version_id    TEXT NOT NULL,
    key_signature TEXT NOT NULL,
    reg_id        TEXT NOT NULL,
    ordinal       INTEGER NOT NULL,
    segment_id    TEXT NOT NULL,
    line_no       INTEGER NOT NULL,
    file_no       TEXT NOT NULL,
    uri_text      TEXT NOT NULL,
    PRIMARY KEY (version_id, key_signature, reg_id)
);

CREATE TABLE IF NOT EXISTS entries (
    version_id           TEXT NOT NULL,
    key_signature        TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('clean', 'conflict')),
    file_no              TEXT,
    member_count         INTEGER NOT NULL,
    member_reg_ids_json  TEXT NOT NULL,
    distinct_file_nos_json TEXT NOT NULL,
    PRIMARY KEY (version_id, key_signature)
);

CREATE TABLE IF NOT EXISTS conflicts (
    conflict_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id           TEXT NOT NULL,
    key_signature        TEXT NOT NULL,
    key_text             TEXT NOT NULL,
    distinct_file_nos_json TEXT NOT NULL,
    sides_json           TEXT NOT NULL,
    conflict_reg_ids_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segment_cache (
    segment_id    TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    mode          TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    computed_at   TEXT NOT NULL,
    PRIMARY KEY (segment_id, content_hash, mode)
);

CREATE INDEX IF NOT EXISTS idx_registrations_version ON registrations(version_id);
CREATE INDEX IF NOT EXISTS idx_members_version_reg ON key_members(version_id, reg_id);
CREATE INDEX IF NOT EXISTS idx_conflicts_version ON conflicts(version_id);

CREATE VIEW IF NOT EXISTS current_entries AS
SELECT e.version_id, e.key_signature, k.key_text, e.status, e.file_no,
       e.member_count, e.member_reg_ids_json, e.distinct_file_nos_json
FROM entries e JOIN keys k ON k.key_signature = e.key_signature
WHERE e.version_id = (SELECT value FROM meta WHERE key = 'current_version_id');

CREATE VIEW IF NOT EXISTS current_conflicts AS
SELECT c.version_id, c.key_signature, c.key_text, c.distinct_file_nos_json,
       c.sides_json, c.conflict_reg_ids_json
FROM conflicts c
WHERE c.version_id = (SELECT value FROM meta WHERE key = 'current_version_id');
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class IndexStore:
    """A mode-specific SQLite index file."""

    def __init__(
        self,
        path: str | Path,
        mode: ReaderMode | str,
        *,
        create: bool = True,
        tool_version: str = "1.0.0",
    ) -> None:
        self.path = Path(path)
        self.mode = ReaderMode(mode) if not isinstance(mode, ReaderMode) else mode
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if create:
            self._conn.executescript(SCHEMA_SQL)
            self.set_meta("mode", self.mode.value)
            self.set_meta(
                "reader",
                "yarl.URL default (WHATWG)"
                if self.mode is ReaderMode.WHATWG
                else "yarl.URL(mode='rfc') (RFC 3986)",
            )
            self.set_meta("yarl_version", yarl_version)
            self.set_meta("tool_version", tool_version)
            self._conn.commit()
        else:
            stored_mode = self.get_meta("mode")
            if stored_mode is not None and stored_mode != self.mode.value:
                raise ValueError(
                    f"index {self.path} is stored as mode={stored_mode!r}, "
                    f"cannot open as {self.mode.value!r}"
                )

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "IndexStore":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return default if row is None else str(row["value"])

    def meta_all(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT key, value FROM meta").fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def commit(self) -> None:
        self._conn.commit()

    def integrity_check(self) -> str:
        row = self._conn.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "unknown"

    def snapshot_to(self, dest: str | Path) -> None:
        """Write a consistent single-file copy of this database."""

        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(str(dest_path))
        try:
            self._conn.backup(target)
        finally:
            target.close()

    # -- versions -----------------------------------------------------------

    def record_version(
        self, state: VersionState, *, created_at: str | None = None
    ) -> None:
        created = created_at or utc_now_iso()
        revision_json = None
        note = ""
        origin = state.origin
        if state.revision is not None:
            revision_json = json_dumps(
                {
                    "version_id": state.revision.version_id,
                    "label": state.revision.label,
                    "note": state.revision.note,
                    "delete": list(state.revision.delete),
                    "replace": [
                        {
                            "reg_id": r.reg_id,
                            "uri_text": r.uri_text,
                            "file_no": r.file_no,
                            "segment_id": r.segment_id,
                        }
                        for r in state.revision.replace
                    ],
                }
            )
            note = state.revision.note
        self._conn.execute(
            "INSERT INTO versions(version_id, label, parent_version_id, origin, "
            "revision_json, note, created_at, active_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(version_id) DO UPDATE SET label=excluded.label, "
            "parent_version_id=excluded.parent_version_id, origin=excluded.origin, "
            "revision_json=excluded.revision_json, note=excluded.note, "
            "created_at=excluded.created_at, active_count=excluded.active_count",
            (
                state.version_id,
                state.label,
                state.parent_version_id,
                origin,
                revision_json,
                note,
                created,
                len(state.records),
            ),
        )

    def list_versions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM versions ORDER BY seq").fetchall()
        return [dict(row) for row in rows]

    def current_version_id(self) -> str | None:
        return self.get_meta("current_version_id")

    def set_current_version(self, version_id: str) -> None:
        self.set_meta("current_version_id", version_id)

    # -- version index writing ---------------------------------------------

    def write_version_index(
        self,
        state: VersionState,
        classified: list[ClassifiedGroup],
    ) -> None:
        """Replace all index rows for one version (idempotent rebuild)."""

        version_id = state.version_id
        with self._conn:  # transaction
            self._conn.execute(
                "DELETE FROM key_members WHERE version_id = ?", (version_id,)
            )
            self._conn.execute(
                "DELETE FROM entries WHERE version_id = ?", (version_id,)
            )
            self._conn.execute(
                "DELETE FROM conflicts WHERE version_id = ?", (version_id,)
            )
            self._conn.execute(
                "DELETE FROM registrations WHERE version_id = ?", (version_id,)
            )

            for record in sorted(state.records.values(), key=lambda r: r.ordinal):
                self._conn.execute(
                    "INSERT INTO registrations(version_id, reg_id, uri_text, file_no, "
                    "segment_id, line_no, ordinal) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        version_id,
                        record.reg_id,
                        record.uri_text,
                        record.file_no,
                        record.segment_id,
                        record.line_no,
                        record.ordinal,
                    ),
                )

            for group in classified:
                view = group.view
                self._conn.execute(
                    "INSERT OR IGNORE INTO keys(key_signature, mode, key_text, scheme, "
                    "netloc, path, query, fragment, empty_flag, first_version_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        view.signature,
                        self.mode.value,
                        view.key_text,
                        view.scheme,
                        view.netloc,
                        view.path,
                        view.query,
                        view.fragment,
                        view.empty_flag,
                        version_id,
                    ),
                )
                member_ids: list[str] = []
                for member in sorted(group.members, key=lambda r: r.ordinal):
                    member_ids.append(member.reg_id)
                    self._conn.execute(
                        "INSERT INTO key_members(version_id, key_signature, reg_id, ordinal, "
                        "segment_id, line_no, file_no, uri_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            version_id,
                            view.signature,
                            member.reg_id,
                            member.ordinal,
                            member.segment_id,
                            member.line_no,
                            member.file_no,
                            member.uri_text,
                        ),
                    )
                distinct = group.file_nos
                status = "clean" if len(distinct) == 1 else "conflict"
                self._conn.execute(
                    "INSERT INTO entries(version_id, key_signature, status, file_no, "
                    "member_count, member_reg_ids_json, distinct_file_nos_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        version_id,
                        view.signature,
                        status,
                        distinct[0] if status == "clean" else None,
                        len(member_ids),
                        json_dumps(member_ids),
                        json_dumps(distinct),
                    ),
                )
                if status == "conflict":
                    sides = [
                        {"file_no": file_no, "reg_ids": [m.reg_id for m in members]}
                        for file_no, members in group.sides()
                    ]
                    self._conn.execute(
                        "INSERT INTO conflicts(version_id, key_signature, key_text, "
                        "distinct_file_nos_json, sides_json, conflict_reg_ids_json) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            version_id,
                            view.signature,
                            view.key_text,
                            json_dumps(distinct),
                            json_dumps(sides),
                            json_dumps(member_ids),
                        ),
                    )

    # -- segment cache (incremental revision support) -----------------------

    def get_segment_payload(
        self, segment_id: str, content_hash: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT payload_json FROM segment_cache WHERE segment_id = ? "
            "AND content_hash = ? AND mode = ?",
            (segment_id, content_hash, self.mode.value),
        ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def put_segment_payload(
        self,
        segment_id: str,
        content_hash: str,
        payload: dict[str, Any],
        *,
        created_at: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO segment_cache(segment_id, content_hash, mode, payload_json, computed_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(segment_id, content_hash, mode) "
            "DO UPDATE SET payload_json = excluded.payload_json, computed_at = excluded.computed_at",
            (
                segment_id,
                content_hash,
                self.mode.value,
                json_dumps(payload),
                created_at or utc_now_iso(),
            ),
        )
        self._conn.commit()

    def cached_segment_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM segment_cache WHERE mode = ?", (self.mode.value,)
        ).fetchone()
        return int(row["n"])

    # -- read queries -------------------------------------------------------

    def load_registrations(self, version_id: str) -> list[Registration]:
        rows = self._conn.execute(
            "SELECT * FROM registrations WHERE version_id = ? ORDER BY ordinal, reg_id",
            (version_id,),
        ).fetchall()
        return [
            Registration(
                reg_id=row["reg_id"],
                uri_text=row["uri_text"],
                file_no=row["file_no"],
                segment_id=row["segment_id"],
                line_no=row["line_no"],
                ordinal=row["ordinal"],
            )
            for row in rows
        ]

    def load_groups(self, version_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT k.key_signature, k.key_text, k.scheme, k.netloc, k.path, k.query, "
            "k.fragment, k.empty_flag, e.status, e.file_no AS entry_file_no, "
            "e.member_count, e.member_reg_ids_json, e.distinct_file_nos_json "
            "FROM keys k JOIN entries e ON e.key_signature = k.key_signature "
            "WHERE e.version_id = ? ORDER BY k.key_text, k.key_signature",
            (version_id,),
        ).fetchall()
        groups: list[dict[str, Any]] = []
        for row in rows:
            member_rows = self._conn.execute(
                "SELECT reg_id, ordinal, segment_id, line_no, file_no, uri_text "
                "FROM key_members WHERE version_id = ? AND key_signature = ? "
                "ORDER BY ordinal, reg_id",
                (version_id, row["key_signature"]),
            ).fetchall()
            members = [dict(m) for m in member_rows]
            groups.append(
                {
                    "signature": row["key_signature"],
                    "key_text": row["key_text"],
                    "components": {
                        "scheme": row["scheme"],
                        "netloc": row["netloc"],
                        "path": row["path"],
                        "query": row["query"],
                        "fragment": row["fragment"],
                        "empty_flag": row["empty_flag"],
                    },
                    "status": row["status"],
                    "file_no": row["entry_file_no"],
                    "member_count": row["member_count"],
                    "member_reg_ids": json.loads(row["member_reg_ids_json"]),
                    "distinct_file_nos": json.loads(row["distinct_file_nos_json"]),
                    "members": members,
                }
            )
        return groups

    def load_conflicts(self, version_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM conflicts WHERE version_id = ? ORDER BY conflict_id",
            (version_id,),
        ).fetchall()
        return [
            {
                "key_signature": row["key_signature"],
                "key_text": row["key_text"],
                "distinct_file_nos": json.loads(row["distinct_file_nos_json"]),
                "sides": json.loads(row["sides_json"]),
                "conflict_reg_ids": json.loads(row["conflict_reg_ids_json"]),
            }
            for row in rows
        ]
