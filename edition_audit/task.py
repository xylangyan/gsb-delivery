# -*- coding: utf-8 -*-
"""Watch-list query tasks and atomic multi-receipt replacement.

Given a published/watched old-new pair list and one correction order (often
a batch spanning several receipts), the engine computes *before* and
*after* states as a single merged transaction: it never writes signing or
approval status per intermediate receipt.  Recomputation is restricted to
the sources and watched pairs the order actually touches; unaffected
source graphs and out-of-scope pairs are reused.

A read-only ``single_receipt_probe`` answers the redundancy question: if
one superseded receipt were removed alone (no replacements), does a route
remain?  Such probes never mutate state and never feed persisted status.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .approve import PairAssessment, assess_pair
from .graph import GraphSet, build_graphs, rebuild_source_graphs
from .ledger import Ledger
from .model import Order, WatchPair


@dataclass
class PairDiff:
    pair: WatchPair
    in_scope: bool
    recomputed: bool
    scope_reason: str
    before: Optional[PairAssessment] = None
    after: Optional[PairAssessment] = None
    changed: bool = False
    change_kind: str = "unchanged"

    def to_dict(self, ledger: Ledger) -> dict:
        before = self.before.to_dict(ledger) if self.before else None
        after = self.after.to_dict(ledger) if self.after else None
        return {
            "pair_id": self.pair.pair_id,
            "label": self.pair.label,
            "old_isbn_raw": self.pair.old_isbn,
            "new_isbn_raw": self.pair.new_isbn,
            "old_isbn13": self.pair.old_key,
            "new_isbn13": self.pair.new_key,
            "published": self.pair.published,
            "watched": self.pair.watched,
            "in_scope": self.in_scope,
            "recomputed_after": self.recomputed,
            "scope_reason": self.scope_reason,
            "changed": self.changed,
            "change_kind": self.change_kind,
            "before": _compact(before),
            "after": _compact(after),
            "note": self.pair.note,
        }


@dataclass
class ReceiptProbe:
    superseded_receipt_id: str
    pair_id: str
    route_remains: bool
    remaining_sources: List[str] = field(default_factory=list)
    remaining_path_receipts: List[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "superseded_receipt_id": self.superseded_receipt_id,
            "pair_id": self.pair_id,
            "removal_only_what_if": True,
            "route_remains_after_single_removal": self.route_remains,
            "remaining_sources": self.remaining_sources,
            "remaining_path_receipts": self.remaining_path_receipts,
            "detail": self.detail,
        }


@dataclass
class TaskReport:
    ledger_id: str
    order_id: str
    order_kind: str
    order_title: str
    atomic: bool
    scope: dict
    recomputed_sources: List[str]
    reused_sources: List[str]
    rechecked_pair_ids: List[str]
    skipped_pair_ids: List[str]
    pair_diffs: List[PairDiff]
    probes: List[ReceiptProbe]
    persisted_status_updates: List[Any] = field(default_factory=list)

    def changed_pairs(self) -> List[PairDiff]:
        return [d for d in self.pair_diffs if d.changed]

    def to_dict(self, ledger: Ledger) -> dict:
        return {
            "task": {
                "ledger_id": self.ledger_id,
                "order_id": self.order_id,
                "order_kind": self.order_kind,
                "order_title": self.order_title,
                "atomic_merged_replacement": self.atomic,
                "intermediate_signing_updates_persisted": self.persisted_status_updates,
            },
            "incremental_scope": {
                **self.scope,
                "recomputed_source_ids": self.recomputed_sources,
                "reused_source_ids": self.reused_sources,
                "rechecked_pair_ids": self.rechecked_pair_ids,
                "skipped_out_of_scope_pair_ids": self.skipped_pair_ids,
            },
            "pair_results": [d.to_dict(ledger) for d in self.pair_diffs],
            "changed_pairs": [
                {
                    "pair_id": d.pair.pair_id,
                    "label": d.pair.label,
                    "change_kind": d.change_kind,
                    "approved_before": d.before.approved if d.before else None,
                    "approved_after": d.after.approved if d.after else None,
                    "witness_sources_before": d.before.witness_sources if d.before else [],
                    "witness_sources_after": d.after.witness_sources if d.after else [],
                }
                for d in self.changed_pairs()
            ],
            "single_receipt_redundancy_probes": [p.to_dict() for p in self.probes],
        }


def _compact(assessment_dict: Optional[dict]) -> Optional[dict]:
    if assessment_dict is None:
        return None
    return {
        "status": assessment_dict["status"],
        "approved": assessment_dict["approved"],
        "source_count": assessment_dict["source_count"],
        "witness_sources": [w["source_id"] for w in assessment_dict["witness_sources"]],
        "witness_paths": assessment_dict["witness_sources"],
        "display_merge": assessment_dict["display_merge"],
        "receipt_evidence": assessment_dict["receipt_evidence"],
    }


def _diff_kind(before: PairAssessment, after: PairAssessment) -> str:
    if before.status != after.status or before.approved != after.approved:
        if before.approved and not after.approved:
            return "approval_withdrawn"
        if not before.approved and after.approved:
            return "approval_granted"
    before_witness = {
        sid: sorted(p.receipt_ids) for sid, p in before.source_paths.items()
    }
    after_witness = {
        sid: sorted(p.receipt_ids) for sid, p in after.source_paths.items()
    }
    if before_witness != after_witness:
        if before.approved and after.approved:
            return "witnesses_changed"
        return "witness_sources_changed"
    if before.display_connected != after.display_connected:
        return "display_connectivity_changed"
    return "unchanged"


def _pair_in_scope(
    pair: WatchPair,
    scope: dict,
    before: PairAssessment,
) -> tuple[bool, str]:
    affected_books = set(scope["affected_isbn13"])
    endpoints = {pair.old_key, pair.new_key}
    hit_books = endpoints & affected_books
    affected_sources = set(scope["affected_source_ids"])
    hit_sources = set(before.witness_sources) & affected_sources
    if hit_books and hit_sources:
        return True, "endpoints and witness sources touched by the order"
    if hit_books:
        return True, f"pair endpoints intersect affected books {sorted(hit_books)}"
    if hit_sources:
        return True, f"before-state witnesses include affected sources {sorted(hit_sources)}"
    declared = set(scope.get("affected_isbn13", []))
    if endpoints & declared:
        return True, "pair endpoints declared in order affected_isbns"
    return False, "endpoints and witness sources outside the order scope"


def run_order_task(
    ledger: Ledger,
    order_id: Optional[str] = None,
    pair_ids: Optional[List[str]] = None,
    run_probes: bool = True,
) -> TaskReport:
    """Run the before/after watch-list task for one order atomically."""
    order = ledger.get_order(order_id) if order_id else ledger.orders_sorted()[-1]
    ordered = ledger.orders_sorted()
    before_orders = [o for o in ordered if o.seq < order.seq]
    after_orders = [o for o in ordered if o.seq <= order.seq]

    before_receipts = ledger.effective_receipts(before_orders)
    after_receipts = ledger.effective_receipts(after_orders)
    before_introduced = {
        r.receipt_id: o.order_id
        for o in before_orders
        for r in o.all_replacements()
    }
    after_introduced = {
        r.receipt_id: o.order_id
        for o in after_orders
        for r in o.all_replacements()
    }
    before_graphs = build_graphs(
        before_receipts,
        canonical_source=ledger.canonical_source,
        introduced_order=before_introduced,
    )
    scope = ledger.order_scope(order)
    affected_sources = scope["affected_source_ids"]
    after_graphs = rebuild_source_graphs(
        before_graphs,
        after_receipts,
        affected_sources,
        canonical_source=ledger.canonical_source,
        introduced_order=after_introduced,
    )

    pairs = ledger.all_watch_pairs()
    if pair_ids:
        wanted = set(pair_ids)
        pairs = [p for p in pairs if p.pair_id in wanted]

    pair_diffs: List[PairDiff] = []
    rechecked: List[str] = []
    skipped: List[str] = []
    for pair in pairs:
        before = assess_pair(
            ledger, pair.old_isbn, pair.new_isbn, graphs=before_graphs
        )
        in_scope, reason = _pair_in_scope(pair, scope, before)
        if in_scope:
            after = assess_pair(
                ledger, pair.old_isbn, pair.new_isbn, graphs=after_graphs
            )
            recomputed = True
            rechecked.append(pair.pair_id)
        else:
            after = before
            recomputed = False
            skipped.append(pair.pair_id)
        kind = _diff_kind(before, after) if recomputed else "unchanged_out_of_scope"
        changed = recomputed and kind != "unchanged"
        pair_diffs.append(
            PairDiff(
                pair=pair,
                in_scope=in_scope,
                recomputed=recomputed,
                scope_reason=reason,
                before=before,
                after=after,
                changed=changed,
                change_kind=kind,
            )
        )

    probes = _run_single_receipt_probes(
        ledger, order, before_receipts, before_graphs, pairs
    ) if run_probes else []

    recomputed_sources = sorted(set(affected_sources))
    reused_sources = sorted(
        sid for sid in before_graphs.graphs if sid not in set(affected_sources)
    )

    return TaskReport(
        ledger_id=ledger.ledger_id,
        order_id=order.order_id,
        order_kind=order.kind,
        order_title=order.title,
        atomic=True,
        scope=scope,
        recomputed_sources=recomputed_sources,
        reused_sources=reused_sources,
        rechecked_pair_ids=rechecked,
        skipped_pair_ids=skipped,
        pair_diffs=pair_diffs,
        probes=probes,
        persisted_status_updates=[],
    )


def _run_single_receipt_probes(
    ledger: Ledger,
    order: Order,
    before_receipts: List,
    before_graphs: GraphSet,
    pairs: List[WatchPair],
) -> List[ReceiptProbe]:
    """Read-only what-if: remove each superseded receipt alone."""
    probes: List[ReceiptProbe] = []
    before_ids = {r.receipt_id for r in before_receipts}
    for rid in order.all_supersedes():
        if rid not in before_ids:
            continue
        probe_receipts = [r for r in before_receipts if r.receipt_id != rid]
        probe_graphs = build_graphs(
            probe_receipts, canonical_source=ledger.canonical_source
        )
        for pair in pairs:
            before_assess = assess_pair(
                ledger, pair.old_isbn, pair.new_isbn, graphs=before_graphs
            )
            referenced = any(
                rid in path.receipt_ids
                for path in before_assess.source_paths.values()
            )
            if not referenced:
                continue
            probe_assess = assess_pair(
                ledger, pair.old_isbn, pair.new_isbn, graphs=probe_graphs
            )
            remaining = probe_assess.witness_sources
            remaining_receipts = sorted(
                {
                    rrid
                    for path in probe_assess.source_paths.values()
                    for rrid in path.receipt_ids
                }
            )
            probes.append(
                ReceiptProbe(
                    superseded_receipt_id=rid,
                    pair_id=pair.pair_id,
                    route_remains=probe_assess.source_count > 0,
                    remaining_sources=remaining,
                    remaining_path_receipts=remaining_receipts,
                    detail=(
                        "single removal leaves a source-local route"
                        if probe_assess.source_count > 0
                        else "single removal already breaks every source route"
                    ),
                )
            )
    return probes
