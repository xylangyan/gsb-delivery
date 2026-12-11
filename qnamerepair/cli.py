"""Command line entry point: ``python -m qnamerepair ...``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import run_job_file, summarize


def _cmd_run(args: argparse.Namespace) -> int:
    receipts = run_job_file(args.job, args.out)
    summary = summarize(receipts)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["all_expectations_met"] else 2


def _cmd_run_dir(args: argparse.Namespace) -> int:
    job_dir = Path(args.jobs_dir)
    job_files = sorted(job_dir.glob("*.json"))
    if not job_files:
        print(f"no job files found in {job_dir}", file=sys.stderr)
        return 1
    all_receipts = []
    for job_file in job_files:
        print(f"== running {job_file.name} ==", file=sys.stderr)
        all_receipts.extend(run_job_file(job_file, args.out))
    summary = summarize(all_receipts)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["all_expectations_met"] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qnamerepair",
        description="Minimum-edit authorized QName namespace repair with auditable receipts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run one job JSON (may contain several orders)")
    run.add_argument("job", help="path to job JSON")
    run.add_argument("--out", default="out", help="output root directory")
    run.set_defaults(func=_cmd_run)

    run_dir = sub.add_parser("run-dir", help="run every *.json job in a directory")
    run_dir.add_argument("jobs_dir", help="directory containing job JSON files")
    run_dir.add_argument("--out", default="out", help="output root directory")
    run_dir.set_defaults(func=_cmd_run_dir)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
