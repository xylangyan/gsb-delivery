"""Command line entry point for the sealed-tape recovery decision workbench.

Examples
--------
Run the built-in scenario assertions and write ``recovery_output/decisions.json``::

    python -m tape_recovery.cli selftest

Evaluate an arbitrary declarative case file::

    python -m tape_recovery.cli solve --case tape_recovery/scenario_case.json

Verify a recovered wire message with the legacy simplefix reader::

    python -m tape_recovery.cli verify-wire recovered_m2.fix
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import (
    CANONICAL_CASE_PATH,
    analyze_canonical_case,
    load_case,
    parse_with_legacy_reader,
    solve_assignments,
    verify_fix_checksum,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "recovery_output"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_selftest() -> dict[str, Any]:
    """Assert every decision required by the case statement."""

    report = analyze_canonical_case(CANONICAL_CASE_PATH)
    initial = report["initial_slip"]
    initial_solutions = initial["solutions"]

    assert len(initial_solutions) == 2, initial_solutions
    for solution in initial_solutions:
        assert solution["M2:single"] == "A1", solution
        m1_ids = {solution["M1:front"], solution["M1:rear"]}
        assert m1_ids == {"A2", "B1"}, solution
        assert "A1" not in m1_ids, solution

    m2 = initial["messages"]["M2"]
    assert m2["fully_confirmed"] is True
    assert m2["slot_verdicts"]["M2:single"]["confirmed_occurrence"] == "A1"

    m1 = initial["messages"]["M1"]
    assert m1["fully_confirmed"] is False
    assert set(m1["certain_sources"]) == {"A2", "B1"}
    side_orders = {
        (solution["M1:front"], solution["M1:rear"]) for solution in initial_solutions
    }
    assert side_orders == {("A2", "B1"), ("B1", "A2")}, side_orders

    b1_branch = report["supplements"]["rear_b1_confirmed"]
    b1_solutions = b1_branch["solutions"]
    assert len(b1_solutions) == 1, b1_solutions
    assert b1_solutions[0] == {"M2:single": "A1", "M1:front": "A2", "M1:rear": "B1"}

    a1_branch = report["supplements"]["rear_a1_only"]
    assert a1_branch["solutions"] == []
    conflict = a1_branch["conflict"]
    assert conflict["contended_occurrences"]["A1"] == ["M1:rear", "M2:single"]

    decoy = report["decoy_mechanics"]
    assert decoy["decoy_kept_inside_tag_96"] is True
    assert decoy["terminal_checksum_is_not_123"] is True
    assert decoy["checksum_verification"]["ok"] is True
    assert decoy["naive_checksum_candidates"] == [
        "10=123",
        "10=" + decoy["legacy_reader"]["terminal_checksum"],
    ]

    unrelated = report["unrelated_volume_demo"]
    assert unrelated["messages_read"] == 2
    assert all(item["ok"] for item in unrelated["wire_checksums"])

    report["selftest"] = {"passed": True, "assertions": 12}
    return report


def _cmd_selftest(_args: argparse.Namespace) -> int:
    report = run_selftest()
    output_path = DEFAULT_OUTPUT / "decisions.json"
    _write_json(output_path, report)
    print("SELFTEST PASSED: 12 assertion groups")
    print(f"decision artifact: {output_path}")
    print("initial M2 -> A1 (confirmed)")
    print("initial M1 -> A2 + B1 certain; front/rear order unresolved (2 candidates)")
    print("supplement rear=B1 -> unique release: M1 front=A2, rear=B1")
    print("supplement rear=A1-only -> A1 contention between M1:rear and M2:single")
    decoy = report["decoy_mechanics"]
    print(
        "decoy check: naive candidates",
        decoy["naive_checksum_candidates"],
        "| legacy terminal 10=",
        decoy["legacy_reader"]["terminal_checksum"],
        "| tag96 preserved:",
        decoy["decoy_kept_inside_tag_96"],
    )
    return 0


def _cmd_solve(args: argparse.Namespace) -> int:
    case_path = Path(args.case)
    case = load_case(case_path, variant=args.variant)
    solutions = solve_assignments(case)
    payload = {
        "case_id": case.case_id,
        "variant": args.variant or "initial",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "solutions": solutions,
    }
    output_path = Path(args.out) if args.out else DEFAULT_OUTPUT / "case_solutions.json"
    _write_json(output_path, payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"written: {output_path}", file=sys.stderr)
    return 0


def _cmd_verify_wire(args: argparse.Namespace) -> int:
    wire = Path(args.wire).read_bytes()
    checksum = verify_fix_checksum(wire)
    reader = parse_with_legacy_reader(wire)
    payload = {"checksum": checksum, "legacy_reader": reader}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if checksum.get("ok") and reader.get("parsed") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tape_recovery.cli", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    selftest = sub.add_parser("selftest", help="run the canonical scenario assertions")
    selftest.set_defaults(func=_cmd_selftest)

    solve = sub.add_parser("solve", help="solve a declarative case file")
    solve.add_argument("--case", default=str(CANONICAL_CASE_PATH))
    solve.add_argument("--variant", choices=[None, "rear_b1_confirmed", "rear_a1_only"], default=None)
    solve.add_argument("--out", default=None)
    solve.set_defaults(func=_cmd_solve)

    verify = sub.add_parser("verify-wire", help="verify one FIX wire file with simplefix")
    verify.add_argument("wire")
    verify.set_defaults(func=_cmd_verify_wire)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
