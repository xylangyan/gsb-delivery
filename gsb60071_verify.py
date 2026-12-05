#!/usr/bin/env python3
"""Independent acceptance verifier for GSB1109-PERSONAL-60071.

Checks the delivered ZIP exactly along the two station paths and re-derives
the optimum from the work-order JSON with a separate, minimal implementation.
Exits 0 when every criterion passes, 1 otherwise.
"""

from __future__ import annotations

import csv
import json
import math
import struct
import sys
import zipfile
from itertools import product
from pathlib import Path

import numpy as np
from roifile import ImagejRoi, roiread

ROOT = Path(__file__).resolve().parent
ZIP_PATH = ROOT / "GSB1109-PERSONAL-60071_ROI.zip"
WO_PATH = ROOT / "gsb60071_work_order.json"
CSV_PATH = ROOT / "gsb60071_candidates.csv"
AUDIT_PATH = ROOT / "gsb60071_audit.json"

failures: list[str] = []
passes: list[str] = []


def check(condition: bool, label: str, detail: str = "") -> None:
    if condition:
        passes.append(f"PASS {label}" + (f" — {detail}" if detail else ""))
        print(f"PASS {label}" + (f" — {detail}" if detail else ""))
    else:
        failures.append(f"{label} {detail}")
        print(f"FAIL {label} — {detail}")


def java_cell_from_bytes(data: bytes) -> tuple[int, int, int, int, float, float]:
    """Read the true integer header/sections and float section directly."""
    version, roitype, top, left, bottom, right, n = struct.unpack_from(
        ">hBxhhhhH", data, 4
    )
    int_x = struct.unpack_from(">h", data, 64)[0]
    int_y = struct.unpack_from(">h", data, 66)[0]
    float_x = struct.unpack_from(">f", data, 64 + n * 4)[0]
    float_y = struct.unpack_from(">f", data, 64 + n * 4 + 4)[0]
    cell_x = int_x + left
    cell_y = int_y + top
    return roitype, n, (left, top, right, bottom), (cell_x, cell_y), (float_x, float_y)


def main() -> int:
    work_order = json.loads(WO_PATH.read_text(encoding="utf-8"))

    task_zips = sorted(p.name for p in ROOT.glob("GSB1109-PERSONAL-60071*.zip") if p.is_file())
    check(task_zips == [ZIP_PATH.name], "single-task-zip", f"task zips={task_zips}")
    combo_zips = [p.name for p in ROOT.glob("*.zip") if "combo" in p.name.lower() or "candidate" in p.name.lower()]
    check(not combo_zips, "no-per-combination-archives", f"combo zips={combo_zips}")
    other_root_zips = sorted(p.name for p in ROOT.glob("*.zip") if p.is_file() and p.name != ZIP_PATH.name)
    if other_root_zips:
        print(f"  info: other root zips (not part of delivery): {other_root_zips}")
    check(ZIP_PATH.is_file(), "zip-exists", str(ZIP_PATH.name))

    with zipfile.ZipFile(ZIP_PATH) as zf:
        entries = zf.namelist()
        check(entries == ["P.roi", "Q.roi"], "zip-entries", str(entries))
        raw = {name: zf.read(name) for name in entries}

    for name, data in raw.items():
        check(data[:4] == b"Iout", f"{name}-magic-Iout", data[:4])
        roitype, n, bounds, cell, floats = java_cell_from_bytes(data)
        print(
            f"  byte-section {name}: roitype={roitype} n={n} bounds(l,t,r,b)={bounds} "
            f"legacy_cell={cell} raw_float=({floats[0]!r},{floats[1]!r})"
        )

    p_bytes = raw["P.roi"]
    q_bytes = raw["Q.roi"]
    _, _, _, p_cell_bytes, p_float_bytes = java_cell_from_bytes(p_bytes)
    _, _, _, q_cell_bytes, q_float_bytes = java_cell_from_bytes(q_bytes)
    check(p_cell_bytes == (0, 2), "P-byte-cell-(0,2)", str(p_cell_bytes))
    check(q_cell_bytes == (1, 2), "Q-byte-cell-(1,2)", str(q_cell_bytes))
    check(abs(p_float_bytes[0] - np.float32(0.49)) < 1e-7, "P-byte-float-0.49", repr(p_float_bytes[0]))
    check(abs(q_float_bytes[0] - np.float32(0.51)) < 1e-7, "Q-byte-float-0.51", repr(q_float_bytes[0]))
    check(p_float_bytes[1] == 2.0 and q_float_bytes[1] == 2.0, "both-y-2", str((p_float_bytes[1], q_float_bytes[1])))

    rois = roiread(ZIP_PATH)
    check(len(rois) == 2, "roiread-count-2", f"got {len(rois)}")
    by_name = {roi.name: roi for roi in rois}
    check(set(by_name) == {"P", "Q"}, "roi-internal-names-preserved", str(sorted(by_name)))

    p_roi = ImagejRoi.frombytes(p_bytes)
    q_roi = ImagejRoi.frombytes(q_bytes)
    p_chain_float = p_roi.coordinates()
    q_chain_float = q_roi.coordinates()
    p_dist = float(np.hypot(
        float(p_chain_float[0, 0]) - float(q_chain_float[0, 0]),
        float(p_chain_float[0, 1]) - float(q_chain_float[0, 1]),
    ))
    check(p_dist <= 0.1, "reopened-distance<=0.1", f"distance={p_dist:.9f}")
    check(0.01 < p_dist < 0.03, "reopened-distance~0.02", f"distance={p_dist:.9f}")

    p_cell_api = (
        int(p_roi.integer_coordinates[0, 0]) + int(p_roi.left),
        int(p_roi.integer_coordinates[0, 1]) + int(p_roi.top),
    )
    q_cell_api = (
        int(q_roi.integer_coordinates[0, 0]) + int(q_roi.left),
        int(q_roi.integer_coordinates[0, 1]) + int(q_roi.top),
    )
    check(p_cell_api == (0, 2) and q_cell_api == (1, 2), "api-legacy-cells", f"P={p_cell_api} Q={q_cell_api}")
    check(p_cell_api != q_cell_api, "two-distinct-cells", f"P={p_cell_api} Q={q_cell_api}")
    check((p_roi.c_position, p_roi.z_position, p_roi.t_position) == (1, 1, 1), "P-axis-sections-1based",
          str((p_roi.c_position, p_roi.z_position, p_roi.t_position)))
    check((q_roi.c_position, q_roi.z_position, q_roi.t_position) == (1, 1, 1), "Q-axis-sections-1based",
          str((q_roi.c_position, q_roi.z_position, q_roi.t_position)))
    check(int(p_roi.roitype) == 10 and int(q_roi.roitype) == 10, "point-roi-type", "roitype=10")

    naive_p = ImagejRoi.frompoints([[0.5, 2.0]], name="P-naive", c=0, z=0, t=0)
    naive_q = ImagejRoi.frompoints([[0.51, 2.0]], name="Q-naive", c=0, z=0, t=0)
    naive_p = ImagejRoi.frombytes(naive_p.tobytes())
    naive_q = ImagejRoi.frombytes(naive_q.tobytes())
    naive_p_cell = (int(naive_p.integer_coordinates[0, 0]) + naive_p.left, int(naive_p.integer_coordinates[0, 1]) + naive_p.top)
    naive_q_cell = (int(naive_q.integer_coordinates[0, 0]) + naive_q.left, int(naive_q.integer_coordinates[0, 1]) + naive_q.top)
    naive_dist = float(np.hypot(naive_p.coordinates()[0, 0] - naive_q.coordinates()[0, 0], 0.0))
    check(naive_p_cell == naive_q_cell == (1, 2), "naive-pair-overlaps-cell-1",
          f"P0.5={naive_p_cell} Q0.51={naive_q_cell} dist={naive_dist:.6f}")
    check(naive_dist <= 0.1, "naive-pair-passes-distance-only", f"dist={naive_dist:.6f}")

    with CSV_PATH.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    required_columns = {"明细编号", "费用", "标注归属", "通道c(0基)", "层z(0基)", "帧t(0基)", "原发生名"}
    check(required_columns <= set(rows[0].keys()), "candidate-table-columns", str(sorted(rows[0].keys())))
    check(len(rows) == 4, "candidate-table-4-rows", f"rows={len(rows)}")
    check({r["原发生名"] for r in rows} == {"P", "Q"}, "candidate-table-names", str({r["原发生名"] for r in rows}))

    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    check(audit["selected_detail_nos"] == ["MX-60071-P-02", "MX-60071-Q-02"], "audit-selection",
          str(audit["selected_detail_nos"]))
    check(all(probe["matches_expectation"] for probe in audit["probes"]), "audit-probes-match",
          str([(p["probe_id"], p["observed_feasible"]) for p in audit["probes"]]))

    def independent_enumeration(legacy):
        candidates = work_order["candidates"]
        p_rows = [c for c in candidates if c["point_id"] == "P"]
        q_rows = [c for c in candidates if c["point_id"] == "Q"]
        ranges = work_order["axis_ranges_0based"]
        winners = []
        for p, q in product(p_rows, q_rows):
            rp = ImagejRoi.frompoints([[p["x"], p["y"]]], name=p["occurrence_name"], c=p["c"], z=p["z"], t=p["t"])
            rq = ImagejRoi.frompoints([[q["x"], q["y"]]], name=q["occurrence_name"], c=q["c"], z=q["z"], t=q["t"])
            rp = ImagejRoi.frombytes(rp.tobytes())
            rq = ImagejRoi.frombytes(rq.tobytes())
            dist = math.hypot(float(rp.coordinates()[0, 0]) - float(rq.coordinates()[0, 0]),
                              float(rp.coordinates()[0, 1]) - float(rq.coordinates()[0, 1]))
            cp = (int(rp.integer_coordinates[0, 0]) + rp.left, int(rp.integer_coordinates[0, 1]) + rp.top)
            cq = (int(rq.integer_coordinates[0, 0]) + rq.left, int(rq.integer_coordinates[0, 1]) + rq.top)
            reasons = []
            if dist > 0.1:
                reasons.append("distance")
            if cp == cq:
                reasons.append("same-cell")
            for cand, cell in ((p, cp), (q, cq)):
                plane = (cand["c"], cand["z"], cand["t"])
                for rec in legacy:
                    scope = rec["scope"]
                    planes = list(product(
                        list(range(ranges["c"][0], ranges["c"][1] + 1)) if scope["c"] == "all" else scope["c"],
                        list(range(ranges["z"][0], ranges["z"][1] + 1)) if scope["z"] == "all" else scope["z"],
                        list(range(ranges["t"][0], ranges["t"][1] + 1)) if scope["t"] == "all" else scope["t"],
                    ))
                    if plane in planes and tuple(rec["locked_cell"]) == cell:
                        reasons.append(f"lock:{rec['record_id']}")
            if not reasons:
                winners.append((p["detail_no"], q["detail_no"], p["cost"] + q["cost"],
                                (p["detail_order"], q["detail_order"])))
        winners.sort(key=lambda item: (item[2], item[3]))
        return winners

    real_winners = independent_enumeration(work_order["legacy_records"])
    check(real_winners and real_winners[0][:2] == ("MX-60071-P-02", "MX-60071-Q-02"),
          "independent-optimum-real-scope", str(real_winners))

    all_channel_legacy = json.loads(json.dumps(work_order["legacy_records"]))
    for rec in all_channel_legacy:
        if rec["record_id"] == "OLD-LOCK-CELL0-CH1":
            rec["scope"]["c"] = "all"
    probe_winners = independent_enumeration(all_channel_legacy)
    check(probe_winners == [], "independent-all-channel-probe-infeasible", str(probe_winners))

    print()
    print(f"SUMMARY: {len(passes)} passed, {len(failures)} failed")
    if failures:
        for item in failures:
            print("FAILED:", item)
        return 1
    print("VERIFY PASS: delivered ZIP satisfies both stations and all work-order constraints")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
