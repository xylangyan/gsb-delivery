# encoding: utf-8
"""
leuvenmapmatching.inspection.scoring
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Log-score functions kept numerically identical to
:class:`leuvenmapmatching.matcher.distance.DistanceMatcher` for emitting
edge-states, so constrained solves are directly comparable with the native
unconstrained match.

* Emission: ``log P(obs | edge) = -d_obs^2 / (2 * obs_noise^2)``
  (the library writes ``-d^2 / sigma`` with ``sigma = 2 * obs_noise**2``).
* Transition: ``-|d_map - d_obs|^2 / (2 * dist_noise^2)`` plus the same
  connectivity / backtracking penalties as the library.

All values are log-probabilities (non-positive).

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import math
from typing import Tuple

from .model import Candidate, Observation
from .spatial import InspectionMap


LOG_HALF = math.log(0.5)


class ScoreConfig:
    """Scoring parameters (mirror the DistanceMatcher defaults).

    ``connect_penalty_log`` is the log-penalty for transitioning between
    candidate edges that are not joined at a graph node (and are not the
    same road).  The stock DistanceMatcher expands states along graph
    neighbours so it only needs the library's gentle ``log(0.5)`` penalty;
    the radius-based candidate lattice used by the constrained solver keeps
    all nearby edges, so a stronger coherence penalty keeps the Viterbi path
    graph-continuous around convergences.
    """

    __slots__ = ("obs_noise", "dist_noise", "beta", "sigma",
                 "connect_penalty_log", "goback_edge_penalty_log",
                 "goback_reverse_penalty_log")

    def __init__(self, obs_noise: float = 8.0, dist_noise: float = 8.0,
                 avoid_goingback: bool = True,
                 connect_penalty: float = 0.02):
        self.obs_noise = float(obs_noise)
        self.dist_noise = float(dist_noise)
        self.beta = 2.0 * self.dist_noise ** 2
        self.sigma = 2.0 * self.obs_noise ** 2
        self.connect_penalty_log = math.log(float(connect_penalty))
        self.goback_edge_penalty_log = LOG_HALF if avoid_goingback else 0.0
        self.goback_reverse_penalty_log = LOG_HALF if avoid_goingback else 0.0

    def emission_logprob(self, dist_obs: float) -> float:
        return -(dist_obs * dist_obs) / self.sigma

    def transition_logprob(self, map_con: InspectionMap,
                            prev: Candidate, cur: Candidate,
                            obs_prev: Observation, obs_cur: Observation) -> Tuple[float, float, float]:
        """Compute the transition log-score and the two distance components.

        :return: ``(logprob_transition, d_obs, d_map)``.
        """
        d_obs = math.hypot(obs_cur.x - obs_prev.x, obs_cur.y - obs_prev.y)

        same_edge = map_con.is_same_road(prev.edge_id, cur.edge_id)
        connected = map_con.is_connected(prev.edge_id, cur.edge_id)

        if same_edge or not connected:
            # Same edge (including its reverse) or edges not joined at a
            # node: straight distance between projected state points.
            d_map = math.hypot(prev.px - cur.px, prev.py - cur.py)
        else:
            # Joined edges: follow the map through the shared node, taking
            # curvature into account (DistanceMatcher.exact_dt_s path).
            prev_edge = map_con.edges[prev.edge_id]
            cur_edge = map_con.edges[cur.edge_id]
            node_x, node_y = map_con.node_xy[prev_edge.v]
            d_map = math.hypot(prev.px - node_x, prev.py - node_y)
            d_map += math.hypot(node_x - cur.px, node_y - cur.py)

        d_t = abs(d_map - d_obs)
        logprob = -(d_t * d_t) / self.beta

        if prev.edge_id == cur.edge_id:
            # Staying on the same directed edge but moving backwards in tau.
            if cur.tau < prev.tau:
                logprob += self.goback_edge_penalty_log
        elif map_con.is_same_road(prev.edge_id, cur.edge_id) and prev.edge_id != cur.edge_id:
            # Exact reverse edge.
            logprob += self.goback_reverse_penalty_log
        elif not connected:
            # Candidate states on edges that do not share a directed node.
            logprob += self.connect_penalty_log

        return logprob, d_obs, d_map
