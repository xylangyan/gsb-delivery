"""Persistent settlement store with immutable download credentials.

A published batch is snapshotted by version.  A download credential pins the
batch and version it was issued for, so a reader that keeps the credential
always sees one coherent version in its header, its pages and its total even
when the batch is published again in the meantime.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from .batch import (
    Authorization,
    Batch,
    LegacyGroupReceipt,
    LegacyView,
    Line,
    LineStatus,
)
from .money import Amount, AmountError, AmountState


SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id       TEXT NOT NULL,
    version        INTEGER NOT NULL,
    official_total TEXT NOT NULL,
    official_state TEXT NOT NULL,
    official_raw   TEXT,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (batch_id, version)
);

CREATE TABLE IF NOT EXISTS line_items (
    batch_id       TEXT NOT NULL,
    version        INTEGER NOT NULL,
    seq            INTEGER NOT NULL,
    line_key       TEXT NOT NULL,
    amount         TEXT,
    amount_state   TEXT NOT NULL,
    amount_raw     TEXT,
    scale          INTEGER,
    sign           INTEGER,
    description    TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL,
    pending_reason TEXT,
    PRIMARY KEY (batch_id, version, line_key)
);

CREATE INDEX IF NOT EXISTS idx_line_items_order
    ON line_items(batch_id, version, seq);

CREATE TABLE IF NOT EXISTS authorization_groups (
    batch_id   TEXT NOT NULL,
    version    INTEGER NOT NULL,
    group_id   TEXT NOT NULL,
    cents      INTEGER NOT NULL,
    line_keys  TEXT NOT NULL,
    PRIMARY KEY (batch_id, version, group_id)
);

CREATE TABLE IF NOT EXISTS credentials (
    credential_id TEXT PRIMARY KEY,
    batch_id      TEXT NOT NULL,
    version       INTEGER NOT NULL,
    total         TEXT NOT NULL,
    total_state   TEXT NOT NULL,
    total_raw     TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credential_pages (
    credential_id TEXT NOT NULL,
    page_no       INTEGER NOT NULL,
    page_token    TEXT NOT NULL,
    next_token    TEXT,
    delivered     TEXT NOT NULL,
    complete      INTEGER NOT NULL,
    has_next      INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (credential_id, page_no)
);

CREATE TABLE IF NOT EXISTS legacy_conversions (
    credential_id TEXT NOT NULL,
    group_id      TEXT NOT NULL,
    cents         INTEGER NOT NULL,
    line_keys     TEXT NOT NULL,
    receipt       TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (credential_id, group_id)
);

CREATE TABLE IF NOT EXISTS downloads (
    credential_id TEXT NOT NULL,
    batch_id      TEXT NOT NULL,
    version       INTEGER NOT NULL,
    total         TEXT NOT NULL,
    issued_at     TEXT NOT NULL,
    PRIMARY KEY (credential_id, batch_id)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _amount_from_row(
    value: Optional[str],
    state: str,
    raw: Optional[str],
) -> Amount:
    return Amount(
        Decimal(value) if value is not None else None,
        AmountState(state),
        raw,
    )


@dataclass(frozen=True)
class Page:
    """One page of a pinned download."""

    credential_id: str
    page_no: int
    page_token: str
    next_token: Optional[str]
    version: int
    lines: tuple[dict, ...]
    has_next: bool
    complete: bool

    def to_dict(self) -> dict:
        return {
            "credential_id": self.credential_id,
            "page_no": self.page_no,
            "page_token": self.page_token,
            "next_token": self.next_token,
            "version": self.version,
            "lines": list(self.lines),
            "has_next": self.has_next,
            "complete": self.complete,
        }


@dataclass(frozen=True)
class CredentialInfo:
    credential_id: str
    batch_id: str
    version: int
    total: Amount
    issued_at: str

    def to_dict(self) -> dict:
        return {
            "credential_id": self.credential_id,
            "batch_id": self.batch_id,
            "version": self.version,
            "total": self.total.to_dict(),
            "issued_at": self.issued_at,
        }


@dataclass(frozen=True)
class Publication:
    batch_id: str
    version: int
    official_total: Amount

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "version": self.version,
            "official_total": self.official_total.to_dict(),
        }


@dataclass(frozen=True)
class AuditLine:
    key: str
    version: int
    amount: Amount
    included: bool
    sign: Optional[int]

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "version": self.version,
            "amount": self.amount.to_dict(),
            "included": self.included,
            "sign": self.sign,
        }


@dataclass(frozen=True)
class Audit:
    batch_id: str
    version: int
    official_total: Amount
    computed_total: Optional[Decimal]
    signed_total: Optional[Decimal]
    signed_keys: tuple[str, ...]
    line_count: int
    total_matches: bool

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "version": self.version,
            "official_total": self.official_total.to_dict(),
            "computed_total": None
            if self.computed_total is None
            else format(self.computed_total, "f"),
            "signed_total": None
            if self.signed_total is None
            else format(self.signed_total, "f"),
            "signed_keys": list(self.signed_keys),
            "line_count": self.line_count,
            "total_matches": self.total_matches,
        }


class SettlementStore:
    """A small SQLite-backed settlement store."""

    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # -- lifecycle ----------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "SettlementStore":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- publishing ---------------------------------------------------
    def publish(self, batch: Batch) -> Publication:
        """Snapshot ``batch`` as a new immutable version.

        The official total must equal the exact sum of all lines.  Publishing
        the same batch again creates a new version; existing credentials stay
        pinned to the version they were issued for.
        """

        total = batch.official_total
        if total is None or not total.present:
            raise AmountError("cannot publish a batch without an official total")
        batch.assert_official_total()

        with self._conn:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM batches WHERE batch_id = ?",
                (batch.batch_id,),
            ).fetchone()
            version = int(row["v"]) + 1
            now = _now()
            self._conn.execute(
                "INSERT INTO batches VALUES (?, ?, ?, ?, ?, ?)",
                (
                    batch.batch_id,
                    version,
                    total.text,
                    total.state.value,
                    total.raw,
                    now,
                ),
            )
            for seq, line in enumerate(batch.lines):
                self._conn.execute(
                    "INSERT INTO line_items VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        batch.batch_id,
                        version,
                        seq,
                        line.key,
                        line.amount.text,
                        line.amount.state.value,
                        line.amount.raw,
                        line.amount.scale,
                        line.amount.sign,
                        line.description,
                        line.status.value,
                        line.pending_reason,
                    ),
                )
            for authority in batch.authorized_groups:
                self._conn.execute(
                    "INSERT INTO authorization_groups VALUES (?, ?, ?, ?, ?)",
                    (
                        batch.batch_id,
                        version,
                        authority.group_id,
                        authority.cents,
                        json.dumps(list(authority.line_keys), ensure_ascii=False),
                    ),
                )
        return Publication(batch.batch_id, version, total)

    # -- download credentials ----------------------------------------
    def issue_download(
        self,
        batch_id: str,
        *,
        version: Optional[int] = None,
        credential_id: Optional[str] = None,
    ) -> CredentialInfo:
        """Issue a credential pinned to ``version`` (default: latest)."""

        with self._conn:
            if version is None:
                row = self._conn.execute(
                    "SELECT MAX(version) AS v FROM batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if row is None or row["v"] is None:
                    raise KeyError(f"unknown batch {batch_id!r}")
                version = int(row["v"])
            row = self._conn.execute(
                "SELECT official_total, official_state, official_raw, created_at "
                "FROM batches WHERE batch_id = ? AND version = ?",
                (batch_id, version),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown batch {batch_id!r} version {version}")
            credential_id = credential_id or f"dl_{uuid.uuid4().hex[:16]}"
            now = _now()
            self._conn.execute(
                "INSERT INTO credentials VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    credential_id,
                    batch_id,
                    version,
                    row["official_total"],
                    row["official_state"],
                    row["official_raw"],
                    now,
                ),
            )
            self._conn.execute(
                "INSERT INTO downloads VALUES (?, ?, ?, ?, ?)",
                (
                    credential_id,
                    batch_id,
                    version,
                    row["official_total"],
                    now,
                ),
            )
        return self.credential_info(credential_id)

    def reopen_download(self, credential_id: str) -> CredentialInfo:
        """Reopen a historical credential; its version never moves."""

        return self.credential_info(credential_id)

    def credential_info(self, credential_id: str) -> CredentialInfo:
        row = self._conn.execute(
            "SELECT * FROM credentials WHERE credential_id = ?",
            (credential_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown credential {credential_id!r}")
        return CredentialInfo(
            credential_id=row["credential_id"],
            batch_id=row["batch_id"],
            version=int(row["version"]),
            total=_amount_from_row(row["total"], row["total_state"], row["total_raw"]),
            issued_at=row["created_at"],
        )

    # -- page materialisation ----------------------------------------
    def _snapshot_lines(self, batch_id: str, version: int) -> Iterator[sqlite3.Row]:
        cursor = self._conn.execute(
            "SELECT * FROM line_items WHERE batch_id = ? AND version = ? ORDER BY seq",
            (batch_id, version),
        )
        yield from cursor

    def _row_to_page_line(self, row: sqlite3.Row) -> dict:
        amount = _amount_from_row(row["amount"], row["amount_state"], row["amount_raw"])
        return {
            "key": row["line_key"],
            "amount": amount.to_dict(),
            "scale": row["scale"],
            "sign": row["sign"],
            "description": row["description"],
            "status": row["status"],
            "pending_reason": row["pending_reason"],
        }

    def _ensure_page(
        self,
        credential_id: str,
        info: CredentialInfo,
        page_no: int,
        page_size: int,
    ) -> Page:
        row = self._conn.execute(
            "SELECT * FROM credential_pages WHERE credential_id = ? AND page_no = ?",
            (credential_id, page_no),
        ).fetchone()
        if row is not None:
            return self._row_to_page(row)

        if page_size <= 0:
            raise ValueError("page_size must be positive")

        offset = (page_no - 1) * page_size
        rows = list(
            self._conn.execute(
                "SELECT * FROM line_items WHERE batch_id = ? AND version = ? "
                "ORDER BY seq LIMIT ? OFFSET ?",
                (info.batch_id, info.version, page_size + 1, offset),
            )
        )
        has_next = len(rows) > page_size
        rows = rows[:page_size]
        lines = tuple(self._row_to_page_line(row) for row in rows)
        complete = offset + len(rows) >= self._line_count(info.batch_id, info.version)
        page_token = f"{info.batch_id}:v{info.version}:p{page_no}"
        next_token = (
            f"{info.batch_id}:v{info.version}:p{page_no + 1}" if has_next else None
        )
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO credential_pages VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    credential_id,
                    page_no,
                    page_token,
                    next_token,
                    json.dumps(lines, ensure_ascii=False),
                    int(complete),
                    int(has_next),
                    now,
                ),
            )
        row = self._conn.execute(
            "SELECT * FROM credential_pages WHERE credential_id = ? AND page_no = ?",
            (credential_id, page_no),
        ).fetchone()
        return self._row_to_page(row)

    def _row_to_page(self, row: sqlite3.Row) -> Page:
        info = self.credential_info(row["credential_id"])
        return Page(
            credential_id=row["credential_id"],
            page_no=int(row["page_no"]),
            page_token=row["page_token"],
            next_token=row["next_token"],
            version=info.version,
            lines=tuple(json.loads(row["delivered"])),
            has_next=bool(row["has_next"]),
            complete=bool(row["complete"]),
        )

    def _line_count(self, batch_id: str, version: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM line_items WHERE batch_id = ? AND version = ?",
            (batch_id, version),
        ).fetchone()
        return int(row["n"])

    def page(
        self,
        credential_id: str,
        page_no: int = 1,
        *,
        page_size: int = 100,
    ) -> Page:
        info = self.credential_info(credential_id)
        return self._ensure_page(credential_id, info, page_no, page_size)

    def iter_pages(
        self,
        credential_id: str,
        *,
        page_size: int = 100,
        start_page: int = 1,
    ) -> Iterator[Page]:
        """Yield pages lazily, never holding the whole batch in memory."""

        info = self.credential_info(credential_id)
        page_no = start_page
        while True:
            page = self._ensure_page(credential_id, info, page_no, page_size)
            yield page
            if not page.has_next:
                return
            page_no += 1

    def read_all(
        self,
        credential_id: str,
        *,
        page_size: int = 100,
    ) -> Iterator[dict]:
        """Yield every line lazily across all pages."""

        for page in self.iter_pages(credential_id, page_size=page_size):
            yield from page.lines

    # -- legacy conversion -------------------------------------------
    def legacy_view(
        self,
        credential_id: str,
        *,
        authorizations: Sequence[Authorization] = (),
        page_size: int = 100,
    ) -> LegacyView:
        """Build a whole-cent view for one credential.

        Authorizations are attached to the credential.  Repeating the same
        group on recovery returns the stored receipt instead of converting
        the group again.
        """

        info = self.credential_info(credential_id)
        lines = []
        for row in self._snapshot_lines(info.batch_id, info.version):
            amount = _amount_from_row(
                row["amount"], row["amount_state"], row["amount_raw"]
            )
            lines.append(
                Line(
                    row["line_key"],
                    amount,
                    row["description"],
                    LineStatus(row["status"]),
                    row["pending_reason"],
                )
            )

        stored = []
        for row in self._conn.execute(
            "SELECT * FROM authorization_groups "
            "WHERE batch_id = ? AND version = ? ORDER BY group_id",
            (info.batch_id, info.version),
        ):
            stored.append(
                Authorization(
                    row["group_id"],
                    tuple(json.loads(row["line_keys"])),
                    int(row["cents"]),
                )
            )
        merged = {authority.group_id: authority for authority in stored}
        for authority in authorizations:
            merged[authority.group_id] = authority

        batch = Batch(
            info.batch_id,
            tuple(lines),
            info.total,
            tuple(merged[key] for key in sorted(merged)),
        )
        view = batch.legacy_view()
        # Record group conversions once per credential.
        for receipt in view.receipts:
            with self._conn:
                self._conn.execute(
                    "INSERT OR IGNORE INTO legacy_conversions VALUES "
                    "(?, ?, ?, ?, ?, ?)",
                    (
                        credential_id,
                        receipt.group_id,
                        receipt.cents,
                        json.dumps(list(receipt.original_keys), ensure_ascii=False),
                        json.dumps(receipt.to_dict(), ensure_ascii=False),
                        _now(),
                    ),
                )
        return view

    def legacy_receipts(self, credential_id: str) -> list[LegacyGroupReceipt]:
        result = []
        for row in self._conn.execute(
            "SELECT receipt FROM legacy_conversions WHERE credential_id = ? "
            "ORDER BY created_at, group_id",
            (credential_id,),
        ):
            data = json.loads(row["receipt"])
            result.append(
                LegacyGroupReceipt(
                    data["group_id"],
                    int(data["cents"]),
                    tuple(data["original_keys"]),
                )
            )
        return result

    # -- audit --------------------------------------------------------
    def audit(self, batch_id: str, version: Optional[int] = None) -> Audit:
        """Stream every line of one version and re-check the totals."""

        if version is None:
            row = self._conn.execute(
                "SELECT MAX(version) AS v FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if row is None or row["v"] is None:
                raise KeyError(f"unknown batch {batch_id!r}")
            version = int(row["v"])
        row = self._conn.execute(
            "SELECT * FROM batches WHERE batch_id = ? AND version = ?",
            (batch_id, version),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown batch {batch_id!r} version {version}")
        official = _amount_from_row(
            row["official_total"], row["official_state"], row["official_raw"]
        )

        total = Decimal(0)
        signed = Decimal(0)
        signed_keys = []
        count = 0
        for line_row in self._snapshot_lines(batch_id, version):
            amount = _amount_from_row(
                line_row["amount"],
                line_row["amount_state"],
                line_row["amount_raw"],
            )
            count += 1
            if amount.present:
                total += amount.as_decimal()
            if LineStatus(line_row["status"]) is LineStatus.SIGNED:
                if amount.present:
                    signed += amount.as_decimal()
                signed_keys.append(line_row["line_key"])

        return Audit(
            batch_id=batch_id,
            version=version,
            official_total=official,
            computed_total=total,
            signed_total=signed,
            signed_keys=tuple(signed_keys),
            line_count=count,
            total_matches=official.present and total == official.as_decimal(),
        )

    def iter_audit_lines(
        self, batch_id: str, version: Optional[int] = None
    ) -> Iterator[AuditLine]:
        if version is None:
            row = self._conn.execute(
                "SELECT MAX(version) AS v FROM batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if row is None or row["v"] is None:
                raise KeyError(f"unknown batch {batch_id!r}")
            version = int(row["v"])
        for row in self._snapshot_lines(batch_id, version):
            amount = _amount_from_row(
                row["amount"], row["amount_state"], row["amount_raw"]
            )
            yield AuditLine(
                row["line_key"],
                int(version),
                amount,
                amount.present,
                row["sign"],
            )


def open_store(path: str = ":memory:") -> SettlementStore:
    return SettlementStore(path)
