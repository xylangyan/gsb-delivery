"""
Multi-water-level buoy inspection route planning.

This example drives ``pyvisgraph.multi_water`` on the supplier package shipped
in ``data/``:

* ``data/buoy_inspection.json``  - feasible three-forecast work order with a
  low-water-only dam edge and a high-water-closed narrow channel;
* ``data/buoy_conflict.json``   - no-solution case where the high chart cannot
  reach mandatory station S2 and the first leg / time windows clash.

For each scenario it:

1. solves the common-first-segment + per-forecast continuation problem;
2. independently verifies the emitted report;
3. cross-checks every single-map shortest leg against the original
   ``pyvisgraph.shortest_path`` one-map flow;
4. writes machine-readable JSON and a Chinese Markdown report to ``output/``.

Run from the repository root:

    .venv/bin/python examples/4_multi_water_buoy_route.py
"""
from __future__ import print_function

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
    legacy_single_map_shortest,
    travel_minutes,
)


def cross_check_legacy(scenario, result):
    """Compare the new engine's per-map legs with legacy pyvisgraph Dijkstra."""
    mismatches = []
    for level in scenario.levels:
        if result.chosen is None:
            continue
        outcome = result.chosen.outcomes[level.id]
        for leg in outcome.legs:
            legacy = legacy_single_map_shortest(
                scenario, level.id, leg.point_from, leg.point_to
            )
            new_nodes = leg.nodes
            if legacy["points"] != new_nodes:
                mismatches.append(
                    "{} {}->{}: legacy {} vs planner {}".format(
                        level.id, leg.point_from, leg.point_to,
                        legacy["points"], new_nodes,
                    )
                )
            if abs(legacy["distance_km"] - leg.distance_km) > 5e-4:
                mismatches.append(
                    "{} {}->{} distance legacy {} vs planner {}".format(
                        level.id, leg.point_from, leg.point_to,
                        legacy["distance_km"], round(leg.distance_km, 3),
                    )
                )
    return mismatches


def run_one(data_path, output_stem):
    scenario = load_scenario(data_path)
    result = solve_robust_plan(scenario)
    report = result.to_report_dict()
    verification = verify_report(scenario, report)
    report["verification"] = verification

    json_path = REPO_ROOT / "output" / (output_stem + ".json")
    md_path = REPO_ROOT / "output" / (output_stem + ".md")
    write_json_report(report, json_path)
    md_path.write_text(render_markdown(result) + "\n", encoding="utf-8")

    legacy_mismatches = cross_check_legacy(scenario, result)

    print("=" * 72)
    print("Scenario: {}".format(scenario.title))
    print("Input:    {}".format(data_path.relative_to(REPO_ROOT)))
    print("Output:   {}".format(json_path.relative_to(REPO_ROOT)))
    print("Report:   {}".format(md_path.relative_to(REPO_ROOT)))
    print("Feasible: {}".format(result.feasible))
    if result.feasible and result.chosen is not None:
        chosen = result.chosen
        prefix = chosen.route
        print("Common first segment: {}".format(" -> ".join(prefix.nodes)))
        print("  distance {:.3f} km, travel {:.2f} min".format(
            prefix.distance_km,
            travel_minutes(prefix.distance_km, scenario.speed_kmh),
        ))
        print("Worst-case usage: {:.2f} min, worst levels: {}".format(
            chosen.worst_usage_min, chosen.worst_levels))
        if result.tightness is not None:
            print("Tightest first-leg chart: {} ({})".format(
                result.tightness.tightest_level,
                result.tightness.tightest_level_name,
            ))
        for level_id, outcome in chosen.outcomes.items():
            print("  [{}] usage {:7.2f} min feasible={} suffix={}".format(
                level_id, outcome.usage_min, outcome.feasible,
                "->".join(outcome.suffix_nodes),
            ))
    else:
        print("Conflicts: {} record(s)".format(len(result.conflicts)))
        for conflict in result.conflicts:
            print("  - [{}] {}".format(conflict.get("kind"),
                                       conflict.get("message", "")[:160]))
    print("Verification: {} ({} checks)".format(
        "PASS" if verification["passed"] else "FAIL", len(verification["checks"])))
    for check in verification["checks"]:
        if not check["passed"]:
            print("    FAIL {}: {}".format(check["check"], check["detail"]))
    if legacy_mismatches:
        print("Legacy pyvisgraph cross-check MISMATCHES:")
        for item in legacy_mismatches:
            print("  - " + item)
    else:
        print("Legacy pyvisgraph single-map cross-check: all legs agree")
    return verification["passed"] and not legacy_mismatches


def main():
    data_dir = REPO_ROOT / "data"
    ok_main = run_one(data_dir / "buoy_inspection.json", "route_plan")
    ok_conflict = run_one(data_dir / "buoy_conflict.json", "conflict_plan")
    print("=" * 72)
    print("Overall: {}".format("ALL CHECKS PASSED" if ok_main and ok_conflict
                               else "CHECKS FAILED"))
    return 0 if ok_main and ok_conflict else 1


if __name__ == "__main__":
    sys.exit(main())
