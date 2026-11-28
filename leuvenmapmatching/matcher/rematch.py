# encoding: utf-8
"""
leuvenmapmatching.matcher.rematch
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Re-open previously matched trajectories after the map has been updated
(e.g. a road opening permit that arrived late) without recomputing
everything from scratch.

The idea is to reuse the parts of a previous matching that provably cannot
be influenced by the map changes and to recompute only the part of the
lattice that can be influenced. Note that an edge that does *not* occur in
the previous result can still become relevant after a map update: a newly
opened edge can create a route that scores better than the previously
matched one. Such routes are therefore re-compared from the first
observation whose candidate states or transitions can reach the change,
not from the coordinates of the changed segment.

:author: Wannes Meert
:copyright: Copyright 2015-2021 DTAI, KU Leuven and Sirris.
:license: Apache License, Version 2.0, see LICENSE for details.
"""
import copy
import logging
import math
from collections import namedtuple

import numpy as np

from .base import BaseMatcher, LatticeColumn


logger = logging.getLogger("be.kuleuven.cs.dtai.mapmatching")


class MapDiff:
    """Edge-level difference between two versions of a map.

    Edges are identified by a ``(label1, label2)`` tuple. An edge of which
    the geometry changed occurs in both ``removed`` and ``added``.
    """

    def __init__(self, added=None, removed=None):
        self.added = set() if added is None else set(added)
        self.removed = set() if removed is None else set(removed)

    def is_empty(self):
        return len(self.added) == 0 and len(self.removed) == 0

    def __repr__(self):
        return f"MapDiff(added={sorted(self.added)}, removed={sorted(self.removed)})"


def _edges_of(map_con):
    """All edges of a map as a dict of (label1, label2) -> (loc1, loc2)."""
    edges = {}
    for label1, loc1, label2, loc2 in map_con.all_edges():
        edges[(label1, label2)] = (loc1, loc2)
    return edges


def diff_maps(map_old, map_new):
    """Compute the edge-level difference between two map versions.

    :param map_old: Previous map version.
    :param map_new: New map version.
    :return: MapDiff
    """
    edges_old = _edges_of(map_old)
    edges_new = _edges_of(map_new)
    removed = set()
    added = set()
    for edge, locs in edges_old.items():
        if edge not in edges_new:
            removed.add(edge)
        elif edges_new[edge] != locs:
            removed.add(edge)
            added.add(edge)
    for edge in edges_new:
        if edge not in edges_old:
            added.add(edge)
    return MapDiff(added=added, removed=removed)


def classify_changes(changed_edges, map_old, map_new):
    """Classify explicitly given changed edges (e.g. from a road opening
    permit) into added and removed edges.

    :param changed_edges: Iterable of (label1, label2) edges.
    :param map_old: Previous map version.
    :param map_new: New map version.
    :return: MapDiff
    """
    edges_old = _edges_of(map_old)
    edges_new = _edges_of(map_new)
    removed = set()
    added = set()
    for edge in changed_edges:
        edge = tuple(edge)
        in_old = edge in edges_old
        in_new = edge in edges_new
        if in_old and not in_new:
            removed.add(edge)
        elif in_new and not in_old:
            added.add(edge)
        elif in_old and in_new and edges_old[edge] != edges_new[edge]:
            removed.add(edge)
            added.add(edge)
    return MapDiff(added=added, removed=removed)


class MatchRecordEntry(namedtuple("MatchRecordEntry",
                                  ["obs", "obs_ne", "edge", "emitting", "time", "time_range"])):
    """One entry of a matched trajectory.

    - ``obs``: Index of the observation this state is linked to.
    - ``obs_ne``: Non-emitting step (0 for emitting states).
    - ``edge``: Matched edge as (label1, label2).
    - ``emitting``: Whether an observation was emitted at this state.
    - ``time``: Time of the original observation (only for emitting states
      and if the path entries contain a time as third element).
    - ``time_range``: For non-emitting states (road segments without a
      measurement) only the time range proven by the surrounding
      observations is given. No passage time is interpolated.
    """
    __slots__ = ()


def match_record(matcher):
    """Query a previous matching: the matched edges and the original
    observation times.

    Segments without a positioning point (non-emitting states) are only
    annotated with the time range that is proven by the surrounding
    observations; no passage times are fabricated.

    :param matcher: A matcher on which :meth:`BaseMatcher.match` has been run.
    :return: List of MatchRecordEntry, in the order of the best path.
    """
    record = []
    if matcher.lattice_best is None or matcher.path is None:
        return record
    times = [p[2] if len(p) > 2 else None for p in matcher.path]
    for m in matcher.lattice_best:
        edge = (m.edge_m.l1, m.edge_m.l2)
        if m.is_emitting():
            cur_time = times[m.obs]
            time_range = (cur_time, cur_time)
        else:
            cur_time = None
            time_next = times[m.obs + 1] if m.obs + 1 < len(times) else None
            time_range = (times[m.obs], time_next)
        record.append(MatchRecordEntry(obs=m.obs, obs_ne=m.obs_ne, edge=edge,
                                       emitting=m.is_emitting(), time=cur_time,
                                       time_range=time_range))
    return record


class RematchReport:
    """Evidence of what was reused and what was re-compared when re-opening
    a previous matching on an updated map.

    - ``earliest_affected_obs``: Earliest original observation index whose
      lattice column can be influenced by the map changes. None if the
      collection batch is not affected at all.
    - ``fully_reused``: True if the previous result could be reused as is.
    - ``recomputed_from``: Observation index from which the matching was
      recomputed on the new map (None if nothing was recomputed).
    - ``pruning_recompute``: True if cached approximate pruning made a
      reuse judgment unprovable and that part was recomputed for real.
    - ``evidence``: Human readable motivations for the reuse/recompare
      decisions.
    """

    def __init__(self):
        self.diff = None
        self.earliest_affected_obs = None
        self.fully_reused = False
        self.recomputed_from = None
        self.pruning_recompute = False
        self.evidence = []

    def __repr__(self):
        return (f"RematchReport(earliest_affected_obs={self.earliest_affected_obs}, "
                f"fully_reused={self.fully_reused}, recomputed_from={self.recomputed_from}, "
                f"pruning_recompute={self.pruning_recompute})")


def _matcher_params(matcher):
    """Extract the constructor parameters of a matcher so an equivalent
    matcher can be created for a new map version."""
    params = dict(
        obs_noise=matcher.obs_noise,
        max_dist_init=None if np.isinf(matcher.max_dist_init) else matcher.max_dist_init,
        max_dist=None if np.isinf(matcher.max_dist) else matcher.max_dist,
        min_prob_norm=None if np.isinf(matcher.min_logprob_norm) else math.exp(matcher.min_logprob_norm),
        non_emitting_states=matcher.non_emitting_states,
        max_lattice_width=matcher.max_lattice_width,
        only_edges=matcher.only_edges,
        obs_noise_ne=matcher.obs_noise_ne,
        matching=matcher.matching,
        non_emitting_length_factor=math.exp(matcher.ne_length_factor_log),
    )
    for attr in ("dist_noise", "dist_noise_ne", "restrained_ne", "avoid_goingback", "use_original"):
        if hasattr(matcher, attr):
            params[attr] = getattr(matcher, attr)
    return params


def _obs_columns_within_dist(map_con, path, p1, p2, max_dist):
    """Observation (column) indices for which the edge [p1,p2] is within the
    given distance of the observation point or of the segment to the next
    observation. States further away can never be live lattice states (also
    start states are filtered against max_dist)."""
    if np.isinf(max_dist):
        return set()
    cols = set()
    for idx, obs in enumerate(path):
        dist, _, _ = map_con.distance_point_to_segment(obs[:2], p1, p2)
        if dist <= max_dist:
            cols.add(idx)
        if idx < len(path) - 1:
            dist, _, _, _, _ = map_con.distance_segment_to_segment(p1, p2, obs[:2], path[idx + 1][:2])
            if dist <= max_dist:
                # Non-emitting states for the gap after observation idx are
                # stored in the column of observation idx.
                cols.add(idx)
    return cols


def _lattice_columns_info(matcher):
    """Per lattice column: the set of node labels that occur in any state,
    and the first column in which approximate pruning delayed a state."""
    nb_cols = len(matcher.path)
    col_nodes = [set() for _ in range(nb_cols)]
    first_pruned = None
    for obs_idx, col in matcher.lattice.items():
        if obs_idx >= nb_cols:
            continue
        for layer in col.o:
            for m in layer.values():
                col_nodes[obs_idx].update(m.nodes)
                if m.delayed > 0 and (first_pruned is None or obs_idx < first_pruned):
                    first_pruned = obs_idx
    return col_nodes, first_pruned


def _earliest_affected_obs(matcher, map_new, diff, report):
    """Find the earliest observation index whose lattice column can be
    influenced by the map changes. Returns None if nothing is affected."""
    path = matcher.path
    col_nodes, first_pruned = _lattice_columns_info(matcher)
    max_dist = matcher.max_dist
    max_dist_init = matcher.max_dist_init
    k_star = None

    def claim(col, msg):
        nonlocal k_star
        if col is not None and (k_star is None or col < k_star):
            k_star = col
        report.evidence.append(msg)

    # Removed edges: only relevant if one of their nodes occurs in the old
    # lattice. A removal cannot create new states, it can only invalidate
    # states or transitions that were actually considered.
    for edge in sorted(diff.removed, key=str):
        node_a, node_b = edge
        cols = [idx for idx in range(len(path))
                if node_a in col_nodes[idx] or node_b in col_nodes[idx]]
        if cols:
            claim(min(cols),
                  f"Removed edge {edge} touches node(s) present in lattice column {min(cols)}; "
                  f"re-compare routes from that observation on.")
        else:
            report.evidence.append(
                f"Removed edge {edge} never occurred as candidate or transition; no influence.")

    # Added edges: a new edge can create a route that was impossible before,
    # even if it does not occur in the old result. It can only be relevant
    # where it can be reached by the matching process. A state can only be
    # live in the lattice column of an observation (or observation segment)
    # that is within max_dist of it, and it can only be reached through the
    # graph from states that are themselves reached in an earlier or the
    # same column (or as a start state in column 0).
    edges_new = _edges_of(map_new)
    geo_bound = not np.isinf(max_dist)
    geo_cols = {}  # edge -> columns in which the edge can host live states
    for edge, (p1, p2) in edges_new.items():
        if geo_bound:
            geo_cols[edge] = _obs_columns_within_dist(map_new, path, p1, p2, max_dist)
        else:
            # No distance bound: any column can host live states
            geo_cols[edge] = set(range(len(path)))
    node_col = {}  # node -> earliest column in which it is reached
    for idx in range(len(path)):
        for node in col_nodes[idx]:
            if node not in node_col or idx < node_col[node]:
                node_col[node] = idx
    marked = {}  # added edge -> earliest column in which it can be entered

    def reach_via(edge, from_col):
        cols = [c for c in geo_cols[edge] if c >= from_col]
        return min(cols) if cols else None

    thr_start = min(max_dist, max_dist_init)

    def can_be_start(edge):
        # Start states do not require connectivity, only closeness to the
        # first observation
        if np.isinf(thr_start):
            return True
        p1, p2 = edges_new[edge]
        dist, _, _ = map_new.distance_point_to_segment(path[0][:2], p1, p2)
        return dist <= thr_start

    changed = True
    while changed:
        changed = False
        for edge in diff.added:
            cols = set()
            if can_be_start(edge):
                cols.add(0)
            for node in edge:
                if node in node_col:
                    col = reach_via(edge, node_col[node])
                    if col is not None:
                        cols.add(col)
            if cols:
                col = min(cols)
                if edge not in marked or col < marked[edge]:
                    marked[edge] = col
                    changed = True
                for node in edge:
                    if node not in node_col or col < node_col[node]:
                        node_col[node] = col
                        changed = True
        # Propagate reachability over unchanged edges within the columns in
        # which they can host live states
        for edge, cols_e in geo_cols.items():
            if edge in diff.added or not cols_e:
                continue
            node_a, node_b = edge
            for src, dst in ((node_a, node_b), (node_b, node_a)):
                if src not in node_col:
                    continue
                col = reach_via(edge, node_col[src])
                if col is not None and (dst not in node_col or col < node_col[dst]):
                    node_col[dst] = col
                    changed = True
    for edge, col in sorted(marked.items(), key=lambda kv: (kv[1], str(kv[0]))):
        claim(col, f"Added edge {edge} can create a newly reachable route from observation "
                   f"{col} on; re-compare routes from that observation on "
                   f"(absence in the old result does not prove irrelevance).")
    if not marked:
        for edge in sorted(diff.added, key=str):
            report.evidence.append(
                f"Added edge {edge} is never reached by candidates or transitions; no influence.")

    # Approximate pruning: if the cached lattice was pruned and no distance
    # bound is available, absence of a node in the cache cannot be proven.
    # Recompute that part for real with the (new) parameters.
    if diff.added and first_pruned is not None and not geo_bound:
        col = first_pruned + 1
        if k_star is None or col < k_star:
            k_star = col
        report.pruning_recompute = True
        report.evidence.append(
            f"Cached pruning at observation {first_pruned} makes the reuse judgment "
            f"unprovable; recomputing from observation {col} with the new parameters.")
    return k_star


def rematch(matcher_old, map_new, changed_edges=None, unique=False, tqdm=None,
            **matcher_overrides):
    """Re-open a previous matching on an updated map, reusing the parts that
    are provably not influenced by the map changes.

    The previously emitted trajectory remains available on ``matcher_old``
    (e.g. via :func:`match_record`); it is not modified.

    :param matcher_old: Matcher that was run on the old map version.
    :param map_new: New map version.
    :param changed_edges: Optional iterable of (label1, label2) edges that
        changed (e.g. from a road opening permit). If not given, the
        difference between the two maps is computed.
    :param unique: See :meth:`BaseMatcher.match`.
    :param tqdm: See :meth:`BaseMatcher.match`.
    :param matcher_overrides: Matcher parameters that override the original
        ones for the recomputed part (e.g. a new max_lattice_width when
        cached pruning made a reuse judgment unprovable).
    :return: Tuple of (node path, index of last matched observation, RematchReport)
    """
    report = RematchReport()
    path = matcher_old.path
    if path is None or matcher_old.lattice is None:
        raise ValueError("The old matcher has no previous matching, run match() first")
    if changed_edges is None:
        diff = diff_maps(matcher_old.map, map_new)
    else:
        diff = classify_changes(changed_edges, matcher_old.map, map_new)
    report.diff = diff
    if diff.is_empty():
        report.fully_reused = True
        report.evidence.append("No edge changes between the two map versions; reuse everything.")
        return matcher_old.node_path, _last_matched_idx(matcher_old), report

    k_star = _earliest_affected_obs(matcher_old, map_new, diff, report)
    if k_star is None:
        report.fully_reused = True
        report.evidence.append("No observation is affected by the map changes; "
                               "reuse the previous result for this collection batch.")
        return matcher_old.node_path, _last_matched_idx(matcher_old), report

    report.earliest_affected_obs = k_star
    report.recomputed_from = k_star
    report.evidence.append(f"Reusing lattice columns of observations 0..{k_star - 1}"
                           + (" (none)" if k_star == 0 else "")
                           + f", recomputing from observation {k_star} on the new map.")

    params = _matcher_params(matcher_old)
    params.update(matcher_overrides)
    matcher_new = matcher_old.__class__(map_new, **params)

    iface_col = matcher_old.lattice.get(k_star - 1)
    if k_star == 0 or iface_col is None or len(iface_col.o) == 0:
        node_path, last_idx = matcher_new.match(path, unique=unique, tqdm=tqdm)
        return node_path, last_idx, report

    # Reuse the provably unaffected prefix of the old lattice and continue
    # the same dynamic program on the new map from observation k_star.
    lattice = {}
    for obs_idx in range(0, k_star - 1):
        lattice[obs_idx] = matcher_old.lattice[obs_idx]
    # The interface column is recomputed for its non-emitting layers; its
    # emitting layer is final, copy it so the old matching stays intact.
    iface = LatticeColumn(k_star - 1)
    layer0 = {}
    for key, m in matcher_old.lattice[k_star - 1].o[0].items():
        m_copy = copy.copy(m)
        m_copy.matcher = matcher_new
        layer0[key] = m_copy
    iface.o.append(layer0)
    lattice[k_star - 1] = iface
    for obs_idx in range(k_star, len(path)):
        lattice[obs_idx] = LatticeColumn(obs_idx)
    matcher_new.path = path
    matcher_new.lattice = lattice
    matcher_new.expand_now = 0
    matcher_new.early_stop_idx = None
    iterator = range(k_star, len(path))
    if tqdm:
        iterator = tqdm(iterator)
    for obs_idx in iterator:
        if not matcher_new._match_observation(obs_idx):
            break
    node_path, last_idx = matcher_new._match_finalize(unique)
    return node_path, last_idx, report


def _last_matched_idx(matcher):
    if matcher.early_stop_idx is not None:
        return max(matcher.early_stop_idx - 1, 0)
    return len(matcher.path) - 1
