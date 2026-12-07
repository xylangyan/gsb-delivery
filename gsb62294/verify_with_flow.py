#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GSB1109-PERSONAL-62294 — 用本机原 Flow（工作区 dataflows 0.5.12）分开复核成品
=========================================================================
对 source_package、deliverables/old_port、deliverables/new_port 三个 Data Package：

  1. `Flow(load(<datapackage.json>), validate()).results()` 重开并按各自 schema
     做类型/约束校验（CSV 空单元格经 integer schema 转型必须是 Python None=真实 null）；
  2. 用 `dump_to_path` 把重开结果再转存到 reports/reopen/<name> 并二次 load+validate，
     证明“可用原 Flow 重开”；
  3. 依据 datapackage.json 中的 foreignKeys 做闭包外键审计，输出每个口
     “哪个资源在两边真正被引用”的引用图（reports/reference_map.json / .md）；
  4. 核对跨口一致性：共同原行 A 在两个成品中逐列相同；交付包内不存在 legacy_D；
     每个非空 FK 都在包内解析到真实目标；配额不超。

任何断言失败以非零码退出。
"""

import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
sys.path.insert(0, str(WORKSPACE))

from dataflows import Flow, load, validate, dump_to_path  # noqa: E402

REPORTS = HERE / "reports"
REOPEN = REPORTS / "reopen"

PACKAGES = [
    ("source_package", HERE / "source_package", "原入仓包"),
    ("old_port", HERE / "deliverables" / "old_port", "旧口成品卷"),
    ("new_port", HERE / "deliverables" / "new_port", "改版口成品卷"),
]


def load_with_flow(pkg_dir):
    descriptor = pkg_dir / "datapackage.json"
    results, dp, stats = Flow(load(str(descriptor)), validate()).results()
    resources = [res.name for res in dp.resources]
    rows_by_res = {}
    for name, rows in zip(resources, results):
        rows_by_res[name] = rows
    return dp, resources, rows_by_res


def roundtrip_dump(pkg_dir, name):
    out_dir = REOPEN / name
    if out_dir.exists():
        for child in sorted(out_dir.rglob("*"), reverse=True):
            if child.is_file():
                child.unlink()
    Flow(load(str(pkg_dir / "datapackage.json")), dump_to_path(str(out_dir))).results()
    _, resources2, rows2 = load_with_flow(out_dir)
    return out_dir, resources2, rows2


def read_descriptor(pkg_dir):
    with open(pkg_dir / "datapackage.json", "r", encoding="utf-8") as handle:
        return json.load(handle)


def audit_foreign_keys(descriptor, rows_by_res):
    index = {}
    for res in descriptor["resources"]:
        pk = res["schema"].get("primaryKey") or [res["schema"]["fields"][0]["name"]]
        pk = pk[0]
        index[res["name"]] = {row[pk]: row for row in rows_by_res.get(res["name"], [])}
    edges = []
    problems = []
    for res in descriptor["resources"]:
        rname = res["name"]
        for fk in res["schema"].get("foreignKeys", []):
            field = fk["fields"][0]
            ref_name = fk["reference"]["resource"]
            ref_field = fk["reference"]["fields"][0]
            target_index = index.get(ref_name, {})
            for row in rows_by_res.get(rname, []):
                value = row.get(field)
                edge = {
                    "from_resource": rname,
                    "from_key": row.get(res["schema"]["primaryKey"][0] if res["schema"].get("primaryKey") else res["schema"]["fields"][0]["name"]),
                    "field": field,
                    "value": value,
                    "to_resource": ref_name,
                    "to_field": ref_field,
                    "status": "real_null" if value is None else ("resolved" if value in target_index else "BROKEN"),
                }
                edges.append(edge)
                if edge["status"] == "BROKEN":
                    problems.append(edge)
    return edges, problems, index


def main():
    REPORTS.mkdir(parents=True, exist_ok=True)
    reference_map = {}
    failures = []

    for name, pkg_dir, label in PACKAGES:
        print(f"\n=== Flow 复核 {label}: {pkg_dir.relative_to(WORKSPACE)} ===")
        descriptor = read_descriptor(pkg_dir)
        dp, resources, rows_by_res = load_with_flow(pkg_dir)
        print(f"[flow] load+validate 通过；资源: {resources}")
        for rname in resources:
            for row in rows_by_res[rname]:
                print(f"  {rname}: {row}")

        out_dir, resources2, rows2 = roundtrip_dump(pkg_dir, name)
        print(f"[flow] dump_to_path -> {out_dir.relative_to(WORKSPACE)} 并二次重开通过；资源: {resources2}")
        if resources2 != resources:
            failures.append(f"{name} 转存后资源列表不一致: {resources} vs {resources2}")

        edges, problems, index = audit_foreign_keys(descriptor, rows_by_res)
        referenced = sorted({e["to_resource"] for e in edges if e["status"] == "resolved"})
        null_edges = [e for e in edges if e["status"] == "real_null"]
        broken = [e for e in edges if e["status"] == "BROKEN"]
        print(f"[fk] 边 {len(edges)} 条；解析成功 {len(edges)-len(null_edges)-len(broken)}；真实 null {len(null_edges)}；断引用 {len(broken)}")
        for e in edges:
            print(f"  {e['from_resource']}[{e['from_key']}].{e['field']}={e['value']!r} -> {e['to_resource']}.{e['to_field']} [{e['status']}]")
        if name in ("old_port", "new_port") and problems:
            failures.extend(f"{name} 成品存在断引用: {p}" for p in problems)
        if name == "source_package":
            expected_broken = [
                e for e in broken
                if e["from_resource"] == "qc_order" and e["from_key"] == "M"
                and e["field"] == "dict_ref" and e["value"] == 9
                and e["to_resource"] == "D" and e["to_field"] == "id"
            ]
            if len(broken) != 1 or len(expected_broken) != 1:
                failures.append(f"源包断引用与 S3 诊断路径不符: {broken}")
            else:
                print("[fk] NOTE 源包唯一断边即 S3 诊断路径 qc_order[M].dict_ref=9 -> D.id=9（缺行），"
                      "求解器据此判定 S3 不可交且不外发断引用副本。")

        reference_map[name] = {
            "label": label,
            "package": str(pkg_dir.relative_to(WORKSPACE)),
            "resources_present": resources,
            "row_counts": {r: len(rows_by_res[r]) for r in resources},
            "resources_actually_referenced": referenced,
            "null_foreign_key_cells": [
                {"resource": e["from_resource"], "key": e["from_key"], "column": e["field"]} for e in null_edges
            ],
            "edges": edges,
            "flow_reopen_dump_dir": str(out_dir.relative_to(WORKSPACE)),
        }

    # ---- 主成品的业务断言（与 delivery_manifest.json 对账）
    manifest_path = HERE / "deliverables" / "delivery_manifest.json"
    manifest = json.load(open(manifest_path, encoding="utf-8"))

    old_rows = reference_map["old_port"]
    new_rows = reference_map["new_port"]
    old_qc = {r["order_id"]: r for r in
              Flow(load(str(PACKAGES[1][1] / "datapackage.json"))).results()[0][0]}
    new_qc = {r["order_id"]: r for r in
              Flow(load(str(PACKAGES[2][1] / "datapackage.json"))).results()[0][0]}

    print("\n=== 跨口一致性与交付断言 ===")
    checks = [
        ("旧口 A 行 dict_ref 重载为真实 None", old_qc["A"]["dict_ref"] is None),
        ("新口 A 行 dict_ref 重载为真实 None", new_qc["A"]["dict_ref"] is None),
        ("新口 B 行 dict_ref 重载为真实 None", new_qc["B"]["dict_ref"] is None),
        ("旧口 C 保留整数 8", old_qc["C"]["dict_ref"] == 8 and isinstance(old_qc["C"]["dict_ref"], int)),
        ("两口共同行 A 逐列一致", old_qc["A"] == new_qc["A"] == {"order_id": "A", "dict_ref": None}),
        ("旧口 D 仅 D8 一行", old_rows["row_counts"].get("D") == 1),
        ("旧口 unit 一行", old_rows["row_counts"].get("unit") == 1),
        ("新口仅 qc_order 资源", new_rows["resources_present"] == ["qc_order"]),
        ("旧口 D 额度 1 未超", manifest["ports"]["old_port"]["quota_usage"]["D"]["used"] == 1),
        ("新口 D 额度使用 0", manifest["ports"]["new_port"]["quota_usage"]["D"]["used"] == 0),
        ("任何成品不含 legacy_D",
         "legacy_D" not in old_rows["resources_present"] and "legacy_D" not in new_rows["resources_present"]),
        ("旧口所有非空 FK 均闭合", not any(e["status"] == "BROKEN" for e in old_rows["edges"])),
        ("新口所有 FK 单元格均为真实 null",
         all(e["status"] == "real_null" for e in new_rows["edges"]) and len(new_rows["edges"]) == 2),
        ("最小费用为 11", manifest["optimization"]["minimum_cost"] == 11),
    ]
    for name, ok in checks:
        print(f"[check] {'PASS' if ok else 'FAIL'} - {name}")
        if not ok:
            failures.append(name)

    # 类型陷阱实证：源包中整数 7 与旧资源字符串 "7" 不可互换
    src_qc_rows = Flow(load(str(PACKAGES[0][1] / "datapackage.json"))).results()[0][0]
    src_qc = {r["order_id"]: r for r in src_qc_rows}
    legacy_rows = list(csv.DictReader(open(PACKAGES[0][1] / "legacy_D.csv", encoding="utf-8")))
    print(f"\n[type-guard] qc_order.A.dict_ref={src_qc['A']['dict_ref']!r} ({type(src_qc['A']['dict_ref']).__name__}) "
          f"-> D.id 整数键；legacy_D.code={legacy_rows[0]['code']!r} ({type(legacy_rows[0]['code']).__name__}) "
          f"为另一资源的字符串键，无 FK 声明关系，不参与解析。")
    if not (isinstance(src_qc["A"]["dict_ref"], int) and isinstance(legacy_rows[0]["code"], str)
            and src_qc["A"]["dict_ref"] != legacy_rows[0]["code"]):
        failures.append("类型陷阱实证失败")

    with open(REPORTS / "reference_map.json", "w", encoding="utf-8") as handle:
        json.dump(reference_map, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    md = ["# 本机原 Flow 复核：两个成品的真实引用图\n"]
    for name in ("old_port", "new_port"):
        rm = reference_map[name]
        md.append(f"## {rm['label']}（`{rm['package']}`）\n")
        md.append(f"- DataFlows `load + validate` 重开：通过；`dump_to_path` 二次转存重开：通过。")
        md.append(f"- 卷内资源与实际行数：`{json.dumps(rm['row_counts'], ensure_ascii=False)}`")
        md.append(f"- 真正被非空外键引用的资源：`{', '.join(rm['resources_actually_referenced']) or '无（所有外键单元格均为真实 null）'}`")
        md.append("- 外键边明细：")
        for e in rm["edges"]:
            md.append(f"  - `{e['from_resource']}[{e['from_key']}].{e['field']} = {e['value']!r}` → "
                       f"`{e['to_resource']}.{e['to_field']}` — **{e['status']}**")
        if rm["null_foreign_key_cells"]:
            md.append("- 实际置空的外键单元格（CSV 空值经 schema 转型为 null）：" +
                       "; ".join(f"`{c['resource']}[{c['key']}].{c['column']}`" for c in rm["null_foreign_key_cells"]))
        md.append("")
    md.append("## 跨口一致性\n")
    md.append("- 共同原行 A 在旧口与改版口成品中均为 `{order_id: 'A', dict_ref: None}`，逐列一致（同一正式空值决定）。")
    md.append("- 旧口真正引用 `D`（D8）与 `unit`（U）；改版口最优卷无任何非空外键边，不含 D/unit 行。")
    md.append("- 两个成品均不含同名旧资源 `legacy_D`（字符串键 `\"7\"`）。\n")
    (REPORTS / "reference_map.md").write_text("\n".join(md), encoding="utf-8")

    print(f"\n[out] 引用图 -> {REPORTS / 'reference_map.json'} / reference_map.md")
    if failures:
        print("\n[verify] 发现失败项：")
        for f in failures:
            print("  -", f)
        sys.exit(1)
    print("\n[verify] 全部 Flow 复核与一致性断言通过。")


if __name__ == "__main__":
    main()
