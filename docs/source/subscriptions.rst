.. include:: _substitutions.rst

Pagination subscriptions
========================

``Table.iterate()`` walks pages with a local offset and has no memory of what
was already received.  When several readers subscribe to the same query they
each re-request every page, and a page number returned by the service is only
meaningful together with the exact signed request and the source version it
was served from.

:mod:`pyairtable.subscriptions` provides an identity-pinned, archive-shared
pagination layer on top of a small gateway protocol.  It is designed around the
archive gateway contract:

* the **approved query** records the literal view, filter, projection and
  authority;
* each page is tied to the **actually signed request identity**;
* every page carries a **source-version receipt** and the **number of records
  actually received**;
* stable record numbers and source-page provenance are kept on every record;
* explicitly revoked original records arrive as revocation receipts, which are
  distinct from columns that are simply absent from a sparse projection.

The in-memory gateway
---------------------

:class:`~pyairtable.subscriptions.InMemoryArchiveGateway` is a deterministic
gateway for tests and simulations.  Register an
:class:`~pyairtable.subscriptions.ApprovedQuery` with ordered
:class:`~pyairtable.subscriptions.ScriptedPage` objects:

.. code-block:: python

    from pyairtable import ApprovedQuery, PageArchive, Subscription
    from pyairtable.subscriptions import InMemoryArchiveGateway, ScriptedPage

    query = ApprovedQuery.from_options(
        {
            "view": "Grid",
            "formula": "AND(Status='Active')",
            "fields": ["Name", "Age"],
            "page_size": 100,
        },
        authority="reader:alice",
    )

    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[
                    {"id": "rec001", "fields": {"Name": "Ada", "Age": 36}},
                    {"id": "rec002", "fields": {"Name": "Grace"}},
                ],
                version="v1",
                next_cursor="cursor-page-1",
            ),
            ScriptedPage(
                records=[{"id": "rec003", "fields": {"Name": "Bob", "Age": 41}}],
                version="v1",
            ),
        ],
    )

    report = Subscription(query, gateway).read_all()
    assert report.status.value == "completed"
    assert report.source_version == "v1"
    assert report.received_range.received_counts == (2, 1)

    for record in report.records:
        print(record.record_id, record.fields, record.page_number, record.source_version)

The returned :class:`~pyairtable.subscriptions.SubscriptionReport` exposes the
original ``query``, the pinned ``source_version``, every confirmed ``pages``
with their receipts, provenance-bearing ``records``, explicit
``revocations``, the true ``received_range`` and any ``pending`` remainder.

Sharing confirmed pages
-----------------------

Pass one :class:`~pyairtable.subscriptions.PageArchive` to multiple
:class:`~pyairtable.subscriptions.Subscription` objects.  Pages are cached by
``(query identity, source version, page number)`` and the signed-request
identity is used for retries and concurrent coalescing:

.. code-block:: python

    calls_before = gateway.request_count
    archive = PageArchive()

    slow = Subscription(query, gateway, archive=archive)
    slow.next_page()  # consumes page 0 at its own pace

    fast = Subscription(query, gateway, archive=archive)
    fast_report = fast.read_all()  # reuses page 0 and fetches the rest

    slow_report = slow.read_all()  # every remaining page is already archived

    # The shared pair makes one fetch per page, not one per subscriber.
    assert gateway.request_count - calls_before == 2

Identical approved queries share confirmed pages.  Two queries that only share
a literal view name but differ in ``filter``, projected ``fields`` or
``authority`` have different query identities and never borrow pages, even when
the service happens to return the same page numbers.  Pages served from a
different source version are stored under a different cache key as well.

Reliable delivery
----------------

:class:`~pyairtable.subscriptions.RetryPolicy` retries the *same*
:class:`~pyairtable.subscriptions.SignedRequest` on temporary rejections
(HTTP 429/500/502/503/504 and :class:`~pyairtable.subscriptions.TemporaryRejection`)
and disconnects (:class:`~pyairtable.subscriptions.GatewayDisconnected` and
``requests`` connection/timeout errors).  Already confirmed pages are served
from the archive, so retries and ``resume()`` after
:meth:`~pyairtable.subscriptions.Subscription.reconnect` preserve the true
receive range without duplicates.

If the source version advances mid-stream and only new-version pages remain,
the subscription does not silently mix versions.  It keeps its confirmed
old-version pages readable and stops with
:attr:`~pyairtable.subscriptions.SubscriptionStatus.PENDING_VERSION` and an
explicit :class:`~pyairtable.subscriptions.PendingState`:

.. code-block:: python

    report = subscription.read_all()
    if report.is_pending:
        print(report.pending.pinned_version, report.pending.observed_version)
        # Old confirmed content is still available in report.pages / report.records.
        report = subscription.resume(version=report.pending.observed_version)

Passing ``version`` to :meth:`~pyairtable.subscriptions.Subscription.resume`
is an explicit decision to re-pin to the new source version; calling
``resume()`` without a version leaves the remainder pending.

Projection gaps and revocations
--------------------------------

Each :class:`~pyairtable.subscriptions.ArchivedRecord` keeps exactly the
fields present in the served page together with its ``page_number``,
``page_key``, ``source_version`` and ``request_id``.  A column absent from a
sparse projection is reported by
:meth:`~pyairtable.subscriptions.ArchivedRecord.missing_columns` and has no
revocation receipt.  An explicitly revoked original record appears in
``report.revocations`` as a
:class:`~pyairtable.subscriptions.RevocationReceipt` and in
``report.revoked_records`` as a
:class:`~pyairtable.subscriptions.ArchivedRecord` with
:attr:`~pyairtable.subscriptions.RecordStatus.REVOKED`.

Custom gateways
---------------

Any object implementing the
:class:`~pyairtable.subscriptions.ArchiveGateway` protocol (``sign_request``
and ``fetch``) can back a subscription.  A plain callable
``(SignedRequest) -> mapping | GatewayPage`` is also accepted and adapted by
:class:`~pyairtable.subscriptions.CallableGateway`; plain Airtable-style list
responses (``records`` plus ``offset``) are normalised into receipts.
