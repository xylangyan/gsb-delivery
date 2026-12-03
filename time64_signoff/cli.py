"""Command line entry point for the Time64(9) offline sign-off view."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from time64_signoff.artifacts import run_offline_demo


def _print_summary(summary: dict) -> None:
    print("=" * 72)
    print("Time64(9) Nullable offline sign-off - GSB1109-PERSONAL-59928")
    print("=" * 72)
    print(f"output_dir: {summary['output_dir']}")
    print(f"checks: {summary['checks_passed']}/{summary['checks_total']} passed ({summary['checks_failed']} failed)")
    main_summary = summary["main_view_summary"]
    print(
        "small column: "
        f"rows={main_summary['row_count']} nulls={main_summary['null_count']} "
        f"clock confirmed={main_summary['confirmed_count_by_machine']['clock']} "
        f"pending={main_summary['pending_count_by_machine']['clock']} | "
        f"duration confirmed={main_summary['confirmed_count_by_machine']['duration']} "
        f"pending={main_summary['pending_count_by_machine']['duration']}"
    )
    long_summary = summary["long_block_summary"]
    print(
        f"long block: rows={long_summary['row_count']} nulls={long_summary['null_count']} "
        f"clock confirmed={long_summary['confirmed_count_by_machine']['clock']} "
        f"duration confirmed={long_summary['confirmed_count_by_machine']['duration']}"
    )
    for check in summary["checks"]:
        if not check["ok"]:
            print(f"  FAILED: {check['check']} - {check.get('detail', '')}")
    print("artifacts:")
    for name in summary["artifacts"]:
        print(f"  - {name}")
    if summary["checks_failed"]:
        print("RESULT: FAILURE")
    else:
        print("RESULT: ALL CHECKS PASSED")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m time64_signoff",
        description="Offline sign-off view and batch unification protocol for Nullable(Time64(9)).",
    )
    sub = parser.add_subparsers(dest="command")

    offline = sub.add_parser("offline", help="run the full offline demo with the driver Time64 codec")
    offline.add_argument("--output-dir", default="signoff_output", help="artifact directory")

    live = sub.add_parser("live", help="provision a real ClickHouse and verify native reads and string write-back")
    live.add_argument("--output-dir", default="signoff_output")
    live.add_argument("--host", default="localhost")
    live.add_argument("--port", type=int, default=8123)
    live.add_argument("--username", default="default")
    live.add_argument("--password", default="")
    live.add_argument("--database", default="time64_signoff")

    all_parser = sub.add_parser("all", help="run offline artifacts and, if reachable, the live ClickHouse path")
    all_parser.add_argument("--output-dir", default="signoff_output")
    all_parser.add_argument("--host", default="localhost")
    all_parser.add_argument("--port", type=int, default=8123)
    all_parser.add_argument("--username", default="default")
    all_parser.add_argument("--password", default="")
    all_parser.add_argument("--database", default="time64_signoff")
    all_parser.add_argument("--skip-live", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "offline"

    if command == "live":
        from time64_signoff.server_io import run_live_demo

        try:
            result = run_live_demo(
                args.output_dir,
                host=args.host,
                port=args.port,
                username=args.username,
                password=args.password,
                database=args.database,
            )
        except Exception as exc:  # noqa: BLE001 - report operational connection failures clearly
            print(f"live ClickHouse path failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            print(
                "Start ClickHouse 26.x with Time64 support, e.g. "
                "`docker compose -f docker-compose.yml up -d clickhouse` (port 8123), "
                "then rerun `python -m time64_signoff live`.",
                file=sys.stderr,
            )
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result["string_writeback_all_same_tick"] else 1

    output_dir = Path(getattr(args, "output_dir", "signoff_output"))
    summary = run_offline_demo(output_dir if command in ("offline", "all") else "signoff_output")
    _print_summary(summary)

    if command == "all" and not getattr(args, "skip_live", False):
        from time64_signoff.server_io import run_live_demo

        try:
            live_result = run_live_demo(
                args.output_dir,
                host=args.host,
                port=args.port,
                username=args.username,
                password=args.password,
                database=args.database,
            )
            print("=" * 72)
            print("LIVE CLICKHOUSE PATH OK")
            print(json.dumps(live_result, ensure_ascii=False, indent=2, default=str))
        except Exception as exc:  # noqa: BLE001
            print(f"live ClickHouse path skipped/unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)

    return 0 if summary["checks_failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
