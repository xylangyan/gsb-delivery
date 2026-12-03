# -*- coding: utf-8 -*-
"""Load the local 清册 and resolve receipt effectiveness at a checkpoint.

The ledger is append-only in spirit: base receipts are facts as delivered,
and orders only *name* the receipts they supersede while carrying optional
replacement receipts.  Effectiveness is derived, never mutated, which is
what allows before/after batch comparison and old-signature audit trails.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .isbn import normalize_isbn
from .model import ExpectedSlot, Order, Receipt, WatchPair

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent


def default_ledger_dir() -> Path:
    env_dir = os.environ.get("EDITION_AUDIT_LEDGER_DIR")
    if env_dir:
        return Path(env_dir)
    cwd_ledger = Path.cwd() / "ledger"
    if cwd_ledger.is_dir():
        return cwd_ledger
    repo_ledger = REPO_ROOT / "ledger"
    if repo_ledger.is_dir():
        return repo_ledger
    return cwd_ledger


def resolve_ledger_path(ledger: Optional[str]) -> Path:
    """Resolve ``sample``/``formal`` aliases or an explicit path to a JSON file."""
    if not ledger:
        ledger = "sample"
    candidate = Path(ledger)
    if candidate.is_file():
        return candidate
    if candidate.suffix == "":
        named = default_ledger_dir() / f"{ledger}.json"
        if named.is_file():
            return named
    direct = default_ledger_dir() / ledger
    if direct.is_file():
        return direct
    if str(ledger).endswith(".json"):
        raise FileNotFoundError(f"ledger file not found: {ledger}")
    raise FileNotFoundError(
        f"ledger '{ledger}' not found; looked in {default_ledger_dir()}"
    )


class Ledger:
    """In-memory view of one local receipt ledger."""

    def __init__(self, data: dict, source_path: Optional[Path] = None):
        self.data = data
        self.source_path = Path(source_path) if source_path else None
        self.ledger_id = str(data.get("ledger_id", "ledger"))
        self.title = str(data.get("title", self.ledger_id))
        self.threshold = int(data.get("approval_threshold", 2))
        self.books: Dict[str, dict] = dict(data.get("books", {}) or {})
        self.sources: Dict[str, dict] = {
            str(s["source_id"]): s for s in data.get("sources", [])
        }
        self.attributions: Dict[str, dict] = {
            str(a["export_id"]): a for a in data.get("attributions", [])
        }
        self.base_receipts: List[Receipt] = [
            Receipt.from_dict(r) for r in data.get("receipts", [])
        ]
        self.expected_slots: List[ExpectedSlot] = [
            ExpectedSlot.from_dict(s) for s in data.get("expected_slots", [])
        ]
        self.orders: List[Order] = [
            Order.from_dict(o) for o in data.get("orders", [])
        ]
        self.watchlist: List[WatchPair] = [
            WatchPair.from_dict(w) for w in data.get("watchlist", [])
        ]
        self._base_by_id: Dict[str, Receipt] = {
            r.receipt_id: r for r in self.base_receipts
        }

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, ledger: Optional[str] = None) -> "Ledger":
        path = resolve_ledger_path(ledger)
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return cls(data, source_path=path)

    @classmethod
    def load_dict(cls, data: dict) -> "Ledger":
        return cls(data)

    # ------------------------------------------------------------- lookups
    def source_name(self, source_id: Optional[str]) -> str:
        if not source_id:
            return "?"
        info = self.sources.get(source_id)
        return str(info.get("name", source_id)) if info else source_id

    def canonical_source(self, receipt: Receipt) -> str:
        """Resolve a receipt's independent source via the sign-off table.

        A receipt may carry ``source_id`` directly; when it carries an
        ``export_id`` the attribution table is authoritative and maps the
        (possibly differently formatted) export to one canonical catalog.
        """
        if receipt.export_id and receipt.export_id in self.attributions:
            return str(self.attributions[receipt.export_id]["source_id"])
        return receipt.source_id

    def receipt_by_id(self, receipt_id: str) -> Optional[Receipt]:
        """Find a receipt among base facts and every order's replacements."""
        if receipt_id in self._base_by_id:
            return self._base_by_id[receipt_id]
        for order in self.orders:
            for receipt in order.all_replacements():
                if receipt.receipt_id == receipt_id:
                    return receipt
        return None

    def orders_sorted(self) -> List[Order]:
        return sorted(self.orders, key=lambda o: (o.seq, o.order_id))

    def get_order(self, order_id: str) -> Order:
        for order in self.orders:
            if order.order_id == order_id:
                return order
        raise KeyError(f"unknown order: {order_id}")

    # ------------------------------------------------------------- states
    def orders_for_state(self, state: Optional[str]) -> List[Order]:
        """Return the orders applied for a named state.

        ``current`` applies every order in sequence; ``original`` applies
        none (the delivered base receipts only); an order id applies that
        order and all earlier orders (a checkpoint).
        """
        ordered = self.orders_sorted()
        if state is None or state == "current":
            return ordered
        if state == "original":
            return []
        target = self.get_order(state)
        return [o for o in ordered if o.seq <= target.seq]

    def effective_receipts(
        self, applied_orders: Optional[Sequence[Order]] = None
    ) -> List[Receipt]:
        """Return signed receipts effective after ``applied_orders``.

        Base receipts plus replacement receipts introduced by the applied
        orders, minus every receipt id explicitly superseded by those
        orders.  Unsigned receipts never contribute edges.
        """
        if applied_orders is None:
            applied_orders = self.orders_sorted()
        elif isinstance(applied_orders, str):
            applied_orders = self.orders_for_state(applied_orders)
        pool: Dict[str, Receipt] = {r.receipt_id: r for r in self.base_receipts}
        superseded: set = set()
        for order in applied_orders:
            superseded.update(order.all_supersedes())
            for receipt in order.all_replacements():
                pool[receipt.receipt_id] = receipt
        return [
            receipt
            for rid, receipt in pool.items()
            if receipt.signed and rid not in superseded
        ]

    def supersession_map(
        self, applied_orders: Sequence[Order]
    ) -> Dict[str, str]:
        """Map superseded receipt id -> the order id that replaced it."""
        mapping: Dict[str, str] = {}
        for order in sorted(applied_orders, key=lambda o: (o.seq, o.order_id)):
            for rid in order.all_supersedes():
                mapping.setdefault(rid, order.order_id)
        return mapping

    def state_receipts(self, state: Optional[str]) -> List[Receipt]:
        return self.effective_receipts(self.orders_for_state(state))

    # --------------------------------------------------------- delivery gap
    def missing_slots(self) -> List[ExpectedSlot]:
        return [slot for slot in self.expected_slots if slot.state == "missing"]

    def empty_receipts(self, receipts: Optional[Sequence[Receipt]] = None) -> List[Receipt]:
        if receipts is None:
            receipts = self.base_receipts
        return [r for r in receipts if r.is_empty_submission]

    # -------------------------------------------------------------- scope
    def order_scope(self, order: Order) -> dict:
        """Compute the sources/books touched by an order's replacements.

        This is the incremental-recheck boundary: only these sources and
        watched pairs touching these books need recomputation.
        """
        superseded_ids = order.all_supersedes()
        superseded_receipts = [
            self.receipt_by_id(rid) for rid in superseded_ids
        ]
        superseded_receipts = [r for r in superseded_receipts if r is not None]
        replacements = order.all_replacements()

        affected_sources: List[str] = []
        for receipt in superseded_receipts + replacements:
            source_id = self.canonical_source(receipt)
            if source_id and source_id not in affected_sources:
                affected_sources.append(source_id)
        for export_id in order.scope_export_ids:
            attribution = self.attributions.get(export_id)
            if attribution:
                source_id = str(attribution["source_id"])
                if source_id not in affected_sources:
                    affected_sources.append(source_id)

        affected_books: List[str] = []

        def add_book(raw: Optional[str]) -> None:
            key = normalize_isbn(raw)
            if key and key not in affected_books:
                affected_books.append(key)

        for receipt in superseded_receipts + replacements:
            add_book(receipt.queried_isbn)
            for raw, key in receipt.return_keys:
                add_book(key or raw)
        for raw in order.affected_isbns:
            add_book(raw)

        return {
            "order_id": order.order_id,
            "superseded_receipt_ids": list(superseded_ids),
            "replacement_receipt_ids": [r.receipt_id for r in replacements],
            "affected_source_ids": affected_sources,
            "affected_isbn13": affected_books,
            "scope_export_ids": list(order.scope_export_ids),
        }

    def all_watch_pairs(self, only_watched: bool = True) -> List[WatchPair]:
        pairs = self.watchlist
        if only_watched:
            pairs = [p for p in pairs if p.watched]
        return pairs
