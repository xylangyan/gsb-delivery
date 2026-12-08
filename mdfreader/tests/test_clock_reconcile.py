"""Tests for the clock-segment aware MDF reconciliation toolkit.

Every fixture MDF is generated on the fly with mdfreader itself (real MDF4
bytes re-read through the windowed pread path), so these tests exercise the
actual acceptance loop: write real MDF -> re-read -> segment comparison.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

TESTS_DIR = Path(__file__).parent
WORKSPACE_ROOT = TESTS_DIR.parent.parent
sys.path.insert(0, str(WORKSPACE_ROOT))

import mdfreader  # noqa: E402
from mdfreader.clockrecon.caseio import load_case_dir  # noqa: E402
from mdfreader.clockrecon.compare import evaluate_claims, reconcile_case, replay_report  # noqa: E402
from mdfreader.clockrecon.mdf_window import WindowedMDF  # noqa: E402
from mdfreader.clockrecon.model import Tolerance  # noqa: E402
from mdfreader.clockrecon.reference_case import (  # noqa: E402
    EXPECTED_REFERENCE,
    build_reference_case,
)


@pytest.fixture(scope="module")
def reference_case(tmp_path_factory: pytest.TempPathFactory) -> Path:
    case_dir = tmp_path_factory.mktemp("gsb62345-reference") / "case"
    return build_reference_case(case_dir)


@pytest.fixture(scope="module")
def reference_result(reference_case: Path) -> dict:
    bundle = load_case_dir(reference_case)
    return reconcile_case(bundle)


def _comp(result: dict, comparison_id: str) -> dict:
    matches = [c for c in result["comparisons"] if c["comparison_id"] == comparison_id]
    assert len(matches) == 1, f"{comparison_id} not unique: {[c['comparison_id'] for c in result['comparisons']]}"
    return matches[0]


def _ranges(intervals: list[dict]) -> list[list[float]]:
    return [[float(i["start_s"]), float(i["end_s"])] for i in intervals]


# ---------------------------------------------------------------------------
# Hand-derived ground truth for the reference scenario
# ---------------------------------------------------------------------------


def test_main_true_intervals_match_hand_derived_truth(reference_result: dict) -> None:
    comp = _comp(reference_result, "C-MAIN")
    expected = EXPECTED_REFERENCE["main_current"]
    assert _ranges(comp["match_intervals"]) == expected["match_intervals"]
    assert _ranges(comp["mismatch_intervals"]) == expected["mismatch_intervals"]

    incomparable = [
        {"range": [i["start_s"], i["end_s"]], "reason": i["reason"]}
        for i in comp["incomparable_intervals"]
        if not i.get("raster_gap")
    ]
    assert incomparable == expected["incomparable_intervals"]

    boundary_records = [hit["record"] for hit in comp["boundary_hits"]]
    assert boundary_records == expected["boundary_records"]
    for hit in comp["boundary_hits"]:
        assert abs(abs(hit["delta_s"]) - 1.0) < 1e-12


def test_batch_switch_volume_intervals_and_boundary(reference_result: dict) -> None:
    comp = _comp(reference_result, "C-B2")
    expected = EXPECTED_REFERENCE["batch2_current"]
    assert _ranges(comp["match_intervals"]) == expected["match_intervals"]
    assert _ranges(comp["mismatch_intervals"]) == expected["mismatch_intervals"]
    assert [i["reason"] for i in comp["incomparable_intervals"]] == ["mdf_invalid_samples"]
    assert [h["canonical_s"] for h in comp["boundary_hits"]] == expected["boundary_canonical"]
    assert comp["batch_id"] == "B2026-1121-B"


def test_overlapping_monitor_region_and_missing_combos(reference_result: dict) -> None:
    checks = reference_result["overlap_checks"]
    assert len(checks) == 1
    check = checks[0]
    expected = EXPECTED_REFERENCE["overlap"]
    assert check["status"] == expected["status"]
    grids = check["grids"]
    assert grids["a_invalid_or_missing"] == expected["a_invalid_or_missing"]
    assert grids["b_invalid_or_missing"] == expected["b_invalid_or_missing"]
    assert grids["gap_limited_points"] == 1
    assert check["delta_agreement_max_s"] < 1e-3

    ov = _comp(reference_result, "C-OV")
    gap_intervals = [i for i in ov["incomparable_intervals"] if i.get("raster_gap")]
    assert len(gap_intervals) == 1
    assert [gap_intervals[0]["start_s"], gap_intervals[0]["end_s"]] == [261.9, 263.0]
    invalid = [i for i in ov["incomparable_intervals"] if i["reason"] == "mdf_invalid_samples"]
    assert _ranges(invalid) == [[255.0, 255.1]]


def test_anchors_all_verified_with_real_provenance(reference_result: dict) -> None:
    anchors = reference_result["anchor_reports"]
    assert len(anchors) == 8
    assert all(a["anchor_status"] == "verified" for a in anchors), anchors
    main = _comp(reference_result, "C-MAIN")
    withdrawn = next(i for i in main["incomparable_intervals"] if i["reason"] == "withdrawn_sampling")
    span = withdrawn["provenance_span"]
    assert span["file"].endswith("roll_main.mf4")
    assert span["record_start"] == 150 and span["record_end"] == 171
    assert isinstance(span["byte_start"], int) and span["byte_end"] > span["byte_start"]


def test_reset_collision_diagnostics(reference_result: dict) -> None:
    diags = reference_result["reset_collision_diagnostics"]
    main_diag = next(d for d in diags if d["volume_id"] == "roll_main")
    clocks = {d["clock_id"] for d in diags if d["volume_id"] == "roll_main"}
    assert clocks == {"CLK_REF", "CLK_DUT"}
    for diag in (d for d in diags if d["volume_id"] == "roll_main"):
        assert any(c["coincident_local_seconds"] == [0.0, 119.0] for c in diag["collisions"])


def test_old_report_replay_is_independent_and_identical(reference_case: Path, reference_result: dict) -> None:
    bundle = load_case_dir(reference_case)
    replay = replay_report(bundle.old_report, bundle)
    assert replay["identical"] is True, replay["claim_diffs"]
    old_comp = replay["comparison_results"][0]
    assert _ranges(old_comp["match_intervals"]) == EXPECTED_REFERENCE["main_current"]["old_view_match_intervals"]
    # The replay uses the report-embedded ledger and ignores the withdrawal.
    assert all(i["reason"] != "withdrawn_sampling" for i in old_comp["incomparable_intervals"])


def test_new_report_claims_all_contradicted(reference_result: dict) -> None:
    evaluation = reference_result["new_report_evaluation"]
    assert evaluation["claim_count"] == 3
    assert evaluation["supported"] == EXPECTED_REFERENCE["new_report"]["supported_claims"]
    assert evaluation["contradicted"] == EXPECTED_REFERENCE["new_report"]["contradicted_claims"]
    verdict_by_id = {v["claim_id"]: v["verdict"] for v in evaluation["verdicts"]}
    assert all(v == "contradicted" for v in verdict_by_id.values())
    claim1 = next(v for v in evaluation["verdicts"] if v["claim_id"] == "NEW-CM-1")
    reasons = {c["reason"] for c in claim1["contradictions"]}
    assert "withdrawn_sampling" in reasons
    assert "beyond_tolerance" in reasons
    assert "mdf_invalid_samples" in reasons


def test_old_report_current_truth_shows_later_event_drift(reference_result: dict) -> None:
    evaluation = reference_result["old_report_evaluation_against_current_truth"]
    by_id = {v["claim_id"]: v for v in evaluation["verdicts"]}
    # OLD-CM-2 [49,74] contains the record-65 point that the local re-sign
    # turns into a -1.35 s mismatch under current truth.
    assert by_id["OLD-CM-2"]["verdict"] == "contradicted"
    point_conflicts = [
        c for v in evaluation["verdicts"] for c in v["contradictions"]
        if c["interval"] == [65.0, 65.0]
    ]
    assert point_conflicts


# ---------------------------------------------------------------------------
# Primitive reader / tolerance unit tests
# ---------------------------------------------------------------------------


def test_tolerance_boundary_is_inclusive() -> None:
    tol = Tolerance(value_s=1.0)
    assert tol.classify(1.0)[0] == "match"
    assert tol.classify(1.0)[1] is True
    assert tol.classify(-1.0)[0] == "match"
    assert tol.classify(-1.0)[1] is True
    cls, at_boundary, _ = tol.classify(1.0 + 5e-7)
    assert cls == "mismatch" and at_boundary is False
    cls, _, _ = tol.classify(0.999999)
    assert cls == "match"


def test_windowed_reader_matches_mdfreader_and_invalidation(reference_case: Path) -> None:
    path = reference_case / "roll_main.mf4"
    with WindowedMDF(str(path), volume_id="roll_main") as reader:
        group = reader.find_group("CLK_REF_T")
        ref_values, _ = reader.read_channel_slice(group, "CLK_REF_T", 0, 240)
        dut_values, dut_mask = reader.read_channel_slice(group, "CLK_DUT_T", 0, 240)
        resets = reader.find_reset_indices(group, "CLK_REF_T")
        assert len(resets) == 1
        assert resets[0]["at_record"] == 120
        assert resets[0]["from_value_s"] == 119.0
        assert resets[0]["to_value_s"] == 0.0
        assert dut_mask is not None
        assert dut_mask[[100, 101]].tolist() == [True, True]
        assert not dut_mask[99] and not dut_mask[102]

    full = mdfreader.Mdf(str(path))
    full_ref = np.asarray(full.get_channel_data("CLK_REF_T"), dtype=np.float64)
    full_dut = full.get_channel_data("CLK_DUT_T")
    np.testing.assert_allclose(ref_values, full_ref)
    assert isinstance(full_dut, np.ma.MaskedArray)
    # The windowed reader returns raw stored samples plus the invalid mask;
    # masked entries keep their stored values (the engine excludes them via
    # the mask), so compare against the MaskedArray's underlying data.
    np.testing.assert_allclose(dut_values, np.asarray(full_dut.data, dtype=np.float64))
    np.testing.assert_array_equal(dut_mask, np.asarray(full_dut.mask, dtype=bool))


def test_point_interval_overlap_detects_single_sample_claim() -> None:
    report = {
        "report_id": "unit",
        "claimed_intervals": [{"claim_id": "P1", "comparison_id": "C", "start_s": 49, "end_s": 74}],
    }
    results = [
        {
            "comparison_id": "C",
            "window_id": None,
            "match_intervals": [],
            "mismatch_intervals": [
                {"kind": "mismatch", "reason": "beyond_tolerance", "start_s": 65, "end_s": 65}
            ],
            "incomparable_intervals": [],
        }
    ]
    evaluation = evaluate_claims(report, results)
    verdict = evaluation["verdicts"][0]
    assert verdict["verdict"] == "contradicted"
    assert verdict["contradictions"][0]["interval"] == [65, 65]


def test_cli_reconcile_writes_json_and_markdown(reference_case: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from mdfreader.clockrecon.cli import main

    out_dir = tmp_path / "cli-out"
    rc = main(["reconcile", str(reference_case), "--out", str(out_dir)])
    assert rc == 0
    assert (out_dir / "reconciliation_result.json").exists()
    assert (out_dir / "reconciliation_report.md").exists()
    payload = json.loads((out_dir / "reconciliation_result.json").read_text(encoding="utf-8"))
    assert payload["schema"] == "clock-reconciliation/v1"
    captured = capsys.readouterr()
    assert "reconciliation summary" in captured.out


def test_auto_discovery_from_bare_mdf_and_segments(tmp_path: Path) -> None:
    mdf = mdfreader.Mdf()
    t = np.arange(0, 100, dtype=np.float64)
    mdf.add_channel("T_REF", t, "T_REF", master_type=1, unit="s")
    mdf.add_channel("T_DUT", t + 0.01 * np.sin(t / 5), "T_REF", unit="s")
    mdf.write4(str(tmp_path / "bare_roll.mf4"), column_oriented=False, compression=False)
    (tmp_path / "clock_segments.json").write_text(
        json.dumps(
            {
                "segments": [
                    {"segment_id": "R1", "clock_id": "CLK_REF", "role": "base",
                     "volume_id": "bare_roll", "channel": "T_REF",
                     "record_start": 0, "record_end": 100, "offset_s": 0.0},
                    {"segment_id": "D1", "clock_id": "CLK_DUT", "role": "base",
                     "volume_id": "bare_roll", "channel": "T_DUT",
                     "record_start": 0, "record_end": 100, "offset_s": 0.0},
                ]
            }
        ),
        encoding="utf-8",
    )
    bundle = load_case_dir(tmp_path)
    assert not bundle.manifest.get("comparisons")
    result = reconcile_case(bundle)
    assert len(result["comparisons"]) == 1
    comp = result["comparisons"][0]
    assert comp["records_compared"] == 100
    assert len(comp["match_intervals"]) == 1
    assert comp["match_intervals"][0]["start_s"] == 0.0
    assert comp["match_intervals"][0]["end_s"] == 99.0


@pytest.mark.slow
def test_benchmark_small_volume_meets_memory_budget(tmp_path: Path) -> None:
    from mdfreader.clockrecon.benchmark import run_benchmark

    report = run_benchmark(
        n_records=150_000,
        work_dir=str(tmp_path / "bench"),
        build=True,
    )
    assert report["windowed_recheck"]["max_rss_mib"] <= 96.0
    assert report["within_memory_budget"] is True
    assert report["full_volume_read"]["records"] == 150_000
    assert report["windowed_recheck"]["records_read"] > 0
    # The 30 % time ratio is validated at scale in the manual 8 M-record
    # benchmark (see MDF_CLOCK_RECONCILIATION.md); at 150 k records fixed
    # metadata costs dominate and make the ratio unrepresentative.
