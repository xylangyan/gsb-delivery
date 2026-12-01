#!/usr/bin/env python3
"""Independently verify a generated route report against its supplier scenario.

Usage:
    python scripts/verify_route.py data/buoy_inspection.json output/route_plan.json

Exits 0 when every check passes, 1 otherwise.  This is the hand-over
verification entry point for the station master / grader: it recomputes the
common prefix legality, per-forecast suffix legality, deadline timeline,
usage arithmetic and optimality from the raw supplier data.
"""
from __future__ import print_function

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pyvisgraph.multi_water import load_scenario, verify_report  # noqa: E402


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    scenario_path = Path(argv[1])
    report_path = Path(argv[2])
    if not scenario_path.is_absolute():
        scenario_path = REPO_ROOT / scenario_path
    if not report_path.is_absolute():
        report_path = REPO_ROOT / report_path

    scenario = load_scenario(scenario_path)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    result = verify_report(scenario, report)

    for check in result["checks"]:
        mark = "PASS" if check["passed"] else "FAIL"
        line = "[{}] {}".format(mark, check["check"])
        if check.get("detail"):
            line += " — {}".format(check["detail"])
        print(line)

    print("-" * 72)
    print("Verification {} ({} checks)".format(
        "PASSED" if result["passed"] else "FAILED", len(result["checks"])))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
