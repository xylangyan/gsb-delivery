"""Command line interface for the facet ledger."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import engine
from .pipeline import run_scenario
from .report import render_markdown, write_report
from .store import load_packets


def _print_json(payload: Any) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="facetledger",
        description="整理本机保存的 pygbif 分面回包：冻结复查、桶位搬迁对账、缺口区间与发新整表前约束核验。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run-scenario", help="运行完整场景目录并写出 report.json / report.md")
    p_run.add_argument("scenario_dir", help="场景目录（含 packets/ frozen/ approvals/ signoffs/ query.json）")
    p_run.add_argument("--out", help="报告输出目录（默认 <scenario>/out）")
    p_run.add_argument("--no-wire-check", action="store_true", help="跳过 pygbif 本机替身参数核验")

    p_recheck = sub.add_parser("recheck", help="用指定冻结结果复查旧回条")
    p_recheck.add_argument("--packets", required=True)
    p_recheck.add_argument("--frozen", required=True)

    p_recon = sub.add_parser("reconcile", help="按搬迁单与签认对账新版分面")
    p_recon.add_argument("--packets", required=True)
    p_recon.add_argument("--query", required=True)
    p_recon.add_argument("--approvals", required=True)
    p_recon.add_argument("--signoffs", required=True)
    p_recon.add_argument("--brief")
    p_recon.add_argument("--out")

    p_batch = sub.add_parser("verify-batch", help="对一个批量签认只核受影响分面")
    p_batch.add_argument("--packets", required=True)
    p_batch.add_argument("--query", required=True)
    p_batch.add_argument("--approvals", required=True)
    p_batch.add_argument("--signoffs", required=True)
    p_batch.add_argument("--batch", required=True)
    p_batch.add_argument("--brief")

    p_plan = sub.add_parser("plan", help="生成并核验新整表请求参数（不发网络）")
    p_plan.add_argument("--query", required=True)
    p_plan.add_argument("--facet-limit", type=int, default=100)

    p_wire = sub.add_parser("wire-check", help="用旧 search 本机替身逐包核对实际发送参数")
    p_wire.add_argument("--packets", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "run-scenario":
        out_dir = args.out or str(Path(args.scenario_dir) / "out")
        report = run_scenario(args.scenario_dir, out_dir=out_dir, run_wire_check=not args.no_wire_check)
        outputs = report.pop("_outputs", {})
        print(render_markdown(report))
        print(f"\n[written] {outputs.get('report_json')}")
        print(f"[written] {outputs.get('report_md')}")
        return 0

    if args.command == "recheck":
        packets = load_packets(args.packets)
        frozen = engine.load_frozen(args.frozen)
        _print_json(engine.recheck_frozen(packets, frozen))
        return 0

    if args.command == "reconcile":
        packets = load_packets(args.packets)
        query = engine.load_query(args.query)
        grant_tables = engine.load_grant_tables(args.approvals)
        signoffs = engine.load_signoffs(args.signoffs)
        brief = engine.load_brief(args.brief)
        report = engine.reconcile(packets, query, grant_tables, signoffs, brief)
        if args.out:
            json_path, md_path = write_report({"ledger": report}, args.out)
            print(f"[written] {json_path}\n[written] {md_path}")
        _print_json(report)
        return 0

    if args.command == "verify-batch":
        packets = load_packets(args.packets)
        query = engine.load_query(args.query)
        grant_tables = engine.load_grant_tables(args.approvals)
        signoffs = engine.load_signoffs(args.signoffs)
        brief = engine.load_brief(args.brief)
        batch = next(
            (
                item
                for item in signoffs
                if str(item.get("batch_id") or item.get("id")) == args.batch
            ),
            None,
        )
        if batch is None:
            print(f"batch not found: {args.batch}", file=sys.stderr)
            return 2
        _print_json(engine.verify_batch(batch, packets, query, grant_tables, signoffs, brief))
        return 0

    if args.command == "plan":
        query = engine.load_query(args.query)
        _print_json(engine.build_full_table_plan(query, facet_limit=args.facet_limit))
        return 0

    if args.command == "wire-check":
        from .double import wire_check_packets

        packets = load_packets(args.packets)
        _print_json(wire_check_packets(packets))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
