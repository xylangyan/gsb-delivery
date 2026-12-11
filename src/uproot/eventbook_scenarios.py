# BSD 3-Clause License; see https://github.com/scikit-hep/uproot/blob/main/LICENSE

"""Canonical GSB1109-62514 scenarios for the :mod:`uproot.eventbook` register.

This module generates the ROOT fixtures described by the task narrative and
runs the complete event-register pipeline:

* the small roll (小卷): claims ``A`` (four values 0, 2, 0, 3), a missing-tree
  ``B`` reserving three cells, then ``A`` again; approval ``value > 1`` yields
  full-book cells 1, 3, 8, 10 bound to calibrations 甲/乙/丙/丁, with a
  control variant where 丙 is absent (cell 8 reports missing, cell 10 keeps 丁);
* the routing roll: approval ``1.5 <= value <= 2.5`` accepts cells 1 and 8;
  left book L0/L2 in independent baskets and right book R0/R1 sharing one
  basket plus decoys; the one-basket plan is 1->R0, 8->R1, and the
  R1-without-permission variant falls back to the priority order L0, L2.

The same small roll is generated with several basket granularities to prove
that reading original baskets at different sizes gives the same result.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

import uproot
from uproot.eventbook import (
    Approval,
    CalibrationRegistry,
    CalibrationSeed,
    CalibrationSourceSpec,
    ClaimSpec,
    CompatibilityGraph,
    RegisterResult,
    build_event_book,
)

SMALL_VALUES = [0.0, 2.0, 0.0, 3.0]
SMALL_KEYS = ["", "jia", "", "yi"]
SMALL_CALIBRATIONS = [
    {"row_id": "jia", "label": "甲", "cal_value": 10.0},
    {"row_id": "yi", "label": "乙", "cal_value": 20.0},
    {"row_id": "bing", "label": "丙", "cal_value": 30.0},
    {"row_id": "ding", "label": "丁", "cal_value": 40.0},
]
SMALL_ROUTING = {1: ["jia"], 3: ["yi"], 8: ["bing"], 10: ["ding"]}
SMALL_PRIORITY = ["jia", "yi", "bing", "ding"]

ROUTE_VALUES = [0.0, 2.0, 0.0, 3.0, 0.0, 0.0, 3.0, 0.0, 2.0, 0.0]
ROUTE_ROUTING = {1: ["L0", "R0"], 8: ["L2", "R0", "R1"]}
ROUTE_PRIORITY = ["L0", "L2", "R0", "R1"]
ROUTE_LEFT_ROWS = [
    {"row_id": "L0", "label": "L0", "cal_value": 1.1},
    {"row_id": "L2", "label": "L2", "cal_value": 2.2},
    {"row_id": "L9", "label": "L9-decoy", "cal_value": 9.9},
]
ROUTE_RIGHT_ROWS = [
    {"row_id": "R0", "label": "R0", "cal_value": 3.3},
    {"row_id": "R1", "label": "R1", "cal_value": 4.4},
    {"row_id": "R9", "label": "R9-decoy", "cal_value": 9.9},
]

BASKET_PROFILES = ("single", "paired", "per_row")


@dataclass(frozen=True)
class SmallRollFiles:
    events_a: Path
    missing_b: Path
    calibration: Path
    calibration_no_bing: Path


@dataclass(frozen=True)
class RouteRollFiles:
    events: Path
    cal_left: Path
    cal_right: Path
    decoy_book: Path


def _write_grouped_tree(
    path: Path,
    tree_name: str,
    columns: dict[str, np.ndarray],
    groups: Sequence[Sequence[int]],
) -> None:
    """Write columns so that each index group becomes exactly one TBasket."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    with uproot.recreate(path) as output:
        tree = output.mktree(
            tree_name, {name: array[list(groups[0])] for name, array in columns.items()}
        )
        for group in groups[1:]:
            tree.extend({name: array[list(group)] for name, array in columns.items()})


def write_small_events_a(path: Path, profile: str = "per_row") -> Path:
    values = np.asarray(SMALL_VALUES, dtype=np.float64)
    keys = np.asarray(SMALL_KEYS, dtype=str)
    groups = _profile_groups(4, profile)
    _write_grouped_tree(path, "events", {"value": values, "cal_key": keys}, groups)
    return path


def write_small_calibration(
    path: Path, rows: Sequence[dict[str, object]], profile: str = "per_row"
) -> Path:
    count = len(rows)
    columns = {
        "cal_id": np.asarray([row["row_id"] for row in rows], dtype=str),
        "label": np.asarray([row["label"] for row in rows], dtype=str),
        "cal_value": np.asarray([row["cal_value"] for row in rows], dtype=np.float64),
    }
    groups = _profile_groups(count, profile)
    _write_grouped_tree(path, "cal", columns, groups)
    return path


def _profile_groups(count: int, profile: str) -> list[list[int]]:
    if profile == "single":
        return [list(range(count))]
    if profile == "paired":
        return [
            list(range(start, min(start + 2, count))) for start in range(0, count, 2)
        ]
    if profile == "per_row":
        return [[index] for index in range(count)]
    raise ValueError(f"unknown basket profile: {profile!r}")


def write_missing_b_placeholder(path: Path) -> Path:
    """Create a physical file that has no ``events`` tree (only a placeholder)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    with uproot.recreate(path) as output:
        output.mktree("placeholder", {"marker": np.asarray([-1], dtype=np.int64)})
    return path


def write_route_events(path: Path) -> Path:
    values = np.asarray(ROUTE_VALUES, dtype=np.float64)
    empty = np.asarray([""] * len(ROUTE_VALUES), dtype=str)
    _write_grouped_tree(
        path,
        "events",
        {"value": values, "cal_options": empty},
        [list(range(len(values)))],
    )
    return path


def write_route_calibration_books(directory: Path) -> RouteRollFiles:
    events = directory / "events_route.root"
    cal_left = directory / "cal_left.root"
    cal_right = directory / "cal_right.root"
    decoy_book = directory / "cal_decoy.root"

    write_route_events(events)

    left_columns = {
        "cal_id": np.asarray([row["row_id"] for row in ROUTE_LEFT_ROWS], dtype=str),
        "label": np.asarray([row["label"] for row in ROUTE_LEFT_ROWS], dtype=str),
        "cal_value": np.asarray(
            [row["cal_value"] for row in ROUTE_LEFT_ROWS], dtype=np.float64
        ),
    }
    # L0 and L2 each occupy an independent basket; L9 is an out-of-scope decoy.
    _write_grouped_tree(cal_left, "cal", left_columns, [[0], [1], [2]])

    right_columns = {
        "cal_id": np.asarray([row["row_id"] for row in ROUTE_RIGHT_ROWS], dtype=str),
        "label": np.asarray([row["label"] for row in ROUTE_RIGHT_ROWS], dtype=str),
        "cal_value": np.asarray(
            [row["cal_value"] for row in ROUTE_RIGHT_ROWS], dtype=np.float64
        ),
    }
    # R0 and R1 share one basket; R9 is a decoy in a later basket.
    _write_grouped_tree(cal_right, "cal", right_columns, [[0, 1], [2]])

    decoy_columns = {
        "cal_id": np.asarray(["D0", "D1"], dtype=str),
        "label": np.asarray(["D0-decoy", "D1-decoy"], dtype=str),
        "cal_value": np.asarray([90.0, 91.0], dtype=np.float64),
    }
    _write_grouped_tree(decoy_book, "cal", decoy_columns, [[0], [1]])
    return RouteRollFiles(
        events=events, cal_left=cal_left, cal_right=cal_right, decoy_book=decoy_book
    )


def generate_small_roll_files(
    directory: Path, profile: str = "per_row"
) -> SmallRollFiles:
    directory.mkdir(parents=True, exist_ok=True)
    suffix = "" if profile == "per_row" else f"_{profile}"
    events_a = directory / f"events_a{suffix}.root"
    missing_b = directory / "b_missing.root"
    calibration = directory / f"cal_small{suffix}.root"
    calibration_no_bing = directory / f"cal_small_no_bing{suffix}.root"

    write_small_events_a(events_a, profile)
    write_missing_b_placeholder(missing_b)
    write_small_calibration(calibration, SMALL_CALIBRATIONS, profile)
    write_small_calibration(
        calibration_no_bing,
        [row for row in SMALL_CALIBRATIONS if row["row_id"] != "bing"],
        profile,
    )
    return SmallRollFiles(
        events_a=events_a,
        missing_b=missing_b,
        calibration=calibration,
        calibration_no_bing=calibration_no_bing,
    )


def _small_claims(files: SmallRollFiles) -> list[ClaimSpec]:
    return [
        ClaimSpec(label="A", source=files.events_a, tree="events", original_count=4),
        ClaimSpec(
            label="B",
            source=files.missing_b,
            tree="events",
            original_count=3,
            placeholder_count=3,
        ),
        ClaimSpec(label="A", source=files.events_a, tree="events", original_count=4),
    ]


def _small_registry(
    calibration_path: Path, rows: Sequence[dict[str, object]]
) -> CalibrationRegistry:
    return CalibrationRegistry(
        [
            CalibrationSeed(row_id=str(row["row_id"]), book="C", global_row=index)
            for index, row in enumerate(rows)
        ]
    )


def build_small_roll(
    directory: Path, profile: str = "per_row", *, missing_bing: bool = False
) -> RegisterResult:
    files = generate_small_roll_files(directory, profile)
    calibration_path = files.calibration_no_bing if missing_bing else files.calibration
    rows = [
        row
        for row in SMALL_CALIBRATIONS
        if not (missing_bing and row["row_id"] == "bing")
    ]
    sources = [CalibrationSourceSpec(book="C", path=calibration_path, tree="cal")]
    graph = CompatibilityGraph(
        routing=dict(SMALL_ROUTING), priority=list(SMALL_PRIORITY), max_issues=4
    )
    return build_event_book(
        roll_id=f"small-roll-{profile}" + ("-no-bing" if missing_bing else ""),
        claims=_small_claims(files),
        approval=Approval.greater_than(1),
        calibration_sources=sources,
        registry=_small_registry(calibration_path, rows),
        graph=graph,
    )


def build_route_roll(
    directory: Path, *, r1_permitted: bool = True
) -> tuple[RouteRollFiles, RegisterResult]:
    files = write_route_calibration_books(directory)
    claims = [
        ClaimSpec(
            label="E",
            source=files.events,
            tree="events",
            original_count=len(ROUTE_VALUES),
        )
    ]
    right_permitted = None if r1_permitted else ["R0"]
    sources = [
        CalibrationSourceSpec(book="L", path=files.cal_left, tree="cal"),
        CalibrationSourceSpec(
            book="R", path=files.cal_right, tree="cal", permitted_ids=right_permitted
        ),
    ]
    registry = CalibrationRegistry(
        [
            CalibrationSeed("L0", "L", 0),
            CalibrationSeed("L2", "L", 1),
            CalibrationSeed("R0", "R", 0),
            CalibrationSeed("R1", "R", 1),
        ]
    )
    graph = CompatibilityGraph(
        routing={cell: list(candidates) for cell, candidates in ROUTE_ROUTING.items()},
        priority=list(ROUTE_PRIORITY),
        max_issues=2,
    )
    result = build_event_book(
        roll_id="route-roll" if r1_permitted else "route-roll-r1-no-license",
        claims=claims,
        approval=Approval.between(1.5, 2.5),
        calibration_sources=sources,
        registry=registry,
        graph=graph,
    )
    return files, result


def run_all(output_dir: str | Path) -> dict[str, Path]:
    output = Path(output_dir)
    fixtures = output / "fixtures"
    output.mkdir(parents=True, exist_ok=True)

    written: dict[str, Path] = {}

    small = build_small_roll(fixtures / "small_per_row", "per_row")
    small.write_json(output / "small_register.json")
    small.write_csv(output / "small_register.csv")
    (output / "small_register.txt").write_text(small.report_text(), encoding="utf-8")
    written["small_json"] = output / "small_register.json"

    small_no_bing = build_small_roll(
        fixtures / "small_no_bing", "per_row", missing_bing=True
    )
    small_no_bing.write_json(output / "small_no_bing_register.json")
    small_no_bing.write_csv(output / "small_no_bing_register.csv")
    (output / "small_no_bing_register.txt").write_text(
        small_no_bing.report_text(), encoding="utf-8"
    )
    written["small_no_bing_json"] = output / "small_no_bing_register.json"

    profile_comparison: dict[str, object] = {}
    for profile in BASKET_PROFILES:
        result = build_small_roll(fixtures / f"small_{profile}", profile)
        profile_comparison[profile] = {
            "accepted_cells": result.accepted_cells,
            "assignments": [
                {
                    "cell": item.cell,
                    "row_id": item.row_id,
                    "cal_label": item.cal_label,
                    "global_row": item.global_row,
                    "basket": item.basket,
                    "row_in_basket": item.row_in_basket,
                }
                for item in result.assignments
            ],
        }
    (output / "small_profile_comparison.json").write_text(
        json.dumps(profile_comparison, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    written["profile_comparison"] = output / "small_profile_comparison.json"

    route_files, route = build_route_roll(fixtures / "route_shared")
    route.write_json(output / "route_register.json")
    route.write_csv(output / "route_register.csv")
    (output / "route_register.txt").write_text(route.report_text(), encoding="utf-8")
    written["route_json"] = output / "route_register.json"

    _files2, route_priority = build_route_roll(
        fixtures / "route_no_r1", r1_permitted=False
    )
    route_priority.write_json(output / "route_priority_register.json")
    route_priority.write_csv(output / "route_priority_register.csv")
    (output / "route_priority_register.txt").write_text(
        route_priority.report_text(), encoding="utf-8"
    )
    written["route_priority_json"] = output / "route_priority_register.json"

    manifest = {
        "small_accepted_cells": small.accepted_cells,
        "small_no_bing_missing_cells": [item.cell for item in small_no_bing.missing],
        "small_no_bing_matched_cells": [item.cell for item in small_no_bing.matched],
        "route_accepted_cells": route.accepted_cells,
        "route_plan": {str(item.cell): item.row_id for item in route.matched},
        "route_used_baskets": [list(key) for key in route.used_basket_keys],
        "route_priority_plan": {
            str(item.cell): item.row_id for item in route_priority.matched
        },
        "route_priority_used_baskets": [
            list(key) for key in route_priority.used_basket_keys
        ],
        "decoy_book": str(route_files.decoy_book),
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    written["manifest"] = output / "manifest.json"
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate GSB1109-62514 event-book scenarios and reports"
    )
    parser.add_argument(
        "--out",
        default="eventbook_output",
        help="output directory for reports and fixtures",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    paths = run_all(args.out)
    for name, path in paths.items():
        print(f"{name}: {path}")  # noqa: T201 - CLI entry point reports artifact paths
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
