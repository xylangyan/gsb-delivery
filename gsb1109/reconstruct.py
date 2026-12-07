# -*- coding: utf-8; -*-
"""GSB1109 重建核验入口：穷尽求解 + 真实 Cursor 复核 + 中文报告。

直接运行：

    .venv/bin/python gsb1109/reconstruct.py

会在 ``gsb1109/output.txt`` 落盘同一份报告。
"""

from __future__ import annotations

import sys
from pathlib import Path

from .contract import (
    StageStore,
    StandinClient,
    make_cursor,
    run_atomic_param_through_cursor,
)
from .historian import (
    History,
    candidate_orders,
    diagnose_conflict,
    enumerate_attempts,
    solve,
)
from .scenarios import (
    SAMPLE1,
    SAMPLE2,
    SAMPLE2_CONFLICT,
    negative_zero_check,
    prewrite_rejection_check,
    run_sample1_via_real_cursor,
)

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PATH = Path(__file__).resolve().parent / "output.txt"


def outcome_word(rowcount: int) -> str:
    if rowcount == 1:
        return "真改(1)"
    if rowcount == 0:
        return "没中(0)"
    if rowcount < 0:
        return f"失败({rowcount})"
    return f"未知({rowcount})"


def verify_history_via_cursor(history: History) -> dict[str, object]:
    """把一套候选经过的全局次序逐条送进真实 Cursor.execute 复核。"""
    store = StageStore(dict(history.initial))
    cursor, _client = make_cursor(StandinClient(store=store))
    by_pid = history.case.param_by_pid()
    observed: list[int] = []
    for pid in history.order:
        param = by_pid[pid]
        observed.append(run_atomic_param_through_cursor(cursor, param.named_row()))
    expected = [history.slot_rowcount[pid] for pid in history.order]
    return {
        "cursor_rowcounts_in_order": observed,
        "solver_rowcounts_in_order": expected,
        "match": observed == expected,
        "cursor_final_stages": store.snapshot(),
        "store_log": [
            {
                "key": item.key,
                "before": item.before,
                "after": item.after,
                "rowcount": item.rowcount,
            }
            for item in store.log
        ],
    }


def render_step_trace(history: History) -> list[str]:
    lines = ["  步  原参数槽            键  条件(旧→新)  读前阶段  写后阶段  rowcount  实际写入"]
    for step in history.steps:
        write = (
            f"键 {step.key} 行 {step.before}→{step.after}"
            if step.changed
            else f"键 {step.key} 未写（读到 {step.before}，条件旧={step.old_expected}）"
        )
        lines.append(
            f"  {step.seq:>2}  {step.batch}·槽{step.slot:<2} {step.pid:<10} "
            f"{step.key:<2} {step.old_expected}→{step.new_stage:<2}      "
            f"{str(step.before):<8}  {str(step.after):<8}  {step.rowcount:<8}  {write}"
        )
    return lines


def render_batch_ledger(history: History) -> list[str]:
    lines: list[str] = []
    case = history.case
    for batch in case.batches:
        lines.append(f"  【{batch.bid}】{batch.archive_note}")
        if batch.recorded_total is not None:
            lines.append(
                f"    档案汇总 Cursor.rowcount = {batch.recorded_total}；"
                f"本经过按现有读法算得 = {history.batch_totals[batch.bid]}"
            )
        if batch.recorded_results is not None:
            lines.append(f"    档案逐参数结果（原槽位）= {batch.recorded_results}")
        for param in batch.params:
            rc = history.slot_rowcount[param.pid]
            receipt = case.receipts.get((batch.bid, param.slot))
            receipt_note = f"；回执钉死={receipt}" if receipt is not None else ""
            lines.append(
                f"    槽{param.slot} {param.pid:<10} {param.transition:<8} "
                f"核验={outcome_word(rc)}{receipt_note}"
            )
    if case.final_stages:
        lines.append(
            f"  结束阶段：查验 {case.final_stages} / 经过推导 {history.final_stages}"
        )
    return lines


def render_sample1(sections: list[str]) -> None:
    sections.append("=" * 78)
    sections.append("样本一：固定次序，A/B 初始各候选 0 或 1")
    sections.append("=" * 78)
    solutions = solve(SAMPLE1)
    sections.append(f"穷尽求解（4 种初始赋值 × 固定次序）→ 完整有效经过 {len(solutions)} 套")
    for history in solutions:
        sections.append(f"  初始阶段：{history.initial}")
        sections.extend(render_batch_ledger(history))
        sections.append("  全局经过（固定次序，每步实际读写）：")
        sections.extend(render_step_trace(history))
        cursor_check = run_sample1_via_real_cursor(history.initial)
        sections.append(
            "  真实 Cursor.executemany 复核（两批共用同一台账）："
            f"第一批逐槽={cursor_check['batch1_results']} "
            f"rowcount={cursor_check['batch1_cursor_total']}；"
            f"第二批逐槽={cursor_check['batch2_results']} "
            f"rowcount={cursor_check['batch2_cursor_total']}；"
            f"终态={cursor_check['final']}"
        )
    rejected = [h for h in enumerate_attempts(SAMPLE1) if not h.valid]
    sections.append(f"被否决候选 {len(rejected)} 个（其余初始赋值均在总计/终态上冲突）：")
    for history in rejected:
        sections.append(
            f"  初始 {history.initial} → " + "；".join(history.violations)
        )

    neg = negative_zero_check()
    sections.append("")
    sections.append("[-2, 0] 逐参数结果批的 Cursor 读法核验：")
    sections.append(f"  档案原结果（保实际原位）= {neg['archived']}")
    sections.append(f"  真实 Cursor.executemany 原样返回槽位 rowcount = {neg['returned_positions']}")
    sections.append(f"  Cursor.rowcount 汇总 = {neg['cursor_rowcount_total']}（-2 不进累加，0 计入）")
    for slot in neg["slot_states"]:
        sections.append(
            f"  槽{slot['slot']}：rowcount={slot['rowcount']}，状态={slot['state']}"
            + (f"，error_message={slot['error_message']!r}" if slot["error_message"] else "")
            + "，不改键"
        )

    prewrite = prewrite_rejection_check()
    sections.append("")
    sections.append("写前点名校验错误（命名占位符缺键）真实驱动演示：")
    sections.append(
        f"  抛出异常={prewrite['raised']}：{prewrite['message']}；"
        f"client.sql 调用次数={prewrite['sql_calls']}；"
        f"台账快照={prewrite['store_snapshot']}（无任何键被改）"
    )


def render_sample2(sections: list[str]) -> None:
    sections.append("")
    sections.append("=" * 78)
    sections.append("样本二：R/S 两收件槽，批内有序、跨槽允许逐参数原子交错")
    sections.append("=" * 78)
    solutions = solve(SAMPLE2)
    order_count = len(candidate_orders(SAMPLE2))
    sections.append(f"合法交错次序数（两条批内链的拓扑序）= {order_count}；"
                    f"满足全部证据的完整经过 = {len(solutions)} 套")
    vectors = sorted({h.outcome_vector() for h in solutions})
    sections.append(f"全部有效经过的规范逐槽结果向量（R槽1,R槽2,S槽1,S槽2）= {vectors}")
    sections.append("结论：逐笔结果唯一确定为 R 两笔均真改、S 头一笔没中、S 后一笔真改；"
                    "不确定的只是跨槽全局交错次序。")

    for index, history in enumerate(solutions, start=1):
        sections.append("")
        sections.append(f"  ── 完整有效经过 {index}/{len(solutions)}：全局次序 "
                        f"{' → '.join(history.order)} ──")
        sections.extend(render_batch_ledger(history))
        sections.extend(render_step_trace(history))
        cursor_check = verify_history_via_cursor(history)
        sections.append(
            f"  真实 Cursor.execute 逐条复核：读数序列匹配={cursor_check['match']}；"
            f"Cursor rowcount 序列={cursor_check['cursor_rowcounts_in_order']}；"
            f"Cursor 台账终态={cursor_check['cursor_final_stages']}"
        )

    sections.append("")
    sections.append("被否决的交错次序（含两种“看似可设”的逐笔模式）：")
    for history in enumerate_attempts(SAMPLE2):
        if history.valid:
            continue
        sections.append(
            f"  次序 {' → '.join(history.order)} 向量={history.outcome_vector()} → "
            + "；".join(history.violations)
        )


def render_conflict(sections: list[str]) -> None:
    sections.append("")
    sections.append("=" * 78)
    sections.append("冲突变体：回执确认 S 槽 1（B:1→2）真改了 B")
    sections.append("=" * 78)
    diagnosis = diagnose_conflict(SAMPLE2_CONFLICT)
    sections.append(f"穷尽求解有效经过数 = {diagnosis.valid_count}（0 即不相容）")
    demanded_labels = ", ".join(
        f"{pid}={outcome_word(rc)}" for pid, rc in sorted(diagnosis.demanded.items())
    )
    sections.append(f"按回执 + S 批总计 1 算术补齐的被要求逐槽结果：{demanded_labels}")
    sections.append(
        f"凑总计所需向量 {diagnosis.demanded_vector} 在全部合法交错中可达？"
        f" {diagnosis.rescue_vector_reachable}"
    )
    sections.append(
        "全部交错实际可达的规范向量集合："
        f"{sorted(diagnosis.reachable_vectors)}"
    )
    if diagnosis.cycle:
        cycle_labels = []
        by_pid = SAMPLE2_CONFLICT.param_by_pid()
        for pid in diagnosis.cycle:
            param = by_pid.get(pid)
            cycle_labels.append(
                f"{pid}({param.transition if param else '?'})"
            )
        sections.append("卡住的原次序环（相冲的原次序集合）：")
        sections.append("  " + " → ".join(cycle_labels))
        edge_lines = [
            f"    {a} → {b}" for a, b in sorted(diagnosis.graph_edges)
        ]
        sections.append("  约束边（批内工单链 + CAS 生产者/没中依赖）：")
        sections.extend(edge_lines)
    for note in diagnosis.total_contradictions:
        sections.append(f"  总计矛盾：{note}")
    for note in diagnosis.checkpoint_contradictions:
        sections.append(f"  查验阶段矛盾：{note}")
    sections.append(
        "  唯一满足回执（S槽1=1）的自然次序 "
        f"{' → '.join(diagnosis.receipt_satisfying_orders[0]) if diagnosis.receipt_satisfying_orders else '无'} "
        "会得到 S 向量 (1,1)、S 总计 2、终态 B=2，同时违反旧总计 1 与终态 B=1。"
    )
    sections.append(
        "  裁决：不得用『让 S 的 A 没中』凑总计 1；证据组（S 头笔改 B 的回执 + "
        "S 总计 1 + 终态 A=2/B=1 + 两槽批内工单序 + R 总计 2）互不相容，"
        "无任何完整有效经过；按合同只报告相冲次序环与总计/查验冲突，不猜远端。"
    )


def build_report() -> str:
    sections: list[str] = []
    sections.append("GSB1109-PERSONAL-62290 夜班库存阶段码批更新 · 历史重建核验报告")
    sections.append(
        "合同依据：src/crate/client/cursor.py 的 Cursor.executemany/rowcount 读法；"
        "gsb1109/ 下求解器与真实 Cursor 复核。"
    )
    render_sample1(sections)
    render_sample2(sections)
    render_conflict(sections)
    return "\n".join(sections) + "\n"


def main() -> int:
    report = build_report()
    print(report)
    OUTPUT_PATH.write_text(report, encoding="utf-8")
    print(f"[gsb1109] 报告已写入 {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
