"""GSB1109-PERSONAL-43851 本地核验入口。

运行：``.venv/bin/python gsb1109_43851/run_verification.py``

做的事：
1. 用 Red Bird 自带 ``CSVFileRepo`` 复现旧仓粗筛（含陷阱行）与既有
   ``filter_by`` / ``.limit()`` / 切片分页用法；
2. 用新增的 ``JSONLinesRepo`` 与自带 ``JSONDirectoryRepo`` 核新仓；
3. 用状态感知的 ``StateAwareCSVRepo`` / ``StateAwareJSONLRepo`` 经同一个
   ``filter_by(...)`` 返回 ``TemplateResult`` 的方式执行精确口径
   「缺值(MISSING/NULL) 或 = B-07-03」+ 地区=华东，取前三行；
4. 两边按 transfer_id 对齐核集合与顺序；
5. 做 CSV<->JSONL 四态无损转写往返，并校验原件哈希不变；
6. 产出 ``VERIFICATION_REPORT.md`` 与 ``out/verification_result.json``，
   任何不变量失败则以非零码退出。
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from audit import (  # noqa: E402
    BLANK, CSV_HEADERS, DATA_DIR, HERE as TASK_DIR, MISSING, NEW_JSON_DIR,
    NEW_JSONL, NULL, NULL_MARKER, OLD_CSV, OLD_HEADERS, OUT_DIR, PAGE_SIZE,
    TARGET_BIN, TARGET_REGION, LOC, LocationMissingOrEqual, StateAwareCSVRepo,
    StateAwareJSONLRepo, canonical_jsonl_objects, csv_records_to_jsonl,
    file_sha256, ids, jsonl_records_to_csv, paginate, precise_ordered,
    read_csv_raw, read_json_dir_raw, read_jsonl_raw,
)
from redbird.base import BaseResult  # noqa: E402
from redbird.repos import CSVFileRepo, JSONDirectoryRepo, JSONLinesRepo  # noqa: E402
from redbird.oper import in_  # noqa: E402

CHECKS: List[Dict[str, Any]] = []
EVIDENCE: Dict[str, Any] = {}


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def md_table(headers: List[str], rows: List[List[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        out.append("| " + " | ".join(str(cell).replace("\n", " ") for cell in row) + " |")
    return "\n".join(out)


def item_ids(items: List[Dict[str, Any]]) -> List[str]:
    return [item["transfer_id"] for item in items]


def state_of(records, tid: str) -> str:
    for rec in records:
        if rec.transfer_id == tid:
            return rec.state
    raise KeyError(tid)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    hash_before = {p.name: file_sha256(p) for p in [OLD_CSV, NEW_JSONL]}
    hash_dir_before = {p.name: file_sha256(p) for p in sorted(NEW_JSON_DIR.glob("*.json"))}

    # ---- 0. 原始解析与四态覆盖 -------------------------------------------------
    csv_raw = read_csv_raw()
    jsonl_raw = read_jsonl_raw()
    jdir_raw = read_json_dir_raw()

    csv_state_counts = {s: sum(1 for r in csv_raw if r.state == s) for s in
                        (MISSING, BLANK, NULL, LOC)}
    json_state_counts = {s: sum(1 for r in jsonl_raw if r.state == s) for s in
                         (MISSING, BLANK, NULL, LOC)}
    EVIDENCE["state_counts"] = {"csv": csv_state_counts, "jsonl": json_state_counts}
    check("CSV 原件含物理缺列(MISSING)与空串(BLANK)两类约定表示",
          csv_state_counts[MISSING] >= 3 and csv_state_counts[BLANK] >= 2,
          f"counts={csv_state_counts}")
    check("JSONL 同一组业务键下四态齐全（缺键/null/空串/普通库位）",
          all(json_state_counts[s] >= 1 for s in (MISSING, BLANK, NULL, LOC)),
          f"counts={json_state_counts}")

    # ---- 1. 旧仓 stock CSVFileRepo：历史粗筛原样复现 ---------------------------
    stock_csv = CSVFileRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    coarse_kwargs = dict(region=TARGET_REGION, location=in_([None, TARGET_BIN]))
    coarse_result = stock_csv.filter_by(**coarse_kwargs)
    coarse_all = coarse_result.all()
    coarse_ids = item_ids(coarse_all)
    coarse_page1_api = item_ids(coarse_result.limit(PAGE_SIZE))
    coarse_page1_slice = item_ids(coarse_all[:PAGE_SIZE])
    csv_none_ids = item_ids(stock_csv.filter_by(region=TARGET_REGION, location=None).all())
    csv_bin_ids = item_ids(stock_csv.filter_by(region=TARGET_REGION, location=TARGET_BIN).all())

    EVIDENCE["csv_stock"] = {
        "coarse_query": "filter_by(region='华东', location=in_([None, 'B-07-03']))",
        "coarse_all_ids": coarse_ids,
        "coarse_page1_limit3": coarse_page1_api,
        "filter_location_none_ids": csv_none_ids,
        "filter_location_bin_ids": csv_bin_ids,
    }

    check("旧仓粗筛完整命中序列与设计一致",
          coarse_ids == ["DB-43851-001", "DB-43851-002", "DB-43851-003",
                         "DB-43851-004", "DB-43851-006", "DB-43851-009",
                         "DB-43851-011"],
          str(coarse_ids))
    check("旧仓粗筛 .limit(3) 与 .all()[:3] 同页（现有分页方式可用）",
          coarse_page1_api == coarse_page1_slice ==
          ["DB-43851-001", "DB-43851-002", "DB-43851-003"],
          f"limit={coarse_page1_api} slice={coarse_page1_slice}")
    check("陷阱行 DB-43851-003（华东/空白空串）被旧仓粗筛拿到",
          "DB-43851-003" in coarse_page1_api and state_of(csv_raw, "DB-43851-003") == BLANK,
          "stock item 中 location 已被 csv.py:156 归一成 None")
    check("旧仓 filter_by(location=None) 把空白行 003/009 也计入",
          set(["DB-43851-003", "DB-43851-009"]).issubset(set(csv_none_ids)),
          str(csv_none_ids))

    # 旧表头配置旁证：repo 仍只登记旧 8 列时，后补列落入 DictReader 的 None restkey
    legacy_header_repo = CSVFileRepo(filename=OLD_CSV, fieldnames=OLD_HEADERS)
    legacy_header_items = legacy_header_repo.filter_by().all()
    restkey_rows = [it for it in legacy_header_items if None in it]
    EVIDENCE["csv_old_header_config"] = {
        "configured_fieldnames": OLD_HEADERS,
        "rows_with_None_restkey": [{"transfer_id": it.get("transfer_id"), "rest": it.get(None)}
                                   for it in restkey_rows],
    }
    check("若 CSV 仓仍用旧表头配置，后补 location 列被藏进 None restkey",
          any(it.get("transfer_id") == "DB-43851-002" and it.get(None) == ["B-07-03"]
              for it in legacy_header_items),
          "见 redbird/repos/csv.py:142-143 与 csv.DictReader restkey 行为")

    # ---- 2. 精确口径：状态感知仓经同一个 filter_by 返回标准 Result -------------
    rule = LocationMissingOrEqual(TARGET_BIN)
    audit_csv = StateAwareCSVRepo(filename=OLD_CSV, fieldnames=CSV_HEADERS)
    precise_csv_result = audit_csv.filter_by(region=TARGET_REGION, location=rule)
    check("精确查询返回的仍是 Red Bird BaseResult/TemplateResult",
          isinstance(precise_csv_result, BaseResult),
          type(precise_csv_result).__name__)
    precise_csv_items = precise_csv_result.all()
    precise_csv_ids = item_ids(precise_csv_items)
    precise_csv_page1 = item_ids(precise_csv_result.limit(PAGE_SIZE))
    precise_csv_count = precise_csv_result.count()
    precise_csv_first = precise_csv_result.first()["transfer_id"]
    raw_csv_precise_ids = ids(precise_ordered(csv_raw))
    EVIDENCE["csv_precise"] = {
        "query": "filter_by(region='华东', location=LocationMissingOrEqual('B-07-03'))",
        "all_ids": precise_csv_ids,
        "page1_limit3": precise_csv_page1,
        "count": precise_csv_count,
        "first": precise_csv_first,
        "raw_reference_ids": raw_csv_precise_ids,
    }
    check("CSV 精确集合与原始四态参考实现完全一致",
          precise_csv_ids == raw_csv_precise_ids ==
          ["DB-43851-001", "DB-43851-002", "DB-43851-004", "DB-43851-006", "DB-43851-011"],
          str(precise_csv_ids))
    check("精确首页前三行 = 001/002/004；陷阱行 003 最终被减掉",
          precise_csv_page1 == ["DB-43851-001", "DB-43851-002", "DB-43851-004"]
          and "DB-43851-003" not in precise_csv_ids,
          str(precise_csv_page1))
    check("粗筛第 4 个命中 DB-43851-004 补入同页第 3 位",
          coarse_ids[3] == "DB-43851-004" and precise_csv_page1[2] == "DB-43851-004",
          f"coarse#4={coarse_ids[3]}")
    check("count()/first() 等既有 Result 方法可用",
          precise_csv_count == 5 and precise_csv_first == "DB-43851-001",
          f"count={precise_csv_count}, first={precise_csv_first}")

    csv_pages = [ids(paginate(precise_ordered(csv_raw), p, PAGE_SIZE)) for p in (1, 2, 3)]
    coarse_pages = [coarse_ids[(p - 1) * PAGE_SIZE:p * PAGE_SIZE] for p in (1, 2, 3)]
    EVIDENCE["csv_pages"] = {"coarse": coarse_pages, "precise": csv_pages}

    # 顺序稳定性：重复读取结果一致，且精确命中行的 line_no 严格递增（=物理行序）
    repeat_ids = item_ids(audit_csv.filter_by(region=TARGET_REGION, location=rule).all())
    precise_csv_records = precise_ordered(csv_raw)
    order_monotonic = [r.line_no for r in precise_csv_records] == sorted(
        r.line_no for r in precise_csv_records)
    check("CSV 精确分页顺序重复执行稳定且等于物理行序",
          repeat_ids == precise_csv_ids and order_monotonic,
          f"line_no 序列={[r.line_no for r in precise_csv_records]}；CSV 按文件行序读取")

    # ---- 3. 新仓 JSONL：stock JSONLinesRepo + 状态感知精确查询 ----------------
    stock_jsonl = JSONLinesRepo(filename=NEW_JSONL)
    jl_coarse = item_ids(stock_jsonl.filter_by(**coarse_kwargs).all())
    jl_none = item_ids(stock_jsonl.filter_by(region=TARGET_REGION, location=None).all())
    jl_bin = item_ids(stock_jsonl.filter_by(region=TARGET_REGION, location=TARGET_BIN).all())

    audit_jsonl = StateAwareJSONLRepo(filename=NEW_JSONL)
    precise_jl_result = audit_jsonl.filter_by(region=TARGET_REGION,
                                              location=LocationMissingOrEqual(TARGET_BIN))
    precise_jl_ids = item_ids(precise_jl_result.all())
    precise_jl_page1 = item_ids(precise_jl_result.limit(PAGE_SIZE))
    raw_jl_precise_ids = ids(precise_ordered(jsonl_raw))
    jl_pages = [ids(paginate(precise_ordered(jsonl_raw), p, PAGE_SIZE)) for p in (1, 2, 3)]

    EVIDENCE["jsonl_stock"] = {
        "coarse_in_none_bin_ids": jl_coarse,
        "filter_location_none_ids": jl_none,
        "filter_location_bin_ids": jl_bin,
    }
    EVIDENCE["jsonl_precise"] = {
        "all_ids": precise_jl_ids,
        "page1_limit3": precise_jl_page1,
        "raw_reference_ids": raw_jl_precise_ids,
        "pages": jl_pages,
    }
    check("JSONL stock filter_by(location=None) 只命中缺键+显式null（空串不再被归一）",
          jl_none == ["DB-43851-001", "DB-43851-004", "DB-43851-011", "DB-43851-013"],
          str(jl_none))
    check("JSONL stock 库位=B-07-03 + 华东 命中 002/006/016（地区限制生效）",
          jl_bin == ["DB-43851-002", "DB-43851-006", "DB-43851-016"],
          str(jl_bin))
    check("JSONL 精确集合与原始参考一致，且首页与 CSV 修正页同为 001/002/004",
          precise_jl_ids == raw_jl_precise_ids ==
          ["DB-43851-001", "DB-43851-002", "DB-43851-004", "DB-43851-006",
           "DB-43851-011", "DB-43851-013", "DB-43851-016"]
          and precise_jl_page1 == ["DB-43851-001", "DB-43851-002", "DB-43851-004"],
          f"all={precise_jl_ids} page1={precise_jl_page1}")
    check("JSONL 行序分页稳定（.limit(3) 与切片一致）",
          precise_jl_page1 == item_ids(precise_jl_result.all()[:PAGE_SIZE]),
          "")

    # ---- 4. 两边对齐：共享核心 001-012 的状态映射与精确集合 --------------------
    csv_by_id = {r.transfer_id: r for r in csv_raw}
    jl_by_id = {r.transfer_id: r for r in jsonl_raw}
    shared_ids = [r.transfer_id for r in csv_raw]  # CSV 12 行全部是共享核心
    state_map_ok = all(csv_by_id[t].state == jl_by_id[t].state for t in shared_ids)
    csv_shared_precise = ids(precise_ordered(csv_raw))
    jl_shared_records = [jl_by_id[t] for t in shared_ids]
    jl_shared_precise = ids(precise_ordered(jl_shared_records))
    check("共享 12 个业务键在 CSV/JSONL 的四态映射一一对应",
          state_map_ok,
          "MISSING<->缺键、BLANK<->空串、LOC<->同库位")
    check("同一筛选在两边共享核心上给出同序同集合（对得上的部分）",
          csv_shared_precise == jl_shared_precise ==
          ["DB-43851-001", "DB-43851-002", "DB-43851-004", "DB-43851-006", "DB-43851-011"],
          f"csv={csv_shared_precise} jsonl={jl_shared_precise}")

    # 同一粗筛表达式跨后端集合差异（共享核心）
    jl_coarse_shared = [t for t in jl_coarse if t in set(shared_ids)]
    check("同一粗筛表达式在 CSV 与 JSONL 共享核心上集合不同：差异恰为空白行 003/009",
          coarse_ids == ["DB-43851-001", "DB-43851-002", "DB-43851-003",
                         "DB-43851-004", "DB-43851-006", "DB-43851-009", "DB-43851-011"]
          and jl_coarse_shared == ["DB-43851-001", "DB-43851-002", "DB-43851-004",
                                   "DB-43851-006", "DB-43851-011"],
          f"csv_coarse={coarse_ids} jsonl_coarse_shared={jl_coarse_shared}")

    # ---- 5. 自带 JSONDirectoryRepo 旁证（一记录一文件 + 同样的空串归一） -------
    jdir_repo = JSONDirectoryRepo(path=NEW_JSON_DIR, id_field="transfer_id")
    jdir_coarse_items = jdir_repo.filter_by(**coarse_kwargs).all()
    jdir_coarse_ordered = item_ids(jdir_coarse_items)
    jdir_coarse_set = sorted(jdir_coarse_ordered)
    jdir_expected = sorted(["DB-43851-001", "DB-43851-002", "DB-43851-003",
                            "DB-43851-004", "DB-43851-006", "DB-43851-009",
                            "DB-43851-011", "DB-43851-013", "DB-43851-016"])
    EVIDENCE["json_dir_stock"] = {
        "glob_return_order_ids": jdir_coarse_ordered,
        "sorted_set": jdir_coarse_set,
        "expected_coerced_set": jdir_expected,
    }
    check("自带 JSONDirectoryRepo 粗筛同样把空白空串归一成 None（多拿 003/009）",
          jdir_coarse_set == jdir_expected,
          f"实际(排序后)={jdir_coarse_set}；glob 原始顺序不保证")

    # ---- 6. 无损转写往返 -------------------------------------------------------
    csv_rt_path = jsonl_records_to_csv(jsonl_raw, OUT_DIR / "transfer_new_as_csv.csv")
    csv_rt_records = read_csv_raw(csv_rt_path)
    rt_objects = canonical_jsonl_objects(csv_rt_records)
    original_json_objects = [json.loads(line) for line in NEW_JSONL.read_text(encoding="utf-8").splitlines() if line.strip()]
    roundtrip_json_to_csv_ok = rt_objects == original_json_objects
    check("JSONL(四态) -> 约定 CSV(短行/空串/{{null}}标记) -> JSONL 无损往返",
          roundtrip_json_to_csv_ok,
          f"往返 {len(rt_objects)} 条；null 以 {{{{null}}}} 标记可逆")

    json_rt_path = csv_records_to_jsonl(csv_raw, OUT_DIR / "transfer_old_as_jsonl.jsonl")
    csv_to_json_objects = [json.loads(line) for line in json_rt_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    csv_canonical = canonical_jsonl_objects(csv_raw)
    csv_to_json_ok = csv_to_json_objects == csv_canonical
    check("旧 CSV(物理缺列/空串) -> JSONL(缺键/空串) 无损转写",
          csv_to_json_ok and all(
              ("location" not in obj) for obj in csv_to_json_objects if obj["transfer_id"] in
              ("DB-43851-001", "DB-43851-004", "DB-43851-007", "DB-43851-011")),
          f"转写 {len(csv_to_json_objects)} 条；短行恢复为缺键")

    # stock CSV item 视图确实丢信息的直接证据（原件仍在、可经 raw 找回）
    stock_all = {it["transfer_id"]: it for it in stock_csv.filter_by().all()}
    lossy_collapse = stock_all["DB-43851-001"]["location"] is None and \
        stock_all["DB-43851-003"]["location"] is None and \
        state_of(csv_raw, "DB-43851-001") == MISSING and \
        state_of(csv_raw, "DB-43851-003") == BLANK
    check("stock CSV item 视图把 MISSING 与 BLANK 都显示为 None（有损点定位）",
          lossy_collapse,
          "redbird/repos/csv.py:156 `None if val == '' else val`")

    # ---- 7. 原件哈希不变 + 历史调用方式兼容冒烟 --------------------------------
    hash_after = {p.name: file_sha256(p) for p in [OLD_CSV, NEW_JSONL]}
    hash_dir_after = {p.name: file_sha256(p) for p in sorted(NEW_JSON_DIR.glob("*.json"))}
    check("核验全程只读原件，CSV/JSONL/JSON 目录哈希前后一致",
          hash_before == hash_after and hash_dir_before == hash_dir_after,
          "转写产物只写入 gsb1109_43851/out/")

    smoke_path = OUT_DIR / "compat_smoke.jsonl"
    smoke_path.unlink(missing_ok=True)
    smoke_repo = JSONLinesRepo(filename=smoke_path)
    smoke_repo.add({"transfer_id": "S1", "region": TARGET_REGION, "location": "B-07-03"})
    smoke_repo.add({"transfer_id": "S2", "region": "华南", "location": ""})
    smoke_result = smoke_repo.filter_by(region=TARGET_REGION)
    smoke_repo.filter_by(transfer_id="S2").update(location="A-02-09")
    smoke_updated = smoke_repo.filter_by(transfer_id="S2").first()["location"] == "A-02-09"
    smoke_repo.filter_by(transfer_id="S2").delete()
    smoke_ok = isinstance(smoke_result, BaseResult) and \
        item_ids(smoke_result.limit(1)) == ["S1"] and \
        smoke_repo.filter_by(transfer_id="S1").first()["location"] == "B-07-03" and \
        smoke_updated and \
        item_ids(smoke_repo.filter_by().all()) == ["S1"]
    check("历史调用方方式在 JSONLinesRepo 上继续可用（filter_by 返回/limit/first/update/delete）",
          smoke_ok, str(smoke_path.name))

    # ---- 8. 汇总并写报告 -------------------------------------------------------
    failed = [c for c in CHECKS if not c["ok"]]
    EVIDENCE["checks"] = CHECKS
    EVIDENCE["summary"] = {"total": len(CHECKS), "passed": len(CHECKS) - len(failed),
                           "failed": len(failed)}
    (OUT_DIR / "verification_result.json").write_text(
        json.dumps(EVIDENCE, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    report = render_report(EVIDENCE)
    (TASK_DIR / "VERIFICATION_REPORT.md").write_text(report, encoding="utf-8")
    print(f"\n核验完成：{EVIDENCE['summary']['passed']}/{EVIDENCE['summary']['total']} 通过；"
          f"报告 -> {TASK_DIR / 'VERIFICATION_REPORT.md'}")
    return 1 if failed else 0


def render_report(ev: Dict[str, Any]) -> str:
    c = ev["csv_stock"]
    cp = ev["csv_precise"]
    jp = ev["jsonl_precise"]
    js = ev["jsonl_stock"]
    jd = ev["json_dir_stock"]
    lines: List[str] = []
    lines.append("# GSB1109-PERSONAL-43851 调拨名单迁仓筛选核验报告")
    lines.append("")
    lines.append("> 由 `gsb1109_43851/run_verification.py` 本地实跑生成；复现："
                 "`.venv/bin/python gsb1109_43851/run_verification.py`")
    lines.append("")
    s = ev["summary"]
    lines.append(f"**核验结果：{s['passed']}/{s['total']} 项通过**"
                 + ("，存在失败项！" if s["failed"] else "，全部不变量成立。"))
    lines.append("")
    lines.append("## 1. 场景与口径")
    lines.append("")
    lines.append("- 旧仓：`gsb1109_43851/data/transfer_old.csv`，表头为旧 8 列 + 后补列 "
                 "`location`，由 `redbird.repos.CSVFileRepo` 读取。")
    lines.append("- 新仓：`gsb1109_43851/data/transfer_new.jsonl`（一行一条 JSON），"
                 "由新增的 `redbird.repos.JSONLinesRepo`（Red Bird `TemplateRepo` 子类）读取；"
                 "另用 `data/transfer_new_dir/` 的一记录一文件镜像跑自带 "
                 "`redbird.repos.JSONDirectoryRepo` 旁证。")
    lines.append("- 库位四态约定：`missing_upload`=CSV 物理短行/JSON 缺键（没上传）；"
                 "`blank_empty`=CSV 空串单元格/JSON `\"\"`（库位空白）；"
                 "`explicit_null`=JSON `null`（清楚填了 null，CSV 转写标记 `{{null}}`）；"
                 "`normal_location`=普通库位（如 `B-07-03`）。")
    lines.append("- 常用筛选 `location_filter_v1`：`region == '华东'` 且 "
                 "（库位状态 ∈ {没上传, 清楚 null} 或 `location == 'B-07-03'`），按原件顺序取前三行。")
    lines.append("")
    lines.append("状态计数（CSV / JSONL）：")
    lines.append("")
    lines.append(md_table(["状态", "CSV 行数", "JSONL 行数"], [
        ["没上传 MISSING", ev["state_counts"]["csv"][MISSING], ev["state_counts"]["jsonl"][MISSING]],
        ["空白 BLANK(空串)", ev["state_counts"]["csv"][BLANK], ev["state_counts"]["jsonl"][BLANK]],
        ["清楚 null NULL", ev["state_counts"]["csv"][NULL], ev["state_counts"]["jsonl"][NULL]],
        ["普通库位 LOC", ev["state_counts"]["csv"][LOC], ev["state_counts"]["jsonl"][LOC]],
    ]))
    lines.append("")
    lines.append("## 2. 旧仓粗筛复现（历史调用方写法）")
    lines.append("")
    lines.append("历史粗筛表达式（Red Bird 现有 `filter_by` + `in_` Operation）：")
    lines.append("")
    lines.append("```python")
    lines.append("repo.filter_by(region='华东', location=in_([None, 'B-07-03'])).limit(3)")
    lines.append("```")
    lines.append("")
    lines.append(md_table(["步骤", "结果 transfer_id（按文件物理顺序）"], [
        ["粗筛全量 `all()`", ", ".join(c["coarse_all_ids"])],
        ["粗筛首页 `.limit(3)`", ", ".join(c["coarse_page1_limit3"])],
        ["`filter_by(location=None)`", ", ".join(c["filter_location_none_ids"])],
        ["`filter_by(location='B-07-03')`", ", ".join(c["filter_location_bin_ids"])],
    ]))
    lines.append("")
    lines.append("客户原来看到的第 1 页（粗筛前三行）：`DB-43851-001`、`DB-43851-002`、"
                 "`DB-43851-003`。其中 **`DB-43851-003`（第 3 行，华东，库位空白空串）"
                 "被旧仓粗筛拿到，但按精确口径最终应减掉**——stock CSV 仓在 "
                 "`redbird/repos/csv.py:156` 把所有空串归一成 `None`，与物理缺列不可区分。")
    lines.append("")
    lines.append("旧仓粗筛分页（页大小 3，`all()` 后切片，等价于既有分页方式）：")
    lines.append("")
    lines.append(md_table(["页码", "粗筛页"], [
        ["第 1 页", ", ".join(ev["csv_pages"]["coarse"][0])],
        ["第 2 页", ", ".join(ev["csv_pages"]["coarse"][1])],
        ["第 3 页", ", ".join(ev["csv_pages"]["coarse"][2])],
    ]))
    lines.append("")
    lines.append("## 3. 精确口径与同页补位")
    lines.append("")
    lines.append("状态感知仓仍走同一个 `filter_by`（返回标准 `TemplateResult`，"
                 "`.all()/.limit(3)/.count()/.first()` 不变）：")
    lines.append("")
    lines.append("```python")
    lines.append("audit_csv = StateAwareCSVRepo(filename='transfer_old.csv', fieldnames=CSV_HEADERS)")
    lines.append("page1 = audit_csv.filter_by("
                 "region='华东', location=LocationMissingOrEqual('B-07-03')).limit(3)")
    lines.append("```")
    lines.append("")
    lines.append(md_table(["后端", "精确全量（原件顺序）", "精确首页前三"], [
        ["CSV（状态感知）", ", ".join(cp["all_ids"]), ", ".join(cp["page1_limit3"])],
        ["JSONL（状态感知）", ", ".join(jp["all_ids"]), ", ".join(jp["page1_limit3"])],
    ]))
    lines.append("")
    lines.append("- 减掉的行：`DB-43851-003`（空白 `\"\"`，不属于约定的「缺值」）；"
                 "同类还有第 9 行 `DB-43851-009`。")
    lines.append("- 补在同页的行：粗筛序列第 4 个命中 **`DB-43851-004`（第 4 行，华东，"
                 "物理缺列=没上传）**，在修正后第 1 页占据第 3 位。")
    lines.append("- 修正后 CSV 分页：")
    lines.append("")
    lines.append(md_table(["页码", "CSV 精确页", "JSONL 精确页"], [
        ["第 1 页", ", ".join(ev["csv_pages"]["precise"][0]), ", ".join(jp["pages"][0])],
        ["第 2 页", ", ".join(ev["csv_pages"]["precise"][1]), ", ".join(jp["pages"][1])],
        ["第 3 页", "—", ", ".join(jp["pages"][2])],
    ]))
    lines.append("")
    lines.append("## 4. 两边核对（对得上的部分）")
    lines.append("")
    lines.append("- 共享核心 `DB-43851-001..012` 在两边的四态映射一一对应"
                 "（CSV 短行↔JSON 缺键、CSV 空字段↔JSON `\"\"`、同库位字符串）。")
    lines.append("- 同一精确筛选在共享核心上两边给出**同序同集合**："
                 f"`{', '.join(cp['all_ids'])}`（CSV 核心即全部 12 行）。")
    lines.append("- 新仓 JSONL 因不做空串归一，stock `filter_by(location=None)` 精确命中 "
                 f"`{', '.join(js['filter_location_none_ids'])}`（缺键 001/004/011 + 显式 null 013），"
                 f"`filter_by(location='B-07-03')` 命中 "
                 f"`{', '.join(js['filter_location_bin_ids'])}`；二者按行序并集即 JSONL 精确全量。")
    lines.append("- JSONL 全量比 CSV 核心多出新系统记录 `DB-43851-013`（华东显式 null）与 "
                 "`DB-43851-016`（华东新的 B-07-03），属于新仓独有的一部分数据。")
    lines.append("")
    lines.append("## 5. 不能等价下推的部分：原后端在哪里给出不同集合")
    lines.append("")
    lines.append("| 位置 | 行为 | 对集合的影响 |")
    lines.append("| --- | --- | --- |")
    lines.append("| `redbird/repos/csv.py:153-157` `CSVFileRepo.data_to_item` | "
                 "`{key: None if val == \"\" else val}`，把所有空串归一成 `None` | "
                 "空白行 003/009 与物理缺列行 001/004/011 在 item/查询层不可区分，粗筛多拿空白行 |")
    lines.append("| `redbird/repos/json.py:149-153` `JSONDirectoryRepo.data_to_item` | "
                 "同样的空串→`None` 复制逻辑 | 一记录一文件 JSON 仓跑同一粗筛也多拿 003/009（见下方旁证集合） |")
    lines.append("| `redbird/utils/query.py:30-34` `QueryMatcher.get_value` | "
                 "`KeyError` 时返回 `None` | JSON 缺键与显式 `null` 在查询求值时合并；Operation 无法仅凭 item 值区分 |")
    lines.append("| `redbird/utils/query.py:23-28` `QueryMatcher.__contains__` | "
                 "普通键走 `==`，Operation 走 `evaluate` | 下推/内存匹配都经过上述归一后的 item，四态谓词无法等价表达 |")
    lines.append("| `redbird/repos/csv.py:142-143` + `csv.py:113-121` | "
                 "`DictReader(fieldnames=get_headers())` 且首行被 `next(reader)` 跳过 | "
                 "若仓仍配旧 8 表头，后补 `location` 列的值落入 `None` restkey（见本节末探针表），筛选完全看不到新列 |")
    lines.append("| `redbird/repos/json.py:106` 与 `docs/repos/json_dir.rst` | "
                 "`path.glob('*.json')` 顺序由操作系统决定，文档明确不保证 | "
                 "JSON 目录仓分页顺序不稳定；客户关心的原顺序需靠显式行序字段或 JSONL 行序保证 |")
    lines.append("")
    lines.append("同一粗筛表达式 `region=华东 & location∈[None,'B-07-03']` 的实跑集合：")
    lines.append("")
    lines.append(md_table(["后端/读法", "命中 id（实际顺序或排序集合）"], [
        ["CSVFileRepo（stock，含空串归一）", ", ".join(c["coarse_all_ids"])],
        ["JSONLinesRepo（stock，保留空串）", ", ".join(js["coarse_in_none_bin_ids"])],
        ["JSONDirectoryRepo（stock，含空串归一）", "glob 顺序: " + ", ".join(jd["glob_return_order_ids"])],
        ["JSONDirectoryRepo 排序后集合", ", ".join(jd["sorted_set"])],
        ["状态感知精确口径（CSV/JSONL 一致首页）", ", ".join(cp["page1_limit3"])],
    ]))
    lines.append("")
    lines.append("- 共享核心上，CSV stock 粗筛与 JSONDirectory stock 粗筛集合相同且都含空白行 "
                 "`003/009`；JSONL（不做归一）的同表达式不含 `003/009`——差异根源是"
                 "**空串归一化**，不是地区条件或 `In` 操作。")
    lines.append("- 因此「缺值」的三态细分不能用现有 stock `filter_by` 谓词等价下推到 CSV / "
                 "JSONDirectory 后端；本核验包用原始解析 + 状态感知 `query_items` 修正，"
                 "并保留标准 `filter_by` 返回与分页。")
    lines.append("")
    lines.append("旧表头配置探针（仓只登记旧 8 列时）实际读到的 restkey：")
    lines.append("")
    rest_rows = ev["csv_old_header_config"]["rows_with_None_restkey"]
    lines.append(md_table(["transfer_id", "落入 None restkey 的值"], [
        [r["transfer_id"], json.dumps(r["rest"], ensure_ascii=False)] for r in rest_rows
    ]))
    lines.append("")
    lines.append("## 6. 记录原件的无损转写")
    lines.append("")
    lines.append("- 约定可逆编码：CSV 短行（末列缺字段）↔ JSON 缺键；CSV 空字段 ↔ JSON `\"\"`；"
                 f"CSV 标记 `{NULL_MARKER}` ↔ JSON `null`；普通字符串原样。数值列 "
                 "`line_no/qty` 转写时按整数还原。")
    lines.append("- 实跑往返产物：`out/transfer_new_as_csv.csv`（JSONL 16 条→约定 CSV）、"
                 "`out/transfer_old_as_jsonl.jsonl`（CSV 12 条→JSONL）。")
    lines.append("- JSONL 四态 → CSV → JSONL 往返后对象与原文件逐对象相等；"
                 "CSV → JSONL 后 001/004/007/011 恢复为缺 `location` 键。")
    lines.append("- 核验前后三份原件（CSV、JSONL、16 个 JSON 目录文件）SHA-256 全部不变；"
                 "stock 仓读取是只读的，信息损失只发生在 `data_to_item` 的内存映射层，"
                 "原件始终可经 `audit.read_csv_raw/read_jsonl_raw` 无损找回。")
    lines.append("")
    lines.append("## 7. 兼容性与复现")
    lines.append("")
    lines.append("- 未改动 `CSVFileRepo` / `JSONDirectoryRepo` 既有行为；新增 "
                 "`redbird/repos/jsonl.py::JSONLinesRepo` 并在 `redbird/repos/__init__.py` 导出，"
                 "它与其它仓一样返回 `TemplateResult`，历史调用方的 "
                 "`repo.filter_by(**kwargs).all()/.first()/.count()/.limit(n)` 与 "
                 "`all()[offset:offset+size]` 分页方式原样可用（见 `test_gsb1109_43851.py`）。")
    lines.append("- 复现核验：`.venv/bin/python gsb1109_43851/run_verification.py`")
    lines.append("- 场景不变量测试：`.venv/bin/python -m pytest gsb1109_43851/ redbird/test/repo/test_jsonl.py -q`")
    lines.append("- 重新生成夹具：`.venv/bin/python gsb1109_43851/make_fixtures.py`")
    lines.append("")
    lines.append("## 8. 检查项明细")
    lines.append("")
    lines.append(md_table(["#", "检查项", "结果", "证据/细节"], [
        [i + 1, ch["name"], "PASS" if ch["ok"] else "FAIL", ch["detail"][:180]]
        for i, ch in enumerate(ev["checks"])
    ]))
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
