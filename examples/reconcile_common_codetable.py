#!/usr/bin/env python3
"""GSB1109-PERSONAL-60062 共同码表复算与双口径核验脚本。

任务背景（与题面场景一一对应）
------------------------------
地类图有一版只剩原码；迁码签表允许少数原码映到两个候选类别。各队用
rasterstats 的原入区口径（像元中心落在区内，``all_touched=False``）读取
各区的原码直方图，取数后给出已经签住的部分分类计数。需要一张**共同码表**：
同一原码在整张表里只有一个分类，甲/乙/丙各区、多片图、重叠区都复用同一张
表，并能同时复算所有已签的区。

本脚本用一个 6x6 小栅格和三个重叠区复现题面：

* 原码 ``7`` 是待核像元（位于甲、乙共有像元），可映 ``草`` 或 ``水``。
* 甲另外有一个已知草（原码 1）和一个已知水（原码 2），初版签数
  草 2、水 1。
* 乙另外只有一个已知水（原码 2），初版签数 草 0、水 2。
* 单看每区都能解释（甲要求 7->草，乙要求 7->水），但不存在一张共同表
  （阶段一：infeasible，并给出跨区矛盾诊断）。
* 把乙的签数改成 草 1、水 1 后重算，唯一可行共同表只有 ``7 -> 草``
  （阶段二：unique）。
* 再加入带两类候选的原码 ``8``（候选 ``林``/``田``），它在甲内有 3 个
  像元：旧资料（只有甲、乙签数）下两张真可行码表并存，甲的多数类在
  ``林`` 与 ``田`` 之间变化；查询甲/林、甲/田 的最小最大计数时，两端各带
  完整可行见证表，回执绝不拼合不同码表的极值（阶段三 a：ambiguous）。
* 补齐另一重叠区丙的审签（丙内原码 8 共 3 个，签 林 3、田 0）后，
  共同表唯一确定为 ``7 -> 草, 8 -> 林``（阶段三 b：unique）。

核验口径
--------
脚本先用 rasterstats 的 ``zonal_stats(categorical=True)`` 对同一个小栅格
分别以中心点口径（默认）和 ``all_touched=True`` 各开一次栅格读取原码直方图
（栅格文件每次核验各打开一次），比对计数与重叠口径；边界见证原码 9 只在
all_touched 口径进入甲/乙，用来证明两口径的差异被如实记录。之后所有阶段
复用同一份中心点口径原码直方图证据，不重复读栅格。

正常的 ``categorical`` + ``category_map`` 用法仍由 rasterstats 原有路径
出表，本脚本不改该路径。

运行
----
::

    .venv/bin/python examples/reconcile_common_codetable.py \
        [--workdir gsb1109_codetable_work]

输出终端报告，并在工作目录写入小栅格、区 GeoJSON、四份 JSON 回执
（``receipt_stage1_infeasible.json`` 等）以及最终唯一共同码表
（``common_code_table.json`` / ``common_code_table.csv``）。任一自检失败以
非零码退出。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import rasterio
from affine import Affine
from shapely.geometry import box

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rasterstats.codetable import (  # noqa: E402
    collect_code_histograms,
    reconcile_code_tables,
    validate_receipt,
    write_receipt,
)
from rasterstats.utils import rasterize_geom  # noqa: E402

GRID_SIZE = 6
NODATA_CODE = 255
# 栅格变换：像元边长 1，左上角 (0, 6)，行号向下 y 减小。
TRANSFORM = Affine(1, 0, 0, 0, -1, 6)

# (列 c, 行 r) -> 原码。未列出的像元一律写 NoData(255)，按原口径剔除。
CELL_CODES: dict[tuple[int, int], int] = {
    (2, 2): 7,   # 甲∩乙 共有待核像元，中心 (2.5, 3.5)
    (0, 0): 1,   # 甲的已知草
    (0, 2): 2,   # 甲的已知水
    (4, 4): 2,   # 乙的已知水
    (1, 0): 8,   # 原码 8 候选块（甲/丙重叠），共 3 个
    (2, 0): 8,
    (1, 1): 8,
    (0, 3): 9,   # 边界见证：仅 all_touched 口径被甲纳入
    (5, 4): 9,   # 边界见证：仅 all_touched 口径被乙纳入
}

# 区矩形相对整数格网外扩 0.25：中心点口径的像元集合不变，
# all_touched 口径会多烧到一圈边界像元（用于核验口径差异）。
EDGE_OFFSET = 0.25
ZONE_SPECS = [
    ("甲", box(0, 3 - EDGE_OFFSET, 3 + EDGE_OFFSET, 6)),
    ("乙", box(2 - EDGE_OFFSET, 1 - EDGE_OFFSET, 5 + EDGE_OFFSET, 4 + EDGE_OFFSET)),
    ("丙", box(1 - EDGE_OFFSET, 4 - EDGE_OFFSET, 3 + EDGE_OFFSET, 6)),
]

# 中心点口径下，rasterstats 原入区应读到的原码直方图（验收基准）。
EXPECTED_CENTER = {
    "甲": {1: 1, 2: 1, 7: 1, 8: 3},
    "乙": {2: 1, 7: 1},
    "丙": {8: 3},
}
# all_touched 口径下的实测基准（本环境 rasterio/GDAL 行为）。
EXPECTED_TOUCHED = {
    "甲": {1: 1, 2: 1, 7: 1, 8: 3, 9: 1},
    "乙": {2: 1, 7: 1, 8: 1, 9: 1},
    "丙": {1: 1, 2: 1, 7: 1, 8: 3},
}

FIXED_TABLE = {1: ["草"], 2: ["水"]}
PENDING_7 = {**FIXED_TABLE, 7: ["草", "水"]}
PENDING_7_8 = {**FIXED_TABLE, 7: ["草", "水"], 8: ["林", "田"]}

SIGNED_STAGE1 = {
    "甲": {"草": 2, "水": 1},
    "乙": {"草": 0, "水": 2},
}
SIGNED_STAGE2 = {
    "甲": {"草": 2, "水": 1},
    "乙": {"草": 1, "水": 1},
}
SIGNED_STAGE3B = {
    **SIGNED_STAGE2,
    "丙": {"林": 3, "田": 0},
}


def build_code_array() -> np.ndarray:
    """Build the small original-code raster array (NoData fills the rest)."""
    codes = np.full((GRID_SIZE, GRID_SIZE), NODATA_CODE, dtype="uint8")
    for (col, row), code in CELL_CODES.items():
        codes[row, col] = code
    return codes


def build_fixture(workdir: Path) -> tuple[Path, Path]:
    """Write the small GeoTIFF and the three overlapping zone GeoJSON files."""
    workdir.mkdir(parents=True, exist_ok=True)
    tif_path = workdir / "land_original_codes.tif"
    zones_path = workdir / "zones.geojson"

    codes = build_code_array()
    with rasterio.open(
        tif_path,
        "w",
        driver="GTiff",
        width=GRID_SIZE,
        height=GRID_SIZE,
        count=1,
        dtype="uint8",
        crs="EPSG:32649",
        transform=TRANSFORM,
        nodata=NODATA_CODE,
    ) as dataset:
        dataset.write(codes, 1)

    features = [
        {
            "type": "Feature",
            "properties": {"zone_id": name, "name": name},
            "geometry": geometry.__geo_interface__,
        }
        for name, geometry in ZONE_SPECS
    ]
    zones_path.write_text(
        json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return tif_path, zones_path


def histogram_map(histograms) -> dict[str, dict[int, int]]:
    return {hist.zone_id: dict(hist.counts) for hist in histograms}


def overlap_audit(codes: np.ndarray, all_touched: bool) -> dict[str, object]:
    """Use rasterstats' own rasterizer on the full grid to audit shared cells."""
    like = SimpleNamespace(shape=codes.shape, affine=TRANSFORM)
    masks = {
        name: rasterize_geom(geometry, like=like, all_touched=all_touched)
        for name, geometry in ZONE_SPECS
    }

    def cells(mask) -> set[tuple[int, int]]:
        return {
            (col, row)
            for row in range(GRID_SIZE)
            for col in range(GRID_SIZE)
            if bool(mask[row, col])
        }

    cell_sets = {name: cells(mask) for name, mask in masks.items()}

    def code_histogram(cell_set: set[tuple[int, int]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for col, row in sorted(cell_set):
            code = int(codes[row, col])
            if code == NODATA_CODE:
                continue
            counts[str(code)] = counts.get(str(code), 0) + 1
        return counts

    pairs = {}
    names = [name for name, _ in ZONE_SPECS]
    for i, left in enumerate(names):
        for right in names[i + 1 :]:
            shared = cell_sets[left] & cell_sets[right]
            pairs[f"{left}∩{right}"] = {
                "shared_cells": sorted(shared),
                "valid_code_histogram": code_histogram(shared),
            }
    return {"all_touched": all_touched, "pairs": pairs}


def verify_calibers(tif_path: Path, zones_path: Path, codes: np.ndarray) -> tuple[list, list, list[dict]]:
    """Re-read the small raster once per caliber via rasterstats and verify."""
    print("=" * 72)
    print("口径核验：rasterstats 原入区（中心点） vs all_touched")
    print("=" * 72)

    center = collect_code_histograms(zones_path, tif_path, all_touched=False)
    touched = collect_code_histograms(zones_path, tif_path, all_touched=True)
    center_map = histogram_map(center)
    touched_map = histogram_map(touched)

    print("\n[中心点口径 all_touched=False] 各区原码直方图（证据，后续阶段复用）：")
    for zone_id, counts in center_map.items():
        print(f"  区 {zone_id}: {json.dumps(counts, ensure_ascii=False, sort_keys=True)}")
    print("\n[all_touched=True] 各区原码直方图：")
    for zone_id, counts in touched_map.items():
        print(f"  区 {zone_id}: {json.dumps(counts, ensure_ascii=False, sort_keys=True)}")

    assert center_map == EXPECTED_CENTER, f"中心点计数不符: {center_map}"
    assert touched_map == EXPECTED_TOUCHED, f"all_touched 计数不符: {touched_map}"
    print("\n计数断言通过：中心点基准与题面数字一致；all_touched 边界差异符合预期。")

    audits = []
    for all_touched in (False, True):
        audit = overlap_audit(codes, all_touched)
        audits.append(audit)
        print(f"\n[重叠口径审计 all_touched={all_touched}]")
        for pair, detail in audit["pairs"].items():
            print(
                f"  {pair}: 共有像元 {detail['shared_cells']} "
                f"有效原码计数 {detail['valid_code_histogram']}"
            )

    center_ab = audits[0]["pairs"]["甲∩乙"]["valid_code_histogram"]
    touched_ab = audits[1]["pairs"]["甲∩乙"]["valid_code_histogram"]
    assert center_ab == {"7": 1}, f"中心点甲∩乙应只有共有原码7，实际 {center_ab}"
    assert touched_ab == {"7": 1, "8": 1}, f"touched 甲∩乙重叠口径异常: {touched_ab}"
    print("重叠断言通过：中心点口径下甲∩乙唯一共有像元即原码 7；")
    print("all_touched 额外把边界/外扩圈像元计入重叠，口径差异已留证。")
    return center, touched, audits


def print_table_line(table) -> None:
    print("    码表:", json.dumps(table.to_json_dict(), ensure_ascii=False, sort_keys=True))


def run_stage(
    label: str,
    heading: str,
    evidence: list,
    candidate: dict,
    signed: dict,
    workdir: Path,
    receipt_name: str,
    queries: list[tuple[str, str]] | None = None,
    majority_zones: list[str] | None = None,
) -> object:
    print("\n" + "#" * 72)
    print(f"阶段 {label}：{heading}")
    print("#" * 72)
    print("已签分类计数:", json.dumps(signed, ensure_ascii=False, sort_keys=True))
    print("迁码签表候选:", json.dumps(
        {str(k): list(v) for k, v in candidate.items()}, ensure_ascii=False, sort_keys=True
    ))

    reconciliation = reconcile_code_tables(
        evidence,
        candidate,
        signed,
        caliber={"intake": "rasterstats.zonal_stats(categorical=True)", "all_touched": False, "stage": label},
    )
    print(f"\n求解状态: {reconciliation.status}（可行共同码表 {len(reconciliation.tables)} 张）")

    if reconciliation.status == "infeasible":
        for conflict in reconciliation.conflicts:
            print("  -", json.dumps(conflict, ensure_ascii=False))
        receipt = reconciliation.to_receipt(title=f"GSB1109 阶段{label}回执（无共同表）")
    else:
        for index, table in enumerate(reconciliation.tables, start=1):
            print(f"  可行码表 {index}:")
            print_table_line(table)
        if reconciliation.unresolved_codes():
            print("  仍悬而未决的原码:", json.dumps(
                {str(k): [str(v) for v in vals] for k, vals in reconciliation.unresolved_codes().items()},
                ensure_ascii=False,
            ))
        for zone_id, category in queries or []:
            extremes = reconciliation.extremes(zone_id, category)
            print(f"\n  查询 区{zone_id} / 类别「{category}」: 最小 {extremes.minimum}，最大 {extremes.maximum}")
            print("    达到最小值的完整可行码表:")
            for table in extremes.min_tables:
                print_table_line(table)
            print("    达到最大值的完整可行码表:")
            for table in extremes.max_tables:
                print_table_line(table)
        for zone_id in majority_zones or []:
            options = reconciliation.majority_options(zone_id)
            print(f"\n  区{zone_id} 在各可行码表下的多数类:")
            for category, tables in options.items():
                print(f"    多数类「{category}」（{len(tables)} 张表）:")
                for table in tables:
                    print_table_line(table)
        receipt = reconciliation.to_receipt(
            extreme_queries=queries or [],
            majority_zones=majority_zones or [],
            title=f"GSB1109 阶段{label}回执",
        )

    errors = validate_receipt(receipt)
    assert receipt["self_check"]["valid"] and not errors, f"回执自检失败: {errors}"
    receipt_path = write_receipt(receipt, workdir / receipt_name)
    print(f"\n回执已写出并通过一致性自检: {receipt_path}")
    return reconciliation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="GSB1109 共同码表复算与中心点/all_touched 双口径核验"
    )
    parser.add_argument(
        "--workdir",
        default="gsb1109_codetable_work",
        help="夹具栅格、区 GeoJSON 与回执 JSON 的输出目录（默认 ./gsb1109_codetable_work）",
    )
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    tif_path, zones_path = build_fixture(workdir)
    codes = build_code_array()
    print(f"小栅格: {tif_path}")
    print(f"区矢量: {zones_path}")

    center_evidence, touched_evidence, audits = verify_calibers(tif_path, zones_path, codes)

    # 把从各区读过的原码计数固化为证据文件；后续阶段只复用中心点这份。
    (workdir / "code_histograms_center.json").write_text(
        json.dumps(histogram_map(center_evidence), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (workdir / "code_histograms_all_touched.json").write_text(
        json.dumps(histogram_map(touched_evidence), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (workdir / "overlap_audit.json").write_text(
        json.dumps(audits, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"原码直方图证据与重叠审计已写入: {workdir}")

    # 证据只取中心点口径一份；四个阶段全部复用同一批原码直方图。
    run_stage(
        "一",
        "甲签草2水1、乙签草0水2：两区各自可解释，但无共同码表",
        center_evidence,
        PENDING_7,
        SIGNED_STAGE1,
        workdir,
        "receipt_stage1_infeasible.json",
    )

    stage2 = run_stage(
        "二",
        "乙改签草1水1：重算后只有原码 7 归草的唯一结果",
        center_evidence,
        PENDING_7,
        SIGNED_STAGE2,
        workdir,
        "receipt_stage2_unique_7_grass.json",
        queries=[("甲", "草"), ("乙", "草"), ("乙", "水")],
    )
    assert stage2.status == "unique"
    assert stage2.unique_table["7"] == "草"

    stage3a = run_stage(
        "三a",
        "加入双候选原码 8（林/田）：旧资料下甲的多数类可变化，归类悬而未决",
        center_evidence,
        PENDING_7_8,
        SIGNED_STAGE2,
        workdir,
        "receipt_stage3a_ambiguous_code8.json",
        queries=[("甲", "林"), ("甲", "田"), ("甲", "草"), ("乙", "草"), ("乙", "水")],
        majority_zones=["甲"],
    )
    assert stage3a.status == "ambiguous"
    assert len(stage3a.tables) == 2
    extremes_forest = stage3a.extremes("甲", "林")
    extremes_field = stage3a.extremes("甲", "田")
    assert (extremes_forest.minimum, extremes_forest.maximum) == (0, 3)
    assert (extremes_field.minimum, extremes_field.maximum) == (0, 3)
    # 两端见证必须是两张不同的完整可行码表，且各自在所有区复算合法。
    assert extremes_forest.max_tables[0]["8"] == "林"
    assert extremes_field.max_tables[0]["8"] == "田"
    assert set(stage3a.majority_options("甲")) == {"林", "田"}

    stage3b = run_stage(
        "三b",
        "补齐重叠区丙的审签（林3田0）：原码 8 确定归林，共同表唯一",
        center_evidence,
        PENDING_7_8,
        SIGNED_STAGE3B,
        workdir,
        "receipt_stage3b_resolved.json",
        queries=[("丙", "林"), ("丙", "田"), ("甲", "林")],
    )
    assert stage3b.status == "unique"
    assert stage3b.unique_table["7"] == "草"
    assert stage3b.unique_table["8"] == "林"

    # 交付物：一张可直接下发的共同码表（JSON + CSV），全部分区复用。
    common_table = stage3b.unique_table
    table_json = workdir / "common_code_table.json"
    table_csv = workdir / "common_code_table.csv"
    table_json.write_text(
        json.dumps(common_table.to_json_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    with table_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["original_code", "category"])
        for code in sorted(common_table.keys(), key=lambda value: str(value)):
            writer.writerow([code, common_table[code]])
    print(f"\n共同码表已写出: {table_json}")
    print(f"共同码表(CSV): {table_csv}")
    print("  " + json.dumps(common_table.to_json_dict(), ensure_ascii=False, sort_keys=True))

    print("\n" + "=" * 72)
    print("全部场景断言通过：")
    print("  阶段一 无共同表（甲逼 7->草，乙逼 7->水，矛盾已诊断）")
    print("  阶段二 乙改签后唯一共同表 7->草")
    print("  阶段三a 原码8 悬置：两张真可行码表并存，甲多数类 林/田 可变；")
    print("         极值回执均带完整见证表，未拼合不同码表的端点")
    print("  阶段三b 丙审签补齐后唯一共同表 7->草, 8->林")
    print(f"回执目录: {workdir.resolve()}")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
