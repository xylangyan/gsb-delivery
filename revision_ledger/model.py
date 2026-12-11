"""Domain objects for revisioned source ingestion and the official ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .dates import SourceDate, parse_source_date


@dataclass(frozen=True)
class SourceRevision:
    """One revision of one source original.

    ``key`` is the stable identity of the original record (``A``/``B``/``C``
    in the story).  ``revision`` is the monotonically growing source revision
    number: a larger value is a newer revision of the same key.  ``date_value``
    is the raw date exactly as the source read returned it.
    """

    key: str
    revision: int
    date_value: Any
    seq: int = 0
    payload: dict[str, Any] = field(default_factory=dict)
    revision_token: str | None = None
    confirmation_id: str | None = None
    confirmed_by: str | None = None
    observed_at: str | None = None
    note: str | None = None

    @property
    def identity(self) -> str:
        return f"{self.key}@{self.revision}"

    @property
    def source_date(self) -> SourceDate:
        return parse_source_date(self.date_value)

    @property
    def day(self) -> str | None:
        return self.source_date.business_day

    @property
    def is_confirmed(self) -> bool:
        return self.confirmation_id is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "revision": self.revision,
            "identity": self.identity,
            "seq": self.seq,
            "date_value": self.date_value,
            "date_provenance": self.source_date.kind.value,
            "day": self.day,
            "payload": self.payload,
            "revision_token": self.revision_token,
            "confirmation_id": self.confirmation_id,
            "confirmed_by": self.confirmed_by,
            "observed_at": self.observed_at,
            "note": self.note,
            "confirmed": self.is_confirmed,
        }


@dataclass(frozen=True)
class Page:
    """One page obtained from a paginated source read."""

    page_no: int
    token: str
    rows: tuple[SourceRevision, ...]
    next_token: str | None
    has_next: bool
    complete: bool = True
    position: int = 0

    @property
    def revision_max(self) -> int | None:
        if not self.rows:
            return None
        return max(row.revision for row in self.rows)

    def receipt_refs(self) -> tuple[str, ...]:
        return tuple(row.identity for row in self.rows)


@dataclass(frozen=True)
class ReadReceipt:
    """The durable proof of exactly what a source read actually returned.

    The resume position is reconciled against receipts, never against the
    maximum business day seen so far.
    """

    receipt_id: str
    scope: str
    page_token: str
    page_no: int
    position: int
    delivered_refs: tuple[str, ...]
    next_token: str | None
    has_next: bool
    complete: bool
    revision_max: int | None
    received_at: str
    note: str | None = None

    @classmethod
    def for_page(
        cls,
        page: Page,
        *,
        scope: str,
        received_at: str,
        receipt_id: str | None = None,
        note: str | None = None,
    ) -> "ReadReceipt":
        return cls(
            receipt_id=receipt_id or f"rcpt:{scope}:{page.token}",
            scope=scope,
            page_token=page.token,
            page_no=page.page_no,
            position=page.position,
            delivered_refs=page.receipt_refs(),
            next_token=page.next_token,
            has_next=page.has_next,
            complete=page.complete,
            revision_max=page.revision_max,
            received_at=received_at,
            note=note,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "scope": self.scope,
            "page_token": self.page_token,
            "page_no": self.page_no,
            "position": self.position,
            "delivered_refs": list(self.delivered_refs),
            "next_token": self.next_token,
            "has_next": self.has_next,
            "complete": self.complete,
            "revision_max": self.revision_max,
            "received_at": self.received_at,
            "note": self.note,
        }


@dataclass(frozen=True)
class ResumePosition:
    """The reconciled continuation point for a scope."""

    scope: str
    next_token: str | None
    receipt_id: str | None
    page_token: str | None
    source: str  # "checkpoint" | "receipt_reconciled" | "fresh"

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "next_token": self.next_token,
            "receipt_id": self.receipt_id,
            "page_token": self.page_token,
            "source": self.source,
        }


@dataclass(frozen=True)
class OfficialItem:
    """One record in the projected official ledger."""

    key: str
    revision: int
    day: str | None
    provenance: str
    raw_date: Any
    confirmed: bool
    confirmation_id: str | None
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "revision": self.revision,
            "day": self.day,
            "provenance": self.provenance,
            "raw_date": self.raw_date,
            "confirmed": self.confirmed,
            "confirmation_id": self.confirmation_id,
            "payload": self.payload,
        }
