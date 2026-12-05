"""Acceptance and mechanism tests for the sea-calibration selection engine.

The default backend is the dependency-free box directory, so the exact
sweep is testable without libspatialindex. A real ``rtree.index.Index``
integration test runs automatically when the native R-tree stack loads.
"""

from __future__ import annotations

import json
import sys
from fractions import Fraction
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sea_calib.directory import rtree_available  # noqa: E402
from sea_calib.engine import Analyzer  # noqa: E402
from sea_calib.geometry import (  # noqa: E402
    dist2_point_bbox,
    distance2_poly,
    crossing_roots,
    fmt,
    fr,
)
from sea_calib.model import Approval, Segment  # noqa: E402
from sea_calib.report import build_answers, check_expected, write_outputs  # noqa: E402
from sea_calib.runner import run_all, run_profile  # noqa: E402
from sea_calib.scenario import build_spec  # noqa: E402


def _point(report, station):
    for decision in report.result.points:
        if decision.station == fr(station):
            return decision
    raise KeyError(station)


def _transition(report, station):
    for transition in report.result.transitions:
        if transition.station == fr(station):
            return transition
    raise KeyError(station)


def test_exact_crossover_positions():
    segment = Segment.from_points((0, 0), (10, 0))
    q_start = distance2_poly(segment, (Fraction(0), Fraction(0)))
    q_middle = distance2_poly(segment, (Fraction(5), Fraction(1)))
    q_end = distance2_poly(segment, (Fraction(10), Fraction(0)))

    first = crossing_roots(q_start, q_middle, Fraction(0), Fraction(10))
    second = crossing_roots(q_middle, q_end, Fraction(0), Fraction(10))

    assert first == [Fraction(13, 5)]
    assert second == [Fraction(37, 5)]
    assert fmt(Fraction(13, 5)) == "2.6"
    assert fmt(Fraction(37, 5)) == "7.4"


def test_approval_endpoint_inclusion_semantics():
    closed = Approval(Fraction(4), Fraction(6), True, True)
    assert closed.contains("4") and closed.contains("6") and closed.contains("5")
    assert not closed.contains("3.99") and not closed.contains("6.01")

    open_ends = Approval(Fraction(4), Fraction(6), False, False)
    assert not open_ends.contains("4") and not open_ends.contains("6")
    assert open_ends.contains("5")

    singleton = Approval(Fraction(5), Fraction(5), True, True)
    assert singleton.contains("5")
    assert not singleton.contains("4.99") and not singleton.contains("5.01")


def test_bbox_lower_bound_never_exceeds_true_distance():
    spec = build_spec("stage1_baseline")
    for board in spec.boards:
        cold_coord = {100: (0, 0), 200: (5, 1), 300: (10, 0), 404: (5, 97)}[board.orig_id]
        for station in ["0", "1.3", "2.6", "5", "7.4", "9.87", "10"]:
            point = spec.segment.point_at(station)
            lower_sq = dist2_point_bbox(point, board.bbox)
            true_sq = (point[0] - cold_coord[0]) ** 2 + (point[1] - cold_coord[1]) ** 2
            assert lower_sq <= true_sq


def test_stage1_baseline_switches_ties_and_decoy_prune(tmp_path):
    report = run_profile("stage1_baseline", data_root=tmp_path / "data", backend="pure")
    result = report.result

    assert [item.station for item in result.transitions] == [Fraction(13, 5), Fraction(37, 5)]
    assert _transition(report, "2.6").point_holder_orig == 100
    assert _transition(report, "7.4").point_holder_orig == 200

    at_26 = _point(report, "2.6")
    assert at_26.status == "unique"
    assert at_26.chosen_orig_id == 100
    assert at_26.tie_orig_ids == [100, 200]

    at_74 = _point(report, "7.4")
    assert at_74.chosen_orig_id == 200
    assert at_74.tie_orig_ids == [200, 300]

    before = _point(report, "2.59")
    after = _point(report, "2.61")
    assert before.chosen_orig_id == 100
    assert after.chosen_orig_id == 200

    at_start = _point(report, "0")
    at_end = _point(report, "10")
    assert at_start.chosen_orig_id == 100
    assert at_end.chosen_orig_id == 300

    assert result.cold_successful_reads == 3
    assert all(not (record["orig_id"] == 404 and record["ok"]) for record in result.fetch_ledger)
    assert [item["orig_id"] for item in result.pruned] == [404]
    proof = result.pruned[0]
    assert proof["possible_change_ranges"] == []

    directory_audit = {
        item["orig_id"]: item
        for item in result.directory_audit
        if "bbox_matches_manifest_exact" in item
    }
    assert directory_audit[100]["bbox_matches_manifest_exact"]
    cold_checks = [item for item in result.directory_audit if item.get("check") == "cold_coordinate_inside_bbox"]
    assert cold_checks and all(item["inside"] for item in cold_checks)


def test_stage2_locked_follows_approval_boundaries(tmp_path):
    report = run_profile("stage2_locked", data_root=tmp_path / "data", backend="pure")

    transition_4 = _transition(report, "4")
    transition_6 = _transition(report, "6")
    assert transition_4.kind == "approval_boundary"
    assert (transition_4.left_orig, transition_4.right_orig, transition_4.point_holder_orig) == (
        100, 200, 200
    )
    assert (transition_6.left_orig, transition_6.right_orig, transition_6.point_holder_orig) == (
        200, 300, 200
    )

    assert _point(report, "3.99").chosen_orig_id == 100
    assert _point(report, "4").chosen_orig_id == 200
    assert _point(report, "5").chosen_orig_id == 200
    assert _point(report, "6").chosen_orig_id == 200
    assert _point(report, "6.01").chosen_orig_id == 300


def test_stage3_smaller_twin_holds_only_at_x5(tmp_path):
    report = run_profile("stage3_renumber_twin", data_root=tmp_path / "data", backend="pure")

    at_five = _point(report, "5")
    assert at_five.chosen_orig_id == 3
    assert at_five.chosen_local_id == 5
    assert at_five.tie is True
    assert at_five.tie_orig_ids == [3, 7]
    assert at_five.chosen_coord == ("5", "1")

    assert _point(report, "4.99").chosen_orig_id == 7
    assert _point(report, "5.01").chosen_orig_id == 7
    assert _point(report, "4").chosen_orig_id == 7
    assert _point(report, "6").chosen_orig_id == 7

    point_only = [item for item in report.result.transitions if item.kind == "boundary_point_only"]
    assert len(point_only) == 1
    assert point_only[0].station == Fraction(5)
    assert point_only[0].point_holder_orig == 3

    provenance = {evidence.orig_id: evidence for evidence in at_five.evidence}
    twin_evidence = provenance[3]
    assert twin_evidence.state == "resolved"
    assert twin_evidence.coord == ("5", "1")
    assert at_five.rtree_order_local_ids  # ordinary R-tree point query was issued


def test_final_live_unreadable_range_and_decoy(tmp_path):
    report = run_profile("final_live", data_root=tmp_path / "data", backend="pure")
    result = report.result

    assert len(result.uncertainties) == 1
    uncertainty = result.uncertainties[0]
    assert uncertainty["orig_id"] == 707
    assert uncertainty["cold_object"] == "707.json"
    assert uncertainty["possible_change_ranges"] == [["6", "9.85"]]

    at_nine = _point(report, "9")
    assert at_nine.status == "undecided"
    assert at_nine.chosen_orig_id == 300
    assert any(item["orig_id"] == 707 for item in at_nine.uncertainty)
    assert at_nine.rtree_order_local_ids[0] == 6

    at_985 = _point(report, "9.85")
    assert at_985.status == "unique"
    assert at_985.chosen_orig_id == 300
    u_evidence = next(item for item in at_985.evidence if item.orig_id == 707)
    assert u_evidence.state == "bb_pruned_at_point"

    ledger = {record["orig_id"]: record for record in result.fetch_ledger}
    assert ledger[404]["ok"] is True
    assert ledger[707]["ok"] is False
    assert _point(report, "5").chosen_orig_id == 3


def test_all_prompt_checks_pass_and_outputs_written(tmp_path):
    reports = run_all(workspace_root=ROOT, data_root=tmp_path / "scenario_data", backend="pure")
    out_dir = tmp_path / "output"
    written = write_outputs(reports, out_dir)
    failures = [check for check in written["checks"] if not check["pass"]]
    assert failures == [], failures

    answers = build_answers(reports)
    checks = check_expected(answers)
    assert all(check["pass"] for check in checks)

    for name in ("report.md", "report.json", "answers.json", "checks.json"):
        assert (out_dir / name).is_file()
    manifest = json.loads((tmp_path / "scenario_data" / "stage1_baseline" / "manifest.json").read_text())
    assert {board["orig_id"] for board in manifest["boards"]} == {100, 200, 300, 404}
    assert (tmp_path / "scenario_data" / "stage1_baseline" / "cold" / "200.json").is_file()
    assert not (tmp_path / "scenario_data" / "final_live" / "cold" / "707.json").exists()


@pytest.mark.skipif(not rtree_available(), reason="libspatialindex_c native library unavailable")
def test_real_rtree_backend_matches_pure_results(tmp_path):
    reports = run_all(workspace_root=ROOT, data_root=tmp_path / "rtree_data", backend="rtree")
    stage1 = next(report for report in reports if report.profile == "stage1_baseline")
    assert "rtree" in stage1.result.backend
    assert [item.station for item in stage1.result.transitions] == [Fraction(13, 5), Fraction(37, 5)]
    assert _point(stage1, "5").chosen_orig_id == 200
    assert stage1.result.pruned[0]["orig_id"] == 404
    directory_audit = [
        item for item in stage1.result.directory_audit if "bbox_matches_manifest_exact" in item
    ]
    assert len(directory_audit) == 4
    assert all(item["bbox_matches_manifest_exact"] for item in directory_audit)
    assert (tmp_path / "rtree_data" / "stage1_baseline" / "rtree" / "boards.idx").exists()
    assert (tmp_path / "rtree_data" / "stage1_baseline" / "rtree" / "boards.dat").exists()
