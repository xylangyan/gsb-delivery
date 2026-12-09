"""Chinese markdown reports: itemized work orders, conflict reports and
traceability tables."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .model import WorkOrder, write_json
from .orders import render_order_table


def write_order_listing(
    orders: list[WorkOrder],
    out_dir: str | Path,
    stem: str = "work-order-items",
) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    markdown_path = out / f"{stem}.md"
    json_path = out / f"{stem}.json"
    csv_path = out / f"{stem}.csv"
    header = (
        "# 工单逐条引用清单\n\n"
        "每行对应工单中一条实际时钟引用；`引用单元位置` 是 phandle 单元在属性 "
        "u32 字数组中从零开始的下标，`提供者参数单元数` 为提供者 `#clock-cells` "
        "（phandle 之后的参数字数）。普通容量字与参数值均保持原值。\n\n"
    )
    markdown_path.write_text(header + render_order_table(orders, "markdown"),
                             encoding="utf-8")
    json_path.write_text(render_order_table(orders, "json") + "\n", encoding="utf-8")
    csv_path.write_text(render_order_table(orders, "csv"), encoding="utf-8")
    return {"markdown": markdown_path, "json": json_path, "csv": csv_path}


def render_conflict_report(plan: dict[str, Any]) -> str:
    lines = ["# 保号冲突报告", ""]
    if not plan.get("conflicts"):
        lines.append("当前计划未检测到保号冲突。")
        if plan.get("blockers"):
            lines.append("")
            lines.append("## 阻断项")
            for blocker in plan["blockers"]:
                lines.append(f"- `{blocker['kind']}`: {blocker.get('rule', blocker)}")
        return "\n".join(lines) + "\n"

    lines.append(
        f"计划状态：`{plan['status']}`；接收树：`{plan.get('receive_dtb', '')}`。"
    )
    lines.append("")
    for conflict in plan["conflicts"]:
        lines.append(f"## {conflict['conflict_id']}：phandle {conflict['requested_phandle']} 保号冲突")
        lines.append("")
        lines.append(conflict["message"])
        lines.append("")
        lines.append("冲突显示两份真实工单与原时钟来处：")
        lines.append("")
        lines.append("| 侧 | 批准票 | 工单 | 源 DTB | 真实时钟源节点路径 | 源 phandle | 参数单元数 | 批准要求编号 | 状态 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for side in conflict["sides"]:
            ticket = side["ticket"]
            lines.append(
                "| {identity} | `{ticket}` ({signer}) | `{wo}` | `{dtb}` | "
                "`{path}` | {phandle} | {cells} | 保 {preserve}，允许 {allowed} | "
                "{status} |".format(
                    identity=side["provider_identity"],
                    ticket=ticket["ticket_id"],
                    signer=ticket.get("signer") or "",
                    wo=side.get("work_order_id") or "",
                    dtb=side.get("work_order_source_dtb") or side["source_dtb"],
                    path=side["provider_source_path"],
                    phandle=side["source_phandle"],
                    cells=side["provider_param_cells"],
                    preserve=ticket["preserve_phandle"],
                    allowed=ticket["allowed_phandles"],
                    status=conflict.get("resolved") and "已由补签裁决" or "未解决",
                )
            )
        lines.append("")
        lines.append("### 各工单实际引用条目")
        lines.append("")
        for side in conflict["sides"]:
            lines.append(
                f"- 工单 `{side.get('work_order_id')}` / 源提供者 "
                f"`{side['provider_source_path']}`（{side['source_dtb']}）："
            )
            lines.append("")
            lines.append(
                "  | 条目 | 引用设备节点 | 属性 | 引用单元位置(0基) | 参数单元数 | 参数原值 |"
            )
            lines.append("  | --- | --- | --- | --- | --- | --- |")
            for item in side["reference_items"]:
                lines.append(
                    f"  | `{item['item_id']}` | `{item['consumer_source_path']}` | "
                    f"`{item['property']}` | {item['cell_position']} | "
                    f"{item['provider_param_cells']} | "
                    f"[{', '.join(str(v) for v in item['param_values'])}] |"
                )
            lines.append("")
            lines.append(
                f"  批准票 `{side['ticket']['ticket_id']}` 授权位置："
                f"{side['ticket']['authorized_item_ids']}"
            )
            lines.append("")
        if conflict.get("resolved"):
            lines.append("### 补签裁决结果")
            lines.append("")
            for resolution in conflict["resolution"]:
                lines.append(
                    f"- `{resolution['provider_identity']}` → 接收 phandle "
                    f"`{resolution['assigned_phandle']}`"
                    f"（{resolution['assignment_kind']}；补签 {resolution['countersign_ids']}）"
                )
            lines.append("")
        else:
            lines.append(
                "**结论**：两份独立批准票对同一接收号 17 的保号要求不可同时字面满足；"
                "在局部补签扩展本批准允许编号之前，不得出件。"
            )
            lines.append("")
    if plan.get("blockers"):
        lines.append("## 其它阻断项")
        lines.append("")
        for blocker in plan["blockers"]:
            lines.append(f"- `{blocker['kind']}`：`{blocker.get('provider_identity', '')}`")
            if blocker.get("occupant"):
                occupant = blocker["occupant"]
                lines.append(
                    f"  - 同号占用节点：`{occupant['receive_path']}` "
                    f"phandle={occupant['phandle']} locked={occupant['locked']}"
                )
            if blocker.get("rule"):
                lines.append(f"  - 规则：{blocker['rule']}")
        lines.append("")
    return "\n".join(lines) + "\n"


def write_conflict_report(plan: dict[str, Any], out_dir: str | Path,
                          stem: str = "conflict-report") -> Path:
    path = Path(out_dir) / f"{stem}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_conflict_report(plan), encoding="utf-8")
    return path


def render_traceability(plan: dict[str, Any]) -> str:
    lines = ["# 源路径 ↔ 接收路径回查表", ""]
    lines.append("| 类型 | 源树 | 源路径 | 接收路径 | phandle |")
    lines.append("| --- | --- | --- | --- | --- |")
    for entry in plan.get("path_map", []):
        phandle = entry.get("assigned_phandle", "")
        lines.append(
            f"| {entry['kind']} | `{entry['tree_id']}` | `{entry['source_path']}` | "
            f"`{entry['receive_path']}` | {phandle} |"
        )
    lines.append("")
    lines.append("## 引用映射")
    lines.append("")
    lines.append(
        "| 条目 | 工单 | 属性 | 单元位置 | 源提供者路径 | 源号→接收号 | "
        "接收引用节点 | 授权票 | 补签 |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for rewrite in plan.get("rewrites", []):
        lines.append(
            f"| `{rewrite['item_id']}` | `{rewrite['work_order_id']}` | "
            f"`{rewrite['property']}` | {rewrite['cell_position']} | "
            f"`{rewrite['source_node_path']}` | "
            f"{rewrite['old_phandle']}→{rewrite['new_phandle']} | "
            f"`{rewrite['receive_consumer_path']}` | "
            f"{', '.join(rewrite['authorized_by_ticket_ids'])} | "
            f"{', '.join(rewrite['countersign_ids'])} |"
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def write_traceability(plan: dict[str, Any], out_dir: str | Path) -> Path:
    path = Path(out_dir) / "traceability.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_traceability(plan), encoding="utf-8")
    return path
