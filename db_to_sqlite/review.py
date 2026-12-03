"""Build an externally reviewable SQLite copy of a ticket database.

``db-to-sqlite --redact`` replaces a value with ``***``.  That hides a number,
but it also destroys JOINs between a work ticket and the allowance details that
refer to it, and it collapses two distinct tickets that happen to have identical
visible values.

This module keeps the existing visible redaction and adds an opaque surrogate
key for every real source ticket.  A surrogate is derived with a secret kept in
a sidecar state database, scoped to one delivery id, and never contains the
source primary key.  Re-running an import reuses the stored key rather than
allocating a fresh sequence, so a late supplemental load keeps the same JOIN.

Each published file is built in a temporary file and atomically renamed into
place.  An interrupted build therefore leaves the previous signed snapshot
untouched.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

REDACTED = "***"
DEFAULT_TICKET_TABLES = ("work_tickets", "tickets", "ticket")
DEFAULT_SURROGATE_COLUMN = "ticket_key"
DEFAULT_STATUS_COLUMN = "ticket_ref_status"
FORMAT_VERSION = 1

STATUS_LINKED = "linked"
STATUS_NO_REFERENCE = "no_reference"
STATUS_PENDING_TARGET = "pending_target"
STATUS_NOT_PERMITTED = "not_permitted"


class ReviewError(Exception):
    """A review export cannot be completed safely."""


class InjectedInterruption(ReviewError):
    """Used by tests to simulate a process dying during a build."""


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sqlite_path(source: str) -> str:
    """Accept a plain path or a SQLAlchemy-style SQLite URL."""
    source = str(source)
    for prefix in ("sqlite:///", "sqlite://"):
        if source.startswith(prefix):
            source = source[len(prefix) :]
            break
    return os.path.abspath(source)


def _canonical_key(value: Any) -> Optional[str]:
    """A stable, type-aware representation of a source key value."""
    if value is None:
        return None
    if isinstance(value, bytes):
        return "blob:" + value.hex()
    if isinstance(value, bool):
        return "int:" + ("1" if value else "0")
    if isinstance(value, int):
        return "int:" + str(value)
    if isinstance(value, float):
        return "float:" + repr(value)
    return "text:" + str(value)


def _key_digest(secret: bytes, delivery_id: str, key: Any) -> str:
    canonical = _canonical_key(key)
    if canonical is None:
        raise ReviewError("A reference key must not be NULL")
    message = "key\0{}\0{}".format(delivery_id, canonical).encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _surrogate(secret: bytes, delivery_id: str, identity: str) -> str:
    message = "surrogate\0{}\0{}".format(delivery_id, identity).encode("utf-8")
    digest = hmac.new(secret, message, hashlib.sha256).digest()[:20]
    token = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "tk_" + token


def _detail_token(secret: bytes, delivery_id: str, value: Any) -> str:
    canonical = _canonical_key(value)
    if canonical is None:
        return "none"
    return (
        "d_"
        + hmac.new(
            secret,
            "detail\0{}\0{}".format(delivery_id, canonical).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:20]
    )


def _first(mapping: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _as_list(values: Any) -> List[Any]:
    if values is None:
        return []
    if isinstance(values, (list, tuple, set)):
        return list(values)
    return [values]


@dataclass(frozen=True)
class Rekey:
    """An approved link saying old and new source keys are the same ticket."""

    old_key: Any
    new_key: Any
    approval: Optional[str] = None
    approved: bool = True

    @classmethod
    def from_manifest(cls, item: Any) -> "Rekey":
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            approval = item[2] if len(item) > 2 else None
            return cls(item[0], item[1], approval, True)
        if isinstance(item, Mapping):
            old_key = _first(item, "old", "old_key", "old_ticket", "from", "from_key")
            new_key = _first(item, "new", "new_key", "new_ticket", "to", "to_key")
            approval = _first(
                item, "approval", "approval_id", "link_id", "authorization"
            )
            approved = bool(_first(item, "approved", "is_approved", default=True))
            if old_key is not None and new_key is not None:
                return cls(old_key, new_key, approval, approved)
        raise ReviewError("Invalid rekey entry: {!r}".format(item))


@dataclass
class ReviewConfig:
    source: str
    target: str
    state: str
    delivery_id: str
    ticket_table: Optional[str] = None
    ticket_pk: Optional[str] = None
    allowance_table: Optional[str] = None
    allowance_pk: Optional[str] = None
    allowance_fk: Optional[str] = None
    surrogate_column: str = DEFAULT_SURROGATE_COLUMN
    status_column: str = DEFAULT_STATUS_COLUMN
    allowed_references: Any = None
    rekeys: Tuple[Rekey, ...] = ()
    redact: Tuple[Tuple[str, str], ...] = ()
    include_other_fks: bool = False

    @classmethod
    def from_manifest(
        cls, manifest: Mapping[str, Any], **overrides: Any
    ) -> "ReviewConfig":
        ticket = _first(manifest, "ticket", "tickets", default={})
        if not isinstance(ticket, Mapping):
            ticket = {}
        allowance = _first(manifest, "allowance", "allowances", "reference", default={})
        if not isinstance(allowance, Mapping):
            allowance = {}

        def choose(
            name: str, *aliases: str, section: Optional[Mapping[str, Any]] = None
        ) -> Any:
            if overrides.get(name) is not None:
                return overrides[name]
            if section is not None:
                found = _first(section, name, *aliases)
                if found is not None:
                    return found
            return _first(manifest, name, *aliases)

        rekeys = tuple(
            item if isinstance(item, Rekey) else Rekey.from_manifest(item)
            for item in _as_list(
                _first(manifest, "rekeys", "rekey_links", "approved_rekeys", default=())
            )
        )
        redact = []
        redact_items = overrides.get("redact")
        if redact_items is None:
            redact_items = _first(manifest, "redact", "redacted", default=())
        if isinstance(redact_items, Mapping):
            for table_name, columns in redact_items.items():
                for column_name in _as_list(columns):
                    redact.append((table_name, column_name))
        else:
            for item in _as_list(redact_items):
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    redact.append((item[0], item[1]))
                elif isinstance(item, Mapping):
                    redact.append(
                        (
                            _first(item, "table", "table_name"),
                            _first(item, "column", "column_name"),
                        )
                    )
                else:
                    raise ReviewError("Invalid redact entry: {!r}".format(item))

        config = cls(
            source=overrides.get("source") or _first(manifest, "source", "source_db"),
            target=overrides.get("target")
            or _first(manifest, "target", "target_db", "path"),
            state=overrides.get("state") or _first(manifest, "state", "state_db"),
            delivery_id=overrides.get("delivery_id")
            or _first(manifest, "delivery_id", "delivery", "batch", "shipment"),
            ticket_table=choose("ticket_table", "table", "name", section=ticket),
            ticket_pk=choose(
                "ticket_pk", "pk", "primary_key", "id_column", section=ticket
            ),
            allowance_table=choose(
                "allowance_table", "table", "name", section=allowance
            ),
            allowance_pk=choose("allowance_pk", "pk", "primary_key", section=allowance),
            allowance_fk=choose(
                "allowance_fk", "ticket_fk", "reference_column", "fk", section=allowance
            ),
            surrogate_column=choose("surrogate_column", "key_column"),
            status_column=choose("status_column", "link_status_column"),
            allowed_references=overrides.get(
                "allowed_references",
                _first(
                    manifest,
                    "allowed_references",
                    "reference_permissions",
                    "permissions",
                    "allowed",
                    default=None,
                ),
            ),
            rekeys=rekeys,
            redact=tuple(redact),
            include_other_fks=bool(
                overrides.get(
                    "include_other_fks",
                    _first(manifest, "include_other_fks", default=False),
                )
            ),
        )
        if config.surrogate_column is None:
            config.surrogate_column = DEFAULT_SURROGATE_COLUMN
        if config.status_column is None:
            config.status_column = DEFAULT_STATUS_COLUMN
        return config

    def validate(self) -> None:
        if not self.source:
            raise ReviewError("A source database is required")
        if not self.target:
            raise ReviewError("A target database is required")
        if not self.delivery_id:
            raise ReviewError("A delivery_id is required")
        if not str(self.delivery_id).strip():
            raise ReviewError("delivery_id must not be blank")
        if self.state is None:
            self.state = self.target + ".review-state.sqlite"
        if not self.surrogate_column or not self.status_column:
            raise ReviewError("Surrogate and status column names must not be blank")
        if self.surrogate_column == self.status_column:
            raise ReviewError("Surrogate and status columns must be different")


def load_config(manifest_path: Optional[str] = None, **overrides: Any) -> ReviewConfig:
    manifest: Dict[str, Any] = {}
    if manifest_path:
        try:
            with open(manifest_path, "r", encoding="utf-8") as fp:
                manifest = json.load(fp)
        except (OSError, ValueError) as ex:
            raise ReviewError(
                "Could not read manifest {}: {}".format(manifest_path, ex)
            )
        if not isinstance(manifest, dict):
            raise ReviewError("Manifest must be a JSON object")
    permissions = overrides.pop("permissions_file", None)
    config = ReviewConfig.from_manifest(manifest, **overrides)
    if permissions:
        try:
            with open(permissions, "r", encoding="utf-8") as fp:
                config.allowed_references = json.load(fp)
        except (OSError, ValueError) as ex:
            raise ReviewError(
                "Could not read permissions {}: {}".format(permissions, ex)
            )
    config.validate()
    return config


def _table_info(conn: sqlite3.Connection, table: str) -> List[Dict[str, Any]]:
    return [
        {
            "cid": row[0],
            "name": row[1],
            "type": row[2] or "",
            "notnull": bool(row[3]),
            "default": row[4],
            "pk": int(row[5]),
        }
        for row in conn.execute("PRAGMA table_info({})".format(_quote(table)))
    ]


def _foreign_keys(conn: sqlite3.Connection, table: str) -> List[Dict[str, Any]]:
    return [
        {
            "id": row[0],
            "seq": row[1],
            "table": row[2],
            "from": row[3],
            "to": row[4],
        }
        for row in conn.execute("PRAGMA foreign_key_list({})".format(_quote(table)))
    ]


def _primary_keys(conn: sqlite3.Connection, table: str) -> List[str]:
    info = _table_info(conn, table)
    return [
        column["name"] for column in sorted(info, key=lambda c: c["pk"]) if column["pk"]
    ]


def _table_names(conn: sqlite3.Connection) -> List[str]:
    return [
        row[0]
        for row in conn.execute(
            "select name from sqlite_master "
            "where type = 'table' and name not like 'sqlite_%' order by name"
        )
    ]


@dataclass(frozen=True)
class Schema:
    ticket_table: str
    ticket_pk: str
    allowance_table: str
    allowance_pk: str
    allowance_fk: str


def discover_schema(
    conn: sqlite3.Connection,
    ticket_table: Optional[str] = None,
    allowance_table: Optional[str] = None,
    allowance_fk: Optional[str] = None,
) -> Schema:
    names = _table_names(conn)
    if not names:
        raise ReviewError("The source database contains no tables")
    pks = {table: _primary_keys(conn, table) for table in names}
    fks = {table: _foreign_keys(conn, table) for table in names}

    if ticket_table is None:
        preferred = [name for name in DEFAULT_TICKET_TABLES if name in names]
        if preferred:
            ticket_table = preferred[0]
        else:
            referenced = {fk["table"] for table_fks in fks.values() for fk in table_fks}
            candidates = [name for name in names if pks[name] and name in referenced]
            if not candidates:
                candidates = [name for name in names if pks[name]]
            if not candidates:
                raise ReviewError(
                    "Could not discover a ticket table with a primary key"
                )
            ticket_table = candidates[0]
    if ticket_table not in names:
        raise ReviewError("Ticket table does not exist: {}".format(ticket_table))
    if len(pks[ticket_table]) != 1:
        raise ReviewError(
            "Ticket table {} must have exactly one primary key column".format(
                ticket_table
            )
        )
    ticket_pk = pks[ticket_table][0]

    if allowance_table is None:
        candidates = []
        for name in names:
            if name == ticket_table:
                continue
            for fk in fks[name]:
                if fk["table"] == ticket_table and fk["from"]:
                    candidates.append(name)
                    break
        singular = ticket_table.rstrip("s")
        if not candidates:
            for name in names:
                if name == ticket_table or not pks[name]:
                    continue
                columns = [column["name"] for column in _table_info(conn, name)]
                if any(
                    column in (ticket_table + "_id", singular + "_id", "ticket_id")
                    for column in columns
                ):
                    candidates.append(name)
        if not candidates:
            raise ReviewError(
                "Could not discover a table referencing {}".format(ticket_table)
            )
        allowance_table = candidates[0]
    if allowance_table not in names:
        raise ReviewError("Allowance table does not exist: {}".format(allowance_table))
    if len(pks[allowance_table]) != 1:
        raise ReviewError(
            "Allowance table {} must have exactly one primary key column".format(
                allowance_table
            )
        )
    allowance_pk = pks[allowance_table][0]
    allowance_columns = [
        column["name"] for column in _table_info(conn, allowance_table)
    ]
    if allowance_fk is None:
        for fk in fks[allowance_table]:
            if fk["table"] == ticket_table and fk["from"]:
                allowance_fk = fk["from"]
                break
    if allowance_fk is None:
        singular = ticket_table.rstrip("s")
        for name in (ticket_table + "_id", singular + "_id", "ticket_id"):
            if name in allowance_columns:
                allowance_fk = name
                break
    if allowance_fk is None:
        raise ReviewError(
            "Could not discover the ticket reference column in {}".format(
                allowance_table
            )
        )
    if allowance_fk not in allowance_columns:
        raise ReviewError(
            "Column {} does not exist in {}".format(allowance_fk, allowance_table)
        )
    return Schema(ticket_table, ticket_pk, allowance_table, allowance_pk, allowance_fk)


@dataclass
class KeyRecord:
    key_hash: str
    identity: str
    surrogate: str
    issued: bool


class StateStore:
    """Sidecar state: opaque key mappings, rekey links, and pending ledger."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self._create_schema()

    def _create_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                delivery_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                last_batch TEXT
            );
            CREATE TABLE IF NOT EXISTS identities (
                delivery_id TEXT NOT NULL,
                identity TEXT NOT NULL,
                surrogate TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (delivery_id, identity),
                UNIQUE (delivery_id, surrogate)
            );
            CREATE TABLE IF NOT EXISTS tickets (
                delivery_id TEXT NOT NULL,
                key_hash TEXT NOT NULL,
                identity TEXT NOT NULL,
                surrogate TEXT NOT NULL,
                issued INTEGER NOT NULL DEFAULT 0,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                PRIMARY KEY (delivery_id, key_hash)
            );
            CREATE INDEX IF NOT EXISTS tickets_identity
                ON tickets(delivery_id, identity);
            CREATE TABLE IF NOT EXISTS rekeys (
                delivery_id TEXT NOT NULL,
                old_hash TEXT NOT NULL,
                new_hash TEXT NOT NULL,
                approval TEXT,
                status TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (delivery_id, old_hash, new_hash)
            );
            CREATE TABLE IF NOT EXISTS pending (
                delivery_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                subject TEXT NOT NULL,
                candidate TEXT NOT NULL,
                detail TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (delivery_id, kind, subject, candidate)
            );
            """
        )
        if (
            self.conn.execute("select 1 from meta where key='secret'").fetchone()
            is None
        ):
            self.conn.execute(
                "insert into meta(key, value) values ('secret', ?)",
                (secrets.token_hex(32),),
            )
        if (
            self.conn.execute(
                "select 1 from meta where key='format_version'"
            ).fetchone()
            is None
        ):
            self.conn.execute(
                "insert into meta(key, value) values ('format_version', ?)",
                (str(FORMAT_VERSION),),
            )

    @property
    def secret(self) -> bytes:
        return bytes.fromhex(
            self.conn.execute("select value from meta where key='secret'").fetchone()[0]
        )

    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    def close(self) -> None:
        self.conn.close()

    def delivery(self, delivery_id: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "select version, last_batch from deliveries where delivery_id=?",
            (delivery_id,),
        ).fetchone()
        return {"version": row[0] if row else 0, "last_batch": row[1] if row else None}

    def start_delivery(self, delivery_id: str) -> int:
        """Create a delivery and return the version number being built."""
        row = self.conn.execute(
            "select version from deliveries where delivery_id=?", (delivery_id,)
        ).fetchone()
        if row is None:
            self.conn.execute(
                "insert into deliveries(delivery_id, created_at, version) "
                "values (?, ?, 0)",
                (delivery_id, _now()),
            )
            return 1
        return int(row[0]) + 1

    def finish_delivery(self, delivery_id: str, batch_id: Optional[str]) -> None:
        self.conn.execute(
            "update deliveries set version=version+1, last_batch=? where delivery_id=?",
            (batch_id, delivery_id),
        )

    def record(self, delivery_id: str, key: Any) -> Optional[KeyRecord]:
        key_hash = _key_digest(self.secret, delivery_id, key)
        row = self.conn.execute(
            "select key_hash, identity, surrogate, issued from tickets "
            "where delivery_id=? and key_hash=?",
            (delivery_id, key_hash),
        ).fetchone()
        if row is None:
            return None
        return KeyRecord(row[0], row[1], row[2], bool(row[3]))

    def reserve(self, delivery_id: str, key: Any) -> KeyRecord:
        existing = self.record(delivery_id, key)
        if existing is not None:
            self.conn.execute(
                "update tickets set last_seen=? where delivery_id=? and key_hash=?",
                (_now(), delivery_id, existing.key_hash),
            )
            return existing
        key_hash = _key_digest(self.secret, delivery_id, key)
        identity = key_hash
        surrogate = self.surrogate_for_identity(delivery_id, identity)
        self._ensure_identity(delivery_id, identity, surrogate)
        self.conn.execute(
            "insert into tickets(delivery_id, key_hash, identity, surrogate, issued, "
            "first_seen, last_seen) values (?, ?, ?, ?, 0, ?, ?)",
            (delivery_id, key_hash, identity, surrogate, _now(), _now()),
        )
        return KeyRecord(key_hash, identity, surrogate, False)

    def surrogate_for_identity(self, delivery_id: str, identity: str) -> str:
        row = self.conn.execute(
            "select surrogate from identities where delivery_id=? and identity=?",
            (delivery_id, identity),
        ).fetchone()
        if row:
            return row[0]
        return _surrogate(self.secret, delivery_id, identity)

    def _ensure_identity(self, delivery_id: str, identity: str, surrogate: str) -> None:
        row = self.conn.execute(
            "select identity from identities where delivery_id=? and surrogate=?",
            (delivery_id, surrogate),
        ).fetchone()
        if row and row[0] != identity:
            raise ReviewError(
                "Surrogate collision in delivery {}; refusing to merge tickets".format(
                    delivery_id
                )
            )
        self.conn.execute(
            "insert or ignore into identities(delivery_id, identity, surrogate, created_at) "
            "values (?, ?, ?, ?)",
            (delivery_id, identity, surrogate, _now()),
        )

    def adopt(self, delivery_id: str, old: KeyRecord, new_key: Any) -> KeyRecord:
        """Make ``new_key`` resolve to the same identity and surrogate as ``old``."""
        new_hash = _key_digest(self.secret, delivery_id, new_key)
        existing = self.record(delivery_id, new_key)
        if existing is not None:
            if existing.identity != old.identity and existing.issued:
                raise ReviewError("Candidate key is already issued to another ticket")
            if existing.identity != old.identity and not existing.issued:
                # The key was first seen in this import before its rekey link
                # was applied; rebind it to the original identity.
                pass
        self._ensure_identity(delivery_id, old.identity, old.surrogate)
        if existing is None:
            self.conn.execute(
                "insert into tickets(delivery_id, key_hash, identity, surrogate, issued, "
                "first_seen, last_seen) values (?, ?, ?, ?, 0, ?, ?)",
                (delivery_id, new_hash, old.identity, old.surrogate, _now(), _now()),
            )
        else:
            self.conn.execute(
                "update tickets set identity=?, surrogate=?, last_seen=? "
                "where delivery_id=? and key_hash=?",
                (old.identity, old.surrogate, _now(), delivery_id, new_hash),
            )
            self.conn.execute(
                "update tickets set identity=?, surrogate=? where delivery_id=? "
                "and identity=?",
                (old.identity, old.surrogate, delivery_id, existing.identity),
            )
        return KeyRecord(new_hash, old.identity, old.surrogate, False)

    def record_rekey(
        self,
        delivery_id: str,
        rekey: Rekey,
        status: str,
        reason: str = "",
    ) -> None:
        self.conn.execute(
            "insert or replace into rekeys(delivery_id, old_hash, new_hash, approval, "
            "status, reason, created_at) values (?, ?, ?, ?, ?, ?, ?)",
            (
                delivery_id,
                _key_digest(self.secret, delivery_id, rekey.old_key),
                _key_digest(self.secret, delivery_id, rekey.new_key),
                rekey.approval,
                status,
                reason,
                _now(),
            ),
        )

    def record_pending(
        self,
        delivery_id: str,
        kind: str,
        subject: str,
        candidate: str,
        detail: str,
        status: str = "pending",
    ) -> None:
        self.conn.execute(
            "insert or replace into pending(delivery_id, kind, subject, candidate, "
            "detail, status, created_at) values (?, ?, ?, ?, ?, ?, ?)",
            (delivery_id, kind, subject, candidate, detail, status, _now()),
        )

    def reconcile_published(
        self, delivery_id: str, published_surrogates: Iterable[str]
    ) -> None:
        """Mark identities already present in the published file as issued."""
        for surrogate in published_surrogates:
            row = self.conn.execute(
                "select identity from identities where delivery_id=? and surrogate=?",
                (delivery_id, surrogate),
            ).fetchone()
            if row:
                self.conn.execute(
                    "update tickets set issued=1 where delivery_id=? and identity=?",
                    (delivery_id, row[0]),
                )

    def mark_issued(
        self,
        delivery_id: str,
        key_hashes: Iterable[str],
        identities: Optional[Iterable[str]] = None,
    ) -> None:
        for key_hash in key_hashes:
            self.conn.execute(
                "update tickets set issued=1 where delivery_id=? and key_hash=?",
                (delivery_id, key_hash),
            )
        for identity in identities or ():
            self.conn.execute(
                "update tickets set issued=1 where delivery_id=? and identity=?",
                (delivery_id, identity),
            )


@dataclass
class TicketRow:
    source_key: Any
    key_record: KeyRecord
    values: Dict[str, Any]


def _source_type(declared: str) -> str:
    text = (declared or "").upper()
    if "INT" in text:
        return "INTEGER"
    if "REAL" in text or "FLOA" in text or "DOUB" in text:
        return "REAL"
    if "BLOB" in text:
        return "BLOB"
    return "TEXT"


def _read_rows(
    conn: sqlite3.Connection, table: str, order_by: Optional[str] = None
) -> List[sqlite3.Row]:
    sql = "select * from {}".format(_quote(table))
    if order_by:
        sql += " order by {}".format(_quote(order_by))
    return list(conn.execute(sql))


def _redaction_map(
    config: ReviewConfig, schema: Schema, ticket_columns: Sequence[Mapping[str, Any]]
) -> Dict[str, set]:
    redact_map: Dict[str, set] = {}
    for table, column in config.redact:
        redact_map.setdefault(table, set()).add(column)
    redact_map.setdefault(schema.ticket_table, set()).add(schema.ticket_pk)
    redact_map.setdefault(schema.allowance_table, set()).add(schema.allowance_fk)
    # Refuse to silently re-redact a column that does not exist; that usually
    # indicates a manifest typo that could expose a real number.
    known = {
        schema.ticket_table: {column["name"] for column in ticket_columns},
    }
    for table, columns in redact_map.items():
        if table in known:
            missing = columns - known[table]
            if missing:
                raise ReviewError(
                    "Redact column(s) {} do not exist in {}".format(
                        ", ".join(sorted(missing)), table
                    )
                )
    return redact_map


def _apply_rekeys(
    store: StateStore,
    delivery_id: str,
    rows: Sequence[TicketRow],
    rekeys: Sequence[Any],
) -> Tuple[List[TicketRow], List[Dict[str, Any]]]:
    """Apply approved rekey links; never merge unapproved or ambiguous tickets."""
    rekeys = [
        item if isinstance(item, Rekey) else Rekey.from_manifest(item)
        for item in rekeys
    ]
    by_hash = {row.key_record.key_hash: row for row in rows}
    pending_rows: List[Dict[str, Any]] = []

    def wait(old_hash: str, new_hash: str, reason: str) -> None:
        pending_rows.append(
            {
                "detail_key": "rekey:"
                + _detail_token(store.secret, delivery_id, old_hash),
                "surrogate_key": None,
                "kind": "rekey",
                "status": "pending_review",
                "reason": reason,
            }
        )

    for rekey in sorted(
        rekeys, key=lambda r: (_canonical_key(r.old_key), _canonical_key(r.new_key))
    ):
        old_hash = _key_digest(store.secret, delivery_id, rekey.old_key)
        new_hash = _key_digest(store.secret, delivery_id, rekey.new_key)
        old = by_hash.get(old_hash)
        new = by_hash.get(new_hash)
        if not rekey.approved:
            store.record_rekey(delivery_id, rekey, "pending", "not approved")
            store.record_pending(
                delivery_id, "rekey", old_hash, new_hash, "rekey is not approved"
            )
            wait(old_hash, new_hash, "rekey is not approved")
            continue

        old_record = (
            old.key_record
            if old is not None
            else store.record(delivery_id, rekey.old_key)
        )
        if old_record is None:
            # Reserve the old key even before its source row arrives.  This
            # pins the original surrogate so a late reference joins the same
            # ticket after the approved rekey.
            old_record = store.reserve(delivery_id, rekey.old_key)
        new_record = (
            new.key_record
            if new is not None
            else store.record(delivery_id, rekey.new_key)
        )

        if new_record is not None and new_record.identity != old_record.identity:
            if new_record.issued:
                # The candidate new key is already published for a different
                # real ticket.  Keep both tickets and their details separate.
                store.record_rekey(
                    delivery_id,
                    rekey,
                    "pending",
                    "new key is issued to another ticket",
                )
                store.record_pending(
                    delivery_id,
                    "rekey",
                    old_hash,
                    new_hash,
                    "new key is issued to another ticket",
                )
                wait(old_hash, new_hash, "new key is issued to another ticket")
                continue

        if old is None and new is None:
            store.adopt(delivery_id, old_record, rekey.new_key)
            store.record_rekey(delivery_id, rekey, "linked", "no source rows")
            continue
        if old is None:
            adopted = store.adopt(delivery_id, old_record, rekey.new_key)
            store.record_rekey(delivery_id, rekey, "linked", "adopted new key")
            values = dict(new.values)
            by_hash[new_hash] = TicketRow(rekey.new_key, adopted, values)
            continue
        if new is None:
            store.adopt(delivery_id, old_record, rekey.new_key)
            store.record_rekey(delivery_id, rekey, "linked", "reserved new key")
            continue

        if old_record.identity != new_record.identity:
            adopted = store.adopt(delivery_id, old_record, rekey.new_key)
            store.record_rekey(delivery_id, rekey, "linked", "merged approved forms")
            by_hash[new_hash] = TicketRow(rekey.new_key, adopted, new.values)
            del by_hash[old_hash]
        else:
            # Both forms are present and already share an identity: publish one
            # row, preferring the approved new form.
            by_hash[new_hash] = TicketRow(rekey.new_key, new_record, new.values)
            del by_hash[old_hash]
            store.record_rekey(
                delivery_id, rekey, "linked", "keys already share identity"
            )
    return list(by_hash.values()), pending_rows


def _permission_layers(
    store: StateStore,
    config: ReviewConfig,
    ticket_rows: Sequence[TicketRow],
) -> Tuple[Optional[set], Optional[set], Optional[set]]:
    """Return permitted identities, surrogates, and allowance row keys.

    ``None`` means that layer is unrestricted.  Permissions are expanded from a
    manifest list that may contain source ticket keys, already issued
    surrogates, or specific allowance primary keys.
    """
    allowed = config.allowed_references
    if allowed is None:
        return None, None, None
    ticket_values: List[Any] = []
    allowance_values: List[Any] = []
    identity_values: List[Any] = []
    surrogate_values: List[Any] = []
    if isinstance(allowed, Mapping):
        ticket_values = _as_list(
            _first(allowed, "tickets", "ticket", "ticket_keys", default=())
        )
        allowance_values = _as_list(
            _first(allowed, "allowances", "allowance", "rows", "references", default=())
        )
        identity_values = _as_list(_first(allowed, "identities", default=()))
        surrogate_values = _as_list(_first(allowed, "surrogates", default=()))
    elif isinstance(allowed, (list, tuple)):
        for item in allowed:
            if isinstance(item, Mapping):
                if _first(item, "ticket", "ticket_key", default=None) is not None:
                    ticket_values.append(_first(item, "ticket", "ticket_key"))
                elif (
                    _first(item, "allowance", "allowance_key", default=None) is not None
                ):
                    allowance_values.append(_first(item, "allowance", "allowance_key"))
                elif _first(item, "surrogate", default=None) is not None:
                    surrogate_values.append(_first(item, "surrogate"))
                elif _first(item, "identity", default=None) is not None:
                    identity_values.append(_first(item, "identity"))
                else:
                    raise ReviewError("Invalid permission entry: {!r}".format(item))
            else:
                ticket_values.append(item)
    else:
        raise ReviewError("allowed_references must be a list or an object")

    identities = {str(value) for value in identity_values}
    surrogates = {str(value) for value in surrogate_values}
    for value in ticket_values:
        found = store.record(config.delivery_id, value)
        if found:
            identities.add(found.identity)
            surrogates.add(found.surrogate)
        else:
            identities.add(_key_digest(store.secret, config.delivery_id, value))
    for row in ticket_rows:
        if row.key_record.identity in identities:
            surrogates.add(row.key_record.surrogate)
    rows = {_canonical_key(value) for value in allowance_values}
    if not allowance_values:
        rows = None
    return identities, surrogates, rows


def _copy_table(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[Mapping[str, Any]],
    rows: Iterable[Mapping[str, Any]],
    pk: Optional[str],
    extra_columns: Sequence[Tuple[str, str]],
    foreign_key: Optional[Tuple[str, str]],
) -> None:
    definitions = []
    for column in columns:
        definitions.append(
            "{} {}".format(_quote(column["name"]), _source_type(column["type"]))
        )
    for name, declared_type in extra_columns:
        definitions.append("{} {}".format(_quote(name), declared_type))
    if pk:
        definitions.append("PRIMARY KEY ({})".format(_quote(pk)))
    if foreign_key:
        column, other_table = foreign_key
        definitions.append(
            "FOREIGN KEY ({}) REFERENCES {}({})".format(
                _quote(column), _quote(other_table), _quote(column)
            )
        )
    conn.execute("CREATE TABLE {} ({})".format(_quote(table), ", ".join(definitions)))
    names = [column["name"] for column in columns] + [name for name, _ in extra_columns]
    conn.executemany(
        "INSERT INTO {} ({}) VALUES ({})".format(
            _quote(table),
            ", ".join(_quote(name) for name in names),
            ", ".join("?" for _ in names),
        ),
        [[row.get(name) for name in names] for row in rows],
    )


def _audit_target(
    conn: sqlite3.Connection,
    schema: Schema,
    surrogate_column: str,
    status_column: str,
    source_ticket_keys: Optional[Iterable[Any]] = None,
) -> None:
    """Refuse to publish a snapshot that exposes a key or breaks a link."""
    ticket_values = [
        row[0]
        for row in conn.execute(
            "select {} from {}".format(
                _quote(schema.ticket_pk), _quote(schema.ticket_table)
            )
        )
    ]
    allowance_values = [
        row[0]
        for row in conn.execute(
            "select {} from {}".format(
                _quote(schema.allowance_fk), _quote(schema.allowance_table)
            )
        )
    ]
    if any(value != REDACTED for value in ticket_values):
        raise ReviewError("A source ticket primary key was not redacted")
    if any(value != REDACTED for value in allowance_values):
        raise ReviewError("A source ticket reference was not redacted")
    violations = list(
        conn.execute(
            "PRAGMA foreign_key_check({})".format(_quote(schema.allowance_table))
        )
    )
    if violations:
        raise ReviewError(
            "Target has {} dangling foreign key(s)".format(len(violations))
        )
    surrogate_values = [
        row[0]
        for row in conn.execute(
            "select {} from {}".format(
                _quote(surrogate_column), _quote(schema.ticket_table)
            )
        )
    ]
    if any(value is None or value == REDACTED for value in surrogate_values):
        raise ReviewError("A surrogate key is NULL or uses the redaction marker")
    if len(set(surrogate_values)) != len(surrogate_values):
        raise ReviewError("Surrogate keys are not unique")
    if source_ticket_keys is not None:
        source_strings = {
            str(key)
            for key in source_ticket_keys
            if key is not None and len(str(key)) > 2
        }
        # The only place a redacted source key may appear is inside its own
        # redacted column.  Check every other published value byte-for-byte so
        # a source key cannot leak through a surrogate, a memo, or metadata.
        for table, ignore in (
            (schema.ticket_table, {schema.ticket_pk}),
            (schema.allowance_table, {schema.allowance_fk}),
        ):
            info = list(conn.execute("PRAGMA table_info({})".format(_quote(table))))
            for column in info:
                name = column[1]
                if name in ignore:
                    continue
                for row in conn.execute(
                    "select {0} from {1} where {0} is not null".format(
                        _quote(name), _quote(table)
                    )
                ):
                    if str(row[0]) in source_strings:
                        raise ReviewError(
                            "Source ticket key leaked through {} . {}".format(
                                table, name
                            )
                        )
    for row in conn.execute(
        "select {0}, {1} from {2}".format(
            _quote(surrogate_column),
            _quote(status_column),
            _quote(schema.allowance_table),
        )
    ):
        if row[0] is None and row[1] == STATUS_LINKED:
            raise ReviewError("A linked allowance row has no surrogate target")


def _atomic_install(temp_path: str, target_path: str) -> None:
    with open(temp_path, "rb") as fp:
        os.fsync(fp.fileno())
    os.replace(temp_path, target_path)
    try:
        directory = os.path.dirname(os.path.abspath(target_path))
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def build_review(
    config: ReviewConfig,
    interrupt: Optional[Callable[[str], None]] = None,
    batch_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a review snapshot and atomically replace ``config.target``.

    ``interrupt`` is a test hook invoked at named checkpoints.  If it raises,
    the old target and the old sidecar state remain unchanged.
    """
    config.validate()
    source_path = _sqlite_path(config.source)
    if not os.path.exists(source_path):
        raise ReviewError("Source database does not exist: {}".format(source_path))
    target_path = os.path.abspath(config.target)
    os.makedirs(os.path.dirname(target_path) or ".", exist_ok=True)

    source = sqlite3.connect(
        "file:{}?mode=ro".format(source_path.replace("?", "%3f")), uri=True
    )
    source.row_factory = sqlite3.Row
    store = StateStore(config.state)
    temp_path = None
    target = None
    installed = False
    try:
        schema = discover_schema(
            source, config.ticket_table, config.allowance_table, config.allowance_fk
        )
        if config.ticket_pk and config.ticket_pk != schema.ticket_pk:
            raise ReviewError(
                "Ticket primary key is {}, not {}".format(
                    schema.ticket_pk, config.ticket_pk
                )
            )
        if config.allowance_pk and config.allowance_pk != schema.allowance_pk:
            raise ReviewError(
                "Allowance primary key is {}, not {}".format(
                    schema.allowance_pk, config.allowance_pk
                )
            )
        ticket_columns = _table_info(source, schema.ticket_table)
        allowance_columns = _table_info(source, schema.allowance_table)
        ticket_names = {column["name"] for column in ticket_columns}
        allowance_names = {column["name"] for column in allowance_columns}
        if config.surrogate_column in ticket_names | allowance_names:
            raise ReviewError(
                "Column {} already exists in the source".format(config.surrogate_column)
            )
        if config.status_column in allowance_names:
            raise ReviewError(
                "Column {} already exists in {}".format(
                    config.status_column, schema.allowance_table
                )
            )
        redact_map = _redaction_map(config, schema, ticket_columns)

        published = _published_meta(target_path)
        if published.get("delivery_id") == config.delivery_id:
            store.reconcile_published(
                config.delivery_id,
                _published_surrogates(
                    target_path,
                    published.get("ticket_table"),
                    published.get("ticket_surrogate_column"),
                ),
            )
        store.begin()
        store.start_delivery(config.delivery_id)

        ticket_rows: List[TicketRow] = []
        for row in _read_rows(source, schema.ticket_table, schema.ticket_pk):
            values = {name: row[name] for name in ticket_names}
            for column in redact_map.get(schema.ticket_table, ()):
                values[column] = REDACTED
            key = row[schema.ticket_pk]
            if key is None:
                raise ReviewError("A source ticket has a NULL primary key")
            record = store.reserve(config.delivery_id, key)
            values[config.surrogate_column] = record.surrogate
            ticket_rows.append(TicketRow(key, record, values))

        ticket_rows, rekey_pending = _apply_rekeys(
            store, config.delivery_id, ticket_rows, config.rekeys
        )
        for row in ticket_rows:
            row.values[config.surrogate_column] = row.key_record.surrogate
        identities, surrogates, rows = _permission_layers(store, config, ticket_rows)
        current_surrogates = {row.key_record.surrogate for row in ticket_rows}

        # No two distinct identities may share a surrogate in a delivery.
        seen = {}
        for row in ticket_rows:
            surrogate = row.key_record.surrogate
            if surrogate in seen and seen[surrogate] != row.key_record.identity:
                raise ReviewError("Two tickets would share a surrogate key")
            seen[surrogate] = row.key_record.identity

        link_rows: List[Dict[str, Any]] = []
        pending_rows: List[Dict[str, Any]] = list(rekey_pending)
        for row in _read_rows(source, schema.allowance_table, schema.allowance_pk):
            values = {name: row[name] for name in allowance_names}
            for column in redact_map.get(schema.allowance_table, ()):
                values[column] = REDACTED
            raw_key = row[schema.allowance_fk]
            raw_pk = row[schema.allowance_pk]
            if rows is not None and _canonical_key(raw_pk) not in rows:
                status, surrogate = STATUS_NOT_PERMITTED, None
                reason = "detail row is not permitted in this batch"
            elif raw_key is None:
                status, surrogate = STATUS_NO_REFERENCE, None
                reason = "detail has no ticket reference"
            else:
                record = store.record(config.delivery_id, raw_key)
                if record is None or record.surrogate not in current_surrogates:
                    status, surrogate = STATUS_PENDING_TARGET, None
                    reason = "referenced ticket is not present in this import"
                elif identities is not None and record.identity not in identities:
                    status, surrogate = STATUS_NOT_PERMITTED, None
                    reason = "ticket permission is not present in this batch"
                elif surrogates is not None and record.surrogate not in surrogates:
                    status, surrogate = STATUS_NOT_PERMITTED, None
                    reason = "ticket permission is not present in this batch"
                else:
                    status, surrogate = STATUS_LINKED, record.surrogate
                    reason = ""
            values[config.surrogate_column] = surrogate
            values[config.status_column] = status
            link_rows.append(values)
            if status in (STATUS_PENDING_TARGET, STATUS_NOT_PERMITTED):
                detail = _detail_token(store.secret, config.delivery_id, raw_pk)
                pending_rows.append(
                    {
                        "detail_key": "allowance:" + detail,
                        "kind": "allowance",
                        "surrogate": surrogate,
                        "status": status,
                        "reason": reason,
                    }
                )
                store.record_pending(
                    config.delivery_id,
                    "allowance",
                    detail,
                    _detail_token(store.secret, config.delivery_id, raw_key)
                    if raw_key is not None
                    else "none",
                    reason,
                )

        fd, temp_path = tempfile.mkstemp(
            prefix=".review-", suffix=".db", dir=os.path.dirname(target_path)
        )
        os.close(fd)
        target = sqlite3.connect(temp_path, isolation_level=None)
        target.execute("PRAGMA foreign_keys=OFF")
        target.execute(
            "CREATE TABLE _review_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        meta = {
            "format_version": str(FORMAT_VERSION),
            "version": str(store.delivery(config.delivery_id)["version"] + 1),
            "delivery_id": config.delivery_id,
            "ticket_table": schema.ticket_table,
            "ticket_surrogate_column": config.surrogate_column,
            "allowance_table": schema.allowance_table,
            "allowance_status_column": config.status_column,
            "built_at": _now(),
        }
        if batch_id:
            meta["batch_id"] = batch_id
        target.executemany(
            "insert into _review_meta(key, value) values (?, ?)", meta.items()
        )

        _copy_table(
            target,
            schema.ticket_table,
            [
                {
                    "name": column["name"],
                    "type": (
                        "TEXT"
                        if column["name"] in redact_map.get(schema.ticket_table, ())
                        else column["type"]
                    ),
                }
                for column in ticket_columns
            ],
            [
                row.values
                for row in sorted(ticket_rows, key=lambda row: row.key_record.surrogate)
            ],
            config.surrogate_column,
            ((config.surrogate_column, "TEXT"),),
            None,
        )
        _copy_table(
            target,
            schema.allowance_table,
            [
                {
                    "name": column["name"],
                    "type": (
                        "TEXT"
                        if column["name"] in redact_map.get(schema.allowance_table, ())
                        else column["type"]
                    ),
                }
                for column in allowance_columns
            ],
            link_rows,
            None,
            (
                (config.surrogate_column, "TEXT"),
                (config.status_column, "TEXT"),
            ),
            (config.surrogate_column, schema.ticket_table),
        )
        target.execute(
            "CREATE INDEX {} ON {} ({})".format(
                _quote("idx_{}_surrogate".format(schema.allowance_table)),
                _quote(schema.allowance_table),
                _quote(config.surrogate_column),
            )
        )
        target.execute(
            "CREATE TABLE _review_pending ("
            "detail_key TEXT PRIMARY KEY, "
            "kind TEXT NOT NULL, "
            "surrogate_key TEXT, "
            "status TEXT NOT NULL, "
            "reason TEXT NOT NULL)"
        )
        if pending_rows:
            target.executemany(
                "insert into _review_pending"
                "(detail_key, kind, surrogate_key, status, reason) "
                "values (?, ?, ?, ?, ?)",
                [
                    (
                        row["detail_key"],
                        row.get("kind", "allowance"),
                        row.get("surrogate"),
                        row["status"],
                        row["reason"],
                    )
                    for row in pending_rows
                ],
            )
        target.commit()
        _audit_target(
            target,
            schema,
            config.surrogate_column,
            config.status_column,
            source_ticket_keys=[row.source_key for row in ticket_rows],
        )
        target.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        target.close()
        target = None

        if interrupt:
            interrupt("before_install")
        _atomic_install(temp_path, target_path)
        temp_path = None
        installed = True
        if interrupt:
            interrupt("after_install_before_state_commit")
        store.mark_issued(
            config.delivery_id,
            [row.key_record.key_hash for row in ticket_rows],
            identities={row.key_record.identity for row in ticket_rows},
        )
        store.finish_delivery(config.delivery_id, batch_id)
        store.commit()

        return {
            "delivery_id": config.delivery_id,
            "version": store.delivery(config.delivery_id)["version"],
            "ticket_rows": len(ticket_rows),
            "allowance_rows": len(link_rows),
            "linked": sum(
                1 for row in link_rows if row[config.status_column] == STATUS_LINKED
            ),
            "pending": len(pending_rows),
            "target": target_path,
        }
    except Exception:
        if target is not None:
            try:
                target.close()
            except Exception:
                pass
        store.rollback()
        raise
    finally:
        source.close()
        store.close()
        if temp_path and not installed:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass


def _published_surrogates(
    target_path: str, table: Optional[str], column: Optional[str]
) -> List[str]:
    if not os.path.exists(target_path) or not table or not column:
        return []
    conn = sqlite3.connect(
        "file:{}?mode=ro".format(target_path.replace("?", "%3f")), uri=True
    )
    try:
        return [
            row[0]
            for row in conn.execute(
                "select {} from {}".format(_quote(column), _quote(table))
            )
            if row[0] is not None
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _published_meta(target_path: str) -> Dict[str, str]:
    """Read review metadata from the currently published file, if any."""
    if not os.path.exists(target_path):
        return {}
    conn = sqlite3.connect(
        "file:{}?mode=ro".format(target_path.replace("?", "%3f")), uri=True
    )
    try:
        return dict(conn.execute("select key, value from _review_meta"))
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def describe_review(path: str) -> Dict[str, Any]:
    conn = sqlite3.connect(
        "file:{}?mode=ro".format(os.path.abspath(path).replace("?", "%3f")), uri=True
    )
    try:
        meta = dict(conn.execute("select key, value from _review_meta"))
        pending = [
            {
                "detail_key": row[0],
                "kind": row[1],
                "surrogate_key": row[2],
                "status": row[3],
                "reason": row[4],
            }
            for row in conn.execute(
                "select detail_key, kind, surrogate_key, status, reason "
                "from _review_pending order by kind, detail_key"
            )
        ]
        return {"meta": meta, "pending": pending}
    finally:
        conn.close()
