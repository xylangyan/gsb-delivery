=====
Usage
=====

To use partridge in a project::

    import partridge

Joint boarding/alighting opportunities
--------------------------------------

A frequency-based trip only declares a headway; partridge materializes the
real vehicles and pairs the origin and destination stop events that occur on
the *same* trip. The minimum and maximum therefore describe one consistent,
replayable set of vehicles rather than two independent per-stop counts.

Post-midnight trips (e.g. ``25:30:00``) keep the service day that started them
and retain their original GTFS seconds, so a vehicle can reach a downstream
stop after the last origin departure::

    import datetime
    import partridge as ptg

    day = datetime.date(2025, 6, 2)
    result = ptg.read_connection_range(
        "path/to/gtfs", "STOP_O", "STOP_D", day
    )
    result.minimum, result.maximum
    result.evidence  # Connection rows: trip, departure, arrival, frequency

Supplemental paper observations (tickets) can be reconciled against the feed.
When evidence contradicts the real trips, the cheapest reviewable set is
retracted; the original feed and every historical reconciliation remain
queryable::

    ticket = ptg.SupplementalTicket(
        ticket_id="TK1",
        stop_id="STOP_O",
        observation_type="absent",  # present | absent | combined
        effective_date=day,
        review_cost=2.0,
    )
    plan = ptg.reconcile_tickets(result, [ticket])
    plan.retracted, plan.total_review_cost, plan.connection_range

Feeds are loaded once and ranges are cached, so a batch of ticket reviews over
a small, related group of stations re-reads almost nothing from disk::

    ptg.last_connection_read_cost()      # bytes of the last call + cumulative
    ptg.estimate_naive_review_cost(path, len(tickets))  # full re-review baseline
    ptg.reconciliation_history()         # prior results
    ptg.invalidate_connection_cache()    # reset the caches and history
