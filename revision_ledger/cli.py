"""Command line interface for the revision ledger scenario.

Examples
--------
Run the full A/B/C acceptance scenario in a fresh temp work directory::

    python -m revision_ledger scenario

Keep the databases and report under a known directory::

    python -m revision_ledger scenario --workdir ./gsb63327-run

The command prints a one-line summary and writes ``report.json`` plus
``old-report.json`` into the work directory.  It exits with status 0 only when
every acceptance check passes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .scenario import run_canonical_scenario


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m revision_ledger",
        description="Revision-aware source-date reconciliation ledger.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scenario_parser = subparsers.add_parser(
        "scenario",
        help="Run the canonical GSB1109-PERSONAL-63327 A/B/C scenario.",
    )
    scenario_parser.add_argument(
        "--workdir",
        dest="workdir",
        help="Directory for the SQLite ledgers and JSON reports "
        "(default: a fresh gsb1109-63327-* temp directory).",
    )
    scenario_parser.add_argument(
        "--report",
        dest="report",
        help="Path for report.json (default: <workdir>/report.json).",
    )
    scenario_parser.add_argument(
        "--quiet",
        action="store_true",
        help="Only print the report path and the ok flag.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "scenario":
        report = run_canonical_scenario(args.workdir)
        report_path = (
            Path(args.report)
            if args.report
            else Path(report["artifacts"]["workdir"]) / "report.json"
        )
        if args.report:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        failed = [name for name, passed in report["checks"].items() if not passed]
        if args.quiet:
            print(f"ok={report['ok']} report={report_path}")
        else:
            print(f"task={report['task_id']} ok={report['ok']}")
            print(f"report={report_path}")
            print(
                "abc_core_by_day="
                + json.dumps(report["summary"]["abc_core_by_day"], ensure_ascii=False)
            )
            print(
                "source_null_pending="
                + json.dumps(
                    [
                        item["key"]
                        for item in report["summary"]["abc_core_null_pending"]
                    ],
                    ensure_ascii=False,
                )
            )
            print(
                "b_history="
                + json.dumps(report["summary"]["b_history"], ensure_ascii=False)
            )
            print(
                "twins_confirmed_revision="
                + str(report["summary"]["twins_confirmed_revision"])
            )
            for name, passed in report["checks"].items():
                print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        return 0 if report["ok"] and not failed else 1

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
