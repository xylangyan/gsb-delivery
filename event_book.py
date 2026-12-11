#!/usr/bin/env python3
# ruff: noqa: T201,E402 - this root script is both a CLI front door and an import shim
"""Command-line entry point and import shim for the GSB1109-62514 event register.

The canonical implementation lives in :mod:`uproot.eventbook` and
:mod:`uproot.eventbook_scenarios`. This file:

* is a thin CLI: ``python event_book.py verify|demo``;
* re-exports the public library API so ``from event_book import EventBook`` and
  friends work when the repository root is on ``sys.path``.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent
SRC = WORKSPACE / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from uproot.eventbook import *  # noqa: F403
from uproot.eventbook import (
    Approval,
    Assignment,
    BasketReadTrace,
    CalibrationRegistry,
    CalibrationSeed,
    CalibrationSourceSpec,
    CalRow,
    CellRecord,
    ClaimSpec,
    CompatibilityGraph,
    EventBook,
    EventBookResult,
    EventRegister,
    RegisterResult,
    build_event_book,
    build_event_register,
    create_event_book,
    iter_event_batches,
)
from uproot.eventbook_scenarios import (
    BASKET_PROFILES,
    build_route_roll,
    build_small_roll,
    generate_small_roll_files,
    run_all,
)

__all__ = [
    "BASKET_PROFILES",
    "Approval",
    "Assignment",
    "BasketReadTrace",
    "CalRow",
    "CalibrationRegistry",
    "CalibrationSeed",
    "CalibrationSourceSpec",
    "CellRecord",
    "ClaimSpec",
    "CompatibilityGraph",
    "EventBook",
    "EventBookResult",
    "EventRegister",
    "RegisterResult",
    "build_event_book",
    "build_event_register",
    "build_route_roll",
    "build_small_roll",
    "create_event_book",
    "generate_small_roll_files",
    "iter_event_batches",
    "main",
    "run_all",
    "verify",
]


def verify() -> int:
    """Run the headline acceptance checks end-to-end without pytest."""

    with tempfile.TemporaryDirectory(prefix="eventbook-verify-") as temporary:
        root = Path(temporary)

        small = build_small_roll(root / "small", "per_row")
        assert small.accepted_cells == [1, 3, 8, 10], small.accepted_cells
        by_cell = {item.cell: item for item in small.assignments}
        assert [by_cell[cell].row_id for cell in (1, 3, 8, 10)] == [
            "jia",
            "yi",
            "bing",
            "ding",
        ]
        assert [claim.status for claim in small.claims] == [
            "ok",
            "missing_tree",
            "ok",
        ]

        control = build_small_roll(root / "control", "per_row", missing_bing=True)
        control_by_cell = {item.cell: item for item in control.assignments}
        assert [item.cell for item in control.missing] == [8]
        assert control_by_cell[10].row_id == "ding"
        assert control_by_cell[10].status == "matched"

        for profile in ("single", "paired", "per_row"):
            result = build_small_roll(root / f"p-{profile}", profile)
            assert result.accepted_cells == [1, 3, 8, 10]
            assert [item.row_id for item in result.matched] == [
                "jia",
                "yi",
                "bing",
                "ding",
            ]

        _files, route = build_route_roll(root / "route", r1_permitted=True)
        route_by_cell = {item.cell: item for item in route.assignments}
        assert route.accepted_cells == [1, 8]
        assert {cell: item.row_id for cell, item in route_by_cell.items()} == {
            1: "R0",
            8: "R1",
        }
        assert len(route.used_basket_keys) == 1
        assert all(
            record.fetch_count == 1 for record in route.trace.fetch_records.values()
        )

        _files2, priority = build_route_roll(root / "route-no-r1", r1_permitted=False)
        priority_by_cell = {item.cell: item for item in priority.assignments}
        assert {cell: item.row_id for cell, item in priority_by_cell.items()} == {
            1: "L0",
            8: "L2",
        }
        assert len(priority.used_basket_keys) == 2

    print("event_book verify: all GSB1109-62514 invariants pass")
    print(
        "  small roll cells [1, 3, 8, 10] -> 甲乙丙丁; 丙-missing -> cell 8 missing, cell 10 keeps 丁"
    )
    print("  basket profiles single/paired/per_row give identical results")
    print(
        "  routing: 1->R0, 8->R1 (one shared basket); R1 unlicensed -> 1->L0, 8->L2 (two baskets)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GSB1109-62514 Uproot event register")
    subparsers = parser.add_subparsers(dest="command")

    demo_parser = subparsers.add_parser(
        "demo", help="generate fixtures and write register reports"
    )
    demo_parser.add_argument("--out", default=str(WORKSPACE / "eventbook_output"))

    subparsers.add_parser("verify", help="run standalone headline acceptance checks")

    args = parser.parse_args(argv)
    if args.command == "verify":
        return verify()
    if args.command == "demo":
        paths = run_all(args.out)
        for name, path in paths.items():
            print(f"{name}: {path}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
