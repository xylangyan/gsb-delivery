"""Command line entry points for the catalog catalog."""

from __future__ import annotations

import argparse
import json
import sys

from edtf.catalog.store import CatalogConflict, CatalogStore


def _load_json(path: str | None, stdin: bool = False):
    if stdin:
        return json.load(sys.stdin)
    if not path or path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _dump(value) -> None:
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edtf-catalog",
        description="Plan minimal-row EDTF catalog deliveries and track versions.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="initialise a catalog store")
    init_parser.add_argument("store")
    init_parser.add_argument(
        "--catalog", required=True, help="catalog JSON file or - for stdin"
    )
    init_parser.add_argument("--version", type=int, default=0)

    plan_parser = subparsers.add_parser("plan", help="plan current deliveries")
    plan_parser.add_argument("store")
    plan_parser.add_argument("--recipient", action="append", dest="recipients")

    apply_parser = subparsers.add_parser("apply", help="apply a versioned correction")
    apply_parser.add_argument("store")
    apply_parser.add_argument(
        "--correction", required=True, help="correction JSON file or -"
    )

    issue_parser = subparsers.add_parser(
        "issue", help="issue or reuse a recipient product"
    )
    issue_parser.add_argument("store")
    issue_parser.add_argument("--recipient", required=True)
    issue_parser.add_argument("--version", type=int)

    reissue_parser = subparsers.add_parser("reissue", help="reissue and refuse swaps")
    reissue_parser.add_argument("store")
    reissue_parser.add_argument("--recipient", required=True)
    reissue_parser.add_argument("--expected", required=True)

    verify_parser = subparsers.add_parser("verify", help="verify current products")
    verify_parser.add_argument("store")
    verify_parser.add_argument("--recipient", action="append", dest="recipients")

    read_parser = subparsers.add_parser("read-output", help="re-read issued rows")
    read_parser.add_argument("store")
    read_parser.add_argument("--version", type=int)
    read_parser.add_argument("--recipient", action="append", dest="recipients")

    history_parser = subparsers.add_parser("history", help="list catalog versions")
    history_parser.add_argument("store")

    show_parser = subparsers.add_parser("show", help="print a stored version")
    show_parser.add_argument("store")
    show_parser.add_argument("--version", type=int)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = CatalogStore(args.store)

    try:
        if args.command == "init":
            _dump(store.init(_load_json(args.catalog), args.version))
        elif args.command == "plan":
            _dump(store.plan(args.recipients))
        elif args.command == "apply":
            _dump(store.apply(_load_json(args.correction)))
        elif args.command == "issue":
            _dump(store.issue(args.recipient, args.version))
        elif args.command == "reissue":
            _dump(store.reissue(args.recipient, args.expected))
        elif args.command == "verify":
            _dump(store.verify(args.recipients))
        elif args.command == "read-output":
            _dump(store.read_output(args.version, args.recipients))
        elif args.command == "history":
            _dump(store.history())
        elif args.command == "show":
            _dump(store.read_state(args.version))
        else:  # pragma: no cover - argparse guarantees a command
            raise AssertionError(args.command)
    except (CatalogConflict, FileExistsError, KeyError, ValueError) as exc:
        sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
