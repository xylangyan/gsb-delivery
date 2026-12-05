#!/usr/bin/env python3
"""GSB1109-PERSONAL-60071: select approved subpixel landings and emit one ROI ZIP.

The work order is transcribed in ``gsb60071_work_order.json``.  Every candidate
combination is evaluated with the same roifile calls the two stations use:

* distance station: ``roiread`` / ``ImagejRoi.frombytes`` then
  ``ImagejRoi.coordinates()`` (default subpixel floats stored in the file);
* legacy pipeline: ``integer_coordinates + left/top`` reconstructs the grid cell.

Exactly one ZIP is written for the winning combination; counterfactual channel
scope probes stay in memory and never produce archives.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
from roifile import (
    ROI_OPTIONS,
    ROI_POINT_SIZE,
    ROI_TYPE,
    ImagejRoi,
    roiwrite,
    roiread,
)

ROOT = Path(__file__).resolve().parent
WORK_ORDER_PATH = ROOT / "gsb60071_work_order.json"
CANDIDATE_CSV_PATH = ROOT / "gsb60071_candidates.csv"
AUDIT_JSON_PATH = ROOT / "gsb60071_audit.json"
REPORT_MD_PATH = ROOT / "gsb60071_decision_report.md"
ZIP_PATH = ROOT / "GSB1109-PERSONAL-60071_ROI.zip"

DISTANCE_LIMIT_EPS = 1e-12


def load_work_order() -> dict[str, Any]:
    return json.loads(WORK_ORDER_PATH.read_text(encoding="utf-8"))


def build_point_roi(candidate: dict[str, Any]) -> ImagejRoi:
    """Build one POINT ROI from one approved float landing via roifile."""
    x = float(candidate["x"])
    y = float(candidate["y"])
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError(f"candidate {candidate['detail_no']} has non-finite coords")
    roi = ImagejRoi.frompoints(
        [[x, y]],
        name=str(candidate["occurrence_name"]),
        c=int(candidate["c"]),
        z=int(candidate["z"]),
        t=int(candidate["t"]),
    )
    roi.roitype = ROI_TYPE.POINT
    roi.point_size = ROI_POINT_SIZE.LARGE
    roi.options |= ROI_OPTIONS.SHOW_LABELS
    return roi


def reopen_via_original_call(roi: ImagejRoi) -> ImagejRoi:
    """Round-trip ROI bytes through the same decoder as ``roiread`` entries."""
    return ImagejRoi.frombytes(roi.tobytes())


def read_coordinate_chain(roi: ImagejRoi) -> dict[str, Any]:
    """Read both coordinate representations exactly as acceptance does."""
    floats = roi.coordinates()
    float_x = float(floats[0, 0])
    float_y = float(floats[0, 1])
    integer_relative = [int(v) for v in roi.integer_coordinates[0]]
    cell_x = integer_relative[0] + int(roi.left)
    cell_y = integer_relative[1] + int(roi.top)
    return {
        "name": roi.name,
        "float_x": float_x,
        "float_y": float_y,
        "float32_x": float(np.float32(roi.coordinates()[0, 0])),
        "integer_relative_xy": integer_relative,
        "left": int(roi.left),
        "top": int(roi.top),
        "right": int(roi.right),
        "bottom": int(roi.bottom),
        "grid_cell_xy": [cell_x, cell_y],
        "c_stored_1based": int(roi.c_position),
        "z_stored_1based": int(roi.z_position),
        "t_stored_1based": int(roi.t_position),
        "roitype": int(roi.roitype),
        "subpixel_resolution": bool(roi.subpixelresolution),
    }


def resolve_planes(scope: dict[str, Any], ranges: dict[str, list[int]]) -> list[tuple[int, int, int]]:
    """Enumerate actual (c, z, t) planes covered by a legacy scope."""
    axes: dict[str, list[int]] = {}
    for axis in ("c", "z", "t"):
        value = scope.get(axis, [])
        if value == "all":
            axes[axis] = list(range(int(ranges[axis][0]), int(ranges[axis][1]) + 1))
        else:
            axes[axis] = [int(v) for v in value]
    return list(product(axes["c"], axes["z"], axes["t"]))


def legacy_conflicts(
    candidate: dict[str, Any],
    cell: tuple[int, int],
    legacy_records: list[dict[str, Any]],
    ranges: dict[str, list[int]],
) -> list[dict[str, Any]]:
    """Return signed/legacy locks occupied on the candidate's actual plane."""
    plane = (int(candidate["c"]), int(candidate["z"]), int(candidate["t"]))
    conflicts = []
    for record in legacy_records:
        planes = resolve_planes(record["scope"], ranges)
        if plane not in planes:
            continue
        locked = tuple(int(v) for v in record["locked_cell"])
        if locked == cell:
            conflicts.append(
                {
                    "record_id": record["record_id"],
                    "occurrence_name": record["occurrence_name"],
                    "locked_cell": list(locked),
                    "plane": list(plane),
                    "signed": bool(record.get("signed", False)),
                }
            )
    return conflicts


def evaluate_combinations(
    work_order: dict[str, Any],
    legacy_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enumerate every candidate combination for each neighbor pair.

    Distance and cells come from roifile reopen; grid locks are checked per
    actual c/z/t plane.  Returns the full matrix plus cost-ranked feasible
    combinations.
    """
    if legacy_records is None:
        legacy_records = work_order["legacy_records"]
    ranges = work_order["axis_ranges_0based"]
    candidates_by_point: dict[str, list[dict[str, Any]]] = {}
    for candidate in work_order["candidates"]:
        candidates_by_point.setdefault(candidate["point_id"], []).append(candidate)
    for rows in candidates_by_point.values():
        rows.sort(key=lambda row: int(row["detail_order"]))

    matrix: list[dict[str, Any]] = []
    feasible: list[dict[str, Any]] = []

    for pair in work_order["neighbor_pairs"]:
        member_ids = list(pair["point_ids"])
        choice_lists = [candidates_by_point[point_id] for point_id in member_ids]
        for combo in product(*choice_lists):
            built = {candidate["point_id"]: build_point_roi(candidate) for candidate in combo}
            reopened = {pid: reopen_via_original_call(roi) for pid, roi in built.items()}
            chains = {pid: read_coordinate_chain(roi) for pid, roi in reopened.items()}

            first = chains[member_ids[0]]
            second = chains[member_ids[1]]
            distance = float(
                np.hypot(
                    first["float_x"] - second["float_x"],
                    first["float_y"] - second["float_y"],
                )
            )

            reasons: list[str] = []
            if not (math.isfinite(distance)):
                reasons.append("distance-not-finite")
            if distance > float(pair["max_distance"]) + DISTANCE_LIMIT_EPS:
                reasons.append(
                    f"distance {distance:.6f} > max {pair['max_distance']}"
                )

            cell_first = tuple(first["grid_cell_xy"])
            cell_second = tuple(second["grid_cell_xy"])
            if pair.get("require_distinct_cells", True) and cell_first == cell_second:
                reasons.append(
                    f"same integer cell {list(cell_first)} on legacy duty map"
                )

            lock_hits: list[dict[str, Any]] = []
            for candidate, chain in zip(combo, (chains[pid] for pid in member_ids), strict=False):
                cell = tuple(chain["grid_cell_xy"])
                hits = legacy_conflicts(candidate, cell, legacy_records, ranges)
                for hit in hits:
                    lock_hits.append(
                        {
                            "detail_no": candidate["detail_no"],
                            "point_id": candidate["point_id"],
                            **hit,
                        }
                    )
            if lock_hits:
                reasons.append("legacy-grid-lock-collision")

            total_cost = sum(int(candidate["cost"]) for candidate in combo)
            order_key = tuple(int(candidate["detail_order"]) for candidate in combo)
            row = {
                "pair_id": pair["pair_id"],
                "selections": [
                    {
                        "point_id": candidate["point_id"],
                        "detail_no": candidate["detail_no"],
                        "detail_order": int(candidate["detail_order"]),
                        "occurrence_name": candidate["occurrence_name"],
                        "approved_x": float(candidate["x"]),
                        "approved_y": float(candidate["y"]),
                        "cost": int(candidate["cost"]),
                        "attribution": candidate["attribution"],
                        "c": int(candidate["c"]),
                        "z": int(candidate["z"]),
                        "t": int(candidate["t"]),
                        "chain": chains[candidate["point_id"]],
                    }
                    for candidate in combo
                ],
                "distance_after_reopen": distance,
                "max_distance": float(pair["max_distance"]),
                "cells": {
                    member_ids[0]: list(cell_first),
                    member_ids[1]: list(cell_second),
                },
                "distinct_cells": cell_first != cell_second,
                "legacy_lock_hits": lock_hits,
                "total_cost": total_cost,
                "detail_order_key": list(order_key),
                "feasible": not reasons,
                "reasons": reasons,
            }
            matrix.append(row)
            if row["feasible"]:
                feasible.append(row)

    feasible.sort(key=lambda row: (row["total_cost"], tuple(row["detail_order_key"])))
    return {"matrix": matrix, "feasible": feasible}


def write_candidate_table(work_order: dict[str, Any]) -> None:
    columns = [
        ("detail_no", "明细编号"),
        ("detail_order", "明细顺序"),
        ("point_id", "复核点"),
        ("occurrence_name", "原发生名"),
        ("x", "获准浮点x"),
        ("y", "获准浮点y"),
        ("cost", "费用"),
        ("attribution", "标注归属"),
        ("c", "通道c(0基)"),
        ("z", "层z(0基)"),
        ("t", "帧t(0基)"),
        ("approved_rank", "候选优先序"),
        ("preferred", "前者优先"),
        ("source_clause", "题面依据"),
    ]
    with CANDIDATE_CSV_PATH.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([header for _, header in columns])
        for candidate in work_order["candidates"]:
            writer.writerow([candidate.get(key, "") for key, _ in columns])


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def emit_delivery_zip(winner: dict[str, Any]) -> list[dict[str, Any]]:
    """Write the single delivery ZIP and reopen it with the station call."""
    selected_candidates = []
    for selection in winner["selections"]:
        candidate = {
            "detail_no": selection["detail_no"],
            "occurrence_name": selection["occurrence_name"],
            "x": selection["approved_x"],
            "y": selection["approved_y"],
            "c": selection["c"],
            "z": selection["z"],
            "t": selection["t"],
        }
        selected_candidates.append(candidate)

    rois = [build_point_roi(candidate) for candidate in selected_candidates]
    names = [candidate["occurrence_name"] for candidate in selected_candidates]
    roiwrite(ZIP_PATH, rois, name=names, mode="w")

    reopened = roiread(ZIP_PATH)
    readback = []
    for roi in reopened:
        readback.append(read_coordinate_chain(roi))
    return readback


def run_probes(work_order: dict[str, Any], evaluation: dict[str, Any]) -> list[dict[str, Any]]:
    probe_results = []
    for probe in work_order["counterfactual_probes"]:
        if probe.get("legacy_override"):
            legacy = copy.deepcopy(work_order["legacy_records"])
            override = probe["legacy_override"]
            for record in legacy:
                if record["record_id"] == override["record_id"]:
                    record["scope"] = copy.deepcopy(override["scope"])
            probe_evaluation = evaluate_combinations(work_order, legacy)
            observed_feasible = bool(probe_evaluation["feasible"])
            selected = [
                [item["detail_no"] for item in row["selections"]]
                for row in probe_evaluation["feasible"]
            ]
        else:
            observed_feasible = bool(evaluation["feasible"])
            selected = [
                [item["detail_no"] for item in row["selections"]]
                for row in evaluation["feasible"]
            ]
        probe_results.append(
            {
                "probe_id": probe["probe_id"],
                "description": probe["description"],
                "expect_feasible": bool(probe["expect_feasible"]),
                "observed_feasible": observed_feasible,
                "matches_expectation": observed_feasible == bool(probe["expect_feasible"]),
                "feasible_detail_sets": selected,
            }
        )
    return probe_results


def format_matrix_table(matrix: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| 组合(P明细+Q明细) | 重开后距离 | P浮点/格 | Q浮点/格 | 两格不同 | 旧格冲突 | 费用 | 结论 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in matrix:
        p = row["selections"][0]
        q = row["selections"][1]
        p_chain = p["chain"]
        q_chain = q["chain"]
        p_float = f"{p_chain['float_x']:.4f}/{p_chain['float_y']:.0f}"
        q_float = f"{q_chain['float_x']:.4f}/{q_chain['float_y']:.0f}"
        p_cell = "(" + ",".join(str(v) for v in row["cells"][p["point_id"]]) + ")"
        q_cell = "(" + ",".join(str(v) for v in row["cells"][q["point_id"]]) + ")"
        hits = ";".join(
            f"{hit['record_id']}@{hit['plane']}格{hit['locked_cell']}"
            for hit in row["legacy_lock_hits"]
        ) or "无"
        verdict = "可行" if row["feasible"] else "否决: " + "；".join(row["reasons"])
        lines.append(
            f"| {p['detail_no']} + {q['detail_no']} "
            f"| {row['distance_after_reopen']:.6f} "
            f"| {p_float} / 格{p_cell} "
            f"| {q_float} / 格{q_cell} "
            f"| {'是' if row['distinct_cells'] else '否'} "
            f"| {hits} "
            f"| {row['total_cost']} "
            f"| {verdict} |"
        )
    return lines


def write_report(
    work_order: dict[str, Any],
    evaluation: dict[str, Any],
    winner: dict[str, Any],
    readback: list[dict[str, Any]],
    probes: list[dict[str, Any]],
) -> None:
    lines: list[str] = []
    lines.append("# GSB1109-PERSONAL-60071 ROI ZIP 交付决策报告")
    lines.append("")
    lines.append(f"- 交付压缩包：`{ZIP_PATH.name}`（工作区根目录，全题唯一 ZIP）")
    lines.append(f"- SHA-256：`{sha256_file(ZIP_PATH)}`")
    lines.append("- 生成方式：`gsb60071_solve.py` 调用 roifile 现有 `ImagejRoi.frompoints` / `roiwrite` / `roiread`，未修改库代码")
    lines.append("")
    lines.append("## 最终选择")
    lines.append("")
    for selection in winner["selections"]:
        chain = selection["chain"]
        lines.append(
            f"- 标记 `{selection['occurrence_name']}`（复核点 {selection['point_id']}，"
            f"明细 `{selection['detail_no']}`，费用 {selection['cost']}，"
            f"归属 {selection['attribution']}，c/z/t={selection['c']}/{selection['z']}/{selection['t']}）："
            f"获批浮点 x={selection['approved_x']}、y={selection['approved_y']} → "
            f"文件实际浮点 {chain['float_x']!r}（float32 节），"
            f"真实整数节 relative={chain['integer_relative_xy']} + left/top="
            f"({chain['left']},{chain['top']}) → 网格格 `({chain['grid_cell_xy'][0]},{chain['grid_cell_xy'][1]})`，"
            f"ROI 头 c/z/t 存为 {chain['c_stored_1based']}/{chain['z_stored_1based']}/{chain['t_stored_1based']}"
        )
    lines.append(
        f"- 测距台路径（重开后默认 coordinates）两点距离 = "
        f"{winner['distance_after_reopen']:.6f}（限 ≤ {winner['max_distance']}）"
    )
    lines.append(
        f"- 旧流水路径（integer_coordinates + left/top）格位置："
        f"P={winner['cells']['P']}，Q={winner['cells']['Q']}，两个不同格"
    )
    lines.append(
        f"- 组合总费用 {winner['total_cost']}；可行组合按 (总费用, 原明细顺序) 排序后居首"
    )
    lines.append("")
    lines.append("## 候选组合穷举（距离与格均取自 roifile 重开结果）")
    lines.append("")
    lines.extend(format_matrix_table(evaluation["matrix"]))
    lines.append("")
    lines.append("## 关键裁决")
    lines.append("")
    lines.append(
        "- 首选 P=0.5、Q=0.51 距离仅约 0.010，看似最贴近，但 Java 兼容取整 "
        "floor(x+0.5) 使二者整数节都落在格 x=1（P 的 left=1、Q 的 left=1），"
        "旧值班图叠格，违反两个不同格。"
    )
    lines.append(
        "- P=0.49 的整数取整为 0（left=0），Q=0.51 取整为 1（left=1）；"
        "二者重开亚像素距离约 0.020 ≤ 0.1，且格分别为 (0,2) 与 (1,2)，是唯一同时满足测距与旧图的组合。"
    )
    lines.append(
        "- P=0.5 配 Q=1.49、P=0.49 配 Q=1.49 的距离约 0.99/1.00，均超过 0.1。"
    )
    lines.append(
        "- 费用最小规则只在可行组合间生效；硬约束后可行集唯一，故费用与明细顺序不改变结果。"
    )
    lines.append("")
    lines.append("## 平面网格与旧点约束")
    lines.append("")
    lines.append(
        "轴范围（0 基，工单补齐）：c∈[0,1]、z∈[0,0]、t∈[0,0]；新点 P/Q 同在实际平面 "
        "(c=0,z=0,t=0)，y=2。每条旧记录按其适用 scope 展开到实际 c/z/t 平面后逐面检查格占用："
    )
    lines.append("")
    lines.append("| 旧记录编号 | 原发生名 | 签住格 | 适用平面 | 与新点关系 |")
    lines.append("|---|---|---|---|---|")
    ranges = work_order["axis_ranges_0based"]
    for record in work_order["legacy_records"]:
        planes = resolve_planes(record["scope"], ranges)
        plane_text = ", ".join(f"({c},{z},{t})" for c, z, t in planes)
        relation = "不重叠（新点在 c=0）" if all(c == 1 for c, _, _ in planes) and record["record_id"] == "OLD-LOCK-CELL0-CH1" else "格不冲突"
        lines.append(
            f"| {record['record_id']} | {record['occurrence_name']} | "
            f"({record['locked_cell'][0]},{record['locked_cell'][1]}) | {plane_text} | {relation} |"
        )
    lines.append("")
    lines.append(
        "`OLD-DUP-NAME-VALUE-A` 与 `OLD-DUP-NAME-VALUE-B` 同名且同值同格，"
        "但记录编号与适用通道不同，按两条真实记录保留，未按名称或坐标合并。"
    )
    lines.append("")
    lines.append("## 题面反事实探针（内存计算，不写压缩包）")
    lines.append("")
    for probe in probes:
        mark = "符合预期" if probe["matches_expectation"] else "不符合预期"
        lines.append(
            f"- `{probe['probe_id']}`：期望可行={probe['expect_feasible']}，"
            f"实测可行={probe['observed_feasible']}（{mark}）；"
            f"可行明细集={probe['feasible_detail_sets'] or '空（无共同交法）'}。{probe['description']}"
        )
    lines.append("")
    lines.append("## 双站验收读法")
    lines.append("")
    lines.append("```python")
    lines.append("from roifile import roiread")
    lines.append("rois = roiread('GSB1109-PERSONAL-60071_ROI.zip')")
    lines.append("for roi in rois:  # 测距台：默认 coordinates 即文件内 float32 亚像素节")
    lines.append("    float_xy = roi.coordinates()[0]")
    lines.append("    cell = roi.integer_coordinates[0] + [roi.left, roi.top]  # 旧流水复原格")
    lines.append("```")
    lines.append("")
    lines.append(
        "独立复核：`.venv/bin/python gsb60071_verify.py`；"
        "重新生成：`.venv/bin/python gsb60071_solve.py`。"
    )
    REPORT_MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    work_order = load_work_order()
    evaluation = evaluate_combinations(work_order)
    if not evaluation["feasible"]:
        AUDIT_JSON_PATH.write_text(
            json.dumps(
                {"question_id": work_order["question_id"], "selected": None,
                 "matrix": evaluation["matrix"]},
                ensure_ascii=False, indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        print("NO FEASIBLE COMBINATION")
        return 2

    winner = evaluation["feasible"][0]
    write_candidate_table(work_order)
    readback = emit_delivery_zip(winner)
    probes = run_probes(work_order, evaluation)

    audit = {
        "question_id": work_order["question_id"],
        "archive": ZIP_PATH.name,
        "archive_sha256": sha256_file(ZIP_PATH),
        "selected_detail_nos": [item["detail_no"] for item in winner["selections"]],
        "winner": winner,
        "zip_readback": readback,
        "matrix": evaluation["matrix"],
        "probes": probes,
    }
    AUDIT_JSON_PATH.write_text(
        json.dumps(audit, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    write_report(work_order, evaluation, winner, readback, probes)

    print(f"selected: {audit['selected_detail_nos']}")
    print(f"zip: {ZIP_PATH} sha256={audit['archive_sha256']}")
    for chain in readback:
        print(
            f"  marker={chain['name']} float=({chain['float_x']!r},{chain['float_y']!r}) "
            f"cell={chain['grid_cell_xy']} c/z/t={chain['c_stored_1based']}/{chain['z_stored_1based']}/{chain['t_stored_1based']}"
        )
    print(f"distance_after_reopen={winner['distance_after_reopen']:.9f}")
    for probe in probes:
        print(
            f"probe {probe['probe_id']}: expect={probe['expect_feasible']} "
            f"observed={probe['observed_feasible']} match={probe['matches_expectation']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
