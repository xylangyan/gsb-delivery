"""Warranty description archive and Microdata field change orders.

The product library keeps supplementing its warranty fields from extruct's
Microdata results.  The same warranty note can reach a Product scope through
its own body (a direct ``itemprop`` property) or through an ``itemref`` path
that points at the very same node.  When a new page version arrives the
library therefore needs a field change order for every existing product card.

This module adds an *archive view* on top of the existing Microdata parser
(which keeps its original return value untouched):

* Nodes are matched across page versions through supplier-provided stable
  numbers (the HTML ``id`` that ``itemref`` resolves by default, or
  ``data-stable-id`` / Microdata ``itemid``).  Nodes that do not match are
  real additions or withdrawals.
* Within a Product scope every ``(description node, property name)`` pair is
  an occurrence exactly once, while every reachable simple path (a path that
  never visits the same node twice) is preserved as a tuple of finite,
  traceable edge records.  The edge table can be audited directly instead of
  enumerating every path.
* The change receipt distinguishes ``value_changed`` (same stable node, new
  content), ``node_removed`` (the stable node disappears from the page) and
  ``path_invalidated`` (the occurrence survives but a reaching edge/path is
  gone).  Repointing a reference to a different stable node that happens to
  carry identical text/type/link is reported as ``source_changed``; equal
  values never substitute for a missing source.
* Cycles between nested products are detected and reported through the edges
  that actually participate in the cycle; field resolution stays scope and
  stable-source based and never loops.
* A verified archive can be rebuilt from a whole page (full read) or by
  applying a ``ChangeSet`` of graph edits to the last confirmed version; both
  produce the same canonical warranty field map.  A ``WarrantyLedger`` keeps
  every confirmed version so old pages can be rechecked with their original
  references.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin

from w3lib.html import strip_html5_whitespace

from extruct.utils import parse_html
from extruct.w3cmicrodata import MicrodataExtractor

__all__ = [
    "ArchiveView",
    "ChangeReceipt",
    "ChangeEntry",
    "ChangeKind",
    "ChangeSet",
    "CycleReport",
    "Edge",
    "MicrodataGraph",
    "NodeRecord",
    "Occurrence",
    "ScopeRecord",
    "UnresolvedRef",
    "WarrantyLedger",
    "build_archive",
    "diff_archives",
    "compare_pages",
    "apply_change_set",
    "run_narrative_demo",
    "run_cycle_demo",
    "main",
    # compatibility aliases
    "WarrantyArchive",
    "Archive",
    "MicrodataArchive",
    "FieldChangeOrder",
    "ChangeOrder",
    "WarrantyChangeReceipt",
    "WarrantyOccurrence",
    "FieldOccurrence",
    "EdgeRecord",
    "GraphEdge",
    "DescriptionNode",
    "WarrantyTracker",
    "WarrantyStore",
    "EditSet",
    "PageChanges",
    "parse_warranty_archive",
    "archive_from_html",
    "build_warranty_archive",
    "compare_archives",
    "build_change_order",
    "make_change_receipt",
    "CHANGE_KIND_LABELS_ZH",
    "SCENARIO_V1_HTML",
    "SCENARIO_V2_HTML",
    "SCENARIO_V3_HTML",
]

DEFAULT_WARRANTY_PROPERTIES: Tuple[str, ...] = (
    "warranty",
    "warrantyDescription",
    "warranty_description",
    "warrantyNote",
)
WARRANTY_NAME_KEYWORDS: Tuple[str, ...] = ("warranty", "保修", "质保", "保固")

EDGE_PROPERTY = "property"
EDGE_ITEMREF = "itemref"

_CHANGE_KIND_VALUES = (
    "value_changed",
    "node_removed",
    "path_invalidated",
    "node_added",
    "source_changed",
    "occurrence_added",
    "occurrence_removed",
    "source_missing",
    "scope_added",
    "scope_removed",
    "path_added",
    "cycle",
)

CHANGE_KIND_LABELS_ZH: Dict[str, str] = {
    "value_changed": "值变更",
    "node_removed": "节点撤离",
    "path_invalidated": "仅路径失效",
    "node_added": "真实新增节点",
    "source_changed": "来源换发",
    "occurrence_added": "发生新增",
    "occurrence_removed": "发生撤离",
    "source_missing": "来源缺失",
    "scope_added": "商品卡新增",
    "scope_removed": "商品卡撤离",
    "path_added": "路径新增",
    "cycle": "引用循环",
}

_URL_ATTRIBUTES: Dict[str, str] = {
    "a": "href",
    "area": "href",
    "link": "href",
    "img": "src",
    "source": "src",
    "track": "src",
    "video": "src",
    "audio": "src",
    "iframe": "src",
    "embed": "src",
    "object": "data",
}

StableIdFn = Callable[[Any], str]


class ChangeKind(str, Enum):
    """Typed receipt entry kinds.

    The three headline categories required by the change order are
    ``VALUE_CHANGED`` (值变更), ``NODE_REMOVED`` (节点撤离) and
    ``PATH_INVALIDATED`` (仅路径失效).  The remaining members describe the
    equally traceable facts around a repoint, addition or cycle.
    """

    VALUE_CHANGED = "value_changed"
    NODE_REMOVED = "node_removed"
    PATH_INVALIDATED = "path_invalidated"
    NODE_ADDED = "node_added"
    SOURCE_CHANGED = "source_changed"
    OCCURRENCE_ADDED = "occurrence_added"
    OCCURRENCE_REMOVED = "occurrence_removed"
    SOURCE_MISSING = "source_missing"
    SCOPE_ADDED = "scope_added"
    SCOPE_REMOVED = "scope_removed"
    PATH_ADDED = "path_added"
    CYCLE = "cycle"


def default_stable_id(element: Any) -> str:
    """Return the supplier cross-version stable number of an element.

    Precedence: an explicit ``data-stable-id`` supplier number, the HTML
    ``id`` (the token ``itemref`` resolves against), then the Microdata
    ``itemid``.  Elements without any stable attribute get a structural path
    key so they stay addressable inside one version.
    """
    for attribute in ("data-stable-id", "id", "itemid"):
        value = element.get(attribute)
        if value is not None and value.strip():
            return value.strip()
    try:
        return "path:" + element.getroottree().getpath(element)
    except Exception:
        return "node:" + str(id(element))


def is_warranty_property(
    name: str,
    extra_names: Sequence[str] = DEFAULT_WARRANTY_PROPERTIES,
    keywords: Sequence[str] = WARRANTY_NAME_KEYWORDS,
) -> bool:
    """Whether an itemprop name denotes a warranty description field."""
    if not name:
        return False
    lowered = name.strip().lower()
    if lowered in {item.strip().lower() for item in extra_names}:
        return True
    return any(keyword.lower() in lowered for keyword in keywords)


def _normalize_text(value: Optional[str]) -> str:
    return "".join((value or "").split())


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


@dataclass(frozen=True)
class Edge:
    """A finite, auditable linkage record between two stable nodes."""

    kind: str
    source: str
    target: str
    property: Optional[str] = None
    ref: Optional[str] = None
    resolved: bool = True
    edge_id: str = field(init=False)

    def __post_init__(self) -> None:
        edge_id = f"{self.kind}|{self.source}->{self.target}"
        if self.property:
            edge_id += f"@{self.property}"
        if self.ref and self.ref != self.target:
            edge_id += f"#{self.ref}"
        if not self.resolved:
            edge_id += "(unresolved)"
        object.__setattr__(self, "edge_id", edge_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "kind": self.kind,
            "source": self.source,
            "target": self.target,
            "property": self.property,
            "ref": self.ref,
            "resolved": self.resolved,
        }


@dataclass(frozen=True)
class NodeRecord:
    """A product scope, description node or itemref target in a page."""

    node_id: str
    tag: str
    is_scope: bool = False
    itemtype: Tuple[str, ...] = ()
    itemid: Optional[str] = None
    properties: Tuple[str, ...] = ()
    text: str = ""
    value: Any = None
    link: Optional[str] = None
    scope_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "tag": self.tag,
            "is_scope": self.is_scope,
            "itemtype": list(self.itemtype),
            "itemid": self.itemid,
            "properties": list(self.properties),
            "text": self.text,
            "value": _json_safe(self.value),
            "link": self.link,
            "scope_id": self.scope_id,
        }


@dataclass(frozen=True)
class ScopeRecord:
    """A Product (or other itemscope) card in the archive."""

    scope_id: str
    node_id: str
    itemtype: Tuple[str, ...] = ()
    name: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scope_id": self.scope_id,
            "node_id": self.node_id,
            "itemtype": list(self.itemtype),
            "name": self.name,
        }


@dataclass(frozen=True)
class Occurrence:
    """Exactly one ``(scope, description node, property name)`` occurrence.

    ``paths`` holds every simple reachable path (no repeated node), each path
    being an ordered tuple of :class:`Edge` records.
    """

    scope_id: str
    node_id: str
    property: str
    value: Any
    text: str
    link: Optional[str]
    paths: Tuple[Tuple[Edge, ...], ...] = ()
    truncated: bool = False

    @property
    def path_count(self) -> int:
        return len(self.paths)

    @property
    def edge_ids(self) -> Tuple[str, ...]:
        return tuple(sorted({edge.edge_id for path in self.paths for edge in path}))

    def path_edge_id_lists(self) -> List[List[str]]:
        return [[edge.edge_id for edge in path] for path in self.paths]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scope_id": self.scope_id,
            "node_id": self.node_id,
            "property": self.property,
            "value": _json_safe(self.value),
            "text": self.text,
            "link": self.link,
            "path_count": self.path_count,
            "path_edge_ids": self.path_edge_id_lists(),
            "paths": [[edge.to_dict() for edge in path] for path in self.paths],
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class CycleReport:
    """One elementary cycle, containing only the edges that participate."""

    cycle_id: str
    nodes: Tuple[str, ...]
    edges: Tuple[Edge, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "nodes": list(self.nodes),
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass(frozen=True)
class UnresolvedRef:
    """An ``itemref`` token that does not resolve to any element."""

    scope_id: str
    ref: str
    edge: Edge

    def to_dict(self) -> Dict[str, Any]:
        return {"scope_id": self.scope_id, "ref": self.ref, "edge": self.edge.to_dict()}


@dataclass(frozen=True)
class ChangeEntry:
    """One typed fact on a field change order."""

    kind: str
    scope_id: Optional[str] = None
    property: Optional[str] = None
    node_id: Optional[str] = None
    old_node_id: Optional[str] = None
    new_node_id: Optional[str] = None
    old_value: Any = None
    new_value: Any = None
    old_text: Optional[str] = None
    new_text: Optional[str] = None
    link: Optional[str] = None
    edges: Tuple[Edge, ...] = ()
    path_count_old: Optional[int] = None
    path_count_new: Optional[int] = None
    ref: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "kind_zh": CHANGE_KIND_LABELS_ZH.get(self.kind, self.kind),
            "scope_id": self.scope_id,
            "property": self.property,
            "node_id": self.node_id,
            "old_node_id": self.old_node_id,
            "new_node_id": self.new_node_id,
            "old_value": _json_safe(self.old_value),
            "new_value": _json_safe(self.new_value),
            "old_text": self.old_text,
            "new_text": self.new_text,
            "link": self.link,
            "edges": [edge.to_dict() for edge in self.edges],
            "edge_ids": [edge.edge_id for edge in self.edges],
            "path_count_old": self.path_count_old,
            "path_count_new": self.path_count_new,
            "ref": self.ref,
            "detail": _json_safe(self.detail),
        }


@dataclass
class ChangeReceipt:
    """The field change order / receipt between two confirmed archives."""

    version_from: Optional[str]
    version_to: Optional[str]
    entries: List[ChangeEntry] = field(default_factory=list)
    cycles: List[CycleReport] = field(default_factory=list)
    unresolved_refs: List[UnresolvedRef] = field(default_factory=list)

    def of_kind(self, kind: str | ChangeKind) -> List[ChangeEntry]:
        wanted = kind.value if isinstance(kind, ChangeKind) else kind
        return [entry for entry in self.entries if entry.kind == wanted]

    def for_scope(self, scope_id: str) -> List[ChangeEntry]:
        return [entry for entry in self.entries if entry.scope_id == scope_id]

    @property
    def value_changes(self) -> List[ChangeEntry]:
        return self.of_kind(ChangeKind.VALUE_CHANGED)

    @property
    def node_removals(self) -> List[ChangeEntry]:
        return self.of_kind(ChangeKind.NODE_REMOVED)

    @property
    def path_invalidations(self) -> List[ChangeEntry]:
        return self.of_kind(ChangeKind.PATH_INVALIDATED)

    @property
    def source_changes(self) -> List[ChangeEntry]:
        return self.of_kind(ChangeKind.SOURCE_CHANGED)

    @property
    def node_additions(self) -> List[ChangeEntry]:
        return self.of_kind(ChangeKind.NODE_ADDED)

    @property
    def missing_sources(self) -> List[ChangeEntry]:
        return self.of_kind(ChangeKind.SOURCE_MISSING)

    @property
    def cycle_edges(self) -> List[Edge]:
        seen = set()
        result: List[Edge] = []
        for cycle in self.cycles:
            for edge in cycle.edges:
                if edge.edge_id not in seen:
                    seen.add(edge.edge_id)
                    result.append(edge)
        return result

    @property
    def is_empty(self) -> bool:
        return not self.entries and not self.cycles and not self.unresolved_refs

    def summary(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for entry in self.entries:
            counts[entry.kind] = counts.get(entry.kind, 0) + 1
        return {
            "version_from": self.version_from,
            "version_to": self.version_to,
            "entry_count": len(self.entries),
            "counts": counts,
            "cycle_count": len(self.cycles),
            "cycle_edge_count": len(self.cycle_edges),
            "unresolved_ref_count": len(self.unresolved_refs),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version_from": self.version_from,
            "version_to": self.version_to,
            "summary": self.summary(),
            "entries": [entry.to_dict() for entry in self.entries],
            "cycles": [cycle.to_dict() for cycle in self.cycles],
            "unresolved_refs": [ref.to_dict() for ref in self.unresolved_refs],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(
            self.to_dict(), ensure_ascii=False, indent=indent, default=str
        )


@dataclass
class ArchiveView:
    """The deduplicated, path-preserving archive of one page version."""

    version: Optional[str]
    base_url: Optional[str]
    nodes: Dict[str, NodeRecord]
    scopes: Dict[str, ScopeRecord]
    edges: Tuple[Edge, ...]
    occurrences: Dict[str, Dict[str, Dict[str, Occurrence]]]
    cycles: Tuple[CycleReport, ...] = ()
    unresolved_refs: Tuple[UnresolvedRef, ...] = ()
    warranty_properties: Tuple[str, ...] = DEFAULT_WARRANTY_PROPERTIES
    warranty_keywords: Tuple[str, ...] = WARRANTY_NAME_KEYWORDS

    def is_warranty_property(self, name: str) -> bool:
        return is_warranty_property(
            name, self.warranty_properties, self.warranty_keywords
        )

    def edge_id_set(self) -> set[str]:
        return {edge.edge_id for edge in self.edges}

    def itemref_edges(self, scope_id: str) -> List[Edge]:
        return [
            edge
            for edge in self.edges
            if edge.kind == EDGE_ITEMREF and edge.source == scope_id
        ]

    def original_refs(self, scope_id: str) -> List[str]:
        """Raw ``itemref`` tokens as recorded for a scope in this version."""
        return [edge.ref or edge.target for edge in self.itemref_edges(scope_id)]

    def occurrences_for(
        self, scope_id: str, property_name: Optional[str] = None
    ) -> Dict[str, Occurrence]:
        props = self.occurrences.get(scope_id, {})
        if property_name is None:
            merged: Dict[str, Occurrence] = {}
            for nodes in props.values():
                merged.update(nodes)
            return merged
        return dict(props.get(property_name, {}))

    def scope_node_count(
        self, scope_id: str, property_name: Optional[str] = None
    ) -> int:
        """Distinct description node stable ids occurring in a scope."""
        if property_name is not None:
            return len(self.occurrences_for(scope_id, property_name))
        return len(self.occurrences_for(scope_id))

    def scope_path_count(
        self, scope_id: str, property_name: Optional[str] = None
    ) -> int:
        """Total number of preserved reachable paths in a scope."""
        return sum(
            occurrence.path_count
            for occurrence in self.occurrences_for(scope_id, property_name).values()
        )

    def cycle_edge_ids(self) -> set[str]:
        return {edge.edge_id for cycle in self.cycles for edge in cycle.edges}

    def field_snapshot(
        self, properties: Optional[Sequence[str]] = None
    ) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
        """Canonical, deterministic map of the real business warranty fields.

        The structure is ``scope_id -> property name -> occurrence list``
        sorted by stable node id.  It contains exactly one entry per
        ``(node, property)`` occurrence plus its traceable path edge ids; it
        is the parity target for full-page reads and incremental applies.
        """
        snapshot: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        for scope_id in sorted(self.scopes):
            props_out: Dict[str, List[Dict[str, Any]]] = {}
            for property_name, node_occurrences in self.occurrences.get(
                scope_id, {}
            ).items():
                if properties is not None:
                    if property_name not in set(properties):
                        continue
                elif not self.is_warranty_property(property_name):
                    continue
                props_out[property_name] = [
                    {
                        "node_id": node_id,
                        "value": _json_safe(occurrence.value),
                        "text": occurrence.text,
                        "link": occurrence.link,
                        "path_count": occurrence.path_count,
                        "path_edge_ids": occurrence.path_edge_id_lists(),
                    }
                    for node_id, occurrence in sorted(node_occurrences.items())
                ]
            if props_out:
                snapshot[scope_id] = props_out
        return snapshot

    def warranty_fields(self) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
        return self.field_snapshot()

    def to_graph(self) -> "MicrodataGraph":
        graph = MicrodataGraph(base_url=self.base_url)
        graph.nodes = dict(self.nodes)
        graph.edges = list(self.edges)
        graph.unresolved = list(self.unresolved_refs)
        graph._edge_ids = {edge.edge_id for edge in self.edges}
        graph.warranty_properties = self.warranty_properties
        graph.warranty_keywords = self.warranty_keywords
        return graph

    def apply_changes(
        self, changes: "ChangeSet", version: Optional[str] = None
    ) -> "ArchiveView":
        graph = self.to_graph()
        changes.apply(graph)
        return graph.archive(version=version or changes.version or self.version)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "base_url": self.base_url,
            "nodes": {
                node_id: record.to_dict()
                for node_id, record in sorted(self.nodes.items())
            },
            "scopes": {
                scope_id: record.to_dict()
                for scope_id, record in sorted(self.scopes.items())
            },
            "edges": [edge.to_dict() for edge in self.edges],
            "occurrences": {
                scope_id: {
                    property_name: {
                        node_id: occurrence.to_dict()
                        for node_id, occurrence in sorted(node_occurrences.items())
                    }
                    for property_name, node_occurrences in sorted(props.items())
                }
                for scope_id, props in sorted(self.occurrences.items())
            },
            "cycles": [cycle.to_dict() for cycle in self.cycles],
            "unresolved_refs": [ref.to_dict() for ref in self.unresolved_refs],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(
            self.to_dict(), ensure_ascii=False, indent=indent, default=str
        )


def _simple_paths(
    adjacency: Dict[str, List[Edge]],
    start: str,
    target: str,
    path_limit: Optional[int] = None,
) -> Tuple[Tuple[Edge, ...], ...]:
    """Enumerate simple paths (no repeated node) from ``start`` to ``target``.

    Iterative DFS keeps cycle-heavy graphs terminating; parallel typed edges
    between the same nodes produce distinct paths because edge records differ.
    """
    results: List[Tuple[Edge, ...]] = []
    stack: List[Tuple[str, Tuple[str, ...], Tuple[Edge, ...]]] = [(start, (start,), ())]
    truncated = False
    while stack:
        node, visited, path = stack.pop()
        outgoing = adjacency.get(node, ())
        for edge in outgoing:
            if edge.target in visited:
                continue
            new_path = path + (edge,)
            if edge.target == target:
                results.append(new_path)
                if path_limit is not None and len(results) >= path_limit:
                    truncated = True
                    break
                continue
            stack.append((edge.target, visited + (edge.target,), new_path))
        if truncated:
            break
    results.sort(key=lambda path: tuple(edge.edge_id for edge in path))
    return tuple(results)


def detect_cycles(edges: Sequence[Edge], max_cycles: int = 128) -> List[CycleReport]:
    """Find elementary directed cycles and report only their participating edges."""
    adjacency: Dict[str, List[Edge]] = {}
    nodes: set[str] = set()
    for edge in edges:
        nodes.add(edge.source)
        nodes.add(edge.target)
        adjacency.setdefault(edge.source, []).append(edge)

    # Tarjan's SCC algorithm identifies the cyclic components.
    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    on_stack: set[str] = set()
    stack_nodes: List[str] = []
    components: List[List[str]] = []

    def strong_connect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack_nodes.append(node)
        on_stack.add(node)
        for edge in adjacency.get(node, ()):
            neighbour = edge.target
            if neighbour not in indices:
                strong_connect(neighbour)
                lowlink[node] = min(lowlink[node], lowlink[neighbour])
            elif neighbour in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbour])
        if lowlink[node] == indices[node]:
            component: List[str] = []
            while True:
                member = stack_nodes.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(nodes):
        if node not in indices:
            strong_connect(node)

    cyclic_components = [
        set(component)
        for component in components
        if len(component) > 1
        or any(
            edge.source == edge.target and edge.source in component for edge in edges
        )
    ]
    cyclic_node_sets = [set(component) for component in cyclic_components]

    cycles: List[CycleReport] = []
    seen_cycle_keys: set[Tuple[str, ...]] = set()
    for component_nodes in cyclic_node_sets:
        for start in sorted(component_nodes):
            if len(cycles) >= max_cycles:
                return cycles
            _collect_elementary_cycles(
                start=start,
                current=start,
                visited=(start,),
                path_edges=(),
                adjacency=adjacency,
                component=component_nodes,
                cycles=cycles,
                seen_keys=seen_cycle_keys,
                max_cycles=max_cycles,
            )
    cycles.sort(key=lambda cycle: tuple(edge.edge_id for edge in cycle.edges))
    return cycles


def _collect_elementary_cycles(
    *,
    start: str,
    current: str,
    visited: Tuple[str, ...],
    path_edges: Tuple[Edge, ...],
    adjacency: Dict[str, List[Edge]],
    component: set[str],
    cycles: List[CycleReport],
    seen_keys: set[Tuple[str, ...]],
    max_cycles: int,
) -> None:
    for edge in adjacency.get(current, ()):
        target = edge.target
        if target not in component:
            continue
        if target == start and len(path_edges) >= 1:
            cycle_edges = path_edges + (edge,)
            key = tuple(sorted(edge.edge_id for edge in cycle_edges))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            cycle_nodes = tuple(visited)
            cycles.append(
                CycleReport(
                    cycle_id="cycle:"
                    + ",".join(sorted(edge.edge_id for edge in cycle_edges)),
                    nodes=cycle_nodes,
                    edges=cycle_edges,
                )
            )
            if len(cycles) >= max_cycles:
                return
        elif target not in visited and target > start:
            # Only start the walk at the smallest node to avoid duplicate
            # rotations of the same elementary cycle.
            _collect_elementary_cycles(
                start=start,
                current=target,
                visited=visited + (target,),
                path_edges=path_edges + (edge,),
                adjacency=adjacency,
                component=component,
                cycles=cycles,
                seen_keys=seen_keys,
                max_cycles=max_cycles,
            )


class MicrodataGraph:
    """Mutable stable-node graph built from one Microdata HTML page."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        stable_id_fn: Optional[StableIdFn] = None,
        warranty_properties: Sequence[str] = DEFAULT_WARRANTY_PROPERTIES,
        warranty_keywords: Sequence[str] = WARRANTY_NAME_KEYWORDS,
    ) -> None:
        self.base_url = base_url
        self.stable_id_fn: StableIdFn = stable_id_fn or default_stable_id
        self.warranty_properties: Tuple[str, ...] = tuple(warranty_properties)
        self.warranty_keywords: Tuple[str, ...] = tuple(warranty_keywords)
        self.nodes: Dict[str, NodeRecord] = {}
        self.edges: List[Edge] = []
        self.unresolved: List[UnresolvedRef] = []
        self._edge_ids: set[str] = set()
        self._extractor = MicrodataExtractor()

    def add_edge(self, edge: Edge) -> Edge:
        if edge.edge_id not in self._edge_ids:
            self._edge_ids.add(edge.edge_id)
            self.edges.append(edge)
        return edge

    def add_node(self, record: NodeRecord) -> None:
        self.nodes[record.node_id] = record

    def remove_node(self, node_id: str) -> None:
        self.nodes.pop(node_id, None)
        self.edges = [
            edge
            for edge in self.edges
            if edge.source != node_id and edge.target != node_id
        ]
        self._edge_ids = {edge.edge_id for edge in self.edges}
        self.unresolved = [ref for ref in self.unresolved if ref.scope_id != node_id]

    def remove_edges(
        self,
        *,
        edge_id: Optional[str] = None,
        kind: Optional[str] = None,
        source: Optional[str] = None,
        target: Optional[str] = None,
        property_name: Optional[str] = None,
    ) -> List[Edge]:
        removed: List[Edge] = []
        kept: List[Edge] = []
        for edge in self.edges:
            matches = True
            if edge_id is not None and edge.edge_id != edge_id:
                matches = False
            if kind is not None and edge.kind != kind:
                matches = False
            if source is not None and edge.source != source:
                matches = False
            if target is not None and edge.target != target:
                matches = False
            if property_name is not None and edge.property != property_name:
                matches = False
            if matches:
                removed.append(edge)
            else:
                kept.append(edge)
        self.edges = kept
        self._edge_ids = {edge.edge_id for edge in kept}
        for edge in removed:
            if edge.kind == EDGE_ITEMREF and not edge.resolved:
                self.unresolved = [
                    ref
                    for ref in self.unresolved
                    if not (
                        ref.scope_id == edge.source
                        and ref.ref == (edge.ref or edge.target)
                    )
                ]
        return removed

    def clone(self) -> "MicrodataGraph":
        graph = MicrodataGraph(
            base_url=self.base_url,
            stable_id_fn=self.stable_id_fn,
            warranty_properties=self.warranty_properties,
            warranty_keywords=self.warranty_keywords,
        )
        graph.nodes = dict(self.nodes)
        graph.edges = list(self.edges)
        graph.unresolved = list(self.unresolved)
        graph._edge_ids = set(self._edge_ids)
        return graph

    def _link_for(self, element: Any) -> Optional[str]:
        attribute = _URL_ATTRIBUTES.get(element.tag)
        if attribute is not None:
            value = element.get(attribute)
            if value is not None:
                return urljoin(self.base_url or "", strip_html5_whitespace(value))
        if element.get("itemprop"):
            try:
                links = element.xpath(".//a[@href][1]")
            except Exception:  # pragma: no cover
                links = []
            if links:
                return urljoin(
                    self.base_url or "",
                    strip_html5_whitespace(links[0].get("href", "")),
                )
        return None

    def _record(self, element: Any) -> str:
        node_id = self.stable_id_fn(element)
        if node_id in self.nodes:
            return node_id
        properties = (
            tuple(element.get("itemprop", "").split())
            if element.get("itemprop")
            else ()
        )
        itemtype = (
            tuple(element.get("itemtype", "").split())
            if element.get("itemtype")
            else ()
        )
        is_scope = element.get("itemscope") is not None
        text = ""
        value: Any = None
        if properties:
            try:
                value = self._extractor._extract_property_value(
                    element,
                    items_seen=set(),
                    base_url=self.base_url or "",
                    itemids={},
                )
            except Exception:  # pragma: no cover - defensive parser boundary
                value = None
            try:
                text = self._extractor._extract_textContent(element).strip()
            except Exception:  # pragma: no cover
                text = (
                    (element.text_content() or "").strip()
                    if hasattr(element, "text_content")
                    else ""
                )
        scope_ancestors = element.xpath("ancestor-or-self::*[@itemscope][1]")
        scope_id = self.stable_id_fn(scope_ancestors[0]) if scope_ancestors else None
        self.nodes[node_id] = NodeRecord(
            node_id=node_id,
            tag=getattr(element, "tag", ""),
            is_scope=is_scope,
            itemtype=itemtype,
            itemid=element.get("itemid"),
            properties=properties,
            text=text,
            value=value,
            link=self._link_for(element),
            scope_id=scope_id,
        )
        return node_id

    def build(self, html: str | bytes | Any) -> "MicrodataGraph":
        if isinstance(html, (str, bytes)):
            tree = parse_html(html, encoding="UTF-8")
        else:
            tree = html
        for scope_element in self._extractor._xp_item(tree):
            scope_id = self._record(scope_element)
            for property_element in self._extractor._xp_prop(scope_element):
                node_id = self._record(property_element)
                for name in property_element.get("itemprop", "").split():
                    self.add_edge(Edge(EDGE_PROPERTY, scope_id, node_id, property=name))
            for token in scope_element.get("itemref", "").split():
                matches = scope_element.xpath("id($rid)[1]", rid=token)
                if not matches:
                    edge = Edge(
                        EDGE_ITEMREF, scope_id, token, ref=token, resolved=False
                    )
                    self.add_edge(edge)
                    self.unresolved.append(
                        UnresolvedRef(scope_id=scope_id, ref=token, edge=edge)
                    )
                    continue
                target_element = matches[0]
                target_id = self._record(target_element)
                self.add_edge(Edge(EDGE_ITEMREF, scope_id, target_id, ref=token))
                self._merge_ref_properties(scope_id, target_element, target_id)
        return self

    def _merge_ref_properties(
        self, scope_id: str, target_element: Any, target_id: str
    ) -> None:
        # A referenced element that is itself a full item (itemscope +
        # itemprop) contributes under its own itemprop names; the itemref edge
        # is the reaching path and its node record carries the names.
        if target_element.get("itemscope") is not None and target_element.get(
            "itemprop"
        ):
            return
        base_scope = target_element.xpath("ancestor-or-self::*[@itemscope][1]")
        base_scope_element = base_scope[0] if base_scope else None
        for property_element in target_element.xpath(
            "descendant-or-self::*[@itemprop]"
        ):
            parent_scope = property_element.xpath("ancestor::*[@itemscope][1]")
            parent_scope_element = parent_scope[0] if parent_scope else None
            # Same scope-consistency rule as extruct's itemref handling.
            if parent_scope_element != base_scope_element:
                continue
            property_id = self._record(property_element)
            for name in property_element.get("itemprop", "").split():
                if property_element is target_element:
                    # The itemref edge lands directly on the binding node.
                    continue
                self.add_edge(
                    Edge(EDGE_PROPERTY, target_id, property_id, property=name)
                )

    def _derive_bindings(self) -> Dict[Tuple[str, str], set[str]]:
        """Derive ``(scope, node) -> property names`` bindings from edges/nodes."""
        bindings: Dict[Tuple[str, str], set[str]] = {}

        def bind(scope_id: str, node_id: str, name: str) -> None:
            if name:
                bindings.setdefault((scope_id, node_id), set()).add(name)

        for edge in self.edges:
            if edge.kind == EDGE_PROPERTY and edge.property:
                bind(edge.source, edge.target, edge.property)

        property_edges_from: Dict[str, List[Edge]] = {}
        for edge in self.edges:
            if edge.kind == EDGE_PROPERTY:
                property_edges_from.setdefault(edge.source, []).append(edge)

        for edge in self.edges:
            if edge.kind != EDGE_ITEMREF or not edge.resolved:
                continue
            target_record = self.nodes.get(edge.target)
            if target_record is None:
                continue
            if target_record.is_scope and target_record.properties:
                # Referenced element is itself a full item carrying itemprop:
                # it contributes under its own property names as one nested
                # occurrence; its inner properties stay in its own scope.
                for name in target_record.properties:
                    bind(edge.source, edge.target, name)
                continue
            # Ordinary target: the target itself may carry the property name
            # (the shared-note case), and wrapper targets expose descendant
            # property edges that the ref rule merges into this scope.
            for name in target_record.properties:
                bind(edge.source, edge.target, name)
            for property_edge in property_edges_from.get(edge.target, ()):
                if property_edge.property:
                    bind(edge.source, property_edge.target, property_edge.property)
        return bindings

    def archive(self, version: Optional[str] = None) -> ArchiveView:
        cycles = detect_cycles(self.edges)
        adjacency: Dict[str, List[Edge]] = {}
        for edge in self.edges:
            adjacency.setdefault(edge.source, []).append(edge)

        bindings = self._derive_bindings()
        occurrences: Dict[str, Dict[str, Dict[str, Occurrence]]] = {}
        for (scope_id, node_id), names in sorted(bindings.items()):
            if scope_id not in self.nodes or not self.nodes[scope_id].is_scope:
                continue
            node_record = self.nodes.get(node_id)
            for name in sorted(names):
                paths = _simple_paths(adjacency, scope_id, node_id)
                occurrence = Occurrence(
                    scope_id=scope_id,
                    node_id=node_id,
                    property=name,
                    value=node_record.value if node_record is not None else None,
                    text=node_record.text if node_record is not None else "",
                    link=node_record.link if node_record is not None else None,
                    paths=paths,
                )
                occurrences.setdefault(scope_id, {}).setdefault(name, {})[node_id] = (
                    occurrence
                )

        scopes: Dict[str, ScopeRecord] = {}
        for scope_id, record in sorted(self.nodes.items()):
            if not record.is_scope:
                continue
            name_occurrences = occurrences.get(scope_id, {}).get("name", {})
            name = (
                next(iter(name_occurrences.values())).text if name_occurrences else None
            )
            scopes[scope_id] = ScopeRecord(
                scope_id=scope_id,
                node_id=scope_id,
                itemtype=record.itemtype,
                name=name,
            )

        return ArchiveView(
            version=version,
            base_url=self.base_url,
            nodes=dict(self.nodes),
            scopes=scopes,
            edges=tuple(self.edges),
            occurrences=occurrences,
            cycles=tuple(cycles),
            unresolved_refs=tuple(self.unresolved),
            warranty_properties=self.warranty_properties,
            warranty_keywords=self.warranty_keywords,
        )


def build_archive(
    html: str | bytes | Any,
    *,
    version: Optional[str] = None,
    base_url: Optional[str] = None,
    stable_id_fn: Optional[StableIdFn] = None,
    warranty_properties: Sequence[str] = DEFAULT_WARRANTY_PROPERTIES,
    warranty_keywords: Sequence[str] = WARRANTY_NAME_KEYWORDS,
) -> ArchiveView:
    """Parse a whole page and return its warranty archive view."""
    graph = MicrodataGraph(
        base_url=base_url,
        stable_id_fn=stable_id_fn,
        warranty_properties=warranty_properties,
        warranty_keywords=warranty_keywords,
    )
    graph.build(html)
    return graph.archive(version=version)


def _signatures_equal(old: Occurrence, new: Occurrence) -> bool:
    return (
        _normalize_text(old.text) == _normalize_text(new.text)
        and old.link == new.link
        and _json_safe(old.value) == _json_safe(new.value)
    )


def diff_archives(
    old: ArchiveView,
    new: ArchiveView,
    version_from: Optional[str] = None,
    version_to: Optional[str] = None,
) -> ChangeReceipt:
    """Produce the field change order (receipt) between two archive versions."""
    entries: List[ChangeEntry] = []
    version_from = version_from if version_from is not None else old.version
    version_to = version_to if version_to is not None else new.version

    old_node_ids = set(old.nodes)
    new_node_ids = set(new.nodes)

    for node_id in sorted(old_node_ids - new_node_ids):
        record = old.nodes[node_id]
        entries.append(
            ChangeEntry(
                kind=ChangeKind.NODE_REMOVED.value,
                scope_id=node_id if record.is_scope else record.scope_id,
                node_id=node_id,
                old_value=_json_safe(record.value),
                old_text=record.text,
                detail={
                    "tag": record.tag,
                    "itemtype": list(record.itemtype),
                    "page_level": True,
                },
            )
        )
    for node_id in sorted(new_node_ids - old_node_ids):
        record = new.nodes[node_id]
        entries.append(
            ChangeEntry(
                kind=ChangeKind.NODE_ADDED.value,
                scope_id=node_id if record.is_scope else record.scope_id,
                node_id=node_id,
                new_value=_json_safe(record.value),
                new_text=record.text,
                detail={
                    "tag": record.tag,
                    "itemtype": list(record.itemtype),
                    "page_level": True,
                },
            )
        )

    old_scope_ids = set(old.scopes)
    new_scope_ids = set(new.scopes)
    for scope_id in sorted(old_scope_ids - new_scope_ids):
        entries.append(
            ChangeEntry(
                kind=ChangeKind.SCOPE_REMOVED.value, scope_id=scope_id, node_id=scope_id
            )
        )
    for scope_id in sorted(new_scope_ids - old_scope_ids):
        entries.append(
            ChangeEntry(
                kind=ChangeKind.SCOPE_ADDED.value, scope_id=scope_id, node_id=scope_id
            )
        )

    new_edge_ids = new.edge_id_set()
    old_edge_by_id = {edge.edge_id: edge for edge in old.edges}
    new_edge_by_id = {edge.edge_id: edge for edge in new.edges}

    for scope_id in sorted(old_scope_ids | new_scope_ids):
        old_properties = old.occurrences.get(scope_id, {})
        new_properties = new.occurrences.get(scope_id, {})
        for property_name in sorted(set(old_properties) | set(new_properties)):
            old_occurrences = old_properties.get(property_name, {})
            new_occurrences = new_properties.get(property_name, {})
            for node_id in sorted(set(old_occurrences) | set(new_occurrences)):
                old_occurrence = old_occurrences.get(node_id)
                new_occurrence = new_occurrences.get(node_id)
                if old_occurrence is not None and new_occurrence is not None:
                    _diff_matching_occurrence(
                        entries,
                        scope_id,
                        property_name,
                        node_id,
                        old_occurrence,
                        new_occurrence,
                        old_edge_by_id,
                        new_edge_by_id,
                    )
                elif old_occurrence is not None:
                    _diff_removed_occurrence(
                        entries,
                        scope_id,
                        property_name,
                        node_id,
                        old_occurrence,
                        new_occurrences,
                        new.nodes,
                        new_edge_ids,
                        old_edge_by_id,
                    )
                else:
                    assert new_occurrence is not None
                    entries.append(
                        ChangeEntry(
                            kind=ChangeKind.OCCURRENCE_ADDED.value,
                            scope_id=scope_id,
                            property=property_name,
                            node_id=node_id,
                            new_value=_json_safe(new_occurrence.value),
                            new_text=new_occurrence.text,
                            link=new_occurrence.link,
                            path_count_new=new_occurrence.path_count,
                            detail={
                                "node_existed_in_previous_version": node_id in old.nodes
                            },
                        )
                    )

    for unresolved in new.unresolved_refs:
        entries.append(
            ChangeEntry(
                kind=ChangeKind.SOURCE_MISSING.value,
                scope_id=unresolved.scope_id,
                ref=unresolved.ref,
                edges=(unresolved.edge,),
                detail={"expected_node_id": unresolved.ref},
            )
        )

    for cycle in new.cycles:
        entries.append(
            ChangeEntry(
                kind=ChangeKind.CYCLE.value,
                edges=cycle.edges,
                detail={"cycle_id": cycle.cycle_id, "nodes": list(cycle.nodes)},
            )
        )

    return ChangeReceipt(
        version_from=version_from,
        version_to=version_to,
        entries=entries,
        cycles=list(new.cycles),
        unresolved_refs=list(new.unresolved_refs),
    )


def _diff_matching_occurrence(
    entries: List[ChangeEntry],
    scope_id: str,
    property_name: str,
    node_id: str,
    old_occurrence: Occurrence,
    new_occurrence: Occurrence,
    old_edge_by_id: Dict[str, Edge],
    new_edge_by_id: Dict[str, Edge],
) -> None:
    if not _signatures_equal(old_occurrence, new_occurrence):
        entries.append(
            ChangeEntry(
                kind=ChangeKind.VALUE_CHANGED.value,
                scope_id=scope_id,
                property=property_name,
                node_id=node_id,
                old_value=_json_safe(old_occurrence.value),
                new_value=_json_safe(new_occurrence.value),
                old_text=old_occurrence.text,
                new_text=new_occurrence.text,
                link=new_occurrence.link,
                path_count_old=old_occurrence.path_count,
                path_count_new=new_occurrence.path_count,
            )
        )
    lost_ids = set(old_occurrence.edge_ids) - set(new_occurrence.edge_ids)
    gained_ids = set(new_occurrence.edge_ids) - set(old_occurrence.edge_ids)
    if lost_ids:
        edges = tuple(
            old_edge_by_id[edge_id]
            for edge_id in sorted(lost_ids)
            if edge_id in old_edge_by_id
        )
        entries.append(
            ChangeEntry(
                kind=ChangeKind.PATH_INVALIDATED.value,
                scope_id=scope_id,
                property=property_name,
                node_id=node_id,
                edges=edges,
                path_count_old=old_occurrence.path_count,
                path_count_new=new_occurrence.path_count,
                detail={"lost_edge_ids": sorted(lost_ids)},
            )
        )
    if gained_ids:
        edges = tuple(
            new_edge_by_id[edge_id]
            for edge_id in sorted(gained_ids)
            if edge_id in new_edge_by_id
        )
        entries.append(
            ChangeEntry(
                kind=ChangeKind.PATH_ADDED.value,
                scope_id=scope_id,
                property=property_name,
                node_id=node_id,
                edges=edges,
                path_count_old=old_occurrence.path_count,
                path_count_new=new_occurrence.path_count,
                detail={"added_edge_ids": sorted(gained_ids)},
            )
        )


def _diff_removed_occurrence(
    entries: List[ChangeEntry],
    scope_id: str,
    property_name: str,
    node_id: str,
    old_occurrence: Occurrence,
    new_occurrences: Dict[str, Occurrence],
    new_nodes: Dict[str, NodeRecord],
    new_edge_ids: set[str],
    old_edge_by_id: Dict[str, Edge],
) -> None:
    old_path_edges = tuple(edge for path in old_occurrence.paths for edge in path)
    lost_edges = tuple(
        edge for edge in old_path_edges if edge.edge_id not in new_edge_ids
    )

    if node_id in new_nodes:
        # The stable node still exists on the new page; only this scope lost
        # the occurrence.  A same-content different node is a repoint/source
        # switch, never a value change.
        replacements = [
            candidate
            for candidate in new_occurrences.values()
            if _signatures_equal(old_occurrence, candidate)
        ]
        replacements.sort(key=lambda occurrence: occurrence.node_id)
        if replacements:
            replacement = replacements[0]
            entries.append(
                ChangeEntry(
                    kind=ChangeKind.SOURCE_CHANGED.value,
                    scope_id=scope_id,
                    property=property_name,
                    node_id=node_id,
                    old_node_id=node_id,
                    new_node_id=replacement.node_id,
                    old_value=_json_safe(old_occurrence.value),
                    new_value=_json_safe(replacement.value),
                    old_text=old_occurrence.text,
                    new_text=replacement.text,
                    link=replacement.link,
                    path_count_old=old_occurrence.path_count,
                    path_count_new=replacement.path_count,
                    detail={"same_value": True, "identity_based": True},
                )
            )
        else:
            entries.append(
                ChangeEntry(
                    kind=ChangeKind.OCCURRENCE_REMOVED.value,
                    scope_id=scope_id,
                    property=property_name,
                    node_id=node_id,
                    old_value=_json_safe(old_occurrence.value),
                    old_text=old_occurrence.text,
                    path_count_old=old_occurrence.path_count,
                )
            )
        if lost_edges:
            entries.append(
                ChangeEntry(
                    kind=ChangeKind.PATH_INVALIDATED.value,
                    scope_id=scope_id,
                    property=property_name,
                    node_id=node_id,
                    edges=lost_edges,
                    path_count_old=old_occurrence.path_count,
                    path_count_new=0,
                    detail={"lost_edge_ids": [edge.edge_id for edge in lost_edges]},
                )
            )
    else:
        # The supplier stable number no longer matches any node: true withdrawal.
        entries.append(
            ChangeEntry(
                kind=ChangeKind.NODE_REMOVED.value,
                scope_id=scope_id,
                property=property_name,
                node_id=node_id,
                old_value=_json_safe(old_occurrence.value),
                old_text=old_occurrence.text,
                edges=old_path_edges,
                path_count_old=old_occurrence.path_count,
                detail={"page_level": False, "stable_node_withdrawn": True},
            )
        )


def compare_pages(
    old_html: str | bytes | Any,
    new_html: str | bytes | Any,
    *,
    base_url: Optional[str] = None,
    version_from: Optional[str] = None,
    version_to: Optional[str] = None,
    stable_id_fn: Optional[StableIdFn] = None,
) -> ChangeReceipt:
    """Read two whole pages and return their field change order."""
    old_archive = build_archive(
        old_html, version=version_from, base_url=base_url, stable_id_fn=stable_id_fn
    )
    new_archive = build_archive(
        new_html, version=version_to, base_url=base_url, stable_id_fn=stable_id_fn
    )
    return diff_archives(
        old_archive, new_archive, version_from=version_from, version_to=version_to
    )


def apply_change_set(archive: ArchiveView, changes: "ChangeSet") -> ArchiveView:
    """Apply incremental graph edits to a confirmed archive."""
    return archive.apply_changes(changes)


@dataclass
class Edit:
    """One graph mutation used by the incremental ingestion path."""

    operation: str
    edge_id: Optional[str] = None
    kind: Optional[str] = None
    source: Optional[str] = None
    target: Optional[str] = None
    property_name: Optional[str] = None
    node_id: Optional[str] = None
    node: Optional[NodeRecord] = None
    edge: Optional[Edge] = None


class ChangeSet:
    """A finite set of page-edit operations applied to a confirmed archive."""

    def __init__(
        self, version: Optional[str] = None, edits: Optional[Sequence[Edit]] = None
    ) -> None:
        self.version = version
        self.edits: List[Edit] = list(edits or ())

    def add(self, edit: Edit) -> "ChangeSet":
        self.edits.append(edit)
        return self

    @classmethod
    def remove_itemref(
        cls, scope_id: str, ref_id: str, version: Optional[str] = None
    ) -> "ChangeSet":
        return cls(
            version=version,
            edits=[
                Edit(
                    operation="remove_edge",
                    kind=EDGE_ITEMREF,
                    source=scope_id,
                    target=ref_id,
                )
            ],
        )

    @classmethod
    def repoint_itemref(
        cls,
        scope_id: str,
        old_ref: str,
        new_ref: str,
        version: Optional[str] = None,
    ) -> "ChangeSet":
        return cls(
            version=version,
            edits=[
                Edit(
                    operation="remove_edge",
                    kind=EDGE_ITEMREF,
                    source=scope_id,
                    target=old_ref,
                ),
                Edit(
                    operation="add_edge",
                    edge=Edge(EDGE_ITEMREF, scope_id, new_ref, ref=new_ref),
                ),
            ],
        )

    @classmethod
    def remove_node(cls, node_id: str, version: Optional[str] = None) -> "ChangeSet":
        return cls(
            version=version, edits=[Edit(operation="remove_node", node_id=node_id)]
        )

    @classmethod
    def upsert_node(
        cls, record: NodeRecord, version: Optional[str] = None
    ) -> "ChangeSet":
        return cls(version=version, edits=[Edit(operation="upsert_node", node=record)])

    def apply(self, graph: MicrodataGraph) -> MicrodataGraph:
        for edit in self.edits:
            if edit.operation == "add_edge" and edit.edge is not None:
                graph.add_edge(edit.edge)
            elif edit.operation == "remove_edge":
                graph.remove_edges(
                    edge_id=edit.edge_id,
                    kind=edit.kind,
                    source=edit.source,
                    target=edit.target,
                    property_name=edit.property_name,
                )
            elif edit.operation == "remove_node" and edit.node_id is not None:
                graph.remove_node(edit.node_id)
            elif edit.operation == "upsert_node" and edit.node is not None:
                graph.add_node(edit.node)
            else:  # pragma: no cover - defensive
                raise ValueError(f"Unknown change edit: {edit!r}")
        return graph


@dataclass
class _VersionRecord:
    version: str
    archive: ArchiveView
    html: Optional[str]
    receipt: Optional[ChangeReceipt]


class WarrantyLedger:
    """Versioned product-card warranty ledger.

    Ingestion mode one :meth:`ingest_page` reads the whole new page and diffs
    it against the last confirmed version.  Mode two :meth:`apply_change_set`
    starts from the last confirmed archive and applies editor change records.
    Both populate the same version history; :meth:`recheck` re-parses the
    stored original page so old references remain auditable.
    """

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        stable_id_fn: Optional[StableIdFn] = None,
        warranty_properties: Sequence[str] = DEFAULT_WARRANTY_PROPERTIES,
    ) -> None:
        self.base_url = base_url
        self.stable_id_fn = stable_id_fn
        self.warranty_properties = tuple(warranty_properties)
        self._versions: Dict[str, _VersionRecord] = {}
        self._order: List[str] = []

    def _build(self, html: str | bytes | Any, version: str) -> ArchiveView:
        return build_archive(
            html,
            version=version,
            base_url=self.base_url,
            stable_id_fn=self.stable_id_fn,
            warranty_properties=self.warranty_properties,
        )

    def latest_version(self) -> Optional[str]:
        return self._order[-1] if self._order else None

    def latest_archive(self) -> Optional[ArchiveView]:
        latest = self.latest_version()
        return self._versions[latest].archive if latest is not None else None

    def ingest_page(self, version: str, html: str | bytes | Any) -> ChangeReceipt:
        """Verify a new version by reading the whole page (mode one)."""
        archive = self._build(html, version)
        previous = self.latest_archive()
        receipt = (
            diff_archives(
                previous,
                archive,
                version_from=self.latest_version(),
                version_to=version,
            )
            if previous is not None
            else ChangeReceipt(
                version_from=None,
                version_to=version,
                entries=[],
                cycles=list(archive.cycles),
                unresolved_refs=list(archive.unresolved_refs),
            )
        )
        stored_html = html if isinstance(html, (str, bytes)) else None
        self._versions[version] = _VersionRecord(
            version=version, archive=archive, html=stored_html, receipt=receipt
        )
        self._order.append(version)
        return receipt

    def apply_change_set(self, version: str, changes: ChangeSet) -> ChangeReceipt:
        """Verify a new version by applying edits to the confirmed archive (mode two)."""
        previous = self.latest_archive()
        if previous is None:
            raise ValueError(
                "Cannot apply changes before a confirmed base version exists"
            )
        archive = previous.apply_changes(changes, version=version)
        receipt = diff_archives(
            previous, archive, version_from=self.latest_version(), version_to=version
        )
        self._versions[version] = _VersionRecord(
            version=version, archive=archive, html=None, receipt=receipt
        )
        self._order.append(version)
        return receipt

    def archive(self, version: str) -> ArchiveView:
        return self._versions[version].archive

    def receipt(self, version: str) -> Optional[ChangeReceipt]:
        return self._versions[version].receipt

    def receipt_between(self, old_version: str, new_version: str) -> ChangeReceipt:
        return diff_archives(
            self.archive(old_version),
            self.archive(new_version),
            version_from=old_version,
            version_to=new_version,
        )

    def recheck(self, version: str) -> ArchiveView:
        """Re-read the stored original HTML of an old version and rebuild it."""
        record = self._versions[version]
        if record.html is None:
            raise ValueError(
                f"Version {version!r} was produced incrementally and has no stored page HTML"
            )
        return self._build(record.html, version)

    def original_itemrefs(self, version: str, scope_id: str) -> List[str]:
        return self.archive(version).original_refs(scope_id)

    def warranty_fields(
        self, version: Optional[str] = None
    ) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
        target = version or self.latest_version()
        if target is None:
            return {}
        return self.archive(target).warranty_fields()

    def versions(self) -> List[str]:
        return list(self._order)


# ---------------------------------------------------------------------------
# Canonical 甲/乙/A/B narrative fixtures (also used by the CLI scenario demo)
# ---------------------------------------------------------------------------

_SCENARIO_BASE_URL = "https://supplier.example/shop/"
_WARRANTY_HREF = "https://supplier.example/warranty/terms"

SCENARIO_V1_HTML = f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>商品页 v1</title></head>
<body>
<main>
  <div itemscope itemtype="https://schema.org/Product" id="card-jia" itemref="note-warranty-a">
    <h1 itemprop="name">甲商品</h1>
    <p>保修说明：<span itemprop="warranty" id="note-warranty-a"><a href="{_WARRANTY_HREF}">两年</a></span></p>
    <p>独立说明：<span itemprop="warranty" id="note-warranty-b"><a href="{_WARRANTY_HREF}">两年</a></span></p>
  </div>
  <div itemscope itemtype="https://schema.org/Product" id="card-yi" itemref="note-warranty-a">
    <h1 itemprop="name">乙商品</h1>
  </div>
</main>
</body>
</html>
"""

SCENARIO_V2_HTML = SCENARIO_V1_HTML.replace(
    'id="card-jia" itemref="note-warranty-a"', 'id="card-jia"'
).replace("<title>商品页 v1</title>", "<title>商品页 v2</title>")

SCENARIO_V3_HTML = SCENARIO_V2_HTML.replace(
    'id="card-yi" itemref="note-warranty-a"', 'id="card-yi" itemref="note-warranty-b"'
).replace("<title>商品页 v2</title>", "<title>商品页 v3</title>")

CYCLE_SCENARIO_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>循环引用页</title></head>
<body>
<div itemscope itemtype="https://schema.org/Product" id="prod-c1" itemref="prod-c2">
  <h1 itemprop="name">循环甲商品</h1>
  <span itemprop="warranty" id="note-c1-w">循环保修甲</span>
  <span itemprop="warranty" id="note-decoy">循环保修甲</span>
  <div itemprop="isRelatedTo" itemscope itemtype="https://schema.org/Product" id="prod-c2" itemref="prod-c1">
    <h2 itemprop="name">循环乙商品</h2>
    <span itemprop="warranty" id="note-c2-w">循环保修乙</span>
  </div>
</div>
</body>
</html>
"""

MISSING_SOURCE_SCENARIO_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>缺失来源页</title></head>
<body>
<div itemscope itemtype="https://schema.org/Product" id="card-ref" itemref="note-ghost">
  <h1 itemprop="name">外置引用卡</h1>
</div>
<div itemscope itemtype="https://schema.org/Product" id="card-decoy">
  <h1 itemprop="name">独立说明卡</h1>
  <span itemprop="warranty" id="note-decoy">两年</span>
</div>
</body>
</html>
"""


def _ordinary_jia_value_counts() -> Dict[str, int]:
    extractor = MicrodataExtractor()
    counts: Dict[str, int] = {}
    for label, html in (
        ("v1", SCENARIO_V1_HTML),
        ("v2", SCENARIO_V2_HTML),
        ("v3", SCENARIO_V3_HTML),
    ):
        items = extractor.extract(html, base_url=_SCENARIO_BASE_URL)
        for item in items:
            if item.get("properties", {}).get("name") == "甲商品":
                warranty = item["properties"].get("warranty")
                counts[label] = len(warranty) if isinstance(warranty, list) else 1
    return counts


def run_narrative_demo() -> Dict[str, Any]:
    """Execute the full 甲/乙/A/B v1-v3 narrative and return checked facts."""
    v1 = build_archive(SCENARIO_V1_HTML, version="v1", base_url=_SCENARIO_BASE_URL)
    v2 = build_archive(SCENARIO_V2_HTML, version="v2", base_url=_SCENARIO_BASE_URL)
    v3 = build_archive(SCENARIO_V3_HTML, version="v3", base_url=_SCENARIO_BASE_URL)

    receipt_v1_v2 = diff_archives(v1, v2, version_from="v1", version_to="v2")
    receipt_v2_v3 = diff_archives(v2, v3, version_from="v2", version_to="v3")

    jia_v1_a = v1.occurrences["card-jia"]["warranty"]["note-warranty-a"]
    jia_v2_a = v2.occurrences["card-jia"]["warranty"]["note-warranty-a"]
    yi_v2_b = v2.occurrences["card-yi"]["warranty"]["note-warranty-a"]
    yi_v3_b = v3.occurrences["card-yi"]["warranty"]["note-warranty-b"]

    # Incremental path: confirmed v1 plus the two editor edits.
    ledger_inc = WarrantyLedger(base_url=_SCENARIO_BASE_URL)
    ledger_inc.ingest_page("v1", SCENARIO_V1_HTML)
    ledger_inc.apply_change_set(
        "v2", ChangeSet.remove_itemref("card-jia", "note-warranty-a", version="v2")
    )
    ledger_inc.apply_change_set(
        "v3",
        ChangeSet.repoint_itemref(
            "card-yi", "note-warranty-a", "note-warranty-b", version="v3"
        ),
    )

    ledger_full = WarrantyLedger(base_url=_SCENARIO_BASE_URL)
    ledger_full.ingest_page("v1", SCENARIO_V1_HTML)
    ledger_full.ingest_page("v2", SCENARIO_V2_HTML)
    ledger_full.ingest_page("v3", SCENARIO_V3_HTML)

    rechecked_v1 = ledger_full.recheck("v1")

    yi_source_change = (
        receipt_v2_v3.source_changes[0] if receipt_v2_v3.source_changes else None
    )

    return {
        "ordinary_extraction_jia_warranty_value_counts": _ordinary_jia_value_counts(),
        "archive": {
            "v1": {
                "jia_node_count": v1.scope_node_count("card-jia", "warranty"),
                "jia_path_count": v1.scope_path_count("card-jia", "warranty"),
                "jia_a_path_count": jia_v1_a.path_count,
                "yi_node_count": v1.scope_node_count("card-yi", "warranty"),
                "yi_a_path_count": v1.occurrences["card-yi"]["warranty"][
                    "note-warranty-a"
                ].path_count,
            },
            "v2": {
                "jia_node_count": v2.scope_node_count("card-jia", "warranty"),
                "jia_path_count": v2.scope_path_count("card-jia", "warranty"),
                "jia_a_path_count": jia_v2_a.path_count,
                "yi_node_count": v2.scope_node_count("card-yi", "warranty"),
                "yi_a_path_count": yi_v2_b.path_count,
            },
            "v3": {
                "jia_node_count": v3.scope_node_count("card-jia", "warranty"),
                "jia_path_count": v3.scope_path_count("card-jia", "warranty"),
                "yi_node_count": v3.scope_node_count("card-yi", "warranty"),
                "yi_source_node": next(iter(v3.occurrences["card-yi"]["warranty"])),
                "yi_b_path_count": yi_v3_b.path_count,
            },
        },
        "receipt_v1_v2": receipt_v1_v2.to_dict(),
        "receipt_v2_v3": receipt_v2_v3.to_dict(),
        "v2_path_invalidated_edge_ids": [
            edge.edge_id
            for entry in receipt_v1_v2.path_invalidations
            for edge in entry.edges
        ],
        "v3_yi_source_change": (
            {
                "scope_id": yi_source_change.scope_id,
                "old_node_id": yi_source_change.old_node_id,
                "new_node_id": yi_source_change.new_node_id,
                "old_text": yi_source_change.old_text,
                "new_text": yi_source_change.new_text,
                "same_value": yi_source_change.detail.get("same_value"),
            }
            if yi_source_change is not None
            else None
        ),
        "parity_full_vs_incremental": (
            ledger_full.warranty_fields("v3") == ledger_inc.warranty_fields("v3")
            and ledger_full.archive("v2").field_snapshot()
            == ledger_inc.archive("v2").field_snapshot()
        ),
        "history_recheck_v1_jia_itemrefs": rechecked_v1.original_refs("card-jia"),
        "history_recheck_v1_jia_path_count": rechecked_v1.scope_path_count(
            "card-jia", "warranty"
        ),
        "full_v3_fields": ledger_full.warranty_fields("v3"),
        "incremental_v3_fields": ledger_inc.warranty_fields("v3"),
    }


def run_cycle_demo() -> Dict[str, Any]:
    cycle_archive = build_archive(
        CYCLE_SCENARIO_HTML, version="cycle", base_url=_SCENARIO_BASE_URL
    )
    missing_archive = build_archive(MISSING_SOURCE_SCENARIO_HTML, version="missing")
    cycle_edge_ids = sorted(cycle_archive.cycle_edge_ids())
    return {
        "cycle_count": len(cycle_archive.cycles),
        "cycle_edge_ids": cycle_edge_ids,
        "cycle_reports": [cycle.to_dict() for cycle in cycle_archive.cycles],
        "c1_direct_warranty_nodes": sorted(
            cycle_archive.occurrences.get("prod-c1", {}).get("warranty", {})
        ),
        "c2_direct_warranty_nodes": sorted(
            cycle_archive.occurrences.get("prod-c2", {}).get("warranty", {})
        ),
        "unresolved_refs": [ref.to_dict() for ref in missing_archive.unresolved_refs],
        "missing_card_fields": missing_archive.field_snapshot(),
        "decoy_card_fields": missing_archive.warranty_fields(),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m extruct.warranty",
        description="Microdata warranty archive views and field change orders.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scenario_parser = subparsers.add_parser(
        "scenario", help="Run the built-in 甲乙/A/B narrative"
    )
    scenario_parser.add_argument(
        "--cycle", action="store_true", help="Also run the cycle demo"
    )

    scan_parser = subparsers.add_parser(
        "scan", help="Build an archive view for one HTML file"
    )
    scan_parser.add_argument("html_file")
    scan_parser.add_argument("--base-url", default=None)
    scan_parser.add_argument("--version", default=None)

    diff_parser = subparsers.add_parser("diff", help="Compare two HTML files")
    diff_parser.add_argument("old_html_file")
    diff_parser.add_argument("new_html_file")
    diff_parser.add_argument("--base-url", default=None)
    diff_parser.add_argument("--from-version", default=None)
    diff_parser.add_argument("--to-version", default=None)

    args = parser.parse_args(argv)

    if args.command == "scenario":
        report = {"narrative": run_narrative_demo()}
        if args.cycle:
            report["cycle"] = run_cycle_demo()
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.command == "scan":
        with open(args.html_file, "r", encoding="utf-8") as handle:
            html = handle.read()
        archive = build_archive(html, version=args.version, base_url=args.base_url)
        print(archive.to_json())
        return 0

    if args.command == "diff":
        with open(args.old_html_file, "r", encoding="utf-8") as handle:
            old_html = handle.read()
        with open(args.new_html_file, "r", encoding="utf-8") as handle:
            new_html = handle.read()
        receipt = compare_pages(
            old_html,
            new_html,
            base_url=args.base_url,
            version_from=args.from_version,
            version_to=args.to_version,
        )
        print(receipt.to_json())
        return 0

    return 1  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())


# ---------------------------------------------------------------------------
# Public compatibility aliases
# ---------------------------------------------------------------------------

WarrantyArchive = ArchiveView
Archive = ArchiveView
MicrodataArchive = ArchiveView
WarrantyChangeReceipt = ChangeReceipt
FieldChangeOrder = ChangeReceipt
ChangeOrder = ChangeReceipt
WarrantyOccurrence = Occurrence
FieldOccurrence = Occurrence
EdgeRecord = Edge
GraphEdge = Edge
DescriptionNode = NodeRecord
WarrantyTracker = WarrantyLedger
WarrantyStore = WarrantyLedger
EditSet = ChangeSet
PageChanges = ChangeSet


def parse_warranty_archive(html: str | bytes | Any, **kwargs: Any) -> ArchiveView:
    return build_archive(html, **kwargs)


def archive_from_html(html: str | bytes | Any, **kwargs: Any) -> ArchiveView:
    return build_archive(html, **kwargs)


def build_warranty_archive(html: str | bytes | Any, **kwargs: Any) -> ArchiveView:
    return build_archive(html, **kwargs)


def compare_archives(
    old: ArchiveView, new: ArchiveView, **kwargs: Any
) -> ChangeReceipt:
    return diff_archives(old, new, **kwargs)


def build_change_order(
    old_html: str | bytes | Any, new_html: str | bytes | Any, **kwargs: Any
) -> ChangeReceipt:
    return compare_pages(old_html, new_html, **kwargs)


def make_change_receipt(
    old_html: str | bytes | Any, new_html: str | bytes | Any, **kwargs: Any
) -> ChangeReceipt:
    return compare_pages(old_html, new_html, **kwargs)
