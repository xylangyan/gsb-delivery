"""Render the handover Markdown report from a delivery manifest."""

from __future__ import annotations

from typing import Any

from .timeutils import format_step, iso_utc


def _ok_mark(ok: bool) -> str:
    return "✅ 通过" if ok else "❌ 失败"


def render_report(manifest: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"# GRIB 原场分册交接报告 — {manifest['batch_id']}")
    lines.append("")
    meta = manifest.get("tool", {})
    lines.append(
        f"- 生成时间：{manifest.get('created_at', '')}"
        f"　|　grib_delivery {meta.get('grib_delivery', '')}"
        f"　|　cfgrib {meta.get('cfgrib', '')}"
        f"　|　ecCodes {meta.get('eccodes', '')}"
        f"　|　Python {meta.get('python', '')}"
    )
    family = manifest.get("family", {})
    if family:
        lines.append(
            "- 处理族（全部原场一致）："
            f"参数 {family.get('param_id')} `{family.get('short_name')}`；"
            f"网格 `{family.get('grid_summary')}`；"
            f"层 `{family.get('type_of_level')}={family.get('level'):g}`；"
            f"时间字段 time+step（stepType={family.get('step_type')}）"
        )
    planning = manifest.get("planning", {})
    lines.append("")
    lines.append("## 交付结论")
    lines.append("")
    lines.append(f"满足两台读取约束的**最少册数：{planning.get('minimum_volume_count')} 册**。")
    lines.append("")
    lines.append("| 册号 | 册文件 | 装入的来源组 | 原消息数 |")
    lines.append("| --- | --- | --- | --- |")
    for volume in manifest.get("volumes", []):
        lines.append(
            f"| 册 {volume['index']} | `{volume['file']}` | "
            f"{', '.join(f"`{g}`" for g in volume['groups'])} | {volume['message_count']} |"
        )
    lines.append("")

    lines.append("## 每册各坐标对应的原消息号")
    lines.append("")
    lines.append(
        "坐标按 cfgrib 读端的 `time`（预报起点）与 `step`（步长，小时）原坐标给出；"
        "`valid_time = time + step` 与 cfgrib 生成的坐标一致。"
        "「原消息号」是该消息在来源 GRIB 文件中的 1-based 序号。"
    )
    lines.append("")
    for volume in manifest.get("volumes", []):
        lines.append(f"### 册 {volume['index']} `{volume['file']}`（组：{', '.join(volume['groups'])}）")
        lines.append("")
        entries = sorted(
            volume["entries"], key=lambda e: (e["time_seconds"], e["step_seconds"])
        )
        lines.append(
            "| time（预报起点） | step（步长） | valid_time（有效时刻） | 原消息号 | 来源文件 | 组 | 全缺测原场 | sha256 前12 |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for entry in entries:
            lines.append(
                f"| {iso_utc(entry['time_seconds'])} | {format_step(entry['step_seconds'])} "
                f"| {iso_utc(entry['valid_seconds'])} "
                f"| **#{entry['original_message_number']}** | `{entry['source_file']}` "
                f"| `{entry.get('group_id')}` | "
                f"{'是（仍照收）' if entry.get('all_missing') else '否'} "
                f"| `{entry['sha256'][:12]}` |"
            )
        lines.append("")
        axes = volume.get("axes", {})
        if axes:
            lines.append(
                f"读端轴：time 轴 {[iso_utc(t) for t in axes.get('time_axis_seconds', [])]}"
                f"（单值={axes.get('time_is_scalar')}）；"
                f"step 轴 {[format_step(s) for s in axes.get('step_axis_seconds', [])]}"
                f"（单值={axes.get('step_is_scalar')}）；"
                f"valid_time 维 {axes.get('valid_time_dims')}。"
            )
            lines.append("")

    verification = manifest.get("verification", {})
    lines.append("## 两台下游核验（同一套册）")
    lines.append("")
    lines.append(f"总体验证：{_ok_mark(verification.get('passed', False))}")
    coverage = verification.get("coverage", {})
    if coverage:
        lines.append(
            f"- 原件覆盖（每条原消息恰好复制一次）：{_ok_mark(coverage.get('ok', False))} "
            f"（{coverage.get('detail', {})}）"
        )
    reuse = verification.get("cross_volume_coordinate_reuse", {})
    if reuse:
        lines.append("- 跨册重复坐标（按规则必须分册，允许在不同册重新出现）：")
        for coordinate, locations in reuse.items():
            lines.append(f"  - `{coordinate}`：{'; '.join(locations)}")
    lines.append("")
    for report in verification.get("volume_reports", []):
        volume_name = Path_name(report.get("volume", ""))
        lines.append(f"### 核验 `{volume_name}` — {_ok_mark(report.get('passed', False))}")
        lines.append("")
        lines.append("| 站台 | 检查项 | 结果 | 证据 |")
        lines.append("| --- | --- | --- | --- |")
        for check in report.get("checks", []):
            detail = _compact_detail(check.get("detail"))
            lines.append(
                f"| {check.get('station')} | {check.get('name')} | {_ok_mark(check.get('ok', False))} "
                f"| {detail} |"
            )
        lines.append("")

    lines.append("## 候选组组合的全子集评估")
    lines.append("")
    lines.append(
        "下表对所有组子集按同一套规则判定；规划器在其中选取覆盖全部组的最少兼容分册。"
        "`phantom_cell` 表示会凭空多出笛卡尔空位，`duplicate_coordinate` 表示同头两份场，"
        "`valid_time_collision` 表示有效时刻撞车。"
    )
    lines.append("")
    lines.append("| 子集 mask | 组 | 消息数 | 判定 | 冲突 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for subset in planning.get("subset_checks", []):
        kinds = ", ".join(subset.get("violation_kinds", [])) or "—"
        verdict = "兼容" if subset.get("ok") else "不兼容"
        lines.append(
            f"| `{subset.get('mask'):0{planning.get('group_count', 0)}b}` | "
            f"{', '.join(f'`{g}`' for g in subset.get('groups', []))} | "
            f"{subset.get('message_count')} | {verdict} | {kinds} |"
        )
    lines.append("")

    lines.append("## 复现方式")
    lines.append("")
    lines.append("```bash")
    lines.append(".venv/bin/python -m grib_delivery demo          # 生成 A/B/C/D 三种间距/缺测情景并出册核验")
    lines.append(".venv/bin/python -m grib_delivery run --registry groups.json --output .")
    lines.append(".venv/bin/python -m grib_delivery verify --manifest delivery_manifest.json")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def Path_name(path: str) -> str:
    from pathlib import Path

    return Path(path).name


def _compact_detail(detail: Any, limit: int = 240) -> str:
    if detail is None:
        return ""
    if isinstance(detail, str):
        text = detail
    else:
        import json

        text = json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
    text = text.replace("|", "\\|").replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"
