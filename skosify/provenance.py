# -*- coding: utf-8 -*-
"""Source-aware, incremental SKOS hierarchy inference.

The ordinary Skosify pipeline works on one merged graph.  This module keeps
track of which institution (or other source) asserted each direct hierarchical
relationship, so inferred ``skos:broaderTransitive`` and
``skos:narrowerTransitive`` relations can be retracted only when their last
valid hierarchical support path disappears.

The model is deliberately small:

* Source relations are normalized to a canonical child -> parent edge.
* ``skos:related`` and other non-hierarchical relations never count as
  hierarchy support.
* Inferences are recomputed from the currently valid source edges; a
  withdrawal therefore only removes a derivation when no alternate path
  survives.
* Source edges that introduce an unresolvable cycle are quarantined and
  reported separately.  Older, valid branches remain published.
* Every mutation produces a change record with a sequence number and a
  timestamp, so consumers can ask when a withdrawal changed which relations.
"""

import datetime
import json
from collections import defaultdict

from rdflib import BNode, Graph, URIRef
from rdflib.namespace import SKOS

from .rdftools.namespace import SKOSEXT

# Direct predicates that already mean child -> parent (narrower -> broader).
FORWARD_BROADER = frozenset([
    SKOS.broader,
    SKOS.broadMatch,
    SKOSEXT.broaderGeneric,
    SKOSEXT.broaderPartitive,
])

# Direct predicates that mean parent -> child and must be inverted.
INVERSE_BROADER = frozenset([
    SKOS.narrower,
    SKOS.narrowMatch,
    SKOSEXT.narrowerGeneric,
    SKOSEXT.narrowerPartitive,
])

HIERARCHY_PREDICATES = FORWARD_BROADER | INVERSE_BROADER

UNSPECIFIED_SOURCE = URIRef("urn:skosify:source:unspecified")


def _as_node(value):
    """Return an rdflib node for a URI-like value."""
    if isinstance(value, (URIRef, BNode)):
        return value
    return URIRef(str(value))


def _as_source(value):
    """Normalize a source identifier to a stable URI."""
    if value is None:
        return UNSPECIFIED_SOURCE
    if isinstance(value, URIRef):
        return value
    return URIRef(str(value))


def _canonical_edge(subject, predicate, obj):
    """Return the canonical (child, parent) edge for a hierarchy statement."""
    predicate = URIRef(str(predicate))
    if predicate in FORWARD_BROADER:
        return _as_node(subject), _as_node(obj)
    if predicate in INVERSE_BROADER:
        return _as_node(obj), _as_node(subject)
    raise ValueError(
        "%s is not a hierarchical relation and cannot support a path"
        % predicate)


def _reachable(edges, start, goal):
    """Return True if goal is reachable from start via child -> parent edges."""
    if start == goal:
        return True
    seen = set([start])
    todo = [start]
    while todo:
        node = todo.pop()
        for parent in sorted(edges.get(node, ())):
            if parent == goal:
                return True
            if parent not in seen:
                seen.add(parent)
                todo.append(parent)
    return False


def _ancestors(edges, concept):
    """Return all ancestors reachable from a concept, in deterministic order."""
    seen = set([concept])
    todo = [concept]
    result = set()
    while todo:
        node = todo.pop()
        for parent in sorted(edges.get(node, ())):
            if parent not in seen:
                seen.add(parent)
                todo.append(parent)
                result.add(parent)
    return result


def _simple_paths(edges, start, goal, limit=None):
    """Enumerate simple child -> parent paths from start to goal."""
    if limit is None:
        limit = 256
    paths = []
    stack = [(start, [start])]
    while stack and len(paths) < limit:
        node, path = stack.pop()
        if node == goal:
            paths.append(path)
            continue
        for parent in sorted(edges.get(node, ()), reverse=True):
            if parent in path:
                continue
            if parent == goal or _reachable(edges, parent, goal):
                stack.append((parent, path + [parent]))
    return paths


def _derived_triples(edges, include_narrower=True, include_direct=True):
    """Return the SKOS triples implied by a set of direct edges."""
    triples = set()
    for child, parents in edges.items():
        for parent in parents:
            if include_direct:
                triples.add((child, SKOS.broader, parent))
                if include_narrower:
                    triples.add((parent, SKOS.narrower, child))
    nodes = set(edges)
    for parents in edges.values():
        nodes.update(parents)
    for concept in nodes:
        for ancestor in _ancestors(edges, concept):
            triples.add((concept, SKOS.broaderTransitive, ancestor))
            if include_narrower:
                triples.add((ancestor, SKOS.narrowerTransitive, concept))
    return triples


def _triple_dict(triple):
    """Represent an RDF triple as JSON-friendly strings."""
    subject, predicate, obj = triple
    return {
        "subject": str(subject),
        "predicate": str(predicate),
        "object": str(obj),
    }


def _triple_edge(triple):
    """Return the (child, parent) pair for a hierarchical triple, if any."""
    subject, predicate, obj = triple
    if predicate == SKOS.broaderTransitive:
        return subject, obj
    if predicate == SKOS.narrowerTransitive:
        return obj, subject
    if predicate == SKOS.broader:
        return subject, obj
    if predicate == SKOS.narrower:
        return obj, subject
    return None


def _relation_label(child, parent):
    return "%s -> %s" % (child, parent)


def localname_of_predicate(predicate):
    """Return a short, human-readable predicate name for change tables."""
    return str(predicate).rsplit('#', 1)[-1].rsplit('/', 1)[-1]


def _iso_now():
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    return now.isoformat().replace('+00:00', 'Z')


class HierarchyLedger(object):
    """Track source hierarchy relations and their inferred closure.

    Parameters:

    * ``ledger_id`` -- optional identifier for the merged catalogue.
    * ``include_narrower`` -- also derive ``skos:narrower`` and
      ``skos:narrowerTransitive``.
    * ``include_direct`` -- copy supported direct ``skos:broader`` relations
      into the enriched graph; when False only transitive closure is emitted.
    * ``conflict_policy`` -- ``"quarantine"`` isolates a newly introduced
      unresolvable cycle while keeping prior valid branches; ``"reject"``
      removes the offending assertion too; ``"keep"`` keeps it in the graph
      but still reports it as a conflict.
    """

    def __init__(self, ledger_id=None, include_narrower=True,
                 include_direct=True, conflict_policy="quarantine",
                 record_added_derivations=False):
        if conflict_policy not in ("quarantine", "reject", "keep"):
            raise ValueError("unknown conflict_policy: %s" % conflict_policy)
        self.ledger_id = _as_source(ledger_id) if ledger_id else None
        self.include_narrower = include_narrower
        self.include_direct = include_direct
        self.conflict_policy = conflict_policy
        self.record_added_derivations = record_added_derivations

        # canonical (child, parent) -> set of sources that asserted it
        self._sources = defaultdict(set)
        # (edge, source) assertions excluded from the published hierarchy
        self._quarantined = set()
        # relations that cannot support hierarchy, kept for graph output
        self._passthrough = set()
        # reverse adjacency for incremental closure extension
        self._reverse = defaultdict(set)
        # sequence bookkeeping
        self._seq = 0
        self._changes = []
        self._assertion_sequence = {}
        self._source_sequence = {}
        # last computed state
        self._published_edges = {}
        self._published = set()
        self._conflicts = []

    # ------------------------------------------------------------------
    # source assertions
    # ------------------------------------------------------------------

    def add(self, child, parent, source=None, predicate=SKOS.broader,
            recorded_at=None):
        """Add one source relation and return the resulting change records.

        The relation is given canonically as child -> parent; ``predicate`` is
        accepted for compatibility with RDF input and may be one of the
        hierarchical predicates (including inverse ones).
        """
        child, parent = _canonical_edge(child, predicate, parent)
        return self._assert_edge(child, parent, source, recorded_at)

    def _assert_edge(self, child, parent, source, recorded_at):
        source = _as_source(source)
        edge = (child, parent)
        if source in self._sources.get(edge, set()):
            return []

        before_triples = set(self._published)
        before_conflicts = self._conflict_keys()
        self._sources[edge].add(source)
        self._seq += 1
        self._assertion_sequence[edge] = self._seq
        self._source_sequence[(edge, source)] = self._seq

        fast = (not self._conflicts
                and child != parent
                and not _reachable(self._published_edges, parent, child))
        if not fast:
            before_count = len(self._changes)
            self._recompute(
                "assert", edge=edge, source=source,
                recorded_at=recorded_at)
            return self._changes[before_count:]

        if parent not in self._published_edges.get(child, set()):
            self._extend_closure(child, parent)
        changes = [self._edge_change(
            "source-asserted", "assert", edge, source,
            recorded_at or _iso_now(), reason="source relation accepted")]
        if self.record_added_derivations:
            for triple in sorted(self._published - before_triples):
                changes.append(self._change(
                    "derived", "assert", triple, source,
                    recorded_at or _iso_now(), edge=edge,
                    reason="valid support path added"))
        self._changes.extend(changes)
        return changes

    def _extend_closure(self, child, parent):
        """Add one acyclic direct edge and its newly implied closure."""
        self._published_edges.setdefault(child, set()).add(parent)
        self._reverse[parent].add(child)

        ancestors = set([parent]) | _ancestors(
            self._published_edges, parent)
        descendants = set([child]) | self._descendants(child)
        for descendant in descendants:
            for ancestor in ancestors:
                if descendant == ancestor:
                    continue
                self._published.add(
                    (descendant, SKOS.broaderTransitive, ancestor))
                if self.include_narrower:
                    self._published.add(
                        (ancestor, SKOS.narrowerTransitive, descendant))
        if self.include_direct:
            self._published.add((child, SKOS.broader, parent))
            if self.include_narrower:
                self._published.add((parent, SKOS.narrower, child))

    def _descendants(self, node):
        """Return resources that reach ``node`` via child -> parent edges."""
        seen = set([node])
        todo = [node]
        result = set()
        while todo:
            current = todo.pop()
            for child in sorted(self._reverse.get(current, ())):
                if child not in seen:
                    seen.add(child)
                    result.add(child)
                    todo.append(child)
        return result

    def _conflict_keys(self):
        return set((c["child"], c["parent"]) for c in self._conflicts)

    def withdraw(self, child, parent, source=None, predicate=SKOS.broader,
                 recorded_at=None):
        """Withdraw one source relation and return the resulting changes.

        A derivation remains in the published graph if any other source
        assertion or any alternate hierarchy path still supports it.
        """
        child, parent = _canonical_edge(child, predicate, parent)
        source = _as_source(source)
        edge = (child, parent)
        if source not in self._sources.get(edge, set()):
            return []
        self._sources[edge].discard(source)
        if not self._sources[edge]:
            del self._sources[edge]
        self._assertion_sequence.pop(edge, None)
        self._source_sequence.pop((edge, source), None)
        self._quarantined.discard((edge, source))
        self._seq += 1
        return self._recompute(
            "withdraw", edge=edge, source=source, recorded_at=recorded_at)

    def add_many(self, relations, source=None):
        """Add a sequence of (child, parent) relations from one source."""
        changes = []
        for relation in relations:
            changes.extend(self.add(relation[0], relation[1], source=source))
        return changes

    def withdraw_many(self, relations, source=None):
        """Withdraw a sequence of (child, parent) relations from one source."""
        changes = []
        for relation in relations:
            changes.extend(
                self.withdraw(relation[0], relation[1], source=source))
        return changes

    def load_graph(self, rdf, source=None):
        """Add all hierarchical relations found in an RDF graph.

        Non-hierarchical relations such as ``skos:related`` are copied to the
        passthrough set for graph output but never enter the support graph.
        """
        relations = []
        for subject, predicate, obj in sorted(rdf):
            if predicate in HIERARCHY_PREDICATES:
                relations.append((subject, predicate, obj))
            elif predicate == SKOS.related:
                self._passthrough.add((subject, predicate, obj))
        for subject, predicate, obj in relations:
            child, parent = _canonical_edge(subject, predicate, obj)
            self._assert_edge(child, parent, source, None)
        return [_canonical_edge(s, p, o) for s, p, o in relations]

    def add_related(self, subject, obj):
        """Record a non-hierarchical related relation for output only."""
        self._passthrough.add((_as_node(subject), SKOS.related, _as_node(obj)))
        self._passthrough.add((_as_node(obj), SKOS.related, _as_node(subject)))

    # ------------------------------------------------------------------
    # inspection
    # ------------------------------------------------------------------

    def source_edges(self, include_quarantined=False):
        """Return {(child, parent): set(sources)} for known source relations."""
        if include_quarantined:
            return {edge: set(srcs) for edge, srcs in self._sources.items()
                    if srcs}
        return self._effective_sources()

    def support_paths(self, child, parent):
        """Return all simple hierarchy paths currently supporting child->parent."""
        return _simple_paths(self._published_edges, child, parent)

    def supporting_sources(self, child, parent):
        """Return sources contributing to paths that support child->parent."""
        paths = self.support_paths(child, parent)
        sources = set()
        active = self._effective_sources()
        for path in paths:
            for i in range(len(path) - 1):
                sources.update(
                    active.get((path[i], path[i + 1]), ()))
        return sources

    def is_inferred(self, child, predicate, parent):
        """Return True if the triple is currently in the published closure."""
        return (child, predicate, parent) in self._published

    def has_source(self, child, parent, source):
        source = _as_source(source)
        return (source in self._sources.get((child, parent), set())
                and ((child, parent), source) not in self._quarantined)

    def sources_for(self, child, parent):
        return set(self._effective_sources().get((child, parent), ()))

    @property
    def conflicts(self):
        """Return the current conflict records."""
        return list(self._conflicts)

    def when_changed(self, child, parent, predicate=None):
        """Return the records for the last withdrawal that changed a relation."""
        child = str(child)
        parent = str(parent)
        predicate = str(predicate) if predicate is not None else None
        for change in reversed(self._changes):
            if change.get("action") != "withdraw":
                continue
            if change.get("subject") != child:
                continue
            if change.get("object") != parent:
                continue
            if predicate is not None and change.get("predicate") != predicate:
                continue
            if change.get("type") in ("retracted", "retained"):
                return change
        return None

    def edges(self):
        """Return the currently published direct edges as {child: set(parents)}."""
        return {node: set(parents)
                for node, parents in self._published_edges.items() if parents}

    def published_triples(self, include_narrower=None,
                          include_passthrough=True):
        """Return the currently published derived triples."""
        if include_narrower is None:
            include_narrower = self.include_narrower
        triples = _derived_triples(
            self._published_edges, include_narrower,
            self.include_direct)
        if include_passthrough:
            triples.update(self._passthrough)
        return triples

    def snapshot(self, include_quarantined=True):
        """Return a stable, JSON-friendly view of the merged catalogue.

        The snapshot mirrors the graph interface: ``relations`` contains the
        published hierarchy, ``conflicts`` contains quarantined source
        assertions, and ``changes`` contains the latest change records.
        It also carries enough ledger state to resume incremental updates.
        """
        triples = sorted(self.published_triples())
        return {
            "format": "skosify-hierarchy-snapshot",
            "ledger": str(self.ledger_id) if self.ledger_id else None,
            "sequence": self._seq,
            "options": {
                "include_narrower": self.include_narrower,
                "include_direct": self.include_direct,
                "conflict_policy": self.conflict_policy,
                "record_added_derivations": self.record_added_derivations,
            },
            "relations": [
                {
                    "subject": str(s),
                    "predicate": str(p),
                    "object": str(o),
                }
                for s, p, o in triples
            ],
            "assertions": [
                {
                    "child": str(child),
                    "parent": str(parent),
                    "sources": sorted(str(s) for s in srcs),
                    "active_sources": sorted(
                        str(s) for s in srcs
                        if (child, parent, s) not in self._quarantined),
                    "source_sequences": {
                        str(s): self._source_sequence.get(
                            ((child, parent), s), 0)
                        for s in sorted(srcs)
                    },
                    "status": "published",
                }
                for (child, parent), srcs in sorted(self._sources.items())
                if srcs
            ],
            "quarantined": [
                {
                    "child": str(edge[0]),
                    "parent": str(edge[1]),
                    "source": str(source),
                }
                for edge, source in sorted(self._quarantined)
            ] if include_quarantined else [],
            "related": [
                _triple_dict(triple) for triple in sorted(self._passthrough)
            ],
            "conflicts": list(self._conflicts),
            "changes": list(self._changes),
        }

    @classmethod
    def from_snapshot(cls, snapshot):
        """Restore a ledger from :meth:`snapshot` output."""
        options = snapshot.get("options", {})
        ledger = cls(
            ledger_id=snapshot.get("ledger"),
            include_narrower=options.get("include_narrower", True),
            include_direct=options.get("include_direct", True),
            conflict_policy=options.get("conflict_policy", "quarantine"),
            record_added_derivations=options.get(
                "record_added_derivations", False),
        )
        for item in snapshot.get("assertions", []):
            child = _as_node(item["child"])
            parent = _as_node(item["parent"])
            edge = (child, parent)
            active = item.get("active_sources", item.get("sources", []))
            for source in item.get("sources", []):
                source = _as_source(source)
                ledger._sources[edge].add(source)
                seq = item.get("source_sequences", {}).get(str(source), 0)
                ledger._source_sequence[(edge, source)] = int(seq)
                if str(source) not in active:
                    ledger._quarantined.add((edge, source))
            if item.get("sources"):
                ledger._assertion_sequence[edge] = max(
                    ledger._source_sequence.get(
                        (edge, _as_source(s)), 0)
                    for s in item["sources"])
        for item in snapshot.get("quarantined", []):
            edge = (_as_node(item["child"]), _as_node(item["parent"]))
            source = _as_source(item["source"])
            if source not in ledger._sources.get(edge, set()):
                continue
            ledger._quarantined.add((edge, source))
        for item in snapshot.get("related", []):
            ledger._passthrough.add(
                (_as_node(item["subject"]),
                 URIRef(item["predicate"]),
                 _as_node(item["object"])))
        ledger._changes = list(snapshot.get("changes", []))
        ledger._seq = int(snapshot.get("sequence", 0))
        ledger._refresh()
        return ledger

    def _refresh(self):
        """Recompute published state without recording a mutation."""
        sources = self._edges()
        published_edges, conflicts = self._quarantine_cycles(sources)
        self._published_edges = published_edges
        self._published = _derived_triples(
            published_edges, self.include_narrower, self.include_direct)
        self._conflicts = conflicts
        self._reverse = defaultdict(set)
        for child, parents in self._published_edges.items():
            for parent in parents:
                self._reverse[parent].add(child)

    def graph(self, base=None):
        """Return a new graph containing published triples.

        Existing type and label statements from ``base`` are copied so the
        result can be consumed by the ordinary Skosify graph interface.
        """
        result = Graph()
        if base is not None:
            for triple in base:
                result.add(triple)
        for triple in self.published_triples():
            result.add(triple)
        return result

    def save(self, destination):
        """Write a JSON snapshot of the ledger state."""
        with open(destination, "w", encoding="utf-8") as fp:
            json.dump(self.snapshot(), fp, indent=2, sort_keys=True)
            fp.write("\n")
        return destination

    def save_changes(self, destination):
        """Write the change table as a JSON array."""
        with open(destination, "w", encoding="utf-8") as fp:
            json.dump(self._changes, fp, indent=2, sort_keys=True)
            fp.write("\n")
        return destination

    # ------------------------------------------------------------------
    # change table
    # ------------------------------------------------------------------

    @property
    def changes(self):
        return list(self._changes)

    def changes_between(self, after=0, before=None, predicate=None,
                        subject=None):
        """Return change records in the half-open sequence interval."""
        predicate = str(predicate) if predicate is not None else None
        subject = str(subject) if subject is not None else None
        result = []
        for change in self._changes:
            seq = change.get("sequence", 0)
            if seq <= after:
                continue
            if before is not None and seq >= before:
                continue
            if predicate is not None and change.get("predicate") != predicate:
                continue
            if subject is not None and change.get("subject") != subject:
                continue
            result.append(change)
        return result

    def changes_since(self, sequence):
        return self.changes_between(after=sequence)

    def changes_for(self, child, parent=None):
        """Return change records for a relation or source edge."""
        child = str(child)
        parent = str(parent) if parent is not None else None
        result = []
        for change in self._changes:
            matches = change.get("subject") == child
            if not matches:
                matches = change.get("child") == child and not change.get(
                    "subject")
            if not matches:
                continue
            if parent is not None and change.get("object", change.get(
                    "parent")) != parent:
                continue
            result.append(change)
        return result

    def changes_at(self, recorded_at):
        if isinstance(recorded_at, datetime.datetime):
            recorded_at = recorded_at.replace(
                microsecond=0).isoformat() + "Z"
        return [c for c in self._changes
                if c.get("recorded_at") == recorded_at]

    def last_sequence(self):
        return self._seq

    # ------------------------------------------------------------------
    # recomputation
    # ------------------------------------------------------------------

    def _edges(self):
        """Return {(child, parent): set(sources)} for current source edges."""
        return {edge: set(srcs) for edge, srcs in self._sources.items()
                if srcs}

    def _adjacency(self, edge_sources):
        """Convert {(child, parent): sources} to {child: set(parents)}."""
        adjacency = {}
        for child, parent in sorted(edge_sources):
            adjacency.setdefault(child, set()).add(parent)
        return adjacency

    def _quarantine_cycles(self, edge_sources):
        """Remove source assertions involved in cycles from the hierarchy.

        Returns ``(clean_adjacency, conflicts)``.  Only the newest source
        assertion on a cycle edge is quarantined; if that edge has an older
        source, the edge itself stays published.  This keeps existing valid
        branches intact and isolates the change that introduced the cycle.
        """
        self._quarantined = set()
        active = {edge: set(sources) for edge, sources in edge_sources.items()}
        conflict_index = {}

        # A source assertion may itself be impossible for another reason,
        # such as an explicit self-loop.
        for edge in sorted(edge_sources):
            if edge[0] == edge[1]:
                for source in sorted(active.get(edge, ())):
                    self._quarantined.add((edge, source))
                conflict_index[edge] = self._conflict(
                    edge, active.get(edge, ()), "self-loop")
        active = self._effective_sources_from(active)

        dirty = True
        while dirty:
            dirty = False
            work = self._adjacency(active)
            cycle_edges = self._cycle_edges(work)
            if not cycle_edges:
                break
            candidates = []
            for edge in sorted(cycle_edges):
                active_sources = set(active.get(edge, ()))
                if active_sources:
                    candidates.append(edge)
            if not candidates:
                break
            edge = self._pick_victim(candidates)
            if self.conflict_policy == "reject":
                sources = set(active.get(edge, ()))
                for source in sorted(sources):
                    self._sources[edge].discard(source)
                    if not self._sources[edge]:
                        del self._sources[edge]
                active.pop(edge, None)
                conflict_index[edge] = self._conflict(
                    edge, sources, "cycle-rejected")
                break
            elif self.conflict_policy == "keep":
                conflict_index[edge] = self._conflict(
                    edge, active.get(edge, ()), "cycle-kept",
                    action="kept")
                break
            else:
                source = self._latest_active_source(
                    edge, active.get(edge, ()))
                if source is None:
                    break
                self._quarantined.add((edge, source))
                existing = conflict_index.get(edge)
                if existing is None:
                    conflict_index[edge] = self._conflict(
                        edge, [source], "cycle")
                else:
                    existing["sources"] = sorted(
                        set(existing["sources"]) | {str(source)})
                dirty = True
            active = self._effective_sources_from(active)

        conflicts = [conflict_index[edge] for edge in sorted(conflict_index)]
        return self._adjacency(active), conflicts

    def _effective_sources_from(self, edge_sources):
        result = {}
        for edge, sources in edge_sources.items():
            active = set(s for s in sources
                         if (edge, s) not in self._quarantined)
            if active:
                result[edge] = active
        return result

    def _conflict(self, edge, sources, reason, action="quarantined"):
        return {
            "child": str(edge[0]),
            "parent": str(edge[1]),
            "sources": sorted(str(s) for s in sources),
            "reason": reason,
            "action": action,
        }

    def _cycle_edges(self, edges):
        """Return the set of directed edges that lie on some cycle.

        Uses an iterative Tarjan strongly-connected-components traversal so
        deep vocabularies do not exhaust the Python call stack.
        """
        nodes = set(edges)
        for parents in edges.values():
            nodes.update(parents)

        index = [0]
        indices = {}
        lowlink = {}
        stack = []
        onstack = {}
        found = set()

        for root in sorted(nodes):
            if root in indices:
                continue
            work = [(root, iter(sorted(edges.get(root, ()))))]
            indices[root] = index[0]
            lowlink[root] = index[0]
            index[0] += 1
            stack.append(root)
            onstack[root] = True

            while work:
                node, successors = work[-1]
                advanced = False
                for parent in successors:
                    if parent not in indices:
                        indices[parent] = index[0]
                        lowlink[parent] = index[0]
                        index[0] += 1
                        stack.append(parent)
                        onstack[parent] = True
                        work.append(
                            (parent, iter(sorted(edges.get(parent, ())))))
                        advanced = True
                        break
                    elif onstack.get(parent):
                        lowlink[node] = min(lowlink[node], indices[parent])
                if advanced:
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == indices[node]:
                    component = []
                    while True:
                        member = stack.pop()
                        onstack[member] = False
                        component.append(member)
                        if member == node:
                            break
                    if len(component) > 1:
                        members = set(component)
                        for child in members:
                            for parent in sorted(edges.get(child, ())):
                                if parent in members:
                                    found.add((child, parent))
        return found

    def _pick_victim(self, cycle_edges):
        """Choose which cycle edge to quarantine, preferring newest additions."""
        def key(edge):
            history = self._sources.get(edge, set())
            return (self._assertion_sequence.get(edge, 0),
                    tuple(sorted(str(s) for s in history)))
        return sorted(cycle_edges, key=key, reverse=True)[0]
    def _latest_active_source(self, edge, active_sources):
        latest = None
        latest_seq = -1
        for source in active_sources:
            seq = self._source_sequence.get((edge, source), -1)
            if seq > latest_seq or (
                    seq == latest_seq and latest is not None
                    and str(source) < str(latest)):
                latest = source
                latest_seq = seq
        return latest

    def _effective_sources(self):
        """Return source edges excluding quarantined (edge, source) pairs."""
        result = {}
        for edge, sources in self._sources.items():
            active = set(s for s in sources
                         if (edge, s) not in self._quarantined)
            if active:
                result[edge] = active
        return result

    def _recompute(self, action, edge, source, recorded_at):
        before_triples = set(self._published)
        before_edges = {node: set(parents)
                        for node, parents in self._published_edges.items()}
        before_conflicts = {c["child"] + "|" + c["parent"]: c
                            for c in self._conflicts}

        sources = self._edges()
        published_edges, conflicts = self._quarantine_cycles(sources)
        published = _derived_triples(
            published_edges, self.include_narrower, self.include_direct)

        self._published_edges = published_edges
        self._published = published
        self._reverse = defaultdict(set)
        for child, parents in published_edges.items():
            for parent in parents:
                self._reverse[parent].add(child)

        changes = []
        timestamp = recorded_at or _iso_now()
        changes.append(self._edge_change(
            "source-withdrawn" if action == "withdraw" else
            "source-asserted", action, edge, source, timestamp,
            reason=("source relation withdrawn" if action == "withdraw"
                    else "source relation accepted")))
        if action == "withdraw":
            changes.extend(self._retained_changes(
                before_edges, before_triples, published, edge, source,
                timestamp))
        if action != "withdraw" or self.record_added_derivations:
            for triple in sorted(published - before_triples):
                changes.append(self._change(
                    "derived", action, triple, source, timestamp,
                    edge=edge, reason="alternate or new valid support path"))
        for triple in sorted(before_triples - published):
            changes.append(self._change(
                "retracted", action, triple, source, timestamp,
                edge=edge, reason="no valid hierarchy path remains"))
        for key, conflict in sorted(
                {c["child"] + "|" + c["parent"]: c
                 for c in conflicts}.items()):
            if key not in before_conflicts:
                changes.append(self._change(
                    "conflict", action, None, source, timestamp,
                    edge=edge, reason=conflict["reason"],
                    conflict=conflict))
        for key, conflict in sorted(before_conflicts.items()):
            if key not in {c["child"] + "|" + c["parent"] for c in conflicts}:
                changes.append(self._change(
                    "conflict-cleared", action, None, source, timestamp,
                    edge=edge, reason="cycle no longer present",
                    conflict=conflict))
        self._changes.extend(changes)
        self._conflicts = conflicts
        return changes

    def _retained_changes(self, before_edges, before_triples, published,
                          withdrawn_edge, source, recorded_at):
        """Record inferred relations that stay because another path remains."""
        changes = []
        kept = before_triples & published
        for triple in sorted(kept):
            pair = _triple_edge(triple)
            if pair is None or pair == withdrawn_edge:
                continue
            old_paths = _simple_paths(before_edges, pair[0], pair[1])
            if not any(tuple(path[i:i + 2]) == withdrawn_edge
                       for path in old_paths
                       for i in range(len(path) - 1)):
                continue
            new_paths = _simple_paths(
                self._published_edges, pair[0], pair[1])
            if not new_paths:
                continue
            change = self._change(
                "retained", "withdraw", triple, source, recorded_at,
                edge=withdrawn_edge,
                reason="alternate hierarchy path remains")
            change["support_paths"] = [
                [str(node) for node in path] for path in new_paths]
            changes.append(change)
        return changes

    def _edge_change(self, type_, action, edge, source, recorded_at, reason):
        return self._change(
            type_, action, None, source, recorded_at, edge=edge,
            reason=reason)

    def _change(self, type_, action, triple, source, recorded_at, edge,
                reason, conflict=None):
        change = {
            "sequence": self._seq,
            "ledger": str(self.ledger_id) if self.ledger_id else None,
            "recorded_at": recorded_at,
            "type": type_,
            "action": action,
            "source": str(source),
            "edge": _relation_label(edge[0], edge[1]),
            "reason": reason,
        }
        relation_edge = _triple_edge(triple) if triple is not None else None
        if relation_edge is not None:
            change["child"] = str(relation_edge[0])
            change["parent"] = str(relation_edge[1])
        else:
            change["child"] = str(edge[0])
            change["parent"] = str(edge[1])
        if triple is not None:
            change.update(_triple_dict(triple))
            change["relation"] = "%s %s %s" % (
                change["subject"],
                localname_of_predicate(change["predicate"]),
                change["object"])
        if conflict is not None:
            change["conflict"] = conflict
        return change


def load_source(source, filename, infmt=None):
    """Read one institution's RDF file into a fresh ledger."""
    from .rdftools import read_rdf
    ledger = HierarchyLedger(source)
    ledger.load_graph(read_rdf([filename], infmt), source=source)
    return ledger


def load_snapshot(filename):
    """Load a ledger from a JSON snapshot written by :meth:`save`."""
    with open(filename, "r", encoding="utf-8") as fp:
        snapshot = json.load(fp)
    return HierarchyLedger.from_snapshot(snapshot)


def merge_ledgers(ledgers, ledger_id=None):
    """Merge several per-source ledgers into one catalogue ledger."""
    merged = HierarchyLedger(ledger_id)
    for ledger in ledgers:
        explicit_source = ledger.ledger_id
        for (child, parent), sources in sorted(
                ledger.source_edges(include_quarantined=True).items()):
            if explicit_source is not None:
                merged.add(child, parent, source=explicit_source)
            else:
                for src in sorted(sources):
                    merged.add(child, parent, source=src)
        for triple in sorted(ledger._passthrough):
            merged._passthrough.add(triple)
    return merged

