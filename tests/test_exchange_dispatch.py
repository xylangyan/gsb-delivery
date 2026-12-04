"""Invariant tests for GSB1109-PERSONAL-60032 exchange dispatch scenario.

These tests pin the facts demanded by the task:
  * Tisha B'Av sample year where nominal 9 Av is Shabbat -> native fast_day
    places the actual fast on 10 Av (canonical pyluach fixture year 5778);
  * Fast of Esther approved advance (5784 Adar II 13 Shabbat -> 11 Thursday);
  * A/B/C are consecutive 40-minute windows on one UTC clock and the signed
    closure seals exactly Yi's receiving edge at B;
  * moving only Yi to A collides with Jia at A via the unique courier;
  * the global minimum-change solution is Yi=A, Jia=C;
  * the cross-midnight/timezone case needs one contiguous 40 minutes inside
    a single common-open fragment; fragments are never stitched;
  * the two same-named activities at the two libraries keep independent IDs.
"""

import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pyluach.dates import HebrewDate  # noqa: E402

from dispatch import calendar_queries as cq  # noqa: E402
from dispatch.ledger import load_ledger  # noqa: E402
from dispatch.pipeline import build_pipeline, build_conflict_proof  # noqa: E402
from dispatch.solver import (  # noqa: E402
    solve_tisha_board,
    solve_cross_midnight,
    build_final_appointments,
)
from dispatch.time_windows import Interval, courier_double_bookings  # noqa: E402


@pytest.fixture(scope="module")
def ledger():
    return load_ledger()


@pytest.fixture(scope="module")
def tisha(ledger):
    return solve_tisha_board(ledger)


@pytest.fixture(scope="module")
def xmid(ledger):
    return solve_cross_midnight(ledger)


# ---------------------------------------------------------------------------
# Ritual calendar verification with native pyluach fast_day / conversion
# ---------------------------------------------------------------------------

def test_tisha_5778_nominal_nine_is_shabbat_actual_ten():
    nominal_nine = HebrewDate(5778, 5, 9)
    actual_ten = HebrewDate(5778, 5, 10)

    assert nominal_nine.to_pydate() == date(2018, 7, 21)
    assert nominal_nine.isoweekday() == 6  # Saturday
    assert nominal_nine.weekday() == 7     # pyluach numbering: Saturday == 7
    assert nominal_nine.fast_day() is None  # nominal ninth on Shabbat is not the fast

    assert actual_ten.to_pydate() == date(2018, 7, 22)
    assert actual_ten.isoweekday() == 7     # Sunday
    assert actual_ten.fast_day() == "9 of Av"


def test_tisha_sample_resolution_reports_plus_one_verified():
    sample = cq.tisha_sample(5778)
    resolution = sample["resolution"]
    assert resolution["shifted_days"] == 1
    assert resolution["verified_by_native_fast_day"] is True
    assert resolution["observed"]["day"] == 10
    assert resolution["observed_native_fast"] == "9 of Av"


def test_shabbat_ninth_av_scan_finds_canonical_years():
    scan = cq.scan_shabbat_ninth_av(range(5770, 5791))
    by_year = {m["hebrew_year"]: m for m in scan["matches"]}
    assert 5778 in by_year
    m = by_year[5778]
    assert m["nominal_ninth_gregorian"] == "2018-07-21"
    assert m["actual_tisha_gregorian"] == "2018-07-22"
    assert m["actual_tisha_native_fast"] == "9 of Av"
    assert m["nominal_ninth_native_fast"] is None


def test_esther_5784_advanced_per_approved_rule():
    nominal = HebrewDate(5784, 13, 13)   # Adar II in leap year 5784
    advanced = HebrewDate(5784, 13, 11)

    assert nominal.to_pydate() == date(2024, 3, 23)
    assert nominal.isoweekday() == 6      # Saturday
    assert nominal.fast_day() is None     # nominal 13 Adar II is Shabbat

    assert advanced.to_pydate() == date(2024, 3, 21)
    assert advanced.isoweekday() == 4     # Thursday
    assert advanced.fast_day() == "Taanis Esther"

    recheck = cq.esther_recheck(5784)
    assert recheck["resolution"]["shifted_days"] == -2
    assert recheck["resolution"]["verified_by_native_fast_day"] is True


# ---------------------------------------------------------------------------
# A/B/C board and signed closure
# ---------------------------------------------------------------------------

def test_board_windows_are_three_consecutive_40min_utc(ledger):
    board = sorted(
        (w for w in ledger.windows if w.board == "TISHA-5778-DISK"),
        key=lambda w: w.interval.start,
    )
    assert [w.id for w in board] == ["A", "B", "C"]
    for window in board:
        assert window.duration_min == 40
        assert window.interval.minutes == 40
    assert board[1].interval.start == board[0].interval.end
    assert board[2].interval.start == board[1].interval.end
    assert board[0].interval.start.isoformat() == "2018-07-22T12:00:00+00:00"


def test_signed_closure_seals_only_window_b_for_yi_receiver(ledger, tisha, xmid):
    final = build_final_appointments(ledger, tisha, xmid)
    proof = build_conflict_proof(ledger, tisha, xmid, final)
    matrix = {m["window"]: m for m in proof["closure_blast_radius_matrix"]}
    assert matrix["A"]["overlap_minutes"] == 0
    assert matrix["B"]["overlap_minutes"] == 40
    assert matrix["C"]["overlap_minutes"] == 0

    yi_baseline = next(c for c in tisha["baseline_committed_checks"]
                       if c["transfer_id"] == "XFER-YI" and c["window_id"] == "B")
    assert yi_baseline["all_parties_available_full_duration"] is False
    receiver = next(ev for ev in yi_baseline["parties"] if ev["party_role"] == "receiver")
    assert receiver["site_id"] == "LIB-JLM"
    assert len(receiver["closure_overlaps_utc"]) == 1
    assert receiver["closure_overlaps_utc"][0]["duration_min"] == 40

    yi_a = next(c for c in tisha["candidate_validation"]
                if c["transfer_id"] == "XFER-YI" and c["window_id"] == "A")
    assert yi_a["all_parties_available_full_duration"] is True


# ---------------------------------------------------------------------------
# The chain re-dispatch
# ---------------------------------------------------------------------------

def test_candidate_domains_match_material_facts(tisha):
    checks = {(c["transfer_id"], c["window_id"]): c for c in tisha["candidate_validation"]}
    assert set(checks) == {("XFER-JIA", "A"), ("XFER-JIA", "C"), ("XFER-YI", "A")}
    assert checks[("XFER-JIA", "A")]["all_parties_available_full_duration"]
    assert checks[("XFER-JIA", "C")]["all_parties_available_full_duration"]
    assert checks[("XFER-YI", "A")]["all_parties_available_full_duration"]


def test_naive_only_yi_repair_stucks_on_unique_courier(tisha):
    naive = tisha["naive_local_repair"]
    assert naive["assignment"] == {"XFER-JIA": "A", "XFER-YI": "A"}
    assert naive["feasible"] is False
    assert len(naive["courier_conflicts"]) == 1
    conflict = naive["courier_conflicts"][0]
    assert conflict["order_a"] == "XFER-JIA"
    assert conflict["order_b"] == "XFER-YI"
    assert conflict["overlap_minutes"] == 40


def test_global_optimum_is_yi_a_jia_c_with_minimal_changes(tisha):
    optimum = tisha["optimum"]
    assert optimum["feasible"] is True
    assert optimum["assignment"] == {"XFER-JIA": "C", "XFER-YI": "A"}
    assert optimum["rebooked_order_count"] == 2
    assert optimum["preserved_committed_acceptable"] == 0

    proof = tisha["minimality_proof"]
    assert proof["yi_committed_B_invalid_after_signoff"] is True
    assert proof["yi_has_only_A"] is True
    assert proof["lower_bound_rebooked_orders"] == 2
    assert proof["optimal_rebooked_orders"] == 2
    assert proof["achieves_lower_bound"] is True

    feasible = [o for o in tisha["all_assignment_options"] if o["feasible"]]
    assert len(feasible) == 1
    assert feasible[0]["assignment"] == {"XFER-JIA": "C", "XFER-YI": "A"}


def test_final_appointments_pass_all_parties_and_courier(ledger, tisha, xmid):
    final = build_final_appointments(ledger, tisha, xmid)
    by_id = {a["transfer_id"]: a for a in final["appointments"]}
    assert set(by_id) == {"XFER-YI", "XFER-JIA", "XFER-XMID"}
    assert by_id["XFER-YI"]["window_id"] == "A"
    assert by_id["XFER-JIA"]["window_id"] == "C"
    assert by_id["XFER-XMID"]["window_id"] == "W-XMID-OK"
    for appt in final["appointments"]:
        assert appt["duration_min"] == 40
        assert appt["all_parties_available_full_duration"] is True
    assert final["whole_batch_courier_conflicts"] == []


def test_courier_conflict_helper_allows_back_to_back():
    a = Interval(datetime(2018, 7, 22, 12, 0, tzinfo=timezone.utc),
                 datetime(2018, 7, 22, 12, 40, tzinfo=timezone.utc))
    b = Interval(datetime(2018, 7, 22, 12, 40, tzinfo=timezone.utc),
                 datetime(2018, 7, 22, 13, 20, tzinfo=timezone.utc))
    assert courier_double_bookings([("T1", "A", a), ("T2", "B", b)]) == []


# ---------------------------------------------------------------------------
# Cross-midnight / multi-timezone common open range
# ---------------------------------------------------------------------------

def test_cross_midnight_common_components_and_date_split(xmid):
    components = xmid["common_open_components_utc"]
    assert [c["minutes"] for c in components] == [30, 60]
    f1, f2 = components
    assert f1["start_utc"] == "2026-12-10T10:10:00Z"
    assert f2["start_utc"] == "2026-12-10T11:30:00Z"
    # Same absolute slot maps to different Gregorian dates in the two zones.
    assert "2026-12-10" in f2["receiver_wall"]   # Los Angeles
    assert "2026-12-11" in f2["sender_wall"]     # Auckland crossed midnight

    slot_check = xmid["approved_slot_check"]
    assert slot_check["window_id"] == "W-XMID-OK"
    assert slot_check["all_parties_available_full_duration"] is True
    assert xmid["contiguous_slot_found"]["start_utc"] == "2026-12-10T11:40:00Z"


def test_fragment_stitch_decoy_is_rejected(xmid):
    decoy = xmid["naive_stitch_decoy"]
    assert decoy["rejected"] is True
    assert decoy["check"]["all_parties_available_full_duration"] is False
    overlaps = decoy["overlap_by_component"]
    assert sum(o["minutes"] for o in overlaps) == 20  # only F1 tail
    # The decoy spans the gap between fragments; no single component contains it.
    receiver_evidence = next(ev for ev in decoy["check"]["parties"] if ev["party_role"] == "receiver")
    assert receiver_evidence["available_full_duration"] is False
    assert "零散片段" in receiver_evidence["detail"]


# ---------------------------------------------------------------------------
# Identity-independent same-named activities
# ---------------------------------------------------------------------------

def test_same_named_activities_are_identity_independent(ledger):
    named = ledger.activities_named("礼期馆际交换活动")
    assert len(named) == 2
    ids = {a.id for a in named}
    assert ids == {"ACT-EXCH-JLM-5778", "ACT-EXCH-NYC-5778"}
    sites = {a.site_id for a in named}
    assert sites == {"LIB-JLM", "LIB-NYC"}
    # Transfers key to distinct activity identities, never to the shared name.
    jia = ledger.transfer("XFER-JIA")
    yi = ledger.transfer("XFER-YI")
    assert jia.activity_id == "ACT-EXCH-JLM-5778"
    assert yi.activity_id == "ACT-EXCH-NYC-5778"


# ---------------------------------------------------------------------------
# End-to-end pipeline writes artifacts and keeps canonical answer
# ---------------------------------------------------------------------------

def test_pipeline_builds_complete_result_in_tmp(tmp_path):
    result = build_pipeline(output_dir=tmp_path)
    assert (tmp_path / "date_range_queries.json").exists()
    assert (tmp_path / "dispatch_schedule.json").exists()
    assert (tmp_path / "conflict_proof.json").exists()
    assert (tmp_path / "rebooking_rationale.json").exists()
    assert (tmp_path / "DISPATCH_REPORT.md").exists()

    q1 = result["date_range_queries"]["Q1_hebrew_nominal"]
    assert q1["tisha_5778_sample"]["resolution"]["observed"]["day"] == 10
    assert q1["esther_5784_advance_recheck"]["resolution"]["observed"]["day"] == 11

    assignment = result["tisha_solve"]["optimum"]["assignment"]
    assert assignment == {"XFER-JIA": "C", "XFER-YI": "A"}
    assert len(result["rebooking_rationale"]) == 3
    assert result["whole_batch_courier_conflicts"] == []

    report = (tmp_path / "DISPATCH_REPORT.md").read_text(encoding="utf-8")
    assert "乙 `XFER-YI` 用 A" in report or "乙" in report
    assert "XFER-YI" in report and "XFER-JIA" in report
    assert "Taanis Esther" in report and "9 of Av" in report
