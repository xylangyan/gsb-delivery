"""Command line entry point: run the built-in scenarios and print manifests."""

import argparse
import sys

from .render import verify
from .scenarios import (
    scenario_missing_and_kelvin,
    scenario_reordered_signed,
    scenario_small_sample,
    scenario_third_station_infeasible,
)
from .solve import Infeasible, precheck, solve

_SCENARIOS = {
    "small-sample": scenario_small_sample,
    "third-station": scenario_third_station_infeasible,
    "reordered-signed": scenario_reordered_signed,
    "missing-kelvin": scenario_missing_and_kelvin,
}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m tempbatch",
        description="Solve and verify temperature batch submissions.",
    )
    parser.add_argument(
        "scenario",
        nargs="?",
        choices=sorted(_SCENARIOS),
        default="small-sample",
        help="built-in scenario to run (default: small-sample)",
    )
    parser.add_argument(
        "--precheck",
        action="store_true",
        help="only print the structural precheck, no joint search",
    )
    args = parser.parse_args(argv)

    batch, _ = _SCENARIOS[args.scenario]()
    preview = precheck(batch)
    print(f"# scenario: {args.scenario}")
    print(f"# precheck: {preview}")
    if args.precheck:
        return 0

    stats = {}
    try:
        solution = solve(batch, stats)
    except Infeasible as exc:
        print("# no feasible joint submission")
        print(f"# {exc}")
        return 2

    print(f"# search nodes: {stats['nodes']}")
    print(f"# byte cost: {solution.byte_cost}")
    report = verify(batch, solution.manifest)
    print(f"# pint re-read verification: {'OK' if report.ok else 'FAILED'}")
    for error in report.cell_errors + report.voucher_errors:
        print(f"# error: {error}")
    sys.stdout.write(solution.manifest)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
