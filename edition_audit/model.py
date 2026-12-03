# -*- coding: utf-8 -*-
"""Domain records for the local receipt ledger (本地清册).

A *receipt* is one physical catalog response: the source (after the
sign-off attribution table resolves every export to one independent
catalog), the ISBN queried at the time, the ordered sequence of ISBNs
actually returned, and the original occurrence number (原发生号).

Correction *orders* (改单) explicitly name the receipt numbers they
supersede.  A batch order groups several replacement items and is applied
atomically by the task engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .isbn import normalize_isbn


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


@dataclass
class Receipt:
    """One signed catalog receipt (回执)."""

    receipt_id: str
    source_id: str
    queried_isbn: str
    returned_isbns: List[str] = field(default_factory=list)
    export_id: Optional[str] = None
    occurrence_no: Optional[str] = None
    submitted_at: Optional[str] = None
    signed: bool = True
    note: Optional[str] = None
    kind: str = "receipt"
    query_key: Optional[str] = None
    return_keys: List[Tuple[str, Optional[str]]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Receipt":
        queried_raw = str(data.get("queried_isbn", "")).strip()
        returned_raw = [str(x).strip() for x in _as_list(data.get("returned_isbns"))]
        receipt = cls(
            receipt_id=str(data["receipt_id"]),
            source_id=str(data.get("source_id", "")).strip(),
            queried_isbn=queried_raw,
            returned_isbns=returned_raw,
            export_id=data.get("export_id"),
            occurrence_no=data.get("occurrence_no"),
            submitted_at=data.get("submitted_at"),
            signed=bool(data.get("signed", True)),
            note=data.get("note"),
            kind=str(data.get("kind", "receipt")),
        )
        receipt.query_key = normalize_isbn(queried_raw)
        receipt.return_keys = [
            (raw, normalize_isbn(raw)) for raw in returned_raw
        ]
        return receipt

    @property
    def is_empty_submission(self) -> bool:
        """A delivered receipt whose actual returned sequence is empty."""
        return len(self.returned_isbns) == 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "source_id": self.source_id,
            "export_id": self.export_id,
            "occurrence_no": self.occurrence_no,
            "queried_isbn": self.queried_isbn,
            "query_isbn13": self.query_key,
            "returned_isbns": list(self.returned_isbns),
            "returned_isbn13": [key for _, key in self.return_keys],
            "signed": self.signed,
            "kind": self.kind,
            "submitted_at": self.submitted_at,
            "note": self.note,
            "empty_submission": self.is_empty_submission,
        }


@dataclass
class BatchItem:
    """One replacement line inside a batch correction order."""

    item_id: str
    supersedes: List[str] = field(default_factory=list)
    replacement_receipts: List[Receipt] = field(default_factory=list)
    note: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BatchItem":
        return cls(
            item_id=str(data.get("item_id", "")),
            supersedes=[str(x) for x in _as_list(data.get("supersedes"))],
            replacement_receipts=[
                Receipt.from_dict(r) for r in _as_list(data.get("replacement_receipts"))
            ],
            note=data.get("note"),
        )


@dataclass
class Order:
    """A correction / revocation / batch-authority order (改单)."""

    order_id: str
    seq: int = 0
    kind: str = "correction"
    title: str = ""
    issued_at: Optional[str] = None
    basis: Optional[str] = None
    supersedes: List[str] = field(default_factory=list)
    replacement_receipts: List[Receipt] = field(default_factory=list)
    items: List[BatchItem] = field(default_factory=list)
    scope_export_ids: List[str] = field(default_factory=list)
    export_authority_changes: List[Dict[str, Any]] = field(default_factory=list)
    affected_isbns: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Order":
        return cls(
            order_id=str(data["order_id"]),
            seq=int(data.get("seq", 0)),
            kind=str(data.get("kind", "correction")),
            title=str(data.get("title", "")),
            issued_at=data.get("issued_at"),
            basis=data.get("basis"),
            supersedes=[str(x) for x in _as_list(data.get("supersedes"))],
            replacement_receipts=[
                Receipt.from_dict(r)
                for r in _as_list(data.get("replacement_receipts"))
            ],
            items=[BatchItem.from_dict(i) for i in _as_list(data.get("items"))],
            scope_export_ids=[str(x) for x in _as_list(data.get("scope_export_ids"))],
            export_authority_changes=list(
                data.get("export_authority_changes") or []
            ),
            affected_isbns=[str(x) for x in _as_list(data.get("affected_isbns"))],
        )

    def all_supersedes(self) -> List[str]:
        """Every explicitly replaced receipt number (top level + batch items)."""
        seen: List[str] = []
        for rid in self.supersedes:
            if rid not in seen:
                seen.append(rid)
        for item in self.items:
            for rid in item.supersedes:
                if rid not in seen:
                    seen.append(rid)
        return seen

    def all_replacements(self) -> List[Receipt]:
        """All replacement receipts carried by this order."""
        result = list(self.replacement_receipts)
        for item in self.items:
            result.extend(item.replacement_receipts)
        return result

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "seq": self.seq,
            "kind": self.kind,
            "title": self.title,
            "issued_at": self.issued_at,
            "basis": self.basis,
            "supersedes": self.all_supersedes(),
            "replacement_receipts": [r.to_dict() for r in self.all_replacements()],
            "items": [
                {
                    "item_id": i.item_id,
                    "supersedes": i.supersedes,
                    "replacement_receipts": [r.to_dict() for r in i.replacement_receipts],
                    "note": i.note,
                }
                for i in self.items
            ],
            "scope_export_ids": self.scope_export_ids,
            "export_authority_changes": self.export_authority_changes,
            "affected_isbns": self.affected_isbns,
        }


@dataclass
class ExpectedSlot:
    """An expected delivery slot used to separate missing receipts from empty ones."""

    slot_id: str
    source_id: str
    occurrence_no: Optional[str] = None
    export_id: Optional[str] = None
    queried_isbn: Optional[str] = None
    state: str = "missing"
    note: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExpectedSlot":
        return cls(
            slot_id=str(data["slot_id"]),
            source_id=str(data.get("source_id", "")),
            occurrence_no=data.get("occurrence_no"),
            export_id=data.get("export_id"),
            queried_isbn=data.get("queried_isbn"),
            state=str(data.get("state", "missing")),
            note=data.get("note"),
        )


@dataclass
class WatchPair:
    """A published, watched old/new ISBN pair from a query task list."""

    pair_id: str
    old_isbn: str
    new_isbn: str
    label: Optional[str] = None
    published: bool = True
    watched: bool = True
    note: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "WatchPair":
        return cls(
            pair_id=str(data["pair_id"]),
            old_isbn=str(data["old_isbn"]),
            new_isbn=str(data["new_isbn"]),
            label=data.get("label"),
            published=bool(data.get("published", True)),
            watched=bool(data.get("watched", True)),
            note=data.get("note"),
        )

    @property
    def old_key(self) -> Optional[str]:
        return normalize_isbn(self.old_isbn)

    @property
    def new_key(self) -> Optional[str]:
        return normalize_isbn(self.new_isbn)
