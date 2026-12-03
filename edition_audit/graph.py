# -*- coding: utf-8 -*-
"""Source-local edition graphs.

Edges are undirected and exist only between a signed receipt's queried
ISBN-13 and a *valid, different* returned ISBN-13.  Each source keeps its
own graph: a catalog's chain may walk its own receipts only and can never
borrow another catalog's edges.  The ``union`` graph is the merge-style
display view (like ``isbnlib.editions`` combining providers) and is used
only to report display connectivity -- never for approval.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .model import Receipt


def edge_key(a: str, b: str) -> Tuple[str, str]:
    return tuple(sorted((a, b)))  # type: ignore[return-value]


@dataclass
class EdgeEvidence:
    """One physical receipt witnessing one undirected edge."""

    source_id: str
    receipt_id: str
    occurrence_no: Optional[str] = None
    export_id: Optional[str] = None
    query_raw: str = ""
    returned_raw: str = ""
    introduced_by_order: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "receipt_id": self.receipt_id,
            "occurrence_no": self.occurrence_no,
            "export_id": self.export_id,
            "queried_isbn_raw": self.query_raw,
            "returned_isbn_raw": self.returned_raw,
            "introduced_by_order": self.introduced_by_order,
        }


@dataclass
class PathStep:
    from_isbn13: str
    to_isbn13: str
    evidence: List[EdgeEvidence] = field(default_factory=list)

    @property
    def receipt_ids(self) -> List[str]:
        seen: List[str] = []
        for ev in self.evidence:
            if ev.receipt_id not in seen:
                seen.append(ev.receipt_id)
        return seen

    def to_dict(self, books: Optional[dict] = None, source_name=None) -> dict:
        def label(isbn: str) -> str:
            info = (books or {}).get(isbn) or {}
            return str(info.get("label") or isbn)

        return {
            "from_isbn13": self.from_isbn13,
            "from_label": label(self.from_isbn13),
            "to_isbn13": self.to_isbn13,
            "to_label": label(self.to_isbn13),
            "receipt_ids": self.receipt_ids,
            "evidence": [ev.to_dict() for ev in self.evidence],
        }


@dataclass
class PathInfo:
    """A source-local (or union) path between two books."""

    source_id: str
    nodes: List[str]
    steps: List[PathStep] = field(default_factory=list)

    @property
    def hops(self) -> int:
        return len(self.steps)

    @property
    def receipt_ids(self) -> List[str]:
        seen: List[str] = []
        for step in self.steps:
            for rid in step.receipt_ids:
                if rid not in seen:
                    seen.append(rid)
        return seen

    def to_dict(self, books: Optional[dict] = None, name_of=None) -> dict:
        def label(isbn: str) -> str:
            info = (books or {}).get(isbn) or {}
            return str(info.get("label") or isbn)

        source_name = name_of(self.source_id) if name_of else self.source_id
        return {
            "source_id": self.source_id,
            "source_name": source_name,
            "hops": len(self.steps),
            "nodes": self.nodes,
            "node_labels": [label(n) for n in self.nodes],
            "receipt_ids": self.receipt_ids,
            "steps": [s.to_dict(books) for s in self.steps],
        }


@dataclass
class SourceGraph:
    """Undirected graph for one independent catalog source."""

    source_id: str
    edges: Dict[Tuple[str, str], List[EdgeEvidence]] = field(default_factory=dict)
    nodes: set = field(default_factory=set)
    unresolved: List[dict] = field(default_factory=list)

    def add_edge(self, a: str, b: str, evidence: EdgeEvidence) -> None:
        self.nodes.add(a)
        self.nodes.add(b)
        key = edge_key(a, b)
        self.edges.setdefault(key, []).append(evidence)

    def adjacency(self) -> Dict[str, List[str]]:
        adj: Dict[str, List[str]] = {node: [] for node in self.nodes}
        for a, b in self.edges:
            adj.setdefault(a, []).append(b)
            adj.setdefault(b, []).append(a)
        for neighbours in adj.values():
            neighbours.sort()
        return adj

    def path_between(self, start: str, goal: str) -> Optional[PathInfo]:
        """Shortest simple path (BFS, deterministic neighbour order)."""
        if start not in self.nodes or goal not in self.nodes:
            return None
        if start == goal:
            return PathInfo(source_id=self.source_id, nodes=[start], steps=[])
        adj = self.adjacency()
        prev: Dict[str, Optional[str]] = {start: None}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            if current == goal:
                break
            for neighbour in adj.get(current, []):
                if neighbour not in prev:
                    prev[neighbour] = current
                    queue.append(neighbour)
        if goal not in prev:
            return None
        nodes_rev: List[str] = []
        cursor: Optional[str] = goal
        while cursor is not None:
            nodes_rev.append(cursor)
            cursor = prev[cursor]
        nodes = list(reversed(nodes_rev))
        steps: List[PathStep] = []
        for left, right in zip(nodes, nodes[1:]):
            evs = list(self.edges.get(edge_key(left, right), []))
            steps.append(PathStep(from_isbn13=left, to_isbn13=right, evidence=evs))
        return PathInfo(source_id=self.source_id, nodes=nodes, steps=steps)

    def direct_evidence(self, a: str, b: str) -> List[EdgeEvidence]:
        return list(self.edges.get(edge_key(a, b), []))


@dataclass
class GraphSet:
    graphs: Dict[str, SourceGraph]
    union: SourceGraph

    def source_ids(self) -> List[str]:
        return sorted(self.graphs.keys())


def build_graphs(
    receipts: Sequence[Receipt],
    canonical_source=None,
    introduced_order: Optional[Dict[str, str]] = None,
) -> GraphSet:
    """Build one graph per canonical source plus the all-source union graph.

    ``canonical_source`` is ``Ledger.canonical_source``; when omitted the
    receipt's own ``source_id`` is used.  ``introduced_order`` maps a
    replacement receipt id to its order id for evidence annotation.
    """
    graphs: Dict[str, SourceGraph] = {}
    union = SourceGraph(source_id="__union__")
    introduced_order = introduced_order or {}

    for receipt in receipts:
        if not receipt.signed:
            continue
        source_id = (
            canonical_source(receipt) if canonical_source else receipt.source_id
        )
        graph = graphs.setdefault(source_id, SourceGraph(source_id=source_id))
        order_id = introduced_order.get(receipt.receipt_id)

        query_key = receipt.query_key
        if query_key is None:
            graph.unresolved.append(
                {
                    "receipt_id": receipt.receipt_id,
                    "raw": receipt.queried_isbn,
                    "reason": "queried ISBN failed isbnlib validation",
                }
            )
            union.unresolved.append(graph.unresolved[-1])
            continue
        graph.nodes.add(query_key)
        union.nodes.add(query_key)

        for raw_returned, return_key in receipt.return_keys:
            if return_key is None:
                problem = {
                    "receipt_id": receipt.receipt_id,
                    "raw": raw_returned,
                    "reason": "returned ISBN failed isbnlib validation",
                }
                graph.unresolved.append(problem)
                union.unresolved.append(problem)
                continue
            graph.nodes.add(return_key)
            union.nodes.add(return_key)
            if return_key == query_key:
                # Same book via its ISBN-10 equivalent: merge, no relation.
                continue
            evidence = EdgeEvidence(
                source_id=source_id,
                receipt_id=receipt.receipt_id,
                occurrence_no=receipt.occurrence_no,
                export_id=receipt.export_id,
                query_raw=receipt.queried_isbn,
                returned_raw=raw_returned,
                introduced_by_order=order_id,
            )
            graph.add_edge(query_key, return_key, evidence)
            union.add_edge(query_key, return_key, evidence)

    return GraphSet(graphs=graphs, union=union)


def rebuild_source_graphs(
    existing: GraphSet,
    receipts: Sequence[Receipt],
    affected_sources: Sequence[str],
    canonical_source=None,
    introduced_order: Optional[Dict[str, str]] = None,
) -> GraphSet:
    """Incrementally rebuild only the affected source graphs.

    Unaffected ``SourceGraph`` objects are reused from ``existing``; the
    union display graph is rebuilt from the full effective receipt set
    (it is a derived merge view and cheap).
    """
    affected = set(affected_sources)
    rebuilt = build_graphs(
        receipts,
        canonical_source=canonical_source,
        introduced_order=introduced_order,
    )
    graphs = dict(existing.graphs)
    for source_id in affected:
        if source_id in rebuilt.graphs:
            graphs[source_id] = rebuilt.graphs[source_id]
        else:
            graphs.pop(source_id, None)
    return GraphSet(graphs=graphs, union=rebuilt.union)
