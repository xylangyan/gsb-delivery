#!/usr/bin/env python3
"""交付 CLI：生成/读取批准表与票 -> 最少改派合库 -> 压缩正文包 -> 核对清单/清单 JSON。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from warehouse.pipeline import run_shipment  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="GSB60167 获批直方图合库交付")
    parser.add_argument("--task-root", type=Path, default=HERE,
                        help="含 inputs/approval_table.csv 与 inputs/tickets.json 的任务目录")
    parser.add_argument("--dist", type=Path, default=HERE / "dist", help="产物输出目录")
    args = parser.parse_args()

    manifest = run_shipment(args.task_root, args.dist)
    selection = manifest["plan_selection"]
    print("=" * 78)
    print("交付完成：采用改派票数最少的方案")
    print(f"  选中方案: {selection['selected_option_id']} "
          f"（改派票 {selection['minimum_reassignment_tickets']} 张）")
    for option in selection["options"]:
        flag = " *SELECTED*" if option["selected"] else (" [infeasible]" if not option["feasible"] else "")
        print(f"  - {option['option_id']}: reassign={option['reassign_count']} "
              f"feasible={option['feasible']}{flag}")
        for placement in option["placements"]:
            print(f"      {placement['ticket_id']} -> {placement['target_file']}::"
                  f"{placement['query_cycle']} (marker={placement['content_marker']}, "
                  f"reassigned={placement['reassigned']}, {placement['choice_label']})")
    print("-" * 78)
    print(f"合库: {manifest['merged_library']['path']}")
    print(f"压缩正文包: {args.dist / manifest['body_archive']['file']}")
    print(f"核对清单: {args.dist / manifest['checklist']}")
    print(f"清单 JSON: {args.dist / 'manifest.json'}")
    print("下一步运行: python verify.py 进行独立 Uproot 重开校验")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
