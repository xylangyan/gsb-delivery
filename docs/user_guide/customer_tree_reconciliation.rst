Customer tree reconciliation
=============================

The :mod:`simple_salesforce.reconcile` module turns the two Salesforce export
trips (customer pages and after-sales order pages) into a versioned,
coverage-aware customer tree.  It is built for the office reconciliation
workflow where pages arrive late and sub-orders move between customers during
a parent-customer catalog revamp.

The module is standard-library only; the live Salesforce path keeps using
``Salesforce.query_all_iter`` for the daily single stream.

Core ideas
----------

* A :class:`~simple_salesforce.reconcile.PageManifest` carries the supply-side
  ``version`` of a page, its :class:`~simple_salesforce.reconcile.FetchInterval`
  (the per-page fetch interval) and the ``covered_scopes`` (the original
  association ranges the page covers).  A
  :class:`~simple_salesforce.reconcile.SourcePage` pairs the manifest with the
  raw rows actually read.
* Pages are only visible to a reconciliation after they have actually been
  received (``received_at`` and receipt order).  Manifests of pages that have
  not arrived yet only explain coverage gaps.
* Customer identity is the pair ``(catalog domain, source association
  number)`` (:class:`~simple_salesforce.reconcile.CustomerKey`).  A shared
  business name never merges identities: customer ``12`` in the old and new
  domains, or an order re-attached to a same-name/different-number object,
  stay distinct.
* Absence from a later page is evidence only when that page's covered scopes
  include the order's last association scope.  Absence never proves
  completion; completion requires a positive completed status/date record.
* Each confirmed
  :class:`~simple_salesforce.reconcile.WarehouseRelation` carries a
  :class:`~simple_salesforce.reconcile.Provenance` back to the original page
  version, interval, covered scopes and source association numbers, and can be
  read back through a :class:`~simple_salesforce.reconcile.SourceReader`.
* Day trees are bitemporal: page intervals bound each binding episode, so a
  late new-catalog page cannot re-attach an order to a new version for a
  historical day.  :meth:`~simple_salesforce.reconcile.Reconciler.publish_day`
  freezes an immutable publication.

The four confirmable outcomes for an affected order are
``old_binding`` (旧绑定), ``new_binding`` (新绑定), ``completed``
(确已完结) and ``pending_backfill`` (仍待补).

Quick start with the bundled scenario
-------------------------------------

The module ships a deterministic scenario that encodes the brief: customer
``12`` exists under both domains with the same business name, one maintenance
order is confirmed completed and leaves the old catalog, another is
transferred to a same-name/different-number customer, and a third order waits
for a page that has not been received.

.. code-block:: python

    from simple_salesforce.reconcile import (
        build_canonical_reconciler, CANONICAL_DAY,
        AFFECTED_SCOPES, AFFECTED_ORDER_IDS,
    )

    reconciler = build_canonical_reconciler()
    report = reconciler.reconcile_day(
        CANONICAL_DAY,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )

    print([b.order_number for b in report.old_bindings])
    print([b.order_number for b in report.new_bindings])
    print([c.order_id for c in report.completed])
    print([p.order_id for p in report.pending_backfill])

Run the staged walkthrough and read-back checks with:

.. code-block:: bash

    python -m simple_salesforce.reconcile demo
    python -m simple_salesforce.reconcile json

Using your own pages
--------------------

Build :class:`~simple_salesforce.reconcile.SourcePage` objects from the export
files (or from the supply-side manifest) and ingest them in actual receipt
order:

.. code-block:: python

    from datetime import date
    from simple_salesforce.reconcile import (
        Reconciler, SourcePage, PageManifest, FetchInterval, Trip,
    )

    reconciler = Reconciler()
    reconciler.ingest_page(
        SourcePage(
            manifest=PageManifest(
                page_id="ORD-OLD-P1",
                trip=Trip.ORDER_PAGES.value,
                version="ORDER-CAT-OLD-v1",
                page_sequence=1,
                domain="OLD",
                catalog_phase="old",
                interval=FetchInterval(date(2026, 11, 1), date(2026, 11, 17)),
                covered_scopes=("OLD::12",),
                source_object="AfterSalesOrder",
            ),
            records=[...],
        ),
        received_at="2026-11-18T07:30:00",
    )

    report = reconciler.reconcile_day(date(2026, 11, 20))

A receipt cutoff replays what the office had actually received at a run:

.. code-block:: python

    report = reconciler.reconcile_day(
        date(2026, 11, 20), receipt_cutoff="2026-11-20T18:00:00"
    )

Read every warehouse-able relationship back to its source row:

.. code-block:: python

    from simple_salesforce.reconcile import verify_relation_readback

    reader = reconciler.source_reader()  # InMemorySourceReader over ingested rows
    for relation in report.tree.relations():
        result = verify_relation_readback(relation, reader)
        assert result.ok

For a live org use :class:`~simple_salesforce.reconcile.SalesforceSourceReader`
with a ``simple_salesforce.Salesforce`` client; it re-queries the source record
with ``query_all_iter``.

Daily single stream
-------------------

The daily order stream keeps the lazy ``query_all_iter`` usage:

.. code-block:: python

    from simple_salesforce.reconcile import iter_daily_stream_records

    soql = (
        "SELECT Id, OrderNumber, Status, CustomerNumber "
        "FROM AfterSalesOrder__c"
    )
    for record in iter_daily_stream_records(sf, soql):
        ...

:func:`~simple_salesforce.reconcile.build_daily_stream_pages` chunks that
iterator into manifest-backed
:class:`~simple_salesforce.reconcile.SourcePage` objects so the daily channel
participates in the same provenance and coverage model.

Testing
-------

The rule suite lives in
``simple_salesforce/tests/test_reconcile.py`` and covers the four-way
classification, the name/number identity traps, late-source cutoffs, the
no-chimera guarantee, immutable historical publications, provenance read-back
and the ``query_all_iter`` adapter.
