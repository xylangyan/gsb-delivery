"""Command line entry point for clock-segment MDF reconciliation.

Examples
--------
Build and verify the built-in reference case::

    python -m mdfreader.clockrecon.cli make-reference examples/clock-reconcile

Reconcile a real case directory (MDF volumes + reports + manifests)::

    python -m mdfreader.clockrecon.cli reconcile /path/to/case --out result/

Inspect an MDF volume's groups and clock resets::

    python -m mdfreader.clockrecon.cli inspect roll.mf4

Run the memory/time budget benchmark::

    python -m mdfreader.clockrecon.cli bench --records 8000000
"""

from __future__ import annotations

import argparse
import json
import resource
import sys
from pathlib import Path
from typing import Any

from .caseio import load_case_dir
from .compare import reconcile_case
from .reference_case import build_reference_case
from .report_writer import render_markdown, write_report


def _rss_mib() -> float:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # On macOS ru_maxrss is reported in bytes; on Linux in KiB.
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024.0


def _parse_window(text: str) -> dict[str, float]:
    if ":" in text:
        start, end = text.split(":", 1)
    elif ".." in text:
        start, end = text.split("..", 1)
    else:
        raise argparse.ArgumentTypeError(f"window must be START:END, got {text!r}")
    return {"window_id": f"CLI-{start}-{end}", "start_s": float(start), "end_s": float(end)}


def _cmd_make_reference(args: argparse.Namespace) -> int:
    case_dir = build_reference_case(args.dir)
    print(f"reference case written to {case_dir}")
    if not args.no_run:
        bundle = load_case_dir(case_dir)
        result = reconcile_case(bundle)
        result["resource"]["peak_rss_mib"] = round(_rss_mib(), 2)
        result["resource"]["within_memory_budget"] = result["resource"]["peak_rss_mib"] <= 96.0
        out_dir = Path(args.dir) / "out"
        json_path, md_path = write_report(result, out_dir)
        print(f"JSON report: {json_path}")
        print(f"Markdown report: {md_path}")
        _print_summary(result)
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    bundle = load_case_dir(args.case_dir)
    overrides = [_parse_window(w) for w in args.window] if args.window else None
    result = reconcile_case(bundle, windows_override=overrides)
    result["resource"]["peak_rss_mib"] = round(_rss_mib(), 2)
    result["resource"]["within_memory_budget"] = result["resource"]["peak_rss_mib"] <= 96.0
    if args.out:
        json_path, md_path = write_report(result, args.out)
        print(f"JSON report: {json_path}")
        print(f"Markdown report: {md_path}")
    if args.print_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(result))
    _print_summary(result)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    from .mdf_window import WindowedMDF

    with WindowedMDF(args.path) as reader:
        for group in reader.groups():
            print(
                f"DG={group.dg} CG={group.cg} records={group.record_count} "
                f"data_bytes/rec={group.data_bytes_per_record} "
                f"invalid_bytes/rec={group.invalid_bytes_per_record} "
                f"stride={group.physical_stride} chunks={len(group.data_chunks)}"
            )
            for name, channel in group.channels.items():
                print(
                    f"  - {name!r}: sync={channel.sync_type} type={channel.cn_type} "
                    f"dtype={channel.data_type} bit={channel.bit_count} "
                    f"byte_off={channel.byte_offset} bit_off={channel.bit_offset} "
                    f"flags={channel.flags} invalid_bit={channel.invalid_bit_pos} unit={channel.unit!r}"
                )
            for channel_name in group.channels:
                resets = reader.find_reset_indices(group, channel_name)
                if resets:
                    print(f"  resets on {channel_name!r}: {len(resets)}")
                    for reset in resets[:20]:
                        print(
                            f"    at record {reset['at_record']}: "
                            f"{reset['from_value_s']} -> {reset['to_value_s']} "
                            f"(jump {reset['jump_s']:g} s)"
                        )
                    legs = reader.legs_from_resets(group, channel_name, resets)
                    for leg in legs:
                        print(
                            f"    leg {leg['leg_index']}: records [{leg['record_start']},"
                            f"{leg['record_end']}) local {leg['local_start_s']}..{leg['local_end_s']}"
                        )
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    from .benchmark import run_benchmark

    report = run_benchmark(
        path=args.path or None,
        n_records=args.records,
        work_dir=args.work_dir,
        build=not args.no_build,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report.get("within_time_budget") and report.get("within_memory_budget") else 2


def _print_summary(result: dict[str, Any]) -> None:
    print("\n=== reconciliation summary ===")
    for comp in result.get("comparisons", []):
        print(
            f"{comp['comparison_id']} window {comp['window_id']}: "
            f"match={len(comp['match_intervals'])} "
            f"mismatch={len(comp['mismatch_intervals'])} "
            f"incomparable={len(comp['incomparable_intervals'])} "
            f"boundary_hits={len(comp['boundary_hits'])}"
        )
    replay = result.get("old_report_replay")
    if replay:
        print(f"old report replay identical: {replay['identical']}")
    new_eval = result.get("new_report_evaluation")
    if new_eval:
        print(
            f"new report claims: supported={new_eval['supported']} "
            f"contradicted={new_eval['contradicted']}"
        )
    for check in result.get("overlap_checks", []):
        print(f"overlap {check.get('check_id')}: {check.get('status')}")
    resource = result.get("resource", {})
    if resource.get("peak_rss_mib") is not None:
        print(f"peak RSS: {resource['peak_rss_mib']} MiB (budget 96)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mdfreader.clockrecon",
        description="Clock-segment aware MDF inspection reconciliation",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ref = sub.add_parser("make-reference", help="generate the deterministic reference case")
    p_ref.add_argument("dir", help="output directory for the reference case")
    p_ref.add_argument("--no-run", action="store_true", help="only write files, do not reconcile")
    p_ref.set_defaults(func=_cmd_make_reference)

    p_rec = sub.add_parser("reconcile", help="reconcile a case directory")
    p_rec.add_argument("case_dir", help="case directory containing MDFs and reports")
    p_rec.add_argument("--out", help="directory for reconciliation_result.json/.md")
    p_rec.add_argument("--window", action="append", default=[], help="override window START:END (repeatable)")
    p_rec.add_argument("--print-json", action="store_true", help="print full JSON to stdout")
    p_rec.set_defaults(func=_cmd_reconcile)

    p_ins = sub.add_parser("inspect", help="inspect MDF groups and clock resets")
    p_ins.add_argument("path", help="MDF volume path")
    p_ins.set_defaults(func=_cmd_inspect)

    p_bench = sub.add_parser("bench", help="run memory/time budget benchmark")
    p_bench.add_argument("--path", help="existing big MDF path (built under work-dir if omitted)")
    p_bench.add_argument("--records", type=int, default=8_000_000)
    p_bench.add_argument("--work-dir", default="work/bench")
    p_bench.add_argument("--no-build", action="store_true")
    p_bench.add_argument("--out", help="write benchmark JSON to this path")
    p_bench.set_defaults(func=_cmd_bench)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
