"""Command line entry: ``python -m surveyinspect <command>``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import scenarios as sc
from .area import inspect_point, inspect_window
from .artifacts import render_area_text, render_route_text, route_artifact, run_demo
from .report import dump_json
from .route import plan_route
from .selfcheck import all_passed, run_self_checks


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m surveyinspect",
        description="Rtree 巡检入口：矩形测区最多独立组数面积统计与路线交接规划",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("verify", help="运行题面全部断言自检")

    demo = sub.add_parser("demo", help="生成全部场景的 JSON/Markdown 产物")
    demo.add_argument(
        "--outdir",
        default="inspection_reports",
        help="产物目录（默认 inspection_reports）",
    )

    areas = sub.add_parser("areas", help="查询整块查验窗的分组面积")
    areas.add_argument("--scenario", choices=["s1", "s1-revoked"], default="s1")
    areas.add_argument(
        "--json", dest="json_path", default=None, help="可选 JSON 输出路径"
    )

    point = sub.add_parser("point", help="精确点查（半开边界）")
    point.add_argument(
        "--scenario",
        choices=["s1", "s1-revoked", "route-c", "route-blocked"],
        default="s1",
    )
    point.add_argument("--x", default="9")
    point.add_argument("--y", default="1/2")
    point.add_argument("--json", dest="json_path", default=None)

    route = sub.add_parser("route", help="规划路线交接链")
    route.add_argument("--scenario", choices=["blocked", "c"], default="c")
    route.add_argument("--json", dest="json_path", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "verify":
        results = run_self_checks()
        width = max(len(r.name) for r in results)
        for result in results:
            mark = "PASS" if result.ok else "FAIL"
            print(f"[{mark}] {result.name.ljust(width)} {result.detail}")
        print(f"\n{sum(r.ok for r in results)}/{len(results)} checks passed")
        return 0 if all_passed(results) else 1

    if args.command == "demo":
        paths = run_demo(args.outdir)
        print("generated products:")
        for path in paths:
            print(f"  {path}")
        results = run_self_checks()
        failed = [r for r in results if not r.ok]
        print(f"self-check: {len(results) - len(failed)}/{len(results)} passed")
        return 0 if not failed else 1

    if args.command == "areas":
        revoked = args.scenario == "s1-revoked"
        ledger, window = sc.s1_ledger(revoked=revoked)
        report = inspect_window(ledger, window, scenario=args.scenario)
        print(render_area_text(args.scenario, report))
        if args.json_path:
            dump_json(report.to_json(), Path(args.json_path))
            print(f"\nJSON -> {args.json_path}")
        return 0

    if args.command == "point":
        from .geometry import make_point, q_str

        point = make_point(args.x, args.y)
        if args.scenario in ("s1", "s1-revoked"):
            ledger, window = sc.s1_ledger(revoked=(args.scenario == "s1-revoked"))
        else:
            with_c = args.scenario == "route-c"
            ledger, window, _ = sc.route_ledger(with_backup_c=with_c)
        point_report = inspect_point(ledger, point, window, scenario=args.scenario)
        point_text = f"({q_str(point[0])}, {q_str(point[1])})"
        print(
            f"point {point_text} inside_window={point_report.inside_window} "
            f"max_groups={point_report.groups}"
        )
        print("coverage:", {k: v for k, v in point_report.coverage.items()})
        print("active edges:", list(point_report.active_edges))
        print("canonical matching:", point_report.matching)
        print("rtree raw candidates:", point_report.rtree_order_candidates)
        if args.json_path:
            dump_json(point_report.to_json(), Path(args.json_path))
            print(f"JSON -> {args.json_path}")
        return 0

    if args.command == "route":
        with_c = args.scenario == "c"
        ledger, _, route = sc.route_ledger(with_backup_c=with_c)
        plan = plan_route(ledger, route, scenario=f"route-{args.scenario}")
        print(render_route_text(plan, ledger))
        if args.json_path:
            dump_json(route_artifact(plan, ledger), Path(args.json_path))
            print(f"\nJSON -> {args.json_path}")
        return 0 if plan.status in ("reachable", "blocked") else 2

    parser.error(f"unknown command {args.command}")  # pragma: no cover
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
