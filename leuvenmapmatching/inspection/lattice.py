# encoding: utf-8
"""
leuvenmapmatching.inspection.lattice
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Build the per-observation candidate lattice ("原候选、投影和得分") from the
archived observations and the local map.  Candidate generation uses the
grid index (radius search) and every candidate keeps its real projection,
perpendicular distance and emission log-score.

The lattice is cached once and reused by every correction round so that
adding signatures only changes constraint masks and re-runs the dynamic
programming; candidate geometry and scores are never recomputed.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .model import Candidate, Gate, Observation, Receipt
from .scoring import ScoreConfig
from .spatial import InspectionMap, project_point_to_segment


@dataclass(slots=True)
class CandidateLattice:
    """All candidate layers for one observation trace."""

    map_con: InspectionMap
    observations: List[Observation]
    config: ScoreConfig
    layers: List[List[Candidate]]
    build_seconds: float = 0.0
    candidate_radius: float = 35.0
    max_candidates_per_obs: Optional[int] = 64
    arrays: List[Dict[str, np.ndarray]] = field(default_factory=list)
    node_x: Optional[np.ndarray] = None
    node_y: Optional[np.ndarray] = None
    graph_coherent: bool = False

    def __len__(self) -> int:
        return len(self.layers)

    def candidate_by_key(self, layer: int, edge_id: int) -> Optional[Candidate]:
        for candidate in self.layers[layer]:
            if candidate.edge_id == edge_id:
                return candidate
        return None

    def total_candidates(self) -> int:
        return sum(len(layer) for layer in self.layers)

    def build_arrays(self) -> None:
        """Build compact NumPy arrays for the vectorised Viterbi DP."""
        if self.arrays:
            return
        max_node = max(self.map_con.node_xy.keys())
        node_x = np.empty(max_node + 1, dtype=np.float64)
        node_y = np.empty(max_node + 1, dtype=np.float64)
        for node_id, (x, y) in self.map_con.node_xy.items():
            node_x[node_id] = x
            node_y[node_id] = y
        self.node_x = node_x
        self.node_y = node_y
        for layer in self.layers:
            if layer:
                arrays = {
                    "edge": np.fromiter((c.edge_id for c in layer), dtype=np.int64),
                    "u": np.fromiter((c.u for c in layer), dtype=np.int64),
                    "v": np.fromiter((c.v for c in layer), dtype=np.int64),
                    "px": np.fromiter((c.px for c in layer), dtype=np.float64),
                    "py": np.fromiter((c.py for c in layer), dtype=np.float64),
                    "tau": np.fromiter((c.tau for c in layer), dtype=np.float64),
                    "emit": np.fromiter((c.emit_logprob for c in layer), dtype=np.float64),
                }
            else:
                arrays = {
                    "edge": np.empty(0, dtype=np.int64), "u": np.empty(0, dtype=np.int64),
                    "v": np.empty(0, dtype=np.int64), "px": np.empty(0, dtype=np.float64),
                    "py": np.empty(0, dtype=np.float64), "tau": np.empty(0, dtype=np.float64),
                    "emit": np.empty(0, dtype=np.float64),
                }
            self.arrays.append(arrays)


def build_lattice(map_con: InspectionMap,
                   observations: Sequence[Observation],
                   config: Optional[ScoreConfig] = None,
                   candidate_radius: float = 35.0,
                   max_candidates_per_obs: Optional[int] = 64,
                   ) -> CandidateLattice:
    """Project every observation onto nearby directed edges and score them.

    This is the radius-search lattice (Newson-Krumm style): every edge within
    ``candidate_radius`` of an observation is a candidate.  Consecutive
    layers are coupled by the transition model; non-connected pairs are
    penalised but not forbidden.
    """
    started = time.perf_counter()
    if config is None:
        config = ScoreConfig()
    map_con.build_index()
    layers: List[List[Candidate]] = []
    for obs in observations:
        nearby = map_con.nearby_edges(obs.x, obs.y, radius=candidate_radius,
                                      max_candidates=max_candidates_per_obs)
        layer: List[Candidate] = []
        for local_id, (dist, edge_id, qx, qy, tau) in enumerate(nearby):
            edge = map_con.edges[edge_id]
            emit = config.emission_logprob(dist)
            layer.append(Candidate(
                layer=obs.index, local_id=local_id, edge_id=edge_id,
                u=edge.u, v=edge.v, px=qx, py=qy, tau=tau,
                dist_obs=dist, emit_logprob=emit, lpe=emit))
        layers.append(layer)
    lattice = CandidateLattice(map_con=map_con, observations=list(observations),
                               config=config, layers=layers,
                               build_seconds=time.perf_counter() - started,
                               candidate_radius=candidate_radius,
                               max_candidates_per_obs=max_candidates_per_obs)
    lattice.build_arrays()
    lattice.build_seconds = time.perf_counter() - started
    return lattice


def build_coherent_lattice(map_con: InspectionMap,
                            observations: Sequence[Observation],
                            config: Optional[ScoreConfig] = None,
                            candidate_radius: float = 55.0,
                            ) -> CandidateLattice:
    """Build a graph-coherent candidate lattice.

    Candidate generation mirrors the stock
    :class:`~leuvenmapmatching.matcher.distance.DistanceMatcher` expansion
    (stay on the current edge or move to a directed neighbour at its end
    node) but retains *all* candidates per observation instead of pruning
    the lattice, and applies the same hard ``max_dist`` cut as the native
    matcher so branches that leave the observation corridor are dropped.

    Every candidate at layer ``t >= 1`` is therefore graph-reachable from a
    candidate at layer ``t-1``; the solver restricts DP transitions to these
    links (see ``require_graph_links``).  Paths through repeated merges keep
    a single committed source branch, which makes merge-source attribution
    unambiguous.
    """
    started = time.perf_counter()
    if config is None:
        config = ScoreConfig()
    map_con.build_index()
    layers: List[List[Candidate]] = []

    def make_candidate(layer_index: int, local_id: int, edge_id: int,
                       obs: Observation) -> Candidate:
        edge = map_con.edges[edge_id]
        dist, qx, qy, tau = project_point_to_segment(obs.x, obs.y,
                                             edge.x1, edge.y1, edge.x2, edge.y2)
        emit = config.emission_logprob(dist)
        return Candidate(layer=layer_index, local_id=local_id, edge_id=edge_id,
                         u=edge.u, v=edge.v, px=qx, py=qy, tau=tau,
                         dist_obs=dist, emit_logprob=emit, lpe=emit)

    first_nearby = map_con.nearby_edges(observations[0].x, observations[0].y,
                                        radius=candidate_radius)
    first_layer = [make_candidate(0, local_id, edge_id, observations[0])
                   for local_id, (_dist, edge_id, _qx, _qy, _tau) in enumerate(first_nearby)]
    layers.append(first_layer)

    for t in range(1, len(observations)):
        obs = observations[t]
        successor_edge_ids: List[int] = []
        seen_edges: set = set()
        for prev in layers[t - 1]:
            candidates_edges = [prev.edge_id]
            prev_edge = map_con.edges[prev.edge_id]
            candidates_edges.extend(map_con.out_adj.get(prev_edge.v, ()))
            for edge_id in candidates_edges:
                if edge_id not in seen_edges:
                    seen_edges.add(edge_id)
                    successor_edge_ids.append(edge_id)
        layer: List[Candidate] = []
        for local_id, edge_id in enumerate(successor_edge_ids):
            edge = map_con.edges[edge_id]
            dist, qx, qy, tau = project_point_to_segment(obs.x, obs.y,
                                                 edge.x1, edge.y1, edge.x2, edge.y2)
            if dist > candidate_radius:
                continue
            emit = config.emission_logprob(dist)
            layer.append(Candidate(layer=t, local_id=len(layer), edge_id=edge_id,
                                    u=edge.u, v=edge.v, px=qx, py=qy, tau=tau,
                                    dist_obs=dist, emit_logprob=emit, lpe=emit))
        layers.append(layer)

    lattice = CandidateLattice(map_con=map_con, observations=list(observations),
                               config=config, layers=layers,
                               build_seconds=time.perf_counter() - started,
                               candidate_radius=candidate_radius,
                               max_candidates_per_obs=None,
                               graph_coherent=True)
    lattice.build_arrays()
    lattice.build_seconds = time.perf_counter() - started
    return lattice


@dataclass(slots=True)
class ConstraintSet:
    """Compiled hard constraints for the active receipts.

    ``allowed[layer]`` is the set of candidate local ids that may be used at
    that observation layer (intersection of all receipts anchored there).
    Receipts at the same observation compete: if their gate edge sets are
    disjoint at the candidate level the intersection is empty and the
    resolver reports the conflict.
    """

    receipts: List[Receipt]
    gates: Dict[str, Gate]
    allowed: Dict[int, frozenset] = field(default_factory=dict)
    receipt_at_layer: Dict[int, List[Receipt]] = field(default_factory=dict)
    order_ok: bool = True
    order_violations: List[str] = field(default_factory=list)
    conflicts: List[Dict[str, object]] = field(default_factory=list)

    def mask_for(self, layer: int) -> Optional[frozenset]:
        return self.allowed.get(layer)


def compile_constraints(lattice: CandidateLattice,
                       receipts: Sequence[Receipt],
                       gates: Sequence[Gate]) -> ConstraintSet:
    """Compile receipts into per-layer candidate masks and detect conflicts.

    A receipt is satisfied at layer ``obs_index`` by any candidate whose
    edge is in the gate's ``allowed_edges`` and whose projection is within
    the gate radius of the gate position (the latter is normally exact
    because the gate coordinate sits on the declared edge).
    """
    gate_by_id = {gate.gate_id: gate for gate in gates}
    active = [r for r in receipts]
    active.sort(key=lambda r: (r.signing_order, r.receipt_id))

    constraint = ConstraintSet(receipts=list(active), gates=gate_by_id)

    # Signing order (签收次序) must agree with observation (trip-time) order.
    # Equal anchors are allowed (two receipts competing for one original fix).
    last_obs = -1
    for receipt in active:
        if receipt.obs_index < last_obs:
            constraint.order_ok = False
            constraint.order_violations.append(
                f"{receipt.receipt_id}: obs_index {receipt.obs_index} precedes "
                f"earlier signing-order anchor {last_obs}")
        last_obs = max(last_obs, receipt.obs_index)

    # Group receipts by anchor observation (competition happens here).
    by_layer: Dict[int, List[Receipt]] = {}
    for receipt in active:
        by_layer.setdefault(receipt.obs_index, []).append(receipt)
    constraint.receipt_at_layer = by_layer

    for layer_index, layer_receipts in by_layer.items():
        if layer_index < 0 or layer_index >= len(lattice.layers):
            constraint.conflicts.append({
                "kind": "anchor_out_of_range",
                "obs_index": layer_index,
                "receipt_ids": [r.receipt_id for r in layer_receipts],
                "gate_ids": [r.gate_id for r in layer_receipts],
                "message": f"receipts anchor at observation {layer_index} outside trace",
            })
            constraint.allowed[layer_index] = frozenset()
            continue
        candidates = lattice.layers[layer_index]
        per_receipt_allowed: List[set] = []
        for receipt in layer_receipts:
            gate = gate_by_id.get(receipt.gate_id)
            if gate is None:
                constraint.conflicts.append({
                    "kind": "unknown_gate",
                    "obs_index": layer_index,
                    "receipt_ids": [receipt.receipt_id],
                    "gate_ids": [receipt.gate_id],
                    "message": f"receipt {receipt.receipt_id} references unknown gate {receipt.gate_id}",
                })
                per_receipt_allowed.append(set())
                continue
            allowed_local: set = set()
            for candidate in candidates:
                if candidate.edge_id not in gate.allowed_edges:
                    continue
                # Edge membership is the hard "allowed gate edge" rule.  The
                # gate coordinate/radius is used later to verify the chosen
                # projection actually lands at the gatehouse.
                allowed_local.add(candidate.local_id)
            per_receipt_allowed.append(allowed_local)
            if not allowed_local:
                constraint.conflicts.append({
                    "kind": "gate_not_candidate",
                    "obs_index": layer_index,
                    "receipt_ids": [receipt.receipt_id],
                    "gate_ids": [gate.gate_id],
                    "message": (f"gate {gate.gate_id} allowed edges have no candidate at "
                                f"observation {layer_index} within radius"),
                })
        intersection = set(per_receipt_allowed[0]) if per_receipt_allowed else set()
        for allowed_set in per_receipt_allowed[1:]:
            intersection &= allowed_set
        constraint.allowed[layer_index] = frozenset(intersection)
        if len(layer_receipts) > 1 and not intersection:
            gate_ids = [r.gate_id for r in layer_receipts]
            constraint.conflicts.append({
                "kind": "gate_competition",
                "obs_index": layer_index,
                "receipt_ids": [r.receipt_id for r in layer_receipts],
                "gate_ids": gate_ids,
                "message": (f"{len(layer_receipts)} gate receipts {gate_ids} compete for the "
                            f"same original observation {layer_index}; their allowed edge "
                            f"candidate sets are disjoint"),
            })
    return constraint
