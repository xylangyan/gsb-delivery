"""Command line entry for the GSB1109 archive solver.

Usage::

    python -m gsb1109.solve archive.json                 # solve a real archive
    python -m gsb1109.solve archive.json --out a.json    # also write answer
    python -m gsb1109.solve --selftest                   # replay the prompt example
    python -m gsb1109.solve --print-example              # emit canonical instance JSON
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .model import normalize_instance
from .solver import solve_instance
from .selftest import run_selftest, canonical_solved_instance, canonical_conflict_instance


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GSB1109 hotline closure archive solver")
    parser.add_argument("instance", nargs="?", help="Path to the archive instance JSON")
    parser.add_argument("--out", help="Write the answer JSON to this path")
    parser.add_argument("--selftest", action="store_true",
                        help="Replay the worked example from the task prompt and assert results")
    parser.add_argument("--print-example", choices=["solved", "conflict"],
                        help="Print a canonical example instance and exit")
    args = parser.parse_args(argv)

    if args.print_example:
        instance = (canonical_solved_instance() if args.print_example == "solved"
                    else canonical_conflict_instance())
        print(_dump(instance))
        return 0

    if args.selftest or args.instance is None:
        failures = run_selftest()
        if failures:
            print("SELFTEST FAILED:", file=sys.stderr)
            for failure in failures:
                print(" -", failure, file=sys.stderr)
            return 1
        print("SELFTEST OK: canonical A/B replay, four announcement scenarios,")
        print("minimum selection {D1,D2}, tie-break, cancel semantics and the")
        print("cross-region conflict evidence all match the task statement.")
        if args.instance is None:
            return 0

    raw = json.loads(Path(args.instance).read_text(encoding="utf-8"))
    instance = normalize_instance(raw)
    result = solve_instance(instance)
    payload = result.to_dict()
    text = _dump(payload)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"Answer written to {args.out}", file=sys.stderr)
    print(text)
    return 0 if result.feasible else 2


if __name__ == "__main__":
    raise SystemExit(main())
