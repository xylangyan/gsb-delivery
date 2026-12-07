"""Tests for the GSB1109-PERSONAL-62277 reconciliation engine.

Every numeric conclusion in the task statement is asserted here, including
the evidence arrival sequence and withdrawal restoring the undetermined state.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from reconcile.engine import solve
from reconcile.model import CaseBundle, Ticket
from reconcile.book import EvidenceBook
from reconcile.report import render_result, render_statement_with_tickets
from reconcile.scenario import (
    ALPHA_DEVICES,
    ALPHA_RECEIPTS,
    ALPHA_SHIFT,
    ALPHA_EXPECTED_WORLDS,
    BASE_ISO,
    BETA_DEVICES,
    BETA_RECEIPTS,
    BETA_SHIFT,
    E1_ATTRIBUTION,
    FINAL_ALPHA_ACTUAL_US,
    FINAL_ALPHA_MAPPING,
    GAMMA_DEVICES,
    GAMMA_MIXED_GAP,
    GAMMA_RECEIPTS,
    GAMMA_SHIFT,
    GAMMA_VALID_GAP,
    OTHER_KEY,
    T1_RECEIPT_GAP,
    T2_POINT_GAP,
    TASK_KEY,
    CONTRADICTORY_GAP,
)
from reconcile.timebase import corrected_bson_ms

ROOT = Path(__file__).resolve().parent.parent


def build_case(key=TASK_KEY, shift=ALPHA_SHIFT, receipts=None, devices=None,
               base_iso=BASE_ISO) -> CaseBundle:
    from reconcile.model import Device, Point, Receipt

    receipts = ALPHA_RECEIPTS if receipts is None else receipts
    devices = ALPHA_DEVICES if devices is None else devices
    return CaseBundle(
        business_key=key,
        shift_id=shift,
        base_iso=base_iso,
        receipts=tuple(Receipt(rid=r["rid"], order=r["order"], bson_ms=r["bson_ms"],
                              business_key=key, shift_id=shift) for r in receipts),
        devices=tuple(Device(
            did=d["did"], label=d["label"], permits=tuple(d["permits"]),
            points=tuple(Point(pid=p[0], raw_us=p[1], seq=p[2], label=p[3])
                         for p in d["points"])) for d in devices),
    )


@pytest.fixture
def alpha() -> CaseBundle:
    return build_case()


@pytest.fixture
def gamma() -> CaseBundle:
    return build_case(TASK_KEY, GAMMA_SHIFT, GAMMA_RECEIPTS, GAMMA_DEVICES)


def world_lookup(result, calibration, assignment):
    for world in result.worlds:
        if world.calibration == calibration and world.assignment == assignment:
            return world
    return None


# ---------------------------------------------------------------------------
# BSON millisecond bridge
# ---------------------------------------------------------------------------

def test_bridge_reproduces_legacy_codec_rounding():
    assert corrected_bson_ms(BASE_ISO, 501) == 1
    assert corrected_bson_ms(BASE_ISO, 1501) == 2
    assert corrected_bson_ms(BASE_ISO, 499) == 0
    assert corrected_bson_ms(BASE_ISO, 1499) == 1
    assert corrected_bson_ms(BASE_ISO, 600) == 1
    assert corrected_bson_ms(BASE_ISO, 700) == 1
    assert corrected_bson_ms(BASE_ISO, 800) == 1


def test_writeback_to_bson_matches_archived_ms_for_every_world(alpha):
    import bson
    from reconcile.timebase import bson_utc_ms, moment_datetime, base_datetime

    result = solve(alpha, [])
    assert len(result.worlds) == 4
    base = base_datetime(BASE_ISO)
    for world in result.worlds:
        for receipt in alpha.ordered_receipts:
            actual_us = world.receipt_actual_us[receipt.rid]
            corrected_dt = moment_datetime(base, actual_us)
            blob = bson.dumps({"receipt_no": receipt.rid, "at": corrected_dt})
            decoded = bson.loads(blob)
            assert bson_utc_ms(decoded["at"]) == receipt.bson_ms
            assert world.receipt_bson_ms[receipt.rid] == receipt.bson_ms


# ---------------------------------------------------------------------------
# Alpha baseline
# ---------------------------------------------------------------------------

def test_alpha_baseline_has_exactly_four_expected_worlds(alpha):
    result = solve(alpha, [])
    assert len(result.worlds) == 4
    actual = {
        (tuple(sorted(w.calibration.items())), tuple(sorted(w.assignment.items())))
        for w in result.worlds
    }
    expected = {
        (tuple(sorted(w["calibration"].items())),
         tuple(sorted(w["assignment"].items())))
        for w in ALPHA_EXPECTED_WORLDS
    }
    assert actual == expected


def test_only_one_device_calibrated_combos_have_no_full_solution():
    # 甲 -2 only, 乙 +0 only  -> ms classes {0,0,1,1}: no 2 ms row for R4.
    s3 = build_case(devices=[
        {**ALPHA_DEVICES[0], "permits": [-2]},
        {**ALPHA_DEVICES[1], "permits": [0]},
    ])
    r3 = solve(s3, [])
    assert r3.worlds == []
    assert r3.diagnostics["structural_worlds"] == 0

    # 甲 +0 only, 乙 +2 only -> ms classes {1,1,2,2}: no 0 ms row for R1.
    s4 = build_case(devices=[
        {**ALPHA_DEVICES[0], "permits": [0]},
        {**ALPHA_DEVICES[1], "permits": [2]},
    ])
    r4 = solve(s4, [])
    assert r4.worlds == []
    assert r4.diagnostics["structural_worlds"] == 0


def test_two_one_ms_receipts_are_never_merged(alpha):
    result = solve(alpha, [])
    for world in result.worlds:
        assert world.assignment["R2"] != world.assignment["R3"]
        assert sorted(world.assignment.values()) == sorted(
            ref for device in alpha.devices for ref in device.point_refs())


def test_baseline_endpoint_actual_times_are_invariant(alpha):
    result = solve(alpha, [])
    assert result.invariant_receipt_us() == {"R1": 499, "R4": 1501}
    assert result.invariant_assignment() == {}


# ---------------------------------------------------------------------------
# Evidence sequence
# ---------------------------------------------------------------------------

def test_attribution_e1_forces_the_stated_deduction(alpha):
    result = solve(alpha, [E1_ATTRIBUTION])
    assert len(result.worlds) == 1
    world = result.worlds[0]
    assert world.assignment == FINAL_ALPHA_MAPPING
    assert world.calibration == {"jia": 0, "yi": 0}
    assert world.receipt_actual_us == FINAL_ALPHA_ACTUAL_US
    assert world.receipt_interval_us("R2", "R3") == 998
    assert world.point_interval_us("yi/p1499", "jia/p1501") == 2
    determined = result.invariant_assignment()
    assert determined == FINAL_ALPHA_MAPPING
    text = render_result(result, gap_pairs=[("R2", "R3")])
    assert "第2件 R2" in text and "甲·501" in text
    assert "第3件 R3" in text and "乙·1499" in text


def test_withdraw_attribution_restores_undetermined_state(alpha, tmp_path):
    book = EvidenceBook()
    book.add(E1_ATTRIBUTION)
    assert len(solve(alpha, book.tickets).worlds) == 1
    book.withdraw("E1")
    restored = solve(alpha, book.tickets)
    baseline = solve(alpha, [])
    assert len(restored.worlds) == 4
    assert {w.signature() for w in restored.worlds} == \
        {w.signature() for w in baseline.worlds}

    # Persisted book is plain JSON and reloads without custom objects.
    path = book.save(tmp_path / "book.json")
    reloaded = EvidenceBook.load(path)
    assert len(reloaded) == 0
    assert json.loads(path.read_text(encoding="utf-8"))["tickets"] == []


def test_t1_only_keeps_one_world_per_calibration_scenario(alpha):
    result = solve(alpha, [T1_RECEIPT_GAP])
    assert len(result.worlds) == 2
    assert world_lookup(result, {"jia": 0, "yi": 0}, FINAL_ALPHA_MAPPING) is not None
    w2b = ALPHA_EXPECTED_WORLDS[3]
    assert world_lookup(result, w2b["calibration"], w2b["assignment"]) is not None
    assert all(w.receipt_interval_us("R2", "R3") == 998 for w in result.worlds)
    assert result.receipt_interval_options("R2", "R3") == [998]


def test_t2_only_fixes_calibration_but_keeps_two_1ms_swaps(alpha):
    result = solve(alpha, [T2_POINT_GAP])
    assert len(result.worlds) == 2
    assert all(w.calibration == {"jia": 0, "yi": 0} for w in result.worlds)
    assert world_lookup(result, {"jia": 0, "yi": 0}, FINAL_ALPHA_MAPPING) is not None
    assert world_lookup(result, {"jia": 0, "yi": 0},
                         ALPHA_EXPECTED_WORLDS[1]["assignment"]) is not None
    inv = result.invariant_assignment()
    assert inv["R1"] == "yi/p499"
    assert inv["R4"] == "jia/p1501"
    assert "R2" not in inv and "R3" not in inv
    assert result.invariant_calibration() == {"jia": 0, "yi": 0}
    assert result.receipt_interval_options("R2", "R3") == [-998, 998]


def test_t1_and_t2_together_uniquely_determine_r2_r3(alpha):
    result = solve(alpha, [T1_RECEIPT_GAP, T2_POINT_GAP])
    assert len(result.worlds) == 1
    assert result.worlds[0].assignment == FINAL_ALPHA_MAPPING
    assert result.invariant_assignment() == FINAL_ALPHA_MAPPING
    assert result.invariant_receipt_us() == FINAL_ALPHA_ACTUAL_US


def test_contradictory_evidence_yields_whole_batch_no_solution(alpha):
    result = solve(alpha, [E1_ATTRIBUTION, CONTRADICTORY_GAP])
    assert result.worlds == []
    assert not result.feasible
    audit = {item["tid"]: item for item in result.diagnostics["ticket_audit"]}
    assert audit["X1"]["satisfied"] == 0
    assert audit["X1"]["evaluated"] == 1
    text = render_result(result)
    assert "整批无解" in text


def test_ticket_referencing_non_participating_entity_is_no_solution(alpha):
    ticket = Ticket.from_plain({
        "tid": "X9", "kind": "point_interval",
        "frm": "bing/p300", "to": "bing/p900", "delta_us": 600,
    })
    result = solve(alpha, [ticket])
    assert result.worlds == []
    assert any("不属于本班" in problem for problem in result.diagnostics["problems"])


def test_duplicate_attribution_conflict_is_no_solution(alpha):
    conflicting = {
        "tid": "E2", "kind": "attribution", "receipt": "R2", "point": "yi/p1499",
    }
    result = solve(alpha, [E1_ATTRIBUTION, conflicting])
    assert result.worlds == []
    assert any("指向不同测点" in p for p in result.diagnostics["problems"])


# ---------------------------------------------------------------------------
# Gamma 600/700: correspondence fixed, individual times open
# ---------------------------------------------------------------------------

def test_gamma_mapping_determined_but_times_undetermined(gamma):
    result = solve(gamma, [])
    assert len(result.worlds) == 2
    assert all(w.assignment == {"Q1": "ding/p600", "Q2": "ding/p700"}
               for w in result.worlds)
    assert {w.calibration["ding"] for w in result.worlds} == {0, 100}
    assert result.invariant_assignment() == {"Q1": "ding/p600", "Q2": "ding/p700"}
    assert result.invariant_receipt_us() == {}
    assert result.receipt_interval_options("Q1", "Q2") == [100]
    assert [w.receipt_actual_us["Q1"] for w in result.worlds] == [600, 700]
    assert [w.receipt_actual_us["Q2"] for w in result.worlds] == [700, 800]


def test_gamma_same_device_gap_ticket_is_calibration_invariant(gamma):
    result = solve(gamma, [GAMMA_VALID_GAP])
    assert len(result.worlds) == 2
    assert all(w.point_interval_us("ding/p600", "ding/p700") == 100
               for w in result.worlds)


def test_gamma_mixed_calibration_difference_ticket_rejected(gamma):
    # 200 us is only obtainable by combining p700 under +100 with p600 under
    # +0 across two calibration hypotheses; a single explanation always gives 100.
    result = solve(gamma, [GAMMA_MIXED_GAP])
    assert result.worlds == []
    audit = {item["tid"]: item for item in result.diagnostics["ticket_audit"]}
    assert audit["G2"]["satisfied"] == 0
    assert audit["G2"]["evaluated"] == 2


def test_statement_covers_an_undetermined_destination(gamma):
    result = solve(gamma, [GAMMA_VALID_GAP])
    assert len(result.worlds) == 2
    for world in result.worlds:
        text = render_statement_with_tickets(gamma, world, [GAMMA_VALID_GAP])
        assert "Q1" in text and "Q2" in text
        assert "丁" in text and "600" in text and "700" in text
        assert "[满足]" in text and "顺序" in text
        plain = world.to_plain(gamma)
        assert json.dumps(plain, ensure_ascii=False)  # serializable


# ---------------------------------------------------------------------------
# Plain-data persistence contract
# ---------------------------------------------------------------------------

def test_result_and_case_are_plain_json_roundtrippable(alpha):
    result = solve(alpha, [T1_RECEIPT_GAP, T2_POINT_GAP])
    payload = json.loads(json.dumps(result.to_plain(), ensure_ascii=False))
    assert payload["summary"]["feasible_world_count"] == 1
    assert payload["worlds"][0]["rows"][1]["actual_utc_iso"].endswith("+00:00")
    restored = CaseBundle.from_plain(json.loads(json.dumps(alpha.to_plain())))
    assert restored.business_key == alpha.business_key
    assert len(restored.receipts) == len(alpha.receipts)
    assert restored.devices[0].permits == alpha.devices[0].permits


def test_render_result_contains_determined_and_feasible_sections(alpha):
    result = solve(alpha, [T2_POINT_GAP])
    text = render_result(result, gap_pairs=[("R2", "R3")])
    assert "## 已确定" in text
    assert "## 仍可行的对应与实际时刻" in text
    assert "R2 → R3" in text
