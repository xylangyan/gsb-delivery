.. _planning-module:

================
planning module
================

The planning module turns a collection sheet (采集单) into a robust,
contingent schedule of GBIF occurrence download requests.  It works fully
offline: every package lists the occurrence rows it is expected to return, so
quota accounting never needs a network round-trip.  Requests produced by the
planner can be handed straight to ``occurrences.download``.

Example usage::

    from pygbif.planning import CollectionSheet, HarvestPlanner, Ledger

    sheet = CollectionSheet.load("sheet.json")
    planner = HarvestPlanner(sheet)
    plan = planner.solve()

    for request in plan.next_requests:
        args = request.download_args()
        occ.download(args["predicate"], format=args["format"])

Rules enforced by the planner
=============================

* A request is issued only when messages already received authorise it.  A
  station's review unlocks its post-review packages on the review day; a
  package that is valid before review may be issued at any time before the
  review.
* Pending replies are quantified over.  Every possible reply that can still
  arrive must leave a continuation that meets all remaining deadlines within
  the request and row quotas.
* A shared package is requested once and can supply several stations.  Every
  returned row is billed; overlapping rows returned by two packages are billed
  twice.
* Stations joined by a review announcement always share one outcome.  The
  announcement is a single review group, not a per-station choice.
* A package that has been issued never appears in a later ``next_requests``
  list, even though it still counts toward requirements it covers.
* Objectives are lexicographic: first the worst-case total number of requests,
  then the worst-case total number of billed rows.

Scenario decomposition
======================

Stations are connected when an announcement joins them or when one package can
supply both.  The planner solves each connected component separately, so a
24-station monthly sheet with independent stations never expands the full
``2**24`` reply product.  ``ScenarioSpace`` exposes the grouping::

    from pygbif.planning.scenarios import ScenarioSpace

    space = ScenarioSpace(sheet)
    space.summary()["components"]

A single component that is still too large raises ``TooManyScenarios`` rather
than silently truncating.

Ledger and hand-off
===================

``Ledger`` records issued packages, actual billed rows, revealed replies, and
the current day.  Passing it to ``HarvestPlanner.solve(ledger=...)`` resumes
the plan; the ledger reduces the remaining quotas and excludes issued packages
from new requests while keeping them available for coverage::

    ledger = Ledger(sheet_name=sheet.name)
    for request in plan.next_requests:
        ledger.record_request(request)
    ledger.advance(8)
    ledger.reveal("st-03", "north", 8)

    next_plan = HarvestPlanner(sheet).solve(ledger=ledger)
    next_plan.next_requests

``ledger.handoff(sheet, planner)`` returns a JSON snapshot with the ledger,
the revealed conditions, the still-unresolved stations, and the next
requests the following shift can issue.

Infeasibility
=============

When no contingent policy can meet every deadline, ``Plan.feasible`` is
``False`` and ``Plan.diagnostics`` names the binding constraint (a deadline,
a day cap, or a batch quota).  ``next_requests`` is empty: the planner never
issues a request that would leave some permitted reply stranded.

Command line
============

::

    python -m pygbif.planning.cli check sheet.json
    python -m pygbif.planning.cli scenarios sheet.json
    python -m pygbif.planning.cli plan sheet.json --ledger ledger.json
    python -m pygbif.planning.cli handoff sheet.json --ledger ledger.json

Collection sheet schema
=======================

``stations``
    ``id``, ``outcomes`` (default ``["north", "south"]``), ``review_day``,
    ``pre_packages``, ``post_packages`` (outcome -> package ids), and
    ``requirements``.  Each requirement has ``rows`` (occurrence ids or
    suffixes), ``field`` (for example ``occurrenceID`` or
    ``decimalLatitude``), ``deadline``, an optional ``outcomes`` filter, and a
    ``label``.
``packages``
    ``id``, ``predicate`` (an ``occurrences.download`` predicate),
    ``format`` (``DWCA``, ``SIMPLE_CSV``, ...), ``rows``, ``fields``,
    ``stations``, ``pre_stations``, ``release`` (station -> outcomes), and an
    optional ``estimated_rows``.  When ``estimated_rows`` is absent the billed
    cost is ``len(rows)``.
``quotas``
    ``max_requests``, ``max_rows``, ``max_requests_per_day`` (day -> cap), and
    ``default_per_day``.
``announcements``
    ``id``, ``stations``, optional ``note``.  All listed stations share one
    review outcome.
``known_replies`` / ``issued`` / ``current_day`` / ``horizon``
    Resume state.  It is normally supplied by a ``Ledger`` rather than
    written by hand.

A predicate that matches a set of occurrence ids uses::

    {"type": "in", "key": "OCCURRENCE_ID", "values": ["obs-1", "obs-4"]}

Worked example
==============

``demos/planning/two_slot_sheet.json`` is the two-slot batch.  With no reply
yet, the first request is ``H`` (2 rows); the northern continuation is
``H + N`` and the southern continuation is ``H + S``, both 5 rows.  With a
known northern reply the first request is ``A``; with a known southern reply
it is ``B``.  ``demos/planning/monthly_sheet.json`` is a 24-station sheet whose
full reply product is ``2**22`` scenarios but whose largest component has only
2.
