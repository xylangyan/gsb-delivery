"""Markdown / JSON report rendering for reconciliation runs."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from xbrl.reconcile.aggregate import ReconciliationResult


def _money(value: str | None) -> str:
    if value is None:
        return "—"
    try:
        return format(Decimal(str(value)), ",f")
    except Exception:  # noqa: BLE001 - report rendering must never crash on a bad value
        return str(value)


def _render_rows_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "（无数值结果；nil/空状态见第八节来源清单）"
    lines = [
        "| 获批 QName | 中文名 | 实体 | 期间 | 维度单元数 | 单位 | 汇总值 | 精度区间 | 单元/来源 | 冲突单元 | 剔除冲突后 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        range_text = f"[{_money(row['range']['low'])}, {_money(row['range']['high'])}]" if row.get("range") else "—"
        lines.append(
            f"| `{row['concept_qname']}` | {row.get('label_zh') or '—'} | `{row['entity']}` | `{row['period_key']}` | "
            f"{row['cell_count']} | {row['unit_display'] or row['unit_key']} | **{_money(row['value'])}** | {range_text} | "
            f"{row['cell_count']}/{row['source_count']} | {row['conflict_cells']} | {_money(row.get('excluding_conflict_value'))} |"
        )
    return "\n".join(lines)


def _render_unit_section(data: dict[str, Any]) -> list[str]:
    unit_usage: dict[str, dict[str, Any]] = {}
    for cell in data["cells"]:
        unit = cell["unit"]
        key = unit["key"]
        usage = unit_usage.setdefault(
            key,
            {
                "display": unit.get("display") or key,
                "has_divisor": unit.get("has_divisor", False),
                "cells": 0,
                "concepts": set(),
            },
        )
        usage["cells"] += 1
        usage["concepts"].add(cell["concept_qname"])
    lines = ["## 九、单位口径与带除数复合单位", ""]
    if not unit_usage:
        lines.append("无单位事实。")
        return lines
    lines.append("| 单位签名 | 展示 | 带除数 | 涉及单元 | 概念 | 可加性 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for key, usage in sorted(unit_usage.items()):
        addability = "同签名可相加" if not usage["has_divisor"] else "比率/复合单位，仅同签名并列，不与分子单位金额相加"
        lines.append(
            f"| `{key}` | {usage['display']} | {'是' if usage['has_divisor'] else '否'} | {usage['cells']} | "
            f"{', '.join(f'`{item}`' for item in sorted(usage['concepts']))} | {addability} |"
        )
    if data.get("unit_mixes"):
        lines.append("")
        for mix in data["unit_mixes"]:
            lines.append(
                f"- 多单位分离：`{mix['concept_qname']}` {mix['entity']} {mix['period']} 同时出现 "
                f"{', '.join(f'`{u}`' for u in mix['units'])}；{mix['note']}"
            )
    lines.append("")
    return lines


def render_markdown(
    result: ReconciliationResult,
    *,
    impact: dict[str, Any] | None = None,
    locality: dict[str, Any] | None = None,
    books: list[dict[str, Any]] | None = None,
    title: str = "XBRL 临时收件事实核对汇总报告",
) -> str:
    data = result.to_dict()
    lines: list[str] = [f"# {title}", ""]
    summary = data["summary"]
    lines.extend(
        [
            "## 一、受理总览",
            "",
            f"- 批准分类：`{data['catalog_id'] or '未提供'}`"
            + (f"；台账簿：`{data['book']}`" if data.get("book") else ""),
            f"- 读取事实：{summary['total_records']}；进入汇总：{summary['eligible_records']}；隔离：{summary['quarantined']}",
            f"- 汇总坐标单元：{summary['cells']}；精度冲突：{summary['conflicts']}",
            f"- 期间流量结果行：{summary['flow_rows']}；期末余额结果行：{summary['balance_rows']}；语义分组行：{summary['group_rows']}",
            "",
        ]
    )

    lines.extend(["## 二、同名异义：不同 QName 分别归位", ""])
    same_label: dict[str, list[dict[str, Any]]] = {}
    for cell in data["cells"]:
        label = cell.get("label_zh") or cell["concept_qname"]
        same_label.setdefault(label, []).append(cell)
    ambiguous = {
        label: cells for label, cells in same_label.items() if len({cell["concept_qname"] for cell in cells}) > 1
    }
    if ambiguous:
        lines.append("| 显示名称 | 获批 QName | periodType | 实体 | 期间 | 单位 | 规范值 | 状态 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for label, cells in ambiguous.items():
            for cell in sorted(cells, key=lambda item: (item["concept_qname"], item["period"]["key"])):
                period = cell["period"].get("date") or f"{cell['period'].get('start')}~{cell['period'].get('end')}"
                lines.append(
                    f"| {label} | `{cell['concept_qname']}` | {cell['period_type']} | {cell['entity']} | "
                    f"{period} | {cell['unit']['display'] or cell['unit']['key']} | {_money(cell['canonical_value'])} | {cell['status']} |"
                )
    else:
        lines.append("本次坐标单元中未发现同一显示名称对应多个获批 QName。")
    lines.append("")

    lines.extend(["## 三、错配上下文隔离（不参加小计）", ""])
    if data["quarantine"]:
        lines.append("| 原票 | 事实 id | QName | 获批 periodType | 实际上下文 | 原因 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for item in data["quarantine"]:
            period = item["context_period"].get("key", "")
            reasons = "<br>".join(reason["reason"] for reason in item["reasons"])
            lines.append(
                f"| `{item['ticket_id']}` | `{item['fact_id'] or '—'}` | `{item['qname']}` | "
                f"{item.get('approved_period_type') or '—'} | `{period}` | {reasons} |"
            )
    else:
        lines.append("无隔离事实。")
    lines.append("")

    lines.extend(["## 四、期间流量结果（duration）", ""])
    lines.append(_render_rows_table(data["flow_results"]))
    lines.extend(["## 五、期末余额结果（instant）", ""])
    lines.append(_render_rows_table(data["balance_results"]))
    lines.append("")

    lines.extend(["## 六、重复交报与精度共存区间", ""])
    dup_cells = [
        cell for cell in data["cells"] if cell["status"] in {"coexisting", "conflict"} or cell["duplicate_groups"]
    ]
    if dup_cells:
        lines.append("| 坐标 | 来源数 | 各报精度 | 实际可共存区间 | 结论 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for cell in dup_cells:
            precisions = ", ".join(
                f"{obs['ticket_id']}:d={obs['decimals'] if obs['decimals'] is not None else ('p=' + str(obs['precision']) if obs['precision'] is not None else 'exact')}"
                for obs in cell["observations"]
            )
            rng = cell.get("coexisting_range")
            range_text = f"[{_money(rng['low'])}, {_money(rng['high'])}]" if rng else "无交集"
            lines.append(
                f"| `{cell['concept_qname']}` {cell['entity']} {cell['period']['key']} {cell['unit']['display'] or cell['unit']['key']} | "
                f"{len(cell['observations'])} | {precisions} | {range_text} | {cell['status']} |"
            )
    else:
        lines.append("无重复交报单元。")
    lines.append("")

    lines.extend(["## 七、独立事实精度冲突（具体冲突源）", ""])
    if data["conflicts"]:
        for conflict in data["conflicts"]:
            lines.append(f"### 冲突 `{conflict['cell_key']}`")
            lines.append("")
            lines.append(
                f"- 概念：`{conflict['concept_qname']}`（{conflict.get('label_zh') or '—'}），periodType={conflict['period_type']}"
            )
            lines.append(
                f"- 实体：`{conflict['entity']}`；期间：`{conflict['period']['key']}`；单位：`{conflict['unit_display'] or conflict['unit_key']}`"
            )
            lines.append(f"- 原因：{conflict['reason']}")
            lines.append("")
            lines.append("| 冲突源原票 | 事实 id | 报告值 | decimals | precision | 精度区间 |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for source in conflict["sources"]:
                interval = source["precision_range"]
                lines.append(
                    f"| `{source['ticket_id']}` | `{source['fact_id'] or '—'}` | {_money(source['reported_value'])} | "
                    f"{source['decimals'] if source['decimals'] is not None else '—'} | "
                    f"{source['precision'] if source['precision'] is not None else '—'} | "
                    f"[{_money(interval['low'])}, {_money(interval['high'])}] |"
                )
            lines.append("")
    else:
        lines.append("无精度区间冲突。")
        lines.append("")

    lines.extend(["## 八、空 / 明确 nil / 真零 的来源保留", ""])
    state = data["state_sources"]
    lines.append(
        f"- 明确 `xsi:nil=true`：{len(state['nil'])} 条；空元素：{len(state['empty'])} 条；真零（数值 0）：{len(state['true_zero'])} 条。"
    )
    for section, heading in (("nil", "明确 nil 来源"), ("empty", "空值来源"), ("true_zero", "真零来源")):
        entries = state[section]
        if entries:
            lines.append("")
            lines.append(f"**{heading}**")
            for entry in entries:
                unit_text = entry.get("unit_display") or entry["unit"]
                lines.append(
                    f"- `{entry['ticket_id']}`#{entry['fact_id'] or '—'} `{entry['qname']}` "
                    f"实体 `{entry['entity']}` 期间 `{entry['period']}` 单位 `{unit_text}`"
                )
    lines.append("")

    lines.extend(_render_unit_section(data))

    if data.get("legacy_audit"):
        legacy = data["legacy_audit"]
        lines.extend(["## 十、旧账三类合加对照", ""])
        lines.append(f"- 旧账合并总额（错误口径，三类一组相加）：`{_money(legacy['old_combined_total'])}`")
        lines.append(f"- 按获批 QName/periodType 重切后合计：`{_money(legacy['corrected_total'])}`")
        lines.append(f"- 说明：{legacy['warning']}")
        lines.append("")
        lines.append("| 旧账类别 | 获批 QName | periodType | 笔数 | 分桶合计 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for bucket in legacy["buckets"]:
            lines.append(
                f"| {bucket['category']} | `{bucket['qname'] or '未匹配'}` | {bucket['period_type'] or '—'} | "
                f"{bucket['row_count']} | {_money(bucket['total'])} |"
            )
        lines.append("")

    if books:
        lines.extend(["## 十一、可分别重开的台账簿", ""])
        lines.append("| 簿 | 标题 | 类型 | 当前版本 | 封存版本 | 封存校验 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for book in books:
            lines.append(
                f"| `{book['book_id']}` | {book['title']} | {book['kind']} | `{book['current_revision'] or '—'}` | "
                f"`{book['sealed_revision'] or '—'}` | {'通过' if book.get('seal_verified') else '—'} |"
            )
        lines.append("")
        for book in books:
            events = " → ".join(book.get("events", [])) or "（无事件）"
            lines.append(
                f"- `{book['book_id']}`：{book.get('record_count', '—')} 条记录 / {book.get('cell_count', '—')} 个单元 / "
                f"隔离 {book.get('quarantined', '—')}；版本数 {book.get('revision_count', '—')}；事件序列：{events}"
            )
        lines.append("")

    if impact:
        lines.extend(["## 十二、新签影响闭包", ""])
        change = impact["change"]
        lines.append(
            f"- 变更：`{change['qname']}` @ `{change['period_key']}`，实体 `{change['entity']}`"
            + (f"，新签 `{change['signing_id']}`" if change.get("signing_id") else "")
        )
        lines.append(f"- 实际相连实体：{', '.join(f'`{item}`' for item in impact['entities'])}")
        lines.append(f"- 语义分组概念：{', '.join(f'`{item}`' for item in impact['qnames'])}")
        lines.append(f"- 相关期间：{', '.join(f'`{item}`' for item in impact['period_keys'])}")
        lines.append(
            f"- 受影响记录：{impact['affected_record_count']} 条；原票：{', '.join(f'`{item}`' for item in impact['affected_tickets'])}"
        )
        if impact.get("paths"):
            lines.append("- 传播路径：")
            for path in impact["paths"]:
                lines.append(f"  - {path}")
        lines.append("")

    if locality:
        lines.extend(["## 十三、封存资料十倍增长的局部性证据", ""])
        lines.append("| 无关封存记录数 | 索引总记录 | 本次涉及记录（触达） | 作用域查询行数 | 峰值内存 MiB |")
        lines.append("| --- | --- | --- | --- | --- |")
        for run in locality["runs"]:
            lines.append(
                f"| {run['unrelated_records']:,} | {run['index_total']:,} | {run['involved_records']} | "
                f"{run['scoped_rows']} | {run['peak_memory_mib']:.2f} |"
            )
        lines.append("")
        lines.append(f"结论：{locality.get('conclusion', '')}")
        lines.append("")

    lines.append("---")
    lines.append(
        "本报告由 `xbrl.reconcile` 生成；所有数值均可经 `cells[].observations[].ticket_id/fact_id` 回溯到原票。"
    )
    return "\n".join(lines)


def write_json_report(result: ReconciliationResult, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result.to_dict(), handle, ensure_ascii=False, indent=2)
