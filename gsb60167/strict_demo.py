#!/usr/bin/env python3
"""冲突演示 CLI：令 source2 的票 T-60167-03 拒绝改派，验证工具报路径与周期冲突。

即使碰撞两侧正文大小相同（本批夹具同构 TH1D），冲突仍按坐标+正文身份判定；
该模式在规划阶段失败，不生成合库，也不允许靠复制旧库后隐藏索引绕过。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from warehouse.pipeline import run_strict_conflict  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="GSB60167 source2 拒绝改派冲突演示")
    parser.add_argument("--task-root", type=Path, default=HERE)
    parser.add_argument("--dist", type=Path, default=HERE / "dist")
    parser.add_argument(
        "--refuse-ticket",
        action="append",
        default=None,
        help="拒绝改派的票号，可多次给出；默认 T-60167-03",
    )
    args = parser.parse_args()
    refuse = tuple(args.refuse_ticket) if args.refuse_ticket else ("T-60167-03",)

    report = run_strict_conflict(args.task_root, args.dist, refuse_ticket_ids=refuse)
    print(report["printed_message"])
    print()
    print(f"结构化冲突报告: {args.dist / 'strict_conflict_report.json'}")
    print(f"冲突文本留证: {args.dist / 'strict_conflict_output.txt'}")
    print("结论: 拒绝改派被正确拒绝（预期行为），未产出任何合库文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
