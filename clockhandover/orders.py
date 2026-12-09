"""Work-order construction, DTB re-verification and itemized rendering."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .model import WorkOrder, write_json
from .treeaccess import AccessMeter, TreeAccess, build_work_order_document


def build_work_order(
    source_dtb: str | Path,
    work_order_id: str,
    tree_id: str,
    branch_root: str,
    source_dtb_label: str | None = None,
    out_path: str | Path | None = None,
    meter: AccessMeter | None = None,
) -> WorkOrder:
    """Scan a real source DTB branch into a work-order document."""
    order = build_work_order_document(
        source_dtb=source_dtb,
        work_order_id=work_order_id,
        tree_id=tree_id,
        branch_root=branch_root,
        source_dtb_label=source_dtb_label,
        meter=meter,
    )
    if out_path is not None:
        write_json(out_path, order.to_dict())
    return order


def verify_work_order(
    source_dtb: str | Path,
    order: WorkOrder,
    meter: AccessMeter | None = None,
) -> list[dict[str, Any]]:
    """Re-scan the source DTB and compare every listed reference item.

    Returns a list of mismatch records (empty means the order matches the
    actual DTB cells).
    """
    fresh = build_work_order_document(
        source_dtb=source_dtb,
        work_order_id=order.work_order_id,
        tree_id=order.tree_id,
        branch_root=order.branch_root or "/",
        source_dtb_label=order.source_dtb,
        meter=meter,
    )
    fresh_by_id = {item.item_id: item for item in fresh.items}
    issues: list[dict[str, Any]] = []
    listed_ids = {item.item_id for item in order.items}
    for item in order.items:
        actual = fresh_by_id.get(item.item_id)
        if actual is None:
            issues.append({
                "item_id": item.item_id,
                "kind": "missing_in_dtb_scan",
                "expected": item.canonical_tuple(),
            })
            continue
        if item.canonical_tuple() != actual.canonical_tuple():
            issues.append({
                "item_id": item.item_id,
                "kind": "cell_mismatch",
                "listed": item.canonical_tuple(),
                "actual": actual.canonical_tuple(),
            })
    for item_id in fresh_by_id.keys() - listed_ids:
        issues.append({
            "item_id": item_id,
            "kind": "unlisted_reference",
            "actual": fresh_by_id[item_id].canonical_tuple(),
        })
    return issues


ORDER_TABLE_COLUMNS = [
    ("work_order_id", "工单"),
    ("tree_id", "源树"),
    ("source_dtb", "源 DTB"),
    ("source_node_path", "实际引用源节点路径(真实提供者)"),
    ("consumer_source_path", "引用设备节点路径"),
    ("property", "属性名"),
    ("cell_position", "引用单元位置(从零计数)"),
    ("entry_index", "条目序号(0基)"),
    ("provider_param_cells", "提供者参数单元数"),
    ("phandle", "源 phandle"),
    ("param_values", "参数原值"),
]


def order_rows(orders: Iterable[WorkOrder]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for order in orders:
        for item in order.items:
            rows.append({
                "work_order_id": order.work_order_id,
                "tree_id": order.tree_id,
                "source_dtb": order.source_dtb,
                "source_node_path": item.source_node_path or "<unresolved>",
                "consumer_source_path": item.consumer_source_path,
                "property": item.property,
                "cell_position": item.cell_position,
                "entry_index": item.entry_index,
                "provider_param_cells": (
                    item.provider_param_cells
                    if item.provider_param_cells is not None else "?"
                ),
                "phandle": item.phandle if item.phandle is not None else "?",
                "param_values": list(item.param_values),
                "item_id": item.item_id,
                "resolved": item.resolved,
            })
    return rows


def render_order_table(orders: Iterable[WorkOrder], fmt: str = "markdown") -> str:
    rows = order_rows(orders)
    if fmt == "json":
        import json
        return json.dumps(rows, ensure_ascii=False, indent=2)
    if fmt == "csv":
        import csv
        import io
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow([label for _, label in ORDER_TABLE_COLUMNS])
        for row in rows:
            writer.writerow([
                row[key] if not isinstance(row[key], list)
                else " ".join(str(value) for value in row[key])
                for key, _ in ORDER_TABLE_COLUMNS
            ])
        return buffer.getvalue()
    lines = [
        "| " + " | ".join(label for _, label in ORDER_TABLE_COLUMNS) + " |",
        "| " + " | ".join("---" for _ in ORDER_TABLE_COLUMNS) + " |",
    ]
    for row in rows:
        cells = []
        for key, _ in ORDER_TABLE_COLUMNS:
            value = row[key]
            if isinstance(value, list):
                value = "[" + ", ".join(str(v) for v in value) + "]"
            cells.append(str(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
