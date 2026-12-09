"""Command line entry: ``python -m receiving_station demo [--out DIR]`` and
``python -m receiving_station growth [--base N] [--factor 10]``."""

from __future__ import annotations

import argparse
import json
import sys
import typing as tp

from .growth import run_growth_probe
from .scenario import DEFAULT_REPORT_DIR, run_canonical_demo


def _cmd_demo(args: argparse.Namespace) -> int:
    report = run_canonical_demo(args.out)
    print(json.dumps(
        {
            "success": report["success"],
            "out_dir": str(report.get("out_dir") or args.out or DEFAULT_REPORT_DIR),
            "violations": report["violations"],
            "orders": {
                oid: {"status": f["status"], "delivery": bool(f["delivery"])}
                for oid, f in report["orders"].items()
            },
            "history_counts": report["history_counts"],
        },
        ensure_ascii=False,
        indent=2,
    ))
    if not report["success"]:
        print("CANONICAL SCENARIO FAILED:", report["violations"], file=sys.stderr)
        return 1
    print(f"报告已写入: {args.out}/report.json 与 {args.out}/report.md")
    return 0


def _cmd_growth(args: argparse.Namespace) -> int:
    evidence = run_growth_probe(
        base_orders=args.base,
        factor=args.factor,
        stages_per_order=args.stages,
        out_dir=args.out,
    )
    print(json.dumps(evidence, ensure_ascii=False, indent=2, default=str))
    within_cap = evidence["active_window_during_archive"]["within_cap"]
    cap_ok = evidence["active_window_cap"]["rejected_129th"] and \
        evidence["active_window_cap"]["active_after_replacement"] == evidence["parameters"]["window_size"]
    return 0 if within_cap and cap_ok else 1


def main(argv: tp.Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="receiving_station",
        description="pypeln 收件站：独立工单阶段检验、回条结算与撤回/历史隔离",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行 A/B/C 规范场景并写出报告")
    p_demo.add_argument("--out", default=DEFAULT_REPORT_DIR, help="报告目录")
    p_demo.set_defaults(func=_cmd_demo)

    p_growth = sub.add_parser("growth", help="运行历史增长/内存探针")
    p_growth.add_argument("--out", default="receiving_station_growth")
    p_growth.add_argument("--base", type=int, default=20)
    p_growth.add_argument("--factor", type=int, default=10)
    p_growth.add_argument("--stages", type=int, default=2)
    p_growth.set_defaults(func=_cmd_growth)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
