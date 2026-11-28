=====
Usage
=====

To use partridge in a project::

    import partridge


Purchasable journeys across feeds
---------------------------------

``partridge.itinerary`` answers a question the timetable alone cannot:
given tickets the rider may actually buy, which cross-feed journeys are
purchasable, and which arrives earliest?

**Feed and ticket model**

- ``FeedSource.load(feed_id, path, dates)`` reads a GTFS package through
  partridge and keeps the stop-name -> stop-id mapping for interchange.
- ``TicketRule(feed_id, fare_id, price, kind, transfers,
  transfer_duration)`` is scoped to one feed.  ``kind="pass"`` carries a
  number of further boardings inside a window.  Set
  ``continuation_only=True`` when a fare only continues a pass already in
  hand (for example an express that cannot be bought alone).
- ``CrossEdge(from_feed, from_fare, to_feed, to_fare, window)`` is
  declared free-transfer evidence between feeds.  It is never inferred
  from two feeds reusing the same ``fare_id``.

**Search**

::

    result = plan_journeys(
        [feed_a, feed_b],
        origin_name="Riverside",
        destination_name="Harbor",
        origin_date=date(2026, 11, 28),
        catalog=[...],
        edges=[...],
        budget=5.00,
        min_transfer=180,
    )

Times are kept as absolute seconds from the origin day.  A GTFS ``24:08``
stays ``86880``; a feed running on the next calendar day is shifted so
``00:20`` orders after it, while every leg still records its own operating
date and the feed's own ``24:08`` text.

A ride with no matching ``fare_rules`` row is recorded as
``missing-fare-evidence`` rather than treated as free.  A ride that
connects but cannot be bought (over the budget or needing a pass the
predecessor did not buy) is recorded in ``result.rejected`` with the
predecessor trip and ticket that blocked it.  Confirmed purchasable
journeys are still returned.

**Writing the slice**

::

    write_slice(result, [feed_a, feed_b], catalog, "market-slice")

This writes one reduced feed directory per source plus ``audit.json``.
Identifiers are preserved, times and dates are written back in GTFS
text form, and every chosen trip, active service id and fare row is kept,
so ``partridge.load_feed`` reads the slice back for comparison.
``extra_days`` retains service active on an alternative operating date
(for example the Sunday before a temporary cancellation).

See ``examples/two_feed_weekend.py`` for a complete runnable case.
