#!/usr/bin/env python3
"""GSB1109-PERSONAL-62269 入仓两路测点：最低费用补录选择与两份 Awkward 成品交付。

流水线（题面契约）：
  1. 读入按炉存储的 X/Y 两路不等长测点表，保留三种缺失语义：
     点级 None=待核(保下标)；炉级通道 None=整路缺席；[]=采到空列表。
  2. 读入批单(按整张计费、可一单一炉或一单一多炉)与两仓签署的字段状态台账。
  3. 逐张批单做“只在已明示位置改待核字段”的可行性评估（不重建任何数组，
     只在该单涉及的坐标上做符号模拟与签态核对），选出 (cost, order_id) 最小者。
  4. 仅对中选单落一次补录；炉册用 ak.zip(..., depth_limit=1) 装每炉原列，
     细件对同长度测点列表逐炉 ak.zip(..., optiontype_outside_record=True)，
     缺一路列表的炉次在细件外层保一个缺炉记录。
  5. 以 pickle 与 JSON 两种现有读法可复验的格式写出两份成品与决策台账。

无可行共用补录单时，写出造成不相容的原签单与逐条冲突，不产出成品。
"""

from __future__ import annotations

import argparse
import copy
import json
import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import awkward as ak

CHANNELS = ("X", "Y")


@dataclass
class OrderLine:
    furnace_id: str
    channel: str
    position: int
    value: Any

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OrderLine":
        return cls(
            furnace_id=str(raw["furnace_id"]),
            channel=str(raw["channel"]),
            position=int(raw["position"]),
            value=raw["value"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "furnace_id": self.furnace_id,
            "channel": self.channel,
            "position": self.position,
            "value": self.value,
        }


@dataclass
class Order:
    order_id: str
    cost: int
    lines: list[OrderLine]
    scope: str = ""
    prompt_label: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Order":
        return cls(
            order_id=str(raw["order_id"]),
            cost=int(raw["cost"]),
            lines=[OrderLine.from_dict(line) for line in raw.get("lines", [])],
            scope=str(raw.get("scope", "")),
            prompt_label=str(raw.get("prompt_label", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "cost": self.cost,
            "scope": self.scope,
            "prompt_label": self.prompt_label,
            "lines": [line.to_dict() for line in self.lines],
        }


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def furnace_index_map(furnaces: list[dict[str, Any]]) -> dict[str, int]:
    return {str(furnace["furnace_id"]): index for index, furnace in enumerate(furnaces)}


def check_source_precondition(furnaces: list[dict[str, Any]]) -> list[str]:
    """同一炉两路均在场时长度必须相等；返回结构性问题列表（空=满足）。"""
    problems: list[str] = []
    for furnace in furnaces:
        fid = str(furnace["furnace_id"])
        for channel in CHANNELS:
            value = furnace.get(channel)
            if value is not None and not isinstance(value, list):
                problems.append(f"{fid}.{channel} 既非列表也非 null: {type(value).__name__}")
        x_list = furnace.get("X")
        y_list = furnace.get("Y")
        if x_list is not None and y_list is not None and len(x_list) != len(y_list):
            problems.append(
                f"{fid} 两路均在场但长度不等: X={len(x_list)} Y={len(y_list)}"
            )
    return problems


def raw_point_value(furnace: dict[str, Any], channel: str, position: int) -> Any:
    channel_list = furnace.get(channel)
    if channel_list is None:
        return None
    if position < 0 or position >= len(channel_list):
        return "__OUT_OF_RANGE__"
    return channel_list[position]


def evaluate_order(
    order: Order,
    furnaces: list[dict[str, Any]],
    ledger_states: list[dict[str, Any]],
) -> dict[str, Any]:
    """符号评估一张批单：只模拟该单落位，不构建 Awkward 数组。"""
    index_by_id = furnace_index_map(furnaces)
    conflicts: list[dict[str, str]] = []
    patch_map: dict[tuple[str, str, int], Any] = {}

    seen_coordinates: set[tuple[str, str, int]] = set()
    for line in order.lines:
        coordinate = (line.furnace_id, line.channel, line.position)
        if coordinate in seen_coordinates:
            conflicts.append(
                {"code": "DUPLICATE_LINE_COORDINATE", "detail": f"{coordinate} 重复补录"}
            )
        seen_coordinates.add(coordinate)

        furnace_index = index_by_id.get(line.furnace_id)
        if furnace_index is None:
            conflicts.append(
                {
                    "code": "LINE_FURNACE_UNKNOWN",
                    "detail": f"批单 {order.order_id} 指向不存在的炉号 {line.furnace_id}",
                }
            )
            continue
        if line.channel not in CHANNELS:
            conflicts.append(
                {"code": "LINE_CHANNEL_UNKNOWN", "detail": f"未知通道 {line.channel}"}
            )
            continue

        furnace = furnaces[furnace_index]
        channel_list = furnace.get(line.channel)
        if channel_list is None:
            conflicts.append(
                {
                    "code": "LINE_TARGETS_ABSENT_CHANNEL",
                    "detail": (
                        f"{line.furnace_id}.{line.channel} 整路缺席，"
                        f"不得在 {line.position} 点位补录，不能拿别炉补位"
                    ),
                }
            )
            continue
        if line.position < 0 or line.position >= len(channel_list):
            conflicts.append(
                {
                    "code": "LINE_POSITION_OUT_OF_RANGE",
                    "detail": (
                        f"{line.furnace_id}.{line.channel} 长度 {len(channel_list)}，"
                        f"明示位置 {line.position} 不存在；补录不得改变长度或下标"
                    ),
                }
            )
            continue
        current = channel_list[line.position]
        if current is not None:
            conflicts.append(
                {
                    "code": "LINE_TARGET_NOT_PENDING",
                    "detail": (
                        f"{line.furnace_id}.{line.channel}[{line.position}] "
                        f"原值已确认={current!r}，补录只允许改待核(null)字段"
                    ),
                }
            )
            continue

        patch_map[coordinate] = line.value

    def final_value(fid: str, channel: str, position: int) -> Any:
        coordinate = (fid, channel, position)
        if coordinate in patch_map:
            return patch_map[coordinate]
        furnace = furnaces[index_by_id[fid]]
        return raw_point_value(furnace, channel, position)

    ledger_checks: list[dict[str, Any]] = []
    for state in ledger_states:
        warehouse = str(state.get("warehouse", ""))
        fid = str(state["furnace_id"])
        signed = str(state["signed_state"])
        channel = str(state.get("channel", "X"))
        check: dict[str, Any] = {
            "warehouse": warehouse,
            "furnace_id": fid,
            "channel": channel,
            "signed_state": signed,
            "ok": True,
            "detail": "",
        }

        if signed == "channel_absent":
            if furnaces[index_by_id[fid]].get(channel) is not None:
                check["ok"] = False
                check["detail"] = f"签态要求 {fid}.{channel} 整路缺席，源中却有列表"
            targeted = [
                line.to_dict()
                for line in order.lines
                if line.furnace_id == fid and line.channel == channel
            ]
            if targeted:
                check["ok"] = False
                check["detail"] = f"批单对整路缺席通道落点: {targeted}"
                conflicts.append(
                    {
                        "code": "VIOLATES_SIGNED_CHANNEL_ABSENT",
                        "detail": f"{order.order_id} 破坏 {fid}.{channel} 整路缺席签态",
                    }
                )

        elif signed == "list_empty":
            channel_list = furnaces[index_by_id[fid]].get(channel)
            if not isinstance(channel_list, list) or len(channel_list) != 0:
                check["ok"] = False
                check["detail"] = f"签态要求 {fid}.{channel} 为真正空列表"
            targeted = [
                line.to_dict()
                for line in order.lines
                if line.furnace_id == fid and line.channel == channel
            ]
            if targeted:
                check["ok"] = False
                check["detail"] = f"批单对空列表通道落点: {targeted}"
                conflicts.append(
                    {
                        "code": "VIOLATES_SIGNED_EMPTY_LIST",
                        "detail": f"{order.order_id} 破坏 {fid}.{channel} 空列表签态",
                    }
                )

        elif signed in ("confirmed", "pending_unconfirmed"):
            position = int(state["position"])
            value = final_value(fid, channel, position)
            if signed == "pending_unconfirmed":
                if value is not None:
                    check["ok"] = False
                    check["detail"] = (
                        f"{fid}.{channel}[{position}] 签态为仍未确认，"
                        f"该单模拟后值={value!r}（原位缺项被填平）"
                    )
                    conflicts.append(
                        {
                            "code": "VIOLATES_SIGNED_PENDING",
                            "detail": (
                                f"{order.order_id} 补了 {fid}.{channel}[{position}]，"
                                f"与两仓签署的仍未确认状态不相容"
                            ),
                        }
                    )
            else:
                expected = state.get("expected_value")
                if value is None:
                    check["ok"] = False
                    check["detail"] = (
                        f"{fid}.{channel}[{position}] 签态要求已确认"
                        f"{'' if expected is None else f'={expected}'}，模拟后仍为待核"
                    )
                    conflicts.append(
                        {
                            "code": "REQUIRED_CONFIRMATION_UNMET",
                            "detail": (
                                f"{order.order_id} 未满足 {fid}.{channel}[{position}] "
                                f"的已确认签态"
                            ),
                        }
                    )
                elif expected is not None and value != expected:
                    check["ok"] = False
                    check["detail"] = (
                        f"{fid}.{channel}[{position}] 签态值={expected}，"
                        f"模拟后值={value!r}"
                    )
                    conflicts.append(
                        {
                            "code": "SIGNED_VALUE_MISMATCH",
                            "detail": (
                                f"{order.order_id} 在 {fid}.{channel}[{position}] "
                                f"写入 {value!r}，与签态值 {expected} 不符"
                            ),
                        }
                    )
            check["observed_final_value"] = None if value == "__OUT_OF_RANGE__" else value

        ledger_checks.append(check)

    return {
        "order_id": order.order_id,
        "cost": order.cost,
        "scope": order.scope,
        "prompt_label": order.prompt_label,
        "lines": [line.to_dict() for line in order.lines],
        "feasible": not conflicts,
        "conflicts": conflicts,
        "ledger_checks": ledger_checks,
    }


def select_order(
    orders: list[Order],
    furnaces: list[dict[str, Any]],
    ledger_states: list[dict[str, Any]],
) -> tuple[Order | None, list[dict[str, Any]]]:
    evaluations = [evaluate_order(order, furnaces, ledger_states) for order in orders]
    feasible = [evaluation for evaluation in evaluations if evaluation["feasible"]]
    feasible_orders = [
        order for order, evaluation in zip(orders, evaluations) if evaluation["feasible"]
    ]
    if not feasible_orders:
        return None, evaluations
    winner = min(feasible_orders, key=lambda order: (order.cost, order.order_id))
    return winner, evaluations


def apply_order(furnaces: list[dict[str, Any]], order: Order) -> list[dict[str, Any]]:
    patched = copy.deepcopy(furnaces)
    index_by_id = furnace_index_map(patched)
    for line in order.lines:
        furnace = patched[index_by_id[line.furnace_id]]
        channel_list = furnace[line.channel]
        if channel_list is None or line.position >= len(channel_list):
            raise ValueError(f"拒绝非法补录落点: {line}")
        if channel_list[line.position] is not None:
            raise ValueError(f"拒绝覆盖已确认字段: {line}")
        channel_list[line.position] = line.value
    return patched


def build_furnace_book(patched_furnaces: list[dict[str, Any]]) -> ak.Array:
    """炉册：ak.zip depth_limit=1，每炉一条 record，X/Y 保持整段原列。"""
    furnace_ids = ak.Array([furnace["furnace_id"] for furnace in patched_furnaces])
    x_column = ak.Array([furnace["X"] for furnace in patched_furnaces])
    y_column = ak.Array([furnace["Y"] for furnace in patched_furnaces])
    return ak.zip(
        {"furnace_id": furnace_ids, "X": x_column, "Y": y_column},
        depth_limit=1,
    )


def build_quality_fine(patched_furnaces: list[dict[str, Any]]) -> ak.Array:
    """细件：逐炉对实际等长测点列表做 point 级 ak.zip。

    optiontype_outside_record=True 使任一路待核的点位成为原位缺记录
    （record 外 option），长度与下标不变；某炉一路整路缺席时，
    外层该炉槽位保一个缺炉记录(None)，不以别炉补位。
    """
    x_column = ak.Array([furnace["X"] for furnace in patched_furnaces])
    y_column = ak.Array([furnace["Y"] for furnace in patched_furnaces])
    frames: list[Any] = []
    for furnace_index, furnace in enumerate(patched_furnaces):
        if furnace["X"] is None or furnace["Y"] is None:
            frames.append(None)
            continue
        frames.append(
            ak.zip(
                {"X": x_column[furnace_index], "Y": y_column[furnace_index]},
                optiontype_outside_record=True,
            )
        )
    return ak.Array(frames)


def save_awkward_pickle(array: ak.Array, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        pickle.dump(array, handle)
    return path.stat().st_size


def save_awkward_json(array: ak.Array, path: Path) -> None:
    write_json(path, ak.to_list(array))


def coordinate_manifest(
    furnaces: list[dict[str, Any]], order: Order | None
) -> list[dict[str, Any]]:
    index_by_id = furnace_index_map(furnaces)
    patch_map: dict[tuple[str, str, int], tuple[str, OrderLine]] = {
        (line.furnace_id, line.channel, line.position): (order.order_id, line)
        for line in (order.lines if order else [])
    }
    manifest: list[dict[str, Any]] = []
    for furnace in furnaces:
        fid = str(furnace["furnace_id"])
        furnace_index = index_by_id[fid]
        furnace_no = furnace.get("furnace_no", furnace_index + 1)
        for channel in CHANNELS:
            channel_list = furnace.get(channel)
            if channel_list is None:
                manifest.append(
                    {
                        "furnace_id": fid,
                        "furnace_no": furnace_no,
                        "furnace_index": furnace_index,
                        "channel": channel,
                        "level": "channel",
                        "state": "channel_absent",
                    }
                )
                continue
            if len(channel_list) == 0:
                manifest.append(
                    {
                        "furnace_id": fid,
                        "furnace_no": furnace_no,
                        "furnace_index": furnace_index,
                        "channel": channel,
                        "level": "list",
                        "state": "list_empty",
                        "length": 0,
                    }
                )
            for position, raw_value in enumerate(channel_list):
                patch = patch_map.get((fid, channel, position))
                patched_line = patch[1] if patch else None
                manifest.append(
                    {
                        "furnace_id": fid,
                        "furnace_no": furnace_no,
                        "furnace_index": furnace_index,
                        "channel": channel,
                        "position": position,
                        "position_no": position + 1,
                        "level": "point",
                        "raw_state": "pending_unconfirmed" if raw_value is None else "confirmed",
                        "raw_value": raw_value,
                        "selected_order_id": patch[0] if patch else None,
                        "applied_value": patched_line.value if patched_line else raw_value,
                        "final_state": "confirmed" if (patched_line or raw_value is not None) else "pending_unconfirmed",
                    }
                )
    return manifest


def run(
    input_dir: Path,
    output_dir: Path,
    source_name: str = "source_sample.json",
    orders_name: str = "orders.json",
    signatures_name: str = "signatures.json",
) -> dict[str, Any]:
    source_doc = load_json(input_dir / source_name)
    orders_doc = load_json(input_dir / orders_name)
    signatures_doc = load_json(input_dir / signatures_name)

    furnaces = source_doc["furnaces"]
    source_problems = check_source_precondition(furnaces)
    if source_problems:
        raise ValueError("源不满足支持前提: " + "; ".join(source_problems))

    orders = [Order.from_dict(raw) for raw in orders_doc["orders"]]
    ledger_states = signatures_doc["states"]

    winner, evaluations = select_order(orders, furnaces, ledger_states)

    output_dir.mkdir(parents=True, exist_ok=True)
    audit_dir = output_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)

    decision: dict[str, Any] = {
        "task_id": "GSB1109-PERSONAL-62269",
        "tie_break_rule": orders_doc.get("tie_break", "minimum (cost, order_id)"),
        "source_sample": source_doc.get("sample_id", source_name),
        "order_evaluation": evaluations,
    }

    if winner is None:
        decision["status"] = "no_shared_supplement"
        decision["message"] = "没有与两仓签态相容的共用补录单；交造成不相容的原签单。"
        write_json(output_dir / "incompatible_orders.json", decision)
        write_json(output_dir / "decision.json", decision)
        return decision

    patched = apply_order(furnaces, winner)
    book = build_furnace_book(patched)
    fine = build_quality_fine(patched)

    raw_book = build_furnace_book(furnaces)

    book_pkl = output_dir / "furnace_book.pkl"
    fine_pkl = output_dir / "quality_fine.pkl"
    book_json = output_dir / "furnace_book.json"
    fine_json = output_dir / "quality_fine.json"
    book_parquet = output_dir / "furnace_book.parquet"
    fine_parquet = output_dir / "quality_fine.parquet"
    raw_book_json = audit_dir / "furnace_book_raw_original.json"
    raw_book_pkl = audit_dir / "furnace_book_raw_original.pkl"

    book_bytes = save_awkward_pickle(book, book_pkl)
    fine_bytes = save_awkward_pickle(fine, fine_pkl)
    save_awkward_json(book, book_json)
    save_awkward_json(fine, fine_json)
    save_awkward_json(raw_book, raw_book_json)
    save_awkward_pickle(raw_book, raw_book_pkl)

    parquet_available = False
    try:
        import pyarrow  # noqa: F401

        ak.to_parquet(book, book_parquet)
        ak.to_parquet(fine, fine_parquet)
        parquet_available = True
    except ImportError:
        pass

    book_product: dict[str, Any] = {
        "awkward_pickle": str(book_pkl.name),
        "json_reread": str(book_json.name),
        "ak_type": str(ak.type(book)),
        "pickle_bytes": book_bytes,
        "construction": "ak.zip({furnace_id,X,Y}, depth_limit=1)",
    }
    fine_product: dict[str, Any] = {
        "awkward_pickle": str(fine_pkl.name),
        "json_reread": str(fine_json.name),
        "ak_type": str(ak.type(fine)),
        "pickle_bytes": fine_bytes,
        "construction": "逐炉 ak.zip({X,Y}, optiontype_outside_record=True)；缺一路列表的炉次外层保 None 缺炉记录",
    }
    if parquet_available:
        book_product["parquet_reread"] = book_parquet.name
        fine_product["parquet_reread"] = fine_parquet.name

    decision.update(
        {
            "status": "delivered",
            "selected_order_id": winner.order_id,
            "selected_order": winner.to_dict(),
            "total_cost": winner.cost,
            "applied_lines": [line.to_dict() for line in winner.lines],
            "coordinate_manifest": coordinate_manifest(furnaces, winner),
            "products": {
                "furnace_book": book_product,
                "quality_fine": fine_product,
                "audit_raw_furnace_book": {
                    "awkward_pickle": str((audit_dir / raw_book_pkl.name).relative_to(output_dir)),
                    "json_reread": str((audit_dir / raw_book_json.name).relative_to(output_dir)),
                    "ak_type": str(ak.type(raw_book)),
                    "note": "未补录的原列炉册，留档证明三种缺失语义与唯一落点",
                },
            },
        }
    )
    write_json(output_dir / "decision.json", decision)
    return decision


def main(argv: list[str] | None = None) -> int:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=script_dir / "input")
    parser.add_argument("--output-dir", type=Path, default=script_dir / "output")
    args = parser.parse_args(argv)

    decision = run(args.input_dir, args.output_dir)
    if decision["status"] == "delivered":
        print(
            f"[solve] 选定补录单 {decision['selected_order_id']} "
            f"费用 {decision['total_cost']}；落点 "
            f"{[(l['furnace_id'], l['channel'], l['position'], l['value']) for l in decision['applied_lines']]}"
        )
        print(f"[solve] 炉册类型: {decision['products']['furnace_book']['ak_type']}")
        print(f"[solve] 细件类型: {decision['products']['quality_fine']['ak_type']}")
        print(f"[solve] 产物目录: {args.output_dir}")
        return 0
    print("[solve] 无共用补录，已写出不相容原签单: "
          f"{args.output_dir / 'incompatible_orders.json'}")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
