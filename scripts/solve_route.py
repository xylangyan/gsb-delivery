#!/usr/bin/env python3
"""Solve the three-water-level common departure plan for one supplier package.

Usage:
    python scripts/solve_route.py data/buoy_inspection.json \
        --outdir output --stem route_plan

Writes ``<outdir>/<stem>.json`` (machine-readable plan or conflict diagnosis)
and ``<outdir>/<stem>.md`` (Chinese report), runs the independent verifier and
prints a summary.  Exits 0 when a feasible plan is found and verified; exits 1
when the order is infeasible (conflicts are still written for the station
master); exits 2 on usage error.

The input schema is documented in README.md ("Multi-water-level robust route
planning").
"""
from __future__ import print_function

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pyvisgraph.multi_water import (  # noqa: E402
    load_scenario,
    solve_robust_plan,
    verify_report,
    render_markdown,
    write_json_report,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenario", help="supplier scenario JSON path")
    parser.add_argument("--outdir", default="output", help="output directory")
    parser.add_argument("--stem", default=None, help="output file stem")
    args = parser.parse_args(argv)

    scenario_path = Path(args.scenario)
    if not scenario_path.is_absolute():
        scenario_path = REPO_ROOT / scenario_path
    stem = args.stem or scenario_path.stem
    outdir = Path(args.outdir)
    if not outdir.is_absolute():
        outdir = REPO_ROOT / outdir

    scenario = load_scenario(scenario_path)
    result = solve_robust_plan(scenario)
    report = result.to_report_dict()
    verification = verify_report(scenario, report)
    report["verification"] = verification

    json_path = write_json_report(report, outdir / (stem + ".json"))
    md_path = outdir / (stem + ".md")
    md_path.write_text(render_markdown(result) + "\n", encoding="utf-8")

    print("Scenario: {}".format(scenario.title))
    print("JSON:     {}".format(json_path))
    print("Report:   {}".format(md_path))
    print("Feasible: {}".format(result.feasible))
    if result.feasible and result.chosen is not None:
        print("Common first segment: {}".format(
            " -> ".join(result.chosen.route.nodes)))
        print("Worst-case usage: {:.2f} min ({})".format(
            result.chosen.worst_usage_min, result.chosen.worst_levels))
        if result.tightness is not None:
            print("Tightest first-leg chart: {} ({})".format(
                result.tightness.tightest_level,
                result.tightness.tightest_level_name))
    else:
        print("Conflict records: {}".format(len(result.conflicts)))
        for conflict in result.conflicts:
            print("  - [{}] {}".format(conflict.get("kind"),
                                       conflict.get("message", "")))
    print("Verification: {} ({} checks)".format(
        "PASS" if verification["passed"] else "FAIL",
        len(verification["checks"])))
    for check in verification["checks"]:
        if not check["passed"]:
            print("  FAIL {}: {}".format(check["check"], check["detail"]))

    if not verification["passed"]:
        return 1
    return 0 if result.feasible else 1


if __name__ == "__main__":
    sys.exit(main())
