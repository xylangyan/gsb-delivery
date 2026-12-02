..
  SPDX-FileCopyrightText: 2026 GSB1109-PERSONAL-59919

  SPDX-License-Identifier: Apache-2.0

Offline forensic replay of migrated cache receipts
==================================================

When a CacheControl deployment is migrated, only the surviving
``Cache-Control`` response headers, the ordered write/clear/revalidation
stream and the per-check records may remain.  The ``cachecontrol.forensics``
module reconstructs what the local cache checks could have done under the
clock offsets given by the clock-sync sheets, without ever contacting the
network or inventing responses for misses.

The model follows the current ``CacheController`` rules in this tree exactly:

* the library clock at a record is ``recorded_seconds + delta`` where
  ``delta`` is the single unknown integer-second offset shared by every
  request in one sync period of one work machine;
* freshness uses the strict comparison
  ``freshness_lifetime > current_age`` (an entry whose age exactly equals the
  lifetime is stale);
* response ``max-age`` sets the lifetime; ``Expires - Date`` and the
  permanent-redirect heuristic are fallbacks;
* a request ``max-age`` overrides the response lifetime and
  ``min-fresh`` is added to the current age;
* a request containing ``no-cache`` (or ``max-age=0``, or a ``Range``
  header) bypasses the cache lookup before any entry is loaded or deleted;
* a stale response without an ``ETag`` is purged by ``cached_request``; a
  stale response with an ``ETag`` (or ``Last-Modified``) is retained and
  ``conditional_headers`` would produce ``If-None-Match`` /
  ``If-Modified-Since`` for revalidation;
* an unparseable ``Date`` header keeps the entry for revalidation.

Every stored entity has an independent ``occurrence_id`` (its 发生号).  Two
occurrences may share the same URL and name; replay steps record exactly
which occurrence was served, purged or merged.

The canonical small sample
--------------------------

The built-in sample places one complete entity with ``Date`` seconds 100,
``Cache-Control: max-age=10`` and no ETag.  Two checks are recorded at
seconds 105 (request ``min-fresh=6``) and 112 (request ``max-age=30``), with
``delta`` in ``[-3, 3]``:

.. code-block:: text

    delta  C1 (min-fresh=6 @105)      C2 (max-age=30 @112)
    -3     hit                          hit
    -2     hit                          hit
    -1     stale_purged (10 > 10 is     miss_absent (entry was purged)
           false; no ETag -> delete)
     0..3  stale_purged                 miss_absent

The first check hits exactly when ``delta < -1`` (largest hitting delta
``-2``; first stale delta ``-1``).  From ``delta = -1`` on the controller
itself deletes the no-ETag occurrence during the first check, so the second
check cannot hit even though its request allows 30 seconds.

The two contrast variants are built in as well:

* ``--variant no-cache``: the first request carries ``no-cache``; it misses
  for every delta but bypasses the load path entirely, so the old entity is
  not deleted and the second check hits for all ``delta`` in ``[-3, 3]``;
* ``--variant etag``: the same late timing with a saved ``ETag``; on the
  stale branch the first check is ``stale_retained`` with
  ``If-None-Match`` available, and a given 304 header snapshot can be
  merged through the real ``update_cached_response`` path.  The no-ETag
  branch instead ends with ``revalidate_no_object``.

Run the demo::

    python -m cachecontrol.forensics sample --variant all
    python examples/forensic_replay.py

Evidence packages
-----------------

A package is JSON with four sections:

* ``sync_periods``: ``period_id``, ``machine`` and the inclusive integer
  ``offset_low`` / ``offset_high`` candidate interval from the clock-sync
  sheet (optional recorded-time window used to auto-assign events);
* ``occurrences``: independent entities with ``occurrence_id``, normalized
  ``url``, optional ``name``, ``status``, ``date_epoch`` (the integer Date
  coordinate, e.g. ``100``) and the surviving ``headers``;
* ``events``: ordered rows with ``seq``, ``event_id``, ``machine``,
  ``period_id``, ``recorded_at`` and ``kind``:

  - ``write`` with ``occurrence_id`` (a confirmed cache write),
  - ``clear`` with ``url`` / ``clear_scope`` and optional ``trace_id``
    (a confirmed explicit deletion trace),
  - ``check`` with ``request_headers`` and optional ``saved_result``
    (``"hit"`` for the preserved original hit receipt),
  - ``revalidate`` with ``request_headers`` (the validators actually sent)
    and optional ``result: "304"`` plus ``result_headers`` (only headers the
    stream actually preserves are applied; nothing is fabricated);
* ``deletion_traces``: preserved deletion records matched to a
  ``ref_event`` (typically the check whose controller purge produced the
  trace) or to machine/URL/recorded second.

``examples/forensic_sample_bare.json`` and
``examples/forensic_showcase_ambiguous.json`` are ready-made inputs.

Verdicts and queries
-------------------

``analyze`` classifies a specified check against all saved receipts and
deletion traces:

* ``determined`` (确定): every evidence-consistent offset assignment gives
  the same target outcome;
* ``ambiguous`` (仍可两解): admissible assignments split the target into
  different outcomes; the report returns two concrete boundary-neighbour
  replay paths (for the canonical sample, ``delta = -2`` hit and
  ``delta = -1`` stale-purge), each with a full step trace and evidence
  report proving it satisfies the saved hit receipt and every deletion
  trace;
* ``conflict`` (证据冲突): no offset assignment satisfies the receipts and
  traces; the contradictions list the first failing constraint per region.

Other entry points:

.. code-block:: bash

    # Feasible offset intervals + first branch positions for a machine
    python -m cachecontrol.forensics machine package.json WORKER-01

    # Occurrence lifecycle, same-URL/same-name siblings and intervals
    python -m cachecontrol.forensics entity package.json O-SAMPLE-1

    # First event where two concrete offsets diverge and downstream changes
    python -m cachecontrol.forensics diverge package.json WORKER-01 -2 -1

    # Cross-check every offset of a short range against the real controller
    python -m cachecontrol.forensics crosscheck package.json WORKER-01

    # Emit the built-in bare sample as a JSON package
    python -m cachecontrol.forensics init-sample sample.json

The Python API lives in :mod:`cachecontrol.forensics`; the main entry points
are :func:`~cachecontrol.forensics.replay_machine`,
:func:`~cachecontrol.forensics.analyze_check`,
:func:`~cachecontrol.forensics.machine_report`,
:func:`~cachecontrol.forensics.entity_report`,
:func:`~cachecontrol.forensics.first_divergence` and
:func:`~cachecontrol.forensics.cross_check_enumeration`.

Scale and verification
----------------------

Freshness flips are linear integer thresholds in ``delta`` (for a check at
recorded time ``t`` against Date ``d`` with lifetime ``F`` and
``min-fresh`` ``m``, the first stale offset is
``F - t + d - m``).  The partitioner collects these cut points and replays
one representative per uniform cell, so intervals of billions of seconds are
handled in milliseconds without scanning seconds.  For short ranges,
:func:`~cachecontrol.forensics.cross_check_machine` drives the real
``CacheController.cached_request`` (and ``cache_response`` /
``update_cached_response``) with a ``time.time`` clock double, real
``requests.PreparedRequest`` objects and the real msgpack serializer; the
symbolic and controller observations (outcome, cache presence, validator
headers) must agree for every offset.  ``tests/test_forensics.py`` pins the
sample table, all three verdict modes, occurrence identity, large-range
partitioning and the controller cross-check.
