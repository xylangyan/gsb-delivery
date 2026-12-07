#!/usr/bin/env python3
"""复验 GSB1109-PERSONAL-62269 交付的两份 Awkward 成品。

用两种“现有读法”重新打开产物：
  - pickle 原生读法（pickle.load，得到 ak.Array，完整保留 layout/form）；
  - JSON 读法（ak.from_json，等价于任何标准 JSON 读取方）。
随后逐条核对题面的验收陈述与决策台账，并输出 verification_report.{json,md}。
退出码 0=全部通过；非 0=存在失败项。
"""

from __future__ import annotations

import argparse
import json
import pickle
import sys
from pathlib import Path
from typing import Any

import awkward as ak


def _is_null(value: Any) -> bool:
    return value is None


def _native(value: Any) -> Any:
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            return value
    return value


def layout_tree(layout: Any, depth: int = 0, max_depth: int = 6) -> dict[str, Any]:
    node: dict[str, Any] = {"class": type(layout).__name__}
    if depth >= max_depth:
        return node
    if isinstance(layout, ak.contents.RecordArray):
        node["fields"] = list(layout.fields)
        node["contents"] = {
            field: layout_tree(layout.content(field), depth + 1, max_depth)
            for field in layout.fields
        }
    elif isinstance(layout, ak.contents.IndexedOptionArray):
        node["content"] = layout_tree(layout.content, depth + 1, max_depth)
        node["mask"] = [int(i) for i in layout.index.data] if hasattr(layout.index, "data") else None
    elif isinstance(layout, ak.contents.ListOffsetArray):
        node["content"] = layout_tree(layout.content, depth + 1, max_depth)
        node["length"] = int(layout.length)
    elif isinstance(layout, ak.contents.NumpyArray):
        node["dtype"] = str(layout.dtype)
    else:
        for attr in ("content",):
            child = getattr(layout, attr, None)
            if child is not None and hasattr(child, "layout"):
                node[attr] = layout_tree(child, depth + 1, max_depth)
    return node


def run_checks(output_dir: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def record(check_id: str, title: str, ok: bool, evidence: str = "") -> bool:
        checks.append(
            {
                "id": check_id,
                "title": title,
                "ok": bool(ok),
                "evidence": evidence,
            }
        )
        return bool(ok)

    book_pkl = output_dir / "furnace_book.pkl"
    fine_pkl = output_dir / "quality_fine.pkl"
    book_json_path = output_dir / "furnace_book.json"
    fine_json_path = output_dir / "quality_fine.json"
    decision_path = output_dir / "decision.json"
    raw_book_pkl = output_dir / "audit" / "furnace_book_raw_original.pkl"

    book = pickle.loads(book_pkl.read_bytes())
    fine = pickle.loads(fine_pkl.read_bytes())
    book_json_arr = ak.from_json(book_json_path.read_text(encoding="utf-8"))
    fine_json_arr = ak.from_json(fine_json_path.read_text(encoding="utf-8"))
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    raw_book = pickle.loads(raw_book_pkl.read_bytes())

    record(
        "REREAD_PICKLE_JSON",
        "两份成品均可被 pickle 与 ak.from_json 两种现有读法复验且内容一致",
        ak.to_list(book_json_arr) == ak.to_list(book)
        and ak.to_list(fine_json_arr) == ak.to_list(fine),
        f"book={ak.type(book)}; fine={ak.type(fine)}",
    )

    try:
        import pyarrow  # noqa: F401

        book_parquet = output_dir / "furnace_book.parquet"
        fine_parquet = output_dir / "quality_fine.parquet"
        if book_parquet.exists() and fine_parquet.exists():
            book_pq = ak.from_parquet(book_parquet)
            fine_pq = ak.from_parquet(fine_parquet)
            record(
                "REREAD_PARQUET",
                "两份成品的 Parquet 读法(ak.from_parquet/pyarrow)往返一致",
                ak.to_list(book_pq) == ak.to_list(book)
                and ak.to_list(fine_pq) == ak.to_list(fine),
                f"book parquet type={ak.type(book_pq)}; fine parquet type={ak.type(fine_pq)}",
            )
    except ImportError:
        print("[verify] pyarrow 不可用，跳过 Parquet 复验（pickle/JSON 检查仍有效）")

    book_layout = book.layout
    fine_layout = fine.layout
    record(
        "LEVEL_BOOK_FURNACE_RECORD",
        "炉册是 depth_limit=1 的炉级 RecordArray，字段为整段 X/Y 原列",
        isinstance(book_layout, ak.contents.RecordArray)
        and list(book_layout.fields) == ["furnace_id", "X", "Y"],
        f"layout={type(book_layout).__name__}, fields={list(book_layout.fields)}; type={ak.type(book)}",
    )
    record(
        "LEVEL_FINE_POINT_RECORD",
        "细件外层为炉槽 option[var * point-record]，点记录为 {X,Y} 且缺项在 record 外",
        isinstance(fine_layout, ak.contents.IndexedOptionArray)
        and isinstance(fine_layout.content, ak.contents.ListOffsetArray)
        and isinstance(fine_layout.content.content, ak.contents.IndexedOptionArray)
        and isinstance(fine_layout.content.content.content, ak.contents.RecordArray)
        and list(fine_layout.content.content.content.fields) == ["X", "Y"],
        f"type={ak.type(fine)}",
    )

    book_list = ak.to_list(book)
    fine_list = ak.to_list(fine)

    record(
        "BOOK_F1_X0_BACKFILLED_7",
        "中选补录后炉册第一炉 X 首点为 7（同一份批单落位，顺序长度不变）",
        book_list[0]["X"] == [7, 2],
        f"book[0]={book_list[0]}",
    )
    f1_point = fine[0][0]
    f1_pair = (_native(f1_point["X"]), _native(f1_point["Y"]))
    record(
        "FINE_F1_P0_IS_7_10",
        "细件第一炉第一个点实际为 (7,10)，为完整细件",
        f1_pair == (7, 10) and not _is_null(f1_point["X"]) and not _is_null(f1_point["Y"]),
        f"fine[0][0]=({f1_pair[0]},{f1_pair[1]})",
    )

    record(
        "BOOK_F2_X0_STILL_PENDING",
        "炉册签第二炉 X 首个值仍未确认：原位保持 null",
        book_list[1]["X"] == [None],
        f"book[1].X={book_list[1]['X']}",
    )
    record(
        "BOOK_F2_Y_30",
        "炉册第二炉仍能看 Y=30",
        book_list[1]["Y"] == [30],
        f"book[1].Y={book_list[1]['Y']}",
    )
    record(
        "FINE_F2_INPLACE_MISSING",
        "第二炉细件保一个原位缺项：长度 1、唯一点位为 record 外 None，下标未调整",
        len(fine_list[1]) == 1 and fine_list[1][0] is None,
        f"fine[1]={fine_list[1]}",
    )

    record(
        "BOOK_F3_GENUINE_EMPTY",
        "第三炉炉册保真正空列表（X=[] 且 Y=[]，区别于整路缺席）",
        book_list[2]["X"] == [] and book_list[2]["Y"] == [],
        f"book[2]={book_list[2]}",
    )
    record(
        "FINE_F3_GENUINE_EMPTY_LIST",
        "第三炉细件保真正空列表 fine[2]==[]",
        fine_list[2] == [],
        f"fine[2]={fine_list[2]}",
    )

    record(
        "BOOK_F4_Y40_X_CHANNEL_ABSENT",
        "第四炉炉册仍能看 Y=[40]，且 X 为炉级整路缺席(null 字段)而非空列表",
        book_list[3]["Y"] == [40] and book_list[3]["X"] is None,
        f"book[3]={book_list[3]}",
    )
    record(
        "FINE_F4_MISSING_FURNACE_RECORD",
        "第四炉因缺 X 一路列表，细件外层保缺炉记录 fine[3]=None，未拿别炉补位",
        fine_list[3] is None,
        f"fine[3]={fine_list[3]}",
    )

    expected_book_x_shapes = [[7, 2], [None], [], None]
    record(
        "INDICES_AND_LENGTHS_PRESERVED",
        "未删除任何缺位：4 个炉槽、各炉 X 长度/缺席形态与原炉号位置一一对应",
        [row["X"] for row in book_list] == expected_book_x_shapes
        and [len(frame) if frame is not None else None for frame in fine_list] == [2, 1, 0, None],
        f"book X={[row['X'] for row in book_list]}; fine lengths={[len(f) if f is not None else None for f in fine_list]}",
    )

    raw_book_list = ak.to_list(raw_book)
    record(
        "RAW_AUDIT_PRESERVES_ORIGINAL_PENDING",
        "审计留档的未补录炉册仍为原列：F1 X 首点待核、F2 首点待核、F3 空、F4 整路缺",
        raw_book_list[0]["X"] == [None, 2]
        and raw_book_list[1]["X"] == [None]
        and raw_book_list[2]["X"] == []
        and raw_book_list[3]["X"] is None,
        f"raw book X={[row['X'] for row in raw_book_list]}",
    )

    selected_id = decision.get("selected_order_id")
    evaluations = {item["order_id"]: item for item in decision.get("order_evaluation", [])}
    cheap_id = "ORDER-COST1-BATCH-F1F2-X0-7"
    costly_id = "ORDER-COST3-SINGLE-F1-X0-7"
    cheap_eval = evaluations.get(cheap_id, {})
    costly_eval = evaluations.get(costly_id, {})
    record(
        "DECISION_SELECTS_COST3_ORDER",
        "最低总费用可行选择为费用 3 的单炉批准单（同价编号规则已在台账声明）",
        decision.get("status") == "delivered"
        and selected_id == costly_id
        and decision.get("total_cost") == 3
        and [line["furnace_id"] + ":" + line["channel"] + "[" + str(line["position"]) + "]"
             for line in decision.get("applied_lines", [])] == ["F1:X[0]"],
        f"selected={selected_id}, cost={decision.get('total_cost')}, applied={decision.get('applied_lines')}",
    )
    record(
        "DECISION_REJECTS_COST1_BATCH",
        "费用 1 整批单因连带补第二炉 X 首点、违反仍未确认签态与原位缺项要求而判不可行",
        cheap_eval.get("feasible") is False
        and any(conflict.get("code") == "VIOLATES_SIGNED_PENDING"
                for conflict in cheap_eval.get("conflicts", []))
        and costly_eval.get("feasible") is True,
        f"cost1 conflicts={[c.get('code') for c in cheap_eval.get('conflicts', [])]}; "
        f"cost3 feasible={costly_eval.get('feasible')}",
    )

    passed = sum(1 for check in checks if check["ok"])
    report = {
        "task_id": "GSB1109-PERSONAL-62269",
        "output_dir": str(output_dir),
        "total": len(checks),
        "passed": passed,
        "failed": len(checks) - passed,
        "all_passed": passed == len(checks),
        "book_layout_tree": layout_tree(book.layout),
        "fine_layout_tree": layout_tree(fine.layout),
        "observed": {
            "furnace_book": book_list,
            "quality_fine": fine_list,
        },
        "checks": checks,
    }
    write_json = lambda path, payload: path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_json(output_dir / "verification_report.json", report)

    lines = [
        "# 复验报告 GSB1109-PERSONAL-62269",
        "",
        f"结果：**{passed}/{len(checks)} 通过**" + ("" if report["all_passed"] else "，存在失败项"),
        "",
        "| # | 检查 | 结果 | 证据 |",
        "|---|------|------|------|",
    ]
    for index, check in enumerate(checks, start=1):
        evidence = check["evidence"].replace("|", "\\|").replace("\n", " ")
        title = check["title"].replace("|", "\\|")
        lines.append(
            f"| {index} | {title} | {'PASS' if check['ok'] else 'FAIL'} | `{evidence}` |"
        )
    lines.extend(
        [
            "",
            "## 两种真正的 record 层级",
            "",
            f"- 炉册 `furnace_book.pkl`：`ak.type = {ak.type(book)}`，外层 4 条炉级 record，"
            "`X` 为 `option[var * ?int64]`（F4 炉级缺席 + 点级待核），`Y` 为 `var * int64`。",
            f"- 细件 `quality_fine.pkl`：`ak.type = {ak.type(fine)}`，外层 4 个炉槽为 "
            "`option[var * ?{X:int64,Y:int64}]`；F2 点位缺项由 `optiontype_outside_record=True` "
            "提升为 record 外 None，F4 炉槽为 None，F3 为真实空列表。",
            "",
        ]
    )
    (output_dir / "verification_report.md").write_text("\n".join(lines), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="复验两份 Awkward 成品")
    parser.add_argument("--output-dir", type=Path, default=script_dir / "output")
    args = parser.parse_args(argv)

    report = run_checks(args.output_dir)
    for check in report["checks"]:
        print(f"[{'PASS' if check['ok'] else 'FAIL'}] {check['id']} — {check['title']}")
        if not check["ok"]:
            print(f"       evidence: {check['evidence']}")
    print(f"\n{report['passed']}/{report['total']} checks passed")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
