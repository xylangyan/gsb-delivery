"""Command line entry point for the cabinet ISBN fulfillment demo."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from cabinet_isbn.scenario import acceptance_checks, run_demo


def _cmd_demo(args: argparse.Namespace) -> int:
    evidence = run_demo(args.out)
    verification = evidence["verification"]
    print(
        f"demo written to {Path(args.out).resolve()} "
        f"({verification['passed']}/{verification['total']} acceptance checks passed)"
    )
    if not verification["all_passed"]:
        for check in verification["checks"]:
            if not check["ok"]:
                print(f"FAIL {check['id']} {check['name']}: {check['detail']}")
        return 1
    print("all acceptance checks passed")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    checks = acceptance_checks()
    width = max(len(check["id"]) for check in checks)
    failed = 0
    for check in checks:
        marker = "PASS" if check["ok"] else "FAIL"
        if not check["ok"]:
            failed += 1
        print(f"[{marker}] {check['id']:<{width}} {check['name']}")
        if not check["ok"] or args.verbose:
            print(f"       {check['detail']}")
    if args.dir:
        verification_path = Path(args.dir) / "verification.json"
        if verification_path.exists():
            data = json.loads(verification_path.read_text(encoding="utf-8"))
            print(
                f"artifact verification.json: "
                f"{data['passed']}/{data['total']} passed, "
                f"all_passed={data['all_passed']}"
            )
            if not data["all_passed"]:
                failed += 1
        else:
            print(f"note: no verification.json under {args.dir}", file=sys.stderr)
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    return 0 if failed == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cabinet_isbn",
        description="Two-cabinet ISBN registration, batch-grant and fulfillment engine.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_parser = subparsers.add_parser("demo", help="run the full offline demo")
    demo_parser.add_argument("--out", default="demo-output", help="output directory")
    demo_parser.set_defaults(func=_cmd_demo)

    verify_parser = subparsers.add_parser(
        "verify", help="run the executable acceptance checks"
    )
    verify_parser.add_argument("--dir", default=None,
                               help="optional demo output directory with verification.json")
    verify_parser.add_argument("--verbose", action="store_true")
    verify_parser.set_defaults(func=_cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
