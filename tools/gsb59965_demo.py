#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GSB1109-PERSONAL-59965 本机改件 —— 端到端场景生成与复核脚本。

按工单规格准备 Multipolygon 样包（精度 0），用 geobuf.patch 完成：

  1. 上一版 Geobuf 原样落盘，保留全部属性编码类型与重复 ID；
  2. 复核批件 PB-01：第一个外环起点两点各向东移 1 个整数格；
  3. 普通 Decoder 重开，逐点核对题目给定序列，并核对内环 / 第二个 polygon /
     同 ID 要素坐标不动；
  4. 接缝闭合别名（外环重开序号 4）登记同样改动 -> 合并为一次移动，
     首点不移动两次；
  5. 别名改签另一目标、跨批件同点互斥目标 -> 冲突回条点名两个原位置；
  6. 已核准插入顶点后的新卷 + 晚到的旧版本工单 -> 按稳定点身份定位，
     不撞新插入而恰好占用显示序号的点；
  7. 已撤销点收到更正 -> 报 point_revoked 冲突，保前一版卷；
  8. 产出重开可读包、JSON 回条、人工回条、verify 报告与全部工单/清单。

运行： .venv/bin/python tools/gsb59965_demo.py
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from geobuf import Encoder, Decoder  # noqa: E402
from geobuf.patch import (  # noqa: E402
    PatchConflictError,
    PatchSession,
    apply_orders,
    inspect_package,
    verify_receipt,
)

OUT = os.path.join(ROOT, "deliverables", "gsb1109-59965")
ORDERS_DIR = os.path.join(OUT, "orders")
MANIFEST_DIR = os.path.join(OUT, "manifests")
VOLUME_DIR = os.path.join(OUT, "volumes")
REPORT_DIR = os.path.join(OUT, "reports")

TASK = "GSB1109-PERSONAL-59965"
SITE_ID = "SITE-59965"


def ensure_dirs():
    for path in (OUT, ORDERS_DIR, MANIFEST_DIR, VOLUME_DIR, REPORT_DIR):
        os.makedirs(path, exist_ok=True)


def dump_json(path, obj):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    return path


def write_order(name, batch):
    return dump_json(os.path.join(ORDERS_DIR, name), batch)


def build_site():
    """题目指定的 Multipolygon + 同 ID 备查要素；属性覆盖多种编码类型。"""
    return {
        "type": "FeatureCollection",
        "name": "GSB1109-59965-巡测样卷",
        "features": [
            {
                "type": "Feature",
                "id": SITE_ID,
                "properties": {
                    "点位名称": "一号外环巡测段",
                    "环节编号": 59965,
                    "偏移系数": 1.25,
                    "已复核": True,
                    "备注": ["整数格", "精度0", "闭合环"],
                    "复核时间": "2026-12-04",
                },
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [
                        [
                            # 第一个外环：(0,0),(8,0),(8,8),(0,8)，首点闭合
                            [[0, 0], [8, 0], [8, 8], [0, 8], [0, 0]],
                            # 内环从 (2,2) 起
                            [[2, 2], [6, 2], [6, 6], [2, 6], [2, 2]],
                        ],
                        # 第二个 polygon，全程不动
                        [[[10, 10], [12, 10], [12, 12], [10, 12], [10, 10]]],
                    ],
                },
            },
            {
                # 另一条同 ID 要素：坐标必须保持不动，回条需能核重复 ID
                "type": "Feature",
                "id": SITE_ID,
                "properties": {"点位名称": "同ID备查点", "用途": "重复ID核对"},
                "geometry": {"type": "Point", "coordinates": [3, 3]},
            },
        ],
    }


# --- 工单批件 ----------------------------------------------------------------

PB01_REVIEW = {
    "batch_id": "PB-20261204-01",
    "批件说明": "巡测复核纸：一号外环开始两点各向东移 1 个整数格（精度 0）",
    "orders": [
        {"order_id": "WO-01", "note": "外环首点(0,0)东移1",
         "feature": 1, "path": [0], "ring": 0, "vertex": 0, "delta": [1, 0]},
        {"order_id": "WO-02", "note": "外环第二点(8,0)东移1",
         "feature": 1, "path": [0], "ring": 0, "vertex": 1, "delta": [1, 0]},
    ],
}

PB02_ALIAS_SAME = {
    "batch_id": "PB-20261204-02",
    "批件说明": "对实际闭合的接缝末点（重开序号4，原点别名）登记同样的东移1",
    "orders": [
        {"order_id": "WO-03", "note": "接缝闭合别名与原点同一实际点，同改动不得二次移动",
         "feature": 1, "path": [0], "ring": 0, "vertex": 4, "delta": [1, 0]},
    ],
}

PB03_ALIAS_CONFLICT = {
    "batch_id": "PB-20261204-03",
    "批件说明": "别名改签另一目标：接缝位置要求落到 (3,0)，与原点签的 +1 互斥",
    "orders": [
        {"order_id": "WO-04", "note": "接缝别名改目标为量化坐标(3,0)",
         "feature": 1, "path": [0], "ring": 0, "vertex": 4, "target": [3, 0]},
    ],
}

PB04_TEAM_A = {
    "batch_id": "PB-20261204-04A",
    "批件说明": "甲批件：原点东移1",
    "orders": [
        {"order_id": "WO-A1", "feature": 1, "path": [0], "ring": 0,
         "vertex": 0, "delta": [1, 0]},
    ],
}

PB05_TEAM_B = {
    "batch_id": "PB-20261204-04B",
    "批件说明": "乙批件：同一实际点经接缝别名签东移2（互不相容）",
    "orders": [
        {"order_id": "WO-B1", "feature": 1, "path": [0], "ring": 0,
         "vertex": 4, "delta": [2, 0]},
    ],
}

PB06_LATE_OLD_VERSION = {
    "batch_id": "PB-20261204-05",
    "version": "archive-v1",
    "批件说明": "晚到的旧归档版本工单：v1 显示序号1 指原(8,0)，要求东移1",
    "orders": [
        {"order_id": "WO-LATE", "feature": 1, "path": [0], "ring": 0,
         "vertex": 1, "delta": [1, 0]},
    ],
}

PB07_REVOKED_CORRECTION = {
    "batch_id": "PB-20261204-06",
    "version": "archive-v1",
    "批件说明": "旧版本对已核准撤销的原(0,8)点（v1序号3）又报更正",
    "orders": [
        {"order_id": "WO-REV", "feature": 1, "path": [0], "ring": 0,
         "vertex": 3, "delta": [0, 1]},
    ],
}


def decode_outer(pbf):
    doc = Decoder().decode(pbf)
    return doc["features"][0]["geometry"]["coordinates"][0][0], doc


def assert_eq(actual, expected, label):
    if actual != expected:
        raise AssertionError("%s\n  actual=%r\n  expected=%r" % (label, actual, expected))
    print("  ✓ %s" % label)


def main():
    ensure_dirs()
    site = build_site()
    site_json = os.path.join(OUT, "site_59965.geojson")
    dump_json(site_json, site)

    # ---- 0. 上一版 Geobuf：原精度 0，普通现有编码器生成 --------------------
    prev_pbf = Encoder().encode(site, precision=0)
    prev_path = os.path.join(OUT, "site_59965_prev.pbf")
    with open(prev_path, "wb") as fh:
        fh.write(prev_pbf)
    prev_info = inspect_package(prev_pbf)
    dump_json(os.path.join(OUT, "inventory_original.json"), prev_info)

    print("[0] 上一版包: %s (%d bytes, precision=%s)"
          % (os.path.relpath(prev_path, ROOT), len(prev_pbf), prev_info["precision"]))
    for ring in prev_info["rings"]:
        print("    ring f#%s id=%s path=%s r%d stored=%d reopened=%d raw=%s"
              % (ring["feature_occurrence"], ring["feature_id"],
                 ring["geometry_path"], ring["ring"], ring["stored_length"],
                 ring["reopened_length"], ring["raw_deltas"]))
    print("    duplicate_ids:", prev_info["duplicate_ids"])

    write_order("PB-20261204-01_review.json", PB01_REVIEW)
    write_order("PB-20261204-02_alias_same.json", PB02_ALIAS_SAME)
    write_order("PB-20261204-03_alias_conflict.json", PB03_ALIAS_CONFLICT)
    write_order("PB-20261204-04A_team_a.json", PB04_TEAM_A)
    write_order("PB-20261204-04B_team_b.json", PB05_TEAM_B)
    write_order("PB-20261204-05_late_old_version.json", PB06_LATE_OLD_VERSION)
    write_order("PB-20261204-06_revoked_correction.json", PB07_REVOKED_CORRECTION)

    checks = []

    # ---- 1. 主批件：两点东移 1，交付重开可读包 + 回条 ----------------------
    print("[1] 应用 PB-20261204-01（外环起点两点各东移1）")
    main_result = apply_orders(
        prev_pbf, batches=[PB01_REVIEW],
        input_name="site_59965_prev.pbf",
        output_name="site_59965_patched.pbf")
    patched_path = os.path.join(OUT, "site_59965_patched.pbf")
    with open(patched_path, "wb") as fh:
        fh.write(main_result.pbf)
    receipt_path = os.path.join(OUT, "patch_receipt.json")
    dump_json(receipt_path, main_result.receipt)

    outer, patched_doc = decode_outer(main_result.pbf)
    assert_eq(outer,
              [[1.0, 0.0], [9.0, 0.0], [8.0, 8.0], [0.0, 8.0], [1.0, 0.0]],
              "patched outer ring reopen sequence")
    coords = patched_doc["features"][0]["geometry"]["coordinates"]
    assert_eq(coords[0][1],
              [[2.0, 2.0], [6.0, 2.0], [6.0, 6.0], [2.0, 6.0], [2.0, 2.0]],
              "inner ring unchanged")
    assert_eq(coords[1][0],
              [[10.0, 10.0], [12.0, 10.0], [12.0, 12.0], [10.0, 12.0], [10.0, 10.0]],
              "second polygon unchanged")
    dup_feature = patched_doc["features"][1]
    assert_eq([dup_feature["id"], dup_feature["geometry"]["coordinates"]],
              [SITE_ID, [3.0, 3.0]], "same-ID feature stored coords unchanged")
    assert_eq(dup_feature["properties"], site["features"][1]["properties"],
              "same-ID feature properties preserved")
    assert_eq(patched_doc["features"][0]["properties"],
              site["features"][0]["properties"], "feature properties/types preserved")
    assert_eq(inspect_package(main_result.pbf)["precision"], 0, "precision stays 0")
    assert_eq(inspect_package(main_result.pbf)["duplicate_ids"],
              [{"id": SITE_ID, "occurrences": [1, 2]}], "duplicate ID still listed")

    verify_report = verify_receipt(main_result.pbf, main_result.receipt)
    dump_json(os.path.join(OUT, "verify_report.json"), verify_report)
    assert_eq(verify_report["ok"], True, "receipt verification all checks pass (%d checks)"
             % verify_report["summary"]["total"])
    checks.append(("main_patch", True))

    # 原始数列核对：另一处未动的跨环位置（内环起点 (2,2) 与第二个 polygon）
    inner_before = next(r for r in prev_info["rings"]
                        if r["geometry_path"] == [0] and r["ring"] == 1)
    poly2_before = next(r for r in prev_info["rings"]
                        if r["geometry_path"] == [1] and r["ring"] == 0)
    patched_info = inspect_package(main_result.pbf)
    inner_after = next(r for r in patched_info["rings"]
                       if r["geometry_path"] == [0] and r["ring"] == 1)
    poly2_after = next(r for r in patched_info["rings"]
                       if r["geometry_path"] == [1] and r["ring"] == 0)
    assert_eq(inner_after["raw_deltas"], inner_before["raw_deltas"],
               "untouched inner ring raw delta sequence %s" % inner_before["raw_deltas"])
    assert_eq(poly2_after["raw_deltas"], poly2_before["raw_deltas"],
               "untouched second-polygon raw delta sequence %s" % poly2_before["raw_deltas"])
    print("    内环原始数列:", inner_before["raw_deltas"])
    print("    第二polygon原始数列:", poly2_before["raw_deltas"])

    # ---- 2. 接缝别名登记同样改动：不得移动首点两次 --------------------------
    print("[2] PB-01 + PB-02 合并：接缝闭合别名同改动对准同一实际点")
    alias_result = apply_orders(
        prev_pbf, batches=[PB01_REVIEW, PB02_ALIAS_SAME],
        input_name="site_59965_prev.pbf",
        output_name="site_59965_patched_alias_merged.pbf")
    alias_path = os.path.join(VOLUME_DIR, "site_59965_patched_alias_merged.pbf")
    with open(alias_path, "wb") as fh:
        fh.write(alias_result.pbf)
    dump_json(os.path.join(REPORT_DIR, "alias_alignment_receipt.json"), alias_result.receipt)
    outer_alias, _ = decode_outer(alias_result.pbf)
    assert_eq(outer_alias, outer, "alias-merged reopen equals main patch")
    assert_eq(alias_result.pbf, main_result.pbf,
              "alias duplicate signature produces byte-identical package")
    outer_raw_after = alias_result.receipt["inventory_after"][0]["raw_deltas"]
    assert_eq([outer_raw_after[0], outer_raw_after[4]], [1, -1],
              "origin delta edited once (d0x=1, boundary d2x=-1); no double move")
    assert len(alias_result.receipt["alias_alignments"]) == 1, \
        "one alias alignment recorded (origin + seam)"
    align = alias_result.receipt["alias_alignments"][0]
    assert len(align["signatures"]) == 2, \
        "origin signed at ordinal 0 and seam alias at ordinal 4 merge"
    assert {s["signed_role"] for s in align["signatures"]} == {
        "origin", "seam_closure"}, "origin and seam roles align to one actual point"
    merged_origin = next(ch for ch in alias_result.receipt["applied_changes"]
                         if ch["point_uid"].endswith("#pt0"))
    assert merged_origin["merged_once"] is True and len(merged_origin["merged_signatures"]) == 2
    assert len(alias_result.receipt["applied_changes"]) == 2, \
        "two actual points edited (origin once despite two signatures, second vertex once)"
    checks.append(("alias_dedup", True))

    # ---- 3. 别名改签另一目标 -> 冲突，点名两个原位置 ------------------------
    print("[3] 别名改签另一目标 -> PatchConflictError")
    alias_conflict_report = None
    try:
        apply_orders(prev_pbf, batches=[PB01_REVIEW, PB03_ALIAS_CONFLICT], strict=True)
        raise AssertionError("expected alias double-sign conflict")
    except PatchConflictError as exc:
        alias_conflict_report = {"conflicts": exc.conflicts}
        dump_json(os.path.join(REPORT_DIR, "conflict_alias_double_sign.json"),
                  alias_conflict_report)
        conflict = exc.conflicts[0]
        assert conflict["code"] == "incompatible_targets"
        assert conflict["alias_origin_seam_pair"] is True
        positions = [s for s in conflict["signatures"]]
        roles = sorted(s["signed_role"] for s in positions)
        assert roles == ["origin", "seam_closure"], roles
        assert any(s["vertex"] == 0 and s["delta"] == [1, 0] for s in positions)
        assert any(s["vertex"] == 4 and s["target"] == [3, 0] for s in positions)
        print("  ✓ 冲突已回条:", conflict["message"])
    checks.append(("alias_conflict", True))

    # 非严格模式同样落冲突回条且不产包
    ns = apply_orders(prev_pbf, batches=[PB01_REVIEW, PB03_ALIAS_CONFLICT],
                      strict=False)
    assert ns.pbf is None and ns.receipt["conflicts"]
    dump_json(os.path.join(REPORT_DIR, "alias_conflict_receipt.json"), ns.receipt)

    # ---- 4. 多个批件同一实际点互斥目标 -> 跨批件冲突 -----------------------
    print("[4] 甲/乙两个批件同点互斥 -> 冲突报告")
    try:
        apply_orders(prev_pbf, batches=[PB04_TEAM_A, PB05_TEAM_B], strict=True)
        raise AssertionError("expected multi-batch conflict")
    except PatchConflictError as exc:
        dump_json(os.path.join(REPORT_DIR, "conflict_multi_batch.json"),
                  {"conflicts": exc.conflicts})
        conflict = exc.conflicts[0]
        batch_ids = sorted(s["batch_id"] for s in conflict["signatures"])
        assert batch_ids == ["PB-20261204-04A", "PB-20261204-04B"], batch_ids
        assert conflict["proposed_deltas"] == [[1, 0], [2, 0]]
        print("  ✓ 跨批件冲突:", conflict["message"])
    checks.append(("multi_batch_conflict", True))

    # ---- 5. 已核准插入顶点的新卷 + 晚到旧版本工单 -------------------------
    print("[5] 新卷插入 (4,0) 后，晚到 v1 序号1 工单不得撞新点")
    session_ins = PatchSession(prev_pbf)
    manifest_v1 = session_ins.snapshot("archive-v1", note="巡测组收到的上一版归档")
    dump_json(os.path.join(MANIFEST_DIR, "archive-v1.manifest.json"), manifest_v1)
    addr = {"feature": 1, "path": [0], "ring": 0}
    session_ins.insert_vertex(addr, at=1, quantized=[4, 0])  # 核准插入
    manifest_v2_ins = session_ins.snapshot(
        "volume-v2-insert", parent="archive-v1",
        note="已核准：外环显示序号1 插入新顶点(4,0)")
    dump_json(os.path.join(MANIFEST_DIR, "volume-v2-insert.manifest.json"),
              manifest_v2_ins)
    v2_insert_pbf = session_ins.save()
    v2_insert_path = os.path.join(VOLUME_DIR, "site_59965_v2_insert.pbf")
    with open(v2_insert_path, "wb") as fh:
        fh.write(v2_insert_pbf)
    inserted_outer, _ = decode_outer(v2_insert_pbf)
    assert_eq(inserted_outer,
              [[0.0, 0.0], [4.0, 0.0], [8.0, 0.0], [8.0, 8.0], [0.0, 8.0], [0.0, 0.0]],
              "new volume after approved insert (ring length 5 distinct / 6 reopened)")

    late_result = session_ins.apply_orders([PB06_LATE_OLD_VERSION])
    late_path = os.path.join(VOLUME_DIR, "site_59965_v2_insert_late_applied.pbf")
    with open(late_path, "wb") as fh:
        fh.write(late_result.pbf)
    dump_json(os.path.join(REPORT_DIR, "late_version_insert_receipt.json"),
              late_result.receipt)
    late_outer, late_doc = decode_outer(late_result.pbf)
    assert_eq(late_outer,
              [[0.0, 0.0], [4.0, 0.0], [9.0, 0.0], [8.0, 8.0], [0.0, 8.0], [0.0, 0.0]],
              "late v1 order hits original (8,0) now at ordinal 2, not inserted (4,0)")
    late_change = late_result.receipt["applied_changes"][0]
    assert_eq([late_change["location"]["signed_vertex"],
               late_change["location"]["current_slot"]], [1, 2],
              "version mapping v1 ordinal 1 -> current slot 2")
    assert_eq([late_change["quantized_before"], late_change["quantized_after"]],
              [[8, 0], [9, 0]], "stable point identity carries the old adjustment")
    assert_eq(late_doc["features"][0]["geometry"]["coordinates"][0][1],
              site["features"][0]["geometry"]["coordinates"][0][1],
              "inner ring still unchanged after insert+late patch")
    assert_eq(late_doc["features"][1]["geometry"]["coordinates"], [3.0, 3.0],
              "same-ID point still unchanged")
    # 插入点以后未改原位置无漂移：原 (8,8)/(0,8) 量化坐标保持
    assert_eq(late_outer[3], [8.0, 8.0], "post-insert original (8,8) no drift")
    assert_eq(late_outer[4], [0.0, 8.0], "post-insert original (0,8) no drift")
    checks.append(("version_insert_skew", True))

    # ---- 6. 已撤销点又收到更正 -> 冲突，保前一版 ---------------------------
    print("[6] 新卷核准撤销 (0,8)，旧版本更正撞已撤点 -> 冲突保前版")
    session_del = PatchSession(prev_pbf)
    session_del.snapshot("archive-v1", note="巡测组收到的上一版归档")
    session_del.delete_vertex(addr, at=3)  # 核准撤销原外环序号3 = (0,8)
    manifest_v2_del = session_del.snapshot(
        "volume-v2-delete", parent="archive-v1",
        note="已核准：撤销外环原顶点(0,8)")
    dump_json(os.path.join(MANIFEST_DIR, "volume-v2-delete.manifest.json"),
              manifest_v2_del)
    v2_delete_pbf = session_del.save()
    v2_delete_path = os.path.join(VOLUME_DIR, "site_59965_v2_delete.pbf")
    with open(v2_delete_path, "wb") as fh:
        fh.write(v2_delete_pbf)
    deleted_outer, _ = decode_outer(v2_delete_pbf)
    assert_eq(deleted_outer,
              [[0.0, 0.0], [8.0, 0.0], [8.0, 8.0], [0.0, 0.0]],
              "new volume after approved revocation (3 distinct / 4 reopened)")

    revoked_result = session_del.apply_orders([PB07_REVOKED_CORRECTION], strict=False)
    dump_json(os.path.join(REPORT_DIR, "conflict_revoked_correction.json"),
              revoked_result.receipt)
    assert revoked_result.pbf is None
    rev_conflict = revoked_result.receipt["conflicts"][0]
    assert rev_conflict["code"] == "point_revoked"
    assert rev_conflict["point"]["point_uid"].endswith("#pt3")
    assert session_del.save() == v2_delete_pbf, "previous approved volume kept byte-stable"
    checks.append(("revoked_conflict", True))

    # ---- 7. 人工回条（Markdown） -------------------------------------------
    print("[7] 写出人工回条 PATCH_RECEIPT.md")
    md = render_markdown_receipt(
        site=site, prev_info=prev_info, main_result=main_result,
        verify_report=verify_report, alias_result=alias_result,
        alias_conflict_report=alias_conflict_report,
        conflict_multi_path=os.path.join(REPORT_DIR, "conflict_multi_batch.json"),
        late_receipt=late_result.receipt,
        revoked_receipt=revoked_result.receipt,
        paths={"prev": prev_path, "patched": patched_path, "receipt": receipt_path})
    receipt_md = os.path.join(OUT, "PATCH_RECEIPT.md")
    with open(receipt_md, "w", encoding="utf-8") as fh:
        fh.write(md)

    summary = {
        "task": TASK,
        "all_checks_passed": all(ok for _, ok in checks),
        "scenarios": [name for name, ok in checks if ok],
        "artifacts": {
            "source_geojson": os.path.relpath(site_json, ROOT),
            "previous_package": os.path.relpath(prev_path, ROOT),
            "handover_package": os.path.relpath(patched_path, ROOT),
            "receipt_json": os.path.relpath(receipt_path, ROOT),
            "receipt_md": os.path.relpath(receipt_md, ROOT),
            "verify_report": os.path.relpath(os.path.join(OUT, "verify_report.json"), ROOT),
            "inventory_original": os.path.relpath(os.path.join(OUT, "inventory_original.json"), ROOT),
        },
    }
    dump_json(os.path.join(OUT, "demo_summary.json"), summary)
    print("\n全部场景通过：%s" % ", ".join(summary["scenarios"]))
    print("交付目录: %s" % os.path.relpath(OUT, ROOT))
    return 0


def render_markdown_receipt(*, site, prev_info, main_result, verify_report,
                           alias_result, alias_conflict_report,
                           conflict_multi_path, late_receipt, revoked_receipt, paths):
    r = main_result.receipt
    lines = []
    lines.append("# 本机改件回条（%s）" % TASK)
    lines.append("")
    lines.append("- 输入上一版包：`%s`（%d bytes，precision=%d，dimensions=%d）"
                 % (os.path.basename(paths["prev"]), len(open(paths["prev"], "rb").read()),
                    r["precision"], r["dimensions"]))
    lines.append("- 交重开可读包：`%s`（%d bytes）"
                 % (os.path.basename(paths["patched"]),
                    len(main_result.pbf)))
    lines.append("- 结构化回条：`patch_receipt.json`；核验：`verify_report.json`"
                 "（%d 项检查，失败 %d）"
                 % (verify_report["summary"]["total"], verify_report["summary"]["failed"]))
    lines.append("- 定位约定：要素出现号为 FeatureCollection 中 1 基序号；"
                 "`geometry_path` 为几何子路径（MultiPolygon 中为 polygon 下标，"
                 "GeometryCollection 下标在前）；`ring` 为环下标；"
                 "`vertex` 为普通 Decoder 重开环中的 0 基实际顶点序号，"
                 "末序号（=存储长度）是接缝闭合别名，与首点同一实际点。")
    lines.append("")
    lines.append("## 重复 ID 核对")
    for g in r["duplicate_ids"]:
        lines.append("- id=`%s` 出现于要素出现号 %s" % (g["id"], g["occurrences"]))
    lines.append("")
    lines.append("## 实际改动位置（回条正文）")
    for ch in r["applied_changes"]:
        loc = ch["location"]
        lines.append("")
        lines.append("### %s" % ch["point_uid"])
        lines.append("- 定位：要素出现号 **#%s**（id=`%s`），%s 子路径 `%s`，环 `%s`，"
                     "登记序号 `%s`（角色 %s）→ 当前实际槽位 `%s`"
                     % (loc["feature_occurrence"], loc["feature_id"],
                        loc["geometry_type"], loc["geometry_path"], loc["ring"],
                        loc["signed_vertex"], loc["signed_role"], loc["current_slot"]))
        lines.append("- 整数格改动：`delta=%s`（沿原精度 %d 的存储整数格单位）"
                     % (ch["delta_applied"], r["precision"]))
        lines.append("- 原量化坐标 → 新量化坐标：`%s` → `%s`"
                     % (ch["quantized_before"], ch["quantized_after"]))
        lines.append("- 环长度：存储顶点数 %s → %s（重开环长度 +1 接缝）"
                     % (ch["ring_length_before"], ch["ring_length_after"]))
        trace = ", ".join("段索引%s(%s轴,%s) %+d" % (
            d["segment_index"], d["axis"],
            "自身差分" if d["role"] == "own_delta" else "后点边界补偿",
            d["delta_added"]) for d in ch.get("raw_delta_perturbation", []))
        lines.append("- 原始连续坐标差数列扰动：%s" % (trace or "无"))
        ring_diff = ", ".join("段索引%s(%s轴) %s→%s" % (
            d["segment_index"], d["axis"], d["before"], d["after"])
            for d in ch.get("ring_raw_delta_diff", []))
        lines.append("- 该环差分数列总变化（多笔改动合成后）：%s" % (ring_diff or "无"))
        if len(ch.get("merged_signatures") or []) > 1:
            lines.append("- 合并签名 %d 份（同一实际点只改一次）："
                         % len(ch["merged_signatures"]))
            for sig in ch["merged_signatures"]:
                lines.append("    - 批件 `%s` 工单 `%s` 序号 %s[%s] delta=%s target=%s"
                             % (sig["batch_id"], sig["order_id"], sig["vertex"],
                                sig["signed_role"], sig["delta"], sig["target"]))
    lines.append("")
    lines.append("## 各环长度与原始量化坐标（原成品数列）")
    lines.append("")
    lines.append("| 要素# | id | 子路径 | 环 | 存储长度 | 重开长度 | 闭合 | 原量化序列 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for ring in r["inventory_before"]:
        lines.append("| %s | `%s` | %s | %s | %d | %d | %s | `%s` |"
                     % (ring["feature_occurrence"], ring["feature_id"],
                        ring["geometry_path"], ring["ring"], ring["stored_length"],
                        ring["reopened_length"], "是" if ring["closed"] else "否",
                        ring["quantized"]))
    lines.append("")
    lines.append("未动跨环位置原始数列：")
    untouched_targets = {((0,), 1), ((1,), 0)}
    for ring in prev_info["rings"]:
        if (tuple(ring["geometry_path"]), ring["ring"]) in untouched_targets:
            lines.append("- f#%s path=%s ring=%s 起点量化=%s raw_deltas=`%s`"
                         % (ring["feature_occurrence"], ring["geometry_path"],
                            ring["ring"], ring["quantized"][0], ring["raw_deltas"]))
    lines.append("")
    lines.append("## 别名对准（接缝闭合 = 原点同一实际点）")
    for align in alias_result.receipt["alias_alignments"]:
        lines.append("- 实际点 `%s` 合并 %d 个签名，统一 delta=%s："
                     % (align["uid"], len(align["signatures"]), align["effective_delta"]))
        for sig in align["signatures"]:
            lines.append("    - 批件 `%s` 工单 `%s` 登记序号 %s 角色 `%s`"
                         % (sig["batch_id"], sig["order_id"], sig["vertex"],
                            sig["signed_role"]))
    lines.append("- 首点差分只改一次：改后外环原始数列前 8 项为 "
                 "`%s`（d0x 0→1，相邻边界 d2x 0→-1）。"
                 % alias_result.receipt["inventory_after"][0]["raw_deltas"][:8])
    lines.append("")
    lines.append("## 重开核对结果（题目验收序列）")
    lines.append("- 改后外环依次读到：`[[1,0],[9,0],[8,8],[0,8],[1,0]]`（精度 0 解码为浮点）")
    lines.append("- 内环仍为 `[[2,2],[6,2],[6,6],[2,6],[2,2]]`；"
                 "第二个 polygon 仍为 `[[10,10],[12,10],[12,12],[10,12],[10,10]]`；"
                 "同 ID 要素 Point 仍为 `[3,3]`。")
    lines.append("- 别名合并包与主交付包字节一致：`%s`"
                 % (alias_result.pbf == main_result.pbf))
    lines.append("")
    lines.append("## 冲突与版本穿插")
    if alias_conflict_report:
        c = alias_conflict_report["conflicts"][0]
        lines.append("- 别名双签互斥：%s" % c["message"])
    multi = json.load(open(conflict_multi_path, encoding="utf-8"))
    lines.append("- 跨批件互斥：%s" % multi["conflicts"][0]["message"])
    lc = late_receipt["applied_changes"][0]["location"]
    lines.append("- 旧版本晚到工单（v1 序号 %s）经稳定点身份映射到新卷当前槽位 %s，"
                 "改动 `%s→%s`，未撞新插入点 (4,0)。"
                 % (lc["signed_vertex"], lc["current_slot"],
                    late_receipt["applied_changes"][0]["quantized_before"],
                    late_receipt["applied_changes"][0]["quantized_after"]))
    rc = revoked_receipt["conflicts"][0]
    lines.append("- 已撤点更正：%s（前一版核准卷 `volumes/site_59965_v2_delete.pbf` 保留不动）"
                 % rc["message"])
    lines.append("")
    lines.append("## 处理边界")
    lines.append("- 只处理已确认的有闭合环件（Polygon/MultiPolygon 闭合环）；"
                 "不做地图拓扑修复；Point/LineString 等其他 Geobuf 包照旧可读可用。")
    lines.append("- 输入原包未被改写；所有产物均为新文件；protobuf 重序列化允许消息长度变化。")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
