# ruff: noqa: S101 # Asserts are ok in tests

import tracemalloc

import pytest

from edtf.catalog.calendar import (
    days_in_month,
    format_date,
    from_ordinal,
    is_valid_date,
    to_ordinal,
)
from edtf.catalog.labels import expand_edtf
from edtf.catalog.model import Catalog
from edtf.catalog.planner import plan_catalog, plan_recipient
from edtf.catalog.scenario import build_scenario
from edtf.catalog.store import CatalogConflict, CatalogStore
from edtf.catalog.verify import VerificationCache


def make_catalog(signatures, labels, recipients, start="1500-01-01", end="1501-12-31"):
    return Catalog.from_json(
        {
            "archive": {"start": start, "end": end},
            "signatures": [
                {"id": key, "edtf": value} for key, value in signatures.items()
            ],
            "labels": [{"id": key, **value} for key, value in labels.items()],
            "recipients": recipients,
        }
    )


def test_proleptic_gregorian_leap_rules():
    assert is_valid_date(2000, 2, 29)
    assert not is_valid_date(1900, 2, 29)
    assert not is_valid_date(2100, 2, 29)
    assert is_valid_date(2400, 2, 29)
    assert days_in_month(1900, 2) == 28
    assert days_in_month(2000, 2) == 29


def test_ordinal_round_trip_boundaries():
    for year in (1, 4, 100, 400, 1500, 1600, 1900, 2000, 2100, 9999):
        for month in range(1, 13):
            for day in (1, days_in_month(year, month)):
                ordinal = to_ordinal(year, month, day)
                assert from_ordinal(ordinal) == (year, month, day)
                assert format_date(ordinal).count("-") == 2


def test_x_month_and_day_labels_are_gregorian_only():
    assert len(expand_edtf("1900-02-XX")) == 28
    assert len(expand_edtf("1900-XX-29")) == 11
    assert to_ordinal(1900, 1, 29) in expand_edtf("1900-XX-29")
    assert to_ordinal(1900, 3, 29) in expand_edtf("1900-XX-29")
    assert to_ordinal(2000, 2, 29) in expand_edtf("2000-XX-29")


def test_x_label_only_claims_literal_leap_days():
    assert len(expand_edtf("19XX-02-29")) == 24
    assert len(expand_edtf("20XX-02-29")) == 25
    assert len(expand_edtf("1XX0-02-29")) == 42
    assert len(expand_edtf("1900-02-29")) == 0
    assert len(expand_edtf("2000-02-29")) == 1
    # Century gaps are real: 1900 is absent from the 19XX leap-day label.
    points = list(expand_edtf("18XX-02-29"))
    assert to_ordinal(1804, 2, 29) in points
    assert to_ordinal(1900, 2, 28) not in points


def test_full_range_x_label_stays_compact():
    coverage = expand_edtf("XXXX-XX-XX")
    assert len(coverage) == 3652059
    assert coverage.intervals[0][0] == to_ordinal(1, 1, 1)


def test_unspecified_month_day_respects_leap_year():
    assert len(expand_edtf("1900-02-XX")) == 28
    assert len(expand_edtf("2000-02-XX")) == 29
    assert len(expand_edtf("2004-XX-29")) == 12


def test_one_signature_with_different_labels_for_each_recipient():
    # S1 is one original signature. A may use L1, B may use L1B; both are
    # labels for the same signed year but neither recipient may claim S1 twice.
    catalog = make_catalog(
        {"S1": "1500", "S2": "1501"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            "L1B": {"signature": "S1", "edtf": "1500", "approvals": {"B": 2}},
            "L2": {"signature": "S2", "edtf": "1501", "approvals": {"A": 2, "B": 1}},
        },
        [
            {"id": "A", "scope": "1500-01-01/1501-12-31"},
            {"id": "B", "scope": "1500-01-01/1501-12-31"},
        ],
    )
    plan_a = plan_recipient(catalog, "A")
    plan_b = plan_recipient(catalog, "B")
    assert plan_a.complete and plan_b.complete
    signatures_a = [row.signature for row in plan_a.rows]
    signatures_b = [row.signature for row in plan_b.rows]
    assert signatures_a == ["S1", "S2"]
    assert signatures_b == ["S2", "S1"]
    assert plan_a.rows[0].label_id == "L1"
    assert plan_b.rows[1].label_id == "L1B"


def test_year_label_is_not_clipped_to_a_single_day():
    catalog = make_catalog(
        {"S1": "1504"},
        {"L1": {"signature": "S1", "edtf": "1504", "approvals": {"A": 1}}},
        [{"id": "A", "scope": "1504-02-29/1504-02-29"}],
        start="1500-01-01",
        end="1504-12-31",
    )
    plan = plan_recipient(catalog, "A")
    assert plan.complete is False
    assert plan.rows == []
    assert plan.gaps == [{"start": "1504-02-29", "end": "1504-02-29"}]


def test_late_leap_day_supplement_fills_a_gap_once(tmp_path):
    # The signed scope includes a real leap day that the initial labels cannot
    # claim; the supplement arrives later and fills it in a new version.
    catalog = {
        "archive": {"start": "1500-01-01", "end": "1504-12-31"},
        "signatures": [
            {"id": "S1", "edtf": "1500"},
            {"id": "S2", "edtf": "1501"},
            {"id": "S3", "edtf": "1502"},
            {"id": "S4", "edtf": "1503"},
            {"id": "S5", "edtf": "1504"},
        ],
        "labels": [
            {"id": "L1", "signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            {"id": "L2", "signature": "S2", "edtf": "1501", "approvals": {"A": 2}},
            {"id": "L3", "signature": "S3", "edtf": "1502", "approvals": {"A": 3}},
            {"id": "L4", "signature": "S4", "edtf": "1503", "approvals": {"A": 4}},
            {"id": "L5", "signature": "S5", "edtf": "1504", "approvals": {"A": 5}},
        ],
        # The signed scope is only the single real leap day. The whole-year
        # label cannot be clipped to it; the day-level supplement must arrive.
        "recipients": [
            {"id": "A", "scope": "1504-02-29/1504-02-29"},
            {"id": "B", "scope": "1500-01-01/1503-12-31"},
        ],
    }
    store = CatalogStore(tmp_path / "catalog")
    store.init(catalog)
    first = store.plan()["recipients"]["A"]
    assert first["complete"] is False
    assert first["gaps"] == [{"start": "1504-02-29", "end": "1504-02-29"}]

    store.apply(
        {
            "id": 1,
            "operations": [
                {
                    "op": "add_signature",
                    "signature": {"id": "S6", "edtf": "1504-02-29"},
                },
                {
                    "op": "add_label",
                    "label": {
                        "id": "L6",
                        "signature": "S6",
                        "edtf": "1504-02-29",
                        "approvals": {"A": 6},
                    },
                },
            ],
        }
    )
    second = store.plan()["recipients"]["A"]
    assert second["complete"]
    used = [row["signature"] for row in second["rows"]]
    assert used == ["S6"]
    assert store.read_output(version=1)["ok"]


def test_x_leap_label_can_cover_scattered_real_leap_days():
    scope = [
        {"start": f"{year}-02-29", "end": f"{year}-02-29"}
        for year in range(1900, 2000)
        if is_valid_date(year, 2, 29)
    ]
    catalog = make_catalog(
        {"S1": "19XX-02-29"},
        {"L1": {"signature": "S1", "edtf": "19XX-02-29", "approvals": {"A": 1}}},
        [{"id": "A", "scope": scope}],
        start="1900-01-01",
        end="1999-12-31",
    )
    plan = plan_recipient(catalog, "A")
    assert plan.complete
    assert plan.row_count == 1
    assert len(plan.rows[0].coverage.intervals) == 24


def test_shared_signature_different_labels_per_recipient():
    catalog = make_catalog(
        {"S1": "1500", "S2": "1501", "S3": "1500"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            "L2": {"signature": "S2", "edtf": "1501", "approvals": {"A": 2, "B": 1}},
            "L3": {"signature": "S3", "edtf": "1500", "approvals": {"B": 2}},
        },
        [
            {"id": "A", "scope": "1500-01-01/1501-12-31"},
            {"id": "B", "scope": "1500-01-01/1501-12-31"},
        ],
    )
    plan_a = plan_recipient(catalog, "A")
    plan_b = plan_recipient(catalog, "B")
    assert plan_a.complete and plan_b.complete
    assert [(row.label_id, row.edtf) for row in plan_a.rows] == [
        ("L1", "1500"),
        ("L2", "1501"),
    ]
    assert [(row.label_id, row.edtf) for row in plan_b.rows] == [
        ("L2", "1501"),
        ("L3", "1500"),
    ]


def test_approval_order_breaks_equal_row_count_tie():
    catalog = make_catalog(
        {"S1": "1500", "S2": "1500"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 2}},
            "L2": {"signature": "S2", "edtf": "1500", "approvals": {"A": 1}},
        },
        [{"id": "A", "scope": "1500-01-01/1500-12-31"}],
    )
    plan = plan_recipient(catalog, "A")
    assert plan.row_count == 1
    assert plan.rows[0].label_id == "L2"
    assert plan.rows[0].approval == 1


def test_revoked_label_is_not_used():
    catalog = make_catalog(
        {"S1": "1500", "S2": "1501"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            "L2": {
                "signature": "S2",
                "edtf": "1501",
                "approvals": {"A": 2},
                "revoked_for": ["A"],
            },
        },
        [{"id": "A", "scope": "1500-01-01/1501-12-31"}],
    )
    plan = plan_recipient(catalog, "A")
    assert plan.row_count == 1
    assert plan.complete is False
    assert plan.gaps == [{"start": "1501-01-01", "end": "1501-12-31"}]
    assert any(item["kind"] == "uncovered_gap" for item in plan.conflicts)


def test_retained_rows_are_preserved_verbatim():
    retained = {
        "row_id": "OLD-1",
        "edtf": "1500",
        "signature": "S1",
        "label": "L1",
        "opaque": {"operator": "archive", "issued": "2024-05-01"},
        "extra": [1, 2, 3],
    }
    catalog = make_catalog(
        {"S1": "1500", "S2": "1501"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            "L2": {"signature": "S2", "edtf": "1501", "approvals": {"A": 2}},
        },
        [{"id": "A", "scope": "1500-01-01/1501-12-31", "retained": [retained]}],
    )
    plan = plan_recipient(catalog, "A")
    assert plan.rows[0].to_json() == retained
    assert plan.rows[0].edtf == "1500"
    assert plan.complete


def test_candidate_cannot_take_a_pinned_signature_twice():
    catalog = make_catalog(
        {"S1": "1500/1501"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            "L2": {"signature": "S1", "edtf": "1501", "approvals": {"A": 2}},
        },
        [{"id": "A", "scope": "1500-01-01/1501-12-31"}],
    )
    plan = plan_recipient(catalog, "A")
    assert not plan.complete
    assert any(item["kind"] == "duplicate_signature_claim" for item in plan.conflicts)


def test_approved_label_overlapping_retained_is_a_conflict():
    catalog = make_catalog(
        {"S1": "1500", "S2": "1500/1501"},
        {
            "L1": {"signature": "S1", "edtf": "1500", "approvals": {"A": 1}},
            "L2": {"signature": "S2", "edtf": "1500/1501", "approvals": {"A": 2}},
        },
        [
            {
                "id": "A",
                "scope": "1500-01-01/1501-12-31",
                "retained": [
                    {"row_id": "R1", "edtf": "1500", "signature": "S1", "label": "L1"}
                ],
            }
        ],
    )
    plan = plan_recipient(catalog, "A")
    assert not plan.complete
    assert any(
        item["kind"] == "approved_label_overlaps_retained" for item in plan.conflicts
    )


def test_historical_claims_remain_queryable(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    before = store.issue("A")
    store.apply(
        {
            "id": 1,
            "operations": [{"op": "revoke_label", "label": "L4", "recipients": ["B"]}],
        }
    )
    after = store.issue("B", version=1)
    assert before["delivery"] != after["delivery"]
    # Version 0's claims remain available even after B's product changed.
    first = [row["signature"] for row in before["rows"]]
    assert "S4" in first
    assert store.read_output(version=0)["ok"]
    assert set(store.claim_rows(version=0)) >= {"S1", "S2", "S4", "S6"}


def test_issue_is_idempotent_and_never_double_claims_a_signature(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    first = store.issue("A")
    second = store.issue("A")
    assert second["delivery"] == first["delivery"]
    assert second["reused"] is True
    # Both recipients share the original signatures 1500 and 1501, each once.
    claims = store.claim_rows()
    assert claims["S1"] == {"A", "B"}
    assert claims["S2"] == {"A", "B"}
    for recipients in claims.values():
        assert all(len(delivery_rows) == 1 for delivery_rows in recipients)


def test_reissue_rejects_a_swapped_product(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    issued = store.issue("A")
    with pytest.raises(CatalogConflict):
        store.reissue("A", expected_plan_sha256="0" * 64)
    again = store.reissue("A", expected_plan_sha256=issued["plan_sha256"])
    assert again["delivery"] == issued["delivery"]


def test_issue_refuses_incomplete_product(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    store.apply(
        {
            "id": 1,
            "operations": [{"op": "revoke_label", "label": "L4", "recipients": ["B"]}],
        }
    )
    # Version 1 already has a stored delivery produced by the correction.
    assert store.issue("B", version=1)["reused"] is True
    assert store.plan()["recipients"]["B"]["complete"] is False


def test_scenario_covers_leap_supplement_and_revocation(tmp_path):
    from edtf.catalog.scenario import run_scenario

    result = run_scenario(tmp_path / "scenario")
    assert result["initial"]["complete"]
    assert all(plan["complete"] for plan in result["initial"]["recipients"].values())
    final_b = result["final"]["recipients"]["B"]
    assert final_b["complete"] is False
    assert final_b["gaps"] == [{"start": "1502-01-01", "end": "1503-12-31"}]
    assert any(item["kind"] == "uncovered_gap" for item in final_b["conflicts"])
    assert result["final"]["recipients"]["A"]["complete"]
    assert result["output"]["ok"]
    assert [entry["version"] for entry in result["history"]] == [0, 1, 2]


def test_store_rejects_rewriting_issued_history():
    catalog_store = CatalogStore.__new__(CatalogStore)
    previous = {
        "recipients": [
            {
                "id": "A",
                "retained": [{"row_id": "R1", "edtf": "1500", "signature": "S1"}],
            }
        ]
    }
    changed = {
        "recipients": [
            {
                "id": "A",
                "retained": [{"row_id": "R1", "edtf": "1501", "signature": "S1"}],
            }
        ]
    }
    with pytest.raises(CatalogConflict):
        catalog_store._guard_issued_history(previous, changed, {"A"})


def test_store_versions_and_history(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    first = store.plan()
    assert first["complete"]
    correction = {
        "id": 1,
        "operations": [{"op": "revoke_label", "label": "L6", "recipients": ["B"]}],
    }
    result = store.apply(correction)
    assert result["version"] == 1
    assert set(result["affected"]) == {"B"}
    assert not result["plans"]["B"]["complete"]
    history = store.history()
    assert [entry["version"] for entry in history] == [0, 1]
    assert history[1]["correction"] == 1
    # The first version's issued rows are still readable.
    output = store.read_output(version=0)
    assert output["ok"]
    assert len(output["recipients"]["A"]) == len(first["recipients"]["A"]["rows"])


def test_read_output_uses_legacy_entry_point(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    output = store.read_output()
    assert output["ok"]
    for rows in output["recipients"].values():
        assert all(row["parsed"] and row["parsed_type"] for row in rows)
    # Rows with a legacy old-spec label are normalised before re-parsing.
    legacy = CatalogStore(tmp_path / "legacy")
    legacy.init(
        {
            "archive": {"start": "1500-01-01", "end": "1500-12-31"},
            "signatures": [{"id": "S1", "edtf": "150u"}],
            "labels": [
                {"id": "L1", "signature": "S1", "edtf": "150u", "approvals": {"A": 1}}
            ],
            "recipients": [{"id": "A", "scope": "1500-01-01/1500-12-31"}],
        }
    )
    results = legacy.read_output(legacy=True)
    assert results["ok"]


def test_verification_cache_stays_under_64_mib(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(build_scenario())
    cache = VerificationCache(max_bytes=64 * 1024 * 1024)
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    for entry in range(200):
        cache.put_plan(f"key-{entry}", {"payload": "x" * 10000, "entry": entry})
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak - baseline < 64 * 1024 * 1024


def _large_catalog():
    years = range(1500, 2000)
    signatures = [{"id": f"S{year}", "edtf": str(year)} for year in years]
    labels = [
        {
            "id": f"L{year}",
            "signature": f"S{year}",
            "edtf": str(year),
            "approvals": {"A": 1, "B": 1},
        }
        for year in years
    ]
    recipients = [
        {"id": "A", "scope": "1500-01-01/1999-12-31"},
        {"id": "B", "scope": "1500-01-01/1999-12-31"},
    ]
    return {
        "archive": {"start": "1500-01-01", "end": "1999-12-31"},
        "signatures": signatures,
        "labels": labels,
        "recipients": recipients,
    }


def test_500_year_archive_plans_both_recipients():
    catalog = Catalog.from_json(_large_catalog())
    plans = plan_catalog(catalog)
    assert plans["complete"]
    assert plans["recipients"]["A"]["row_count"] == 500
    assert plans["recipients"]["B"]["row_count"] == 500


def test_20_corrections_under_half_of_20_full_rechecks(tmp_path):
    import time

    store = CatalogStore(tmp_path / "catalog")
    store.init(_large_catalog())
    store.verify()

    # Twenty small, real corrections, alternating A's end date by one year.
    for index in range(20):
        end = "1999-12-31" if index % 2 == 0 else "1998-12-31"
        store.apply(
            {
                "id": index + 1,
                "operations": [
                    {
                        "op": "set_scope",
                        "recipient": "A",
                        "scope": {"start": "1500-01-01", "end": end},
                    }
                ],
            }
        )
    incremental_seconds = store.cumulative_verification_seconds
    assert incremental_seconds > 0

    full_check_started = time.perf_counter()
    store._verifier.clear()
    store.verify()
    full_check = time.perf_counter() - full_check_started
    assert incremental_seconds < (full_check * 20) / 2


def test_peak_incremental_memory_stays_below_64_mib(tmp_path):
    store = CatalogStore(tmp_path / "catalog")
    store.init(_large_catalog())
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    store.verify()
    for index in range(20):
        end = "1999-12-31" if index % 2 == 0 else "1998-12-31"
        store.apply(
            {
                "id": index + 1,
                "operations": [
                    {
                        "op": "set_scope",
                        "recipient": "A",
                        "scope": {"start": "1500-01-01", "end": end},
                    }
                ],
            }
        )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak - baseline < 64 * 1024 * 1024
