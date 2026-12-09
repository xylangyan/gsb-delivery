"""
Tests for identity-pinned, archive-shared paginated subscriptions.

These tests encode the contract described in the task: identical approved
queries share confirmed pages; distinct filters/projections/authorities and
source versions never borrow; retries, temporary rejections and
disconnect/reconnect preserve the true receive range; mid-stream version
advances leave old confirmed content readable with an explicit pending
remainder; concurrent same-authority same-version readers make fewer requests
than independent reads and a slow consumer never blocks a fast one; and
records keep their true projection and source page while sparse missing
columns stay distinguishable from explicit revocations.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

import pyairtable
import pyairtable.archive as archive_module
import pyairtable.pagination as pagination_module
import pyairtable.subscription as subscription_module
from pyairtable.subscriptions import (
    ApprovedQuery,
    ArchivedPage,
    ArchivedRecord,
    CallableGateway,
    GatewayDisconnected,
    GatewayError,
    InMemoryArchiveGateway,
    PageArchive,
    PendingReason,
    RecordStatus,
    RetryExhausted,
    RetryPolicy,
    RevocationReceipt,
    ScriptedPage,
    SourceVersionReceipt,
    Subscription,
    SubscriptionPendingError,
    SubscriptionReport,
    SubscriptionStatus,
    TemporaryRejection,
    build_signed_request,
    classify_temporary_error,
)

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def make_query(**overrides: Any) -> ApprovedQuery:
    defaults: dict[str, Any] = dict(
        view="Grid",
        filter="AND(Status='Active')",
        fields=("Name", "Age"),
        authority="reader:alice",
        table="tblProjects",
    )
    defaults.update(overrides)
    return ApprovedQuery(**defaults)


def make_pages() -> list[ScriptedPage]:
    """Three pages with a cursor chain and two records on the first page."""
    return [
        ScriptedPage(
            records=[
                {"id": "rec001", "fields": {"Name": "Ada", "Age": 36}},
                {"id": "rec002", "fields": {"Name": "Grace"}},
            ],
            version="v1",
            next_cursor="cursor-page-1",
        ),
        ScriptedPage(
            records=[
                {"id": "rec003", "fields": {"Name": "Bob", "Age": 41}},
                {"id": "rec004", "fields": {"Name": "Cara", "Age": 29}},
            ],
            version="v1",
            next_cursor="cursor-page-2",
        ),
        ScriptedPage(
            records=[{"id": "rec005", "fields": {"Name": "Dan", "Age": 52}}],
            version="v1",
        ),
    ]


@pytest.fixture
def query() -> ApprovedQuery:
    return make_query()


@pytest.fixture
def gateway(query: ApprovedQuery) -> InMemoryArchiveGateway:
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    return gateway


@pytest.fixture
def archive() -> PageArchive:
    return PageArchive(name="test-archive")


def drain(
    query: ApprovedQuery,
    gateway: Any,
    archive: PageArchive | None = None,
    **kwargs: Any,
) -> Any:
    return Subscription(query, gateway, archive=archive, **kwargs).read_all()


class SlowGateway:
    """Wrap a gateway and add a delay to every actual fetch."""

    def __init__(self, inner: InMemoryArchiveGateway, delay: float = 0.02) -> None:
        self.inner = inner
        self.delay = delay
        self.fetch_calls = 0
        self._lock = threading.Lock()

    def sign_request(
        self, query: ApprovedQuery, *, page_number: int, cursor: str | None = None
    ):
        return self.inner.sign_request(query, page_number=page_number, cursor=cursor)

    def fetch(self, request: Any) -> Any:
        with self._lock:
            self.fetch_calls += 1
        time.sleep(self.delay)
        return self.inner.fetch(request)


# ---------------------------------------------------------------------------
# Query and request identity
# ---------------------------------------------------------------------------


def test_identical_queries_have_the_same_identity() -> None:
    first = make_query()
    second = make_query()
    assert first == second
    assert first.query_id == second.query_id
    assert first.short_query_id == second.short_query_id


@pytest.mark.parametrize(
    "overrides",
    [
        {"view": "Kanban"},
        {"filter": "Status='Done'"},
        {"fields": ("Name",)},
        {"fields": ("Name", "Age", "Email")},
        {"authority": "reader:bob"},
        {"table": "tblOther"},
        {"page_size": 10},
        {"sort": (("Name", "desc"),)},
    ],
)
def test_every_grant_dimension_changes_query_identity(
    overrides: dict[str, Any],
) -> None:
    baseline = make_query()
    changed = make_query(**overrides)
    assert changed.query_id != baseline.query_id


def test_same_view_literal_but_different_filter_and_projection_differs() -> None:
    first = make_query(view="Grid", filter="A", fields=("Name",), authority="a")
    second = make_query(view="Grid", filter="B", fields=("Name", "Age"), authority="b")
    assert first.view == second.view == "Grid"
    assert first.query_id != second.query_id


def test_from_options_maps_pyairtable_iterate_options() -> None:
    query = ApprovedQuery.from_options(
        {
            "view": "GridView",
            "formula": "Status='Open'",
            "fields": ["Name", "Age"],
            "sort": ["Name", "-Age"],
            "page_size": 100,
            "cell_format": "json",
        },
        authority="reader",
    )
    assert query.view == "GridView"
    assert query.filter == "Status='Open'"
    assert query.fields == ("Name", "Age")
    assert query.sort == (("Name", "asc"), ("Age", "desc"))
    assert query.page_size == 100
    assert query.authority == "reader"
    assert ("cell_format", "json") in query.extra


def test_from_options_accepts_sort_mappings_and_filter_alias() -> None:
    query = ApprovedQuery.from_options(
        {"filter": "F", "sort": [{"field": "Name", "direction": "desc"}]}
    )
    assert query.filter == "F"
    assert query.sort == (("Name", "desc"),)


def test_coerce_accepts_query_mapping_and_rejects_other_types() -> None:
    options = {"view": "V", "fields": ["A"]}
    coerced = ApprovedQuery.coerce(options)
    assert coerced.view == "V"
    assert coerced.fields == ("A",)
    assert ApprovedQuery.coerce(coerced) is coerced
    with pytest.raises(TypeError):
        ApprovedQuery.coerce("not-a-query")  # type: ignore[arg-type]


def test_signed_request_identity_covers_page_and_cursor(query: ApprovedQuery) -> None:
    page_zero = build_signed_request(query, 0, None)
    page_one_first_cursor = build_signed_request(query, 1, "cursor-page-1")
    page_one_same = build_signed_request(query, 1, "cursor-page-1")
    assert page_zero.request_id != page_one_first_cursor.request_id
    assert page_one_first_cursor.request_id == page_one_same.request_id
    assert page_zero.page_key == "page-0"
    assert page_one_first_cursor.page_key == "cursor-page-1"
    assert page_zero.signature and page_zero.signature.startswith("sig_")
    assert dict(page_zero.params)["view"] == "Grid"
    assert dict(page_zero.params)["filter"] == "AND(Status='Active')"
    assert dict(page_zero.params)["authority"] == "reader:alice"
    assert ("fields", "Name") in page_zero.params
    assert ("fields", "Age") in page_zero.params


# ---------------------------------------------------------------------------
# Reading the approved query, source version and actual pages
# ---------------------------------------------------------------------------


def test_subscription_report_exposes_query_version_and_pages(
    query: ApprovedQuery,
    gateway: InMemoryArchiveGateway,
) -> None:
    report = drain(query, gateway)

    assert report.status is SubscriptionStatus.COMPLETED
    assert report.is_complete
    assert report.query == query
    assert report.query_id == query.query_id
    assert report.source_version == "v1"
    assert report.page_versions == ("v1", "v1", "v1")
    assert len(report.pages) == 3

    assert report.received_range.first_page == 0
    assert report.received_range.last_page == 2
    assert report.received_range.page_count == 3
    assert report.received_range.received_counts == (2, 2, 1)
    assert report.received_range.record_count == 5
    assert report.received_range.query_id == query.query_id

    for page in report.pages:
        receipt = page.receipt
        assert receipt.request_id == page.request_id
        assert receipt.source_version == "v1"
        assert receipt.actual_count == receipt.received_count
        assert receipt.version_receipt_id is None or isinstance(
            receipt.version_receipt_id, str
        )
        assert page.version_receipt is not None
        assert page.version_receipt.version == "v1"
        assert page.version_receipt.request_id == receipt.request_id

    assert gateway.request_count == 3
    assert report.request_ids == tuple(page.request_id for page in report.pages)


def test_next_page_drives_the_subscription_and_stops(
    query: ApprovedQuery, gateway: InMemoryArchiveGateway
) -> None:
    subscription = Subscription(query, gateway)
    first = subscription.next_page()
    assert isinstance(first, ArchivedPage)
    assert first.page_number == 0
    assert subscription.status is SubscriptionStatus.IN_PROGRESS
    assert subscription.source_version == "v1"
    assert len(subscription.pages) == 1

    second = subscription.next_page()
    third = subscription.next_page()
    assert second.page_number == 1
    assert third.page_number == 2
    assert subscription.status is SubscriptionStatus.COMPLETED
    with pytest.raises(StopIteration):
        subscription.next_page()

    assert [page.page_number for page in subscription.iter_pages()] == []


def test_subscription_is_iterable_over_pages(
    query: ApprovedQuery, gateway: InMemoryArchiveGateway
) -> None:
    subscription = Subscription(query, gateway)
    pages = list(subscription)
    assert [page.page_number for page in pages] == [0, 1, 2]
    assert subscription.status is SubscriptionStatus.COMPLETED


def test_report_snapshot_without_fetching(
    query: ApprovedQuery, gateway: InMemoryArchiveGateway
) -> None:
    subscription = Subscription(query, gateway)
    snapshot = subscription.report()
    assert snapshot.status is SubscriptionStatus.NOT_STARTED
    assert snapshot.pages == ()
    assert snapshot.received_range.is_empty
    assert gateway.request_count == 0

    subscription.next_page()
    mid = subscription.report()
    assert mid.status is SubscriptionStatus.IN_PROGRESS
    assert len(mid.pages) == 1
    assert gateway.request_count == 1


def test_read_subscription_convenience_helper(
    query: ApprovedQuery, gateway: InMemoryArchiveGateway
) -> None:
    from pyairtable.subscriptions import read_subscription

    report = read_subscription(query, gateway)
    assert report.is_complete
    assert len(report.records) == 5


# ---------------------------------------------------------------------------
# Shared confirmed pages between identical subscriptions
# ---------------------------------------------------------------------------


def test_identical_subscriptions_share_confirmed_pages(
    query: ApprovedQuery,
    gateway: InMemoryArchiveGateway,
    archive: PageArchive,
) -> None:
    slow = Subscription(query, gateway, archive=archive, name="slow-reader")
    first_page = slow.next_page()
    assert first_page.page_number == 0
    assert gateway.request_count == 1

    fast = Subscription(query, gateway, archive=archive, name="fast-reader")
    fast_report = fast.read_all()
    assert fast_report.is_complete
    assert len(fast_report.pages) == 3
    assert gateway.request_count == 3
    assert archive.fetch_count == 3

    slow_report = slow.read_all()
    assert slow_report.is_complete
    assert gateway.request_count == 3
    assert archive.fetch_count == 3

    slow_ids = [record.record_id for record in slow_report.records]
    fast_ids = [record.record_id for record in fast_report.records]
    assert slow_ids == fast_ids == ["rec001", "rec002", "rec003", "rec004", "rec005"]
    assert slow_report.received_range.received_counts == (2, 2, 1)
    assert fast_report.received_range.received_counts == (2, 2, 1)


def test_shared_reads_make_fewer_requests_than_independent_reads(
    query: ApprovedQuery,
) -> None:
    shared_gateway = InMemoryArchiveGateway()
    shared_gateway.register(query, make_pages())
    shared_archive = PageArchive()
    Subscription(query, shared_gateway, archive=shared_archive).read_all()
    Subscription(query, shared_gateway, archive=shared_archive).read_all()
    assert shared_gateway.request_count == 3

    independent_gateway = InMemoryArchiveGateway()
    independent_gateway.register(query, make_pages())
    Subscription(query, independent_gateway).read_all()
    Subscription(query, independent_gateway).read_all()
    assert independent_gateway.request_count == 6

    assert shared_gateway.request_count < independent_gateway.request_count


def test_concurrent_same_request_is_single_flighted() -> None:
    query = make_query()
    inner = InMemoryArchiveGateway()
    inner.register(query, make_pages())
    slow_gateway = SlowGateway(inner, delay=0.05)
    archive = PageArchive()
    request = slow_gateway.sign_request(query, page_number=0, cursor=None)

    results: list[ArchivedPage] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(archive.fetch_page(request, slow_gateway))
        except BaseException as exc:  # pragma: no cover - asserted via errors
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert not errors
    assert slow_gateway.fetch_calls == 1
    assert len(results) == 6
    assert all(page.request_id == request.request_id for page in results)


def test_concurrent_subscriptions_share_every_page() -> None:
    query = make_query()
    inner = InMemoryArchiveGateway()
    inner.register(query, make_pages())
    slow_gateway = SlowGateway(inner, delay=0.01)
    archive = PageArchive()
    reports: list[SubscriptionReport] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            reports.append(
                Subscription(query, slow_gateway, archive=archive).read_all()
            )
        except BaseException as exc:  # pragma: no cover - asserted via errors
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert not errors
    assert len(reports) == 3
    assert all(report.is_complete for report in reports)
    assert slow_gateway.fetch_calls == 3
    assert all(len(report.records) == 5 for report in reports)


# ---------------------------------------------------------------------------
# Query and version isolation
# ---------------------------------------------------------------------------


def test_same_view_different_filter_projection_and_authority_isolated(
    archive: PageArchive,
) -> None:
    first_query = make_query(
        view="Grid",
        filter="Status='A'",
        fields=("Name",),
        authority="reader:alice",
    )
    second_query = make_query(
        view="Grid",
        filter="Status='B'",
        fields=("Name", "Age", "Email"),
        authority="reader:bob",
    )
    assert first_query.view == second_query.view

    gateway = InMemoryArchiveGateway()
    gateway.register(
        first_query,
        [
            ScriptedPage(
                records=[{"id": "a1", "fields": {"Name": "Alice"}}],
                version="v1",
                next_cursor="same-page-key-1",
            ),
            ScriptedPage(
                records=[{"id": "a2", "fields": {"Name": "Alice2"}}], version="v1"
            ),
        ],
    )
    gateway.register(
        second_query,
        [
            ScriptedPage(
                records=[
                    {"id": "b1", "fields": {"Name": "Bob", "Age": 1, "Email": "b@x"}}
                ],
                version="v1",
                next_cursor="same-page-key-1",
            ),
            ScriptedPage(
                records=[
                    {"id": "b2", "fields": {"Name": "Bob2", "Age": 2, "Email": "b2@x"}}
                ],
                version="v1",
            ),
        ],
    )

    first_report = Subscription(first_query, gateway, archive=archive).read_all()
    second_report = Subscription(second_query, gateway, archive=archive).read_all()

    assert [record.record_id for record in first_report.records] == ["a1", "a2"]
    assert [record.record_id for record in second_report.records] == ["b1", "b2"]
    assert first_report.records[0].fields == {"Name": "Alice"}
    assert second_report.records[0].fields == {
        "Name": "Bob",
        "Age": 1,
        "Email": "b@x",
    }
    assert gateway.request_count == 4
    assert len(archive) == 4
    assert archive.get_page(first_query.query_id, "v1", 0) is not None
    assert archive.get_page(second_query.query_id, "v1", 0) is not None


def test_archive_cache_keys_include_query_and_version() -> None:
    key_v1 = PageArchive.cache_key("qid", "v1", 0)
    key_v2 = PageArchive.cache_key("qid", "v2", 0)
    key_other_query = PageArchive.cache_key("q-other", "v1", 0)
    assert key_v1 != key_v2
    assert key_v1 != key_other_query


def test_version_advance_leaves_old_content_readable_and_remainder_pending() -> None:
    query = make_query(filter="Versioned")
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[
                    {"id": "old1", "fields": {"Name": "Old One"}},
                    {"id": "old2", "fields": {"Name": "Old Two"}},
                ],
                version="v1",
                next_cursor="v1-cursor-1",
            ),
            ScriptedPage(
                records=[{"id": "new1", "fields": {"Name": "New One"}}],
                version="v2",
                next_cursor="v2-cursor-1",
            ),
            ScriptedPage(
                records=[{"id": "new2", "fields": {"Name": "New Two"}}],
                version="v2",
            ),
        ],
    )
    subscription = Subscription(query, gateway)
    report = subscription.read_all()

    assert report.status is SubscriptionStatus.PENDING_VERSION
    assert report.is_pending
    assert report.source_version == "v1"
    assert report.page_versions == ("v1",)
    assert len(report.pages) == 1
    assert [record.record_id for record in report.records] == ["old1", "old2"]

    pending = report.pending
    assert pending is not None
    assert pending.reason == PendingReason.VERSION_ADVANCED.value
    assert pending.pinned_version == "v1"
    assert pending.observed_version == "v2"
    assert pending.next_page_number == 1
    assert pending.next_cursor == "v1-cursor-1"

    assert subscription.pages[0].records[0]["id"] == "old1"
    with pytest.raises(SubscriptionPendingError) as exc_info:
        subscription.next_page()
    assert exc_info.value.pending is pending

    assert gateway.request_count == 2


def test_pending_version_is_not_silently_crossed_without_explicit_version() -> None:
    query = make_query(filter="Versioned")
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[{"id": "old1", "fields": {}}], version="v1", next_cursor="c1"
            ),
            ScriptedPage(records=[{"id": "new1", "fields": {}}], version="v2"),
        ],
    )
    subscription = Subscription(query, gateway)
    first = subscription.read_all()
    assert first.status is SubscriptionStatus.PENDING_VERSION

    again = subscription.resume()
    assert again.status is SubscriptionStatus.PENDING_VERSION
    assert [record.record_id for record in again.records] == ["old1"]
    assert gateway.request_count == 2


def test_explicit_resume_at_new_version_completes_without_rereading_drift_page() -> (
    None
):
    query = make_query(filter="Versioned")
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[{"id": "old1", "fields": {}}],
                version="v1",
                next_cursor="v1-c1",
            ),
            ScriptedPage(
                records=[{"id": "new1", "fields": {}}],
                version="v2",
                next_cursor="v2-c2",
            ),
            ScriptedPage(records=[{"id": "new2", "fields": {}}], version="v2"),
        ],
    )
    subscription = Subscription(query, gateway, PageArchive())
    pending_report = subscription.read_all()
    assert pending_report.status is SubscriptionStatus.PENDING_VERSION

    resumed = subscription.resume(version="v2")
    assert resumed.status is SubscriptionStatus.COMPLETED
    assert resumed.page_versions == ("v1", "v2", "v2")
    assert [record.record_id for record in resumed.records] == ["old1", "new1", "new2"]
    assert gateway.request_count == 3
    assert any(event.kind == "version_switch" for event in resumed.events)
    switch_event = next(
        event for event in resumed.events if event.kind == "version_switch"
    )
    assert "v1" in (switch_event.error or "") and "v2" in (switch_event.error or "")


def test_explicit_pin_version_mismatch_is_reported_as_pending() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(records=[{"id": "v1-record", "fields": {}}], version="v1"),
        ],
    )
    subscription = Subscription(query, gateway, pin_version="v9")
    report = subscription.read_all()
    assert report.status is SubscriptionStatus.PENDING_VERSION
    assert report.pending is not None
    assert report.pending.observed_version == "v1"
    assert report.pending.pinned_version == "v9"


# ---------------------------------------------------------------------------
# Retries, temporary rejection and disconnect/reconnect
# ---------------------------------------------------------------------------


def test_temporary_rejections_resend_same_request_and_preserve_range() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    gateway.add_fault(
        query,
        1,
        TemporaryRejection(429, retry_after=0.0),
        TemporaryRejection(503),
    )
    policy = RetryPolicy(max_attempts=5, sleep=lambda _delay: None)
    report = Subscription(query, gateway, retry_policy=policy).read_all()

    assert report.is_complete
    assert [record.record_id for record in report.records] == [
        "rec001",
        "rec002",
        "rec003",
        "rec004",
        "rec005",
    ]
    assert gateway.request_count == 5
    page_one_calls = [
        request for request in gateway.call_log if request.page_number == 1
    ]
    assert len(page_one_calls) == 3
    assert len({request.request_id for request in page_one_calls}) == 1
    retry_events = [event for event in report.events if event.kind == "retry"]
    assert [event.attempt for event in retry_events] == [1, 2]
    assert all(
        event.request_id == page_one_calls[0].request_id for event in retry_events
    )


def test_retry_policy_backoff_and_classification() -> None:
    policy = RetryPolicy(base_delay=0.1, multiplier=2.0, max_delay=1.0)
    assert policy.delay_for(1) == 0.1
    assert policy.delay_for(2) == 0.2
    assert policy.delay_for(5) == 1.0
    slept: list[float] = []
    RetryPolicy(base_delay=0.01, sleep=slept.append).wait(0.05)
    assert slept == [0.05]
    assert RetryPolicy().delay_for(1) == 0.0

    retryable, retry_after = classify_temporary_error(
        TemporaryRejection(429, retry_after=2.5), policy
    )
    assert retryable is True and retry_after == 2.5
    retryable, _ = classify_temporary_error(ValueError("nope"), policy)
    assert retryable is False


def test_retry_exhaustion_then_resume_keeps_confirmed_range() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    gateway.add_fault(query, 1, TemporaryRejection(), TemporaryRejection())
    subscription = Subscription(
        query,
        gateway,
        retry_policy=RetryPolicy(max_attempts=2, sleep=lambda _delay: None),
    )

    failed = subscription.read_all()
    assert failed.status is SubscriptionStatus.FAILED
    assert isinstance(failed.last_error, RetryExhausted)
    assert failed.last_error.attempts == 2
    assert len(failed.pages) == 1
    assert [record.record_id for record in failed.records] == ["rec001", "rec002"]
    assert gateway.request_count == 3

    recovered = subscription.resume()
    assert recovered.is_complete
    assert [record.record_id for record in recovered.records] == [
        "rec001",
        "rec002",
        "rec003",
        "rec004",
        "rec005",
    ]
    assert gateway.request_count == 5
    assert subscription.status is SubscriptionStatus.COMPLETED


def test_disconnect_and_reconnect_preserves_receive_range() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    gateway.disconnect()
    subscription = Subscription(
        query,
        gateway,
        retry_policy=RetryPolicy(max_attempts=1),
    )

    failed = subscription.read_all()
    assert failed.status is SubscriptionStatus.FAILED
    assert isinstance(failed.last_error, RetryExhausted)
    assert isinstance(failed.last_error.last_error, GatewayDisconnected)
    assert len(failed.pages) == 0

    subscription.reconnect()
    assert gateway.connected is True
    assert any(event.kind == "reconnect" for event in subscription.events)

    recovered = subscription.resume()
    assert recovered.is_complete
    assert recovered.received_range.received_counts == (2, 2, 1)
    assert [record.record_id for record in recovered.records] == [
        "rec001",
        "rec002",
        "rec003",
        "rec004",
        "rec005",
    ]


def test_non_retryable_error_fails_fast_without_retry() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    gateway.add_fault(query, 0, ValueError("unexpected gateway payload"))
    subscription = Subscription(
        query,
        gateway,
        retry_policy=RetryPolicy(max_attempts=5, sleep=lambda _delay: None),
    )
    report = subscription.read_all()
    assert report.status is SubscriptionStatus.FAILED
    assert isinstance(report.last_error, ValueError)
    assert gateway.request_count == 1
    assert [event.kind for event in report.events if event.kind == "retry"] == []


# ---------------------------------------------------------------------------
# Provenance, sparse projection gaps and explicit revocation
# ---------------------------------------------------------------------------


def test_records_preserve_true_projection_and_source_page() -> None:
    query = ApprovedQuery(view="Grid", fields=("Name", "Age"))
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[
                    {"id": "rec1", "fields": {"Name": "Ada"}},
                    {"id": "rec2", "fields": {"Name": "Grace", "Age": 30}},
                ],
                version="v7",
            )
        ],
    )
    report = drain(query, gateway)
    first, second = report.records

    assert first.record_id == "rec1"
    assert first.stable_record_id == "rec1"
    assert first.fields == {"Name": "Ada"}
    assert first.has_column("Name") is True
    assert first.has_column("Age") is False
    assert first.missing_columns(query.fields) == ("Age",)
    assert first.is_revoked is False
    assert first.is_active is True
    assert first.revocation is None
    assert first.page_number == 0
    assert first.page_key == "page-0"
    assert first.source_version == "v7"
    assert first.request_id == report.pages[0].request_id

    assert second.fields == {"Name": "Grace", "Age": 30}
    assert second.missing_columns(query.fields) == ()
    assert second.page_number == 0


def test_explicit_revocation_is_distinct_from_missing_column() -> None:
    query = ApprovedQuery(view="Grid", fields=("Name", "Age"))
    revocation = RevocationReceipt(
        record_id="recGone",
        reason="business revocation",
    )
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[{"id": "rec1", "fields": {"Name": "Ada"}}],
                version="v1",
                revocations=(revocation,),
            )
        ],
    )
    report = drain(query, gateway)

    assert [record.record_id for record in report.records] == ["rec1"]
    sparse_record = report.records[0]
    assert sparse_record.missing_columns(("Name", "Age")) == ("Age",)
    assert sparse_record.is_revoked is False
    assert sparse_record.revocation is None

    assert len(report.revocations) == 1
    receipt = report.revocations[0]
    assert receipt.record_id == "recGone"
    assert receipt.reason == "business revocation"
    assert receipt.source_version == "v1"
    assert receipt.request_id == report.pages[0].request_id

    assert report.pages[0].receipt.revoked_record_ids == ("recGone",)
    assert report.pages[0].receipt.received_count == 1

    tombstones = report.revoked_records
    assert len(tombstones) == 1
    tombstone = tombstones[0]
    assert tombstone.record_id == "recGone"
    assert tombstone.status is RecordStatus.REVOKED
    assert tombstone.is_revoked is True
    assert tombstone.fields == {}
    assert tombstone.revocation is receipt
    assert tombstone.source_version == "v1"


def test_revocation_receipt_kept_even_without_projection_columns() -> None:
    query = ApprovedQuery(view="Grid", fields=("Name",))
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[{"id": "rec1", "fields": {"Name": "Ada"}}],
                revocations=(RevocationReceipt(record_id="recX"),),
            )
        ],
    )
    report = drain(query, gateway)
    assert report.get_record("rec1") is not None
    assert report.get_record("recX") is None
    assert report.revoked_records[0].record_id == "recX"
    assert report.record_map()["rec1"].fields == {"Name": "Ada"}


# ---------------------------------------------------------------------------
# Gateway adapters and package surface
# ---------------------------------------------------------------------------


def test_callable_gateway_normalises_raw_airtable_style_envelope() -> None:
    query = make_query()

    def handler(request: Any) -> dict[str, Any]:
        if request.page_number == 0:
            return {
                "records": [{"id": "r1", "fields": {"Name": "A"}}],
                "offset": "next-offset",
            }
        return {"records": [{"id": "r2", "fields": {"Name": "B"}}]}

    subscription = Subscription(query, handler)
    assert isinstance(subscription.gateway, CallableGateway)
    report = subscription.read_all()
    assert report.is_complete
    assert [record.record_id for record in report.records] == ["r1", "r2"]
    assert report.source_version is None
    assert report.pages[0].receipt.next_cursor == "next-offset"
    assert report.pages[0].receipt.request_id == report.pages[0].request_id
    assert report.pages[0].receipt.received_count == 1


def test_callable_gateway_accepts_gateway_page_directly() -> None:
    query = make_query()
    inner = InMemoryArchiveGateway()
    inner.register(query, make_pages())

    def handler(request: Any) -> Any:
        return inner.fetch(request)

    report = Subscription(query, handler).read_all()
    assert report.is_complete
    assert inner.request_count == 3


def test_mapping_envelope_with_revoked_records_is_normalised() -> None:
    query = make_query()

    def handler(request: Any) -> dict[str, Any]:
        return {
            "source_version": "gw-v3",
            "request_id": request.request_id,
            "received_count": 1,
            "records": [{"id": "r1", "fields": {}}],
            "revoked_records": [
                {"record_id": "dead-1", "reason": "deleted upstream"},
            ],
        }

    report = Subscription(query, handler).read_all()
    assert report.source_version == "gw-v3"
    assert report.revocations[0].record_id == "dead-1"
    assert report.revocations[0].reason == "deleted upstream"
    assert report.revoked_records[0].status is RecordStatus.REVOKED


def test_public_api_is_exported_from_package_and_alias_modules() -> None:
    assert pyairtable.Subscription is Subscription
    assert pyairtable.ApprovedQuery is ApprovedQuery
    assert pyairtable.PageArchive is PageArchive
    assert pyairtable.InMemoryArchiveGateway is InMemoryArchiveGateway
    assert pyairtable.ScriptedPage is ScriptedPage

    assert subscription_module.Subscription is Subscription
    assert archive_module.Subscription is Subscription
    assert archive_module.PageArchive is PageArchive
    assert pagination_module.Subscription is Subscription

    from pyairtable.subscriptions import (
        ArchiveSubscription,
        ConfirmedPage,
        Gateway,
        PageRecord,
        PageSubscription,
        QueryIdentity,
        RecordRevocation,
        VersionReceipt,
    )

    assert PageSubscription is Subscription
    assert ArchiveSubscription is Subscription
    assert ConfirmedPage is ArchivedPage
    assert PageRecord is ArchivedRecord
    assert VersionReceipt is SourceVersionReceipt
    assert RecordRevocation is RevocationReceipt
    assert QueryIdentity is ApprovedQuery
    assert Gateway is archive_module.ArchiveGateway


def test_gateway_protocol_is_runtime_checkable() -> None:
    from pyairtable.subscriptions import ArchiveGateway

    assert isinstance(InMemoryArchiveGateway(), ArchiveGateway)
    assert isinstance(CallableGateway(lambda request: {}), ArchiveGateway)


def test_fresh_archive_is_falsy_but_subscription_uses_explicit_archive() -> None:
    # Regression: PageArchive defines __len__, so a fresh archive is falsy;
    # Subscription must still share the explicitly passed instance.
    archive = PageArchive()
    assert len(archive) == 0
    assert bool(archive) is False
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    subscription = Subscription(query, gateway, archive=archive)
    assert subscription.archive is archive
    subscription.read_all()
    other = Subscription(query, gateway, archive=archive)
    other.read_all()
    assert gateway.request_count == 3


# ---------------------------------------------------------------------------
# Normalization, classification and archive internals
# ---------------------------------------------------------------------------


def test_normalization_helpers_cover_edge_shapes() -> None:
    from pyairtable.subscriptions import _jsonable, _normalize_fields, _normalize_sort

    assert _normalize_fields("SoloField") == ("SoloField",)
    assert _normalize_fields(None) is None
    assert _normalize_sort("Name") == (("Name", "asc"),)
    assert _normalize_sort("-Age") == (("Age", "desc"),)
    assert _normalize_sort(
        [
            {"field": "A", "direction": "1"},
            {"field": "B", "direction": "-1"},
            {"field_name": "C", "direction": "ascending"},
            {"field": "D", "direction": "descending"},
            ("E", "desc"),
            ["F", "asc"],
        ]
    ) == (
        ("A", "asc"),
        ("B", "desc"),
        ("C", "asc"),
        ("D", "desc"),
        ("E", "desc"),
        ("F", "asc"),
    )
    with pytest.raises(TypeError):
        _normalize_sort([object()])

    assert _jsonable(RecordStatus.ACTIVE) == "active"
    assert _jsonable({"set": {1, 2}}) == {"set": [1, 2]}
    assert _jsonable([RecordStatus.REVOKED]) == ["revoked"]
    assert _jsonable(object()).startswith("<object object")


def test_build_request_includes_sort_page_size_extra_and_custom_params() -> None:
    query = ApprovedQuery(
        view="V",
        filter="F",
        fields=("A",),
        sort=(("A", "desc"),),
        page_size=25,
        authority="auth",
        table="tbl",
        extra=(("cell_format", "json"), ("flag", RecordStatus.ACTIVE)),
    )
    request = build_signed_request(
        query,
        2,
        "cursor-x",
        method="POST",
        path="/v1/records",
        params={"trace": "t-1"},
    )
    param_map = dict(request.params)
    assert param_map["sort"] == "A:desc"
    assert param_map["page_size"] == "25"
    assert param_map["cell_format"] == "json"
    assert param_map["flag"] == "active"
    assert param_map["cursor"] == "cursor-x"
    assert param_map["trace"] == "t-1"
    assert request.method == "POST"
    assert request.path == "/v1/records"
    other_method = build_signed_request(query, 2, "cursor-x", method="GET")
    assert other_method.request_id != request.request_id


def test_missing_columns_without_projection_argument_is_empty() -> None:
    query = ApprovedQuery(view="V", fields=("Name",))
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [ScriptedPage(records=[{"id": "r1", "fields": {"Name": "Ada"}}])],
    )
    record = drain(query, gateway).records[0]
    assert record.missing_columns() == ()


def test_classify_requests_http_and_connection_errors() -> None:
    import requests

    policy = RetryPolicy()

    retry_after_response = requests.Response()
    retry_after_response.status_code = 429
    retry_after_response.headers["Retry-After"] = "7"
    retryable, retry_after = classify_temporary_error(
        requests.HTTPError(response=retry_after_response), policy
    )
    assert retryable is True and retry_after == 7.0

    bad_date_response = requests.Response()
    bad_date_response.status_code = 503
    bad_date_response.headers["Retry-After"] = "Wed, 21 Oct 2015 07:28:00 GMT"
    retryable, retry_after = classify_temporary_error(
        requests.HTTPError(response=bad_date_response), policy
    )
    assert retryable is True and retry_after is None

    server_error = requests.Response()
    server_error.status_code = 500
    assert classify_temporary_error(
        requests.HTTPError(response=server_error), policy
    ) == (True, None)

    client_error = requests.Response()
    client_error.status_code = 400
    assert classify_temporary_error(
        requests.HTTPError(response=client_error), policy
    ) == (False, None)

    http_error_without_response = requests.HTTPError("boom")
    assert classify_temporary_error(http_error_without_response, policy) == (
        False,
        None,
    )
    assert classify_temporary_error(requests.ConnectionError("reset"), policy) == (
        True,
        None,
    )
    assert classify_temporary_error(requests.Timeout("slow"), policy) == (True, None)


def test_archive_cache_page_pages_and_fetch_fast_path() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, [make_pages()[0]])
    archive = PageArchive()
    request = gateway.sign_request(query, page_number=0)

    archived = archive.fetch_page(request, gateway)
    assert gateway.request_count == 1
    assert archive.pages() == (archived,)

    archive.cache_page(archived, request)
    assert archive.get_request_page(request.request_id) is archived

    cached_again = archive.fetch_page(request, gateway)
    assert cached_again is archived
    assert gateway.request_count == 1
    assert archive.fetch_count == 1


def test_concurrent_failed_fetch_propagates_to_coalesced_waiters() -> None:
    query = make_query()
    leader_entered = threading.Event()
    release_leader = threading.Event()

    class FlakyGateway:
        def sign_request(
            self, query: ApprovedQuery, *, page_number: int, cursor: str | None = None
        ):
            return build_signed_request(query, page_number, cursor)

        def fetch(self, request: Any) -> Any:
            leader_entered.set()
            assert release_leader.wait(timeout=5)
            raise GatewayDisconnected("boom")

    archive = PageArchive()
    request = build_signed_request(query, 0)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            archive.fetch_page(request, FlakyGateway())
        except BaseException as exc:  # collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    assert leader_entered.wait(timeout=5)
    time.sleep(0.05)
    release_leader.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert len(errors) == 3
    assert all(isinstance(error, GatewayDisconnected) for error in errors)


class FetchOnlyGateway:
    """Duck-typed gateway with only ``fetch`` (no ``sign_request``)."""

    def __init__(self, inner: InMemoryArchiveGateway) -> None:
        self._inner = inner

    def fetch(self, request: Any) -> Any:
        return self._inner.fetch(request)


def test_gateway_without_sign_request_uses_deterministic_builder() -> None:
    query = make_query()
    inner = InMemoryArchiveGateway()
    inner.register(query, make_pages())
    subscription = Subscription(query, FetchOnlyGateway(inner))
    report = subscription.read_all()
    assert report.is_complete
    assert [record.record_id for record in report.records] == [
        "rec001",
        "rec002",
        "rec003",
        "rec004",
        "rec005",
    ]
    assert inner.request_count == 3


def test_gateway_registration_helpers_and_unknown_page_errors() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, [make_pages()[0]])
    gateway.add_pages(query, make_pages()[1:])
    assert len(gateway._pages[query.query_id]) == 3

    gateway.add_fault(query.query_id, 0, TemporaryRejection())
    assert (query.query_id, 0) in gateway.faults

    report = drain(query, gateway)
    assert report.is_complete
    assert gateway.request_ids()  # non-empty tuple

    unknown_query = make_query(view="DoesNotExist")
    with pytest.raises(GatewayError):
        gateway.fetch(build_signed_request(unknown_query, 0))

    short_gateway = InMemoryArchiveGateway()
    short_gateway.register(make_query(view="Short"), [make_pages()[0]])
    with pytest.raises(GatewayError):
        short_gateway.fetch(build_signed_request(make_query(view="Short"), 2))


def test_repr_and_receipts_property() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    subscription = Subscription(query, gateway, name="my-sub")
    subscription.next_page()
    assert len(subscription.receipts) == 1
    rendered = repr(subscription)
    assert "my-sub" in rendered
    assert "in_progress" in rendered
    assert "pages=1" in rendered


def test_iter_pages_stops_when_remainder_pending() -> None:
    query = make_query(filter="Versioned")
    gateway = InMemoryArchiveGateway()
    gateway.register(
        query,
        [
            ScriptedPage(
                records=[{"id": "old1", "fields": {}}], version="v1", next_cursor="c1"
            ),
            ScriptedPage(records=[{"id": "new1", "fields": {}}], version="v2"),
        ],
    )
    subscription = Subscription(query, gateway)
    pages = list(subscription.iter_pages())
    assert len(pages) == 1
    assert [record["id"] for record in pages[0].records] == ["old1"]
    assert subscription.status is SubscriptionStatus.PENDING_VERSION


def test_resume_on_completed_subscription_is_a_noop() -> None:
    query = make_query()
    gateway = InMemoryArchiveGateway()
    gateway.register(query, make_pages())
    subscription = Subscription(query, gateway)
    completed = subscription.read_all()
    assert completed.is_complete
    calls_before = gateway.request_count
    resumed = subscription.resume()
    assert resumed.is_complete
    assert gateway.request_count == calls_before


def test_signing_failure_is_reported_as_failed() -> None:
    class BrokenSigner:
        def sign_request(
            self, query: ApprovedQuery, *, page_number: int, cursor: str | None = None
        ):
            raise RuntimeError("signing service down")

        def fetch(self, request: Any) -> Any:  # pragma: no cover
            raise AssertionError("fetch should not be called")

    subscription = Subscription(make_query(), BrokenSigner())
    report = subscription.read_all()
    assert report.status is SubscriptionStatus.FAILED
    assert isinstance(report.last_error, RuntimeError)


def test_mapping_envelope_accepts_explicit_version_receipt() -> None:
    query = make_query()

    def handler(request: Any) -> dict[str, Any]:
        return {
            "source_version": "gw-v9",
            "records": [{"id": "r1", "fields": {}}],
            "version_receipt": {
                "version": "gw-v9",
                "receipt_id": "receipt-abc",
                "request_id": request.request_id,
                "observed_at": "2026-12-10T00:00:00Z",
            },
        }

    report = Subscription(query, handler).read_all()
    version_receipt = report.pages[0].version_receipt
    assert version_receipt is not None
    assert version_receipt.receipt_id == "receipt-abc"
    assert version_receipt.observed_at == "2026-12-10T00:00:00Z"
