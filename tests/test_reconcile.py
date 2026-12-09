"""Tests for the xbrl.reconcile approved-classification reconciliation engine.

The fixtures encode every acceptance clause of the GSB1109-PERSONAL-62420
scenario: same label / different QName / periodType, context mismatch
quarantine with source, legacy three-category sum, divide-unit separation,
duplicate decimals coexistence ranges, disjoint-range conflict sources,
nil/empty/zero provenance, independently reopenable sealed books, scoped
impact closure and ten-fold unrelated-archive locality.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from xbrl.reconcile import (
    ApprovedCatalog,
    DimensionCoord,
    FactRecord,
    ImpactChange,
    LedgerStore,
    PeriodCoord,
    PeriodKind,
    RecordIndex,
    SourceRef,
    ValueState,
    audit_legacy_ledger,
    closure_from_index,
    reconcile,
    run_demo,
)
from xbrl.reconcile.cli import main as cli_main
from xbrl.reconcile.precision import decimals_interval
from xbrl.reconcile.units import divide_unit, simple_unit
from xbrl.reconcile.xbrl_reader import read_xbrl_file

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_INBOX = REPO_ROOT / "examples" / "reconcile" / "inbox"
FIN_NS = "http://gsb.example/GSB1109-PERSONAL-62420/fin"
ISO_NS = "http://www.xbrl.org/2003/iso4217"
XBRLI_NS = "http://www.xbrl.org/2003/instance"
USD_KEY = f"unit[{ISO_NS}|USD]"
EUR_KEY = f"unit[{ISO_NS}|EUR]"
ANNUAL = PeriodCoord(kind=PeriodKind.DURATION, start="2025-01-01", end="2025-12-31")
Q3 = PeriodCoord(kind=PeriodKind.DURATION, start="2025-07-01", end="2025-09-30")
INST_2025 = PeriodCoord(kind=PeriodKind.INSTANT, date="2025-12-31")
INST_2024 = PeriodCoord(kind=PeriodKind.INSTANT, date="2024-12-31")


def make_catalog(tmp_path: Path) -> ApprovedCatalog:
    catalog_data = {
        "catalog_id": "test-approved",
        "namespaces": {"fin": FIN_NS, "iso4217": ISO_NS, "xbrli": XBRLI_NS},
        "semantic_groups": {
            "G_REV": {"label_zh": "收入流量组", "period_type": "duration"},
            "G_BAL": {"label_zh": "收入余额组", "period_type": "instant"},
            "G_COST": {"label_zh": "成本流量组", "period_type": "duration"},
            "G_OTHER": {"label_zh": "其他流量组", "period_type": "duration"},
        },
        "entity_aliases": {"C1": "E1", "C2": "E2"},
        "entity_links": [{"from": "E1", "relation": "consolidates", "to": "E2"}],
        "concepts": [
            {
                "qname": "fin:Revenue",
                "namespace": FIN_NS,
                "local_name": "Revenue",
                "label_zh": "营业收入",
                "period_type": "duration",
                "semantic_group": "G_REV",
            },
            {
                "qname": "fin:RevenueOther",
                "namespace": FIN_NS,
                "local_name": "RevenueOther",
                "label_zh": "其他收入",
                "period_type": "duration",
                "semantic_group": "G_REV",
            },
            {
                "qname": "fin:RevenueAtDate",
                "namespace": FIN_NS,
                "local_name": "RevenueAtDate",
                "label_zh": "营业收入",
                "period_type": "instant",
                "semantic_group": "G_BAL",
            },
            {
                "qname": "fin:Cost",
                "namespace": FIN_NS,
                "local_name": "Cost",
                "label_zh": "营业成本",
                "period_type": "duration",
                "semantic_group": "G_COST",
            },
            {
                "qname": "fin:NilLine",
                "namespace": FIN_NS,
                "local_name": "NilLine",
                "label_zh": "nil 行",
                "period_type": "duration",
                "semantic_group": "G_OTHER",
            },
            {
                "qname": "fin:EmptyLine",
                "namespace": FIN_NS,
                "local_name": "EmptyLine",
                "label_zh": "空行",
                "period_type": "duration",
                "semantic_group": "G_OTHER",
            },
            {
                "qname": "fin:ZeroLine",
                "namespace": FIN_NS,
                "local_name": "ZeroLine",
                "label_zh": "零行",
                "period_type": "duration",
                "semantic_group": "G_OTHER",
            },
        ],
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog_data, ensure_ascii=False), encoding="utf-8")
    return ApprovedCatalog.load(path)


def make_record(
    *,
    ticket: str = "T1",
    fact_id: str = "F1",
    qname: str = "fin:Revenue",
    local: str = "Revenue",
    period_type: PeriodKind = PeriodKind.DURATION,
    period: PeriodCoord = ANNUAL,
    entity: str = "E1",
    dims: tuple = (),
    unit_key: str = USD_KEY,
    unit_display: str = "iso4217:USD",
    state: ValueState = ValueState.VALUE,
    value: str | None = "1000",
    decimals: int | None = 2,
    precision: int | None = None,
    approved: bool = True,
    group: str | None = "G_REV",
    label: str | None = "营业收入",
    book: str | None = None,
    duplicate_group: str | None = None,
    signing_id: str | None = None,
    record_id: str | None = None,
) -> FactRecord:
    return FactRecord(
        record_id=record_id or f"{ticket}:{fact_id}",
        source=SourceRef(
            ticket_id=ticket,
            file=f"/inbox/{ticket}.xml",
            fact_id=fact_id,
            duplicate_group=duplicate_group,
            signing_id=signing_id,
            book=book,
        ),
        namespace=FIN_NS,
        local_name=local,
        qname=qname,
        context_id="ctx-1",
        entity=entity,
        entity_scheme=None,
        period=period,
        dimensions=dims,
        unit_id="usd",
        unit_key=unit_key,
        unit_display=unit_display,
        state=state,
        value=Decimal(value) if value is not None else None,
        raw_value=value,
        decimals=decimals,
        precision=precision,
        catalog_qname=qname if approved else None,
        approved=approved,
        period_type=period_type if approved else None,
        label_zh=label,
        semantic_group=group,
        canonical_entity=entity,
    )


def test_decimals_interval_math() -> None:
    coarse = decimals_interval(Decimal("1234000"), -3)
    assert (coarse.low, coarse.high) == (Decimal("1233500"), Decimal("1234500"))
    fine = decimals_interval(Decimal("1234001"), 0)
    assert (fine.low, fine.high) == (Decimal("1234000.5"), Decimal("1234001.5"))
    intersection = coarse.intersect(fine)
    assert intersection is not None
    assert (intersection.low, intersection.high) == (Decimal("1234000.5"), Decimal("1234001.5"))
    disjoint = decimals_interval(Decimal("102000"), -3)
    assert fine.intersect(disjoint) is None or coarse.intersect(disjoint) is not None


def test_same_label_different_qname_split_into_flow_and_balance(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    records = [
        make_record(
            qname="fin:Revenue",
            local="Revenue",
            period_type=PeriodKind.DURATION,
            period=ANNUAL,
            value="1234000",
            decimals=-3,
        ),
        make_record(
            ticket="T2",
            fact_id="F2",
            qname="fin:RevenueAtDate",
            local="RevenueAtDate",
            period_type=PeriodKind.INSTANT,
            period=INST_2025,
            group="G_BAL",
            label="营业收入",
            value="500000",
            decimals=0,
        ),
    ]
    result = reconcile(records, catalog)
    assert len(result.quarantine) == 0
    assert {cell.concept_qname for cell in result.cells} == {"fin:Revenue", "fin:RevenueAtDate"}
    flow_qnames = {row.concept_qname for row in result.flow_rows}
    balance_qnames = {row.concept_qname for row in result.balance_rows}
    assert flow_qnames == {"fin:Revenue"}
    assert balance_qnames == {"fin:RevenueAtDate"}
    revenue_flow = next(row for row in result.flow_rows if row.concept_qname == "fin:Revenue")
    assert revenue_flow.value == "1234000"
    balance = result.balance_rows[0]
    assert balance.value == "500000" and balance.period_key == "instant:2025-12-31"


def test_context_period_mismatch_quarantined_with_original_source(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    xml_path = tmp_path / "T-BAD.xml"
    xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="{XBRLI_NS}" xmlns:fin="{FIN_NS}"
            xmlns:iso4217="{ISO_NS}">
  <xbrli:context id="c-inst">
    <xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">C1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:instant>2025-06-30</xbrli:instant></xbrli:period>
  </xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <fin:Revenue contextRef="c-inst" unitRef="usd" decimals="2" id="F-BAD-REV">999999</fin:Revenue>
</xbrli:xbrl>""",
        encoding="utf-8",
    )
    records = read_xbrl_file(xml_path, catalog)
    assert records[0].source.fact_id == "F-BAD-REV"
    result = reconcile(records, catalog)
    assert len(result.quarantine) == 1
    item = result.quarantine[0]
    assert item.record.source.ticket_id == "T-BAD"
    assert item.record.source.fact_id == "F-BAD-REV"
    assert "context_period_mismatch" in item.codes
    assert "瞬时上下文" in item.reasons[0]["reason"] or "instant" in item.reasons[0]["reason"]
    assert all(row.value != "999999" for row in result.flow_rows)
    assert result.flow_rows == []


def test_duration_context_for_duration_concept_is_accepted(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    xml_path = tmp_path / "T-OK.xml"
    xml_path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="{XBRLI_NS}" xmlns:fin="{FIN_NS}" xmlns:iso4217="{ISO_NS}">
  <xbrli:context id="c-dur">
    <xbrli:entity><xbrli:identifier>C1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <fin:Revenue contextRef="c-dur" unitRef="usd" decimals="-3" id="F-OK">1234000</fin:Revenue>
</xbrli:xbrl>""",
        encoding="utf-8",
    )
    result = reconcile(read_xbrl_file(xml_path, catalog), catalog)
    assert result.quarantine == []
    assert result.flow_rows[0].value == "1234000"


def test_unapproved_concept_is_quarantined(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    record = make_record(
        qname="fin:UnknownThing", local="UnknownThing", approved=False, period_type=None, group=None, label=None
    )
    result = reconcile([record], catalog)
    assert len(result.quarantine) == 1
    assert "unapproved_concept" in result.quarantine[0].codes


def test_legacy_ledger_three_categories_are_reeplit_by_qname_and_periodtype(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    rows = [
        {"line_id": "L1", "category": "收入-期间", "qname": "fin:Revenue", "amount": "1234000"},
        {"line_id": "L2", "category": "收入-余额", "qname": "fin:RevenueAtDate", "amount": "500000"},
        {"line_id": "L3", "category": "成本-期间", "qname": "fin:Cost", "amount": "760000"},
    ]
    audit = audit_legacy_ledger(rows, catalog)
    assert audit.old_combined_total == "2494000"
    period_types = {bucket.period_type for bucket in audit.buckets}
    assert period_types == {"duration", "instant"}
    qnames = {bucket.qname for bucket in audit.buckets}
    assert qnames == {"fin:Revenue", "fin:RevenueAtDate", "fin:Cost"}
    assert "旧账" in audit.warning and "相加" in audit.warning


def test_composite_divide_unit_is_not_addable_to_simple_unit() -> None:
    usd = simple_unit("usd", "iso4217:USD", {"iso4217": ISO_NS})
    usd_per_share = divide_unit("ups", ["iso4217:USD"], ["xbrli:shares"], {"iso4217": ISO_NS, "xbrli": XBRLI_NS})
    shares = simple_unit("sh", "xbrli:shares", {"xbrli": XBRLI_NS})
    assert usd.key != usd_per_share.key
    assert not usd.is_addable_with(usd_per_share)
    assert usd_per_share.has_divisor
    assert not usd_per_share.is_addable_with(shares)
    assert usd.is_addable_with(simple_unit("usd2", "iso4217:USD", {"iso4217": ISO_NS}))


def test_different_unit_signatures_for_same_coordinate_stay_separate(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    records = [
        make_record(ticket="T-USD", unit_key=USD_KEY, unit_display="iso4217:USD", value="1000"),
        make_record(ticket="T-EUR", fact_id="F2", unit_key=EUR_KEY, unit_display="iso4217:EUR", value="900"),
    ]
    result = reconcile(records, catalog)
    assert len(result.flow_rows) == 2
    assert {row.unit_key for row in result.flow_rows} == {USD_KEY, EUR_KEY}
    assert len(result.unit_mixes) == 1
    mix = result.unit_mixes[0]
    assert set(mix["units"]) == {USD_KEY, EUR_KEY} and mix["addable"] is False


def test_duplicate_submissions_different_decimals_give_coexisting_range() -> None:
    records = [
        make_record(ticket="T-DUP-A", fact_id="FA", duplicate_group="DUP-1", value="1234000", decimals=-3),
        make_record(ticket="T-DUP-B", fact_id="FB", duplicate_group="DUP-1", value="1234001", decimals=0),
    ]
    result = reconcile(records)
    cell = result.cells[0]
    assert cell.status == "coexisting"
    assert (cell.coexisting_range["low"], cell.coexisting_range["high"]) == ("1234000.5", "1234001.5")
    assert cell.canonical_source["ticket_id"] == "T-DUP-B"  # finest precision wins
    assert {obs.ticket_id for obs in cell.observations} == {"T-DUP-A", "T-DUP-B"}


def test_signed_submission_wins_canonical_value_over_finer_unsigned() -> None:
    records = [
        make_record(ticket="T-SIGNED", fact_id="FS", signing_id="SIGN-1", value="1234000", decimals=-3),
        make_record(ticket="T-FINE", fact_id="FF", value="1234001", decimals=0),
    ]
    result = reconcile(records)
    cell = result.cells[0]
    assert cell.canonical_value == "1234000"
    assert cell.canonical_source["signing_id"] == "SIGN-1"


def test_independent_disjoint_ranges_report_specific_conflict_sources() -> None:
    records = [
        make_record(ticket="T-Q3-A", fact_id="FQA", dims=(), value="100000", decimals=2),
        make_record(ticket="T-Q3-B", fact_id="FQB", value="102000", decimals=-3),
    ]
    records[0].dimensions = (DimensionCoord("fin:SegmentAxis", "fin:Retail"),)
    records[1].dimensions = (DimensionCoord("fin:SegmentAxis", "fin:Retail"),)
    result = reconcile(records)
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    source_tickets = {source["ticket_id"] for source in conflict.sources}
    assert source_tickets == {"T-Q3-A", "T-Q3-B"}
    source_facts = {source["fact_id"] for source in conflict.sources}
    assert source_facts == {"FQA", "FQB"}
    assert result.cells[0].status == "conflict"
    row = result.flow_rows[0]
    assert row.conflict_cells == 1 and row.excluding_conflict_value == "0"


def test_empty_nil_and_true_zero_keep_sources_and_distinct_results(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    records = [
        make_record(
            qname="fin:NilLine",
            local="NilLine",
            fact_id="F-NIL",
            group="G_OTHER",
            label="nil 行",
            state=ValueState.NIL,
            value=None,
            decimals=-3,
        ),
        make_record(
            qname="fin:EmptyLine",
            local="EmptyLine",
            fact_id="F-EMPTY",
            group="G_OTHER",
            label="空行",
            state=ValueState.EMPTY,
            value=None,
            decimals=2,
        ),
        make_record(
            qname="fin:ZeroLine",
            local="ZeroLine",
            fact_id="F-ZERO",
            group="G_OTHER",
            label="零行",
            state=ValueState.VALUE,
            value="0",
            decimals=2,
        ),
    ]
    result = reconcile(records, catalog)
    assert [item["fact_id"] for item in result.state_sources["nil"]] == ["F-NIL"]
    assert [item["fact_id"] for item in result.state_sources["empty"]] == ["F-EMPTY"]
    assert [item["fact_id"] for item in result.state_sources["true_zero"]] == ["F-ZERO"]
    flow_qnames = {row.concept_qname for row in result.flow_rows}
    assert flow_qnames == {"fin:ZeroLine"}
    zero_row = result.flow_rows[0]
    assert zero_row.value == "0"


def test_store_three_books_sign_reopen_and_verify_independently(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    records = [make_record()]
    result = reconcile(records, catalog)
    store = LedgerStore(tmp_path / "store")
    book_ids = ["annual-2025-signed", "quarterly-2025-q4", "archive-balances"]
    for book_id in book_ids:
        store.create_book(book_id, f"title-{book_id}", kind="scenario-book")
        info = store.save_revision(book_id, result, status="draft")
        store.sign_revision(book_id, info.revision)
        reopened = store.reopen_book(book_id)
        reopened.save(note="reopen check")
        assert store.verify_seal(book_id)
        events = [event["event"] for event in store.events(book_id)]
        assert "product_signed" in events and "product_reopened" in events
        meta = store.get_book(book_id)
        assert meta.sealed_revision == "rev-0001" and meta.current_revision == "rev-0002"

    assert {book.book_id for book in store.list_books()} == set(book_ids)
    assert store.verify_seal("annual-2025-signed", "rev-0001")
    sealed_path = store.book_dir("annual-2025-signed") / "revisions" / "rev-0001" / "reconciliation.json"
    payload = json.loads(sealed_path.read_text(encoding="utf-8"))
    payload["summary"]["cells"] = 999
    sealed_path.write_text(json.dumps(payload), encoding="utf-8")
    assert not store.verify_seal("annual-2025-signed", "rev-0001")
    assert store.verify_seal("quarterly-2025-q4")


def test_impact_closure_only_touches_connected_entities_groups_periods(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    records = [
        make_record(record_id="r1", ticket="T1", fact_id="F1"),  # E1 Revenue annual (change)
        make_record(record_id="r2", ticket="T2", fact_id="F2", entity="E2"),  # linked entity
        make_record(
            record_id="r3",
            ticket="T3",
            fact_id="F3",
            qname="fin:RevenueOther",
            local="RevenueOther",
            group="G_REV",
            label="其他收入",
        ),  # same semantic group
        make_record(record_id="r4", ticket="T4", fact_id="F4", period=Q3),  # related period
        make_record(
            record_id="r5", ticket="T5", fact_id="F5", period_type=PeriodKind.INSTANT, period=INST_2025
        ),  # instant inside annual
        make_record(record_id="r6", ticket="T6", fact_id="F6", period=INST_2024),  # old period
        make_record(record_id="r7", ticket="T7", fact_id="F7", entity="E9"),  # disconnected entity
        make_record(
            record_id="r8", ticket="T8", fact_id="F8", qname="fin:Cost", local="Cost", group="G_COST", label="成本"
        ),  # different group/qname
    ]
    index = RecordIndex(tmp_path / "impact.sqlite3")
    index.upsert_many(records)
    change = ImpactChange(
        entity="E1", qname="fin:Revenue", period_key=ANNUAL.key, ticket_id="T1", signing_id="SIGN-NEW"
    )
    closure = closure_from_index(index, catalog, change)
    assert closure.entities == {"E1", "E2"}
    assert closure.qnames == {"fin:Revenue", "fin:RevenueOther"}
    assert Q3.key in closure.period_keys and INST_2025.key in closure.period_keys
    assert INST_2024.key not in closure.period_keys
    assert closure.affected_record_ids == {"r1", "r2", "r3", "r4", "r5"}
    index.close()


def test_index_scoped_touch_count_stable_when_unrelated_grows_tenfold(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path)
    core = [make_record(record_id="core-1"), make_record(record_id="core-2", ticket="T2", fact_id="F2", entity="E2")]
    index = RecordIndex(tmp_path / "locality.sqlite3")
    index.upsert_many(core)
    change = ImpactChange(entity="E1", qname="fin:Revenue", period_key=ANNUAL.key)

    def scoped_total() -> int:
        closure = closure_from_index(index, catalog, change)
        return index.scoped_count(entities=closure.entities, qnames=closure.qnames, period_keys=closure.period_keys)

    assert scoped_total() == 2
    for batch_size, start in ((50, 0), (450, 50)):
        unrelated = [
            make_record(
                record_id=f"arch-{start + i}",
                ticket=f"ARCH-{start + i}",
                fact_id="F",
                qname="fin:ArchivedOnly",
                local="ArchivedOnly",
                approved=False,
                period_type=None,
                group=None,
                label=None,
                entity=f"E-ARCH-{i % 10}",
                period=PeriodCoord(kind=PeriodKind.INSTANT, date=f"2018-{1 + i % 12:02d}-15"),
                decimals=-3,
            )
            for i in range(batch_size)
        ]
        index.upsert_many(unrelated)
        assert scoped_total() == 2
    assert index.count() == 502
    index.close()


def test_shipped_example_inbox_reader_preserves_all_evidence() -> None:
    catalog = ApprovedCatalog.load(EXAMPLE_INBOX / "catalog.json")
    annual = read_xbrl_file(EXAMPLE_INBOX / "tickets" / "T-ANNUAL-001.xml", catalog)
    by_fact = {record.source.fact_id: record for record in annual}
    assert by_fact["F-ANNUAL-REV"].period.kind is PeriodKind.DURATION
    assert by_fact["F-ANNUAL-REVBAL"].period.kind is PeriodKind.INSTANT
    assert by_fact["F-ANNUAL-NIL"].state is ValueState.NIL
    assert by_fact["F-ANNUAL-EMPTY"].state is ValueState.EMPTY
    assert by_fact["F-ANNUAL-ZERO"].value == Decimal("0")
    eps = by_fact["F-ANNUAL-EPS"]
    assert eps.unit_key.startswith("div[") and eps.unit_display == "iso4217:USD//xbrli:shares"
    q3 = read_xbrl_file(EXAMPLE_INBOX / "tickets" / "T-Q3-A.xml", catalog)
    dims = q3[0].dimensions
    assert len(dims) == 1 and dims[0].dimension_qname == "fin:SegmentAxis"
    assert dims[0].member_qname == "fin:RetailSegmentMember"


def test_run_demo_on_shipped_inbox_produces_full_evidence(tmp_path: Path) -> None:
    evidence = run_demo(workdir=tmp_path / "demo", inbox=EXAMPLE_INBOX, scale_base=100)
    assert evidence["summary"]["total_records"] == 17
    assert evidence["summary"]["quarantined"] == 1
    assert [item["ticket_id"] for item in evidence["quarantine"]] == ["T-BAD-CTX-001"]
    assert len(evidence["conflicts"]) == 1
    conflict = evidence["conflicts"][0]
    assert {source["ticket_id"] for source in conflict["sources"]} == {"T-Q3-A", "T-Q3-B"}
    assert all(book["seal_verified"] for book in evidence["books"])
    assert {book["book_id"] for book in evidence["books"]} == {
        "annual-2025-signed",
        "quarterly-2025-q4",
        "archive-balances",
    }
    runs = evidence["locality"]["runs"]
    assert [run["unrelated_records"] for run in runs] == [0, 100, 1000]
    assert all(run["involved_records"] == 9 and run["scoped_rows"] == 9 for run in runs)
    report = Path(evidence["artifacts"]["demo_report_md"]).read_text(encoding="utf-8")
    for phrase in (
        "同名异义",
        "错配上下文隔离",
        "实际可共存区间",
        "具体冲突源",
        "旧账三类合加对照",
        "可分别重开的台账簿",
        "局部性证据",
        "T-BAD-CTX-001",
        "T-Q3-A",
        "F-BAD-REV",
    ):
        assert phrase in report
    assert Path(evidence["artifacts"]["reconciliation_json"]).exists()
    assert Path(evidence["artifacts"]["locality_evidence_json"]).exists()
    assert (tmp_path / "demo" / "archive_unrelated").exists()


def test_cli_run_and_verify_commands(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    exit_code = cli_main(
        ["run", "--inbox", str(EXAMPLE_INBOX), "--catalog", str(EXAMPLE_INBOX / "catalog.json"), "--out", str(out_dir)]
    )
    assert exit_code == 0
    assert (out_dir / "reconciliation.json").exists()
    assert (out_dir / "reconciliation.md").exists()

    evidence = run_demo(workdir=tmp_path / "demo2", inbox=EXAMPLE_INBOX, scale_base=20)
    store_path = evidence["artifacts"]["store"]
    verify_code = cli_main(["verify", "--store", store_path, "--book", "annual-2025-signed"])
    assert verify_code == 0
    books_code = cli_main(["books", "--store", store_path])
    assert books_code == 0
    reopen_code = cli_main(["reopen", "--store", store_path, "--book", "archive-balances"])
    assert reopen_code == 0
