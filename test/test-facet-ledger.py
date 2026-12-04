"""Tests for the facet ledger reconciliation for GSB1109-PERSONAL-60025.

These tests use only the local packet fixtures and an in-process double of the
old pygbif search HTTP path; no network access and no vcrpy dependency.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from facetledger import engine
from facetledger.double import ParamRouter, patched_search_transport
from facetledger.store import build_packet, load_packets
from facetledger.wire import (
    compress_intervals,
    constraint_signature,
    facet_wire_positions,
    gap_intervals,
    signature_diff,
)

WORKSPACE = Path(__file__).resolve().parents[1]
SCENARIO = WORKSPACE / "scenario" / "gsb1109-personal-60025"


@pytest.fixture(scope="module")
def scenario_report():
    from facetledger.pipeline import run_scenario

    return run_scenario(SCENARIO, out_dir=None, run_wire_check=True)


def test_wire_positions_come_from_actual_dotted_params():
    params = {
        "facet": "country",
        "limit": 0,
        "country.facetLimit": 1,
        "country.facetOffset": 1,
    }
    positions = facet_wire_positions(params)
    assert positions["country"]["offset"] == 1
    assert positions["country"]["limit"] == 1
    assert positions["country"]["offset_key"] == "country.facetOffset"

    underscore = facet_wire_positions({"facet": "basisOfRecord", "basisOfRecord_facetOffset": 2})
    assert underscore["basisOfRecord"]["offset"] == 2
    assert underscore["basisOfRecord"]["offset_key"] == "basisOfRecord_facetOffset"

    first_page = facet_wire_positions({"facet": "country", "limit": 0})
    assert first_page["country"]["offset"] == 0


def test_constraint_signature_ignores_paging_and_detects_drift():
    canonical = {"facet": "country", "limit": 0, "country.facetOffset": 0, "country.facetLimit": 1}
    assert constraint_signature(canonical) == {}

    drifted = dict(canonical, datasetKey="11111111-1111-4111-8111-111111111111")
    assert constraint_signature(drifted) != {}
    diffs = signature_diff(constraint_signature({}), constraint_signature(drifted))
    assert any("datasetKey" in note for note in diffs)


def test_interval_compression_keeps_long_gaps_as_ranges():
    assert compress_intervals([0, 1, 4, 5, 6]) == [[0, 1], [4, 6]]
    gaps = gap_intervals(domain_max=6, covered={0, 1, 4, 5, 6})
    assert gaps == [{"start": 2, "end": 3, "size": 2, "indices": [2, 3]}]


def test_canonical_frozen_recheck_passes_and_dedupes_resend(scenario_report):
    frozen = scenario_report["frozen_recheck"]
    assert frozen["all_ok"] is True
    country = frozen["facets"]["country"]
    assert country["ok"] is True
    assert [(item["index"], item["name"], item["count"]) for item in country["observed_order"]] == [
        (0, "US", 9),
        (1, "FR", 4),
    ]
    assert len(country["duplicate_resends"]) == 1
    assert country["duplicate_resends"][0]["duplicate_packet_id"] == "PKT-OLD-C-0-RESEND"
    assert all(ev["position_source"] == "request-param" for ev in country["slot_evidence"]["0"])
    assert frozen["facets"]["basisOfRecord"]["ok"] is True


def test_canonical_new_country_order_reuse_conflict_and_gap(scenario_report):
    country = scenario_report["ledger"]["facets"]["country"]
    assert country["complete"] is False

    slots = {slot["index"]: slot for slot in country["order"]}
    assert slots[1]["name"] == "US"
    assert slots[1]["count"] == 9
    assert slots[1]["state"] == "reused-corroborated"
    assert "APR-MOVE-C-US-OLD0-TO-NEW1" in slots[1]["evidence_refs"]
    assert "PKT-NEW-C-LATE-1" in slots[1]["evidence_refs"]

    assert len(country["gaps"]) == 1
    gap = country["gaps"][0]
    assert (gap["start"], gap["end"], gap["size"], gap["indices"]) == (0, 0, 1, [0])
    assert gap["brief_expected"] == {
        "name": "FR",
        "count": 5,
        "source": "任务书（用户 prompt），仅作结论层对照，不参与槽位填充",
    }
    alignment = {row["index"]: row for row in country["brief_alignment"]}
    assert alignment[0]["status"] == "pending-evidence"
    assert (alignment[0]["brief"]["name"], alignment[0]["brief"]["count"]) == ("FR", 5)
    assert alignment[1]["status"] == "confirmed"

    duplicate_conflicts = [
        conflict for conflict in country["conflicts"]
        if conflict.get("type") == "duplicate-bucket-across-slots"
    ]
    assert len(duplicate_conflicts) == 1
    assert duplicate_conflicts[0]["bucket"] == "US"
    assert duplicate_conflicts[0]["indices"] == [0, 1]
    assert country["blocking_conflicts"] == []  # only the gap blocks; the rogue US@0 is unauthorized


def test_canonical_basis_reuse_is_independent_and_complete(scenario_report):
    basis = scenario_report["ledger"]["facets"]["basisOfRecord"]
    assert basis["complete"] is True
    assert basis["gaps"] == []
    assert basis["conflicts"] == []
    by_index = {slot["index"]: slot for slot in basis["order"]}
    assert (by_index[0]["name"], by_index[0]["count"], by_index[0]["state"]) == (
        "PRESERVED", 5, "reused-approved"
    )
    assert (by_index[1]["name"], by_index[1]["count"], by_index[1]["state"]) == (
        "LIVING", 3, "reused-approved"
    )
    grant_ids = {
        source["approval_id"]
        for reuse in basis["reused"]
        for source in reuse["sources"]
        if source["kind"] == "relocation-grant"
    }
    assert grant_ids == {"APR-REUSE-BASIS-PRESERVED-01", "APR-REUSE-BASIS-LIVING-01"}


def test_trap_sources_are_rejected_or_deduped(scenario_report):
    ledger = scenario_report["ledger"]
    codes = {(item["code"], item["packet_id"]) for item in ledger["rejections"]}
    assert ("constraint_mismatch", "PKT-TRAP-CHANGED-FILTER") in codes
    assert ("unauthorized_result", "PKT-NEW-C-OTHER-US") in codes

    duplicates = {(item["packet_id"], item["duplicate_of"]) for item in ledger["duplicate_resends"]}
    assert ("PKT-OLD-C-0-RESEND", "PKT-OLD-C-0") in duplicates

    authorized = set(ledger["authorized_result_numbers"])
    assert "NEW-C-LATE-US-1" in authorized
    assert "RES-OLD-COUNTRY-0" in authorized
    assert "NEW-C-OTHER-US-999" not in authorized
    assert "TRAP-CHANGED-FILTER-1" not in authorized


def test_batch_signoffs_verify_only_affected_facets(scenario_report):
    batches = {batch["batch_id"]: batch for batch in scenario_report["batch_checks"]}
    basis_batch = batches["BATCH-20261205-BASIS"]
    assert basis_batch["affected_facets"] == ["basisOfRecord"]
    assert basis_batch["skipped_facets"] == ["country"]
    assert basis_batch["verdict"]["basisOfRecord"]["complete"] is True

    country_batch = batches["BATCH-20261205-COUNTRY-LATE"]
    assert country_batch["affected_facets"] == ["country"]
    assert country_batch["skipped_facets"] == ["basisOfRecord"]
    assert country_batch["verdict"]["country"]["complete"] is False
    assert len(country_batch["verdict"]["country"]["gaps"]) == 1


def test_full_table_plan_passes_constraint_gate(scenario_report):
    plan = scenario_report["full_table_plan"]
    assert plan["ok"] is True
    assert plan["pygbif_kwargs"]["limit"] == 0
    assert plan["pygbif_kwargs"]["facet"] == ["country", "basisOfRecord"]
    assert plan["wire_params_preview"]["country.facetLimit"] == 100
    assert all(check["ok"] for check in plan["checks"])


def test_local_double_replays_real_pygbif_and_checks_wire_params(scenario_report):
    wire = scenario_report["wire_check"]
    assert wire["available"] is True
    assert wire["calls"] == 8
    assert wire["all_ok"] is True
    assert all(check["ok"] for check in wire["checks"])


def test_real_pygbif_search_sends_dotted_facet_offset_with_local_double():
    packets = load_packets(SCENARIO / "packets")
    old_us = next(packet for packet in packets if packet.packet_id == "PKT-OLD-C-0")

    router = ParamRouter([{"params": old_us.params, "response": old_us.response}])
    with patched_search_transport(router):
        from pygbif.occurrences import search as pygbif_search

        result = pygbif_search(
            facet="country",
            limit=0,
            country_facetLimit=1,
            country_facetOffset=0,
        )

    sent = router.calls[0]["params"]
    assert sent["limit"] == 0
    assert sent["facet"] == "country"
    assert sent["country.facetOffset"] == 0
    assert sent["country.facetLimit"] == 1
    positions = facet_wire_positions(sent)
    assert positions["country"]["offset"] == 0
    assert result["facets"][0]["facets"][0] == {"name": "US", "count": 9}


def test_real_pygbif_multi_facet_full_plan_serializes_repeated_facet_params():
    full_response = {
        "offset": 0,
        "limit": 0,
        "endOfRecords": True,
        "results": [],
        "facets": [
            {"field": "country", "offset": 0, "limit": 2, "facets": [{"name": "FR", "count": 5}, {"name": "US", "count": 9}]},
            {"field": "basisOfRecord", "offset": 0, "limit": 2, "facets": [{"name": "PRESERVED", "count": 5}, {"name": "LIVING", "count": 3}]},
        ],
    }
    route_params = {
        "facet": ["country", "basisOfRecord"],
        "limit": 0,
        "country.facetLimit": 2,
        "basisOfRecord.facetLimit": 2,
    }
    router = ParamRouter([{"params": route_params, "response": full_response}])
    with patched_search_transport(router):
        from pygbif.occurrences import search as pygbif_search

        result = pygbif_search(
            facet=["country", "basisOfRecord"],
            limit=0,
            country_facetLimit=2,
            basisOfRecord_facetLimit=2,
        )

    sent = router.calls[0]["params"]
    assert sent["facet"] == ["country", "basisOfRecord"]
    assert sent["country.facetLimit"] == 2
    assert sent["basisOfRecord.facetLimit"] == 2
    assert len(result["facets"]) == 2


def test_post_approval_new_fr_bucket_recomputes_complete_country(tmp_path: Path):
    packets = load_packets(SCENARIO / "packets")
    query = engine.load_query(SCENARIO / "query.json")
    grant_tables = engine.load_grant_tables(SCENARIO / "approvals")
    signoffs = engine.load_signoffs(SCENARIO / "signoffs")
    brief = engine.load_brief(SCENARIO / "brief.json")

    approved_fr_packet = build_packet(
        tmp_path / "new_country_fr_approved.json",
        {
            "packet_id": "PKT-NEW-C-FR-APPROVED-5",
            "result_number": "NEW-C-FR-APPROVED-5",
            "corpus": "new",
            "batch_id": "BATCH-20261205-COUNTRY-FR-APPROVAL",
            "request": {
                "params": {
                    "facet": "country",
                    "limit": 0,
                    "country.facetLimit": 1,
                    "country.facetOffset": 0,
                }
            },
            "response": {
                "offset": 0,
                "limit": 0,
                "endOfRecords": True,
                "results": [],
                "facets": [
                    {
                        "field": "country",
                        "offset": 0,
                        "limit": 1,
                        "facets": [{"name": "FR", "count": 5}],
                    }
                ],
            },
        },
    )
    fr_approval_table = {
        "table_id": "MOVE-COUNTRY-FR-NEW0-20261205-02",
        "facet": "country",
        "status": "approved",
        "grants": [
            {
                "approval_id": "APR-NEW-C-FR-INDEX0-CORRECTED-5",
                "facet": "country",
                "bucket": "FR",
                "old_index": 1,
                "new_index": 0,
                "reuse_count": False,
                "old_count": 4,
                "authorized_result_numbers": ["NEW-C-FR-APPROVED-5"],
                "authorized_packet_ids": ["PKT-NEW-C-FR-APPROVED-5"],
                "note": "批准明确的不同真实新桶：FR 新索引 0、更正计数 5；旧 FR:4 不跟随。",
            }
        ],
    }
    fr_signoff = {
        "batch_id": "BATCH-20261205-COUNTRY-FR-APPROVAL",
        "status": "approved",
        "scope_facets": ["country"],
        "authorized_result_numbers": ["NEW-C-FR-APPROVED-5"],
        "authorized_packet_ids": ["PKT-NEW-C-FR-APPROVED-5"],
    }

    recomputed = engine.reconcile(
        packets + [approved_fr_packet],
        query,
        grant_tables + [fr_approval_table],
        signoffs + [fr_signoff],
        brief,
    )
    country = recomputed["facets"]["country"]
    assert country["complete"] is True
    assert country["gaps"] == []
    assert country["blocking_conflicts"] == []
    order = {slot["index"]: slot for slot in country["order"]}
    assert (order[0]["name"], order[0]["count"], order[0]["state"]) == ("FR", 5, "reused-corroborated")
    assert (order[1]["name"], order[1]["count"], order[1]["state"]) == ("US", 9, "reused-corroborated")
    assert all(row["status"] == "confirmed" for row in country["brief_alignment"])
    # The stale unauthorized US@0 claim stays recorded as an anomaly but no longer blocks.
    assert any(
        conflict.get("type") == "duplicate-bucket-across-slots"
        for conflict in country["conflicts"]
    )


def test_cli_plan_and_batch_commands_return_zero(capsys):
    from facetledger.cli import main

    assert main(["plan", "--query", str(SCENARIO / "query.json")]) == 0
    plan_output = json.loads(capsys.readouterr().out)
    assert plan_output["ok"] is True

    assert main(
        [
            "verify-batch",
            "--packets", str(SCENARIO / "packets"),
            "--query", str(SCENARIO / "query.json"),
            "--approvals", str(SCENARIO / "approvals"),
            "--signoffs", str(SCENARIO / "signoffs"),
            "--batch", "BATCH-20261205-BASIS",
        ]
    ) == 0
    batch_output = json.loads(capsys.readouterr().out)
    assert batch_output["affected_facets"] == ["basisOfRecord"]
