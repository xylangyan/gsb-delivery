#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GSB1109-PERSONAL-62294 交付求解器
==================================
读取同目录 workorder.json（工单：资源 schema、原包实际行、每行交付费用、
特别空值授权、资源页大小/行额度、旧口/改版口根行），对每个题面场景：

  1. 枚举所有“被授权外键单元格”的 keep/set-null 决定（同一源单元格跨口共享）；
  2. 按各自资源 schema 解析外键目标（整数键 D.id 与字符串键 legacy_D.code
     即使字面相同也不互相借用），并沿“被交目标”的外键继续闭包核对；
  3. 同一目标被多行/多口参考只计一次原行费；空值改动费按源单元格计一次；
  4. 校验每个口的资源行额度（最终实际入包原行数）与口级锁定；
  5. 在所有合法方案中取总费用最小者；并列时按原行次序取最前者。

输出：
  source_package/                原 DataFlows 入仓包（由工单原行生成）
  deliverables/old_port/         旧口成品卷（DataFlows 可重开数据包）
  deliverables/new_port/         改版口成品卷
  deliverables/delivery_manifest.json   每个交付行的原资源+键、实际置空列、费用台账
  reports/analysis.json          全部场景的机器可读求解结果（含缺行路径/冲突链）
  reports/solution_report.md     全部分支结论与路径/链/授权冲突报告

仅用标准库；数据包的 DataFlows 重开与 Flow 复核由 verify_with_flow.py 完成。
"""

import csv
import json
import itertools
from copy import deepcopy
from pathlib import Path

HERE = Path(__file__).resolve().parent
WO_PATH = HERE / "workorder.json"
SRC_DIR = HERE / "source_package"
DELIV_DIR = HERE / "deliverables"
REPORTS_DIR = HERE / "reports"

NULL = None


# ---------------------------------------------------------------- 工单索引

def load_workorder():
    with open(WO_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


def build_indexes(wo):
    resources = {res["name"]: res for res in wo["resources"]}
    order_index = {name: i for i, name in enumerate(wo["resource_order"])}
    row_pos = {}
    rows_by_key = {}
    fields_by_name = {}
    for name, res in resources.items():
        pk = res["primaryKey"][0]
        rows_by_key[name] = {}
        fields_by_name[name] = {f["name"]: f for f in res["fields"]}
        for pos, row in enumerate(res["rows"]):
            key = row[pk]
            rows_by_key[name][key] = row
            row_pos[(name, key)] = (order_index[name], pos)
    return resources, order_index, row_pos, rows_by_key, fields_by_name


def row_fee(wo, resources, name, key):
    res = resources[name]
    by_key = res.get("row_fee_by_key", {})
    if str(key) in by_key:
        return by_key[str(key)]
    if key in by_key:
        return by_key[key]
    return res.get("row_fee_default", 0)


def grant_map(wo, scenario):
    revoked = {tuple(cell) for cell in scenario.get("revoke_null_grants", [])}
    grants = {}
    for grant in wo.get("null_grants", []):
        cell = tuple(grant["cell"])
        if cell in revoked:
            continue
        grants[cell] = grant
    return grants


def row_delivery_authorized(wo, scenario, name, key):
    revoked = {tuple(item) for item in scenario.get("revoke_row_delivery", [])}
    if (name, key) in revoked:
        return False
    res = wo_resources(wo)[name]
    if res.get("query_permission") == "denied":
        return False
    return True


def wo_resources(wo):
    return {res["name"]: res for res in wo["resources"]}


# ---------------------------------------------------------------- 外键路径

def describe_cell(resources, fields_by_name, rname, key, field):
    res = resources[rname]
    pk = res["primaryKey"][0]
    row = None
    for candidate in res["rows"]:
        if candidate[pk] == key:
            row = candidate
            break
    value = None if row is None else row.get(field)
    fdef = fields_by_name.get(rname, {}).get(field, {})
    return {
        "resource": rname,
        "key": key,
        "key_field": pk,
        "field": field,
        "source_type": fdef.get("type"),
        "value": value,
        "literal_repr": repr(value),
    }


def fk_chain(wo, resources, fields_by_name, start_resource, start_key, start_field):
    """从一个源外键单元格出发，按 schema 声明逐跳走到目标；返回真实边序列。

    目标解析严格使用声明的 reference.resource 与 reference.fields，
    并保留源列类型/值，因而同字面异类型的旧资源不会被借用。
    """
    edges = []
    rname, key, field = start_resource, start_key, start_field
    seen = set()
    for _ in range(16):
        token = (rname, key, field)
        if token in seen:
            break
        seen.add(token)
        res = resources[rname]
        fk = next((fk for fk in res.get("foreignKeys", []) if field in fk["fields"]), None)
        cell = describe_cell(resources, fields_by_name, rname, key, field)
        if fk is None:
            edges.append({"from": cell, "fk_declared": False, "status": "no_fk"})
            break
        ref = fk["reference"]
        trname = ref["resource"]
        tfield = ref["fields"][0]
        tgt_res = resources.get(trname)
        value = cell["value"]
        edge = {
            "from": cell,
            "reference": {"resource": trname, "fields": ref["fields"]},
            "to": None,
            "status": "ok",
        }
        if value is None:
            edge["status"] = "null_cell"
            edges.append(edge)
            break
        if tgt_res is None:
            edge["status"] = "missing_target_resource"
            edges.append(edge)
            break
        tgt_pk = tgt_res["primaryKey"][0]
        tgt_row = next((r for r in tgt_res["rows"] if r[tgt_pk] == value), None)
        tgt_field_type = fields_by_name[trname][tfield].get("type")
        edge["to"] = {
            "resource": trname,
            "key_field": tgt_pk,
            "key": value,
            "target_key_type": tgt_field_type,
            "found": tgt_row is not None,
            "type_matches": cell["source_type"] == tgt_field_type,
        }
        if tgt_row is None:
            edge["status"] = "missing_row"
            edges.append(edge)
            break
        edges.append(edge)
        out_fks = tgt_res.get("foreignKeys", [])
        if not out_fks:
            break
        next_fk = out_fks[0]
        rname, key, field = trname, tgt_row[tgt_pk], next_fk["fields"][0]
    return edges


def format_path(edges):
    parts = []
    for edge in edges:
        src = edge["from"]
        parts.append(f"{src['resource']}[{src['key']}].{src['field']}({src['source_type']}={src['literal_repr']})")
        if edge.get("status") == "null_cell":
            parts.append("NULL（授权空值）")
            break
        to = edge.get("to")
        if to is None:
            parts.append(edge["reference"]["resource"])
            continue
        if not to["found"]:
            parts.append(f"{to['resource']}.{to['key_field']}={to['key']!r}({to['target_key_type']})【缺行，实际不存在】")
            break
        parts.append(f"{to['resource']}[{to['key']}]")
    return " → ".join(parts)


# ---------------------------------------------------------------- 单口评估

def evaluate_port(wo, resources, fields_by_name, row_pos, scenario, port, decision):
    """decision: {(r,k,f): True=置空, False=保留原值}（全局共享决定）。

    返回该口卷的闭包行、边审计、各类违规与额度用量。
    """
    grants = grant_map(wo, scenario)
    included = {}          # (rname,key) -> 生效行 dict（根行可能已置空）
    root_order = []
    edges_audit = []
    violations = []

    def add_row(rname, key, effective=None, is_root=False):
        token = (rname, key)
        if token not in included:
            if effective is None:
                res = resources[rname]
                pk = res["primaryKey"][0]
                effective = next(r for r in res["rows"] if r[pk] == key)
                effective = deepcopy(effective)
            included[token] = effective
        if is_root and token not in root_order:
            root_order.append(token)

    queue = []
    for rname, key in port["roots"]:
        res = resources[rname]
        pk = res["primaryKey"][0]
        original = next((r for r in res["rows"] if r[pk] == key), None)
        if original is None:
            violations.append({"kind": "missing_root", "resource": rname, "key": key})
            continue
        effective = deepcopy(original)
        for fk in res.get("foreignKeys", []):
            for fld in fk["fields"]:
                cell = (rname, key, fld)
                if decision.get(cell) is True:
                    if cell not in grants:
                        violations.append({"kind": "null_without_authorization", "cell": list(cell)})
                    effective[fld] = None
        add_row(rname, key, effective, is_root=True)
        queue.append((rname, key))

    while queue:
        rname, key = queue.pop(0)
        res = resources[rname]
        row = included[(rname, key)]
        for fk in res.get("foreignKeys", []):
            fld = fk["fields"][0]
            ref = fk["reference"]
            trname = ref["resource"]
            tfield = ref["fields"][0]
            value = row.get(fld)
            src_type = fields_by_name[rname][fld].get("type")
            audit = {
                "from": {"resource": rname, "key": key, "field": fld, "type": src_type, "value": value},
                "reference": ref,
                "status": "ok",
            }
            if value is None:
                audit["status"] = "real_null"
                edges_audit.append(audit)
                continue
            tgt_res = resources.get(trname)
            if tgt_res is None:
                audit["status"] = "missing_target_resource"
                violations.append({"kind": "missing_target_resource", "path": format_path(
                    fk_chain(wo, resources, fields_by_name, rname, key, fld))})
                edges_audit.append(audit)
                continue
            tgt_pk = tgt_res["primaryKey"][0]
            tgt_row = next((r for r in tgt_res["rows"] if r[tgt_pk] == value), None)
            tgt_type = fields_by_name[trname][tfield].get("type")
            audit["to"] = {"resource": trname, "key": value, "type": tgt_type, "found": tgt_row is not None,
                           "type_matches": src_type == tgt_type}
            if src_type != tgt_type:
                violations.append({
                    "kind": "type_mismatch",
                    "edge": f"{rname}[{key}].{fld}({src_type}={value!r}) -> {trname}.{tfield}({tgt_type})",
                })
            if tgt_row is None:
                audit["status"] = "missing_row"
                chain = fk_chain(wo, resources, fields_by_name, rname, key, fld)
                violations.append({"kind": "missing_fk_target", "path": format_path(chain), "chain": chain})
                edges_audit.append(audit)
                continue
            if not row_delivery_authorized(wo, scenario, trname, tgt_row[tgt_pk]):
                audit["status"] = "target_not_authorized"
                violations.append({"kind": "target_delivery_revoked_or_denied",
                                   "target": [trname, tgt_row[tgt_pk]],
                                   "path": format_path(fk_chain(wo, resources, fields_by_name, rname, key, fld))})
                edges_audit.append(audit)
                continue
            audit["status"] = "ok"
            edges_audit.append(audit)
            token = (trname, tgt_row[tgt_pk])
            if token not in included:
                add_row(trname, tgt_row[tgt_pk], deepcopy(tgt_row))
                queue.append(token)

    counts = {}
    for rname, key in included:
        counts[rname] = counts.get(rname, 0) + 1
    quota_violations = []
    for rname, limit in port.get("quotas", {}).items():
        used = counts.get(rname, 0)
        if used > limit:
            quota_violations.append({"resource": rname, "limit": limit, "used": used})
    violations.extend({"kind": "quota_exceeded", **q} for q in quota_violations)

    lock_violations = []
    for lock in scenario.get("port_locks", {}).get(port["id"], []):
        cell = tuple(lock["cell"])
        rname, key, fld = cell
        eff = included.get((rname, key))
        actual = None if eff is None else eff.get(fld)
        if actual != lock["required_value"]:
            lock_violations.append({"authorization_id": lock.get("authorization_id"),
                                    "cell": list(cell), "required_value": lock["required_value"],
                                    "actual_value": actual})
    violations.extend({"kind": "port_lock_conflict", **lv} for lv in lock_violations)

    return {
        "port_id": port["id"],
        "label": port.get("label", port["id"]),
        "roots": [list(t) for t in port["roots"]],
        "included": [{"resource": r, "key": k, "row": included[(r, k)]} for (r, k) in
                     sorted(included.keys(), key=lambda t: row_pos.get(t, (999, 999)))],
        "root_order": [list(t) for t in root_order],
        "counts": counts,
        "quotas": port.get("quotas", {}),
        "edges": edges_audit,
        "violations": violations,
        "feasible": not violations,
    }


# ---------------------------------------------------------------- 场景求解

def decision_variables(wo, resources, row_pos, scenario):
    """跨口共享的源单元格决定变量：所有口根行上、持有有效清空授权的外键单元格。"""
    grants = grant_map(wo, scenario)
    cells = set()
    for port in scenario["ports"]:
        for rname, key in port["roots"]:
            res = resources[rname]
            for fk in res.get("foreignKeys", []):
                for fld in fk["fields"]:
                    cell = (rname, key, fld)
                    if cell in grants:
                        cells.add(cell)
    return sorted(cells, key=lambda c: row_pos.get((c[0], c[1]), (999, 999)))


def tie_key(resources, row_pos, evaluated_ports, nulled_cells):
    touched = []
    for ev in evaluated_ports:
        for item in ev["included"]:
            touched.append(row_pos.get((item["resource"], item["key"]), (999, 999)))
    for cell in nulled_cells:
        touched.append(row_pos.get((cell[0], cell[1]), (999, 999)))
    return tuple(sorted(touched))


def solve_scenario(wo, indexes, scenario):
    resources, order_index, row_pos, rows_by_key, fields_by_name = indexes
    grants = grant_map(wo, scenario)
    variables = decision_variables(wo, resources, row_pos, scenario)
    plans = []
    for bits in itertools.product([False, True], repeat=len(variables)):
        decision = {cell: bit for cell, bit in zip(variables, bits)}
        port_evals = [evaluate_port(wo, resources, fields_by_name, row_pos, scenario, port, decision)
                      for port in scenario["ports"]]
        feasible = all(ev["feasible"] for ev in port_evals)
        nulled = [cell for cell, bit in decision.items() if bit]
        change_fee = sum(grants[cell]["fee"] for cell in nulled)
        global_rows = {}
        for ev in port_evals:
            for item in ev["included"]:
                global_rows[(item["resource"], item["key"])] = item["row"]
        row_fee_total = sum(row_fee(wo, resources, r, k) for (r, k) in global_rows)
        cost = change_fee + row_fee_total
        plan = {
            "decision": {f"{r}|{k}|{f}": bool(bit) for (r, k, f), bit in decision.items()},
            "nulled_cells": [list(c) for c in nulled],
            "change_fee": change_fee,
            "row_fee": row_fee_total,
            "cost": cost,
            "global_rows": [{"resource": r, "key": k, "row": global_rows[(r, k)]}
                           for (r, k) in sorted(global_rows, key=lambda t: row_pos.get(t, (999, 999)))],
            "ports": [{k: v for k, v in ev.items() if k != "included"} |
                      {"included": ev["included"]} for ev in port_evals],
            "feasible": feasible,
            "tie_key": tie_key(resources, row_pos, port_evals, nulled),
        }
        plans.append(plan)
    feasible_plans = [p for p in plans if p["feasible"]]
    best = None
    if feasible_plans:
        best = min(feasible_plans, key=lambda p: (p["cost"], p["tie_key"]))
    return {
        "scenario_id": scenario["id"],
        "title": scenario["title"],
        "variables": [list(c) for c in variables],
        "all_plans": [{"decision": p["decision"], "cost": p["cost"], "feasible": p["feasible"],
                       "change_fee": p["change_fee"], "row_fee": p["row_fee"]} for p in plans],
        "best": _serialize_plan(best) if best else None,
        "feasible": best is not None,
        "diagnostics": build_diagnostics(wo, indexes, scenario, best, plans),
    }


def _serialize_plan(plan):
    if plan is None:
        return None
    return {
        "decision": plan["decision"],
        "nulled_cells": plan["nulled_cells"],
        "change_fee": plan["change_fee"],
        "row_fee": plan["row_fee"],
        "cost": plan["cost"],
        "global_rows": plan["global_rows"],
        "ports": plan["ports"],
        "tie_key": plan["tie_key"],
    }


# ---------------------------------------------------------------- 诊断路径/冲突

def build_diagnostics(wo, indexes, scenario, best, plans):
    resources, order_index, row_pos, rows_by_key, fields_by_name = indexes
    diag = {"paths": [], "chains": [], "conflicts": [], "notes": []}
    sid = scenario["id"]

    def path_for(r, k, f):
        chain = fk_chain(wo, resources, fields_by_name, r, k, f)
        return {"start": [r, k, f], "chain": chain, "path_text": format_path(chain)}

    if sid == "S3_missing_target":
        diag["paths"].append(path_for("qc_order", "M", "dict_ref"))
        diag["notes"].append("M.dict_ref=9 为整数且 schema 声明引用 D.id；D 表只有 7、8，目标行真实不存在；"
                             "M 无清空授权，故该场景不存在合法交法，不得产出断引用副本。")

    if sid in ("S4_quota_D1", "S5_quota_A_grant_revoked", "S6_two_ports", "S7_two_ports_newA_locked"):
        diag["chains"].append({
            "name": "CHAIN-A",
            "purpose": "A 保留原引用时占用 D 第 7 项",
            **path_for("qc_order", "A", "dict_ref"),
        })
        diag["chains"].append({
            "name": "CHAIN-C",
            "purpose": "C 不可清空，锁定 D 第 8 项并闭包到同一单位 U",
            **path_for("qc_order", "C", "dict_ref"),
        })

    if sid == "S5_quota_A_grant_revoked":
        diag["conflicts"].append({
            "kind": "resource_quota_contention",
            "resource": "D", "quota_per_package": 1,
            "blocking_chains": ["CHAIN-A", "CHAIN-C"],
            "explanation": "A 的空值许可已撤 -> A 必须保留 A.dict_ref=7，闭包要求 D7 入包；"
                           "C 不可清空 -> C.dict_ref=8 要求 D8 入包；D 表额度仅 1 行，两条真实引用链争夺同一个 D 名额，"
                           "且 D7/D8 下游同为 unit#1（单位去重不能释放 D 名额）。整包不可交。",
        })

    if sid == "S7_two_ports_newA_locked":
        grant_a = next(g for g in wo["null_grants"] if g["authorization_id"] == "WO-NULL-A")
        lock_new_a = scenario["port_locks"]["new_port"][0]
        diag["conflicts"].append({
            "kind": "same_source_field_dual_authorization",
            "source_cell": ["qc_order", "A", "dict_ref"],
            "authorization_1": {
                "authorization_id": grant_a["authorization_id"],
                "action": grant_a["action"], "fee": grant_a["fee"],
                "meaning": "工单特别授权该源外键改为真实 null；旧口在 D 额度被 C->D8 占满后必须使用本授权把 A 置空。",
            },
            "authorization_2": {
                "authorization_id": lock_new_a["authorization_id"],
                "action": "keep_real_reference", "required_value": lock_new_a["required_value"],
                "meaning": lock_new_a["description"],
            },
            "forcing_path_old_port": path_for("qc_order", "C", "dict_ref"),
            "quota_fact": "旧口 D 额度=1；C 链强制 D8 占用唯一 D 行；A 若保 D7 需第二个 D 行，超限。",
            "consistency_rule": "原清洗单对同一实际字段只签一次正式空值决定；同一原行 A 同时发旧口与改版口，"
                                "两个成品中的 A 行必须逐列一致，禁止旧口置空、新口保留 D7 的两份不同记录。",
            "resolution": "两张授权对同一源单元格给出互斥决定，跨口一致性又禁止分叉，故 S7 整批不能交，不产出任何成品包。",
        })
        old_alone = evaluate_port(wo, resources, fields_by_name, row_pos, scenario,
                                   scenario["ports"][0], {("qc_order", "A", "dict_ref"): True})
        new_alone = evaluate_port(wo, resources, fields_by_name, row_pos, scenario,
                                 scenario["ports"][1],
                                 {("qc_order", "A", "dict_ref"): False, ("qc_order", "B", "dict_ref"): True})
        diag["per_port_feasible_alone"] = {
            "old_port_with_A_null": {"feasible": old_alone["feasible"], "violations": old_alone["violations"],
                                    "counts": old_alone["counts"]},
            "new_port_locked_A_keep_B_null": {"feasible": new_alone["feasible"], "violations": new_alone["violations"],
                                             "counts": new_alone["counts"]},
        }

    if sid == "S2_unit_revoked":
        diag["notes"].append("单位 U(uid=1) 的交付授权被撤后，D7/D8 的不可清空 unit_id 外键无法合法闭包；"
                             "交付 D 行会造成断引用或越权传行，故 A、B 只能各自使用清空授权置空（3+3=6）。")

    if sid == "S4_quota_D1":
        diag["notes"].append("若先按无额度最小费用选闭包，会得到 A/B 保 D7 + C 锁 D8（D 共 2 行，费用 9）；"
                             "再裁掉一条 D 凑 1 行额度必然留下断引用（裁 D7 则 A/B 悬空，裁 D8 则 C 悬空）。"
                             "正确做法是把额度约束与空值决定联合求解：保留 D8 闭包 U，A、B 依法各置空。")
    return diag


# ---------------------------------------------------------------- 数据包写出

def datapackage_descriptor(wo, package_name, title, resource_names):
    resources = []
    for name in resource_names:
        res = wo_resources(wo)[name]
        schema_fields = []
        for f in res["fields"]:
            field = {"name": f["name"], "type": f["type"], "format": f.get("format", "default")}
            if "constraints" in f:
                field["constraints"] = f["constraints"]
            if f.get("nullable") is not None:
                field["nullable"] = f["nullable"]
            schema_fields.append(field)
        descriptor = {
            "name": res["name"],
            "path": f"{res['name']}.csv",
            "profile": "tabular-data-resource",
            "format": "csv",
            "encoding": "utf-8",
            "mediatype": "text/csv",
            "schema": {
                "fields": schema_fields,
                "primaryKey": res["primaryKey"],
                "foreignKeys": res.get("foreignKeys", []),
                "missingValues": [""],
            },
        }
        resources.append(descriptor)
    return {
        "profile": "data-package",
        "name": package_name,
        "title": title,
        "created": "2026-12-08",
        "sources": [{"title": "GSB1109-PERSONAL-62294 workorder.json", "path": "../workorder.json"}],
        "resources": resources,
    }


def write_package(dir_path, wo, resource_rows, package_name, title):
    """resource_rows: {resource_name: [effective_row_dict, ...]}（顺序即写入顺序）。"""
    dir_path.mkdir(parents=True, exist_ok=True)
    for name, rows in resource_rows.items():
        res = wo_resources(wo)[name]
        header = [f["name"] for f in res["fields"]]
        with open(dir_path / f"{name}.csv", "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\r\n")
            writer.writerow(header)
            for row in rows:
                writer.writerow([_csv_value(row.get(col)) for col in header])
    names = list(resource_rows.keys())
    with open(dir_path / "datapackage.json", "w", encoding="utf-8") as handle:
        json.dump(datapackage_descriptor(wo, package_name, title, names), handle,
                  ensure_ascii=False, indent=2)
        handle.write("\n")


def _csv_value(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def write_source_package(wo):
    resource_rows = {}
    for name in wo["resource_order"]:
        resource_rows[name] = [dict(row) for row in wo_resources(wo)[name]["rows"]]
    write_package(SRC_DIR, wo, resource_rows, "gsb62294-source-ingestion-package",
                  "DataFlows 入仓原包（工单描述的原始资源与实际行）")


# ---------------------------------------------------------------- 主交付物

def emit_main_delivery(wo, result_s6):
    best = result_s6["best"]
    port_packages = {}
    manifest_ports = {}
    for ev in best["ports"]:
        pid = ev["port_id"]
        pkg_dir = DELIV_DIR / pid
        rows_by_resource = {}
        # 根行按口根顺序写出；闭包行按原行次序
        root_tokens = [tuple(t) for t in ev["root_order"]]
        included_map = {(item["resource"], item["key"]): item["row"] for item in ev["included"]}
        ordered_tokens = [t for t in root_tokens if t in included_map]
        ordered_tokens += [t for t in included_map.keys() if t not in ordered_tokens]
        for rname in wo["resource_order"]:
            tokens = [t for t in ordered_tokens if t[0] == rname]
            if not tokens:
                continue
            rows_by_resource[rname] = [included_map[t] for t in tokens]
        title = "旧口验收卷（GSB1109-PERSONAL-62294）" if pid == "old_port" else "改版口验收卷（GSB1109-PERSONAL-62294）"
        write_package(pkg_dir, wo, rows_by_resource, f"gsb62294-{pid}", title)
        port_packages[pid] = str(pkg_dir.relative_to(HERE.parent))
        nulled = []
        for cell in best["nulled_cells"]:
            rname, key, fld = cell
            if any(t[0] == rname and t[1] == key for t in ev["roots"]):
                original = next(r for r in wo_resources(wo)[rname]["rows"]
                                if r[wo_resources(wo)[rname]["primaryKey"][0]] == key)
                grant = next(g for g in wo["null_grants"] if g["cell"] == cell)
                nulled.append({
                    "resource": rname, "key": key, "column": fld,
                    "original_value": original.get(fld),
                    "delivered_value": None,
                    "authorization_id": grant["authorization_id"],
                    "change_fee": grant["fee"],
                    "applies_in_this_port": True,
                })
        delivered_rows = []
        for item in ev["included"]:
            rname, key = item["resource"], item["key"]
            is_root = any(t[0] == rname and t[1] == key for t in ev["roots"])
            delivered_rows.append({
                "resource": rname,
                "origin_resource": rname,
                "origin_key": key,
                "key_field": wo_resources(wo)[rname]["primaryKey"][0],
                "role": "mandatory_root" if is_root else "closed_reference_row",
                "delivery_fee_once": row_fee(wo, wo_resources(wo), rname, key),
                "package_path": f"{pid}/{rname}.csv",
            })
        manifest_ports[pid] = {
            "label": ev["label"],
            "package_dir": str(pkg_dir.relative_to(HERE.parent)),
            "roots": ev["roots"],
            "resource_row_counts_final": ev["counts"],
            "quotas": ev["quotas"],
            "quota_usage": {r: {"limit": q, "used": ev["counts"].get(r, 0)} for r, q in ev["quotas"].items()},
            "delivered_rows": delivered_rows,
            "actually_nulled_columns": nulled,
            "reference_edges": ev["edges"],
        }

    ledger = []
    for cell in best["nulled_cells"]:
        grant = next(g for g in wo["null_grants"] if g["cell"] == cell)
        ledger.append({"kind": "null_change", "authorization_id": grant["authorization_id"],
                       "resource": cell[0], "key": cell[1], "column": cell[2],
                       "fee": grant["fee"], "billed_times": 1,
                       "note": "同一源字段的一次正式空值决定，跨口一致"})
    for item in best["global_rows"]:
        rname, key = item["resource"], item["key"]
        shipped = [ev["port_id"] for ev in best["ports"]
                   if any(i["resource"] == rname and i["key"] == key for i in ev["included"])]
        ledger.append({"kind": "original_row_delivery", "resource": rname, "key": key,
                       "fee": row_fee(wo, wo_resources(wo), rname, key), "billed_times": 1,
                       "shipped_to_ports": shipped})
    manifest = {
        "task_id": wo["task_id"],
        "deliverable": "两个接收口各一卷 DataFlows Data Package；由 gsb62294/solve.py 按最小费用合法交法生成",
        "optimization": {
            "objective": "所有口合法交付的全批总费用（原行费跨口去重 + 授权空值改动费按源单元格计一次）",
            "minimum_cost": best["cost"],
            "change_fee_total": best["change_fee"],
            "row_fee_total": best["row_fee"],
            "tie_break": wo["fee_rules"]["tie_break"],
            "chosen_decisions": best["decision"],
        },
        "cross_port_consistency": [
            {"source_cell": "qc_order.A.dict_ref", "formal_decision": "set_real_null",
             "authorization_id": "WO-NULL-A", "identical_row_in_ports": ["old_port", "new_port"],
             "note": "A 是两个口共同发送的同一原行；旧口因 D 额度被 C->D8 占满而必须清空，"
                     "按一致性规则改版口的 A 执行同一决定，两份成品中 A 行逐列相同。"},
            {"source_cell": "qc_order.B.dict_ref", "formal_decision": "set_real_null",
             "authorization_id": "WO-NULL-B", "identical_row_in_ports": ["new_port"],
             "note": "B 仅发改版口；全批费用比较：置空改动费 3 < 保 D7 的边际原行费 4"
                     "（D7 闭包所需单位 U 已由旧口 D8 链闭包且原行费只计一次），故取置空。"},
        ],
        "ports": manifest_ports,
        "fee_ledger": ledger,
        "not_transmitted": {
            "legacy_D": "同名旧资源（字符串键 \"7\"）类型/schema 均不匹配，且不在任何口的查询许可内，不传入对方。",
            "D7": "最优交法中 A、B 均置空，D7 不被任何保留边引用，故不入任何卷。",
            "M": "诊断场景 S3 的缺行单，不属于 S6 任一口根行，保持原包原样、不外发。",
        },
    }
    with open(DELIV_DIR / "delivery_manifest.json", "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return manifest


# ---------------------------------------------------------------- 报告

def render_report(wo, results, manifest):
    by_id = {r["scenario_id"]: r for r in results}
    s1, s2, s3, s4, s5, s6, s7 = (by_id[f"S{i}_{name}"] for i, name in [
        (1, "base"), (2, "unit_revoked"), (3, "missing_target"),
        (4, "quota_D1"), (5, "quota_A_grant_revoked"), (6, "two_ports"),
        (7, "two_ports_newA_locked")])
    b6 = s6["best"]
    lines = []
    add = lines.append
    add(f"# GSB1109-PERSONAL-62294 复核行交付分析报告\n")
    add("> 依据 `gsb62294/workorder.json` 编码的工单事实，由 `gsb62294/solve.py` 枚举求解并生成；"
        "数据包用本机工作区 DataFlows 0.5.12（`verify_with_flow.py`）分开重开复核。\n")

    add("## 1. 费用模型与类型纪律\n")
    add("- 授权清空：`qc_order` 的 `dict_ref` 外键单元格每处改动费 **3**，置为 CSV 空值 → schema integer 经 DataFlows 转型为真实 `null`。")
    add("- 原行交付费：真实字典 `D` 第 7 项 **4**、第 8 项按同表行费 **4**；单位 `unit#1` **1**；必交根行不计增量费用（与题面“共费 5=4+1”一致）。")
    add("- 去重与共享：同一目标被多条获批原行参考只交一行、收一次费；同一原行发两个口，原资料费全批只计一次，但在每个口卷内各占一个真实行名额。")
    add("- 类型纪律：`qc_order.dict_ref`（integer）经 schema 声明只引用 `D.id`（integer）；旧资源 `legacy_D` 虽别名同为 `D`，其键 `code` 是 string、行值为字符串 `\"7\"`，且不在该 FK 的引用目标中，任何情况下都不能顶替 D7。")
    add("- 合法条件：每条保留的非空外键必须在同一口卷内闭包到许可资源中的真实目标；被交目标自身的外键继续核对；配额按该资源最终实际入包原行数计；跨口同一源字段的空值决定必须一致。\n")

    add("## 2. 场景一：A、B 同引 D7 的基础整包\n")
    add("候选决定费用（全批）：\n")
    add("| A 决定 | B 决定 | 闭包交付行 | 改动费 | 原行费 | 总费用 | 合法 |")
    add("|---|---|---|---:|---:|---:|---|")
    label = {("keep", "keep"): ("保 D7", "保 D7"), ("null", "keep"): ("置空", "保 D7"),
             ("keep", "null"): ("保 D7", "置空"), ("null", "null"): ("置空", "置空")}
    for p in s1["all_plans"]:
        da = p["decision"]["qc_order|A|dict_ref"]
        db = p["decision"]["qc_order|B|dict_ref"]
        la, lb = label[(("null" if da else "keep"), ("null" if db else "keep"))]
        kept = [name for name, bit in (("A", da), ("B", db)) if not bit]
        closure = "仅根行 A、B（两列真实 null）" if not kept else f"根行 A、B + D[7] + unit[1]（由 {'、'.join(kept)} 保留引用触发共享闭包）"
        add(f"| {la} | {lb} | {closure} | {p['change_fee']} | {p['row_fee']} | **{p['cost']}** | {'是' if p['feasible'] else '否'} |")
    add("")
    add(f"**最优：A、B 均保持原值 `dict_ref=7`，交付 `D[7]`（费 4）与其不可清空单位外键闭包 `unit[1]`（费 1），总费 {s1['best']['cost']}。**")
    add("单看一张工单时清空（3）比保 D7+U（5）便宜；但 A、B 共享同一 D7 后，两处置空共 6，而共享闭包仅 5，故整包应交 D7 与单位、A/B 不动。")
    add("旧 `legacy_D` 的字符串 `7` 因资源与类型双重不符被排除。\n")

    add("## 3. 分支：单位行授权被撤\n")
    add(f"求解结果：{('可行，最优为 A、B 两处置空，总费 ' + str(s2['best']['cost'])) if s2['feasible'] else '不可交'}。")
    add("- `unit[1]` 被撤去交付授权后，`D.unit_id`（不可清空）无法合法闭包；交 D7 即断引用或越权。")
    add("- 因此只能对 A、B 的 `dict_ref` 各用一次特别清空授权：`A.dict_ref→null`、`B.dict_ref→null`，费用 3+3=**6**，包内只留两行根行且列为真实 null。\n")

    add("## 4. 分支：不可清空且找不到目标的必交单 M\n")
    path = s3["diagnostics"]["paths"][0]["path_text"]
    add(f"- 真实外键路径：`{path}`")
    add("- 该边由 schema 声明且源值类型正确（integer 9），但 `D` 中不存在 `id=9` 的行；M 又无清空授权。")
    add("- 处置：判定该批不可交，给出上述路径；**不生成、不发送任何断引用副本**（S3 不产出成品包）。\n")

    add("## 5. 正式核验包：D 表一行额度 + D8 + C\n")
    add("配置：单台接收，`D` 资源最终实际入包原行数 ≤ 1；新增 `D[8]`；必交 C 的 `dict_ref=8` 为不可清空真实引用；A、B 仍引 D7 且各有清空授权。\n")
    add("联合约束枚举结果：\n")
    add("| A | B | 各方案总费 | 合法性/额度 |")
    add("|---|---|---:|---|")
    for p in s4["all_plans"]:
        da = "置空" if p["decision"]["qc_order|A|dict_ref"] else "保 D7"
        db = "置空" if p["decision"]["qc_order|B|dict_ref"] else "保 D7"
        add(f"| {da} | {db} | {p['cost']} | {'合法（最优）' if s4['best'] and p['cost']==s4['best']['cost'] and p['feasible'] else ('合法' if p['feasible'] else 'D 额度超限/断链')} |")
    add("")
    add(f"**最优合法交法：C 保 `dict_ref=8` 锁定 D8 并闭包同一单位 U；A、B 依法各置空（3+3）；交付 D8（4）+ U（1）。总费 {s4['best']['cost']}。**")
    add("关键方法：额度与空值决定必须联合求解。若先按无额度最小闭包选完（A/B 保 D7、C 锁 D8，D 共两行、费 9），再“裁一条 D”凑一行配额：")
    add("- 裁 D7 → `A.dict_ref=7`、`B.dict_ref=7` 全部悬空；裁 D8 → `C.dict_ref=8` 悬空。两种裁法都留下真实断引用，违规。\n")
    add("### 5.1 若 A 的空值许可已撤\n")
    add("求解器对 S5 枚举不到任何合法方案（`feasible=false`）。两条挡住同一 D 额度的真实引用链：\n")
    for ch in s5["diagnostics"]["chains"]:
        add(f"- **{ch['name']}**：`{ch['path_text']}`")
    add("- 链 A 要求 D7 占 D 唯一行名额；链 C 要求 D8 占同一名额；两链下游共用 `unit[1]`（只交一次、不占 D 名额），无法化解 D 表 1 行限制。结论：该配置不可交，需工单增加 D 额度或恢复 A 的清空授权。\n")

    add("## 6. 主交付：旧口 + 改版口双卷联合（S6）\n")
    add("根行与额度：旧口卷根行 `[A, C]`（C 不可清空锁 D8），D 额度 1；改版口卷根行 `[A, B]`，D 额度 1；同一源单元格的空值决定跨口唯一。\n")
    add("四个全局决定方案（A、B 为共享变量）：\n")
    add("| A 决定（两口一致） | B 决定（仅新口） | 旧口闭包 | 新口闭包 | 改动费 | 原行费 | 全批总费 | 结论 |")
    add("|---|---|---|---|---:|---:|---:|---|")
    plan_desc = {
        "null/null": ("A 置空", "B 置空", "C→D8→U（D=1）", "无根外键（D=0）", "合法最优"),
        "null/keep": ("A 置空", "B 保 D7", "C→D8→U（D=1）", "B→D7→U（D=1，U 双口各占一行、费一次）", "合法但更贵"),
        "keep/null": ("A 保 D7", "B 置空", "A→D7 与 C→D8 需 D=2，超限", "D=0", "旧口额度违规"),
        "keep/keep": ("A 保 D7", "B 保 D7", "D7+D8 需 D=2，超限", "A/B→D7（D=1）", "旧口额度违规"),
    }
    for p in s6["all_plans"]:
        da = "null" if p["decision"]["qc_order|A|dict_ref"] else "keep"
        db = "null" if p["decision"]["qc_order|B|dict_ref"] else "keep"
        desc = plan_desc[f"{da}/{db}"]
        add(f"| {desc[0]} | {desc[1]} | {desc[2]} | {desc[3]} | {p['change_fee']} | {p['row_fee']} | **{p['cost']}** | {desc[4]} |")
    add("")
    add(f"**择费最少的合法交法：A、B 的 `dict_ref` 均置真实 null；全批最小费用 = {b6['cost']}（空值改动 3+3=6；原行 D8=4、U=1）。**")
    add("B 的关键边际比较（真实全批费用，原资料费跨口只计一次）：")
    add("- B 置空：改动费 **3**，且新口不再需要 D7；U 已由旧口 `C→D8→U` 闭包交付，与 B 无关。")
    add("- B 保 D7：新增原行 D7 交付费 **4**（U 的 1 已在旧口闭包中且全批只计一次，属沉没共享）；3 < 4，故置空更省 1。")
    add("- 对照：改版口单独求解时，保 D7+U（5）比 A/B 两空（6）便宜；联合发件后共享 U 改变了 B 的边际成本，结论翻转为 B 置空。这正是“按真实全批费用取更省”。")
    add("- 并列规则未触发（最优唯一，费用 11；次优 12）；若出现同费，求解器按 `资源次序→原行次序→字段次序` 的 `tie_key` 取最前。\n")
    add("成品卷内容（实际入包原行数即额度口径）：\n")
    for pid, port in manifest["ports"].items():
        add(f"- **{port['label']}** `{port['package_dir']}`：")
        add(f"  - 根行顺序：{', '.join(f'{r}[{k}]' for r, k in port['roots'])}")
        add(f"  - 最终资源行数：{json.dumps(port['resource_row_counts_final'], ensure_ascii=False)}；额度使用："
            + ", ".join(f"{r} {u['used']}/{u['limit']}" for r, u in port["quota_usage"].items()) or "无额度限制")
        nulls = "; ".join(f"{n['resource']}[{n['key']}].{n['column']} 原值 {n['original_value']}→null（{n['authorization_id']}，费 {n['change_fee']}）"
                          for n in port["actually_nulled_columns"]) or "无置空列"
        add(f"  - 实际置空原列：{nulls}")
        refs = [e for e in port["reference_edges"] if e["status"] in ("ok", "real_null")]
        add(f"  - 卷内外键边：" + ("；".join(
            f"{e['from']['resource']}[{e['from']['key']}].{e['from']['field']}="
            f"{'NULL' if e['status']=='real_null' else e['to']['key']} -> "
            f"{e['reference']['resource']}" + (f"[{e['to']['key']}]" if e.get('to') else '')
            for e in refs) or "无"))
    add("")
    add("跨口一致性：共同原行 A 在 `old_port/qc_order.csv` 与 `new_port/qc_order.csv` 中逐列相同（`order_id=A, dict_ref=` 空 → 重载为 `None`）；"
        "清空决定只在台账中计一次改动费。旧口真正被引用的资源是 `D`（D8）与 `unit`（U）；改版口最优卷内没有任何非空外键边，故不包含 D/unit 行。\n")

    add("## 7. 分支：若改版口的 A 也锁成不可清空（S7）\n")
    conflict = s7["diagnostics"]["conflicts"][0]
    add("求解器枚举 4 个全局方案后无合法解（`feasible=false`）。按工单要求给出冲突要素：\n")
    a1 = conflict["authorization_1"]; a2 = conflict["authorization_2"]
    add(f"- **同一源字段的两张授权**：`{conflict['source_cell'][0]}[{conflict['source_cell'][1]}].{conflict['source_cell'][2]}`")
    add(f"  - 授权一 `{a1['authorization_id']}`：{a1['meaning']}（改动费 {a1['fee']}）")
    add(f"  - 授权二 `{a2['authorization_id']}`：{a2['meaning']}")
    add(f"- **旧口强制路径**：`{conflict['forcing_path_old_port']['path_text']}`")
    add(f"- 额度事实：{conflict['quota_fact']}")
    add(f"- 一致性约束：{conflict['consistency_rule']}")
    add(f"- 结论：{conflict['resolution']}")
    solo = s7["diagnostics"]["per_port_feasible_alone"]
    add(f"- 旁证：两口各自单独都可行——旧口 A 置空时 `feasible={solo['old_port_with_A_null']['feasible']}`（行数 {json.dumps(solo['old_port_with_A_null']['counts'], ensure_ascii=False)}）；"
        f"改版口 A 锁保 D7、B 置空时 `feasible={solo['new_port_locked_A_keep_B_null']['feasible']}`（行数 {json.dumps(solo['new_port_locked_A_keep_B_null']['counts'], ensure_ascii=False)}）。"
        "矛盾只来自“同一源行跨口必须一致”叠加旧口额度，而非任一口单独不可行。\n")

    add("## 8. 交付物与复现\n")
    add("- `gsb62294/workorder.json`：结构化工单（schema/原行/费用/授权/额度/端口/全部场景）。")
    add("- `gsb62294/source_package/`：由工单原行生成的原 DataFlows 入仓包（含类型陷阱 `legacy_D` 字符串 7 与诊断行 M=9）。")
    add("- `gsb62294/deliverables/old_port/`、`gsb62294/deliverables/new_port/`：两个成品卷（`datapackage.json` + CSV，schema 含类型与外键）。")
    add("- `gsb62294/deliverables/delivery_manifest.json`：每个交付行的原资源与键、角色、费用、实际置空原列、费用台账、跨口一致性。")
    add("- `gsb62294/reports/analysis.json`：七场景完整枚举与诊断（路径/链/冲突的机器可读结果）。")
    add("- `gsb62294/verify_with_flow.py`：用本机工作区原 Flow（`Flow(load(...), validate())` 与 `dump_to_path` 重转存）分开复核两个成品，并做外键闭包与跨口一致性审计，产出 `reports/reference_map.md` / `reference_map.json`。")
    add("- 复现：`cd gsb62294 && ../.venv/bin/python solve.py && ../.venv/bin/python verify_with_flow.py`（或 `./run_all.sh`）。")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 自检断言

def self_checks(results, manifest):
    by_id = {r["scenario_id"]: r for r in results}
    def best_cost(sid):
        return by_id[sid]["best"]["cost"] if by_id[sid]["best"] else None
    assert by_id["S1_base"]["feasible"]
    assert best_cost("S1_base") == 5, best_cost("S1_base")
    b1 = by_id["S1_base"]["best"]
    assert b1["decision"]["qc_order|A|dict_ref"] is False
    assert b1["decision"]["qc_order|B|dict_ref"] is False
    assert {(i["resource"], i["key"]) for i in b1["global_rows"]} == {("qc_order", "A"), ("qc_order", "B"), ("D", 7), ("unit", 1)}

    assert by_id["S2_unit_revoked"]["feasible"]
    assert best_cost("S2_unit_revoked") == 6
    b2 = by_id["S2_unit_revoked"]["best"]
    assert b2["decision"]["qc_order|A|dict_ref"] is True
    assert b2["decision"]["qc_order|B|dict_ref"] is True

    assert not by_id["S3_missing_target"]["feasible"]
    path3 = by_id["S3_missing_target"]["diagnostics"]["paths"][0]["path_text"]
    assert "qc_order[M].dict_ref" in path3 and "D" in path3 and "9" in path3 and "缺行" in path3

    assert by_id["S4_quota_D1"]["feasible"]
    assert best_cost("S4_quota_D1") == 11
    b4 = by_id["S4_quota_D1"]["best"]
    assert b4["decision"]["qc_order|A|dict_ref"] is True
    assert b4["decision"]["qc_order|B|dict_ref"] is True
    assert b4["decision"]["qc_order|C|dict_ref"] is False if "qc_order|C|dict_ref" in b4["decision"] else True
    assert {(i["resource"], i["key"]) for i in b4["global_rows"]} == {("qc_order", "A"), ("qc_order", "B"), ("qc_order", "C"), ("D", 8), ("unit", 1)}
    old_ev = b4["ports"][0]
    assert old_ev["counts"]["D"] == 1

    assert not by_id["S5_quota_A_grant_revoked"]["feasible"]
    chains5 = by_id["S5_quota_A_grant_revoked"]["diagnostics"]["chains"]
    assert len(chains5) == 2 and all("path_text" in c for c in chains5)

    assert by_id["S6_two_ports"]["feasible"]
    assert best_cost("S6_two_ports") == 11
    b6 = by_id["S6_two_ports"]["best"]
    assert b6["decision"]["qc_order|A|dict_ref"] is True
    assert b6["decision"]["qc_order|B|dict_ref"] is True
    assert b6["change_fee"] == 6 and b6["row_fee"] == 5
    ports = {ev["port_id"]: ev for ev in b6["ports"]}
    assert ports["old_port"]["counts"] == {"qc_order": 2, "D": 1, "unit": 1}
    assert ports["new_port"]["counts"] == {"qc_order": 2}
    assert all(v["feasible"] for v in ports.values())

    assert not by_id["S7_two_ports_newA_locked"]["feasible"]
    conflict = by_id["S7_two_ports_newA_locked"]["diagnostics"]["conflicts"][0]
    assert conflict["authorization_1"]["authorization_id"] == "WO-NULL-A"
    assert conflict["authorization_2"]["authorization_id"] == "WO-LOCK-NEW-A"
    assert "C" in conflict["forcing_path_old_port"]["path_text"] and "D[8]" in conflict["forcing_path_old_port"]["path_text"]

    assert manifest["optimization"]["minimum_cost"] == 11
    print("[self-check] 全部场景断言通过：S1=5 / S2=6 / S3 缺路径 / S4=11 / S5 双链冲突 / S6=11(A,B 均空) / S7 授权冲突不可交")


# ---------------------------------------------------------------- main

def main():
    wo = load_workorder()
    indexes = build_indexes(wo)
    SRC_DIR.mkdir(parents=True, exist_ok=True)
    DELIV_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    write_source_package(wo)

    results = [solve_scenario(wo, indexes, scenario) for scenario in wo["scenarios"]]
    s6 = next(r for r in results if r["scenario_id"] == "S6_two_ports")
    assert s6["feasible"], "主交付场景 S6 必须存在合法最优解"
    manifest = emit_main_delivery(wo, s6)

    with open(REPORTS_DIR / "analysis.json", "w", encoding="utf-8") as handle:
        json.dump({"workorder": wo["task_id"], "results": results}, handle,
                  ensure_ascii=False, indent=2, default=str)
        handle.write("\n")

    report = render_report(wo, results, manifest)
    with open(REPORTS_DIR / "solution_report.md", "w", encoding="utf-8") as handle:
        handle.write(report)

    self_checks(results, manifest)
    print(f"[solve] 原包 -> {SRC_DIR.relative_to(HERE.parent)}")
    print(f"[solve] 成品卷 -> {DELIV_DIR / 'old_port'} 与 {DELIV_DIR / 'new_port'}")
    print(f"[solve] 清单 -> {DELIV_DIR / 'delivery_manifest.json'}")
    print(f"[solve] 报告 -> {REPORTS_DIR / 'solution_report.md'}")
    print(f"[solve] 分析 -> {REPORTS_DIR / 'analysis.json'}")


if __name__ == "__main__":
    main()
