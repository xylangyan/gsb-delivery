"""Human-readable and JSON rendering of settlement reports."""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any

from .calendars import format_coord
from .engine import SettlementReport


def frac_text(value: Fraction) -> str:
    return f"{value}" if value.denominator == 1 else f"{value} ({float(value):.6f})"


def render_text(report: SettlementReport) -> str:
    lines: list[str] = []
    w = report.window
    lines.append("=" * 78)
    lines.append(f"交割出账 · 版本 {report.version_id}")
    lines.append(
        f"查询窗({w.calendar} 半开): {w.start}  ->  {w.end}   "
        f"窗长 {frac_text(report.window_days)} 天"
    )
    lines.append("-" * 78)
    lines.append(
        f"精确总量        : {report.total_amount}   "
        f"(小数 {float(report.total_amount):.10f})"
    )
    lines.append(f"覆盖历时        : {frac_text(report.coverage_days)} 天")
    lines.append(f"保留缺口        : {frac_text(report.gap_days)} 天")
    lines.append(
        f"材料化原记录    : {report.records_materialized} 条; "
        f"映射片段 {report.candidates_considered} 个"
    )
    lines.append("-" * 78)
    lines.append("每站贡献 (名册优先级从高到低):")
    for acc in report.stations:
        lines.append(
            f"  [{acc.priority}] {acc.station_id:<12} 总量 {str(acc.amount):<10} "
            f"覆盖 {frac_text(acc.coverage_days):<24} "
            f"用记录 {len(acc.used_record_ids)} 条"
        )
        for rid in acc.used_record_ids:
            lines.append(f"        - {rid}")
    lines.append("-" * 78)
    lines.append("实际采用的原记录与分量 (短窗可回查):")
    if not report.usage:
        lines.append("  (本窗没有任何实测采用)")
    for line in report.usage:
        lines.append(
            f"  * {line.record_id}  站={line.station_id} 历={line.calendar} "
            f"整段雨量={line.source_amount} 源历时={line.source_duration}天"
        )
        lines.append(
            f"      采用分量={line.amount}  "
            f"折算源历时={line.used_source_duration}天 "
            f"(占整段 {line.used_fraction})  目标覆盖={line.coverage_days}天"
        )
        for span in line.spans:
            lines.append(
                f"      分量 {str(span.amount):<8} 目标区间 "
                f"{format_coord('noleap', span.left)} -> "
                f"{format_coord('noleap', span.right)} "
                f"[长 {span.target_days} 天; 对应源历时 {span.source_duration} 天]"
            )
        for part in line.month_parts:
            lines.append(
                f"      月片 {part.year:04d}-{part.month:02d}: "
                f"分量 {str(part.amount):<6} 按源历比例分源历时 {part.source_duration} 天; "
                f"映射目标区间 {format_coord('noleap', part.left)} -> "
                f"{format_coord('noleap', part.right)}"
            )
    if report.shadowed:
        lines.append("-" * 78)
        lines.append("重叠中被优先站盖掉、未计分量的原记录:")
        for sh in report.shadowed:
            lines.append(
                f"  x {sh.record_id} ({sh.station_id})  "
                f"{format_coord('noleap', sh.left)} -> {format_coord('noleap', sh.right)} "
                f"[ {sh.right - sh.left} 天]  被 {sh.winner_record_id} "
                f"({sh.winner_station_id}) 覆盖"
            )
    if report.gaps:
        lines.append("-" * 78)
        lines.append("两边都缺测而保留的缺口:")
        for gap in report.gaps:
            lines.append(
                f"  ? {format_coord('noleap', gap.left)} -> "
                f"{format_coord('noleap', gap.right)}  [ {gap.days} 天]"
            )
    if report.missing_records:
        lines.append("-" * 78)
        lines.append(f"窗内标志为缺测、未提供实测的记录: {', '.join(report.missing_records)}")
    lines.append("=" * 78)
    return "\n".join(lines)


def render_json(report: SettlementReport, *, indent: int = 2) -> str:
    return json.dumps(report.as_dict(), ensure_ascii=False, indent=indent, default=str)


def dump_json(report: SettlementReport, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(render_json(report))
        handle.write("\n")


def _json_default(value: Any) -> Any:  # pragma: no cover - safety net
    if isinstance(value, Fraction):
        return str(value)
    raise TypeError(f"not JSON serializable: {type(value)!r}")
