"""GSB1109 acceptance tests for the monthly journal-type ranking.

The acceptance contract (see task prompt) is exercised end to end with
Habanero's native :class:`~habanero.WorksQuery` objects sent to an offline
``httpx2.MockTransport`` double:

* every probe is a ``rows=0`` ``type-name:<limit>`` query (actual zero rows,
  actual facet limit) with the partition filter bundle;
* the double returns Crossref-shaped facet envelopes; only aggregate
  ``total-results`` and facet counts are read — no works are downloaded and
  counts are never expanded one row per item;
* the exact 甲/乙 ten-item story is replayed at every evidence stage,
  including the two feasible shares that produce different rankings;
* a conflicting same-edition duplicate quarantines that edition (退复核)
  without cherry-picking, while another edition is assessed on its own.
"""

from __future__ import annotations

import httpx2
import pytest

from habanero import Crossref
from habanero.monthly_ranking import (
    EditionInReviewError,
    FacetReceipt,
    FacetRequest,
    FacetRow,
    MonthlyRanking,
    PartitionSpec,
    RankingOrder,
    collect_receipts,
    reconcile,
)

TYPES = ("A", "B", "C")
EDITION = "2026-11"
OCTOBER = "2026-10"
ISSN_JIA = "1109-5991"
ISSN_YI = "1109-5992"
FILTER_JIA = f"issn:{ISSN_JIA}"
FILTER_YI = f"issn:{ISSN_YI}"


def make_order(edition: str = EDITION) -> RankingOrder:
    return RankingOrder(
        catalog_id="GSB1109-FROZEN-CATALOG-59937",
        edition=edition,
        types=TYPES,
        partitions=(
            PartitionSpec("甲", facet_limit=1, filters={"issn": ISSN_JIA}),
            PartitionSpec("乙", facet_limit=1, filters={"issn": ISSN_YI}),
        ),
    )


def facet_envelope(total: int, rows: list[tuple[str, int]]) -> dict:
    """Crossref-shaped rows=0 facet response (items deliberately empty)."""
    return {
        "status": "ok",
        "message-type": "work-list",
        "message": {
            "items": [],
            "items-per-page": 0,
            "total-results": total,
            "facets": {
                "type-name": {
                    "name": "type-name",
                    "display-name": "Type Name",
                    "values": [
                        {"value": type_name, "count": count}
                        for type_name, count in rows
                    ],
                }
            },
        },
    }


def make_offline_cr(script: dict[tuple[str, str], dict]):
    """Build a Crossref wired to a MockTransport double and a call log.

    The double refuses any request that is not a ``rows=0`` facet probe, so
    the wire-level zero-row contract is enforced by the test double itself.
    """
    calls: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        params = dict(request.url.params)
        calls.append(
            {"path": request.url.path, "params": params, "url": str(request.url)}
        )
        if params.get("rows") != "0":
            raise AssertionError(
                f"only rows=0 facet probes are accepted, got rows={params.get('rows')!r}"
            )
        key = (params.get("filter"), params.get("facet"))
        if key not in script:
            raise AssertionError(
                f"unexpected offline request {key}; scripted={sorted(script)}"
            )
        return httpx2.Response(200, json=script[key])

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    cr = Crossref(client=client, retries=0)
    return cr, calls


def story_script(*, conflict_jia_top2: list[tuple[str, int]] | None = None):
    jia_top2 = conflict_jia_top2 or [("A", 6), ("B", 4)]
    jia_wire_rows = list(reversed(jia_top2))  # shuffled on the wire
    return {
        (FILTER_JIA, "type-name:1"): facet_envelope(10, [("A", 6)]),
        (FILTER_YI, "type-name:1"): facet_envelope(10, [("C", 6)]),
        # Deliberately out of count order on the wire to prove canonical sort.
        (FILTER_JIA, "type-name:2"): facet_envelope(10, jia_wire_rows),
        (FILTER_YI, "type-name:2"): facet_envelope(10, [("B", 4), ("C", 6)]),
    }


def receipt(partition, limit, rows, total, edition=EDITION, rid=""):
    return FacetReceipt(
        partition=partition,
        edition=edition,
        limit=limit,
        rows=tuple(FacetRow(t, c) for t, c in rows),
        total=total,
        receipt_id=rid,
    )


# ---------------------------------------------------------------------------
# Wire-level acceptance: native WorksQuery -> offline double
# ---------------------------------------------------------------------------


def test_native_queries_send_zero_rows_and_actual_facet_limits():
    order = make_order()
    cr, calls = make_offline_cr(story_script())
    requests = [
        FacetRequest("甲", 1, receipt_id="jia-top1"),
        FacetRequest("乙", 1, receipt_id="yi-top1"),
        FacetRequest("甲", 2, receipt_id="jia-top2"),
        FacetRequest("乙", 2, receipt_id="yi-top2"),
    ]

    collected = collect_receipts(cr, order, requests)

    assert len(calls) == 4
    by_key = {(c["params"].get("filter"), c["params"].get("facet")): c for c in calls}
    assert set(by_key) == {
        (FILTER_JIA, "type-name:1"),
        (FILTER_YI, "type-name:1"),
        (FILTER_JIA, "type-name:2"),
        (FILTER_YI, "type-name:2"),
    }
    for call in calls:
        assert call["path"] == "/works"
        assert call["params"]["rows"] == "0"  # 实际零行
        assert "cursor" not in call["params"]
        assert call["params"]["facet"].startswith("type-name:")

    # The CollectedFacet records expose the exact native query object + URL.
    for index, item in enumerate(collected):
        assert item.query.__class__.__name__ == "WorksQuery"
        assert item.params["rows"] == "0"
        assert item.url == calls[index]["url"]

    jia_top2 = next(c for c in collected if c.receipt.receipt_id == "jia-top2")
    assert jia_top2.receipt.total == 10
    assert jia_top2.receipt.limit == 2
    # Wire rows arrived B=4 then A=6; canonicalization restores count-desc order.
    assert jia_top2.receipt.rows == (FacetRow("A", 6), FacetRow("B", 4))
    assert jia_top2.response["message"]["items"] == []

    yi_top2 = next(c for c in collected if c.receipt.receipt_id == "yi-top2")
    assert yi_top2.receipt.rows == (FacetRow("C", 6), FacetRow("B", 4))
    assert yi_top2.receipt.partition == "乙"


def test_collected_evidence_drives_full_three_stage_story():
    order = make_order()
    cr, calls = make_offline_cr(story_script())
    collected = collect_receipts(
        cr,
        order,
        [
            FacetRequest("甲", 1, receipt_id="jia-top1"),
            FacetRequest("乙", 1, receipt_id="yi-top1"),
            FacetRequest("甲", 2, receipt_id="jia-top2"),
            FacetRequest("乙", 2, receipt_id="yi-top2"),
        ],
    )
    receipts = {c.receipt.receipt_id: c.receipt for c in collected}
    ledger = MonthlyRanking(order)

    # Stage 0: only the two top-1 daily snapshots (A=6 in 甲, C=6 in 乙).
    ledger.add(receipts["jia-top1"])
    ledger.add(receipts["yi-top1"])
    stage0 = ledger.assess()
    assert stage0.status == "undetermined"
    assert stage0.bounds == {"A": (6, 10), "B": (0, 8), "C": (6, 10)}
    assert stage0.query_rank(1).possible_types == ("A", "B", "C")
    # Absent types are solved jointly, not pinned to zero.
    assert stage0.partition_reports["乙"].bounds["A"] == (0, 4)
    assert stage0.partition_reports["乙"].bounds["B"] == (0, 4)
    assert stage0.partition_reports["甲"].bounds["B"] == (0, 4)

    # Stage 1: supplement 甲 same-edition top-2 -> A=6, B=4 (甲 fully known).
    ledger.add(receipts["jia-top2"])
    stage1 = ledger.assess()
    assert stage1.status == "undetermined"
    assert stage1.bounds == {"A": (6, 10), "B": (4, 8), "C": (6, 6)}
    assert stage1.query_rank(1).possible_types == ("A", "B")
    assert stage1.partition_reports["甲"].fixed == {"A": 6, "B": 4}
    # C is absent from the top-2 table but the total pins its true bound to 0.
    assert stage1.partition_reports["甲"].bounds["C"] == (0, 0)

    # Stage 2: supplement 乙 same-edition top-2 -> C=6, B=4; B=8 confirmed.
    ledger.add(receipts["yi-top2"])
    stage2 = ledger.assess()
    assert stage2.status == "issued"
    assert stage2.issued_ranking == ("B", "A", "C")
    assert stage2.bounds == {"A": (6, 6), "B": (8, 8), "C": (6, 6)}
    assert stage2.query_rank(1).possible_types == ("B",)
    assert stage2.query_rank(2).possible_types == ("A",)
    assert stage2.query_rank(3).possible_types == ("C",)

    # Exactly four aggregate probes; no paging / item downloads happened.
    assert len(calls) == 4
    assert all(c["params"]["rows"] == "0" for c in calls)


def test_two_witness_shares_reproduce_the_two_narrative_outcomes():
    order = make_order()
    jia1 = receipt("甲", 1, [("A", 6)], 10, rid="jia1")
    yi1 = receipt("乙", 1, [("C", 6)], 10, rid="yi1")
    jia2 = receipt("甲", 2, [("A", 6), ("B", 4)], 10, rid="jia2")

    stage1 = reconcile(order, [jia1, yi1, jia2])
    assert stage1.status == "undetermined"
    winners = {w.ranking[0]: w for w in stage1.witnesses}
    assert tuple(winners)[:2] == ("A", "B") or set(winners) == {"A", "B"}

    a_witness = winners["A"]
    b_witness = winners["B"]
    assert a_witness.partitions == {
        "甲": {"A": 6, "B": 4, "C": 0},
        "乙": {"A": 4, "B": 0, "C": 6},
    }
    assert a_witness.totals == {"A": 10, "B": 4, "C": 6}
    assert a_witness.ranking[0] == "A"
    assert b_witness.partitions == {
        "甲": {"A": 6, "B": 4, "C": 0},
        "乙": {"A": 0, "B": 4, "C": 6},
    }
    assert b_witness.totals == {"A": 6, "B": 8, "C": 6}
    assert b_witness.ranking == ("B", "A", "C")

    # The same pair of feasible shares is already visible at stage 0, where
    # the 甲 B=4 split is itself only one feasible residual allocation.
    stage0 = reconcile(order, [jia1, yi1])
    stage0_winners = {w.ranking[0]: w for w in stage0.witnesses}
    assert stage0_winners["B"].totals == {"A": 6, "B": 8, "C": 6}
    assert stage0_winners["A"].totals == {"A": 10, "B": 4, "C": 6}


# ---------------------------------------------------------------------------
# Conflict governance: edition returned for review, no cherry-picking
# ---------------------------------------------------------------------------


def test_conflicting_same_edition_top2_quarantines_edition_over_wire():
    order = make_order()
    script = story_script(conflict_jia_top2=[("A", 7), ("B", 3)])
    cr, calls = make_offline_cr(script)
    collected = collect_receipts(
        cr,
        order,
        [
            FacetRequest("甲", 1, receipt_id="jia-top1"),
            FacetRequest("乙", 1, receipt_id="yi-top1"),
            FacetRequest("甲", 2, receipt_id="jia-conflict"),
        ],
    )
    receipts = [c.receipt for c in collected]
    ledger = MonthlyRanking(order)
    ledger.add_many(receipts)

    # A consistent October edition exists in the same ledger.
    ledger.add(
        receipt("甲", 2, [("A", 5), ("B", 3)], 8, edition=OCTOBER, rid="oct-jia")
    )
    ledger.add(receipt("乙", 2, [("C", 5), ("B", 3)], 8, edition=OCTOBER, rid="oct-yi"))

    november = ledger.assess(EDITION)
    assert november.status == "review"
    kinds = {c.kind for c in november.conflicts}
    assert "count_mismatch" in kinds
    assert november.issued_ranking is None
    assert november.shares == []
    answer = november.query_rank(1)
    assert answer.status == "review"
    assert answer.possible_types == ()
    with pytest.raises(EditionInReviewError):
        november.require_issued()

    # The conflict record was still received and recorded as partition evidence.
    jia_report = november.partition_reports["甲"]
    assert any(c.kind == "count_mismatch" for c in jia_report.conflicts)
    assert len(calls) == 3
    assert all(c["params"]["rows"] == "0" for c in calls)

    # The other edition is assessed on its own version and issues normally.
    october = ledger.assess(OCTOBER)
    assert october.status == "issued"
    assert october.issued_ranking == ("B", "A", "C")
    assert october.bounds == {"A": (5, 5), "B": (6, 6), "C": (5, 5)}


def test_two_incompatible_top2_tables_are_not_merged_by_picking_parts():
    order = make_order()
    jia1 = receipt("甲", 1, [("A", 6)], 10, rid="j1")
    jia2 = receipt("甲", 2, [("A", 6), ("B", 4)], 10, rid="j2")
    alt = receipt("甲", 2, [("A", 6), ("C", 4)], 10, rid="j2-alt")
    yi1 = receipt("乙", 1, [("C", 6)], 10, rid="y1")

    report = reconcile(order, [jia1, jia2, alt, yi1])
    assert report.status == "review"
    assert report.issued_ranking is None
    assert report.shares == []
    # The contradiction is detected jointly (fixed counts exceed the total
    # and/or the top-K order constraints cannot hold), never by splicing rows.
    assert report.conflicts


def test_total_mismatch_between_duplicates_is_conflict():
    order = make_order()
    first = receipt("甲", 1, [("A", 6)], 10, rid="first")
    duplicate = receipt("甲", 1, [("A", 6)], 11, rid="dup")
    report = reconcile(order, [first, duplicate])
    assert report.status == "review"
    assert any(c.kind == "total_mismatch" for c in report.conflicts)


# ---------------------------------------------------------------------------
# Scale: aggregate arithmetic only, no per-item expansion
# ---------------------------------------------------------------------------


def test_large_counts_keep_exact_bounds_without_item_expansion():
    big_types = ("A", "B", "C")
    order = RankingOrder(
        catalog_id="BIG-CATALOG",
        edition=EDITION,
        types=big_types,
        partitions=(
            PartitionSpec("甲", 1, filters={"issn": ISSN_JIA}),
            PartitionSpec("乙", 1, filters={"issn": ISSN_YI}),
        ),
    )
    total = 10 * 10**8  # scaled 甲/乙 story: ten units, A/C = six units
    script = {
        (FILTER_JIA, "type-name:1"): facet_envelope(total, [("A", 6 * 10**8)]),
        (FILTER_YI, "type-name:1"): facet_envelope(total, [("C", 6 * 10**8)]),
    }
    cr, calls = make_offline_cr(script)
    collected = collect_receipts(
        cr,
        order,
        [FacetRequest("甲", 1), FacetRequest("乙", 1)],
    )
    report = reconcile(order, [c.receipt for c in collected])

    assert report.status == "undetermined"
    assert report.bounds == {
        "A": (600_000_000, 1_000_000_000),
        "B": (0, 800_000_000),
        "C": (600_000_000, 1_000_000_000),
    }
    assert report.query_rank(1).possible_types == ("A", "B", "C")
    # Only the two rows=0 aggregate probes were sent; no works route touched.
    assert len(calls) == 2
    assert all(c["path"] == "/works" and c["params"]["rows"] == "0" for c in calls)
    assert all(item.response["message"]["items"] == [] for item in collected)


# ---------------------------------------------------------------------------
# Dict-in / dict-out acceptance surface
# ---------------------------------------------------------------------------


def test_dict_entry_point_matches_object_api():
    from habanero import solve_dict

    order_dict = {
        "catalog_id": "CAT",
        "edition": EDITION,
        "types": ["A", "B", "C"],
        "partitions": [
            {"partition": "甲", "facet_limit": 1, "filters": {"issn": ISSN_JIA}},
            {"partition": "乙", "facet_limit": 1, "filters": {"issn": ISSN_YI}},
        ],
    }
    receipts = [
        {
            "partition": "甲",
            "edition": EDITION,
            "limit": 2,
            "total": 10,
            "rows": [{"type": "A", "count": 6}, {"type": "B", "count": 4}],
        },
        {
            "partition": "乙",
            "edition": EDITION,
            "limit": 1,
            "total": 10,
            "rows": [["C", 6]],
        },
    ]
    result = solve_dict(order_dict, receipts, rank=1)
    assert result["status"] == "undetermined"
    assert result["rank_answer"]["possible_types"] == ["A", "B"]
    assert result["bounds"]["C"] == [6, 6]
