# -*- coding: utf-8 -*-
"""Reconcile community releases published in two consecutive periods.

The module keeps the raw result produced by :mod:`community.community_louvain`
separate from the reconciliation work built on top of it.  It answers four
questions for a pair of releases:

* which communities really continued, split or merged, regardless of the
  arbitrary numeric labels assigned by Louvain;
* which old labels may be carried over to which new communities according to
  signed anchors, while a label is retained by at most one branch and a new
  community adopts at most one old label;
* how many *confirmed* members actually keep their previous community identity;
* which nodes or communities still lack evidence, keeping "edges were not
  sampled" strictly apart from "confirmed isolated".

The entry point is :class:`CommunityLineage`.
"""
from __future__ import annotations

import copy
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import (
    Any, Dict, FrozenSet, Iterable, Mapping, Optional, Set, Tuple,
)

import networkx as nx

from .community_louvain import (
    generate_dendrogram,
    modularity,
    partition_at_level,
)

__all__ = [
    "OBSERVED",
    "UNOBSERVED",
    "ISOLATED",
    "Anchor",
    "Period",
    "Relation",
    "Plan",
    "Conflict",
    "EdgeCorrection",
    "CommunityLineage",
]

# Evidence states for a node.  ``UNOBSERVED`` means the edges of the node were
# not sampled at all; it must never be treated as a confirmed isolated node.
OBSERVED = "observed"
UNOBSERVED = "unobserved"
ISOLATED = "isolated"

_EVIDENCE_STATES = (OBSERVED, UNOBSERVED, ISOLATED)


def _as_collection(value):
    """Return ``value`` as a list, treating strings and scalars as scalars."""
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        return [value]
    return list(value)


def _edge_key(node_a, node_b):
    """Order independent key for an undirected edge or a self loop."""
    if node_a == node_b:
        return frozenset((node_a,))
    return frozenset((node_a, node_b))


class Anchor(object):
    """A signed anchor permitting an old label to be retained by a community.

    Parameters
    ----------
    old_labels : hashable or iterable of hashables
        Old community labels that the signer allows to be carried over to
        ``new_community``.  A compliant plan may pick at most one of them.
    new_community : hashable
        The new community that receives the retained label.
    members : iterable of nodes
        Confirmed members of ``new_community`` covered by this anchor.
    signed_by : str, optional
        Identity of the signer.
    signature : str, optional
        Opaque signature value kept for auditing.
    verified : bool, optional
        Only verified anchors may be used to build an adoption plan.
    note : str, optional
        Free-form note kept with the anchor.
    """

    def __init__(self, old_labels, new_community, members, signed_by=None,
                 signature=None, verified=True, note=None):
        self.old_labels = tuple(_as_collection(old_labels))
        if not self.old_labels:
            raise ValueError("An anchor must allow at least one old label")
        self.new_community = new_community
        self.members = frozenset(_as_collection(members))
        self.signed_by = signed_by
        self.signature = signature
        self.verified = bool(verified)
        self.note = note

    def __repr__(self):
        return ("Anchor(old_labels=%r, new_community=%r, members=%d, "
                "verified=%r)" % (self.old_labels, self.new_community,
                                  len(self.members), self.verified))

    def to_dict(self):
        return {
            "old_labels": list(self.old_labels),
            "new_community": self.new_community,
            "members": sorted(self.members, key=repr),
            "signed_by": self.signed_by,
            "signature": self.signature,
            "verified": self.verified,
            "note": self.note,
        }


class Period(object):
    """A single community release plus its evidence and original weights.

    Parameters
    ----------
    partition : dict
        Raw mapping ``node -> community label`` as produced by Louvain.
    name : str, optional
        Human readable name of the period.
    evidence : dict, optional
        Mapping ``node -> evidence state``.  Accepted states are
        :data:`OBSERVED` (default), :data:`UNOBSERVED` and :data:`ISOLATED`.
    edges : dict or iterable, optional
        Original undirected edge weights.  Accepts a mapping keyed by an
        unordered pair, an iterable of ``(u, v, weight)`` triples, or a
        NetworkX graph through :meth:`from_graph`.
    native_score : float, optional
        Modularity stored with the raw release.  When omitted it is derived
        from the supplied edges.
    dendrogram : list of dict, optional
        Raw Louvain dendrogram kept for independent inspection.
    """

    def __init__(self, partition, name="period", evidence=None, edges=None,
                 native_score=None, dendrogram=None):
        self.name = name
        self._partition = dict(partition)
        if not self._partition:
            raise ValueError("A period needs a non-empty partition")
        self._evidence = {}
        for node, state in dict(evidence or {}).items():
            if state not in _EVIDENCE_STATES:
                raise ValueError("Unknown evidence state %r for node %r"
                                 % (state, node))
            if node not in self._partition:
                raise ValueError("Evidence references node %r outside the "
                                 "partition" % (node,))
            if state != OBSERVED:
                self._evidence[node] = state
        self._dendrogram = copy.deepcopy(dendrogram)
        self._communities = defaultdict(set)
        for node, label in self._partition.items():
            self._communities[label].add(node)
        self._communities = dict(self._communities)

        self._edges = {}
        if edges is not None:
            self._load_edges(edges)
        self._rebuild_aggregates()
        self._native_score = (self.score() if native_score is None
                              else float(native_score))
        # The native score is immutable evidence of the training run; the
        # current score is recomputed after corrections.
        self._corrected = False

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------
    def _load_edges(self, edges):
        if isinstance(edges, Mapping):
            for key, weight in edges.items():
                if isinstance(key, (set, frozenset)):
                    nodes = tuple(key)
                elif isinstance(key, (tuple, list)):
                    nodes = tuple(key)
                else:
                    nodes = (key,)
                if len(nodes) == 1:
                    node_a = node_b = nodes[0]
                elif len(nodes) == 2:
                    node_a, node_b = nodes
                else:
                    raise ValueError("Bad edge key %r" % (key,))
                self._edges[_edge_key(node_a, node_b)] = float(weight)
        else:
            for u, v, weight in edges:
                self._edges[_edge_key(u, v)] = float(weight)

    def _rebuild_aggregates(self):
        self._degree = defaultdict(float)
        self._internal = defaultdict(float)
        for key, weight in self._edges.items():
            nodes = list(key)
            if len(nodes) == 1:
                node_a = node_b = nodes[0]
            else:
                node_a, node_b = nodes
            if node_a not in self._partition or node_b not in self._partition:
                raise ValueError("Edge %r references a node outside the "
                                 "partition" % (key,))
            com_a = self._partition[node_a]
            com_b = self._partition[node_b]
            if node_a == node_b:
                self._degree[com_a] += 2. * weight
            else:
                self._degree[com_a] += weight
                self._degree[com_b] += weight
            if com_a == com_b:
                self._internal[com_a] += weight
        self._degree = dict(self._degree)
        self._internal = dict(self._internal)
        self._total_weight = sum(self._edges.values())
        self._sum_internal = sum(self._internal.values())
        self._sum_degree_squared = sum(d * d for d in self._degree.values())

    @classmethod
    def from_graph(cls, graph, name="period", weight="weight", resolution=1.,
                   random_state=None, evidence=None, partition=None):
        """Train a period on ``graph`` and keep the raw Louvain result."""
        if partition is None:
            dendrogram = generate_dendrogram(graph, weight=weight,
                                             resolution=resolution,
                                             random_state=random_state)
            partition = partition_at_level(dendrogram, len(dendrogram) - 1)
        else:
            dendrogram = None
        edges = []
        for node_a, node_b, data in graph.edges(data=True):
            edges.append((node_a, node_b, data.get(weight, 1)))
        if graph.number_of_edges() == 0:
            score = 0.
        else:
            score = modularity(partition, graph, weight=weight)
        return cls(partition, name=name, evidence=evidence, edges=edges,
                   native_score=score, dendrogram=dendrogram)

    # ------------------------------------------------------------------
    # Basic accessors
    # ------------------------------------------------------------------
    @property
    def communities(self):
        """Mapping ``label -> frozenset of members``."""
        return {label: frozenset(members)
                for label, members in self._communities.items()}

    @property
    def partition(self):
        """A copy of the raw node to label mapping."""
        return dict(self._partition)

    @property
    def native_score(self):
        return self._native_score

    @property
    def current_score(self):
        """Score implied by the current (possibly corrected) weights."""
        return self.score()

    def label_of(self, node):
        return self._partition[node]

    def members_of(self, label):
        return frozenset(self._communities[label])

    def labels_for_nodes(self, nodes):
        return {self._partition[node] for node in nodes
                if node in self._partition}

    def evidence_of(self, node):
        return self._evidence.get(node, OBSERVED)

    def is_confirmed(self, node):
        """A node is confirmed unless its edges were not sampled."""
        return self.evidence_of(node) != UNOBSERVED

    @property
    def unobserved_nodes(self):
        return frozenset(node for node, state in self._evidence.items()
                         if state == UNOBSERVED)

    @property
    def confirmed_isolated_nodes(self):
        return frozenset(node for node, state in self._evidence.items()
                         if state == ISOLATED)

    def weights(self):
        """Return a copy of the original undirected edge weights."""
        return dict(self._edges)

    def raw_results(self):
        """Return an independent copy of the raw training result."""
        return {
            "name": self.name,
            "partition": dict(self._partition),
            "dendrogram": copy.deepcopy(self._dendrogram),
            "native_score": self._native_score,
        }

    def score(self, resolution=1.):
        """Modularity of the current release, using cached aggregates."""
        total = self._total_weight
        if total <= 0:
            return 0.
        return (resolution * self._sum_internal / total
                - self._sum_degree_squared / (4. * total * total))

    def community_scores(self, resolution=1., labels=None):
        """Per community contribution to the modularity.

        ``labels`` restricts the computation to the given communities, so an
        incremental correction never touches unrelated ones.
        """
        total = self._total_weight
        if labels is None:
            labels = self._communities.keys()
        result = {}
        for label in labels:
            if total <= 0:
                result[label] = 0.
                continue
            in_degree = self._internal.get(label, 0.)
            degree = self._degree.get(label, 0.)
            result[label] = (resolution * in_degree / total
                             - (degree / (2. * total)) ** 2)
        return result

    def community_stats(self):
        """Per community internal weight and degree, without global scaling."""
        return {label: {"internal": self._internal.get(label, 0.),
                        "degree": self._degree.get(label, 0.)}
                for label in self._communities}

    # ------------------------------------------------------------------
    # Auditable recheck
    # ------------------------------------------------------------------
    def recheck(self, graph=None, weight="weight", include_weights=False,
                resolution=1.):
        """Reopen the release for verification.

        Returns membership, internal weights, degrees, the stored raw
        partition and the native score.  When a graph is supplied the score
        is recomputed independently with
        :func:`community.community_louvain.modularity`.
        """
        report = {
            "name": self.name,
            "native_score": self._native_score,
            "aggregate_score": self.score(resolution=resolution),
            "raw_partition": dict(self._partition),
            "communities": {},
        }
        for label, members in self._communities.items():
            report["communities"][label] = {
                "members": sorted(members, key=repr),
                "internal_weight": self._internal.get(label, 0.),
                "degree": self._degree.get(label, 0.),
            }
        if include_weights:
            report["edges"] = [
                {"nodes": sorted(key, key=repr), "weight": value}
                for key, value in self._edges.items()
            ]
        if graph is not None:
            recomputed = modularity(self._partition, graph, weight=weight)
            report["recomputed_score"] = recomputed
            report["score_matches"] = abs(
                recomputed - report["aggregate_score"]) < 1e-9
            report["native_matches"] = (not self._corrected
                                        and abs(recomputed
                                                - self._native_score) < 1e-9)
        return report

    # ------------------------------------------------------------------
    # Incremental edge correction
    # ------------------------------------------------------------------
    def set_edge_weight(self, node_a, node_b, weight):
        """Correct one edge and update only the affected aggregates.

        Returns a dictionary describing the affected communities.  The global
        score is refreshed from incrementally maintained sums, so unrelated
        communities are never visited.
        """
        if node_a not in self._partition or node_b not in self._partition:
            raise KeyError("Both edge endpoints must belong to the period")
        key = _edge_key(node_a, node_b)
        old_weight = self._edges.get(key, 0.)
        new_weight = float(weight)
        delta = new_weight - old_weight
        if delta == 0.:
            return {"affected": set(), "delta": 0., "old_weight": old_weight,
                    "new_weight": new_weight}
        self._edges[key] = new_weight
        com_a = self._partition[node_a]
        com_b = self._partition[node_b]
        affected = {com_a, com_b}

        degree_delta = defaultdict(float)
        internal_delta = defaultdict(float)
        if node_a == node_b:
            degree_delta[com_a] += 2. * delta
            internal_delta[com_a] += delta
        else:
            degree_delta[com_a] += delta
            degree_delta[com_b] += delta
            if com_a == com_b:
                internal_delta[com_a] += delta

        for label in affected:
            if label in internal_delta:
                old_internal = self._internal.get(label, 0.)
                self._internal[label] = old_internal + internal_delta[label]
                self._sum_internal += internal_delta[label]
            if label in degree_delta:
                old_degree = self._degree.get(label, 0.)
                new_degree = old_degree + degree_delta[label]
                self._degree[label] = new_degree
                self._sum_degree_squared += new_degree * new_degree \
                    - old_degree * old_degree
        self._total_weight += delta
        self._corrected = True
        return {"affected": affected, "delta": delta,
                "old_weight": old_weight, "new_weight": new_weight}


@dataclass(frozen=True)
class Relation:
    """A material membership overlap between one old and one new community."""
    old: Any
    new: Any
    shared: int
    share_of_old: float
    share_of_new: float
    unobserved_shared: int = 0

    @property
    def evidence_complete(self):
        return self.unobserved_shared == 0

    def to_dict(self):
        return {
            "old": self.old,
            "new": self.new,
            "shared": self.shared,
            "share_of_old": round(self.share_of_old, 6),
            "share_of_new": round(self.share_of_new, 6),
            "unobserved_shared": self.unobserved_shared,
            "evidence_complete": self.evidence_complete,
        }


@dataclass(frozen=True)
class Plan:
    """A complete one-to-one adoption plan.

    ``mappings`` maps each old label to the new community that retains it and
    ``retained`` holds the confirmed member sets behind every mapping.
    """
    mappings: Tuple[Tuple[Any, Any], ...]
    retained: Tuple[Tuple[Any, Any, FrozenSet[Any]], ...]

    @property
    def total_retained(self):
        return sum(len(nodes) for _, _, nodes in self.retained)

    @property
    def mapping_dict(self):
        return dict(self.mappings)

    def retained_members(self, old, new):
        for old_label, new_label, nodes in self.retained:
            if old_label == old and new_label == new:
                return nodes
        return frozenset()

    def to_dict(self):
        return {
            "mappings": [
                {"old": old, "new": new, "retained": len(nodes),
                 "members": sorted(nodes, key=repr)}
                for old, new, nodes in self.retained
            ],
            "total_retained": self.total_retained,
        }


@dataclass
class Conflict:
    """A temporary conflict vote affecting only the listed groups."""
    id: int
    entities: FrozenSet[Tuple[str, Any]]
    note: Optional[str] = None
    reopened: Set[Tuple[str, Any]] = field(default_factory=set)

    def to_dict(self):
        return {
            "id": self.id,
            "entities": [
                {"kind": kind, "value": value}
                for kind, value in sorted(self.entities,
                                          key=lambda item: repr(item))],
            "note": self.note,
            "reopened": [
                {"kind": kind, "value": value}
                for kind, value in sorted(self.reopened,
                                          key=lambda item: repr(item))],
        }


@dataclass(frozen=True)
class EdgeCorrection:
    """Result of an incremental edge correction."""
    period: str
    node_a: Any
    node_b: Any
    old_weight: float
    new_weight: float
    affected_previous: FrozenSet[Any]
    affected_current: FrozenSet[Any]
    anchors: FrozenSet[int]
    access: FrozenSet[Tuple[str, str, Any]]
    affected_previous_scores: Dict[Any, float]
    affected_current_scores: Dict[Any, float]
    previous_score: float
    current_score: float

    def to_dict(self):
        return {
            "period": self.period,
            "edge": [self.node_a, self.node_b],
            "old_weight": self.old_weight,
            "new_weight": self.new_weight,
            "affected_previous": sorted(self.affected_previous, key=repr),
            "affected_current": sorted(self.affected_current, key=repr),
            "anchors": sorted(self.anchors),
            "access": [{"period": period, "kind": kind, "entity": entity}
                       for period, kind, entity in sorted(self.access,
                                                          key=repr)],
            "affected_previous_scores": {
                label: score for label, score in
                sorted(self.affected_previous_scores.items(),
                       key=lambda item: repr(item[0]))},
            "affected_current_scores": {
                label: score for label, score in
                sorted(self.affected_current_scores.items(),
                       key=lambda item: repr(item[0]))},
            "previous_score": self.previous_score,
            "current_score": self.current_score,
        }


class CommunityLineage(object):
    """Reconcile two consecutive community releases.

    Parameters
    ----------
    previous, current : Period
        The two releases to compare.
    anchors : iterable of Anchor, optional
        Signed anchors that authorise label carry-overs.
    adopted : mapping, optional
        The plan actually adopted by the operator.  It must be compliant and
        optimal; it is reported as the adopted plan even when other optimal
        plans exist.
    share_min : float, optional
        Minimum relative overlap for a pair to count as a material relation.
    """

    def __init__(self, previous, current, anchors=None, adopted=None,
                 share_min=0.25):
        if not isinstance(previous, Period) or not isinstance(current, Period):
            raise TypeError("previous and current must be Period instances")
        self.previous = previous
        self.current = current
        self.share_min = float(share_min)
        self.anchors = list(anchors or [])
        self._adopted_input = dict(adopted) if adopted is not None else None
        self._conflicts = []
        self._conflict_counter = 0
        self._access_log = []
        self._last_access = frozenset()
        self._anchors_by_old = defaultdict(list)
        self._anchors_by_new = defaultdict(list)
        self._validate_anchors()
        self._relation_records = None

    # ------------------------------------------------------------------
    # Anchor and candidate construction
    # ------------------------------------------------------------------
    def _validate_anchors(self):
        for index, anchor in enumerate(self.anchors):
            if not isinstance(anchor, Anchor):
                raise TypeError("anchors[%d] is not an Anchor" % index)
            for old_label in anchor.old_labels:
                if old_label not in self.previous.communities:
                    raise ValueError("Anchor %d references unknown old "
                                     "community %r" % (index, old_label))
                self._anchors_by_old[old_label].append(index)
            if anchor.new_community not in self.current.communities:
                raise ValueError("Anchor %d references unknown new community "
                                 "%r" % (index, anchor.new_community))
            self._anchors_by_new[anchor.new_community].append(index)
            unknown = anchor.members - set(self.current._partition)
            if unknown:
                raise ValueError("Anchor %d lists nodes outside the current "
                                 "period: %r" % (index, sorted(unknown,
                                                               key=repr)))
            outside = anchor.members - set(
                self.current.communities[anchor.new_community])
            if outside:
                raise ValueError("Anchor %d lists nodes outside its new "
                                 "community: %r" % (index, sorted(outside,
                                                                  key=repr)))

    def _candidate_retained(self):
        """Return ``(old, new) -> confirmed set`` for verified anchors."""
        retained = defaultdict(set)
        source = defaultdict(set)
        for index, anchor in enumerate(self.anchors):
            if not anchor.verified:
                continue
            new_members = self.current.communities[anchor.new_community]
            for old_label in anchor.old_labels:
                old_members = self.previous.communities[old_label]
                valid = anchor.members & old_members & new_members
                for node in valid:
                    if (self.previous.is_confirmed(node)
                            and self.current.is_confirmed(node)):
                        retained[(old_label,
                                  anchor.new_community)].add(node)
                        source[(old_label,
                                anchor.new_community)].add(index)
        return dict(retained), dict(source)

    # ------------------------------------------------------------------
    # Relation classification
    # ------------------------------------------------------------------
    def _build_relations(self):
        counts = defaultdict(int)
        unobserved_counts = defaultdict(int)
        for node, old_label in self.previous._partition.items():
            if node not in self.current._partition:
                continue
            new_label = self.current._partition[node]
            counts[(old_label, new_label)] += 1
            if not (self.previous.is_confirmed(node)
                    and self.current.is_confirmed(node)):
                unobserved_counts[(old_label, new_label)] += 1
        records = []
        for (old_label, new_label), shared in counts.items():
            old_size = len(self.previous.communities[old_label])
            new_size = len(self.current.communities[new_label])
            local_min = min(old_size, new_size)
            threshold = max(1, int(math.ceil(self.share_min * local_min)))
            if shared < threshold:
                continue
            records.append(Relation(
                old=old_label,
                new=new_label,
                shared=shared,
                share_of_old=float(shared) / float(old_size),
                share_of_new=float(shared) / float(new_size),
                unobserved_shared=unobserved_counts.get((old_label,
                                                         new_label), 0),
            ))
        return records

    @property
    def relations(self):
        if self._relation_records is None:
            self._relation_records = self._build_relations()
        return list(self._relation_records)

    def _material_map(self):
        by_old = defaultdict(list)
        by_new = defaultdict(list)
        for relation in self.relations:
            by_old[relation.old].append(relation)
            by_new[relation.new].append(relation)
        return by_old, by_new

    def continuations(self):
        by_old, by_new = self._material_map()
        result = []
        for old_label, records in by_old.items():
            if len(records) != 1:
                continue
            relation = records[0]
            if len(by_new[relation.new]) == 1:
                result.append(relation)
        return result

    def splits(self):
        by_old, by_new = self._material_map()
        result = []
        for old_label, records in by_old.items():
            if len(records) > 1:
                result.append({
                    "old": old_label,
                    "branches": sorted((r.new for r in records), key=repr),
                    "relations": [r.to_dict() for r in records],
                })
        return result

    def merges(self):
        by_old, by_new = self._material_map()
        result = []
        for new_label, records in by_new.items():
            if len(records) > 1:
                result.append({
                    "new": new_label,
                    "parents": sorted((r.old for r in records), key=repr),
                    "relations": [r.to_dict() for r in records],
                })
        return result

    def new_communities(self):
        by_old, by_new = self._material_map()
        return sorted((label for label in self.current.communities
                       if label not in by_new), key=repr)

    def dissolved_communities(self):
        by_old, by_new = self._material_map()
        return sorted((label for label in self.previous.communities
                       if label not in by_old), key=repr)

    def absorbed_communities(self):
        """Old communities that lost their identity inside a merge."""
        by_old, by_new = self._material_map()
        result = []
        for old_label, records in by_old.items():
            if len(records) != 1:
                continue
            relation = records[0]
            if len(by_new[relation.new]) > 1:
                result.append({"old": old_label, "into": relation.new})
        return sorted(result, key=lambda item: repr(item["old"]))

    def label_collisions(self):
        """Labels reused with a different membership.

        A shared number is never evidence of continuity.  When the same label
        exists in both releases but its members changed, it is reported here
        so a naive numeric join does not turn every renamed group into an
        "existing" one (nor every unchanged group into a "new" one).
        """
        collisions = []
        for label in sorted(set(self.previous.communities)
                            & set(self.current.communities), key=repr):
            old_members = self.previous.communities[label]
            new_members = self.current.communities[label]
            relation = next((r for r in self.relations
                             if r.old == label and r.new == label), None)
            if old_members == new_members:
                kind = "unchanged"
            elif relation is not None and relation.share_of_old >= 0.5:
                kind = "majority_carried"
            else:
                kind = "different_group"
            collisions.append({
                "label": label,
                "old_size": len(old_members),
                "new_size": len(new_members),
                "shared": len(old_members & new_members),
                "kind": kind,
            })
        return collisions

    def relabeling_only(self):
        """``True`` when the memberships are identical up to a relabeling."""
        old_groups = {frozenset(members)
                      for members in self.previous.communities.values()}
        new_groups = {frozenset(members)
                      for members in self.current.communities.values()}
        return old_groups == new_groups

    def missing_evidence(self):
        """Return entities that cannot be confirmed, kept apart from isolation.

        ``unobserved_nodes`` are nodes whose edges were not sampled, while
        ``confirmed_isolated_nodes`` are nodes verified to have no edges.
        """
        unobserved = (self.previous.unobserved_nodes
                      | self.current.unobserved_nodes)
        isolated = (self.previous.confirmed_isolated_nodes
                    | self.current.confirmed_isolated_nodes)
        communities = []
        for period_name, period in (("previous", self.previous),
                                    ("current", self.current)):
            for label, members in period.communities.items():
                unknown = members & period.unobserved_nodes
                if unknown:
                    communities.append({
                        "period": period_name,
                        "community": label,
                        "unobserved_members": sorted(unknown, key=repr),
                        "confirmed_isolated_members": sorted(
                            members & period.confirmed_isolated_nodes,
                            key=repr),
                    })
        incomplete = [relation.to_dict() for relation in self.relations
                      if not relation.evidence_complete]
        unpaired = sorted((set(self.previous._partition)
                           ^ set(self.current._partition)), key=repr)
        return {
            "unobserved_nodes": sorted(unobserved, key=repr),
            "confirmed_isolated_nodes": sorted(isolated, key=repr),
            "communities": communities,
            "incomplete_relations": incomplete,
            "unpaired_nodes": unpaired,
        }

    # ------------------------------------------------------------------
    # Optimal one-to-one adoption
    # ------------------------------------------------------------------
    def _solve(self, forbidden=frozenset()):
        retained, _ = self._candidate_retained()
        graph = nx.Graph()
        for (old_label, new_label), nodes in retained.items():
            if (old_label, new_label) in forbidden or not nodes:
                continue
            graph.add_edge(("old", old_label), ("new", new_label),
                           weight=len(nodes))
        if graph.number_of_edges() == 0:
            return frozenset(), 0
        matching = nx.algorithms.matching.max_weight_matching(
            graph, maxcardinality=False, weight="weight")
        pairs = []
        for node_a, node_b in matching:
            if node_a[0] == "new":
                node_a, node_b = node_b, node_a
            pairs.append((node_a[1], node_b[1]))
        return frozenset(pairs), sum(len(retained[pair]) for pair in pairs)

    def _make_plan(self, pairs):
        retained, _ = self._candidate_retained()
        ordered = sorted(pairs, key=lambda pair: (repr(pair[0]),
                                                  repr(pair[1])))
        return Plan(
            mappings=tuple((old, new) for old, new in ordered),
            retained=tuple((old, new, frozenset(retained[(old, new)]))
                           for old, new in ordered),
        )

    def _check_adopted(self, optimal_weight):
        mapping = self._adopted_input
        for old_label, new_label in mapping.items():
            if old_label not in self.previous.communities:
                raise ValueError("Adopted mapping references unknown old "
                                 "label %r" % (old_label,))
            if new_label not in self.current.communities:
                raise ValueError("Adopted mapping references unknown new "
                                 "community %r" % (new_label,))
        pairs = frozenset(mapping.items())
        if len(pairs) != len(mapping):
            raise ValueError("An old label may be retained only once")
        if len({new for _, new in pairs}) != len(pairs):
            raise ValueError("A new community may adopt at most one old label")
        retained, _ = self._candidate_retained()
        for pair in pairs:
            if pair not in retained or not retained[pair]:
                raise ValueError("Adopted mapping %r is not anchor-compliant"
                                 % (pair,))
        weight = sum(len(retained[pair]) for pair in pairs)
        if weight != optimal_weight:
            raise ValueError("Adopted mapping retains %d confirmed members, "
                             "the optimum is %d" % (weight, optimal_weight))
        return self._make_plan(pairs)

    def optimal_plans(self, limit=2):
        """Return up to ``limit`` complete plans that tie for the optimum.

        The optimum maximises the number of confirmed members that keep their
        previous community identity.  If only one plan reaches that number,
        a single plan is returned.  Set ``limit`` to ``None`` for all found.
        """
        best_pairs, best_weight = self._solve()
        if not best_pairs:
            return []
        plans = [self._make_plan(best_pairs)]
        seen = {best_pairs}
        for edge in sorted(best_pairs, key=repr):
            alternative, weight = self._solve(forbidden=frozenset({edge}))
            if weight == best_weight and alternative not in seen:
                seen.add(alternative)
                plans.append(self._make_plan(alternative))
                if limit is not None and len(plans) >= limit:
                    break
        return plans

    def plans_are_unique(self):
        """Return ``True`` when exactly one optimal complete plan exists."""
        best_pairs, best_weight = self._solve()
        if not best_pairs:
            return False
        for edge in best_pairs:
            _, weight = self._solve(forbidden=frozenset({edge}))
            if weight == best_weight:
                return False
        return True

    def adopted_plan(self):
        """Return the plan actually used.

        A supplied adopted mapping wins.  Otherwise the unique optimum is
        used; when several plans tie the deterministic first plan is used and
        ``plans_are_unique`` reports ``False``.
        """
        best_pairs, best_weight = self._solve()
        if self._adopted_input is not None:
            return self._check_adopted(best_weight)
        if not best_pairs:
            return None
        plans = self.optimal_plans(limit=2)
        if len(plans) == 1:
            return plans[0]
        return min(plans, key=lambda plan: tuple(
            (repr(old), repr(new)) for old, new in plan.mappings))

    # ------------------------------------------------------------------
    # Conflict handling
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_entity(entity):
        if (isinstance(entity, (tuple, list)) and len(entity) == 2
                and entity[0] in ("old", "new", "node", "previous",
                                  "current")):
            kind, value = entity
            if kind == "previous":
                kind = "old"
            elif kind == "current":
                kind = "new"
            return kind, value
        # A bare label is ambiguous between the two releases, so it marks the
        # group in both periods instead of silently choosing one.
        return None, entity

    def raise_conflict(self, affected, note=None, temporary=True):
        """Register a temporary conflict vote.

        Only the listed groups become pending; unaffected groups keep their
        confirmed status.  ``affected`` accepts ``("old", label)``,
        ``("new", label)``, ``("node", node)`` tuples or bare labels.
        """
        entities = set()
        for item in _as_collection(affected):
            kind, value = self._normalize_entity(item)
            if kind is None:
                entities.add(("old", value))
                entities.add(("new", value))
            else:
                entities.add((kind, value))
        if not entities:
            raise ValueError("A conflict must affect at least one group")
        self._conflict_counter += 1
        conflict = Conflict(id=self._conflict_counter,
                            entities=frozenset(entities), note=note)
        self._conflicts.append(conflict)
        return conflict

    def resolve_conflict(self, conflict_id):
        for conflict in self._conflicts:
            if conflict.id == conflict_id:
                self._conflicts.remove(conflict)
                return True
        return False

    def _entities_for(self, kind, label):
        entity = (kind, label)
        members = (self.previous.communities[label] if kind == "old"
                   else self.current.communities[label])
        return entity, {entity} | {("node", node) for node in members}

    def _group_status(self, kind, label):
        entity, relevant = self._entities_for(kind, label)
        reopened = False
        for conflict in self._conflicts:
            if not relevant & conflict.entities:
                continue
            if entity in conflict.reopened:
                reopened = True
                continue
            return "pending"
        return "reopened" if reopened else "confirmed"

    def status(self, old_label):
        """Status of one old conclusion: ``confirmed``, ``pending`` or
        ``reopened``."""
        return self._group_status("old", old_label)

    def current_status(self, new_label):
        """Status of one new community: ``confirmed``, ``pending`` or
        ``reopened``."""
        return self._group_status("new", new_label)

    def reopen(self, old_label):
        """Reopen one old conclusion without touching any other group."""
        if old_label not in self.previous.communities:
            raise KeyError("Unknown old label %r" % (old_label,))
        entity = ("old", old_label)
        _, relevant = self._entities_for("old", old_label)
        touched = False
        for conflict in self._conflicts:
            if relevant & conflict.entities:
                conflict.reopened.add(entity)
                touched = True
        if not touched:
            # A standalone reopen is still recorded so it can be audited.
            self._conflict_counter += 1
            conflict = Conflict(id=self._conflict_counter,
                                entities=frozenset({entity}))
            conflict.reopened.add(entity)
            self._conflicts.append(conflict)
        return self.status(old_label)

    def pending_groups(self):
        result = []
        for label in self.previous.communities:
            if self.status(label) == "pending":
                result.append({"kind": "old", "value": label})
        for label in self.current.communities:
            if self.current_status(label) == "pending":
                result.append({"kind": "new", "value": label})
        return result

    def conflict_statuses(self):
        statuses = {"old": {}, "new": {}}
        for label in self.previous.communities:
            statuses["old"][label] = self.status(label)
        for label in self.current.communities:
            statuses["new"][label] = self.current_status(label)
        return statuses

    # ------------------------------------------------------------------
    # Incremental correction with access accounting
    # ------------------------------------------------------------------
    def _visit(self, period_name, kind, entity):
        self._last_access_entries.add((period_name, kind, entity))

    def apply_edge_correction(self, node_a, node_b, weight,
                              period="previous"):
        """Correct one edge and report the entities actually visited.

        Only communities holding an endpoint, in either period, and the
        anchors connected to the corrected period's communities are visited.
        The global scores are refreshed from incrementally maintained
        aggregates, so the work does not grow with unrelated communities.
        """
        if period not in ("previous", "current", "old", "new"):
            raise ValueError("period must be previous or current")
        if period in ("old", "previous"):
            target = self.previous
            period_name = "previous"
            anchor_labels = self.previous.labels_for_nodes({node_a, node_b})
            anchors_by_label = self._anchors_by_old
        else:
            target = self.current
            period_name = "current"
            anchor_labels = self.current.labels_for_nodes({node_a, node_b})
            anchors_by_label = self._anchors_by_new

        affected_previous = self.previous.labels_for_nodes({node_a, node_b})
        affected_current = self.current.labels_for_nodes({node_a, node_b})
        self._last_access_entries = set()
        for label in affected_previous:
            self._visit("previous", "community", label)
        for label in affected_current:
            self._visit("current", "community", label)

        anchor_indices = set()
        for label in anchor_labels:
            anchor_indices.update(anchors_by_label.get(label, ()))
        for index in anchor_indices:
            self._visit(period_name, "anchor", index)

        info = target.set_edge_weight(node_a, node_b, weight)
        self._last_access = frozenset(self._last_access_entries)
        self._access_log.append(self._last_access)
        return EdgeCorrection(
            period=period_name,
            node_a=node_a,
            node_b=node_b,
            old_weight=info["old_weight"],
            new_weight=info["new_weight"],
            affected_previous=frozenset(affected_previous),
            affected_current=frozenset(affected_current),
            anchors=frozenset(anchor_indices),
            access=self._last_access,
            affected_previous_scores=self.previous.community_scores(
                labels=affected_previous),
            affected_current_scores=self.current.community_scores(
                labels=affected_current),
            previous_score=self.previous.score(),
            current_score=self.current.score(),
        )

    @property
    def last_access(self):
        return self._last_access

    @property
    def access_log(self):
        return list(self._access_log)

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------
    def raw_results(self, period="previous"):
        if period in ("previous", "old"):
            return self.previous.raw_results()
        if period in ("current", "new"):
            return self.current.raw_results()
        raise ValueError("period must be previous or current")

    def recheck(self, period="previous", graph=None, include_weights=False):
        target = (self.previous if period in ("previous", "old")
                  else self.current)
        if period not in ("previous", "old", "current", "new"):
            raise ValueError("period must be previous or current")
        return target.recheck(graph=graph, include_weights=include_weights)

    def summary(self):
        """Return a JSON friendly two-period comparison report."""
        relations = self.relations
        relations_by_old = defaultdict(list)
        relations_by_new = defaultdict(list)
        for relation in relations:
            relations_by_old[relation.old].append(relation)
            relations_by_new[relation.new].append(relation)

        continuations = self.continuations()
        split_records = self.splits()
        merge_records = self.merges()
        absorbed = self.absorbed_communities()
        dissolved = self.dissolved_communities()
        brand_new = self.new_communities()

        plans = self.optimal_plans(limit=2)
        unique = self.plans_are_unique()
        adopted = self.adopted_plan()

        return {
            "previous": {
                "name": self.previous.name,
                "communities": len(self.previous.communities),
                "native_score": self.previous.native_score,
                "current_score": self.previous.score(),
                "unobserved_nodes": sorted(
                    self.previous.unobserved_nodes, key=repr),
                "confirmed_isolated_nodes": sorted(
                    self.previous.confirmed_isolated_nodes, key=repr),
            },
            "current": {
                "name": self.current.name,
                "communities": len(self.current.communities),
                "native_score": self.current.native_score,
                "current_score": self.current.score(),
                "unobserved_nodes": sorted(
                    self.current.unobserved_nodes, key=repr),
                "confirmed_isolated_nodes": sorted(
                    self.current.confirmed_isolated_nodes, key=repr),
            },
            "relabeling_only": self.relabeling_only(),
            "continuations": [
                {"old": relation.old, "new": relation.new,
                 "shared": relation.shared,
                 "share_of_old": round(relation.share_of_old, 6),
                 "share_of_new": round(relation.share_of_new, 6)}
                for relation in continuations
            ],
            "splits": split_records,
            "merges": merge_records,
            "absorbed_communities": absorbed,
            "new_communities": brand_new,
            "dissolved_communities": dissolved,
            "label_collisions": self.label_collisions(),
            "missing_evidence": self.missing_evidence(),
            "relations": [relation.to_dict() for relation in relations],
            "plan": {
                "unique": unique,
                "alternatives": [plan.to_dict() for plan in plans],
                "adopted": adopted.to_dict() if adopted is not None else None,
                "total_retained": adopted.total_retained if adopted else 0,
            },
            "conflicts": {
                "open": [conflict.to_dict() for conflict in self._conflicts],
                "pending_groups": self.pending_groups(),
                "statuses": self.conflict_statuses(),
            },
            "access": [{"period": period, "kind": kind, "entity": entity}
                       for period, kind, entity in sorted(self._last_access,
                                                          key=repr)],
        }
