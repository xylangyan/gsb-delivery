# -*- coding: utf-8 -*-
"""Per-pair relation assessment and approval.

Approval (核准) is recorded *per book pair*: a pair is approved only when
at least two independent catalog sources each contain a source-local path
from one book all the way to the other.  We never emit a transitive group
closure: assessing ``(A, C)`` only uses paths inside each source's own
graph and does not turn ``A-B-C`` into a reusable group relation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .graph import GraphSet, PathInfo, build_graphs
from .isbn import MIN_INDEPENDENT_SOURCES, normalize_isbn
from .ledger import Ledger


@dataclass
class PairAssessment:
    raw_a: str
    raw_b: str
    a: Optional[str]
    b: Optional[str]
    valid: bool
    source_paths: Dict[str, PathInfo] = field(default_factory=dict)
    direct_evidence: Dict[str, list] = field(default_factory=dict)
    display_path: Optional[PathInfo] = None
    threshold: int = MIN_INDEPENDENT_SOURCES
    state: str = "current"
    unresolved: List[dict] = field(default_factory=list)
    same_book: bool = False

    @property
    def witness_sources(self) -> List[str]:
        return sorted(self.source_paths.keys())

    @property
    def source_count(self) -> int:
        return len(self.source_paths)

    @property
    def approved(self) -> bool:
        return self.valid and not self.same_book and self.source_count >= self.threshold

    @property
    def display_connected(self) -> bool:
        return self.display_path is not None

    @property
    def status(self) -> str:
        if not self.valid:
            return "invalid_isbn"
        if self.same_book:
            return "same_book"
        if self.approved:
            return "approved"
        if self.source_count == 1:
            return "single_source"
        return "no_source_path"

    def summary(self) -> dict:
        return {
            "status": self.status,
            "approved": self.approved,
            "source_count": self.source_count,
            "witness_sources": self.witness_sources,
            "display_connected": self.display_connected,
        }

    def to_dict(self, ledger: Optional[Ledger] = None) -> dict:
        books = ledger.books if ledger else {}
        name_of = ledger.source_name if ledger else (lambda sid: sid)
        return {
            "query": {
                "input_a": self.raw_a,
                "input_b": self.raw_b,
                "isbn13_a": self.a,
                "isbn13_b": self.b,
                "label_a": (books.get(self.a or "", {}) or {}).get("label")
                if self.a else None,
                "label_b": (books.get(self.b or "", {}) or {}).get("label")
                if self.b else None,
                "valid_isbn": self.valid,
                "same_book": self.same_book,
                "state": self.state,
            },
            "rule": {
                "approval_threshold_sources": self.threshold,
                "principle": "at least two independent catalogs, each with a "
                "source-local path; undirected; pair-level only",
            },
            "status": self.status,
            "approved": self.approved,
            "source_count": self.source_count,
            "witness_sources": [
                {
                    "source_id": sid,
                    "source_name": name_of(sid),
                    "path": self.source_paths[sid].to_dict(books, name_of),
                    "direct_edges": [
                        ev.to_dict() for ev in self.direct_evidence.get(sid, [])
                    ],
                }
                for sid in self.witness_sources
            ],
            "display_merge": {
                "connected": self.display_connected,
                "note": "union of all catalog receipts, mirroring isbnlib "
                "editions merge; connectivity here is NOT approval",
                "path": self.display_path.to_dict(books, name_of)
                if self.display_path
                else None,
            },
            "receipt_evidence": sorted(
                {
                    rid
                    for path in self.source_paths.values()
                    for rid in path.receipt_ids
                }
            ),
            "unresolved_isbn_tokens": self.unresolved,
        }


def assess_pair(
    ledger: Ledger,
    isbn_a: str,
    isbn_b: str,
    state: Optional[str] = "current",
    graphs: Optional[GraphSet] = None,
    threshold: Optional[int] = None,
) -> PairAssessment:
    """Assess one book pair at ``state`` (or against a supplied ``graphs``)."""
    raw_a = str(isbn_a).strip()
    raw_b = str(isbn_b).strip()
    key_a = normalize_isbn(raw_a)
    key_b = normalize_isbn(raw_b)
    threshold = ledger.threshold if threshold is None else threshold

    assessment = PairAssessment(
        raw_a=raw_a,
        raw_b=raw_b,
        a=key_a,
        b=key_b,
        valid=bool(key_a and key_b),
        threshold=threshold,
        state=state or "custom",
    )
    if not assessment.valid:
        return assessment
    if key_a == key_b:
        # Two writings of the same title (e.g. ISBN-10 vs ISBN-13) are one
        # book, never a distinct old/new pair.
        assessment.same_book = True
        return assessment

    if graphs is None:
        applied_orders = ledger.orders_for_state(state)
        receipts = ledger.effective_receipts(applied_orders)
        introduced = {
            receipt.receipt_id: order.order_id
            for order in applied_orders
            for receipt in order.all_replacements()
        }
        graphs = build_graphs(
            receipts,
            canonical_source=ledger.canonical_source,
            introduced_order=introduced,
        )

    for source_id, graph in sorted(graphs.graphs.items()):
        path = graph.path_between(key_a, key_b)
        if path is not None:
            assessment.source_paths[source_id] = path
            assessment.direct_evidence[source_id] = graph.direct_evidence(
                key_a, key_b
            )

    assessment.display_path = graphs.union.path_between(key_a, key_b)
    seen_unresolved = set()
    for graph in graphs.graphs.values():
        for problem in graph.unresolved:
            marker = (problem.get("receipt_id"), problem.get("raw"), problem.get("reason"))
            if marker not in seen_unresolved:
                seen_unresolved.add(marker)
                assessment.unresolved.append(problem)
    return assessment


def assess_pair_checkpoints(ledger: Ledger, isbn_a: str, isbn_b: str) -> List[dict]:
    """Assess the pair at every order checkpoint (original -> each order).

    Used by ``pair --history`` to show the original valid chains and the
    exact withdrawal basis after each 改单.
    """
    checkpoints = [("original", "original")]
    for order in ledger.orders_sorted():
        checkpoints.append((order.order_id, order.order_id))
    results = []
    previous = None
    for label, state in checkpoints:
        assessment = assess_pair(ledger, isbn_a, isbn_b, state=state)
        entry = {
            "checkpoint": label,
            "status": assessment.status,
            "approved": assessment.approved,
            "source_count": assessment.source_count,
            "witness_sources": assessment.witness_sources,
            "receipt_evidence": sorted(
                {rid for p in assessment.source_paths.values() for rid in p.receipt_ids}
            ),
            "display_connected": assessment.display_connected,
            "change_from_previous": _change_kind(previous, assessment) if previous else "baseline",
            "full_assessment": assessment.to_dict(ledger),
        }
        results.append(entry)
        previous = assessment
    return results


def _change_kind(before: PairAssessment, after: PairAssessment) -> str:
    if before.approved and not after.approved:
        return "approval_withdrawn"
    if not before.approved and after.approved:
        return "approval_granted"
    if before.witness_sources != after.witness_sources:
        return "witness_sources_changed"
    before_ev = {
        sid: sorted(ev.receipt_id for ev in before.direct_evidence.get(sid, []))
        for sid in before.witness_sources
    }
    after_ev = {
        sid: sorted(ev.receipt_id for ev in after.direct_evidence.get(sid, []))
        for sid in after.witness_sources
    }
    if before_ev != after_ev:
        return "evidence_changed"
    if before.display_connected != after.display_connected:
        return "display_connectivity_changed"
    return "unchanged"
