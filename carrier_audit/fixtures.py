"""Canonical case fixtures for the GSB1109-PERSONAL-60040 carrier audit.

The small sample is the window specified verbatim by the task prompt (CD only,
CD starts low, mask zero on beat 1, CD-change-only mask on beat 2 with one
normal sample and one forced read declared as the same physical sample, the
forced zero reply, the independent second-device reading, and the
notification-first receipt variant).

The correction and large-roll fixtures instantiate the structures the prompt
requires (listed adjacent equidistant offset candidates, one head with several
gates, long status-action-free byte ranges). Their status bytes are produced
by replaying the ground-truth pin process through the native
:class:`serial.rfc2217.PortManager` bridge, so the archived record and the
verification harness share one real protocol process.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .bridge import replay_window
from .model import _parse_correction, _parse_window


def _mask_change(order: int, t: float, mask: int, note: str) -> dict[str, Any]:
    return {"order": order, "type": "mask_change", "t": t, "mask": mask, "note": note}


def small_original_doc() -> dict[str, Any]:
    return {
        "case_id": "small-original",
        "title": "小样·原回执顺序（仅库内 RFC2217 记录）",
        "head_id": "H-small-CD",
        "step_seconds": 1.0,
        "origin": {"t": 0.0, "cd": 0, "note": "窗口从桥上次记下的状态开始：起始 CD 低"},
        "status_log_complete": True,
        "note": (
            "第一拍掩码为零，只采样不发出变化，字节 a 取这拍电平；第二拍切到只要 CD "
            "变化位(0x08)，普通采样 b 与强制读声明同一物理样次；除强制回报零值(0x00)外"
            "没有状态消息。"
        ),
        "timeline": [
            _mask_change(1, 0.5, 0x00, "第一拍掩码为零"),
            {
                "order": 2,
                "type": "pin_read",
                "t": 1.0,
                "slot": 1,
                "mask": 0x00,
                "forced": False,
                "trigger": None,
                "status_byte": None,
                "sample_id": "beat1",
                "byte_id": "a",
                "note": "第一拍普通采样；桥在该时格读过引脚，掩码零故无状态报文，内部基线推进到本拍电平",
            },
            _mask_change(3, 2.0, 0x08, "第二拍切到只要 CD 变化位 MODEMSTATE_MASK_CD_CHANGE"),
            {
                "order": 4,
                "type": "pin_read",
                "t": 2.5,
                "slot": 2,
                "mask": 0x08,
                "forced": True,
                "trigger": "forced",
                "status_byte": 0x00,
                "sample_id": "beat2",
                "byte_id": "b",
                "note": "第二拍普通采样 b 与强制状态查询声明同一物理样次；强制回报零值是掩码后的字节",
            },
        ],
    }


def small_meter_doc() -> dict[str, Any]:
    doc = small_original_doc()
    doc["case_id"] = "small-original-meter"
    doc["title"] = "小样·原回执顺序 + 第二装置独立抄表确认第二拍 CD 高"
    doc["timeline"].append(
        {
            "order": 5,
            "type": "independent_reading",
            "t": 2.8,
            "cd": 1,
            "target_sample": "beat2",
            "instrument": "另一台独立装置抄表",
            "note": "对第二拍的独立装置抄表，确认这拍 CD 为高（补件）",
        }
    )
    return doc


def small_reordered_doc(with_meter: bool = False) -> dict[str, Any]:
    timeline: list[dict[str, Any]] = [
        _mask_change(1, 0.5, 0x00, "第一拍掩码为零"),
        {
            "order": 2,
            "type": "pin_read",
            "t": 1.0,
            "slot": 1,
            "mask": 0x00,
            "forced": False,
            "trigger": None,
            "status_byte": None,
            "sample_id": "beat1",
            "byte_id": "a",
            "note": "第一拍普通采样 a；掩码零静默读，桥内部基线推进到 L1",
        },
        _mask_change(3, 2.0, 0x08, "第二拍切到只要 CD 变化位"),
        {
            "order": 4,
            "type": "pin_read",
            "t": 2.2,
            "slot": 2,
            "mask": 0x08,
            "forced": False,
            "trigger": "notify",
            "status_byte": 0x08,
            "note": "回执顺序变体：先到 CD 变化通知；掩码 0x08 只回变化位，不含当前 CD 电平",
        },
        {
            "order": 5,
            "type": "pin_read",
            "t": 2.6,
            "slot": 3,
            "mask": 0x08,
            "forced": True,
            "trigger": "forced",
            "status_byte": 0x00,
            "sample_id": "beat2",
            "byte_id": "b",
            "note": "随后强制回报零；普通采样 b 与该强制读同一物理样次，零值表示相对新基线无变化位",
        },
    ]
    case_id = "small-reordered"
    title = "小样·回执改为先变化通知后强制零（两拍电平必须相反）"
    if with_meter:
        case_id = "small-reordered-meter"
        title += "；再补第二拍独立抄表 CD 高"
        timeline.append(
            {
                "order": 6,
                "type": "independent_reading",
                "t": 2.9,
                "cd": 1,
                "target_sample": "beat2",
                "instrument": "另一台独立装置抄表",
                "note": "同一补件加到变体上：第二拍 CD 高，则第一拍必为低",
            }
        )
    return {
        "case_id": case_id,
        "title": title,
        "head_id": "H-small-CD",
        "step_seconds": 1.0,
        "origin": {"t": 0.0, "cd": 0, "note": "起始 CD 低"},
        "status_log_complete": True,
        "note": "回执顺序改变后不能照搬原顺序的共同判断：变化通知先把基线翻到新电平，"
        "其后强制零确认稳定在新电平，故 a 与 b 电平相反。",
        "timeline": timeline,
    }


CORRECTION_TRUTH_SLOT_LEVELS = {0: 0, 1: 0, 2: 1, 3: 1, 4: 0, 5: 0, 6: 1}


def correction_doc() -> dict[str, Any]:
    timeline = [
        _mask_change(1, 0.5, 0x00, "旧秒表窗口起始掩码为零"),
        {
            "order": 2,
            "type": "pin_read",
            "t": 1.0,
            "slot": 1,
            "mask": 0x00,
            "forced": False,
            "trigger": None,
            "status_byte": None,
            "note": "s1 掩码零静默读；其电平由整窗状态链在 s6 全掩码报告上锚定",
        },
        _mask_change(3, 1.5, 0x08, "切到只要 CD 变化位"),
        {
            "order": 4,
            "type": "pin_read",
            "t": 2.0,
            "slot": 2,
            "mask": 0x08,
            "forced": False,
            "trigger": "notify",
            "status_byte": 0x08,
            "note": "s2 真实过程 0->1：变化通知只带 CD_CHANGE 位",
        },
        {
            "order": 5,
            "type": "pin_read",
            "t": 3.0,
            "slot": 3,
            "mask": 0x08,
            "forced": True,
            "trigger": "forced",
            "status_byte": 0x00,
            "note": "s3 稳定高：强制回报被掩码成 0x00（当前 CD 位 0x80 被掩码去掉）",
        },
        {
            "order": 6,
            "type": "pin_read",
            "t": 4.0,
            "slot": 4,
            "mask": 0x08,
            "forced": False,
            "trigger": "notify",
            "status_byte": 0x08,
            "note": "s4 真实过程 1->0：变化通知 0x08",
        },
        {
            "order": 7,
            "type": "pin_read",
            "t": 5.0,
            "slot": 5,
            "mask": 0x08,
            "forced": True,
            "trigger": "forced",
            "status_byte": 0x00,
            "note": "s5 稳定低：强制回报 0x00",
        },
        _mask_change(8, 5.5, 0xFF, "切回全调制解调器状态掩码"),
        {
            "order": 9,
            "type": "pin_read",
            "t": 6.0,
            "slot": 6,
            "mask": 0xFF,
            "forced": False,
            "trigger": "notify",
            "status_byte": 0x88,
            "note": "s6 真实过程 0->1：全掩码通知同时带当前 CD 高(0x80)与变化位(0x08)",
        },
    ]
    return {
        "case_id": "correction-stopwatch-H7",
        "head_id": "H-7",
        "step_seconds": 1.0,
        "old_offset": 0,
        "candidates": [0, 1, 2, 3],
        "note": (
            "旧字节至状态秒表更正：只能在列明的相邻等步偏移位置 [0,+1,+2,+3]（单位 Δ）"
            "中择一个偏移；同一采集头 H-7 的 G1..G4 四个关卡一同改。"
        ),
        "window": {
            "case_id": "correction-window-H7",
            "title": "H-7 旧秒表对应的状态窗口",
            "head_id": "H-7",
            "step_seconds": 1.0,
            "origin": {"t": 0.0, "cd": 0},
            "status_log_complete": True,
            "timeline": timeline,
        },
        "gates": [
            {"gate_id": "G1", "byte_id": "c1", "byte_position": 0, "observed_cd": 1,
             "note": "采集头抄表：c1 物理样次实际采样 CD=高"},
            {"gate_id": "G2", "byte_id": "c2", "byte_position": 1, "observed_cd": 1,
             "note": "c2 实际采样 CD=高"},
            {"gate_id": "G3", "byte_id": "c3", "byte_position": 2, "observed_cd": 0,
             "note": "c3 实际采样 CD=低"},
            {"gate_id": "G4", "byte_id": "c4", "byte_position": 3, "observed_cd": 0,
             "note": "c4 实际采样 CD=低"},
        ],
    }


ROLL_BYTE_COUNT = 96
ROLL_TRUTH_SLOTS = {
    **{slot: 0 for slot in range(0, 16)},
    **{slot: 1 for slot in range(16, 40)},
    **{slot: 0 for slot in range(40, 56)},
    **{slot: 1 for slot in range(56, 80)},
    **{slot: 0 for slot in range(80, 96)},
}

ROLL_READ_SCHEDULE = [
    {"order": 1, "slot": 15, "mask": 0x00, "forced": False, "trigger": None},
    {"order": 2, "slot": 16, "mask": 0x08, "forced": False, "trigger": "notify"},
    {"order": 3, "slot": 30, "mask": 0x08, "forced": True, "trigger": "forced"},
    {"order": 4, "slot": 39, "mask": 0x08, "forced": False, "trigger": "notify"},
    {"order": 5, "slot": 40, "mask": 0xFF, "forced": False, "trigger": "notify"},
    {"order": 6, "slot": 47, "mask": 0xFF, "forced": True, "trigger": "forced"},
    {"order": 7, "slot": 55, "mask": 0xFF, "forced": False, "trigger": "notify"},
    {"order": 8, "slot": 56, "mask": 0xFF, "forced": False, "trigger": "notify"},
    {"order": 9, "slot": 70, "mask": 0xFF, "forced": True, "trigger": "forced"},
    {"order": 10, "slot": 79, "mask": 0xFF, "forced": False, "trigger": "notify"},
    {"order": 11, "slot": 80, "mask": 0xFF, "forced": False, "trigger": "notify"},
    {"order": 12, "slot": 90, "mask": 0xFF, "forced": True, "trigger": "forced"},
]

ROLL_EXPECTED_PAYLOADS = [None, 0x08, 0x00, None, 0x08, 0x00, None, 0x88, 0x80, None, 0x08, 0x00]


def build_roll_doc() -> tuple[dict[str, Any], list[int]]:
    """Build the large-roll document, authoring status bytes via the native bridge."""
    bytes_entries = [
        {
            "byte_id": f"B{index:03d}",
            "t": float(index),
            "slot": index,
            "data_hex": f"{(index * 7 + 3) % 256:02x}",
        }
        for index in range(ROLL_BYTE_COUNT)
    ]
    draft_timeline: list[dict[str, Any]] = []
    levels: list[int] = []
    for entry in ROLL_READ_SCHEDULE:
        slot = entry["slot"]
        level = ROLL_TRUTH_SLOTS[slot]
        levels.append(level)
        draft_timeline.append(
            {
                "order": entry["order"],
                "type": "pin_read",
                "t": float(slot),
                "slot": slot,
                "mask": entry["mask"],
                "forced": entry["forced"],
                "trigger": entry["trigger"],
                "status_byte": None,
            }
        )
    draft = {
        "case_id": "large-roll",
        "title": "大卷·96 字节等步记录与稀疏状态动作",
        "head_id": "H-big-roll",
        "step_seconds": 1.0,
        "origin": {"t": 0.0, "cd": 0},
        "status_log_complete": True,
        "designated_byte": "B047",
        "bytes": bytes_entries,
        "timeline": draft_timeline,
        "note": (
            "载波段：B000-B015 低、B016-B039 高、B040-B055 低、B056-B079 高、"
            "B080-B095 低；状态动作只集中在列出的时格，其余段按字节号段/等步时段出账。"
        ),
    }
    draft_window = _parse_window(draft)
    replay = replay_window(draft_window, levels)
    authored = list(replay.per_read_payloads)
    if authored != ROLL_EXPECTED_PAYLOADS:
        raise RuntimeError(
            "large-roll bridge authoring mismatch: "
            f"authored={[None if b is None else f'0x{b:02x}' for b in authored]} "
            f"expected={[None if b is None else f'0x{b:02x}' for b in ROLL_EXPECTED_PAYLOADS]}"
        )
    timeline: list[dict[str, Any]] = [
        _mask_change(0, 14.5, 0x00, "进入首个动作段前掩码为零")
    ]
    for entry, payload in zip(ROLL_READ_SCHEDULE, authored):
        timeline.append(
            {
                "order": entry["order"] + 1,
                "type": "pin_read",
                "t": float(entry["slot"]),
                "slot": entry["slot"],
                "mask": entry["mask"],
                "forced": entry["forced"],
                "trigger": entry["trigger"],
                "status_byte": payload,
            }
        )
    doc = dict(draft)
    doc["timeline"] = timeline
    return doc, levels


def all_case_docs() -> dict[str, Any]:
    roll_doc, _ = build_roll_doc()
    return {
        "small_cases": [
            small_original_doc(),
            small_meter_doc(),
            small_reordered_doc(False),
            small_reordered_doc(True),
        ],
        "correction": correction_doc(),
        "roll": roll_doc,
    }


def write_case_files(directory: str | Path) -> list[Path]:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    files = {
        "small_sample_original.json": small_original_doc(),
        "small_sample_meter.json": small_meter_doc(),
        "small_sample_reordered.json": small_reordered_doc(False),
        "small_sample_reordered_meter.json": small_reordered_doc(True),
        "correction_case.json": correction_doc(),
        "large_roll.json": build_roll_doc()[0],
        "carrier_audit_bundle.json": all_case_docs(),
    }
    for name, doc in files.items():
        path = directory / name
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written.append(path)
    return written


def load_correction_fixture():
    return _parse_correction(correction_doc())


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parent.parent / "cases")
    for path in write_case_files(target):
        print(path)
