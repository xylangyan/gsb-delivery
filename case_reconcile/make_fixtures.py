#!/usr/bin/env python3
"""生成工单小单的两份可重查夹具 bundle（正常情形 / 更正票8文件名情形）。

夹具数据就是题面明示的 A、B 原件与纸票 7、8：
- A：单帧，公共文件名/方法/tb_lineno 与 B 相同，f_lineno=90，采集机台=甲；
- B：同投影，f_lineno=99，采集机台=乙；
- 纸票 7：traceback 打印公共 tb_lineno，允许机台 [甲, 乙]；
- 纸票 8：同投影，只允许 [乙]；反事实版把 8 的实际文件名改成库存没有的路径。

运行：.venv/bin/python case_reconcile/make_fixtures.py
"""

from __future__ import annotations

import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import test_calibration as tc  # noqa: E402

FIX_DIR = os.path.join(_HERE, "fixtures")


def ticket_to_record(ticket: tc.rc.Ticket) -> dict:
    return {
        "号": ticket.tid,
        "工单次序": ticket.order,
        "品号": ticket.product,
        "全文": ticket.text,
        "允许的机台列表": list(ticket.machines),
        "strict": ticket.strict,
        "班": ticket.shift,
    }


def original_to_record(original: tc.rc.Original) -> dict:
    return dict(original.raw)


def write_bundle(name: str, tickets, originals, check_edge: str | None = None) -> str:
    bundle = {
        "说明": "GSB1109-PERSONAL-60153 题面小单校准夹具（A/B + 纸票7/8）",
        "tickets": [ticket_to_record(t) for t in tickets],
        "originals": [original_to_record(o) for o in originals],
    }
    if check_edge:
        bundle["check_edge"] = check_edge
    path = os.path.join(FIX_DIR, name)
    os.makedirs(FIX_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(bundle, handle, ensure_ascii=False, indent=2)
    print("written", path)
    return path


def main() -> int:
    tickets_normal, originals = tc.mini_case()
    write_bundle("mini_normal.json", tickets_normal, originals)

    tickets_cf, originals_cf = tc.mini_case(ticket8_text=tc.TICKET_8_UNKNOWN_TEXT)
    write_bundle("mini_counterfactual.json", tickets_cf, originals_cf, check_edge="7:A")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
