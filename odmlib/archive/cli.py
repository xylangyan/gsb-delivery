"""Command line interface for the Define-XML batch archive reconciliation desk.

Examples
--------
Generate and reconcile the small narrative case:

    python -m odmlib.archive.cli demo --dir /tmp/gsb62357-demo

Run a full streaming review of an existing case directory:

    python -m odmlib.archive.cli run --case /tmp/case --out /tmp/out

Apply corrected signatures to three batches using a prior state:

    python -m odmlib.archive.cli correct --case /tmp/case --out /tmp/out-inc \
        --state /tmp/state --batches BATCH-STORY-CONFIRM,BATCH-STORY-AMBIG,BATCH-STORY-CONTRA

Run the 120,000-row correction experiment with resource evidence:

    python -m odmlib.archive.cli bench --rows 120000 --work /tmp/gsb62357-bench
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from typing import Any, Optional

from .incremental import run_correction_experiment
from .runner import run_reconciliation, run_streaming, write_report_outputs
from .scenario import STORY_BATCHES, build_scenario


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_demo(args: argparse.Namespace) -> int:
    case_dir = args.dir or os.path.join(tempfile.gettempdir(), "gsb62357_demo_case")
    spec = build_scenario(case_dir, narrative_only=not args.with_scale, total_rows=args.rows)
    report = run_reconciliation(case_dir)
    out_dir = args.out or os.path.join(case_dir, "out")
    paths = write_report_outputs(report, out_dir)
    payload = {
        "case_dir": spec.case_dir,
        "row_count": spec.row_count,
        "status_counts": report.status_counts(),
        "batch_status_counts": report.batch_status_counts(),
        "outputs": paths,
        "story": [
            {
                "measurement_id": resolution.measurement_id,
                "status": resolution.status,
                "common_value_exact": resolution.common_value_exact,
                "candidates": resolution.candidates,
                "reasons": resolution.reasons,
            }
            for resolution in report.resolutions
            if resolution.measurement_id.startswith("M-STORY")
        ],
        "blank_entries": [
            {
                "summary_id": entry.summary_id,
                "item_ref": entry.item_ref,
                "presence": entry.presence,
                "clause_locator": entry.clause.get("locator"),
            }
            for entry in report.entries
            if entry.presence == "explicit_blank"
        ],
        "collision_entries": [
            {
                "summary_id": entry.summary_id,
                "table_oid": entry.table_oid,
                "item_ref": entry.item_ref,
                "value": entry.value,
                "clause_locator": entry.clause.get("locator"),
            }
            for entry in report.entries
            if entry.summary_id in {"S-STORY-CTRL-LB", "S-STORY-CTRL-VS"}
        ],
    }
    _print_json(payload)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    result = run_streaming(
        args.case,
        args.out,
        state_dir=args.state,
        corrections_path=args.corrections,
    )
    _print_json({
        "mode": result.stats.mode,
        "out_dir": result.out_dir,
        "report_path": result.report_path,
        "status_counts": result.status_counts,
        "batch_status_counts": result.batch_status_counts,
        "stats": result.stats.to_dict(),
        "outputs": result.output_paths,
    })
    return 0


def cmd_correct(args: argparse.Namespace) -> int:
    batches = [item.strip() for item in args.batches.split(",") if item.strip()] or list(STORY_BATCHES)
    if not args.state:
        raise SystemExit("correct requires --state pointing at the prior full-run state directory")
    result = run_streaming(
        args.case,
        args.out,
        state_dir=args.state,
        corrections_path=args.corrections,
        targeted_batches=batches,
    )
    _print_json({
        "mode": result.stats.mode,
        "targeted_batches": batches,
        "out_dir": result.out_dir,
        "report_path": result.report_path,
        "status_counts": result.status_counts,
        "batch_status_counts": result.batch_status_counts,
        "stats": result.stats.to_dict(),
        "outputs": result.output_paths,
    })
    return 0 if result.status_counts else 0


def cmd_bench(args: argparse.Namespace) -> int:
    work_dir = args.work or os.path.join(tempfile.gettempdir(), "gsb62357_bench")
    result = run_correction_experiment(work_dir, total_rows=args.rows, batch_size=args.batch_size)
    _print_json(result)
    return 0 if result["all_passed"] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m odmlib.archive.cli",
        description="Define-XML two-contract batch archive reconciliation",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo = subparsers.add_parser("demo", help="generate the narrative case and reconcile it in memory")
    demo.add_argument("--dir", help="case directory (default: temp/gsb62357_demo_case)")
    demo.add_argument("--out", help="output directory (default: <dir>/out)")
    demo.add_argument("--with-scale", action="store_true", help="also generate scale rows")
    demo.add_argument("--rows", type=int, default=120_000)
    demo.set_defaults(func=cmd_demo)

    run = subparsers.add_parser("run", help="full streaming review of a case directory")
    run.add_argument("--case", required=True, help="case directory with contracts/ and summaries.jsonl")
    run.add_argument("--out", required=True, help="output directory")
    run.add_argument("--state", help="state/cache directory (default: <out>/.state)")
    run.add_argument("--corrections", help="optional corrections JSONL (default: case signature_corrections.jsonl)")
    run.set_defaults(func=cmd_run)

    correct = subparsers.add_parser("correct", help="targeted incremental correction of specific batches")
    correct.add_argument("--case", required=True)
    correct.add_argument("--out", required=True)
    correct.add_argument("--state", required=True, help="prior full-run state directory with index.json")
    correct.add_argument("--batches", help="comma-separated batch ids (default: the three story batches)")
    correct.add_argument("--corrections", help="optional corrections JSONL")
    correct.set_defaults(func=cmd_correct)

    bench = subparsers.add_parser("bench", help="run the 120k-row correction experiment with guards")
    bench.add_argument("--work", help="working directory (default: temp/gsb62357_bench)")
    bench.add_argument("--rows", type=int, default=120_000)
    bench.add_argument("--batch-size", type=int, default=200)
    bench.set_defaults(func=cmd_bench)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"archive reconciliation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
