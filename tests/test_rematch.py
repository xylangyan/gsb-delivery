#!/usr/bin/env python3
# encoding: utf-8
"""
tests.test_rematch
~~~~~~~~~~~~~~~~~~

Re-open previously matched trajectories on an updated map (e.g. after a
late road opening permit), reusing the parts that are provably not
influenced by the map changes.

:author: Wannes Meert
:copyright: Copyright 2015-2021 DTAI, KU Leuven and Sirris.
:license: Apache License, Version 2.0, see LICENSE for details.
"""
import sys
import os
import logging

try:
    import leuvenmapmatching as mm
except ImportError:
    sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))
    import leuvenmapmatching as mm
from leuvenmapmatching.matcher.distance import DistanceMatcher
from leuvenmapmatching.matcher.rematch import (
    rematch, match_record, diff_maps, classify_changes, MapDiff)
from leuvenmapmatching.map.inmem import InMemMap


logger = mm.logger
directory = None


def setup_permit_maps(north_y=1.0, south_y=-3.0):
    """Two GPS fixes, west and east of a block. In between is an unobserved
    corridor with a northern and a southern route. The northern route misses
    one permitted segment (N1-N2) in the old map. The first fork (F) of the
    northern route lies before the western observation."""
    graph_old = {
        "F":  ((-2, 0), ["W", "N1", "S1"]),
        "W":  ((0, 0), ["F"]),
        "N1": ((-2, north_y), ["F"]),
        "N2": ((5, north_y), ["N3"]),
        "N3": ((10, north_y), ["N2", "E"]),
        "S1": ((-2, south_y), ["F", "S2"]),
        "S2": ((5, south_y), ["S1", "S3"]),
        "S3": ((10, south_y), ["S2", "E"]),
        "E":  ((10, 0), ["N3", "S3"]),
    }
    graph_new = {
        "F":  ((-2, 0), ["W", "N1", "S1"]),
        "W":  ((0, 0), ["F"]),
        "N1": ((-2, north_y), ["F", "N2"]),
        "N2": ((5, north_y), ["N1", "N3"]),
        "N3": ((10, north_y), ["N2", "E"]),
        "S1": ((-2, south_y), ["F", "S2"]),
        "S2": ((5, south_y), ["S1", "S3"]),
        "S3": ((10, south_y), ["S2", "E"]),
        "E":  ((10, 0), ["N3", "S3"]),
    }
    map_old = InMemMap("permit_old", graph=graph_old, use_latlon=False)
    map_new = InMemMap("permit_new", graph=graph_new, use_latlon=False)
    return map_old, map_new


def setup_tie_maps():
    """Two equally long, symmetric routes between the western and eastern
    observation. A permit opens an edge in a different, far-away block that
    candidates and transitions never reach."""
    graph_old = {
        "A":  ((0, 0), ["N1", "S1"]),
        "N1": ((5, 1), ["A", "N2"]),
        "N2": ((10, 1), ["N1", "B"]),
        "S1": ((5, -1), ["A", "S2"]),
        "S2": ((10, -1), ["S1", "B"]),
        "B":  ((15, 0), ["N2", "S2"]),
        "X1": ((100, 100), ["X2"]),
        "X2": ((105, 100), ["X1"]),
    }
    graph_new = {
        "A":  ((0, 0), ["N1", "S1"]),
        "N1": ((5, 1), ["A", "N2"]),
        "N2": ((10, 1), ["N1", "B"]),
        "S1": ((5, -1), ["A", "S2"]),
        "S2": ((10, -1), ["S1", "B"]),
        "B":  ((15, 0), ["N2", "S2"]),
        "X1": ((100, 100), ["X2"]),
        "X2": ((105, 100), ["X1", "X3"]),
        "X3": ((105, 105), ["X2"]),
    }
    map_old = InMemMap("tie_old", graph=graph_old, use_latlon=False)
    map_new = InMemMap("tie_new", graph=graph_new, use_latlon=False)
    return map_old, map_new


def fresh_run(map_con, path, **kwargs):
    params = dict(max_dist_init=2, max_dist=6, obs_noise=1, non_emitting_states=True)
    params.update(kwargs)
    matcher = DistanceMatcher(map_con, **params)
    matcher.match(path, unique=True)
    return matcher


def fresh_run_walk(map_con, path, **kwargs):
    # restrained_ne would skip the non-emitting walk here because the
    # projections of the stay-states collapse to the shared node (d_s=0)
    kwargs["restrained_ne"] = False
    return fresh_run(map_con, path, **kwargs)


def test_permit_opens_northern_route():
    """The permit connects the northern route. Even though every edge of the
    old (southern) route is unchanged, northern and southern routes must be
    re-compared from the first fork (before the western observation), not
    patched from the coordinates of the opened segment."""
    map_old, map_new = setup_permit_maps()
    path = [(0, 0.1), (10, 0.1)]
    matcher_old = fresh_run(map_old, path)
    nodes_old = matcher_old.path_pred_onlynodes
    assert "S1" in nodes_old and "N2" not in nodes_old, \
        f"Old matching should follow the southern route: {nodes_old}"

    node_path, last_idx, report = rematch(matcher_old, map_new)

    # The fork of the northern route is before the western observation, so
    # the re-comparison starts at the first observation.
    assert report.earliest_affected_obs == 0, report.evidence
    assert not report.fully_reused
    # Equal to a fresh rerun on the new map
    matcher_new = fresh_run(map_new, path)
    assert node_path == matcher_new.node_path, f"{node_path} != {matcher_new.node_path}"
    nodes_new = matcher_new.path_pred_onlynodes
    assert "N2" in nodes_new and "S2" not in nodes_new, \
        f"New matching should follow the opened northern route: {nodes_new}"
    # The old matching is still queryable on the old map
    assert matcher_old.path_pred_onlynodes == nodes_old
    assert matcher_old.map is map_old


def test_permit_extra_observation_near_north():
    """With an extra fix close to the northern road, the northern route can
    score higher even though the southern route is shorter."""
    map_old, map_new = setup_permit_maps(north_y=3.0, south_y=-2.5)
    path = [(0, 0.1), (5, 2.9), (10, 0.1)]
    matcher_old = fresh_run_walk(map_old, path)
    nodes_old = matcher_old.path_pred_onlynodes
    assert "S2" in nodes_old, f"Old matching should follow the southern route: {nodes_old}"

    node_path, _, report = rematch(matcher_old, map_new)

    matcher_new = fresh_run_walk(map_new, path)
    assert node_path == matcher_new.node_path, f"{node_path} != {matcher_new.node_path}"
    nodes_new = matcher_new.path_pred_onlynodes
    assert "N2" in nodes_new, f"New matching should follow the northern route: {nodes_new}"
    assert report.earliest_affected_obs == 0, report.evidence


def test_permit_in_other_block_is_reused():
    """A permit that only touches a different block, where candidates and
    transitions never go, allows to reuse the previous result directly.
    Tied routes are selected in the original edge order of the input, equal
    to a fresh rerun on the new map."""
    map_old, map_new = setup_tie_maps()
    path = [(0, 0.05), (15, 0.05)]
    matcher_old = fresh_run(map_old, path)
    nodes_old = matcher_old.path_pred_onlynodes

    node_path, last_idx, report = rematch(matcher_old, map_new)

    assert report.fully_reused, report.evidence
    assert report.earliest_affected_obs is None
    assert node_path == matcher_old.node_path
    # Ties are broken as in a fresh rerun on the new map (original edge order)
    matcher_new = fresh_run(map_new, path)
    assert node_path == matcher_new.node_path, f"{node_path} != {matcher_new.node_path}"
    assert matcher_new.path_pred_onlynodes == nodes_old
    # The northern route is first in the input edge order
    assert "N1" in nodes_old and "S1" not in nodes_old, nodes_old


def test_permit_explicit_changed_edges():
    """The road opening permit can be passed explicitly instead of diffing
    the maps."""
    map_old, map_new = setup_tie_maps()
    path = [(0, 0.05), (15, 0.05)]
    matcher_old = fresh_run(map_old, path)

    _, _, report = rematch(matcher_old, map_new, changed_edges=[("X2", "X3")])
    assert report.fully_reused, report.evidence

    map_old2, map_new2 = setup_permit_maps()
    matcher_old2 = fresh_run(map_old2, [(0, 0.1), (10, 0.1)])
    node_path, _, report2 = rematch(matcher_old2, map_new2, changed_edges=[("N1", "N2")])
    assert report2.earliest_affected_obs == 0, report2.evidence
    matcher_new2 = fresh_run(map_new2, [(0, 0.1), (10, 0.1)])
    assert node_path == matcher_new2.node_path


def test_permit_mid_path_partial_reuse():
    """A permit that only affects a later gap reuses the provably unaffected
    prefix of the lattice and recomputes from the first affected
    observation."""
    graph_old = {
        "W":  ((0, 0), ["M"]),
        "M":  ((10, 0), ["W", "J"]),
        "J":  ((20, 0), ["M", "E", "N1"]),
        "N1": ((20, 0.5), ["J"]),
        "N2": ((30, 0.5), ["E"]),
        "E":  ((30, 0), ["J", "N2"]),
    }
    graph_new = {
        "W":  ((0, 0), ["M"]),
        "M":  ((10, 0), ["W", "J"]),
        "J":  ((20, 0), ["M", "E", "N1"]),
        "N1": ((20, 0.5), ["J", "N2"]),
        "N2": ((30, 0.5), ["N1", "E"]),
        "E":  ((30, 0), ["J", "N2"]),
    }
    map_old = InMemMap("mid_old", graph=graph_old, use_latlon=False)
    map_new = InMemMap("mid_new", graph=graph_new, use_latlon=False)
    path = [(0, 0.1), (10, 0.1), (30, 1.5)]
    matcher_old = fresh_run(map_old, path)
    nodes_old = matcher_old.path_pred_onlynodes
    record_old = match_record(matcher_old)

    node_path, _, report = rematch(matcher_old, map_new)

    # Only the gap after the second observation can reach the opened segment
    assert report.earliest_affected_obs == 1, report.evidence
    # Equal to a fresh rerun on the new map
    matcher_new = fresh_run(map_new, path)
    assert node_path == matcher_new.node_path, f"{node_path} != {matcher_new.node_path}"
    assert "N1" in matcher_new.path_pred_onlynodes, matcher_new.path_pred_onlynodes
    # The old matching is untouched
    assert matcher_old.path_pred_onlynodes == nodes_old
    assert match_record(matcher_old) == record_old


def test_removed_edge():
    """Removing the permitted segment again sends the matching back to the
    southern route."""
    map_old, map_new = setup_permit_maps()
    # Old situation: permit already processed, northern route open
    path = [(0, 0.1), (10, 0.1)]
    matcher_old = fresh_run(map_new, path)
    assert "N2" in matcher_old.path_pred_onlynodes

    node_path, _, report = rematch(matcher_old, map_old)

    assert report.earliest_affected_obs == 0, report.evidence
    matcher_fresh = fresh_run(map_old, path)
    assert node_path == matcher_fresh.node_path
    assert "S2" in matcher_fresh.path_pred_onlynodes


def test_match_record_times():
    """On a previous trajectory one can query the matched edges and the
    original observation times. Segments without a fix only get the time
    range proven by the surrounding observations."""
    map_old, _ = setup_permit_maps()
    path = [(0, 0.1, 100.0), (10, 0.1, 160.0)]
    matcher = fresh_run(map_old, path)
    record = match_record(matcher)
    assert len(record) > 0
    assert all(e.edge[0] is not None for e in record)
    emitting = [e for e in record if e.emitting]
    nonemitting = [e for e in record if not e.emitting]
    assert len(nonemitting) > 0, "Expected non-emitting states in the unobserved corridor"
    for e in emitting:
        assert e.time in (100.0, 160.0), e
    for e in nonemitting:
        # No passage time is fabricated, only the proven range
        assert e.time is None, e
        assert e.time_range == (100.0, 160.0), e


def test_pruning_fallback():
    """If cached approximate pruning makes a reuse judgment unprovable (no
    distance bound to prove non-reachability), that part is recomputed for
    real with the new parameters."""
    map_old, map_new = setup_tie_maps()
    path = [(0, 0.05), (15, 0.05)]
    matcher_old = fresh_run(map_old, path, max_dist=None, max_lattice_width=1)
    pruned = any(m.delayed > 0
                 for col in matcher_old.lattice.values()
                 for layer in col.o for m in layer.values())
    assert pruned, "Expected the cached lattice to contain pruned (delayed) states"

    node_path, _, report = rematch(matcher_old, map_new, max_lattice_width=10)

    assert report.pruning_recompute, report.evidence
    assert not report.fully_reused
    assert report.earliest_affected_obs is not None
    # Recomputed with the new parameters, equal to a fresh rerun with them
    matcher_new = fresh_run(map_new, path, max_dist=None, max_lattice_width=10)
    assert node_path == matcher_new.node_path, f"{node_path} != {matcher_new.node_path}"


def test_no_changes_reuses_everything():
    map_old, _ = setup_permit_maps()
    path = [(0, 0.1), (10, 0.1)]
    matcher_old = fresh_run(map_old, path)
    node_path, last_idx, report = rematch(matcher_old, matcher_old.map)
    assert report.fully_reused
    assert node_path == matcher_old.node_path
    assert last_idx == len(path) - 1


def test_diff_maps():
    map_old, map_new = setup_permit_maps()
    diff = diff_maps(map_old, map_new)
    assert diff.added == {("N1", "N2"), ("N2", "N1")}, diff
    assert diff.removed == set(), diff
    diff2 = classify_changes([("N1", "N2")], map_old, map_new)
    assert diff2.added == {("N1", "N2")}
    diff3 = diff_maps(map_old, map_old)
    assert diff3.is_empty()


def test_old_trajectory_reopens_on_old_map():
    """The previously emitted trajectory can still be re-run on the old map
    after the rematch."""
    map_old, map_new = setup_permit_maps()
    path = [(0, 0.1), (10, 0.1)]
    matcher_old = fresh_run(map_old, path)
    nodes_old = matcher_old.path_pred_onlynodes
    rematch(matcher_old, map_new)
    # Old matcher is untouched and can be re-opened on the old map
    assert matcher_old.path_pred_onlynodes == nodes_old
    matcher_old.match(path, unique=True)
    assert matcher_old.path_pred_onlynodes == nodes_old


if __name__ == "__main__":
    logger.setLevel(logging.DEBUG)
    test_permit_opens_northern_route()
    test_permit_extra_observation_near_north()
    test_permit_in_other_block_is_reused()
    test_permit_explicit_changed_edges()
    test_removed_edge()
    test_match_record_times()
    test_pruning_fallback()
    test_no_changes_reuses_everything()
    test_diff_maps()
    test_old_trajectory_reopens_on_old_map()
    print("All tests passed")
