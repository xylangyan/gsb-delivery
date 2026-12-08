"""Versioned replacement rules with persisted, resumable search-key storage.

This module builds a small versioned key store on top of
:func:`normality.normalize`. Search keys for large batches of original
values ("tags") are generated with a set of unicode category replacement
rules. Three kinds of state are kept strictly isolated:

* the **confirmed** rules and keys that regular readers see,
* the **in-progress** batch (a draft :class:`Revision` being edited, or a
  building version being committed chunk by chunk), and
* **historical** confirmed versions, which stay readable and verifiable.

Keys are persisted to disk (SQLite, WAL mode) as they are committed, so
results signed off before a failure survive and an interrupted revision
can be resumed. Re-opening a store re-validates its metadata, and
:meth:`KeyStore.verify` re-checks the full persisted history.

A partial revision only recomputes originals whose unicode category mask
intersects the categories that actually changed, and returns the values
that really changed. Originals that share a key (collisions) remain
individually retrievable by their original value at every version.
"""

import json
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from hashlib import sha1
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple, Union, cast

from normality import normalize
from normality.util import Categories

__all__ = [
    "CATEGORY_CODES",
    "KeyStore",
    "KeyStoreView",
    "Revision",
    "RevisionResult",
    "KeyChange",
    "KeyStoreError",
    "StoreCorruptedError",
    "RevisionConflictError",
    "NormalizeOptions",
]

# All unicode general category codes, in a fixed bit order.
CATEGORY_CODES: Tuple[str, ...] = (
    "Lu", "Ll", "Lt", "Lm", "Lo",
    "Mn", "Mc", "Me",
    "Nd", "Nl", "No",
    "Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po",
    "Zs", "Zl", "Zp",
    "Cc", "Cf", "Cs", "Co", "Cn",
    "Sm", "Sc", "Sk", "So",
)
CATEGORY_BITS: Dict[str, int] = {
    code: 1 << bit for bit, code in enumerate(CATEGORY_CODES)
}
ALL_CATEGORIES_MASK: int = (1 << len(CATEGORY_CODES)) - 1

DEFAULT_CHUNK_SIZE = 5000
SCHEMA_VERSION = "1"

ChunkCallback = Callable[[int, int], None]

# normality's translate table cache is keyed by id(rules), so every rules
# dict ever used for key computation is pinned here for the process
# lifetime: a freed id could otherwise be reused by a different rules
# dict and silently hit a stale cached table.
_PINNED_RULES: List[Categories] = []

_SCHEMA = """
CREATE TABLE meta (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE rules (
    version INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    categories TEXT NOT NULL,
    parent_version INTEGER NOT NULL DEFAULT 0,
    based_on INTEGER NOT NULL DEFAULT 0,
    changed_mask INTEGER NOT NULL DEFAULT 0,
    progress INTEGER NOT NULL DEFAULT 0,
    key_count INTEGER NOT NULL DEFAULT 0,
    change_count INTEGER NOT NULL DEFAULT 0,
    checksum TEXT,
    created REAL NOT NULL
);
CREATE TABLE originals (
    id INTEGER PRIMARY KEY,
    original TEXT NOT NULL UNIQUE,
    mask INTEGER NOT NULL
);
CREATE TABLE nkeys (
    original_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    nkey TEXT,
    PRIMARY KEY (original_id, version)
);
CREATE TABLE changes (
    version INTEGER NOT NULL,
    original_id INTEGER NOT NULL,
    old_key TEXT,
    new_key TEXT,
    PRIMARY KEY (version, original_id)
);
CREATE INDEX changes_original ON changes(original_id);
"""


class KeyStoreError(Exception):
    """Base error for key store failures."""


class StoreCorruptedError(KeyStoreError):
    """Raised when on-disk state fails consistency checks on open."""


class RevisionConflictError(KeyStoreError):
    """Raised when a revision is committed while another one is incomplete."""


@dataclass(frozen=True)
class NormalizeOptions:
    """Fixed normalization options a store was created with."""

    lowercase: bool = True
    collapse: bool = True
    latinize: bool = False
    ascii: bool = False

    def to_json(self) -> str:
        return json.dumps(
            {
                "lowercase": self.lowercase,
                "collapse": self.collapse,
                "latinize": self.latinize,
                "ascii": self.ascii,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> "NormalizeOptions":
        data = cast(Dict[str, bool], json.loads(raw))
        return cls(
            lowercase=data["lowercase"],
            collapse=data["collapse"],
            latinize=data["latinize"],
            ascii=data["ascii"],
        )


@dataclass(frozen=True)
class KeyChange:
    """One actual key value change recorded for an original."""

    version: int
    original: str
    old_key: Optional[str]
    new_key: Optional[str]


@dataclass(frozen=True)
class RevisionResult:
    """Outcome of confirming a revision: new version and actual changes."""

    version: int
    changes: List[KeyChange]


def _validate_rules(rules: Categories) -> None:
    for category in rules:
        if category not in CATEGORY_BITS:
            raise ValueError(f"unknown unicode category: {category!r}")


def _rule_effect(rules: Categories, category: str) -> str:
    """Canonical effect of rules on a category: keep, delete, or replace."""
    if category not in rules:
        return "keep"
    replacement = rules[category]
    if replacement is None or replacement == "":
        return "delete"
    return f"replace:{replacement[0]}"


def _diff_mask(old: Categories, new: Categories) -> int:
    """Bitmask of the categories whose effective replacement changed."""
    mask = 0
    for category, bit in CATEGORY_BITS.items():
        if _rule_effect(old, category) != _rule_effect(new, category):
            mask |= bit
    return mask


def _category_mask(text: str, options: NormalizeOptions) -> int:
    """Bitmask of unicode categories this original may produce.

    Computed over the text as ``category_replace`` will see it (after
    lowercasing and NFKD decomposition). This is a conservative superset:
    any category not in the mask can never influence the key, so a
    revision that leaves those categories untouched cannot change it.
    """
    if options.latinize or options.ascii:
        # Transliteration can introduce arbitrary latin categories.
        return ALL_CATEGORIES_MASK
    probe = text.lower() if options.lowercase else text
    probe = unicodedata.normalize("NFKD", probe)
    mask = 0
    for char in frozenset(probe):
        mask |= CATEGORY_BITS[unicodedata.category(char)]
    return mask


def _checksum(rows: Iterable[Tuple[object, ...]]) -> str:
    digest = sha1()
    for row in rows:
        for value in row:
            if value is None:
                digest.update(b"\x00")
            elif isinstance(value, int):
                digest.update(str(value).encode("ascii"))
            else:
                digest.update(str(value).encode("utf-8"))
            digest.update(b"\x01")
        digest.update(b"\x02")
    return digest.hexdigest()


class KeyStore:
    """A versioned, persistent store of normalized search keys."""

    def __init__(self, path: Union[str, Path]) -> None:
        """Open an existing key store, re-validating its metadata."""
        self._path = Path(path)
        if not self._path.is_file():
            raise FileNotFoundError(f"no key store at {self._path}")
        self._conn = sqlite3.connect(str(self._path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._check_reopen()
        raw_options = self._meta_get("options")
        if raw_options is None:
            raise StoreCorruptedError("missing normalization options")
        self._options = NormalizeOptions.from_json(raw_options)

    @classmethod
    def create(
        cls,
        path: Union[str, Path],
        rules: Categories,
        *,
        lowercase: bool = True,
        collapse: bool = True,
        latinize: bool = False,
        ascii: bool = False,
    ) -> "KeyStore":
        """Create a new, empty key store with the given initial rules."""
        _validate_rules(rules)
        path = Path(path)
        if path.exists():
            raise FileExistsError(f"key store already exists: {path}")
        options = NormalizeOptions(
            lowercase=lowercase, collapse=collapse, latinize=latinize, ascii=ascii
        )
        conn = sqlite3.connect(str(path))
        try:
            conn.executescript(_SCHEMA)
            conn.execute("INSERT INTO meta(name, value) VALUES ('schema', ?)", (SCHEMA_VERSION,))
            conn.execute("INSERT INTO meta(name, value) VALUES ('confirmed', '0')")
            conn.execute("INSERT INTO meta(name, value) VALUES ('seq', '0')")
            conn.execute("INSERT INTO meta(name, value) VALUES ('options', ?)", (options.to_json(),))
            conn.execute(
                "INSERT INTO meta(name, value) VALUES ('pending_rules', ?)",
                (json.dumps(rules, sort_keys=True),),
            )
            conn.commit()
        finally:
            conn.close()
        return cls(path)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "KeyStore":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def options(self) -> NormalizeOptions:
        return self._options

    @property
    def confirmed_version(self) -> int:
        """The currently confirmed version (0 before any generation)."""
        raw = self._meta_get("confirmed")
        return int(raw) if raw is not None else 0

    def _meta_get(self, name: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE name = ?", (name,)
        ).fetchone()
        return cast(Optional[str], row["value"]) if row is not None else None

    def _meta_set(self, name: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(name, value) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (name, value),
        )

    def _check_reopen(self) -> None:
        try:
            schema = self._meta_get("schema")
        except sqlite3.Error as exc:
            raise StoreCorruptedError(f"not a key store: {self._path}") from exc
        if schema != SCHEMA_VERSION:
            raise StoreCorruptedError(f"unsupported schema version: {schema!r}")
        confirmed = self.confirmed_version
        if confirmed:
            row = self._conn.execute(
                "SELECT state FROM rules WHERE version = ?", (confirmed,)
            ).fetchone()
            if row is None or row["state"] != "confirmed":
                raise StoreCorruptedError(
                    f"confirmed version {confirmed} is missing or incomplete"
                )

    def _resolve_version(self, version: Optional[int]) -> int:
        if version is None:
            return self.confirmed_version
        row = self._conn.execute(
            "SELECT state FROM rules WHERE version = ?", (version,)
        ).fetchone()
        if row is None or row["state"] != "confirmed":
            raise KeyStoreError(f"version {version} is not a confirmed version")
        return version

    def _next_version(self) -> int:
        """Allocate the next version number; never reuses aborted versions."""
        raw = self._meta_get("seq")
        version = (int(raw) if raw is not None else 0) + 1
        self._meta_set("seq", str(version))
        return version

    def _building_version(self) -> Optional[Tuple[int, str]]:
        row = self._conn.execute(
            "SELECT version, kind FROM rules WHERE state = 'building' "
            "ORDER BY version LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return (cast(int, row["version"]), cast(str, row["kind"]))

    def _normalize_key(self, original: str, rules: Categories) -> Optional[str]:
        return normalize(
            original,
            lowercase=self._options.lowercase,
            collapse=self._options.collapse,
            latinize=self._options.latinize,
            ascii=self._options.ascii,
            replace_categories=rules,
        )

    def _pin_rules(self, version: int, rules: Categories) -> Categories:
        pinned = dict(rules)
        _PINNED_RULES.append(pinned)
        return pinned

    # ------------------------------------------------------------------
    # Bulk generation
    # ------------------------------------------------------------------

    def generate(
        self,
        originals: Iterable[str],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        on_chunk: Optional[ChunkCallback] = None,
    ) -> int:
        """Bulk-generate persisted keys for a batch of original values.

        Keys are committed to disk in chunks, so results committed before
        a failure survive. If a previous generation was interrupted, this
        resumes it (pass the same originals). Returns the version created.
        """
        building = self._building_version()
        resume = False
        if building is None:
            row = self._conn.execute("SELECT 1 FROM originals LIMIT 1").fetchone()
            if row is not None:
                raise KeyStoreError(
                    "bulk generation already completed; use revisions to amend"
                )
            raw = self._meta_get("pending_rules")
            rules: Categories = cast(Categories, json.loads(raw)) if raw is not None else {}
            version = self._next_version()
            self._conn.execute(
                "INSERT INTO rules(version, kind, state, categories, created) "
                "VALUES (?, 'generate', 'building', ?, ?)",
                (version, json.dumps(rules, sort_keys=True), time.time()),
            )
            self._conn.commit()
        else:
            version, kind = building
            if kind != "generate":
                raise RevisionConflictError(
                    "an incomplete revision exists; resume() or abort() it first"
                )
            row = self._conn.execute(
                "SELECT categories FROM rules WHERE version = ?", (version,)
            ).fetchone()
            rules = cast(Categories, json.loads(row["categories"]))
            resume = True

        rules = self._pin_rules(version, rules)
        cur = self._conn.cursor()
        done = 0
        pending: List[Tuple[int, int, Optional[str]]] = []
        for original in originals:
            if not isinstance(original, str):
                raise TypeError(f"originals must be strings, got {type(original)!r}")
            mask = _category_mask(original, self._options)
            inserted = cur.execute(
                "INSERT INTO originals(original, mask) VALUES (?, ?) "
                "ON CONFLICT(original) DO NOTHING RETURNING id",
                (original, mask),
            ).fetchone()
            if inserted is None:
                inserted = cur.execute(
                    "SELECT id FROM originals WHERE original = ?", (original,)
                ).fetchone()
            original_id = cast(int, inserted["id"])
            if resume:
                existing = cur.execute(
                    "SELECT 1 FROM nkeys WHERE original_id = ? AND version = ?",
                    (original_id, version),
                ).fetchone()
                if existing is not None:
                    continue
            key = self._normalize_key(original, rules)
            pending.append((original_id, version, key))
            done += 1
            if len(pending) >= chunk_size:
                cur.executemany(
                    "INSERT OR IGNORE INTO nkeys(original_id, version, nkey) "
                    "VALUES (?, ?, ?)",
                    pending,
                )
                pending.clear()
                self._conn.commit()
                if on_chunk is not None:
                    on_chunk(version, done)
        if pending:
            cur.executemany(
                "INSERT OR IGNORE INTO nkeys(original_id, version, nkey) "
                "VALUES (?, ?, ?)",
                pending,
            )
        self._finalize_generate(version)
        return version

    def _finalize_generate(self, version: int) -> None:
        row = self._conn.execute(
            "SELECT COUNT(*) AS count FROM nkeys WHERE version = ?", (version,)
        ).fetchone()
        key_count = cast(int, row["count"])
        checksum = _checksum(
            tuple(r)
            for r in self._conn.execute(
                "SELECT original_id, nkey FROM nkeys WHERE version = ? "
                "ORDER BY original_id",
                (version,),
            )
        )
        self._conn.execute(
            "UPDATE rules SET state = 'confirmed', key_count = ?, checksum = ? "
            "WHERE version = ?",
            (key_count, checksum, version),
        )
        self._meta_set("confirmed", str(version))
        self._conn.commit()

    # ------------------------------------------------------------------
    # Revisions
    # ------------------------------------------------------------------

    def begin_revision(self, base_version: Optional[int] = None) -> "Revision":
        """Start an isolated draft revision of the rules.

        The draft starts as a copy of the rules at ``base_version``
        (the confirmed version by default, or any historical version to
        revert to an earlier standard). Editing the draft never affects
        the confirmed rules or any reader until :meth:`Revision.commit`.
        """
        base = self._resolve_version(base_version)
        if base == 0:
            raise KeyStoreError("no confirmed version yet; run generate() first")
        return Revision(self, base, self.rules(base))

    def _commit_revision(
        self,
        revision: "Revision",
        chunk_size: int,
        on_chunk: Optional[ChunkCallback],
    ) -> RevisionResult:
        if self._building_version() is not None:
            raise RevisionConflictError(
                "an incomplete batch exists; resume() or abort() it first"
            )
        parent = self.confirmed_version
        if parent == 0:
            raise KeyStoreError("no confirmed version yet; run generate() first")
        new_rules = revision._rules
        _validate_rules(new_rules)
        old_rules = self.rules(parent)
        changed_mask = _diff_mask(old_rules, new_rules)
        version = self._next_version()
        self._conn.execute(
            "INSERT INTO rules(version, kind, state, categories, parent_version, "
            "based_on, changed_mask, created) "
            "VALUES (?, 'revision', 'building', ?, ?, ?, ?, ?)",
            (
                version,
                json.dumps(new_rules, sort_keys=True),
                parent,
                revision._base_version,
                changed_mask,
                time.time(),
            ),
        )
        self._conn.commit()
        return self._finish_revision(version, chunk_size, on_chunk)

    def _finish_revision(
        self,
        version: int,
        chunk_size: int,
        on_chunk: Optional[ChunkCallback],
    ) -> RevisionResult:
        row = self._conn.execute(
            "SELECT categories, parent_version, changed_mask, progress "
            "FROM rules WHERE version = ?",
            (version,),
        ).fetchone()
        new_rules = self._pin_rules(
            version, cast(Categories, json.loads(row["categories"]))
        )
        parent = cast(int, row["parent_version"])
        changed_mask = cast(int, row["changed_mask"])
        progress = cast(int, row["progress"])
        cur = self._conn.cursor()
        done = 0
        while changed_mask:
            batch = cur.execute(
                "SELECT id, original FROM originals "
                "WHERE id > ? AND (mask & ?) != 0 ORDER BY id LIMIT ?",
                (progress, changed_mask, chunk_size),
            ).fetchall()
            if not batch:
                break
            for entry in batch:
                original_id = cast(int, entry["id"])
                original = cast(str, entry["original"])
                old_row = cur.execute(
                    "SELECT nkey FROM nkeys WHERE original_id = ? AND version <= ? "
                    "ORDER BY version DESC LIMIT 1",
                    (original_id, parent),
                ).fetchone()
                old_key = cast(Optional[str], old_row["nkey"]) if old_row is not None else None
                new_key = self._normalize_key(original, new_rules)
                if new_key != old_key:
                    cur.execute(
                        "INSERT INTO nkeys(original_id, version, nkey) VALUES (?, ?, ?)",
                        (original_id, version, new_key),
                    )
                    cur.execute(
                        "INSERT INTO changes(version, original_id, old_key, new_key) "
                        "VALUES (?, ?, ?, ?)",
                        (version, original_id, old_key, new_key),
                    )
                progress = original_id
                done += 1
            cur.execute(
                "UPDATE rules SET progress = ? WHERE version = ?", (progress, version)
            )
            self._conn.commit()
            if on_chunk is not None:
                on_chunk(version, done)
        row = cur.execute(
            "SELECT COUNT(*) AS count FROM changes WHERE version = ?", (version,)
        ).fetchone()
        change_count = cast(int, row["count"])
        checksum = _checksum(
            tuple(r)
            for r in cur.execute(
                "SELECT original_id, old_key, new_key FROM changes "
                "WHERE version = ? ORDER BY original_id",
                (version,),
            )
        )
        cur.execute(
            "UPDATE rules SET state = 'confirmed', key_count = ?, change_count = ?, "
            "checksum = ? WHERE version = ?",
            (change_count, change_count, checksum, version),
        )
        self._meta_set("confirmed", str(version))
        self._conn.commit()
        return RevisionResult(version, self.version_changes(version))

    def resume(
        self,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        on_chunk: Optional[ChunkCallback] = None,
    ) -> RevisionResult:
        """Resume an interrupted revision, keeping already-committed results."""
        building = self._building_version()
        if building is None:
            raise KeyStoreError("nothing to resume")
        version, kind = building
        if kind != "revision":
            raise KeyStoreError(
                "re-run generate() with the same originals to resume generation"
            )
        return self._finish_revision(version, chunk_size, on_chunk)

    def abort(self) -> None:
        """Discard an incomplete batch, keeping the confirmed state intact."""
        building = self._building_version()
        if building is None:
            return
        version, _kind = building
        self._conn.execute("DELETE FROM nkeys WHERE version = ?", (version,))
        self._conn.execute("DELETE FROM changes WHERE version = ?", (version,))
        self._conn.execute("DELETE FROM rules WHERE version = ?", (version,))
        self._conn.commit()

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def rules(self, version: Optional[int] = None) -> Categories:
        """Replacement rules at a version (confirmed version by default)."""
        vid = self._resolve_version(version)
        row = self._conn.execute(
            "SELECT categories FROM rules WHERE version = ?", (vid,)
        ).fetchone()
        if row is None:
            raise KeyStoreError(f"no rules recorded for version {vid}")
        return cast(Categories, json.loads(row["categories"]))

    def lookup(self, original: str, version: Optional[int] = None) -> Optional[str]:
        """Key for an original at a version (confirmed by default).

        Raises ``KeyError`` for originals that are not in the store.
        Returns ``None`` for originals that normalize to nothing.
        """
        vid = self._resolve_version(version)
        row = self._conn.execute(
            "SELECT id FROM originals WHERE original = ?", (original,)
        ).fetchone()
        if row is None:
            raise KeyError(original)
        key_row = self._conn.execute(
            "SELECT nkey FROM nkeys WHERE original_id = ? AND version <= ? "
            "ORDER BY version DESC LIMIT 1",
            (row["id"], vid),
        ).fetchone()
        if key_row is None:
            raise KeyError(original)
        return cast(Optional[str], key_row["nkey"])

    def find_originals(
        self, key: Optional[str], version: Optional[int] = None
    ) -> List[str]:
        """All originals mapping to a key at a version (collisions included)."""
        vid = self._resolve_version(version)
        rows = self._conn.execute(
            "SELECT o.original AS original FROM originals o "
            "WHERE (SELECT k.nkey FROM nkeys k WHERE k.original_id = o.id "
            "AND k.version <= ? ORDER BY k.version DESC LIMIT 1) IS ?",
            (vid, key),
        )
        return [cast(str, row["original"]) for row in rows]

    def history(self, original: str) -> List[KeyChange]:
        """All recorded key changes for an original, oldest first."""
        row = self._conn.execute(
            "SELECT id FROM originals WHERE original = ?", (original,)
        ).fetchone()
        if row is None:
            raise KeyError(original)
        rows = self._conn.execute(
            "SELECT version, old_key, new_key FROM changes "
            "WHERE original_id = ? ORDER BY version",
            (row["id"],),
        )
        return [
            KeyChange(
                version=cast(int, r["version"]),
                original=original,
                old_key=cast(Optional[str], r["old_key"]),
                new_key=cast(Optional[str], r["new_key"]),
            )
            for r in rows
        ]

    def version_changes(self, version: int) -> List[KeyChange]:
        """All originals whose key actually changed in a version."""
        vid = self._resolve_version(version)
        rows = self._conn.execute(
            "SELECT c.version AS version, o.original AS original, "
            "c.old_key AS old_key, c.new_key AS new_key "
            "FROM changes c JOIN originals o ON o.id = c.original_id "
            "WHERE c.version = ? ORDER BY c.original_id",
            (vid,),
        )
        return [
            KeyChange(
                version=cast(int, r["version"]),
                original=cast(str, r["original"]),
                old_key=cast(Optional[str], r["old_key"]),
                new_key=cast(Optional[str], r["new_key"]),
            )
            for r in rows
        ]

    def at_version(self, version: int) -> "KeyStoreView":
        """A read-only view pinned to a historical confirmed version."""
        return KeyStoreView(self, version)

    def verify(self) -> bool:
        """Re-check all persisted versions against their recorded checksums."""
        try:
            confirmed = self.confirmed_version
            rows = self._conn.execute(
                "SELECT version, kind, state, key_count, change_count, checksum "
                "FROM rules ORDER BY version"
            ).fetchall()
            confirmed_versions: List[int] = []
            for row in rows:
                state = cast(str, row["state"])
                if state == "building":
                    # Incomplete in-progress batch: resumable, not corruption.
                    continue
                if state != "confirmed":
                    return False
                version = cast(int, row["version"])
                confirmed_versions.append(version)
                count_row = self._conn.execute(
                    "SELECT COUNT(*) AS count FROM nkeys WHERE version = ?",
                    (version,),
                ).fetchone()
                if cast(int, count_row["count"]) != cast(int, row["key_count"]):
                    return False
                if cast(str, row["kind"]) == "generate":
                    checksum = _checksum(
                        tuple(r)
                        for r in self._conn.execute(
                            "SELECT original_id, nkey FROM nkeys "
                            "WHERE version = ? ORDER BY original_id",
                            (version,),
                        )
                    )
                    if checksum != row["checksum"]:
                        return False
                else:
                    change_row = self._conn.execute(
                        "SELECT COUNT(*) AS count FROM changes WHERE version = ?",
                        (version,),
                    ).fetchone()
                    change_count = cast(int, change_row["count"])
                    if change_count != cast(int, row["change_count"]):
                        return False
                    if change_count != cast(int, row["key_count"]):
                        return False
                    checksum = _checksum(
                        tuple(r)
                        for r in self._conn.execute(
                            "SELECT original_id, old_key, new_key FROM changes "
                            "WHERE version = ? ORDER BY original_id",
                            (version,),
                        )
                    )
                    if checksum != row["checksum"]:
                        return False
            if confirmed_versions:
                return confirmed == max(confirmed_versions)
            return confirmed == 0
        except (sqlite3.Error, KeyError, TypeError, ValueError):
            return False


class KeyStoreView:
    """A read-only view of a :class:`KeyStore` pinned to one version.

    Versions are immutable once confirmed, so a view keeps returning its
    own version's results even while another batch confirms newer rules.
    """

    def __init__(self, store: KeyStore, version: int) -> None:
        self._store = store
        self._version = store._resolve_version(version)

    @property
    def version(self) -> int:
        return self._version

    def rules(self) -> Categories:
        return self._store.rules(self._version)

    def lookup(self, original: str) -> Optional[str]:
        return self._store.lookup(original, self._version)

    def find_originals(self, key: Optional[str]) -> List[str]:
        return self._store.find_originals(key, self._version)


class Revision:
    """An isolated draft of replacement rules, confirmed via commit()."""

    def __init__(self, store: KeyStore, base_version: int, rules: Categories) -> None:
        self._store = store
        self._base_version = base_version
        self._rules: Categories = dict(rules)
        self._closed = False

    @property
    def base_version(self) -> int:
        """The version this draft's rules were copied from."""
        return self._base_version

    @property
    def rules(self) -> Categories:
        """A copy of the draft rules as currently edited."""
        return dict(self._rules)

    def set(self, category: str, replacement: Optional[str]) -> None:
        """Replace characters of a category (None or "" deletes them)."""
        if category not in CATEGORY_BITS:
            raise ValueError(f"unknown unicode category: {category!r}")
        self._rules[category] = replacement

    def keep(self, category: str) -> None:
        """Stop replacing a category: its characters are kept as-is."""
        if category not in CATEGORY_BITS:
            raise ValueError(f"unknown unicode category: {category!r}")
        self._rules.pop(category, None)

    def commit(
        self,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        on_chunk: Optional[ChunkCallback] = None,
    ) -> RevisionResult:
        """Confirm the draft: recompute affected originals in committed
        chunks and return the values that actually changed."""
        if self._closed:
            raise KeyStoreError("revision is already closed")
        result = self._store._commit_revision(self, chunk_size, on_chunk)
        self._closed = True
        return result

    def discard(self) -> None:
        """Abandon the draft; the confirmed rules stay untouched."""
        self._closed = True
