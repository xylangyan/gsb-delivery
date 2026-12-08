"""Deterministic reference case for GSB1109-PERSONAL-62345.

Builds a small but complete MDF inspection case on disk::

    <case_dir>/
      roll_main.mf4      240 s, 1 s raster; both clocks restart at record 120
      roll_batch2.mf4     batch switch volume, canonical 240..279
      roll_overlap.mf4    10 Hz overlapping monitor region 250..270 with a
                          raster hole and invalid samples
      case_manifest.json  volumes / windows / comparisons / overlap wiring
      clock_segments.json the authoritative signed segment registry
      withdrawals.json    the later administrative withdrawal [150,170]
      inspection_old.json the still-valid old report (ledger as signed then)
      inspection_new.json the flawed new plot-based report claims

The schedule is specified once here; :data:`EXPECTED_REFERENCE` is the
hand-derived ground truth used by the test suite.  The old report's claimed
intervals are produced by a small independent oracle in this module (not by
the reconciliation engine).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

TOLERANCE_S = 1.0

MAIN_N = 240
MAIN_WINDOW = (10, 230)
RESTART_RECORD = 120
WITHDRAWN_RANGE = (150, 170)  # inclusive canonical seconds / records
MAIN_INVALID_RECORDS = (100, 101)
RESIGN_RANGE = (60, 80)
RESIGN_DELTA_S = -0.4
CALIBRATION_RANGE = (90, 110)
CALIBRATION_DELTA_S = 0.6
BOUNDARY_RECORDS = (40, 180)

# Explicit clock-bias schedule (DUT canonical minus REF canonical, seconds).
# Keys override the deterministic low-amplitude baseline.
MAIN_SPECIAL_BIAS: dict[int, float] = {
    40: 1.0,            # exactly on the +tolerance boundary -> match + flag
    45: 1.20,           # mismatch cluster start
    46: 1.35,
    47: 1.10,
    48: 1.0 + 5.0e-7,   # just outside the inclusive boundary
    49: 0.90,
    65: -0.95,          # inside old view; local re-sign shifts it to -1.35
    70: 0.45,           # re-sign turns +0.45 into +0.05
    75: 1.30,           # old mismatch; re-sign -0.4 -> 0.9000000000000001 match
    105: 0.55,          # late calibration +0.6 -> 1.15 mismatch
    106: 0.58,          # late calibration +0.6 -> 1.18 mismatch
    180: -1.0,          # exactly on the -tolerance boundary -> match + flag
    200: 1.25,          # true mismatch in every view
}

B2_N = 40
B2_WINDOW = (240, 275)
B2_OFFSET = 240
B2_INVALID_RECORDS = (25,)  # canonical 265
B2_SPECIAL_BIAS: dict[int, float] = {
    10: 1.0,   # canonical 250 exact boundary
    20: 1.2,   # canonical 260 mismatch
    30: -0.9,  # canonical 270 (shared with the overlap roll endpoint)
    25: 0.0,   # invalidated anyway
}

OV_START_C = 250.0
OV_END_C = 270.0
OV_DT = 0.1
OV_REMOVE_LOCAL = (12.0, 12.9)  # raster hole around canonical 262
OV_INVALID_LOCAL = (5.0, 5.1)    # canonical 255.0 / 255.1


def main_bias(record: int) -> float:
    if record in MAIN_SPECIAL_BIAS:
        return MAIN_SPECIAL_BIAS[record]
    return round(0.02 * math.sin(record / 5.0), 6)


def overlap_bias(canonical_c: float) -> float:
    """Shared regional bias function for batch2 and the 10 Hz overlap roll."""
    k = canonical_c - B2_OFFSET
    if abs(canonical_c - 250.0) < 1e-9:
        return 1.0
    if abs(canonical_c - 260.0) < 1e-9:
        return 1.2
    if abs(canonical_c - 270.0) < 1e-9:
        return -0.9
    return round(0.02 * math.sin(k / 3.0), 6)


def b2_bias(k: int) -> float:
    if k in B2_SPECIAL_BIAS and k not in (10, 20, 30):
        return B2_SPECIAL_BIAS[k]
    return overlap_bias(float(B2_OFFSET + k))


# ---------------------------------------------------------------------------
# Hand-derived ground truth (verified against the schedule above)
# ---------------------------------------------------------------------------

EXPECTED_REFERENCE: dict[str, Any] = {
    "case_id": "GSB1109-PERSONAL-62345-REFERENCE",
    "tolerance_s": TOLERANCE_S,
    "main_current": {
        "comparison_id": "C-MAIN",
        "match_intervals": [
            [10, 44],
            [49, 64],
            [66, 99],
            [102, 104],
            [107, 149],
            [171, 199],
            [201, 230],
        ],
        "mismatch_intervals": [[45, 48], [65, 65], [105, 106], [200, 200]],
        "incomparable_intervals": [
            {"range": [100, 101], "reason": "mdf_invalid_samples"},
            {"range": [150, 170], "reason": "withdrawn_sampling"},
        ],
        "boundary_records": [40, 180],
        "old_view_match_intervals": [
            [10, 44],
            [49, 74],
            [76, 99],
            [102, 199],
            [201, 230],
        ],
    },
    "batch2_current": {
        "comparison_id": "C-B2",
        "match_intervals": [[240, 259], [261, 264], [266, 275]],
        "mismatch_intervals": [[260, 260]],
        "incomparable_intervals": [{"range": [265, 265], "reason": "mdf_invalid_samples"}],
        "boundary_canonical": [250],
    },
    "overlap": {
        "check_id": "OV-B2-OV",
        "status": "consistent",
        "gap_limited_at_canonical": [262],
        "a_invalid_or_missing": 1,
        "b_invalid_or_missing": 2,
    },
    "new_report": {"contradicted_claims": 3, "supported_claims": 0},
    "old_replay_identical": True,
}


# ---------------------------------------------------------------------------
# Independent oracle for the old report's claimed intervals
# ---------------------------------------------------------------------------


def oracle_match_runs(
    n: int,
    window: tuple[int, int],
    bias_fn,
    invalid_records: set[int],
    *,
    corrections: list[tuple[int, int, float]] | None = None,
    withdrawn: tuple[int, int] | None = None,
) -> list[list[int]]:
    """Tiny standalone comparator used only to author report claims."""
    corrections = corrections or []
    runs: list[list[int]] = []
    current: list[int] | None = None

    def flush() -> None:
        nonlocal current
        if current:
            runs.append([current[0], current[-1]])
        current = None

    for record in range(window[0], window[1] + 1):
        incomparable = record in invalid_records
        if withdrawn is not None and withdrawn[0] <= record <= withdrawn[1]:
            incomparable = True
        delta = bias_fn(record)
        for lo, hi, delta_corr in corrections:
            if lo <= record <= hi:
                delta += delta_corr
        if not incomparable and abs(delta) <= TOLERANCE_S:
            if current is None:
                current = [record]
            else:
                current.append(record)
        else:
            flush()
    flush()
    return runs


# ---------------------------------------------------------------------------
# Case builder
# ---------------------------------------------------------------------------


def _write_mdf(path: Path, channels: list[tuple[str, Any, str, str]]) -> None:
    """Write one MDF4 row-oriented volume.

    ``channels`` is a list of ``(name, data, master_name, unit)``; the first
    channel is the time master (its ``master_name`` must equal its own name).
    """
    import mdfreader

    mdf = mdfreader.Mdf()
    for name, data, master_name, unit in channels:
        mdf.add_channel(name, data, master_name, master_type=1, unit=unit)
    mdf.write4(str(path), column_oriented=False, compression=False)


def _segments_current() -> list[dict[str, Any]]:
    return [
        {
            "segment_id": "REF-A-LEG1",
            "clock_id": "CLK_REF",
            "role": "base",
            "kind": "clock_restart_first_leg",
            "volume_id": "roll_main",
            "channel": "CLK_REF_T",
            "record_start": 0,
            "record_end": RESTART_RECORD,
            "local_start_s": 0.0,
            "local_end_s": 119.0,
            "offset_s": 0.0,
            "sign": 1,
            "signed_by": "acq-officer-zhao",
            "signed_at": "2026-11-20T18:05:00Z",
            "signature": "SIG-REF-A-20261120",
        },
        {
            "segment_id": "REF-B-LEG2",
            "clock_id": "CLK_REF",
            "role": "base",
            "kind": "restart_after_zero",
            "volume_id": "roll_main",
            "channel": "CLK_REF_T",
            "record_start": RESTART_RECORD,
            "record_end": MAIN_N,
            "local_start_s": 0.0,
            "local_end_s": 119.0,
            "offset_s": float(RESTART_RECORD),
            "sign": 1,
            "signed_by": "acq-officer-zhao",
            "signed_at": "2026-11-20T18:05:00Z",
            "signature": "SIG-REF-B-20261120",
        },
        {
            "segment_id": "DUT-A-LEG1",
            "clock_id": "CLK_DUT",
            "role": "base",
            "kind": "clock_restart_first_leg",
            "volume_id": "roll_main",
            "channel": "CLK_DUT_T",
            "record_start": 0,
            "record_end": RESTART_RECORD,
            "local_start_s": 0.0,
            "local_end_s": 119.0,
            "offset_s": 0.0,
            "sign": 1,
            "signed_by": "acq-officer-zhao",
            "signed_at": "2026-11-20T18:06:00Z",
            "signature": "SIG-DUT-A-20261120",
        },
        {
            "segment_id": "DUT-B-LEG2",
            "clock_id": "CLK_DUT",
            "role": "base",
            "kind": "restart_after_zero",
            "volume_id": "roll_main",
            "channel": "CLK_DUT_T",
            "record_start": RESTART_RECORD,
            "record_end": MAIN_N,
            "local_start_s": 0.0,
            "local_end_s": 119.0,
            "offset_s": float(RESTART_RECORD),
            "sign": 1,
            "signed_by": "acq-officer-zhao",
            "signed_at": "2026-11-20T18:06:00Z",
            "signature": "SIG-DUT-B-20261120",
        },
        {
            "segment_id": "RESIGN-DUT-60-80",
            "clock_id": "CLK_DUT",
            "role": "correction",
            "kind": "local_re_sign",
            "volume_id": "roll_main",
            "canonical_start_s": float(RESIGN_RANGE[0]),
            "canonical_end_s": float(RESIGN_RANGE[1]),
            "correction_s": RESIGN_DELTA_S,
            "supersedes": "DUT-A-LEG1[60,80]",
            "priority": 10,
            "signed_by": "local-signoff-inspector-li",
            "signed_at": "2026-11-22T14:20:00Z",
            "signature": "SIG-RESIGN-LI-20261122",
            "note": "局部改签：该子段重新签认偏移 -0.4 s",
        },
        {
            "segment_id": "CAL-LATE-DUT-90-110",
            "clock_id": "CLK_DUT",
            "role": "correction",
            "kind": "late_calibration",
            "volume_id": "roll_main",
            "canonical_start_s": float(CALIBRATION_RANGE[0]),
            "canonical_end_s": float(CALIBRATION_RANGE[1]),
            "correction_s": CALIBRATION_DELTA_S,
            "priority": 20,
            "signed_by": "late-calibration-survey-team-chen",
            "signed_at": "2026-11-23T09:10:00Z",
            "signature": "SIG-CAL-LATE-CHEN-20261123",
            "note": "迟勘校时段，晚于旧报告到达",
        },
        {
            "segment_id": "B2-REF-LEG",
            "clock_id": "CLK_REF_B2",
            "role": "base",
            "kind": "batch_switch_roll",
            "volume_id": "roll_batch2",
            "channel": "CLK_REF_B2",
            "record_start": 0,
            "record_end": B2_N,
            "local_start_s": 0.0,
            "local_end_s": float(B2_N - 1),
            "offset_s": float(B2_OFFSET),
            "sign": 1,
            "batch_id": "B2026-1121-B",
            "signed_by": "batch-logger-7",
            "signed_at": "2026-11-21T20:00:00Z",
            "signature": "SIG-B2-REF",
        },
        {
            "segment_id": "B2-DUT-LEG",
            "clock_id": "CLK_DUT_B2",
            "role": "base",
            "kind": "batch_switch_roll",
            "volume_id": "roll_batch2",
            "channel": "CLK_DUT_B2",
            "record_start": 0,
            "record_end": B2_N,
            "local_start_s": 0.0,
            "local_end_s": float(B2_N - 1),
            "offset_s": float(B2_OFFSET),
            "sign": 1,
            "batch_id": "B2026-1121-B",
            "signed_by": "batch-logger-7",
            "signed_at": "2026-11-21T20:00:00Z",
            "signature": "SIG-B2-DUT",
        },
        {
            "segment_id": "OV-REF-LEG",
            "clock_id": "CLK_REF_OV",
            "role": "base",
            "kind": "overlap_monitor_10hz",
            "volume_id": "roll_overlap",
            "channel": "CLK_REF_OV",
            "record_start": 0,
            "record_end": 191,
            "local_start_s": 0.0,
            "local_end_s": OV_END_C - OV_START_C,
            "offset_s": OV_START_C,
            "sign": 1,
            "batch_id": "B2026-1121-B",
            "signed_by": "overlap-monitor-rig",
            "signed_at": "2026-11-21T20:05:00Z",
            "signature": "SIG-OV-REF",
        },
        {
            "segment_id": "OV-DUT-LEG",
            "clock_id": "CLK_DUT_OV",
            "role": "base",
            "kind": "overlap_monitor_10hz",
            "volume_id": "roll_overlap",
            "channel": "CLK_DUT_OV",
            "record_start": 0,
            "record_end": 191,
            "local_start_s": 0.0,
            "local_end_s": OV_END_C - OV_START_C,
            "offset_s": OV_START_C,
            "sign": 1,
            "batch_id": "B2026-1121-B",
            "signed_by": "overlap-monitor-rig",
            "signed_at": "2026-11-21T20:05:00Z",
            "signature": "SIG-OV-DUT",
        },
    ]


def build_reference_case(case_dir: str | os.PathLike[str]) -> Path:
    """Create the full reference case under ``case_dir`` and return its path."""
    import numpy as np

    root = Path(case_dir)
    root.mkdir(parents=True, exist_ok=True)

    # ---- roll_main.mf4 -------------------------------------------------
    ref_local = np.array([i % RESTART_RECORD for i in range(MAIN_N)], dtype=np.float64)
    dut_local = np.array(
        [float(i % RESTART_RECORD) + main_bias(i) for i in range(MAIN_N)],
        dtype=np.float64,
    )
    main_mask = np.zeros(MAIN_N, dtype=bool)
    for record in MAIN_INVALID_RECORDS:
        main_mask[record] = True
    dut_masked = np.ma.array(dut_local, mask=main_mask)
    _write_mdf(
        root / "roll_main.mf4",
        [
            ("CLK_REF_T", ref_local, "CLK_REF_T", "s"),
            ("CLK_DUT_T", dut_masked, "CLK_REF_T", "s"),
        ],
    )

    # ---- roll_batch2.mf4 ----------------------------------------------
    b2_ref = np.arange(B2_N, dtype=np.float64)
    b2_dut = np.array([float(k) + b2_bias(k) for k in range(B2_N)], dtype=np.float64)
    b2_mask = np.zeros(B2_N, dtype=bool)
    for record in B2_INVALID_RECORDS:
        b2_mask[record] = True
    _write_mdf(
        root / "roll_batch2.mf4",
        [
            ("CLK_REF_B2", b2_ref, "CLK_REF_B2", "s"),
            ("CLK_DUT_B2", np.ma.array(b2_dut, mask=b2_mask), "CLK_REF_B2", "s"),
        ],
    )

    # ---- roll_overlap.mf4 ---------------------------------------------
    grid = np.round(np.arange(0.0, (OV_END_C - OV_START_C) + OV_DT / 2, OV_DT), 2)
    keep = ~np.array(
        [OV_REMOVE_LOCAL[0] - 1e-9 <= float(v) <= OV_REMOVE_LOCAL[1] + 1e-9 for v in grid]
    )
    ov_local = grid[keep].astype(np.float64)
    ov_canon = OV_START_C + ov_local
    ov_ref = ov_local.copy()
    ov_dut = np.array([float(local) + overlap_bias(float(canon)) for local, canon in zip(ov_local, ov_canon)])
    ov_mask = np.zeros(len(ov_local), dtype=bool)
    for bad_local in OV_INVALID_LOCAL:
        idx = int(np.argmin(np.abs(ov_local - bad_local)))
        if abs(ov_local[idx] - bad_local) < 1e-6:
            ov_mask[idx] = True
    _write_mdf(
        root / "roll_overlap.mf4",
        [
            ("CLK_REF_OV", ov_ref, "CLK_REF_OV", "s"),
            ("CLK_DUT_OV", np.ma.array(ov_dut, mask=ov_mask), "CLK_REF_OV", "s"),
        ],
    )

    # ---- manifests / ledgers / reports --------------------------------
    manifest = {
        "case_id": EXPECTED_REFERENCE["case_id"],
        "description": (
            "GSB1109-PERSONAL-62345 reference case: dual clock restarts at "
            "mid-roll, coincident local seconds, late calibration segment, "
            "local re-sign, exact tolerance boundaries, withdrawn sampling, "
            "batch switch, overlapping 10 Hz monitor and invalid samples."
        ),
        "tolerance_s": TOLERANCE_S,
        "volumes": [
            {"volume_id": "roll_main", "path": "roll_main.mf4", "batch_id": "B2026-1120-A"},
            {"volume_id": "roll_batch2", "path": "roll_batch2.mf4", "batch_id": "B2026-1121-B"},
            {"volume_id": "roll_overlap", "path": "roll_overlap.mf4", "batch_id": "B2026-1121-B"},
        ],
        "windows": [
            {"window_id": "W-MAIN", "start_s": float(MAIN_WINDOW[0]), "end_s": float(MAIN_WINDOW[1]), "volume_id": "roll_main"},
            {"window_id": "W-B2", "start_s": float(B2_WINDOW[0]), "end_s": float(B2_WINDOW[1]), "volume_id": "roll_batch2"},
            {"window_id": "W-OV", "start_s": OV_START_C, "end_s": OV_END_C, "volume_id": "roll_overlap"},
        ],
        "comparisons": [
            {
                "comparison_id": "C-MAIN",
                "window_id": "W-MAIN",
                "volume_id": "roll_main",
                "ref_clock": "CLK_REF",
                "dut_clock": "CLK_DUT",
                "ref_channel": "CLK_REF_T",
                "dut_channel": "CLK_DUT_T",
            },
            {
                "comparison_id": "C-B2",
                "window_id": "W-B2",
                "volume_id": "roll_batch2",
                "ref_clock": "CLK_REF_B2",
                "dut_clock": "CLK_DUT_B2",
                "ref_channel": "CLK_REF_B2",
                "dut_channel": "CLK_DUT_B2",
            },
            {
                "comparison_id": "C-OV",
                "window_id": "W-OV",
                "volume_id": "roll_overlap",
                "ref_clock": "CLK_REF_OV",
                "dut_clock": "CLK_DUT_OV",
                "ref_channel": "CLK_REF_OV",
                "dut_channel": "CLK_DUT_OV",
                "max_sample_gap_s": 0.5,
            },
        ],
        "overlap_checks": [
            {
                "check_id": "OV-B2-OV",
                "comparison_a": "C-B2",
                "comparison_b": "C-OV",
                "canonical_range": [OV_START_C, OV_END_C],
                "max_gap_s": 0.5,
            }
        ],
        "withdrawal_file": "withdrawals.json",
    }
    _dump_json(root / "case_manifest.json", manifest)
    _dump_json(root / "clock_segments.json", {"segments": _segments_current()})
    _dump_json(
        root / "withdrawals.json",
        {
            "withdrawals": [
                {
                    "volume_id": "roll_main",
                    "start_s": float(WITHDRAWN_RANGE[0]),
                    "end_s": float(WITHDRAWN_RANGE[1]),
                    "reason": "quality_withdrawal_after_signoff",
                    "source": "withdrawal-registry-2026-11-22",
                    "withdrawn_at": "2026-11-22T16:00:00Z",
                    "signed_by": "quality-board",
                    "detail": "The [150,170] sampling stretch was retracted after the old report; "
                    "the two neighbouring good points must not be treated as one continuous interval.",
                }
            ]
        },
    )

    old_runs = oracle_match_runs(
        MAIN_N,
        MAIN_WINDOW,
        main_bias,
        set(MAIN_INVALID_RECORDS),
    )
    old_report = {
        "report_id": "MDF-INSPECTION-OLD-20261121",
        "round": "old",
        "title": "第一次 MDF 巡检报告（按当时签认钟段）",
        "issued_at": "2026-11-21T09:00:00Z",
        "prompt_case": "GSB1109-PERSONAL-62345",
        "tolerance_s": TOLERANCE_S,
        "method": "signed segment ledger + actual MDF samples as visible at signing",
        "comparisons": [manifest["comparisons"][0]],
        "review_windows": [manifest["windows"][0]],
        "segment_ledger": [
            seg
            for seg in _segments_current()
            if seg["segment_id"] in ("REF-A-LEG1", "REF-B-LEG2", "DUT-A-LEG1", "DUT-B-LEG2")
        ],
        "sample_visibility": {
            "withdrawn_ranges_visible": [],
            "note": "Withdrawal registry and late calibration did not exist when this report was signed.",
        },
        "claimed_intervals": [
            {"claim_id": f"OLD-CM-{idx + 1}", "comparison_id": "C-MAIN", "start_s": r[0], "end_s": r[1]}
            for idx, r in enumerate(old_runs)
        ],
    }
    _dump_json(root / "inspection_old.json", old_report)

    new_report = {
        "report_id": "MDF-INSPECTION-NEW-20261124",
        "round": "new",
        "title": "第二次 MDF 巡检报告（仅按成图目测，未复盘钟段）",
        "issued_at": "2026-11-24T10:30:00Z",
        "prompt_case": "GSB1109-PERSONAL-62345",
        "tolerance_s": TOLERANCE_S,
        "method": "plot overlay of local clock seconds; restart wraps and withdrawn gap not modelled",
        "comparisons": [manifest["comparisons"][0]],
        "review_windows": [manifest["windows"][0]],
        "segment_ledger": _segments_current(),
        "claimed_intervals": [
            {
                "claim_id": "NEW-CM-1",
                "comparison_id": "C-MAIN",
                "start_s": 10,
                "end_s": 230,
                "label": "图上 [10,230] 看似一条连续合格段",
            },
            {
                "claim_id": "NEW-CM-2",
                "comparison_id": "C-MAIN",
                "start_s": 120,
                "end_s": 180,
                "label": "半途重开后本地秒数重合造成的跨段假吻合",
            },
            {
                "claim_id": "NEW-CM-3",
                "comparison_id": "C-MAIN",
                "start_s": 85,
                "end_s": 115,
                "label": "迟勘校时段被错套到相邻腿后的合格判断",
            },
        ],
    }
    _dump_json(root / "inspection_new.json", new_report)
    return root


def _dump_json(path: Path, payload: Any) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
