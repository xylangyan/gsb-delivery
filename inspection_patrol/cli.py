"""Command line entry point for the inspection patrol scenario."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from .report import console_summary
from .scenario import DEFAULT_REPORT_PATH, run_scripted_scenario

HELP_TEXT = """\
Run the GSB1109-PERSONAL-63317 north/south inspection scenario.

Usage:
    python -m inspection_patrol [--output REPORT.json] [--no-load]
    python run_inspection_scenario.py [--output REPORT.json] [--no-load]

The scenario writes the receipt / confirmation / peak report (default:
inspection_patrol_report.json in the current directory) and prints a
summary.  It exits non-zero if any requirement check fails.
"""


def parse_args(argv: list[str]) -> tuple[str, bool]:
    """Parse the small CLI surface: ``--output`` and ``--no-load``."""
    output = DEFAULT_REPORT_PATH
    run_load = True
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--output":
            index += 1
            if index >= len(argv):
                raise SystemExit("--output requires a path argument")
            output = argv[index]
        elif arg.startswith("--output="):
            output = arg.split("=", 1)[1]
        elif arg == "--no-load":
            run_load = False
        elif arg in ("-h", "--help"):
            print(HELP_TEXT)
            raise SystemExit(0)
        else:
            raise SystemExit(f"unknown argument: {arg}")
        index += 1
    return output, run_load


def main(argv: list[str] | None = None) -> int:
    """Run the scenario and return the process exit code."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    output, run_load = parse_args(arguments)
    report = asyncio.run(
        run_scripted_scenario(output_path=output, run_load_check=run_load)
    )
    print(console_summary(report))
    print(f"\n出件报告已写入: {Path(output).resolve()}")
    failed = [
        name
        for name, check in report.get("requirement_checks", {}).items()
        if not check.get("passed")
    ]
    if failed:
        print(f"\n未通过的需求核验: {', '.join(failed)}", file=sys.stderr)
        return 1
    print("\n全部需求核验通过。")
    return 0
