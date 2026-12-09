"""JSON and Markdown report rendering for demo artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cabinet_isbn.models import PlanResult


def write_json(path: str | Path, payload: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
    return path


def render_list_markdown(list_data: dict) -> str:
    lines = [
        f"# {list_data['cabinet_label_zh']}（{list_data['cabinet_id']}）",
        "",
        f"- 名单编号：`{list_data['list_id']}`",
        f"- 版本：`{list_data['version']}`（revision {list_data['revision']}）",
        f"- 生成时间：{list_data['generated_at']}",
        f"- 内容 SHA-256：`{list_data['content_sha256']}`",
        f"- 凭据：`{list_data['credential']['credential_id']}` "
        f"{list_data['credential']['algorithm']} `{list_data['credential']['digest'][:24]}…`",
        "",
        "## 状态计数",
        "",
        "| 状态 | 条数 |",
        "| --- | ---: |",
    ]
    for status, count in list_data["status_counts"].items():
        lines.append(f"| `{status}` | {count} |")
    lines.extend(
        [
            "",
            "## 条目",
            "",
            "| 登记号 | 原始号码 | 世代 | 书版 | 签发源 | 格式 | 证据 | 状态 | 说明 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for entry in list_data["entries"]:
        evidence = "充分" if entry["evidence_sufficient"] else "不足"
        format_ok = "合法" if entry["format_valid"] else f"非法({entry['format_error_code']})"
        note_parts = []
        if entry["conflict_edition_ids"]:
            note_parts.append("冲突书版=" + ",".join(entry["conflict_edition_ids"]))
        if entry["evidence_reasons"]:
            note_parts.extend(entry["evidence_reasons"])
        if not entry["cabinet_format_accepted"] and entry["format_valid"]:
            note_parts.append("本柜不收该世代")
        note = "；".join(note_parts) or entry["status_label_zh"]
        lines.append(
            "| {rid} | `{raw}` | {gen} | {edition} | {source} | {fmt} | {ev} | "
            "`{status}` | {note} |".format(
                rid=entry["registration_id"],
                raw=entry["raw_number"],
                gen=entry["isbn_generation"] or "-",
                edition=entry["edition_id"],
                source=entry["source_id"],
                fmt=format_ok,
                ev=evidence,
                status=entry["status"],
                note=note.replace("|", "/"),
            )
        )
    return "\n".join(lines) + "\n"


def render_plan_markdown(plan: PlanResult) -> str:
    data = plan.to_dict()
    lines = [
        f"# 正式兑现计划 · {plan.case_id}",
        "",
        f"- 生成时间：{plan.generated_at}",
        f"- 计划状态：`{plan.status}`",
        f"- 最多完整预约兑现：**{plan.metrics['reservations_fulfilled']}/"
        f"{plan.metrics['reservations_total']}**",
        f"- 冲突登记：{plan.metrics['conflicts_total']} 条"
        f"（{', '.join(f'{kind}×{count}' for kind, count in plan.metrics['conflicts_by_kind'].items()) or '无'}）",
        "",
        "## 兑现明细",
        "",
        "| 预约 | 馆 | 书版 | 方式 | 票 | 批签 | 选定来源 | 号码 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for fulfillment in data["fulfillments"]:
        numbers = ", ".join(
            f"{unit['raw_number']}({unit['isbn_generation']})"
            for unit in fulfillment["units"]
        )
        lines.append(
            "| {rid} | {lib} | {ed} | {kind} | {ticket} | {grant} | {src} | {nums} |".format(
                rid=fulfillment["reservation_id"],
                lib=fulfillment["library_id"],
                ed=fulfillment["edition_id"],
                kind=fulfillment["kind"],
                ticket=fulfillment["ticket_id"],
                grant=fulfillment["grant_id"],
                src=fulfillment["selected_source_id"],
                nums=numbers.replace("|", "/"),
            )
        )
    lines.extend(["", "## 未兑现预约", ""])
    if data["unfulfilled_reservations"]:
        lines.extend(
            [
                "| 预约 | 书版 | 原因码 | 原因 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for item in data["unfulfilled_reservations"]:
            lines.append(
                f"| {item['reservation_id']} | {item['edition_id']} | "
                f"`{item['reason_code']}` | {item['reason']} |"
            )
    else:
        lines.append("无。")

    lines.extend(["", "## 票结果（按票原子）", "", "| 票 | 批签 | 状态 | 兑现条目 | 说明 |", "| --- | --- | --- | --- | --- |"])
    for outcome in data["ticket_outcomes"]:
        lines.append(
            "| {tid} | {grant} | `{status}` | {committed} | {reasons} |".format(
                tid=outcome["ticket_id"],
                grant=outcome["grant_id"],
                status=outcome["status"],
                committed=", ".join(outcome["committed_registration_ids"]) or "-",
                reasons="；".join(outcome["reasons"] + outcome["errors"]).replace("|", "/")
                or "-",
            )
        )

    lines.extend(["", "## 实际相冲登记", ""])
    if data["conflicts"]:
        for conflict in data["conflicts"]:
            lines.append(
                f"### {conflict['conflict_id']} `{conflict['kind']}` "
                f"资源 `{conflict['resource']}`"
            )
            lines.append("")
            lines.append(f"- 处置：`{conflict['disposition']}`；"
                         f"胜出票：`{conflict['winner_ticket_id']}`；"
                         f"让位票：{conflict['blocked_ticket_ids']}；"
                         f"各方单独可办：{conflict['solo_feasible']}")
            lines.append(f"- 事实：{conflict['detail']}")
            for party in conflict["parties"]:
                lines.append(
                    "  - 方：ticket=`{ticket}` regs={regs} sources={sources} "
                    "editions={editions} numbers={numbers} cabinets={cabinets} "
                    "solo={solo}".format(
                        ticket=party["ticket_id"],
                        regs=party["registration_ids"],
                        sources=party["source_ids"],
                        editions=party["edition_ids"],
                        numbers=party["numbers"],
                        cabinets=party["cabinet_ids"],
                        solo=party["solo_feasible"],
                    )
                )
            lines.append("")
    else:
        lines.append("无。")
    return "\n".join(lines) + "\n"


def render_conflict_report(plan: PlanResult) -> str:
    data = plan.to_dict()
    lines = [
        f"# 实际相冲报告 · {plan.case_id}",
        "",
        f"共登记 {len(data['conflicts'])} 条冲突。冲突只在联合启用时由真实清单/许可争用产生。",
        "",
    ]
    for conflict in data["conflicts"]:
        lines.append(f"## {conflict['conflict_id']} · {conflict['kind']}")
        lines.append("")
        lines.append(f"- 争用资源：`{conflict['resource']}`")
        lines.append(f"- 处置：`{conflict['disposition']}`；胜出 `{conflict['winner_ticket_id']}`；"
                     f"阻断 {conflict['blocked_ticket_ids']}")
        lines.append(f"- 说明：{conflict['detail']}")
        lines.append("- 当事方：")
        for party in conflict["parties"]:
            lines.append(
                f"  - `{party['ticket_id']}`：登记 {party['registration_ids']}；"
                f"号码 {party['numbers']}；书版 {party['edition_ids']}；"
                f"来源 {party['source_ids']}；柜台 {party['cabinet_ids']}；"
                f"单独可办={party['solo_feasible']}"
            )
        lines.append("")
    return "\n".join(lines) + "\n"
