"""Rendering and persistence of facet-ledger reports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _fmt_interval(gap: dict[str, Any]) -> str:
    if gap["start"] == gap["end"]:
        return f"索引 {gap['start']}（单格缺口）"
    return f"索引区间 [{gap['start']}–{gap['end']}]（{gap['size']} 格，压缩表示）"


def _evidence_refs(sources: list[dict[str, Any]]) -> list[str]:
    refs: list[str] = []
    for source in sources:
        kind = source.get("kind")
        if kind == "relocation-grant":
            old_packet = source.get("old_packet") or {}
            locator = old_packet.get("packet_id") or old_packet.get("result_number") or "?"
            wire_desc = ""
            facet_wire = old_packet.get("wire") or {}
            if facet_wire.get("offset_key"):
                wire_desc = f"，实际线参 `{facet_wire['offset_key']}={facet_wire['wire_offset']}`"
            refs.append(
                f"搬迁许可 `{source.get('approval_id')}`：旧索引 {source.get('old_index')} → 新索引 {source.get('new_index')}"
                f"（计数跟随={source.get('reuse_count')}）← 旧回条 `{locator}`{wire_desc}"
            )
        elif kind == "new-page":
            refs.append(
                f"新页 `{source.get('packet_id')}`（结果号 {source.get('result_number')}，"
                f"线参 {source.get('wire_param')}={source.get('wire_offset')}）"
            )
    return refs


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    meta = report.get("meta", {})
    lines.append(f"# 分面回包对账报告 — {meta.get('scenario', 'facet-ledger')}")
    lines.append("")
    lines.append(f"- 生成时间：{meta.get('generated_at', '—')}")
    lines.append(f"- 查询：`{report.get('query', {}).get('query_id', '—')}`")
    lines.append(
        f"- 约束指纹：`{report.get('ledger', {}).get('target_constraint_signature_key', '—')}`"
        f"（原筛选约束 {json.dumps(report.get('ledger', {}).get('target_constraint_signature', {}), ensure_ascii=False)}）"
    )
    lines.append("")

    frozen = report.get("frozen_recheck", {})
    lines.append("## 1. 指定冻结结果复查")
    lines.append("")
    lines.append(f"冻结表 `{frozen.get('frozen_id')}`（corpus={frozen.get('corpus')}）：**{'全部通过' if frozen.get('all_ok') else '存在不一致'}**")
    lines.append("")
    lines.append("> 收齐判定依据实际发送参数的 `<facet>.facetOffset` 页位连续覆盖；"
                 "`limit=0` 回包顶层的 `endOfRecords/offset/limit` 属于记录分页，不计分面完成。")
    lines.append("")
    for facet, result in frozen.get("facets", {}).items():
        status = "✅ 通过" if result["ok"] else "❌ 不一致"
        lines.append(f"### `{facet}` — {status}")
        lines.append("")
        lines.append("| 冻结索引 | 桶 | 冻结计数 | 回包观测 | 定位（packet / 线参） |")
        lines.append("| --- | --- | --- | --- | --- |")
        for expected in result.get("expected_order", []):
            index = expected["index"]
            observed = next((item for item in result.get("observed_order", []) if item["index"] == index), None)
            evidences = result.get("slot_evidence", {}).get(str(index), [])
            locators = "<br>".join(
                f"`{ev.get('packet_id')}` / {ev.get('result_number')} / `{ev.get('wire_offset_key')}`={ev.get('wire_offset')}"
                for ev in evidences
            )
            observed_text = (
                f"{observed['name']}:{observed['count']}" if observed else "缺失"
            )
            lines.append(
                f"| {index} | `{expected.get('name')}` | {expected.get('count')} "
                f"| {observed_text} | {locators} |"
            )
        if result.get("duplicate_resends"):
            for dup in result["duplicate_resends"]:
                lines.append(
                    f"- 重复重送已去重：`{dup['duplicate_packet_id']}` 与 `{dup['first_packet_id']}` 同页位同内容（{dup['reason']}）"
                )
        for mismatch in result.get("mismatches", []):
            lines.append(f"- ⚠️ 冻结不一致：{mismatch}")
    lines.append("")

    ledger = report.get("ledger", {})
    lines.append("## 2. 真实新版分面次序与槽位状态")
    lines.append("")
    lines.append("下表按新索引顺序给出整表次序；`台账状态` 来自回包/搬迁/签认证据，`任务书对照` 仅登记任务书载明的更正事实。")
    lines.append("")
    for facet, state in ledger.get("facets", {}).items():
        complete = "✅ 收齐" if state["complete"] else "⛔ 未收齐"
        lines.append(f"### `{facet}` — {complete}")
        lines.append("")
        lines.append("| 新索引 | 新版次序（桶:计数） | 台账状态 | 定位证据 | 任务书对照 |")
        lines.append("| --- | --- | --- | --- | --- |")
        slot_by_index = {slot["index"]: slot for slot in state.get("order", [])}
        for row in state.get("brief_alignment", []):
            index = row["index"]
            slot = slot_by_index.get(index)
            brief = row.get("brief")
            if slot is not None:
                order_text = f"`{slot['name']}`:{slot['count']}"
                slot_state = f"{slot['state']}{' ⚠️冲突' if slot.get('conflict') else ''}"
                evidence = ", ".join(f"`{ref}`" for ref in slot.get("evidence_refs", []))
            else:
                order_text = f"`{brief['name']}`:{brief['count']}" if brief else "（无证据）"
                gap = row.get("gap_interval")
                slot_state = f"缺口区间 [{gap[0]}–{gap[1]}]" if gap else row.get("status", "无证据")
                evidence = "—"
            if brief and slot is not None:
                brief_text = f"`{brief.get('name')}`:{brief.get('count')} / {row.get('status')}"
            elif brief:
                brief_text = f"`{brief.get('name')}`:{brief.get('count')} / {row.get('status')}"
            else:
                brief_text = "—"
            lines.append(f"| {index} | {order_text} | {slot_state} | {evidence} | {brief_text} |")
        pending = [item for item in state.get("brief_alignment", []) if item.get("status") == "pending-evidence"]
        for item in pending:
            brief = item.get("brief") or {}
            lines.append(
                f"- 索引 {item['index']} 的真实新桶 `{brief.get('name')}`:{brief.get('count')}（计数更正）"
                f"尚无获批准且约束一致的新回包 → 保留为缺口，不用旧计数或漂移/未授权回包顶替。"
            )
        lines.append("")

    lines.append("## 3. 可定位的复用")
    lines.append("")
    any_reuse = False
    for facet, state in ledger.get("facets", {}).items():
        for reuse in state.get("reused", []):
            any_reuse = True
            lines.append(f"**`{facet}` 新索引 {reuse['new_index']} — `{reuse['bucket']}`:{reuse['count']}（{reuse['state']}）**")
            for ref in _evidence_refs(reuse["sources"]):
                lines.append(f"- {ref}")
    if not any_reuse:
        lines.append("- 无")
    lines.append("")

    lines.append("## 4. 缺口区间")
    lines.append("")
    any_gap = False
    for facet, state in ledger.get("facets", {}).items():
        for gap in state.get("gaps", []):
            any_gap = True
            expected = gap.get("brief_expected")
            expected_text = f"；任务书预期 `{expected['name']}`:{expected['count']}（{expected.get('source')}，待批准真实新桶）" if expected else ""
            lines.append(f"- `{facet}`：{_fmt_interval(gap)}{expected_text}")
    if not any_gap:
        lines.append("- 无缺口（各分面权威槽位连续覆盖）")
    lines.append("")

    lines.append("## 5. 冲突与拒收来源（不得填洞）")
    lines.append("")
    for facet, state in ledger.get("facets", {}).items():
        for conflict in state.get("conflicts", []):
            if conflict.get("type") == "duplicate-bucket-across-slots":
                assertions = "；".join(
                    f"{item['index']}@{item['ref']}{'（授权）' if item['authoritative'] else '（未授权）'}"
                    for item in conflict["assertions"]
                )
                lines.append(
                    f"- ⚠️ `{facet}` 桶 `{conflict['bucket']}` 出现在多个位置 {conflict['indices']}：{assertions}"
                )
            else:
                lines.append(f"- ⚠️ `{facet}` 索引 {conflict.get('index')} 槽位内容冲突：{conflict}")
    for rejection in ledger.get("rejections", []):
        if rejection["code"] == "constraint_mismatch":
            lines.append(
                f"- 🚫 筛选变化回包 `{rejection['packet_id']}`（结果号 {rejection.get('result_number')}）被拒："
                + "；".join(rejection.get("diffs", []))
            )
        elif rejection["code"] == "unauthorized_result":
            lines.append(
                f"- 🚫 无许可结果号 `{rejection.get('result_number')}`（{rejection['packet_id']}）不能填洞"
            )
    for dup in ledger.get("duplicate_resends", []):
        lines.append(f"- ♻️ 重复重送 `{dup['packet_id']}` 已去重（与 `{dup['duplicate_of']}` 同指纹）")
    lines.append("")

    lines.append("## 6. 批量签认的增量核对")
    lines.append("")
    for batch in report.get("batch_checks", []):
        lines.append(
            f"### 批次 `{batch.get('batch_id')}`（{batch.get('arrived_at', '时间未记录')}）— 仅核受影响分面 {batch.get('affected_facets')}"
        )
        lines.append("")
        lines.append(f"- 跳过未受影响分面：{batch.get('skipped_facets') or '无'}；模式：`{batch.get('mode')}`")
        for facet, verdict in batch.get("verdict", {}).items():
            lines.append(
                f"- `{facet}`：complete={verdict['complete']}，缺口 {len(verdict['gaps'])} 段，冲突 {verdict['conflicts']} 处"
            )
        lines.append("")

    plan = report.get("full_table_plan", {})
    lines.append("## 7. 发出新整表前的原分面约束核验")
    lines.append("")
    lines.append(f"计划：`pygbif.occurrences.search({json.dumps(plan.get('pygbif_kwargs', {}), ensure_ascii=False)})`")
    lines.append("")
    lines.append("实际线参预览（pygbif 下划线→点转换后）：")
    lines.append("")
    lines.append("```text")
    for key, value in plan.get("wire_params_preview", {}).items():
        lines.append(f"{key}={value}")
    lines.append("```")
    lines.append("")
    for check in plan.get("checks", []):
        lines.append(f"- {'✅' if check['ok'] else '❌'} {check['name']}：{check['detail']}")
    lines.append("")

    wire = report.get("wire_check", {})
    lines.append("## 8. 旧 search 本机替身参数核验")
    lines.append("")
    if wire.get("available"):
        lines.append(
            f"使用本地 `ParamRouter` 替换 `pygbif.gbifutils.requests.get`，让真实 "
            f"`pygbif.occurrences.search` 逐包重放 {wire.get('calls')} 次；"
            f"页位与实际发送参数一致性：**{'全部通过' if wire.get('all_ok') else '存在失败'}**。"
        )
        lines.append("")
        lines.append("| 回包 | 结果号 | 实际分面线参 | 页位一致 |")
        lines.append("| --- | --- | --- | --- |")
        for check in wire.get("checks", []):
            params = check.get("sent_facet_params", {})
            param_text = ", ".join(f"`{key}={value}`" for key, value in params.items()) or "—"
            lines.append(
                f"| `{check.get('packet_id')}` | {check.get('result_number')} | {param_text} "
                f"| {'✅' if check.get('ok') else '❌ ' + check.get('error', '')} |"
            )
    else:
        lines.append(f"- 本机替身核验未运行：{wire.get('error', 'pygbif 不可用')}")
    lines.append("")
    return "\n".join(lines)


def write_report(report: dict[str, Any], out_dir: str | Path) -> tuple[Path, Path]:
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    json_path = out_path / "report.json"
    md_path = out_path / "report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path
