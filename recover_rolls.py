#!/usr/bin/env python3
"""Command line entry point for the pyfixwidth layout-version recovery.

Usage:
    python recover_rolls.py demo
        Build/solve the canonical fixture package shipped under
        fixtures/canonical and run the real parse_lines verification,
        writing out/recovery_result.json and out/verification.txt.

    python recover_rolls.py solve <package.json|directory> [-o result.json]
        Recover the minimum common-switch plan for an arbitrary recovery
        package described by the rollrecover JSON schema. Block-delivered
        rolls are analysed symbolically.

The engine only depends on the workspace pyfixwidth package for all fixed-width
parsing; the JSON schema is documented in rollrecover/model.py and ANSWER.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from rollrecover.model import load_package  # noqa: E402
from rollrecover.solver import solve_package  # noqa: E402
from rollrecover.compressed import analyze_block  # noqa: E402
from rollrecover.solver import Checker  # noqa: E402


def _cmd_demo(_args: argparse.Namespace) -> int:
    import verify_canonical

    return verify_canonical.run()


def _cmd_solve(args: argparse.Namespace) -> int:
    pkg = load_package(args.package)
    result = solve_package(pkg)
    payload = result.to_dict()

    blocks = []
    checker = Checker()
    for roll in pkg.rolls:
        if roll.is_block:
            blocks.append(analyze_block(roll, checker=checker).to_dict())
    payload["block_analyses"] = blocks

    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out}")
    else:
        print(text)

    if not result.feasible:
        print(
            f"UNSATISFIABLE: {len(result.conflicts)} conflict(s); "
            "see conflicts[] in the result.",
            file=sys.stderr,
        )
        return 2
    obj = payload["objective"]
    print(
        f"feasible: common_switches={obj['common_switch_count']} "
        f"independent_switches={obj['independent_switch_count']} "
        f"minimum_plans={obj['minimum_plan_count']} blocks={len(blocks)}",
        file=sys.stderr,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="recover_rolls.py",
        description="Recover lost fixed-width layout versions with pyfixwidth.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run the canonical fixture verification")
    demo.set_defaults(func=_cmd_demo)

    solve = sub.add_parser("solve", help="solve a recovery package JSON")
    solve.add_argument("package", help="package.json path or containing directory")
    solve.add_argument("-o", "--output", help="write JSON result to this path")
    solve.set_defaults(func=_cmd_solve)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
