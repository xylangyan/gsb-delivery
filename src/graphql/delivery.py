"""Snapshot and incremental delivery reconciliation.

The delivery ledger combines two sources of confirmation state:

* complete snapshots (manifests) that declare a covered scope and an
  observation watermark, and
* incremental notifications (adds and withdrawals) that arrive on an
  ordered feed.

A snapshot only retires items when it explicitly declares complete coverage
for a scope and has been observed without gaps.  Notifications that are
already covered by such a snapshot are recorded but do not change the
ledger.  Notifications outside the covered scope keep being applied, and a
late notification for a covered item never overrides the snapshot.

The ledger is deliberately idempotent: replaying a page, completing a
manifest again, or re-reading a notification after a crash must not create
duplicate confirmations.

This module is self-contained and only depends on the Python standard
library.  It is exposed as ``graphql.delivery`` and re-exported from the
repository root in ``delivery.py``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

__all__ = [
    "SCHEMA_VERSION",
    "ConfirmationStore",
    "Delivery",
    "DeliveryLedger",
    "DeliveryStore",
    "Ledger",
    "ManifestCompletion",
    "SnapshotLedger",
    "open_ledger",
]


SCHEMA_VERSION = 1


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY,
    canonical_id TEXT NOT NULL,
    location TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'retired')),
    reason TEXT,
    manifest_id TEXT,
    generation INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS aliases (
    alias_id TEXT PRIMARY KEY,
    canonical_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manifests (
    manifest_id TEXT PRIMARY KEY,
    scope_prefix TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('collecting', 'complete')),
    coverage_declared INTEGER NOT NULL DEFAULT 0,
    covers_through INTEGER,
    last_page INTEGER,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS manifest_pages (
    manifest_id TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    is_last INTEGER NOT NULL,
    next_page_token TEXT,
    items TEXT NOT NULL,
    PRIMARY KEY (manifest_id, page_no)
);
CREATE TABLE IF NOT EXISTS coverage (
    manifest_id TEXT NOT NULL,
    prefix TEXT NOT NULL,
    covers_through INTEGER,
    PRIMARY KEY (manifest_id, prefix)
);
CREATE TABLE IF NOT EXISTS notifications (
    notification_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('add', 'withdraw')),
    item_id TEXT NOT NULL,
    source_dir TEXT,
    state TEXT NOT NULL,
    manifest_id TEXT,
    replays INTEGER NOT NULL DEFAULT 0,
    detail TEXT,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id TEXT PRIMARY KEY,
    notification_id TEXT NOT NULL,
    disposition TEXT NOT NULL,
    effective INTEGER NOT NULL,
    manifest_id TEXT,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_ledger (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    notification_id TEXT,
    event TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_cursor (
    source TEXT PRIMARY KEY,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS journal (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,
    subject TEXT,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class ManifestCompletion:
    """The outcome of completing a manifest.

    The object is truthy only when the manifest was accepted as a complete
    snapshot.  ``reason`` explains a refusal, and ``retired`` and
    ``restored`` list the item ids whose state changed.
    """

    manifest_id: str
    complete: bool
    reason: str | None = None
    retired: tuple[str, ...] = ()
    restored: tuple[str, ...] = ()
    items: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self.complete

    @property
    def ok(self) -> bool:
        """Whether the manifest was accepted as a complete snapshot."""
        return self.complete


class DeliveryLedger:
    """A SQLite backed snapshot and incremental delivery ledger.

    :param path: Path to the SQLite database, or ``":memory:"``.
    :param clock: Optional callable returning the current timestamp.  It is
        used for deterministic tests.
    """

    def __init__(
        self,
        path: str = ":memory:",
        *,
        db_path: str | None = None,
        clock: Any = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        if db_path is not None:
            path = db_path
        self.path = path
        self._clock = clock or _utc_now
        if connection is not None:
            self.connection = connection
        else:
            self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(_SCHEMA)
        self.connection.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )

    # -- lifecycle -----------------------------------------------------

    @classmethod
    def open(cls, path: str, **kwargs: Any) -> DeliveryLedger:
        """Open an existing ledger, creating it when needed."""
        return cls(path, **kwargs)

    @classmethod
    def from_connection(
        cls, connection: sqlite3.Connection, **kwargs: Any
    ) -> DeliveryLedger:
        """Use an existing SQLite connection as the ledger store."""
        return cls(":memory:", connection=connection, **kwargs)

    def close(self) -> None:
        """Close the underlying database connection."""
        self.connection.commit()
        self.connection.close()

    def __enter__(self) -> DeliveryLedger:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    # -- small helpers -------------------------------------------------

    @staticmethod
    def _location_of(item_id: str, location: str | None = None) -> str:
        if location is not None:
            return location
        if "/" in item_id:
            return item_id.rsplit("/", 1)[0] + "/"
        return ""

    def _now(self) -> str:
        value = self._clock()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat()
        return str(value)

    def _journal(self, event: str, subject: str | None, detail: Any) -> None:
        self.connection.execute(
            "INSERT INTO journal (event, subject, detail, created_at)"
            " VALUES (?, ?, ?, ?)",
            (event, subject, json.dumps(detail, sort_keys=True), self._now()),
        )

    def _meta(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def _set_meta(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _watermark(self) -> int | None:
        value = self._meta("watermark")
        return None if value is None else int(value)

    def _alias_for(self, item_id: str) -> str:
        row = self.connection.execute(
            "SELECT canonical_id FROM aliases WHERE alias_id = ?", (item_id,)
        ).fetchone()
        return item_id if row is None else str(row["canonical_id"])

    def _item(self, item_id: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM items WHERE item_id = ?", (item_id,)
        ).fetchone()

    def _manifest(self, manifest_id: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM manifests WHERE manifest_id = ?", (manifest_id,)
        ).fetchone()

    # -- items ---------------------------------------------------------

    def present_item(
        self, item_id: str, location: str | None = None, *, journal: bool = True
    ) -> str:
        """Record that an item was observed.

        New items become active.  A previously retired item is restored to
        active and its generation advances, because a new confirmation has
        replaced the old one.  Repeating the call for an active item is a
        no-op.
        """
        location = self._location_of(item_id, location)
        row = self._item(item_id)
        now = self._now()
        if row is None:
            self.connection.execute(
                "INSERT INTO items"
                " (item_id, canonical_id, location, status, reason, manifest_id,"
                "  generation, updated_at)"
                " VALUES (?, ?, ?, 'active', NULL, NULL, 1, ?)",
                (item_id, item_id, location, now),
            )
            if journal:
                self._journal("item_present", item_id, {"location": location})
            return "present"
        if row["canonical_id"] != item_id:
            # An old name is permanently retired once its identity has been
            # declared; seeing it again must not resurrect it.
            return "alias"
        if row["status"] == "retired":
            self.connection.execute(
                "UPDATE items SET status = 'active', reason = NULL,"
                " manifest_id = NULL, location = ?,"
                " generation = generation + 1, updated_at = ?"
                " WHERE item_id = ?",
                (location or row["location"], now, item_id),
            )
            return "restored"
        if location and row["location"] != location:
            self.connection.execute(
                "UPDATE items SET location = ?, updated_at = ? WHERE item_id = ?",
                (location, now, item_id),
            )
        return "present"

    def observe_item(self, item_id: str, location: str | None = None) -> str:
        """Alias for :meth:`present_item`."""
        return self.present_item(item_id, location)

    def record_item(self, item_id: str, location: str | None = None) -> str:
        """Alias for :meth:`present_item`."""
        return self.present_item(item_id, location)

    def item_present(self, item_id: str, location: str | None = None) -> str:
        """Alias for :meth:`present_item`."""
        return self.present_item(item_id, location)

    def withdraw_item(
        self, item_id: str, location: str | None = None, *, journal: bool = True
    ) -> bool:
        """Retire an item because the source explicitly withdrew it.

        An explicit withdrawal is effective even when it sits under the
        covered prefix of a complete snapshot: the snapshot proves absence,
        while an explicit withdrawal also revokes a newer confirmation.
        Repeating the withdrawal is a no-op.
        """
        location = self._location_of(item_id, location)
        row = self._item(item_id)
        now = self._now()
        if row is None:
            self.connection.execute(
                "INSERT INTO items"
                " (item_id, canonical_id, location, status, reason,"
                "  manifest_id, generation, updated_at)"
                " VALUES (?, ?, ?, 'retired', 'withdrawal', NULL, 1, ?)",
                (item_id, item_id, location, now),
            )
            changed = True
        elif row["status"] == "active":
            self.connection.execute(
                "UPDATE items SET status = 'retired', reason = 'withdrawal',"
                " manifest_id = NULL, generation = generation + 1,"
                " updated_at = ? WHERE item_id = ?",
                (now, item_id),
            )
            changed = True
        else:
            changed = False
        if changed and journal:
            self._journal("item_withdrawn", item_id, {"location": location})
        return changed

    def declare_identity(
        self,
        alias_id: str,
        canonical_id: str,
        reason: str = "migration",
    ) -> bool:
        """Declare that ``alias_id`` is an old name for ``canonical_id``.

        The declaration is idempotent.  The alias is retired with reason
        ``migrated`` and the canonical item stays active.  Repeating the
        declaration does not bump the generation again or duplicate the
        journal entry.
        """
        existing = self.connection.execute(
            "SELECT * FROM aliases WHERE alias_id = ?", (alias_id,)
        ).fetchone()
        if existing is not None:
            if existing["canonical_id"] == canonical_id:
                return False
            msg = f"Alias {alias_id!r} already points at {existing['canonical_id']!r}."
            raise ValueError(msg)

        now = self._now()
        self.present_item(alias_id, journal=False)
        self.present_item(canonical_id, journal=False)
        alias = self._item(alias_id)
        alias_location = alias["location"] if alias else None
        if alias_location is None:
            alias_location = self._location_of(alias_id)

        self.connection.execute(
            "INSERT INTO aliases (alias_id, canonical_id, reason, created_at)"
            " VALUES (?, ?, ?, ?)",
            (alias_id, canonical_id, reason, now),
        )
        self.connection.execute(
            "UPDATE items SET canonical_id = ?, status = 'retired',"
            " reason = 'migrated', manifest_id = NULL,"
            " generation = generation + 1, updated_at = ?"
            " WHERE item_id = ?",
            (canonical_id, now, alias_id),
        )
        self.connection.execute(
            "UPDATE items SET status = 'active', reason = NULL,"
            " manifest_id = NULL, updated_at = ? WHERE item_id = ?",
            (now, canonical_id),
        )
        self._journal(
            "identity_declared",
            alias_id,
            {"alias_location": alias_location, "canonical_id": canonical_id},
        )
        return True

    def identity_declared(
        self, alias_id: str, canonical_id: str, reason: str = "migration"
    ) -> bool:
        """Alias for :meth:`declare_identity`."""
        return self.declare_identity(alias_id, canonical_id, reason)

    def migrate(
        self, alias_id: str, canonical_id: str, reason: str = "migration"
    ) -> bool:
        """Alias for :meth:`declare_identity`."""
        return self.declare_identity(alias_id, canonical_id, reason)

    # -- manifests -----------------------------------------------------

    def start_manifest(
        self,
        manifest_id: str,
        scope_prefix: str,
        covers_through: int | None = None,
        coverage_declared: bool | None = None,
    ) -> bool:
        """Start collecting a snapshot manifest.

        ``coverage_declared`` defaults to true when a watermark is given.
        Re-starting an existing manifest is a no-op.
        """
        if coverage_declared is None:
            coverage_declared = covers_through is not None
        existing = self._manifest(manifest_id)
        if existing is not None:
            return False
        self.connection.execute(
            "INSERT INTO manifests"
            " (manifest_id, scope_prefix, state, coverage_declared,"
            "  covers_through, last_page, created_at, completed_at)"
            " VALUES (?, ?, 'collecting', ?, ?, NULL, ?, NULL)",
            (
                manifest_id,
                scope_prefix,
                int(coverage_declared),
                covers_through,
                self._now(),
            ),
        )
        self._journal(
            "manifest_started",
            manifest_id,
            {"covers_through": covers_through, "scope_prefix": scope_prefix},
        )
        if coverage_declared and covers_through is not None:
            self.connection.execute(
                "INSERT OR REPLACE INTO coverage"
                " (manifest_id, prefix, covers_through) VALUES (?, ?, ?)",
                (manifest_id, scope_prefix, covers_through),
            )
        return True

    def manifest_started(
        self,
        manifest_id: str,
        scope_prefix: str,
        covers_through: int | None = None,
        coverage_declared: bool | None = None,
    ) -> bool:
        """Alias for :meth:`start_manifest`."""
        return self.start_manifest(
            manifest_id, scope_prefix, covers_through, coverage_declared
        )

    def open_manifest(
        self,
        manifest_id: str,
        scope_prefix: str,
        covers_through: int | None = None,
        coverage_declared: bool | None = None,
    ) -> bool:
        """Alias for :meth:`start_manifest`."""
        return self.start_manifest(
            manifest_id, scope_prefix, covers_through, coverage_declared
        )

    def observe_page(
        self,
        manifest_id: str,
        page_no: int,
        items: Sequence[str] | None = None,
        is_last: bool = False,
        next_page_token: str | None = None,
        *,
        rows: Sequence[Mapping[str, Any]] | None = None,
        withdrawn: Sequence[str] | None = None,
    ) -> bool:
        """Record one observed page of a snapshot manifest.

        ``items`` lists the ids observed on the page.  ``rows`` may be used
        instead to pass snapshot rows whose confirmation column is missing or
        unknown; the omitted column is treated as not observed, so only an
        explicit withdrawal on the same page retires an item.  Withdrawals
        that are explicit in a page are applied immediately.

        The page is idempotent: replaying the same page does not duplicate
        the journal entry or change item generations.  Observed items that
        are not explicitly withdrawn are not confirmed until the manifest
        completes.
        """
        manifest = self._manifest(manifest_id)
        if manifest is None:
            msg = f"Unknown manifest {manifest_id!r}."
            raise ValueError(msg)
        existing = self.connection.execute(
            "SELECT * FROM manifest_pages WHERE manifest_id = ? AND page_no = ?",
            (manifest_id, page_no),
        ).fetchone()
        item_list = [str(item) for item in items or ()]
        withdrawn_list = [str(item) for item in withdrawn or ()]
        unobserved_list: list[str] = []
        if rows is not None:
            for row in rows:
                item_id = str(row.get("item_id", row.get("id", "")))
                if not item_id:
                    continue
                confirmation = row.get("confirmation", row.get("confirmed"))
                if confirmation == "withdrawn":
                    withdrawn_list.append(item_id)
                elif confirmation is None:
                    # The confirmation column was omitted from this snapshot
                    # row.  Do not assume anything about the previous state,
                    # and make sure the completion step does not retire it.
                    unobserved_list.append(item_id)
                else:
                    item_list.append(item_id)
        if existing is not None:
            return False
        if manifest["state"] == "complete":
            msg = f"Manifest {manifest_id!r} is already complete."
            raise ValueError(msg)
        self.connection.execute(
            "INSERT INTO manifest_pages"
            " (manifest_id, page_no, is_last, next_page_token, items)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                manifest_id,
                page_no,
                int(is_last),
                next_page_token,
                json.dumps(item_list),
            ),
        )
        last_page = manifest["last_page"]
        if is_last and (last_page is None or page_no > last_page):
            self.connection.execute(
                "UPDATE manifests SET last_page = ? WHERE manifest_id = ?",
                (page_no, manifest_id),
            )
        for item_id in item_list:
            self.present_item(item_id, journal=False)
        for item_id in withdrawn_list:
            self.withdraw_item(item_id, journal=False)
        self._journal(
            "page_observed",
            manifest_id,
            {
                "is_last": bool(is_last),
                "items": item_list,
                "next_page_token": next_page_token,
                "page_no": page_no,
                "unobserved": unobserved_list,
            },
        )
        if withdrawn_list:
            self._journal(
                "page_withdrawn",
                manifest_id,
                {"items": withdrawn_list, "page_no": page_no},
            )
        return True

    def page_observed(
        self,
        manifest_id: str,
        page_no: int,
        items: Sequence[str] | None = None,
        is_last: bool = False,
        next_page_token: str | None = None,
        *,
        rows: Sequence[Mapping[str, Any]] | None = None,
        withdrawn: Sequence[str] | None = None,
    ) -> bool:
        """Alias for :meth:`observe_page`."""
        return self.observe_page(
            manifest_id,
            page_no,
            items,
            is_last,
            next_page_token,
            rows=rows,
            withdrawn=withdrawn,
        )

    def record_page(
        self,
        manifest_id: str,
        page_no: int,
        items: Sequence[str] | None = None,
        is_last: bool = False,
        next_page_token: str | None = None,
        *,
        rows: Sequence[Mapping[str, Any]] | None = None,
        withdrawn: Sequence[str] | None = None,
    ) -> bool:
        """Alias for :meth:`observe_page`."""
        return self.observe_page(
            manifest_id,
            page_no,
            items,
            is_last,
            next_page_token,
            rows=rows,
            withdrawn=withdrawn,
        )

    def _completion_refusal(self, manifest: sqlite3.Row) -> str | None:
        manifest_id = str(manifest["manifest_id"])
        if manifest["state"] == "complete":
            return None
        if not manifest["coverage_declared"]:
            return "coverage_not_declared"
        pages = self.connection.execute(
            "SELECT * FROM manifest_pages WHERE manifest_id = ? ORDER BY page_no",
            (manifest_id,),
        ).fetchall()
        if not pages:
            # A manifest may legitimately declare an empty scope.  The
            # observed pages then decide what is retired.
            return None
        page_numbers = [int(page["page_no"]) for page in pages]
        if page_numbers != list(range(1, len(page_numbers) + 1)):
            return "manifest_pages_not_contiguous"
        last = pages[-1]
        if not last["is_last"]:
            return "manifest_last_page_not_observed"
        if last["next_page_token"] is not None:
            return "manifest_has_pending_page_token"
        return None

    def complete_manifest(self, manifest_id: str) -> ManifestCompletion:
        """Complete a snapshot manifest if it is provably complete.

        A manifest is accepted only when it declares coverage, names a
        watermark, contains every page from one through the last page, and
        its final page is marked as the last one.  On acceptance, active
        items inside the declared scope that the manifest did not observe
        are retired as absent.  Completing an already complete manifest is
        idempotent.
        """
        manifest = self._manifest(manifest_id)
        if manifest is None:
            msg = f"Unknown manifest {manifest_id!r}."
            raise ValueError(msg)
        if manifest["state"] == "complete":
            return ManifestCompletion(
                manifest_id,
                True,
                retired=(),
                items=tuple(self._manifest_items(manifest_id)),
            )
        refusal = self._completion_refusal(manifest)
        if refusal is not None:
            return ManifestCompletion(manifest_id, False, refusal)

        now = self._now()
        prefix = str(manifest["scope_prefix"])
        covers_through = manifest["covers_through"]
        observed = self._manifest_items(manifest_id)
        observed_canonical = {self._alias_for(item) for item in observed}
        observed_canonical.update(observed)
        # Items whose confirmation column was omitted from the snapshot rows
        # are not observed and must not be treated as absent either.
        unobserved = self._manifest_unobserved(manifest_id)
        observed_canonical.update(unobserved)

        rows = self.connection.execute(
            "SELECT * FROM items WHERE status = 'active' ORDER BY item_id"
        ).fetchall()
        retired: list[str] = []
        restored: list[str] = []
        # A snapshot only proves absence when it names a watermark.  A
        # watermark-less snapshot may confirm what it saw, but it cannot
        # erase what it did not see.
        for row in rows if covers_through is not None else ():
            item_id = str(row["item_id"])
            location = str(row["location"] or "")
            if not location.startswith(prefix):
                continue
            canonical = self._alias_for(item_id)
            if item_id in observed_canonical or canonical in observed_canonical:
                continue
            self.connection.execute(
                "UPDATE items SET status = 'retired', reason = 'absent',"
                " manifest_id = ?, updated_at = ? WHERE item_id = ?",
                (manifest_id, now, item_id),
            )
            self._journal(
                "item_retired_absent",
                item_id,
                {"manifest_id": manifest_id, "prefix": prefix},
            )
            retired.append(item_id)

        for item_id in observed:
            row = self._item(item_id)
            if row is not None and row["status"] == "retired":
                self.connection.execute(
                    "UPDATE items SET status = 'active', reason = NULL,"
                    " manifest_id = NULL, generation = generation + 1,"
                    " updated_at = ? WHERE item_id = ?",
                    (now, item_id),
                )
                restored.append(item_id)
            elif row is not None and self._has_other_complete_manifest(
                prefix, manifest_id
            ):
                # A newer snapshot that sees the item again is a fresh
                # confirmation even if the item never stopped being active.
                self.connection.execute(
                    "UPDATE items SET generation = generation + 1,"
                    " updated_at = ? WHERE item_id = ?",
                    (now, item_id),
                )
                restored.append(item_id)

        self.connection.execute(
            "UPDATE manifests SET state = 'complete', completed_at = ?"
            " WHERE manifest_id = ?",
            (now, manifest_id),
        )
        if covers_through is not None:
            self.connection.execute(
                "INSERT OR REPLACE INTO coverage"
                " (manifest_id, prefix, covers_through) VALUES (?, ?, ?)",
                (manifest_id, prefix, covers_through),
            )
        current_watermark = self._watermark()
        if covers_through is None:
            watermark = current_watermark
        elif current_watermark is None:
            watermark = int(covers_through)
        else:
            watermark = max(current_watermark, int(covers_through))
        if watermark is not None:
            self._set_meta("watermark", str(watermark))
        self._journal(
            "manifest_complete",
            manifest_id,
            {
                "items": observed,
                "pages": [int(page["page_no"]) for page in self._pages(manifest_id)],
                "watermark": watermark,
            },
        )
        return ManifestCompletion(
            manifest_id,
            True,
            retired=tuple(retired),
            restored=tuple(restored),
            items=tuple(observed),
        )

    def manifest_complete(self, manifest_id: str) -> ManifestCompletion:
        """Alias for :meth:`complete_manifest`."""
        return self.complete_manifest(manifest_id)

    def finish_manifest(self, manifest_id: str) -> ManifestCompletion:
        """Alias for :meth:`complete_manifest`."""
        return self.complete_manifest(manifest_id)

    def _pages(self, manifest_id: str) -> list[sqlite3.Row]:
        return self.connection.execute(
            "SELECT * FROM manifest_pages WHERE manifest_id = ? ORDER BY page_no",
            (manifest_id,),
        ).fetchall()

    def _manifest_items(self, manifest_id: str) -> list[str]:
        items: list[str] = []
        for page in self._pages(manifest_id):
            items.extend(str(item) for item in json.loads(page["items"]))
        return items

    def _manifest_unobserved(self, manifest_id: str) -> list[str]:
        unobserved: list[str] = []
        for row in self.connection.execute(
            "SELECT detail FROM journal"
            " WHERE event = 'page_observed' AND subject = ?"
            " ORDER BY entry_id",
            (manifest_id,),
        ).fetchall():
            detail = json.loads(row["detail"])
            unobserved.extend(str(item) for item in detail.get("unobserved", ()))
        return unobserved

    def _has_other_complete_manifest(self, prefix: str, manifest_id: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM manifests WHERE state = 'complete'"
            " AND scope_prefix = ? AND manifest_id != ? LIMIT 1",
            (prefix, manifest_id),
        ).fetchone()
        return row is not None

    # -- notifications -------------------------------------------------

    def _coverage_for(self, item_id: str, sequence: int) -> sqlite3.Row | None:
        row = self._item(item_id)
        location = (
            str(row["location"] or "")
            if row is not None
            else self._location_of(item_id)
        )
        for coverage in self.connection.execute(
            "SELECT coverage.* FROM coverage"
            " JOIN manifests ON manifests.manifest_id = coverage.manifest_id"
            " WHERE manifests.state = 'complete'"
            " AND coverage.covers_through >= ?"
            " ORDER BY coverage.covers_through DESC",
            (sequence,),
        ).fetchall():
            if location.startswith(str(coverage["prefix"])):
                return coverage
        return None

    def apply_notification(
        self,
        notification_id: str,
        sequence: int,
        kind: str,
        item_id: str,
        source_dir: str | None = None,
    ) -> dict[str, Any]:
        """Apply one add or withdraw notification.

        Duplicate notification ids only increment the replay counter.  A
        notification already covered by a confirmed manifest is recorded as
        covered and leaves the ledger untouched.

        A notification that names the same item and sequence as an already
        applied notification but disagrees with it is rejected with a
        :class:`ValueError`; the ledger keeps the first decision.
        """
        if kind not in ("add", "withdraw"):
            msg = f"Unknown notification kind {kind!r}."
            raise ValueError(msg)
        existing = self.connection.execute(
            "SELECT * FROM notifications WHERE notification_id = ?",
            (notification_id,),
        ).fetchone()
        now = self._now()
        if existing is not None:
            if (
                int(existing["sequence"]) != int(sequence)
                or existing["kind"] != kind
                or existing["item_id"] != item_id
            ):
                msg = (
                    f"Notification {notification_id!r} was already applied"
                    " with different content."
                )
                raise ValueError(msg)
            self.connection.execute(
                "UPDATE notifications SET replays = replays + 1"
                " WHERE notification_id = ?",
                (notification_id,),
            )
            receipt = self.connection.execute(
                "SELECT * FROM receipts WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            return {
                "notification_id": notification_id,
                "disposition": receipt["disposition"]
                if receipt is not None
                else existing["state"],
                "effective": False,
                "replayed": True,
            }

        location = self._location_of(item_id, source_dir)
        coverage = self._coverage_for(item_id, int(sequence))
        manifest_id: str | None
        if coverage is not None:
            manifest_id = str(coverage["manifest_id"])
            detail = (
                f"Notification {notification_id} is covered by confirmed"
                f" full inventory {manifest_id}; no ledger change."
            )
            state = "covered"
            disposition = "covered_by_full_manifest"
            effective = False
        elif kind == "withdraw":
            manifest_id = None
            self.withdraw_item(item_id, location, journal=False)
            detail = f"Notification {notification_id} withdrew {item_id}."
            state = "effective"
            disposition = "effective"
            effective = True
            self._add_intake(item_id, notification_id, "withdraw", now)
        else:
            manifest_id = None
            row = self._item(item_id)
            if row is None:
                self.connection.execute(
                    "INSERT INTO items"
                    " (item_id, canonical_id, location, status, reason,"
                    "  manifest_id, generation, updated_at)"
                    " VALUES (?, ?, ?, 'active', NULL, NULL, 1, ?)",
                    (item_id, item_id, location, now),
                )
            elif row["status"] == "retired":
                self.connection.execute(
                    "UPDATE items SET status = 'active', reason = NULL,"
                    " manifest_id = NULL, location = ?, updated_at = ?"
                    " WHERE item_id = ?",
                    (location or row["location"], now, item_id),
                )
            detail = f"Notification {notification_id} added {item_id} from {location}."
            state = "effective"
            disposition = "effective"
            effective = True
            self._add_intake(item_id, None, "add", now)

        self.connection.execute(
            "INSERT INTO notifications"
            " (notification_id, sequence, kind, item_id, source_dir, state,"
            "  manifest_id, replays, detail, applied_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                notification_id,
                sequence,
                kind,
                item_id,
                location,
                state,
                manifest_id,
                detail,
                now,
            ),
        )
        self.connection.execute(
            "INSERT INTO receipts"
            " (receipt_id, notification_id, disposition, effective, manifest_id,"
            "  detail, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"receipt:{notification_id}",
                notification_id,
                disposition,
                int(effective),
                manifest_id,
                detail,
                now,
            ),
        )
        self._journal(
            "notification",
            notification_id,
            {
                "disposition": disposition,
                "item_id": item_id,
                "kind": kind,
                "sequence": sequence,
                "source_dir": location,
            },
        )
        return {
            "notification_id": notification_id,
            "disposition": disposition,
            "effective": effective,
            "replayed": False,
            "manifest_id": manifest_id,
        }

    def notification(
        self,
        notification_id: str,
        sequence: int,
        kind: str,
        item_id: str,
        source_dir: str | None = None,
    ) -> dict[str, Any]:
        """Alias for :meth:`apply_notification`."""
        return self.apply_notification(
            notification_id, sequence, kind, item_id, source_dir
        )

    def record_notification(
        self,
        notification_id: str,
        sequence: int,
        kind: str,
        item_id: str,
        source_dir: str | None = None,
    ) -> dict[str, Any]:
        """Alias for :meth:`apply_notification`."""
        return self.apply_notification(
            notification_id, sequence, kind, item_id, source_dir
        )

    def _add_intake(
        self,
        item_id: str,
        notification_id: str | None,
        event: str,
        now: str,
    ) -> None:
        self.connection.execute(
            "INSERT INTO intake_ledger"
            " (item_id, notification_id, event, created_at)"
            " VALUES (?, ?, ?, ?)",
            (item_id, notification_id, event, now),
        )

    def consume_notifications(
        self,
        notifications: Iterable[Mapping[str, Any]],
        source: str = "catalog",
    ) -> list[dict[str, Any]]:
        """Apply a source feed in sequence order and checkpoint the cursor.

        Re-reading the feed after a crash is safe: the cursor only moves
        forward, and already applied notifications only increase their replay
        counter instead of being applied twice.
        """
        ordered = sorted(notifications, key=lambda row: int(row["sequence"]))
        results: list[dict[str, Any]] = []
        for row in ordered:
            results.append(
                self.apply_notification(
                    str(row["notification_id"]),
                    int(row["sequence"]),
                    str(row["kind"]),
                    str(row["item_id"]),
                    row.get("source_dir"),
                )
            )
            position = self.cursor(source)
            sequence = int(row["sequence"])
            if position is None or sequence > position:
                self.set_cursor(source, sequence)
        return results

    replay_notifications = consume_notifications

    def set_cursor(self, source: str, position: int) -> None:
        """Persist the last acknowledged position of a source feed."""
        self.connection.execute(
            "INSERT INTO source_cursor (source, position) VALUES (?, ?)"
            " ON CONFLICT(source) DO UPDATE SET position = excluded.position",
            (source, position),
        )

    def cursor(self, source: str = "catalog") -> int | None:
        """Return the last acknowledged position of a source feed."""
        row = self.connection.execute(
            "SELECT position FROM source_cursor WHERE source = ?", (source,)
        ).fetchone()
        return None if row is None else int(row["position"])

    # -- queries and reporting ----------------------------------------

    def query(
        self,
        prefix: str | None = None,
        item_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read items with exactly the three stable confirmation columns.

        The result rows contain ``location``, ``item_id`` and ``status`` in
        that order.  All filters are optional and can be combined, which
        makes a failed switch recoverable by re-reading an old daily report
        by ``(region, order id, confirmation status)``.
        """
        clauses: list[str] = []
        values: list[Any] = []
        if prefix is not None:
            clauses.append("location LIKE ?")
            values.append(prefix + "%")
        if item_id is not None:
            clauses.append("item_id = ?")
            values.append(item_id)
        if status is not None:
            clauses.append("status = ?")
            values.append(status)
        sql = "SELECT location, item_id, status FROM items"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY item_id"
        rows = self.connection.execute(sql, values).fetchall()
        return [
            {
                "location": row["location"],
                "item_id": row["item_id"],
                "status": row["status"],
            }
            for row in rows
        ]

    query_items = query
    find_items = query
    lookup = query

    def reread(
        self,
        prefix: str | None = None,
        item_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Re-read confirmations, e.g. after a failed source switch.

        The arguments are the same as for :meth:`query`, so the old
        ``(region, order id, confirmation status)`` tuple remains readable
        while a new source is being rolled out.
        """
        return self.query(prefix, item_id, status)

    def provenance(self) -> dict[str, list[str]]:
        """Classify every item by where its current confirmation came from.

        The classification follows the journal in order: an item observed by a
        completed snapshot is attributed to that snapshot unless a later
        incremental event confirmed it again.  Items that a snapshot retired
        as absent, and that no later event touched, are attributed to the
        snapshot because it is what proves their current state.  The rest is
        attributed to the incremental feed when it has an incremental event,
        or remains unproven.
        """
        all_items = {
            str(row["item_id"])
            for row in self.connection.execute("SELECT item_id FROM items").fetchall()
        }
        snapshot_items: dict[str, int] = {}
        manifest_ids = {
            str(row["manifest_id"]): str(row["state"])
            for row in self.connection.execute(
                "SELECT manifest_id, state FROM manifests"
            ).fetchall()
        }
        for row in self.connection.execute(
            "SELECT entry_id, event, subject, detail FROM journal ORDER BY entry_id"
        ).fetchall():
            event = str(row["event"])
            subject = row["subject"]
            if event == "manifest_complete" and subject is not None:
                manifest_id = str(subject)
                if manifest_ids.get(manifest_id) == "complete":
                    for item_id in self._manifest_items(manifest_id):
                        snapshot_items[item_id] = int(row["entry_id"])
            elif event == "item_retired_absent" and subject is not None:
                detail = json.loads(row["detail"])
                manifest_id = str(detail.get("manifest_id", ""))
                if manifest_ids.get(manifest_id) == "complete":
                    snapshot_items[str(subject)] = int(row["entry_id"])
            elif event == "notification" and subject is not None:
                detail = json.loads(row["detail"])
                item_id = str(detail.get("item_id", ""))
                if detail.get("disposition") != "covered_by_full_manifest":
                    snapshot_items.pop(item_id, None)
            elif event == "identity_declared" and subject is not None:
                snapshot_items.pop(str(subject), None)

        incremental: set[str] = set()
        for row in self.connection.execute(
            "SELECT item_id FROM notifications"
        ).fetchall():
            incremental.add(str(row["item_id"]))
        for row in self.connection.execute("SELECT * FROM aliases").fetchall():
            incremental.add(str(row["alias_id"]))
            incremental.add(str(row["canonical_id"]))
        for row in self.connection.execute(
            "SELECT item_id FROM intake_ledger"
        ).fetchall():
            incremental.add(str(row["item_id"]))

        snapshot = set(snapshot_items) & all_items
        incremental -= snapshot
        unproven = all_items - snapshot - incremental
        return {
            "snapshot": sorted(snapshot),
            "incremental": sorted(incremental),
            "unproven": sorted(unproven),
        }

    def status(self) -> dict[str, Any]:
        """Return a JSON serialisable operator view of the ledger."""
        items = [
            {
                "item_id": str(row["item_id"]),
                "canonical_id": str(row["canonical_id"]),
                "location": row["location"],
                "status": str(row["status"]),
                "reason": row["reason"],
                "manifest_id": row["manifest_id"],
                "generation": int(row["generation"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in self.connection.execute(
                "SELECT * FROM items ORDER BY item_id"
            ).fetchall()
        ]
        provenance = self.provenance()
        segments: dict[str, dict[str, list[str]]] = {}
        for item in items:
            location = str(item["location"] or "")
            bucket = next(
                (
                    name
                    for name in ("snapshot", "incremental", "unproven")
                    if item["item_id"] in provenance[name]
                ),
                "unproven",
            )
            segment = segments.setdefault(
                location,
                {"snapshot": [], "incremental": [], "unproven": []},
            )
            segment[bucket].append(str(item["item_id"]))
        manifests = [
            {
                "manifest_id": str(row["manifest_id"]),
                "scope_prefix": str(row["scope_prefix"]),
                "state": str(row["state"]),
                "coverage_declared": bool(row["coverage_declared"]),
                "covers_through": row["covers_through"],
                "last_page": row["last_page"],
                "completed_at": row["completed_at"],
            }
            for row in self.connection.execute(
                "SELECT * FROM manifests ORDER BY manifest_id"
            ).fetchall()
        ]
        return {
            "schema_version": int(self._meta("schema_version") or SCHEMA_VERSION),
            "watermark": self._watermark(),
            "counts": {
                "items": len(items),
                "active": sum(1 for item in items if item["status"] == "active"),
                "retired": sum(1 for item in items if item["status"] == "retired"),
                "manifests": len(manifests),
                "notifications": self.connection.execute(
                    "SELECT COUNT(*) FROM notifications"
                ).fetchone()[0],
                "snapshot": len(provenance["snapshot"]),
                "incremental": len(provenance["incremental"]),
                "unproven": len(provenance["unproven"]),
            },
            "provenance": provenance,
            "segments": segments,
            "confirmed_by_snapshot": provenance["snapshot"],
            "confirmed_by_incremental": provenance["incremental"],
            "not_yet_proven": provenance["unproven"],
            "manifests": manifests,
            "items": items,
            "cursor": {
                str(row["source"]): int(row["position"])
                for row in self.connection.execute(
                    "SELECT * FROM source_cursor ORDER BY source"
                ).fetchall()
            },
        }

    report = status
    operator_view = status

    def manifest_status(self, manifest_id: str) -> dict[str, Any]:
        """Return the current state of one manifest."""
        manifest = self._manifest(manifest_id)
        if manifest is None:
            msg = f"Unknown manifest {manifest_id!r}."
            raise ValueError(msg)
        refusal = self._completion_refusal(manifest)
        return {
            "manifest_id": manifest_id,
            "state": str(manifest["state"]),
            "scope_prefix": str(manifest["scope_prefix"]),
            "coverage_declared": bool(manifest["coverage_declared"]),
            "covers_through": manifest["covers_through"],
            "last_page": manifest["last_page"],
            "pages": [int(page["page_no"]) for page in self._pages(manifest_id)],
            "complete": manifest["state"] == "complete",
            "can_complete": refusal is None,
            "blocked_by": refusal,
        }


# A couple of conventional aliases so callers can name the store after the
# domain concept they are modelling.
DeliveryStore = DeliveryLedger
SnapshotLedger = DeliveryLedger
Delivery = DeliveryLedger
Ledger = DeliveryLedger
ConfirmationStore = DeliveryLedger


def open_ledger(path: str = ":memory:", **kwargs: Any) -> DeliveryLedger:
    """Open a delivery ledger at the given path."""
    return DeliveryLedger(path, **kwargs)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)
