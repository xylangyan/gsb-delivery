Rematching after map updates
============================

When the map is updated after trajectories have already been matched (for
example, a road opening permit that arrives late), previously emitted
trajectories can be re-opened on the new map version without recomputing
everything. The parts of the matching that are provably not influenced by
the map changes are reused; only the affected part is matched again on the
new map.

Note that an edge that does *not* occur in the previous result can still
be relevant: a newly opened edge can create a route that scores better
than the previously matched one. Routes are therefore re-compared from the
first observation whose candidate states or transitions can reach the
change, and not patched from the coordinates of the changed segment.

.. code-block:: python

    from leuvenmapmatching.matcher.distance import DistanceMatcher
    from leuvenmapmatching.matcher.rematch import rematch, match_record

    # Original matching on the old map version
    matcher_old = DistanceMatcher(map_old, max_dist_init=2, max_dist=6,
                                  obs_noise=1, non_emitting_states=True)
    matcher_old.match(path, unique=True)

    # Re-open on the new map version after a road opening permit
    node_path, last_idx, report = rematch(matcher_old, map_new)
    # Or pass the permit explicitly instead of diffing the maps:
    # rematch(matcher_old, map_new, changed_edges=[("N1", "N2")])

    print(report.earliest_affected_obs)  # first affected observation (None: reuse all)
    print(report.fully_reused)           # nothing recomputed
    print(report.evidence)               # what was reused / re-compared and why

The result is equal to a fresh rerun of the matcher on the new map,
including the tie-breaking by the original edge order of the input. The
old matcher is not modified, so previously emitted trajectories can still
be queried and re-run on the old map.

Querying a previous trajectory
------------------------------

The matched edges and the original observation times remain available for
a previous matching. Road segments without a positioning point
(non-emitting states) are only annotated with the time range that is
proven by the surrounding observations; no passage times are fabricated.

.. code-block:: python

    for entry in match_record(matcher_old):
        if entry.emitting:
            print(entry.edge, "observed at", entry.time)
        else:
            print(entry.edge, "passed between", entry.time_range)

Approximate pruning
-------------------

The original single ``match`` call and the approximate pruning parameter
(``max_lattice_width``) keep working as before. If the cached lattice was
pruned and no distance bound is available to prove that a change is
unreachable, the reuse judgment is unprovable: that part is then
recomputed for real, optionally with new matcher parameters passed to
:func:`rematch` (e.g. ``rematch(matcher_old, map_new, max_lattice_width=10)``).
