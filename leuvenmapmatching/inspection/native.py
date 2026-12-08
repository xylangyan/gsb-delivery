# encoding: utf-8
"""
leuvenmapmatching.inspection.native
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Thin wrapper around the stock
:class:`leuvenmapmatching.matcher.distance.DistanceMatcher` used for the
no-signature call ("无签调用保持原生匹配") and as the full-rematch timing
baseline.  The native lattice is inspected to retain the original
candidates, projections and scores as audit evidence.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..matcher.distance import DistanceMatcher
from .model import Observation
from .scoring import ScoreConfig
from .spatial import InspectionMap

logger = logging.getLogger("be.kuleuven.cs.dtai.mapmatching.inspection")


def observations_to_yx(observations: Sequence[Observation]) -> List[Tuple[float, float]]:
    """The native non-latlon map convention is ``(y, x)``."""
    return [(obs.y, obs.x) for obs in observations]


def run_native_match(map_con: InspectionMap,
                     observations: Sequence[Observation],
                     config: Optional[ScoreConfig] = None,
                     max_dist: float = 70.0,
                     obs_noise: Optional[float] = None,
                     dist_noise: Optional[float] = None,
                     non_emitting_states: bool = False,
                     ) -> Dict[str, Any]:
    """Run the unmodified native DistanceMatcher end to end.

    :return: dict with ``path_edges`` (edge-id pairs as ``(u, v)`` mapped to
        our edge ids where possible), ``node_path``, ``total_logprob``,
        ``per_observation`` audit records and ``seconds``.
    """
    config = config or ScoreConfig()
    native_map = map_con.to_native_map()
    matcher = DistanceMatcher(
        native_map,
        obs_noise=obs_noise if obs_noise is not None else config.obs_noise,
        dist_noise=dist_noise if dist_noise is not None else config.dist_noise,
        max_dist=max_dist,
        non_emitting_states=non_emitting_states,
        max_lattice_width=None,
        only_edges=True,
        avoid_goingback=True,
    )
    path_yx = observations_to_yx(observations)
    started = time.perf_counter()
    node_path, last_index = matcher.match(path_yx, unique=False)
    elapsed = time.perf_counter() - started

    # Map native (u, v) node-label pairs back to our directed edge ids.
    path_edge_ids: List[int] = []
    for state in node_path or []:
        if isinstance(state, tuple) and len(state) == 2:
            edge_id = map_con.pair_to_edge.get((int(state[0]), int(state[1])))
            if edge_id is not None:
                path_edge_ids.append(edge_id)
        elif isinstance(state, int):
            # Node-only state (should not happen with only_edges=True).
            pass

    lattice_best = matcher.lattice_best or []
    per_obs: List[Dict[str, Any]] = []
    total_logprob = None
    if lattice_best:
        total_logprob = lattice_best[-1].logprob
        for matching in lattice_best:
            edge_m = matching.edge_m
            edge_id = map_con.pair_to_edge.get((edge_m.l1, edge_m.l2))
            per_obs.append({
                "obs_index": matching.obs,
                "edge_key": [edge_m.l1, edge_m.l2],
                "edge_id": edge_id,
                "projection": [edge_m.pi[1], edge_m.pi[0]] if edge_m.pi is not None else None,
                "ti": edge_m.ti,
                "dist_obs": matching.dist_obs,
                "logprob": matching.logprob,
                "lpe": getattr(matching, "lpe", None),
                "lpt": getattr(matching, "lpt", None),
            })

    # Retain the full candidate evidence per observation from the native
    # lattice (emitting column 0 only).
    native_candidates: List[List[Dict[str, Any]]] = []
    if matcher.lattice is not None:
        for obs_index in range(len(observations)):
            column = matcher.lattice.get(obs_index)
            records: List[Dict[str, Any]] = []
            if column is not None:
                for matching in column.values(0):
                    edge_m = matching.edge_m
                    edge_id = map_con.pair_to_edge.get((edge_m.l1, edge_m.l2))
                    records.append({
                        "edge_key": [edge_m.l1, edge_m.l2],
                        "edge_id": edge_id,
                        "projection_yx": [edge_m.pi[0], edge_m.pi[1]] if edge_m.pi is not None else None,
                        "ti": edge_m.ti,
                        "dist_obs": matching.dist_obs,
                        "logprob": matching.logprob,
                        "lpe": getattr(matching, "lpe", None),
                        "lpt": getattr(matching, "lpt", None),
                        "stop": matching.stop,
                    })
            records.sort(key=lambda item: -(item["logprob"] or -1e100))
            native_candidates.append(records)

    return {
        "matcher": matcher,
        "node_path": node_path or [],
        "path_edge_ids": path_edge_ids,
        "last_matched_index": last_index,
        "total_logprob": total_logprob,
        "per_observation": per_obs,
        "native_candidates": native_candidates,
        "seconds": elapsed,
        "completed": last_index == len(observations) - 1 and bool(lattice_best),
    }


def native_solution_from_result(result: Dict[str, Any],
                               observations: Sequence[Observation],
                               gates: Sequence[Gate] = (),
                               merge_points: Sequence[Dict[str, Any]] = (),
                               score_floor: Optional[float] = None,
                               ) -> "PathSolution":
    """Convert a :func:`run_native_match` result into a :class:`PathSolution`.

    This is the authoritative no-signature answer ("无签调用保持原生匹配"):
    the steps, projections and scores are the stock DistanceMatcher lattice
    records, not the re-implemented DP.
    """
    from .model import PathSolution, PathStep
    from .solver import analyze_merge_sources

    steps: List[PathStep] = []
    for record in result.get("per_observation", []):
        projection = record.get("projection")
        steps.append(PathStep(
            obs_index=int(record["obs_index"]),
            edge_id=record.get("edge_id") if record.get("edge_id") is not None else -1,
            u=int(record["edge_key"][0]), v=int(record["edge_key"][1]),
            projection=(float(projection[0]), float(projection[1])) if projection else (0.0, 0.0),
            tau=float(record.get("ti") or 0.0),
            dist_obs=float(record.get("dist_obs") or 0.0),
            emit_logprob=float(record.get("lpe") if record.get("lpe") is not None else 0.0),
            transition_logprob=float(record.get("lpt") if record.get("lpt") is not None else 0.0),
            cumulative_logprob=float(record.get("logprob") or 0.0)))
    total = result.get("total_logprob")
    if total is None and steps:
        total = steps[-1].cumulative_logprob
    total = float(total if total is not None else 0.0)
    mean = total / max(1, len(steps))
    status = "optimal" if result.get("completed") and steps else "infeasible"
    if score_floor is not None and total < score_floor:
        status = "below_score_floor"
    return PathSolution(
        status=status, steps=steps, total_logprob=total, mean_logprob=mean,
        score_floor=score_floor, active_receipt_ids=[], satisfied={},
        native_total_logprob=total, native_path_edges=result.get("path_edge_ids"),
        solve_seconds=float(result.get("seconds", 0.0)), incremental=False,
        merge_sources={})

