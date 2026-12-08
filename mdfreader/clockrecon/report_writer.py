"""Render reconciliation results as JSON plus a Chinese Markdown report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import to_jsonable


def write_json(result: dict[str, Any], out_path: str | Path) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(to_jsonable(result), handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return out


def _g(value: Any) -> str:
    if value is None:
        return "—"
    return f"{value:g}"


def _fmt_interval(interval: dict[str, Any]) -> str:
    return (
        f"`{interval['start_s']:g}–{interval['end_s']:g}` s "
        f"（{interval['sample_count']} 点，Δ∈["
        f"{_g(interval.get('delta_min_s'))}, {_g(interval.get('delta_max_s'))}]"
        + ("，压容差边界" if interval.get("boundary") else "")
        + f"，段 {', '.join(interval.get('segment_ids', [])) or '?'}）"
    )


def render_markdown(result: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# MDF 钟段复盘与容差吻合区间报告")
    lines.append("")
    lines.append(f"- 结果 schema：`{result.get('schema')}`")
    lines.append(f"- 案例目录：`{result.get('case_dir')}`")
    tol = result.get("tolerance", {})
    lines.append(
        f"- 容差：±{tol.get('value_s')} s，"
        f"比较规则 `{tol.get('comparison', 'abs(delta) <= tolerance')}`（边界计入合格）"
    )
    summary = result.get("case_summary", {})
    lines.append(
        f"- 卷数：{summary.get('volume_count', len(summary.get('volumes', [])))}；"
        f"签认钟段：{summary.get('segment_count')}；"
        f"撤回区间：{summary.get('withdrawal_count')}；"
        f"旧报告：{'有' if summary.get('has_old_report') else '无'}；"
        f"新报告：{'有' if summary.get('has_new_report') else '无'}"
    )
    lines.append("")

    lines.append("## 1. 钟段锚定（实际 MDF 重读）")
    lines.append("")
    lines.append("| 钟段 | 时钟 | 卷 | 组 (DG/CG) | 记录范围 | 锚定状态 |")
    lines.append("|---|---|---|---|---|---|")
    for anchor in result.get("anchor_reports", []):
        group = anchor.get("group") or {}
        record_range = anchor.get("record_range") or ""
        lines.append(
            f"| `{anchor.get('segment_id')}` | `{anchor.get('clock_id')}` | "
            f"`{anchor.get('volume_id')}` | {group.get('dg')}/{group.get('cg')} | "
            f"{record_range} | {anchor.get('anchor_status')} |"
        )
    lines.append("")

    lines.append("## 2. 分段对照结果")
    for comp in result.get("comparisons", []):
        lines.append("")
        lines.append(f"### 对照 `{comp.get('comparison_id')}` — 窗口 `{comp.get('window_id')}`")
        lines.append("")
        lines.append(
            f"- 卷：`{comp.get('volume_id')}`（批次 `{comp.get('batch_id')}`）"
            f"，文件 `{comp.get('file')}`"
        )
        lines.append(
            f"- 时钟：REF `{comp.get('clocks', {}).get('ref')}`"
            f"（通道 `{comp.get('channels', {}).get('ref')}`） vs "
            f"DUT `{comp.get('clocks', {}).get('dut')}`"
            f"（通道 `{comp.get('channels', {}).get('dut')}`）"
        )
        lines.append(
            f"- 窗口：{comp['window']['start_s']:g}–{comp['window']['end_s']:g} s；"
            f"实际对照样本 {comp.get('records_compared')} 点；"
            f"窗口读取耗时 {comp.get('windowed_read_seconds')} s；读取路径 `{comp.get('read_path')}`"
        )
        lines.append("")
        lines.append("**真实吻合区间（按原签钟段映射后）：**")
        if comp.get("match_intervals"):
            for interval in comp["match_intervals"]:
                lines.append(f"- {_fmt_interval(interval)}")
        else:
            lines.append("- （无）")
        lines.append("")
        lines.append("**超出容差区间：**")
        if comp.get("mismatch_intervals"):
            for interval in comp["mismatch_intervals"]:
                lines.append(
                    f"- `{interval['start_s']:g}–{interval['end_s']:g}` s"
                    f"（{interval['sample_count']} 点，Δ∈["
                    f"{_g(interval.get('delta_min_s'))}, {_g(interval.get('delta_max_s'))}]）"
                )
        else:
            lines.append("- （无）")
        lines.append("")
        lines.append("**窗口内不可比区间：**")
        if comp.get("incomparable_intervals"):
            for interval in comp["incomparable_intervals"]:
                span = interval.get("provenance_span", {})
                lines.append(
                    f"- `{interval['start_s']:g}–{interval['end_s']:g}` s — "
                    f"原因 `{interval['reason']}`（{interval['sample_count']} 点）"
                )
                lines.append(
                    f"  - 原采样出处：`{span.get('file', '')}` "
                    f"DG={span.get('dg')} CG={span.get('cg')} "
                    f"记录 {span.get('record_start')}–{span.get('record_end')} "
                    f"字节 {span.get('byte_start')}–{span.get('byte_end')}"
                )
        else:
            lines.append("- （无）")
        if comp.get("boundary_hits"):
            lines.append("")
            lines.append("**压在容差上的实际边界点（按包含规则计合格并标记）：**")
            for hit in comp["boundary_hits"]:
                lines.append(
                    f"- 记录 {hit['record']}，规范时 {hit['canonical_s']:g} s，"
                    f"Δ={hit['delta_s']:g} s，段 {', '.join(hit['segment_ids'])}"
                )
        if comp.get("segment_crossings"):
            lines.append("")
            lines.append("**钟段/批次边界跨越点：**")
            for crossing in comp["segment_crossings"]:
                lines.append(
                    f"- 记录 {crossing['record']}（{crossing['canonical_s']:g} s）："
                    f"`{crossing['ref_segment']}` × `{crossing['dut_segment']}`"
                )

    if result.get("overlap_checks"):
        lines.append("")
        lines.append("## 3. 重叠监听区交叉核对")
        for check in result["overlap_checks"]:
            lines.append("")
            lines.append(
                f"- `{check.get('check_id')}`：`{check.get('comparison_a')}` vs "
                f"`{check.get('comparison_b')}`，区间 "
                f"{check.get('canonical_range', ['?', '?'])[0]}–"
                f"{check.get('canonical_range', ['?', '?'])[1]} s，状态 **{check.get('status')}**"
            )
            grids = check.get("grids", {})
            lines.append(
                f"  - 网格样本 A={grids.get('a_samples')} B={grids.get('b_samples')}；"
                f"无效/缺样 A={grids.get('a_invalid_or_missing')} B={grids.get('b_invalid_or_missing')}；"
                f"对齐点 {grids.get('aligned_points')}，缺口限制点 {grids.get('gap_limited_points')}"
            )
            if check.get("delta_agreement_max_s") is not None:
                lines.append(
                    f"  - 两监听区 Δ 最大差 {check['delta_agreement_max_s']} s，"
                    f"均值差 {check.get('delta_agreement_mean_s')} s；"
                    f"容差内 {check.get('points_within_tolerance')} 点，超差 "
                    f"{check.get('points_beyond_tolerance')} 点"
                )

    if result.get("reset_collision_diagnostics"):
        lines.append("")
        lines.append("## 4. 重开零点与本地秒重合诊断")
        for diag in result["reset_collision_diagnostics"]:
            lines.append("")
            lines.append(
                f"- 卷 `{diag.get('volume_id')}` 时钟 `{diag.get('clock_id')}`"
            )
            for collision in diag.get("collisions", []):
                lo, hi = collision["coincident_local_seconds"]
                lines.append(
                    f"  - 段 `{collision['between'][0]}` 与 `{collision['between'][1]}` "
                    f"存在重合本地秒 {lo:g}–{hi:g}；跨段按本地秒配对不可比"
                )

    replay = result.get("old_report_replay")
    if replay:
        lines.append("")
        lines.append("## 5. 旧报告按当时输入独立重算")
        lines.append("")
        lines.append(
            f"- 报告 `{replay.get('report_id')}`（{replay.get('round')}，签发 {replay.get('issued_at')}）"
        )
        lines.append(
            f"- 使用报告内嵌签认钟段视图 `{replay.get('ledger_view')}`，"
            f"应用撤回区间数：{replay.get('withdrawals_applied')}"
        )
        lines.append(
            f"- 重算吻合区间与原报告声称区间**{'完全一致' if replay.get('identical') else '存在差异'}**"
        )
        old_eval = result.get("old_report_evaluation_against_current_truth")
        if old_eval:
            lines.append("")
            lines.append(
                f"对照**当前**完整证据（迟勘校时段、局部改签、撤回登记），旧报告 "
                f"{old_eval.get('claim_count')} 条声称中 {old_eval.get('supported')} 条仍获支持、"
                f"{old_eval.get('contradicted')} 条与后续证据冲突；该差异来自旧报告签发之后的"
                "签认/撤回事件，不影响其按当时输入重算的有效性。"
            )
        if not replay.get("identical"):
            diffs = replay.get("claim_diffs", {})
            for missing in diffs.get("missing_in_recompute", []):
                lines.append(
                    f"  - 原报告有、重算无：{missing['comparison_id']} "
                    f"{missing['start_s']:g}–{missing['end_s']:g}"
                )
            for extra in diffs.get("extra_in_recompute", []):
                lines.append(
                    f"  - 重算有、原报告无：{extra['comparison_id']} "
                    f"{extra['start_s']:g}–{extra['end_s']:g}"
                )

    new_eval = result.get("new_report_evaluation")
    if new_eval:
        lines.append("")
        lines.append("## 6. 新旧报告声称区间对照当前真相")
        lines.append("")
        lines.append(
            f"- 新报告 `{new_eval.get('report_id')}`：{new_eval.get('claim_count')} 条声称，"
            f"支持 {new_eval.get('supported')}，被证据反驳 {new_eval.get('contradicted')}"
        )
        for verdict in new_eval.get("verdicts", []):
            lines.append(
                f"  - `{verdict['claim_id']}` {verdict['claimed_range_s'][0]:g}–"
                f"{verdict['claimed_range_s'][1]:g} s → **{verdict['verdict']}**"
            )
            for contradiction in verdict.get("contradictions", [])[:6]:
                lines.append(
                    f"    - 冲突：{contradiction['interval_kind']}/`{contradiction['reason']}` "
                    f"{contradiction['interval'][0]:g}–{contradiction['interval'][1]:g} "
                    f"（重叠 {contradiction['overlap'][0]:g}–{contradiction['overlap'][1]:g}）"
                )

    resource = result.get("resource", {})
    if resource:
        lines.append("")
        lines.append("## 7. 资源与性能")
        lines.append("")
        lines.append(f"- 本次复盘墙钟耗时：{resource.get('wall_seconds')} s")
        if resource.get("peak_rss_mib") is not None:
            lines.append(
                f"- 进程峰值 RSS：{resource.get('peak_rss_mib')} MiB"
                f"（额外内存预算 96 MiB：{'达标' if resource.get('within_memory_budget') else '超标'}）"
            )
        if resource.get("full_read_seconds") is not None:
            ratio = resource.get("recheck_over_full_ratio")
            lines.append(
                f"- 全卷重读 {resource['full_read_seconds']} s；单段窗口重查 "
                f"{resource.get('recheck_seconds')} s；比值 {ratio}（预算 ≤ 0.30："
                f"{'达标' if resource.get('within_time_budget') else '超标'}）"
            )

    lines.append("")
    lines.append("---")
    lines.append("本报告由 `mdfreader.clockrecon` 基于实际 MDF 重读与分段对照自动生成。")
    return "\n".join(lines) + "\n"


def write_report(result: dict[str, Any], out_dir: str | Path, stem: str = "reconciliation") -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = write_json(result, out / f"{stem}_result.json")
    md_path = out / f"{stem}_report.md"
    md_path.write_text(render_markdown(result), encoding="utf-8")
    return json_path, md_path
