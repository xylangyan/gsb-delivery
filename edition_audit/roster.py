# -*- coding: utf-8 -*-
"""Render the local 清册 (source/attribution/receipt/order register)."""

from __future__ import annotations

from typing import List

from .ledger import Ledger
from .model import Receipt


def _book_label(ledger: Ledger, isbn13: str | None) -> str:
    if not isbn13:
        return "（isbnlib 未验证）"
    info = ledger.books.get(isbn13) or {}
    label = info.get("label")
    return f"{label} {isbn13}" if label else isbn13


def render_roster_text(ledger: Ledger) -> str:
    lines: List[str] = []
    lines.append("=" * 78)
    lines.append(f"本地清册  {ledger.title}")
    lines.append(f"ledger_id={ledger.ledger_id}  核准阈值=至少 {ledger.threshold} 家独立目录")
    if ledger.source_path:
        lines.append(f"来源文件: {ledger.source_path}")
    lines.append("=" * 78)

    lines.append("")
    lines.append("一、目录来源与出口归属（签批表）")
    lines.append("-" * 78)
    for source in ledger.sources.values():
        lines.append(
            f"  [{source['source_id']}] {source.get('name', source['source_id'])}"
            f"（code={source.get('code', '-')}）"
        )
    for attr in ledger.attributions.values():
        src = ledger.source_name(str(attr["source_id"]))
        lines.append(
            f"  出口 {attr['export_id']:<20} 格式={attr.get('format', '-'):<8}"
            f" -> 归属 {attr['source_id']}（{src}） 签批 {attr.get('signoff_id', '-')}"
        )
        if attr.get("note"):
            lines.append(f"      备注: {attr['note']}")

    lines.append("")
    lines.append("二、回执（已签有效为边凭据；状态随改单推导）")
    lines.append("-" * 78)
    current = ledger.effective_receipts("current")
    effective_ids = {r.receipt_id for r in current}
    superseded_map = ledger.supersession_map(ledger.orders_for_state("current"))
    for receipt in ledger.base_receipts:
        canonical = ledger.canonical_source(receipt)
        status = "有效" if receipt.receipt_id in effective_ids else (
            f"被替代({superseded_map.get(receipt.receipt_id)})"
        )
        if not receipt.signed:
            status = "未签"
        q = _book_label(ledger, receipt.query_key)
        returns = ", ".join(
            f"{raw}->{_book_label(ledger, key)}" if key else f"{raw}->(无效)"
            for raw, key in receipt.return_keys
        ) or "（空序列）"
        lines.append(
            f"  {receipt.receipt_id:<24} [{status}] 来源={canonical} "
            f"出口={receipt.export_id or '-'} 原发生号={receipt.occurrence_no or '-'}"
        )
        lines.append(f"      当时所查: {receipt.queried_isbn}  =>  {q}")
        lines.append(f"      实际返回序列: {returns}")
        if receipt.note:
            lines.append(f"      凭据说明: {receipt.note}")
    for order in ledger.orders:
        for receipt in order.all_replacements():
            canonical = ledger.canonical_source(receipt)
            status = "有效(改单新回执)" if receipt.receipt_id in effective_ids else "已被后续替代"
            q = _book_label(ledger, receipt.query_key)
            returns = ", ".join(
                f"{raw}->{_book_label(ledger, key)}" if key else f"{raw}->(无效)"
                for raw, key in receipt.return_keys
            ) or "（空序列）"
            lines.append(
                f"  {receipt.receipt_id:<24} [{status}] 来源={canonical} "
                f"出口={receipt.export_id or '-'} 原发生号={receipt.occurrence_no or '-'}"
                f"  由 {order.order_id} 引入"
            )
            lines.append(f"      当时所查: {receipt.queried_isbn}  =>  {q}")
            lines.append(f"      实际返回序列: {returns}")

    lines.append("")
    lines.append("三、缺交回执 vs 已交空回执")
    lines.append("-" * 78)
    missing = ledger.missing_slots()
    if missing:
        for slot in missing:
            lines.append(
                f"  [缺一份] {slot.slot_id} 来源={slot.source_id} "
                f"原发生号={slot.occurrence_no or '-'} 应查={slot.queried_isbn or '-'}"
            )
            if slot.note:
                lines.append(f"      {slot.note}")
    else:
        lines.append("  （无登记的缺交槽位）")
    empty = ledger.empty_receipts()
    for receipt in empty:
        lines.append(
            f"  [已交空回执] {receipt.receipt_id} 来源={ledger.canonical_source(receipt)} "
            f"原发生号={receipt.occurrence_no or '-'} 所查={receipt.queried_isbn} "
            f"（返回序列为空，与缺交分开）"
        )

    lines.append("")
    lines.append("四、改单 / 批量更正")
    lines.append("-" * 78)
    for order in ledger.orders_sorted():
        lines.append(
            f"  #{order.seq} {order.order_id} [{order.kind}] {order.title}"
        )
        lines.append(f"      明确替代回执号: {', '.join(order.all_supersedes()) or '（无）'}")
        new_ids = [r.receipt_id for r in order.all_replacements()]
        if new_ids:
            lines.append(f"      新回执: {', '.join(new_ids)}")
        if order.scope_export_ids:
            lines.append(f"      覆盖出口授权: {', '.join(order.scope_export_ids)}")
        if order.basis:
            lines.append(f"      依据: {order.basis}")

    lines.append("")
    lines.append("五、已发布且受关注的书号对清单")
    lines.append("-" * 78)
    for pair in ledger.watchlist:
        lines.append(
            f"  {pair.pair_id:<6} {pair.label or '':<6} "
            f"{pair.old_isbn} ~ {pair.new_isbn} "
            f"published={pair.published} watched={pair.watched}"
        )

    lines.append("")
    lines.append("提示: 用 `python -m edition_audit pair <书号A> <书号B>` 按一对书查关系与凭据；")
    lines.append("      `python -m edition_audit recheck --order <改单号>` 复核改单牵涉的书对；")
    lines.append("      `python -m edition_audit task --batch <批量单号>` 跑关注清单前后对比。")
    return "\n".join(lines)


def render_roster_markdown(ledger: Ledger) -> str:
    lines: List[str] = []
    lines.append(f"# 本地清册：{ledger.title}")
    lines.append("")
    lines.append(f"- ledger_id: `{ledger.ledger_id}`")
    lines.append(f"- 核准规则：至少 **{ledger.threshold}** 家独立目录各自存在源内路径；按一对书记")
    if ledger.source_path:
        lines.append(f"- 数据文件：`{ledger.source_path.name}`")
    lines.append("")
    lines.append("## 来源与出口归属（签批表）")
    lines.append("")
    lines.append("| 出口 | 格式 | 归属来源 | 来源名 | 签批号 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for attr in ledger.attributions.values():
        lines.append(
            f"| `{attr['export_id']}` | {attr.get('format', '-')} | "
            f"`{attr['source_id']}` | {ledger.source_name(str(attr['source_id']))} | "
            f"{attr.get('signoff_id', '-')} |"
        )
    lines.append("")
    lines.append("## 回执台账")
    lines.append("")
    lines.append(
        "| 回执号 | 状态 | 来源 | 出口 | 原发生号 | 当时所查(ISBN-13) | 实际返回序列(ISBN-13) |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    current = ledger.effective_receipts("current")
    effective_ids = {r.receipt_id for r in current}
    superseded_map = ledger.supersession_map(ledger.orders_for_state("current"))

    def row(receipt: Receipt, status: str) -> str:
        q = receipt.query_key or "无效"
        returns = ", ".join(key or f"[{raw}无效]" for raw, key in receipt.return_keys) or "（空）"
        return (
            f"| `{receipt.receipt_id}` | {status} | {ledger.canonical_source(receipt)} "
            f"| `{receipt.export_id or '-'}` | `{receipt.occurrence_no or '-'}` "
            f"| `{receipt.queried_isbn}` → `{q}` | {returns} |"
        )

    for receipt in ledger.base_receipts:
        if receipt.receipt_id in effective_ids:
            status = "已签有效" if receipt.signed else "未签"
        else:
            status = f"已替代→`{superseded_map.get(receipt.receipt_id)}`"
        lines.append(row(receipt, status))
    for order in ledger.orders_sorted():
        for receipt in order.all_replacements():
            status = (
                f"改单新回执（`{order.order_id}`）"
                if receipt.receipt_id in effective_ids
                else "已被后续替代"
            )
            lines.append(row(receipt, status))
    lines.append("")
    lines.append("## 缺交与空回执")
    lines.append("")
    for slot in ledger.missing_slots():
        lines.append(
            f"- **缺一份回执** `{slot.slot_id}`：来源 `{slot.source_id}`，"
            f"原发生号 `{slot.occurrence_no or '-'}`，应查 `{slot.queried_isbn or '-'}`"
        )
    for receipt in ledger.empty_receipts():
        lines.append(
            f"- **已交空回执** `{receipt.receipt_id}`：来源 "
            f"`{ledger.canonical_source(receipt)}`，所查 `{receipt.queried_isbn}`，返回序列为空"
        )
    lines.append("")
    lines.append("## 改单")
    lines.append("")
    for order in ledger.orders_sorted():
        lines.append(f"### `{order.order_id}` [{order.kind}] {order.title}")
        lines.append("")
        lines.append(f"- 明确替代回执号：{', '.join(f'`{x}`' for x in order.all_supersedes()) or '无'}")
        new_ids = [r.receipt_id for r in order.all_replacements()]
        if new_ids:
            lines.append(f"- 新回执：{', '.join(f'`{x}`' for x in new_ids)}")
        if order.scope_export_ids:
            lines.append(f"- 覆盖出口授权：{', '.join(f'`{x}`' for x in order.scope_export_ids)}")
        if order.basis:
            lines.append(f"- 依据：{order.basis}")
        lines.append("")
    lines.append("## 关注书对清单")
    lines.append("")
    lines.append("| pair | 标签 | 旧书号 | 新书号 |")
    lines.append("| --- | --- | --- | --- |")
    for pair in ledger.watchlist:
        lines.append(
            f"| `{pair.pair_id}` | {pair.label or ''} | `{pair.old_isbn}` | `{pair.new_isbn}` |"
        )
    lines.append("")
    return "\n".join(lines)


__all__ = ["render_roster_text", "render_roster_markdown"]
