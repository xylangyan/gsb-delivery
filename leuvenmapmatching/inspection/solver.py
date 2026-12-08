# encoding: utf-8
"""
leuvenmapmatching.inspection.solver
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Exact constrained Viterbi over the cached candidate lattice.

The resolver maximises the total log-score of a complete observation-aligned
path subject to:

1. the actual observations (every layer contributes an emission score);
2. the allowed gate edges (per-receipt candidate masks);
3. the signing order (receipt ``seq`` order must follow observation order and
   every receipt must be satisfied at its anchored observation);
4. the whole-trip minimum score (``score_floor`` on the total log-score).

The forward DP is vectorised with NumPy over the cached per-layer candidate
arrays; candidate geometry and scores are never rebuilt between rounds.

When the active receipts admit no complete path the resolver returns a
structured :class:`~leuvenmapmatching.inspection.model.PathSolution` with
``status="infeasible"`` and machine-readable violations.  Independent
per-receipt runs answer "哪些签分别可成".

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .lattice import CandidateLattice, ConstraintSet, compile_constraints
from .model import (Gate, PathSolution, PathStep, Receipt,
                    SignatureFeasibility, ConstraintViolation)


NEG_INF = -math.inf
LOG_HALF = math.log(0.5)


def _mask_bool(constraint: Optional[ConstraintSet], layer: int, size: int) -> np.ndarray:
    mask = constraint.mask_for(layer) if constraint is not None else None
    if mask is None:
        return np.ones(size, dtype=bool)
    allowed = np.zeros(size, dtype=bool)
    for local_id in mask:
        if 0 <= local_id < size:
            allowed[local_id] = True
    return allowed


def transition_matrix(lattice: CandidateLattice, t: int) -> np.ndarray:
    """Vectorised transition log-score matrix ``tr[prev_local, cur_local]``.

    Mirrors :meth:`DistanceMatcher.logprob_trans` for emitting states.
    """
    prev_arr = lattice.arrays[t - 1]
    cur_arr = lattice.arrays[t]
    obs_prev = lattice.observations[t - 1]
    obs_cur = lattice.observations[t]
    config = lattice.config

    d_obs = math.hypot(obs_cur.x - obs_prev.x, obs_cur.y - obs_prev.y)

    prev_edge = prev_arr["edge"][:, None]
    cur_edge = cur_arr["edge"][None, :]
    same_dir = prev_edge == cur_edge
    reverse = ((prev_arr["u"][:, None] == cur_arr["v"][None, :])
               & (prev_arr["v"][:, None] == cur_arr["u"][None, :]))
    same_road = same_dir | reverse
    connected = prev_arr["v"][:, None] == cur_arr["u"][None, :]

    prev_px = prev_arr["px"][:, None]
    prev_py = prev_arr["py"][:, None]
    cur_px = cur_arr["px"][None, :]
    cur_py = cur_arr["py"][None, :]
    d_straight = np.hypot(prev_px - cur_px, prev_py - cur_py)

    node_x = lattice.node_x
    node_y = lattice.node_y
    prev_end_x = node_x[prev_arr["v"]][:, None]
    prev_end_y = node_y[prev_arr["v"]][:, None]
    cur_start_x = node_x[cur_arr["u"]][None, :]
    cur_start_y = node_y[cur_arr["u"]][None, :]
    d_node = (np.hypot(prev_px - prev_end_x, prev_py - prev_end_y)
              + np.hypot(cur_start_x - cur_px, cur_start_y - cur_py))

    d_map = np.where(connected & ~same_road, d_node, d_straight)
    d_t = np.abs(d_map - d_obs)
    tr = -(d_t * d_t) / config.beta

    prev_tau = prev_arr["tau"][:, None]
    cur_tau = cur_arr["tau"][None, :]
    back_on_edge = same_dir & (cur_tau < prev_tau)
    tr = tr + np.where(back_on_edge, config.goback_edge_penalty_log, 0.0)
    reverse_penalty = reverse & ~same_dir
    tr = tr + np.where(reverse_penalty, config.goback_reverse_penalty_log, 0.0)
    not_connected = ~connected & ~same_dir
    tr = tr + np.where(not_connected, config.connect_penalty_log, 0.0)
    return tr


def solve_viterbi(lattice: CandidateLattice,
                  constraint: Optional[ConstraintSet] = None,
                  score_floor: Optional[float] = None,
                  active_receipts: Optional[Sequence[Receipt]] = None,
                  gates: Optional[Sequence[Gate]] = None,
                  native_total_logprob: Optional[float] = None,
                  native_path_edges: Optional[List[int]] = None,
                  incremental: bool = False,
                  merge_points: Optional[Sequence[Dict[str, Any]]] = None,
                  require_graph_links: Optional[bool] = None,
                  ) -> PathSolution:
    """Run the constrained Viterbi solve and build a :class:`PathSolution`."""
    started = time.perf_counter()
    layers = lattice.layers
    n_layers = len(layers)
    receipts = list(active_receipts or (constraint.receipts if constraint else []))
    gate_by_id = {gate.gate_id: gate for gate in (gates or [])}

    violations: List[ConstraintViolation] = []
    if constraint is not None:
        for conflict in constraint.conflicts:
            violations.append(ConstraintViolation(
                kind=str(conflict.get("kind", "conflict")),
                message=str(conflict.get("message", "")),
                receipt_ids=list(conflict.get("receipt_ids", [])),
                obs_index=conflict["obs_index"] if isinstance(conflict.get("obs_index"), int) else None,
                gate_ids=list(conflict.get("gate_ids", [])),
            ))
        if not constraint.order_ok:
            violations.append(ConstraintViolation(
                kind="signing_order",
                message="; ".join(constraint.order_violations),
                receipt_ids=[r.receipt_id for r in receipts],
            ))

    order_blocked = constraint is not None and not constraint.order_ok
    empty_mask_layers = [layer_index for layer_index, mask in constraint.allowed.items()
                         if len(mask) == 0] if constraint is not None else []

    if n_layers == 0:
        return PathSolution(status="infeasible", steps=[], total_logprob=NEG_INF,
                            mean_logprob=NEG_INF, score_floor=score_floor,
                            active_receipt_ids=[r.receipt_id for r in receipts],
                            violations=violations + [ConstraintViolation(
                                kind="empty_trace", message="no observations to match")],
                            native_total_logprob=native_total_logprob,
                            native_path_edges=native_path_edges,
                            solve_seconds=time.perf_counter() - started,
                            incremental=incremental)

    if order_blocked or empty_mask_layers:
        return PathSolution(status="infeasible", steps=[], total_logprob=NEG_INF,
                            mean_logprob=NEG_INF, score_floor=score_floor,
                            active_receipt_ids=[r.receipt_id for r in receipts],
                            violations=violations,
                            native_total_logprob=native_total_logprob,
                            native_path_edges=native_path_edges,
                            solve_seconds=time.perf_counter() - started,
                            incremental=incremental)

    # Vectorised forward DP with per-layer masks.
    best_list: List[np.ndarray] = []
    back_list: List[np.ndarray] = []

    first_allowed = _mask_bool(constraint, 0, len(layers[0]))
    first_best = np.where(first_allowed, lattice.arrays[0]["emit"], -np.inf)
    best_list.append(first_best)
    back_list.append(np.full(len(layers[0]), -1, dtype=np.int32))

    for t in range(1, n_layers):
        tr = transition_matrix(lattice, t)
        prev_arr = lattice.arrays[t - 1]
        cur_arr = lattice.arrays[t]
        prev_best = best_list[-1]
        cur_allowed = _mask_bool(constraint, t, len(layers[t]))
        # Bellman update includes the current layer emission log-score.
        scores = prev_best[:, None] + tr + cur_arr["emit"][None, :]
        if require_graph_links is None:
            require_graph_links = bool(getattr(lattice, "graph_coherent", False))
        if require_graph_links:
            # Graph-coherent routing: only stay-on-edge or directed-neighbour
            # links are admissible, so the path is a continuous graph route
            # even though candidates were found by a radius search.
            linked = ((prev_arr["edge"][:, None] == cur_arr["edge"][None, :])
                      | (prev_arr["v"][:, None] == cur_arr["u"][None, :]))
            scores[~linked] = -np.inf
        scores[:, ~cur_allowed] = -np.inf
        cur_best = scores.max(axis=0)
        cur_back = scores.argmax(axis=0).astype(np.int32)
        # Rows that were themselves unreachable must not become backpointers.
        unreachable_prev = np.isneginf(prev_best)
        if unreachable_prev.any():
            candidate_scores = scores.copy()
            candidate_scores[unreachable_prev, :] = -np.inf
            cur_best = candidate_scores.max(axis=0)
            cur_back = candidate_scores.argmax(axis=0).astype(np.int32)
        best_list.append(cur_best)
        back_list.append(cur_back)

    last_best = best_list[-1]
    end_local = int(np.argmax(last_best))
    end_value = float(last_best[end_local])
    if not math.isfinite(end_value):
        violations.append(ConstraintViolation(
            kind="no_complete_path",
            message="Viterbi DP found no finite complete path under the active constraints"))
        return PathSolution(status="infeasible", steps=[], total_logprob=NEG_INF,
                            mean_logprob=NEG_INF, score_floor=score_floor,
                            active_receipt_ids=[r.receipt_id for r in receipts],
                            violations=violations,
                            native_total_logprob=native_total_logprob,
                            native_path_edges=native_path_edges,
                            solve_seconds=time.perf_counter() - started,
                            incremental=incremental)

    # Backtrack and reconstruct steps (recompute chosen scalar transitions).
    chosen: List[Tuple[int, int]] = []
    cur_local = end_local
    for t in range(n_layers - 1, -1, -1):
        chosen.append((t, cur_local))
        if t == 0:
            break
        cur_local = int(back_list[t][cur_local])
        if cur_local < 0:
            break
    chosen.reverse()

    receipts_by_layer: Dict[int, List[Receipt]] = {}
    for receipt in receipts:
        receipts_by_layer.setdefault(receipt.obs_index, []).append(receipt)

    steps: List[PathStep] = []
    step_by_obs: Dict[int, PathStep] = {}
    cumulative = 0.0
    config = lattice.config
    for position, (t, local_id) in enumerate(chosen):
        candidate = layers[t][local_id]
        if position > 0:
            prev_t, prev_local = chosen[position - 1]
            prev_candidate = layers[prev_t][prev_local]
            tr_value, _d_o, _d_map = config.transition_logprob(
                lattice.map_con, prev_candidate, candidate,
                lattice.observations[prev_t], lattice.observations[t])
        else:
            tr_value = 0.0
        cumulative += candidate.emit_logprob + tr_value
        attached = receipts_by_layer.get(t, [])
        gate_id: Optional[str] = None
        receipt_id: Optional[str] = None
        for receipt in attached:
            gate = gate_by_id.get(receipt.gate_id)
            if gate is not None and candidate.edge_id in gate.allowed_edges and receipt_id is None:
                receipt_id = receipt.receipt_id
                gate_id = receipt.gate_id
        step = PathStep(
            obs_index=t, edge_id=candidate.edge_id, u=candidate.u, v=candidate.v,
            projection=(candidate.px, candidate.py), tau=candidate.tau,
            dist_obs=candidate.dist_obs, emit_logprob=candidate.emit_logprob,
            transition_logprob=tr_value, cumulative_logprob=cumulative,
            gate_id=gate_id, receipt_id=receipt_id)
        steps.append(step)
        step_by_obs[t] = step

    satisfied: Dict[str, str] = {}
    receipt_checks: List[Dict[str, Any]] = []
    for receipt in receipts:
        step = step_by_obs.get(receipt.obs_index)
        gate = gate_by_id.get(receipt.gate_id)
        ok = False
        gate_dist: Optional[float] = None
        if step is not None and gate is not None:
            ok = step.edge_id in gate.allowed_edges
            gate_dist = math.hypot(step.projection[0] - gate.x,
                                   step.projection[1] - gate.y)
        if ok:
            satisfied[receipt.receipt_id] = receipt.gate_id
        receipt_checks.append({
            "receipt_id": receipt.receipt_id,
            "gate_id": receipt.gate_id,
            "obs_index": receipt.obs_index,
            "satisfied": ok,
            "edge_id": step.edge_id if step else None,
            "gate_position": [gate.x, gate.y] if gate else None,
            "projection": list(step.projection) if step else None,
            "distance_to_gate": gate_dist,
        })

    total = end_value
    mean = total / max(1, len(steps))
    status = "optimal"
    if score_floor is not None and total < score_floor:
        status = "below_score_floor"
        violations.append(ConstraintViolation(
            kind="score_floor",
            message=(f"best compliant total log-score {total:.3f} is below the "
                     f"whole-trip minimum {score_floor:.3f}")))

    merge_sources = analyze_merge_sources(lattice.map_con, steps, merge_points or [])

    solution = PathSolution(
        status=status, steps=steps, total_logprob=total, mean_logprob=mean,
        score_floor=score_floor, active_receipt_ids=[r.receipt_id for r in receipts],
        satisfied=satisfied, violations=violations,
        native_total_logprob=native_total_logprob,
        native_path_edges=native_path_edges,
        solve_seconds=time.perf_counter() - started,
        incremental=incremental, merge_sources=merge_sources,
        receipt_checks=receipt_checks)
    return solution


def analyze_merge_sources(map_con, steps: Sequence[PathStep],
                          merge_points: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Determine the incoming source edge/branch at each declared merge node.

    The source is the last selected path state whose directed edge enters
    the merge node (``edge.v == node``); dense observations can map several
    fixes to the two converging branch edges around the confluence, so the
    latest incoming state is the branch through which the path actually
    enters the merge.
    """
    result: Dict[str, Dict[str, Any]] = {}
    for point in merge_points:
        merge_id = str(point["merge_id"])
        node = int(point["node"])
        branch_edges: Dict[int, str] = {int(k): str(v) for k, v in point.get("branch_edges", {}).items()}
        incoming: Optional[int] = None
        incoming_obs: Optional[int] = None
        outgoing: Optional[int] = None
        for step in steps:
            edge = map_con.edges[step.edge_id] if 0 <= step.edge_id < len(map_con.edges) else None
            if edge is None:
                continue
            if edge.v == node:
                if incoming_obs is None or step.obs_index >= incoming_obs:
                    incoming = step.edge_id
                    incoming_obs = step.obs_index
            elif edge.u == node and outgoing is None and step.obs_index >= (incoming_obs or -1):
                outgoing = step.edge_id
        source_branch = branch_edges.get(incoming) if incoming is not None else None
        result[merge_id] = {
            "node": node,
            "incoming_edge": incoming,
            "incoming_obs": incoming_obs,
            "outgoing_edge": outgoing,
            "source_branch": source_branch,
        }
    return result


def path_edge_diff(previous_edges: Optional[Sequence[int]],
                   current_edges: Sequence[int]) -> Tuple[int, List[int]]:
    """Compare per-observation edge sequences."""
    changed: List[int] = []
    if previous_edges is None:
        return len(current_edges), list(range(len(current_edges)))
    for idx, edge_id in enumerate(current_edges):
        old = previous_edges[idx] if idx < len(previous_edges) else None
        if old != edge_id:
            changed.append(idx)
    return len(changed), changed


def feasibility_per_receipt(lattice: CandidateLattice,
                            gates: Sequence[Gate],
                            receipts: Sequence[Receipt],
                            score_floor: Optional[float] = None,
                            require_graph_links: Optional[bool] = None,
                            ) -> List[SignatureFeasibility]:
    """Check each receipt independently ("哪些签分别可成")."""
    reports: List[SignatureFeasibility] = []
    for receipt in receipts:
        constraint = compile_constraints(lattice, [receipt], gates)
        solution = solve_viterbi(lattice, constraint, score_floor=None,
                                 active_receipts=[receipt], gates=gates,
                                 require_graph_links=require_graph_links)
        feasible = solution.status == "optimal" and receipt.receipt_id in solution.satisfied
        reason = ""
        if not feasible:
            reason = solution.violations[0].message if solution.violations else f"status={solution.status}"
        reports.append(SignatureFeasibility(
            receipt_id=receipt.receipt_id, gate_id=receipt.gate_id,
            obs_index=receipt.obs_index, feasible_alone=feasible,
            best_total_logprob=solution.total_logprob if solution.steps else None,
            best_path_edges=solution.edge_sequence, reason=reason))
    return reports
