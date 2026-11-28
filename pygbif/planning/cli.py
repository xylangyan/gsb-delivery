"""Command line front-end for the harvest planner.

Examples::

    python -m pygbif.planning.cli plan sheet.json
    python -m pygbif.planning.cli plan sheet.json --ledger ledger.json
    python -m pygbif.planning.cli handoff sheet.json --ledger ledger.json
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, Optional

from .ledger import Ledger
from .model import CollectionSheet, SheetError
from .scenarios import ScenarioSpace, TooManyScenarios
from .solver import HarvestPlanner, Infeasible


def _emit(payload: Any, pretty: bool = True) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2 if pretty else None)
    sys.stdout.write("\n")


def command_plan(args: argparse.Namespace) -> int:
    sheet = CollectionSheet.load(args.sheet)
    ledger = Ledger.load(args.ledger) if args.ledger else None
    planner = HarvestPlanner(sheet)
    plan = planner.solve(ledger=ledger)
    payload = plan.to_dict()
    payload["next_download_args"] = [r.download_args() for r in plan.next_requests]
    if ledger is not None:
        payload["ledger"] = ledger.to_dict()
    _emit(payload, pretty=not args.compact)
    return 0 if plan.feasible else 2


def command_scenarios(args: argparse.Namespace) -> int:
    sheet = CollectionSheet.load(args.sheet)
    _emit(ScenarioSpace(sheet).summary(), pretty=not args.compact)
    return 0


def command_handoff(args: argparse.Namespace) -> int:
    sheet = CollectionSheet.load(args.sheet)
    ledger = Ledger.load(args.ledger) if args.ledger else Ledger(sheet_name=sheet.name)
    _emit(_handoff(sheet, ledger), pretty=True)
    return 0


def _handoff(sheet: CollectionSheet, ledger: Ledger) -> Dict[str, Any]:
    planner = HarvestPlanner(sheet)
    snapshot = ledger.handoff(sheet, planner)
    snapshot["next_download_args"] = [
        {"predicate": request["predicate"], "format": request["format"]}
        for request in snapshot["next_requests"]
    ]
    return snapshot


def command_check(args: argparse.Namespace) -> int:
    sheet = CollectionSheet.load(args.sheet)
    try:
        HarvestPlanner(sheet)
    except TooManyScenarios as error:
        _emit({"ok": False, "error": str(error)})
        return 2
    summary = ScenarioSpace(sheet).summary()
    _emit({"ok": True, "scenarios": summary})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pygbif.planning.cli",
        description="Plan robust GBIF occurrence downloads from a collection sheet.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="solve the sheet and print the contingent plan")
    plan.add_argument("sheet", help="collection sheet JSON")
    plan.add_argument("--ledger", help="ledger JSON to resume from")
    plan.set_defaults(func=command_plan)

    scenarios = sub.add_parser("scenarios", help="show review groups and components")
    scenarios.add_argument("sheet", help="collection sheet JSON")
    scenarios.set_defaults(func=command_scenarios)

    handoff = sub.add_parser("handoff", help="print the next-shift handoff snapshot")
    handoff.add_argument("sheet", help="collection sheet JSON")
    handoff.add_argument("--ledger", help="ledger JSON to resume from")
    handoff.set_defaults(func=command_handoff)

    check = sub.add_parser("check", help="validate the sheet without solving")
    check.add_argument("sheet", help="collection sheet JSON")
    check.set_defaults(func=command_check)

    for name in ("plan", "scenarios"):
        sub.choices[name].add_argument(
            "--compact", action="store_true", help="emit compact JSON"
        )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (SheetError, Infeasible, TooManyScenarios) as error:
        _emit({"ok": False, "error": str(error)}, pretty=not args.compact)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
