"""Tests for the versioned coverage-aware customer-tree reconciliation module."""

from datetime import date

import pytest

from simple_salesforce.reconcile import (
    CANONICAL_CUTOFF_HISTORICAL_PUBLISH,
    CANONICAL_CUTOFF_ORDER_PAGE_LATE,
    CANONICAL_CUTOFF_PRE_BACKFILL,
    CANONICAL_DAY,
    CANONICAL_HISTORICAL_DAY,
    AFFECTED_ORDER_IDS,
    AFFECTED_SCOPES,
    CustomerKey,
    FetchInterval,
    InMemorySourceReader,
    PageManifest,
    PendingReason,
    Publication,
    RelationState,
    SalesforceSourceReader,
    SourcePage,
    SourceRef,
    build_canonical_reconciler,
    build_daily_stream_pages,
    canonical_pages,
    iter_daily_stream_records,
    main,
    run_canonical_demo,
    scope_matches,
    verify_relation_readback,
)

OLD_WINDOW = FetchInterval(date(2026, 11, 1), date(2026, 11, 17), "old-window")
NEW_WINDOW = FetchInterval(date(2026, 11, 18), date(2026, 11, 20), "new-window")


def manifest(
    page_id,
    trip,
    sequence,
    domain,
    phase,
    scopes,
    interval=OLD_WINDOW,
    version=None,
    source_object="AfterSalesOrder",
):
    return PageManifest(
        page_id=page_id,
        trip=trip,
        version=version or f"version-{page_id}",
        page_sequence=sequence,
        domain=domain,
        catalog_phase=phase,
        interval=interval,
        covered_scopes=tuple(scopes),
        source_object=source_object,
    )


def ingest(reconciler, page_id, trip, sequence, domain, phase, scopes, records,
           received_at, interval=OLD_WINDOW, version=None, source_object="AfterSalesOrder"):
    page = SourcePage(
        manifest=manifest(
            page_id, trip, sequence, domain, phase, scopes, interval, version, source_object
        ),
        records=records,
    )
    return reconciler.ingest_page(page, received_at=received_at)


@pytest.fixture
def final_report():
    reconciler = build_canonical_reconciler()
    return reconciler.reconcile_day(
        CANONICAL_DAY,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )


@pytest.fixture
def pre_report():
    reconciler = build_canonical_reconciler()
    return reconciler.reconcile_day(
        CANONICAL_DAY,
        receipt_cutoff=CANONICAL_CUTOFF_PRE_BACKFILL,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )


@pytest.fixture
def mid_report():
    reconciler = build_canonical_reconciler()
    return reconciler.reconcile_day(
        CANONICAL_DAY,
        receipt_cutoff=CANONICAL_CUTOFF_ORDER_PAGE_LATE,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )


def order_result(report, order_id):
    return next(item for item in report.order_results if item.order_id == order_id)


def test_canonical_final_four_way_classification(final_report):
    completed_ids = {item.order_id for item in final_report.completed}
    pending_ids = {item.order_id for item in final_report.pending_backfill}
    assert completed_ids == {"MNT-2026-001"}
    assert pending_ids == {"MNT-2026-003"}

    moved = order_result(final_report, "MNT-2026-002")
    assert moved.classification is RelationState.NEW_BINDING
    assert moved.active_relation is not None
    assert moved.active_relation.customer == CustomerKey("NEW", "47")
    assert moved.active_relation.business_name == "恒泰设备"

    done = order_result(final_report, "MNT-2026-001")
    assert done.classification is RelationState.COMPLETED
    assert done.completion is not None
    assert done.completion.completed_date == date(2026, 11, 16)
    assert done.completion.provenance.page_id == "ORD-OLD-P1"
    assert done.completion.provenance.version == "ORDER-CAT-OLD-v1"

    waiting = order_result(final_report, "MNT-2026-003")
    assert waiting.classification is RelationState.PENDING_BACKFILL
    assert waiting.pending.reason is PendingReason.AWAITING_PAGE
    assert waiting.pending.missing_page_ids == ("ORD-NEW-P3",)
    assert "NEW::99" in waiting.pending.uncovered_scopes


def test_old_and_new_bindings_both_confirmed_without_same_period_duplicate(final_report):
    old_moved = [b for b in final_report.old_bindings if b.order_id == "MNT-2026-002"]
    new_moved = [b for b in final_report.new_bindings if b.order_id == "MNT-2026-002"]
    assert len(old_moved) == 1
    assert old_moved[0].customer == CustomerKey("OLD", "12")
    assert old_moved[0].provenance.page_id == "ORD-OLD-P1"
    assert old_moved[0].valid_from == "2026-11-01"
    assert old_moved[0].valid_to == "2026-11-17"
    assert len(new_moved) == 1
    assert new_moved[0].customer == CustomerKey("NEW", "47")
    assert new_moved[0].provenance.page_id == "ORD-NEW-P2"
    assert new_moved[0].valid_from == "2026-11-18"

    moved_tree_relations = [
        relation
        for relation in final_report.tree.relations()
        if relation.order_id == "MNT-2026-002"
    ]
    assert len(moved_tree_relations) == 1
    assert moved_tree_relations[0].state is RelationState.NEW_BINDING
    assert moved_tree_relations[0].customer.number == "47"

    tree_orders = {relation.order_id for relation in final_report.tree.relations()}
    assert "MNT-2026-001" not in tree_orders
    assert "MNT-2026-003" not in tree_orders
    assert {"MNT-2026-002", "AS-2026-0121"} <= tree_orders


def test_customer_12_same_business_name_in_two_domains_stays_distinct(final_report):
    keys_by_name = {}
    for node in final_report.tree.nodes:
        keys_by_name.setdefault(node.business_name, set()).add(node.customer)
    assert CustomerKey("NEW", "12") in keys_by_name["恒泰设备"]
    assert CustomerKey("NEW", "47") in keys_by_name["恒泰设备"]

    collision = next(
        finding for finding in final_report.findings
        if finding.code == "same_business_name_distinct_identities"
    )
    assert "OLD::12" in collision.message
    assert "NEW::12" in collision.message
    assert "NEW::47" in collision.message

    new_12 = final_report.tree.node_for(CustomerKey("NEW", "12"))
    new_47 = final_report.tree.node_for(CustomerKey("NEW", "47"))
    assert new_12.salesforce_id == "001B00000000012"
    assert new_47.salesforce_id == "001B00000000047"
    assert new_12.customer != CustomerKey("OLD", "12")


def test_absence_from_trap_page_is_out_of_scope_and_never_completion(pre_report):
    trap_audits = [
        audit for audit in pre_report.coverage_audit
        if audit.absent_from_page_id == "ORD-NEW-P1"
    ]
    by_order = {audit.order_id: audit for audit in trap_audits}
    assert {"MNT-2026-001", "MNT-2026-002", "MNT-2026-003"} <= set(by_order)
    moved_audit = by_order["MNT-2026-002"]
    assert moved_audit.in_scope is False
    assert moved_audit.last_scope == "OLD::12"
    assert "out-of-scope" in moved_audit.inference

    assert {item.order_id for item in pre_report.completed} == {"MNT-2026-001"}
    assert {item.order_id for item in pre_report.pending_backfill} == {
        "MNT-2026-002",
        "MNT-2026-003",
    }
    moved = order_result(pre_report, "MNT-2026-002")
    assert moved.classification is RelationState.PENDING_BACKFILL
    assert moved.completion is None


def test_absence_alone_in_scope_does_not_prove_completion():
    from simple_salesforce.reconcile import Reconciler

    reconciler = Reconciler()
    ingest(
        reconciler, "P1", "order_page", 1, "OLD", "old", ["OLD::12"],
        [{"Id": "o-1", "OrderNumber": "AC-1", "Status": "Active",
          "CustomerNumber": "12", "CustomerName": "同名"}],
        "2026-11-11T08:00:00",
    )
    ingest(
        reconciler, "P2", "order_page", 2, "OLD", "old", ["OLD::12"],
        [{"Id": "o-2", "OrderNumber": "AC-2", "Status": "Active",
          "CustomerNumber": "12", "CustomerName": "同名"}],
        "2026-11-19T08:00:00",
        interval=NEW_WINDOW,
    )
    report = reconciler.reconcile_day(date(2026, 11, 20))
    assert report.completed == []
    pending_ids = {item.order_id for item in report.pending_backfill}
    assert "AC-1" in pending_ids
    audit = next(a for a in report.coverage_audit if a.order_id == "AC-1"
                 and a.absent_from_page_id == "P2")
    assert audit.in_scope is True


def test_pre_backfill_cutoff_never_stitches_impossible_tree(pre_report):
    assert pre_report.tree.node_for(CustomerKey("NEW", "47")) is None
    assert pre_report.tree.node_for(CustomerKey("NEW", "12")) is not None
    new_12_orders = {r.order_id for r in pre_report.tree.node_for(
        CustomerKey("NEW", "12")).relations}
    assert new_12_orders == {"AS-2026-0121"}

    moved_pending = order_result(pre_report, "MNT-2026-002").pending
    assert "ORD-NEW-P2" in moved_pending.missing_page_ids
    assert "ORD-NEW-P3" in moved_pending.missing_page_ids
    assert all(r.order_id != "MNT-2026-002" for r in pre_report.tree.relations())


def test_mid_cutoff_new_order_page_resolves_same_name_different_number(mid_report):
    moved = order_result(mid_report, "MNT-2026-002")
    assert moved.classification is RelationState.NEW_BINDING
    assert moved.active_relation.customer == CustomerKey("NEW", "47")
    assert moved.active_relation.directory_verified is False
    assert any(
        finding.code == "customer_directory_page_not_received"
        for finding in moved.findings
    )
    waiting = order_result(mid_report, "MNT-2026-003")
    assert waiting.pending.missing_page_ids == ("ORD-NEW-P3",)


def test_customer_source_arriving_first_cannot_rehang_old_order():
    from simple_salesforce.reconcile import Reconciler

    reconciler = Reconciler()
    ingest(
        reconciler, "C-OLD", "customer_page", 1, "OLD", "old", ["OLD::12"],
        [{"Id": "c-old-12", "CustomerNumber": "12", "Name": "同名客户"}],
        "2026-11-11T09:00:00", source_object="Account",
    )
    ingest(
        reconciler, "O-OLD", "order_page", 1, "OLD", "old", ["OLD::12"],
        [{"Id": "o-mx-1", "OrderNumber": "MX-1", "OrderKind": "Maintenance",
          "Status": "Active", "CustomerNumber": "12", "CustomerName": "同名客户"}],
        "2026-11-18T08:00:00",
    )
    ingest(
        reconciler, "C-NEW", "customer_page", 1, "NEW", "new",
        ["NEW::12", "NEW::47"],
        [
            {"Id": "c-new-12", "CustomerNumber": "12", "Name": "同名客户"},
            {"Id": "c-new-47", "CustomerNumber": "47", "Name": "同名客户"},
        ],
        "2026-11-22T10:00:00", interval=NEW_WINDOW, source_object="Account",
    )

    early_report = reconciler.reconcile_day(
        CANONICAL_DAY, receipt_cutoff="2026-11-22T11:00:00"
    )
    assert early_report.tree.relations() == []
    result = order_result(early_report, "MX-1")
    assert result.classification is RelationState.PENDING_BACKFILL
    assert result.active_relation is None

    ingest(
        reconciler, "O-NEW", "order_page", 2, "NEW", "new", ["NEW::47"],
        [{"Id": "o-mx-1", "OrderNumber": "MX-1", "OrderKind": "Maintenance",
          "Status": "Active", "TransferDate": "2026-11-18",
          "CustomerNumber": "47", "CustomerName": "同名客户"}],
        "2026-11-23T09:00:00", interval=NEW_WINDOW,
    )
    resolved = reconciler.reconcile_day(CANONICAL_DAY)
    mx = order_result(resolved, "MX-1")
    assert mx.classification is RelationState.NEW_BINDING
    assert mx.active_relation.customer == CustomerKey("NEW", "47")
    assert mx.active_relation.directory_verified is True
    assert [b.customer for b in mx.old_bindings] == [CustomerKey("OLD", "12")]


def test_conflicting_overlapping_bindings_are_pending_not_published():
    from simple_salesforce.reconcile import Reconciler

    reconciler = Reconciler()
    ingest(
        reconciler, "P-A", "order_page", 1, "NEW", "new", ["NEW::12"],
        [{"Id": "o-cf", "OrderNumber": "CF-1", "Status": "Active",
          "CustomerNumber": "12", "CustomerName": "甲"}],
        "2026-11-20T08:00:00", interval=NEW_WINDOW,
    )
    overlapping = FetchInterval(date(2026, 11, 19), date(2026, 11, 21), "overlap")
    ingest(
        reconciler, "P-B", "order_page", 2, "NEW", "new", ["NEW::47"],
        [{"Id": "o-cf", "OrderNumber": "CF-1", "Status": "Active",
          "CustomerNumber": "47", "CustomerName": "乙"}],
        "2026-11-20T09:00:00", interval=overlapping,
    )
    report = reconciler.reconcile_day(CANONICAL_DAY)
    result = order_result(report, "CF-1")
    assert result.classification is RelationState.PENDING_BACKFILL
    assert result.pending.reason is PendingReason.CONFLICTING_BINDINGS
    assert report.tree.relations() == []
    assert any(f.code == "conflicting_day_bindings" and f.severity == "error"
               for f in report.findings)


def test_historical_publication_is_immutable_after_late_pages():
    reconciler = build_canonical_reconciler(
        received_page_ids=["CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"]
    )
    publication = reconciler.publish_day(
        CANONICAL_HISTORICAL_DAY,
        receipt_cutoff=CANONICAL_CUTOFF_HISTORICAL_PUBLISH,
        note="office publication",
    )
    assert isinstance(publication, Publication)
    published_keys = {
        (r.order_number, str(r.customer), r.provenance.page_id)
        for r in publication.relations
    }
    assert ("MNT-2026-002", "OLD::12", "ORD-OLD-P1") in published_keys
    assert ("MNT-2026-003", "OLD::13", "ORD-OLD-P2") in published_keys

    for page in canonical_pages():
        if page.manifest.page_id in {"CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"}:
            continue
        from simple_salesforce.reconcile import CANONICAL_RECEIVED_AT

        received_at = CANONICAL_RECEIVED_AT.get(page.manifest.page_id)
        if received_at:
            reconciler.ingest_page(page, received_at=received_at)

    frozen_tree = reconciler.published_tree(CANONICAL_HISTORICAL_DAY)
    frozen_keys = {
        (r.order_number, str(r.customer), r.provenance.page_id)
        for r in frozen_tree.relations()
    }
    assert frozen_keys == published_keys
    assert all(r.state is RelationState.OLD_BINDING for r in frozen_tree.relations())

    queried_tree = reconciler.tree_for_day(CANONICAL_HISTORICAL_DAY)
    assert {
        (r.order_number, str(r.customer)) for r in queried_tree.relations()
    } == {("MNT-2026-001", "OLD::12"), ("MNT-2026-002", "OLD::12"),
          ("MNT-2026-003", "OLD::13")}

    fresh = reconciler.reconcile_day(CANONICAL_HISTORICAL_DAY)
    moved_hist = order_result(fresh, "MNT-2026-002")
    assert moved_hist.active_relation.customer == CustomerKey("OLD", "12")
    assert moved_hist.active_relation.state is RelationState.OLD_BINDING
    done_hist = order_result(fresh, "MNT-2026-001")
    assert done_hist.classification is not RelationState.COMPLETED

    current = reconciler.reconcile_day(CANONICAL_DAY)
    moved_current = order_result(current, "MNT-2026-002")
    assert moved_current.active_relation.customer == CustomerKey("NEW", "47")


def test_publish_is_idempotent_and_revision_keeps_original():
    reconciler = build_canonical_reconciler(
        received_page_ids=["CUST-OLD-P1", "ORD-OLD-P1", "ORD-OLD-P2"]
    )
    first = reconciler.publish_day(CANONICAL_HISTORICAL_DAY)
    second = reconciler.publish_day(CANONICAL_HISTORICAL_DAY)
    assert first is second
    revision = reconciler.publish_revision(CANONICAL_HISTORICAL_DAY, note="recheck")
    assert revision is not first
    assert reconciler.publications[CANONICAL_HISTORICAL_DAY] is first
    assert reconciler.revisions[CANONICAL_HISTORICAL_DAY][0] is revision


def test_every_relation_has_versioned_provenance_and_reads_back(final_report):
    reader = build_canonical_reconciler().source_reader()
    relations = final_report.tree.relations()
    assert relations
    for relation in relations:
        provenance = relation.provenance
        assert provenance.page_id
        assert provenance.version
        assert provenance.page_sequence >= 1
        assert provenance.interval["start"] and provenance.interval["end"]
        assert provenance.covered_scopes
        assert provenance.source_record_id
        assert provenance.received_at
        numbers = provenance.source_association_numbers
        assert numbers["order_number"] == relation.order_number
        assert numbers["customer_number"] == relation.customer.number
        assert numbers["customer_domain"] == relation.customer.domain
        readback = verify_relation_readback(relation, reader)
        assert readback.ok, [check for check in readback.checks if not check[1]]
        assert all(passed for _name, passed, _detail in readback.checks)


def test_inmemory_reader_missing_record_raises():
    reader = InMemorySourceReader()
    from simple_salesforce.reconcile import SourceRecordNotFound

    with pytest.raises(SourceRecordNotFound):
        reader.read_record(SourceRef("AfterSalesOrder", "does-not-exist"))


class FakeSalesforce:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def query_all_iter(self, query, include_deleted=False, **kwargs):
        self.queries.append((query, include_deleted))
        for row in self.rows:
            yield row


def test_daily_stream_uses_query_all_iter_lazily():
    yielded = []

    def tracking_stream(query, include_deleted=False, **kwargs):
        yielded.append("started")
        yield {"Id": "evt-1", "OrderNumber": "DAILY-1"}

    class LazyClient:
        def query_all_iter(self, query, include_deleted=False, **kwargs):
            return tracking_stream(query, include_deleted, **kwargs)

    stream = iter_daily_stream_records(LazyClient(), "SELECT Id FROM AfterSalesOrder__c")
    assert yielded == []
    records = list(stream)
    assert records[0]["OrderNumber"] == "DAILY-1"
    assert yielded == ["started"]

    fake = FakeSalesforce([
        {"Id": "a0W-MNT-002", "OrderNumber": "MNT-2026-002",
         "CustomerNumber": "47", "Status": "Active"},
    ])
    pages = list(build_daily_stream_pages(
        fake,
        "SELECT Id, OrderNumber, CustomerNumber, Status FROM AfterSalesOrder__c",
        PageManifest(
            page_id="DAILY-BASE", trip="daily_stream", version="daily-v1",
            page_sequence=1, domain="DAILY", catalog_phase="stream",
            interval=NEW_WINDOW, covered_scopes=("*",), source_object="AfterSalesOrder",
        ),
        chunk_size=10,
    ))
    assert len(pages) == 1
    assert pages[0].manifest.query.startswith("SELECT")
    assert fake.queries[0][0].startswith("SELECT Id, OrderNumber")
    assert fake.queries[0][1] is False


def test_salesforce_source_reader_reads_back_via_query_all_iter():
    reconciler = build_canonical_reconciler()
    report = reconciler.reconcile_day(
        CANONICAL_DAY,
        affected_scopes=AFFECTED_SCOPES,
        review_order_ids=AFFECTED_ORDER_IDS,
    )
    moved_relation = next(
        r for r in report.tree.relations() if r.order_id == "MNT-2026-002"
    )
    fake = FakeSalesforce([
        {
            "Id": "a0W-MNT-002",
            "OrderNumber": "MNT-2026-002",
            "CustomerNumber": "47",
            "Status": "Active",
        }
    ])
    reader = SalesforceSourceReader(
        fake, fields="Id, OrderNumber, CustomerNumber, Status"
    )
    result = verify_relation_readback(moved_relation, reader)
    assert result.ok
    soql = fake.queries[0][0]
    assert "FROM AfterSalesOrder" in soql
    assert "a0W-MNT-002" in soql
    assert "query_all_iter" not in soql


def test_scope_matching_and_interval_helpers():
    assert scope_matches("NEW::47", "NEW", "47")
    assert not scope_matches("OLD::12", "NEW", "12")
    assert scope_matches("NEW::*", "NEW", "999")
    assert scope_matches("OLD::1..99", "OLD", "42")
    assert not scope_matches("OLD::1..99", "OLD", "100")
    assert scope_matches("*", "ANY", "THING")
    interval = FetchInterval(date(2026, 11, 18), date(2026, 11, 20))
    assert interval.contains(date(2026, 11, 20))
    assert not interval.contains(date(2026, 11, 21))


def test_affected_scope_filter_excludes_complete_baseline_only_order():
    reconciler = build_canonical_reconciler()
    scoped = reconciler.reconcile_day(
        CANONICAL_DAY, affected_scopes=AFFECTED_SCOPES
    )
    scoped_ids = {item.order_id for item in scoped.order_results}
    assert "AS-2026-0009" not in scoped_ids
    assert {"MNT-2026-001", "MNT-2026-002", "MNT-2026-003", "AS-2026-0121"} == scoped_ids
    assert scoped.baseline_summary["baseline_order_count"] == 4
    assert scoped.baseline_summary["complete_through"] == CANONICAL_DAY.isoformat()

    full = reconciler.reconcile_day(CANONICAL_DAY)
    assert "AS-2026-0009" in {item.order_id for item in full.order_results}


def test_report_json_and_demo_pipeline():
    demo = run_canonical_demo()
    final = demo["report_final"]
    import json

    encoded = json.dumps(final, ensure_ascii=False)
    parsed = json.loads(encoded)
    assert parsed["day"] == "2026-11-20"
    assert {p["order_id"] for p in parsed["pending_backfill"]} == {"MNT-2026-003"}
    assert all(rb["ok"] for rb in demo["readbacks"])
    assert demo["published_historical_tree"]["nodes"][0]["customer_domain"] == "OLD"

    pre = demo["report_pre"]
    assert {p["order_id"] for p in pre["pending_backfill"]} == {
        "MNT-2026-002", "MNT-2026-003"
    }
    mid = demo["report_mid"]
    assert {p["order_id"] for p in mid["pending_backfill"]} == {"MNT-2026-003"}


def test_cli_json_and_demo(capsys):
    exit_code = main(["json"])
    assert exit_code == 0
    output = capsys.readouterr().out
    import json

    payload = json.loads(output)
    assert payload["day"] == "2026-11-20"

    exit_code = main(["demo"])
    assert exit_code == 0
    rendered = capsys.readouterr().out
    assert "确已完结" in rendered
    assert "仍待补" in rendered
    assert "MNT-2026-002" in rendered
    assert "ORD-NEW-P3" in rendered
    assert "2026-11-14" in rendered


def test_module_is_importable_as_package_submodule():
    import simple_salesforce.reconcile as reconcile_module

    assert reconcile_module.Reconciler is not None
    assert hasattr(reconcile_module, "iter_daily_stream_records")
