"""Human-readable reconciliation reports and complete per-destination statements."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Sequence

from .engine import ReconciliationResult, World
from .model import (
    ATTRIBUTION,
    POINT_INTERVAL,
    RECEIPT_INTERVAL,
    CaseBundle,
    Ticket,
    parse_point_ref,
)
from .timebase import moment_datetime, base_datetime, to_iso


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(str(h)) for h in headers]
    str_rows = [[("" if cell is None else str(cell)) for cell in row] for row in rows]
    for row in str_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    sep = "  "
    lines = [sep.join(str(h).ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines.append(sep.join("-" * widths[i] for i in range(len(headers))))
    for row in str_rows:
        lines.append(sep.join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def _signed(value: int) -> str:
    return f"+{value}" if value >= 0 else str(value)


def ticket_description(ticket: Ticket, case: CaseBundle) -> str:
    if ticket.kind == ATTRIBUTION:
        return (f"{ticket.tid} 归属: 收件 {ticket.receipt} "
                f"= 测点 {case.display_point(ticket.point)}")
    if ticket.kind == RECEIPT_INTERVAL:
        return (f"{ticket.tid} 收件间距: t({ticket.to}) - t({ticket.frm}) "
                f"= {ticket.delta_us:+d} µs")
    did_from, pid_from = parse_point_ref(ticket.frm)  # type: ignore[arg-type]
    did_to, pid_to = parse_point_ref(ticket.to)  # type: ignore[arg-type]
    return (f"{ticket.tid} 测点间距: {case.display_point(ticket.to)} "
            f"比 {case.display_point(ticket.frm)} 晚 {ticket.delta_us:+d} µs"
            if (ticket.delta_us or 0) >= 0 else
            f"{ticket.tid} 测点间距: t({did_to}/{pid_to}) - t({did_from}/{pid_from}) "
            f"= {ticket.delta_us:+d} µs")


def world_rows(case: CaseBundle, world: World) -> list[dict[str, Any]]:
    return world.to_plain(case)["rows"]


def render_world_table(case: CaseBundle, world: World) -> str:
    rows = world_rows(case, world)
    table_rows = []
    for row in rows:
        table_rows.append([
            f"第{row['ordinal']}件 {row['receipt_id']}",
            f"{row['archived_bson_ms']} ms",
            row["device_label"],
            f"{row['point_label']} µs(原{row['raw_us']})",
            f"{_signed(row['calibration_offset_us'])} µs",
            f"{row['actual_us']} µs",
            f"{row['rewritten_bson_ms']} ms",
            "一致" if row["ms_consistent"] else "不一致",
        ])
    return _table(
        ["旧收件", "归档毫秒", "设备", "原测点", "校时", "校正UTC", "写回毫秒", "校验"],
        table_rows)


def render_statement(case: CaseBundle, world: World) -> str:
    """Complete 对账单 covering one feasible destination (world)."""
    lines: list[str] = []
    lines.append("=" * 78)
    fingerprint = hashlib.sha1(world.signature().encode("utf-8")).hexdigest()[:12]
    lines.append(f"对账单（完整解释 {world.wid}，签名指纹 {fingerprint}）  "
                 f"业务键={case.business_key}  班次={case.shift_id}")
    lines.append(f"时间基准: {case.base_iso}")
    lines.append("=" * 78)
    cal_text = "，".join(
        f"{case.device(did).label}({did}) 校时 {_signed(offset)} µs"
        for did, offset in sorted(world.calibration.items()))
    lines.append(f"校时选择（同一设备本班所有测点共用）: {cal_text}")
    lines.append("")
    lines.append("逐收件核对（每个测点恰好占用一个收件；同设备沿原签收顺序）:")
    lines.append(render_world_table(case, world))
    lines.append("")
    lines.append("顺序校验:")
    for device in case.devices:
        positions = []
        for point in device.points:
            ref = point.ref(device.did)
            rid = next(rid for rid, pref in world.assignment.items() if pref == ref)
            positions.append((point.pid, case.receipt(rid).order + 1, rid))
        ordered = [p[1] for p in positions] == sorted(p[1] for p in positions)
        seq = " < ".join(f"第{pos}件({rid})" for _, pos, rid in positions)
        lines.append(f"  {device.label} {device.did}: 测点顺序 {seq}  ->  "
                     f"{'满足原签收顺序' if ordered else '违反顺序'}")
    lines.append("")
    lines.append("本单所有校正时刻经同一份 bson 库重新编码后，毫秒列均与旧收件实际毫秒一致。")
    lines.append("=" * 78)
    return "\n".join(lines)


def render_statement_with_tickets(case: CaseBundle, world: World,
                                  tickets: Sequence[Ticket | dict[str, Any]]) -> str:
    coerced = tuple(
        ticket if isinstance(ticket, Ticket) else Ticket.from_plain(ticket, index=i)
        for i, ticket in enumerate(tickets))
    text = render_statement(case, world)
    extra: list[str] = ["", "补证逐项核验:"]
    for ticket in coerced:
        if ticket.kind == ATTRIBUTION:
            ok = world.assignment.get(ticket.receipt) == ticket.point
            computed = f"收件 {ticket.receipt} -> {world.assignment.get(ticket.receipt)}"
        elif ticket.kind == RECEIPT_INTERVAL:
            value = world.receipt_interval_us(ticket.frm, ticket.to)  # type: ignore[arg-type]
            ok = value == ticket.delta_us
            computed = f"t({ticket.to})-t({ticket.frm}) = {value:+d} µs（票载 {ticket.delta_us:+d}）"
        else:
            value = world.point_interval_us(ticket.frm, ticket.to)  # type: ignore[arg-type]
            ok = value == ticket.delta_us
            computed = f"t({ticket.to})-t({ticket.frm}) = {value:+d} µs（票载 {ticket.delta_us:+d}）"
        extra.append(f"  [{'满足' if ok else '不满足'}] {ticket_description(ticket, case)}")
        extra.append(f"         本解释计算: {computed}")
    return text + "\n".join(extra) + "\n"


def _gap_requests(result: ReconciliationResult,
                  gap_pairs: Sequence[tuple[str, str]] = ()) -> list[tuple[str, str, list[int]]]:
    requests = []
    for frm, to in gap_pairs:
        requests.append((frm, to, result.receipt_interval_options(frm, to)))
    return requests


def render_result(result: ReconciliationResult,
                  gap_pairs: Sequence[tuple[str, str]] = ()) -> str:
    case = result.case
    lines: list[str] = []
    lines.append("# 本机对账报告")
    lines.append(f"业务键 `{case.business_key}` / 班次 `{case.shift_id}`")
    lines.append(f"时间基准: {case.base_iso}；旧收件 {len(case.receipts)} 件，"
                 f"原测点 {sum(len(d.points) for d in case.devices)} 个，"
                 f"设备 {len(case.devices)} 台，当前补证 {len(result.tickets)} 张。")
    if result.tickets:
        lines.append("当前证据:")
        for ticket in result.tickets:
            lines.append(f"  - {ticket_description(ticket, case)}")
    lines.append("")

    if not result.worlds:
        lines.append("## 结论：整批无解")
        lines.append("当前证据下不存在同时满足业务键、毫秒一致、设备顺序与全部补证的解释。")
        problems = result.diagnostics.get("problems", [])
        if problems:
            lines.append("")
            lines.append("结构性问题:")
            for problem in problems:
                lines.append(f"  ! {problem}")
        audit = result.diagnostics.get("ticket_audit", [])
        if audit:
            lines.append("")
            lines.append("证据在未筛选结构解释上的满足情况:")
            for item in audit:
                lines.append(f"  - {item['tid']} ({item['kind']}): "
                             f"{item['satisfied']}/{item['evaluated']} 个结构解释满足")
        lines.append("")
        lines.append(f"诊断计数: 校时组合 {result.diagnostics.get('calibration_combos')} 份，"
                     f"满足毫秒+顺序+归属的结构解释 "
                     f"{result.diagnostics.get('structural_worlds')} 个。")
        return "\n".join(lines) + "\n"

    lines.append(f"## 结论：存在 {len(result.worlds)} 份仍可行的完整解释")
    if result.truncated:
        lines.append("（达到 max_worlds 上限，仅展示前若干份）")
    lines.append("")

    # ---- Determined projection -------------------------------------------------
    determined_map = result.invariant_assignment()
    determined_cal = result.invariant_calibration()
    determined_us = result.invariant_receipt_us()
    all_rids = [r.rid for r in case.ordered_receipts]
    fully_determined_map = set(determined_map) == set(all_rids)

    lines.append("## 已确定（所有可行解释一致）")
    if determined_map:
        map_rows = []
        for receipt in case.ordered_receipts:
            pref = determined_map.get(receipt.rid)
            if pref is None:
                map_rows.append([f"第{receipt.ordinal}件 {receipt.rid}",
                                 f"{receipt.bson_ms} ms", "未定（仍有分歧）", ""])
                continue
            did, pid = parse_point_ref(pref)
            device = case.device(did)
            point = device.point(pid)
            us = determined_us.get(receipt.rid)
            us_text = f"{us} µs" if us is not None else "时刻未定"
            map_rows.append([
                f"第{receipt.ordinal}件 {receipt.rid}",
                f"{receipt.bson_ms} ms",
                f"{device.label}·{point.label or pid}（原 {point.raw_us} µs）",
                us_text,
            ])
        lines.append(_table(["旧收件号", "归档毫秒", "确定对应原测点", "校正实际时刻"], map_rows))
    else:
        lines.append("对应关系尚无任何一条边在全部解释中一致。")
    if fully_determined_map:
        lines.append("")
        lines.append("全部收件的对应均已确定。")
    else:
        unresolved = [rid for rid in all_rids if rid not in determined_map]
        if unresolved:
            lines.append("")
            lines.append(f"仍有收件的对应未唯一: {', '.join(unresolved)}"
                         "（可能对应已确定而单个时刻仍随校时组合变化）。")
    if determined_cal is not None:
        lines.append("")
        lines.append("校时选择已确定: " + "，".join(
            f"{case.device(did).label}={_signed(off)} µs"
            for did, off in sorted(determined_cal.items())))
    else:
        lines.append("校时选择仍随可行解释变化（同一设备本班所有测点共用一项）。")
    if determined_us:
        us_lines = [f"{rid}={determined_us[rid]} µs" for rid in all_rids
                    if rid in determined_us]
        if us_lines:
            lines.append("已确定的实际时刻: " + "，".join(us_lines))

    requests = _gap_requests(result, gap_pairs)
    if requests:
        lines.append("")
        lines.append("指定两个收件的有向间距 t(终点)-t(起点)（实测微秒，按校正后 UTC）:")
        gap_rows = []
        for frm, to, options in requests:
            opts = ", ".join(f"{v:+d} µs" for v in options) if options else "无可行解释"
            verdict = f"唯一确定 {options[0]:+d} µs" if len(options) == 1 else f"仍有 {len(options)} 种可能"
            gap_rows.append([f"{frm} → {to}", opts, verdict])
        lines.append(_table(["有向间距", "各可行解释取值", "判定"], gap_rows))
    lines.append("")

    # ---- All feasible worlds ----------------------------------------------------
    lines.append("## 仍可行的对应与实际时刻（逐份完整解释）")
    for world in result.worlds:
        cal_text = "，".join(
            f"{case.device(did).label} {_signed(off)}µs"
            for did, off in sorted(world.calibration.items()))
        lines.append("")
        lines.append(f"### {world.wid}  校时: {cal_text}")
        lines.append(render_world_table(case, world))
        world_gaps = []
        for frm, to in gap_pairs:
            world_gaps.append(f"t({to})-t({frm})={world.receipt_interval_us(frm, to):+d} µs")
        if world_gaps:
            lines.append("指定间距: " + "；".join(world_gaps))

    lines.append("")
    lines.append("## 证据满足与计数")
    audit = result.diagnostics.get("ticket_audit", [])
    for item in audit:
        lines.append(f"  - {item['tid']} ({item['kind']}): "
                     f"全部 {item['evaluated']} 个结构解释中 {item['satisfied']} 个满足")
    lines.append(f"校时组合枚举 {result.diagnostics.get('calibration_combos')} 份；"
                 f"通过毫秒/顺序/归属的结构解释 "
                 f"{result.diagnostics.get('structural_worlds')} 个；"
                 f"当前证据下可行 {len(result.worlds)} 份。")
    return "\n".join(lines) + "\n"


def write_json(path: str | Path, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
                      encoding="utf-8")
    return target


def write_text(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target
