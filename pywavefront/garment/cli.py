"""Command line interface for ticket-driven garment composition.

Examples::

    python -m pywavefront.garment demo --out /tmp/garment-demo
    python -m pywavefront.garment build --project /tmp/garment-demo
    python -m pywavefront.garment inspect --archive /tmp/garment-demo/archive
    python -m pywavefront.garment history --project /tmp/garment-demo
    python -m pywavefront.garment edit --project /tmp/garment-demo --seam seam_center \
        --add-pair panel_left:5|panel_right:5
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .demo import (DEFAULT_DEMO_SECRET, make_degenerate_ticket,
                   write_demo_project)
from .errors import GarmentError
from .inspect import inspect_archive
from .model import CornerRef, SeamPair, SeamTicket
from .project import GarmentSession


def _print_json(payload: Any, indent: int = 2) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=indent, default=str))


def _parse_pair(text: str, pair_id: Optional[str] = None) -> SeamPair:
    if "|" in text:
        left_text, right_text = text.split("|", 1)
    elif "->" in text:
        left_text, right_text = text.split("->", 1)
    else:
        raise argparse.ArgumentTypeError(
            "pair must be 'piece:vertex|piece:vertex', got %r" % text)
    left = CornerRef.parse(left_text.strip())
    right = CornerRef.parse(right_text.strip())
    return SeamPair(id=pair_id or "CLI-%s-%s" % (left.label(), right.label()),
                    first=left, second=right)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pywavefront.garment",
        description="Compose OBJ cut pieces from signed seam tickets into an "
                    "archived, ordinary-OBJ-readable garment.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo = subparsers.add_parser("demo", help="materialize the canonical demo project")
    demo.add_argument("--out", required=True, help="project directory to create")
    demo.add_argument("--secret", default=DEFAULT_DEMO_SECRET,
                       help="signing secret for demo transforms/tickets")

    build = subparsers.add_parser("build", help="validate tickets and publish archive")
    build.add_argument("--project", required=True)
    build.add_argument("--secret", default=None, help="verify signatures with this secret")
    build.add_argument("--verify-signatures", action="store_true")
    build.add_argument("--no-assets", action="store_true",
                       help="do not copy referenced texture files into the archive")

    inspect = subparsers.add_parser("inspect", help="inspect an archived garment")
    inspect.add_argument("--archive", required=True)
    inspect.add_argument("--no-pywavefront", action="store_true")

    history = subparsers.add_parser("history", help="print session history")
    history.add_argument("--project", required=True)

    edit = subparsers.add_parser("edit", help="locally edit one seam ticket")
    edit.add_argument("--project", required=True)
    edit.add_argument("--seam", required=True)
    edit.add_argument("--add-pair", action="append", default=[],
                      help="pair 'piece:vertex|piece:vertex'; repeatable")
    edit.add_argument("--remove-pair", action="append", default=[],
                      help="pair id to remove; repeatable")
    edit.add_argument("--ticket-json", default=None,
                      help="replace the whole ticket from a JSON file")
    edit.add_argument("--actor", default="cli")
    edit.add_argument("--note", default="")

    bad = subparsers.add_parser("make-bad-ticket",
                                help="write a degenerate replacement ticket next to a project")
    bad.add_argument("--project", required=True)
    bad.add_argument("--seam", default="seam_center")
    bad.add_argument("--out", default=None)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            root = write_demo_project(args.out, secret=args.secret)
            _print_json({"project": str(root), "status": "created"})
            return 0

        if args.command == "build":
            session = GarmentSession(args.project, signing_secret=args.secret,
                                     verify_signatures=args.verify_signatures)
            assembly = session.compose(copy_assets=not args.no_assets)
            _print_json(assembly.to_summary())
            return 0

        if args.command == "inspect":
            report = inspect_archive(args.archive,
                                     use_pywavefront=not args.no_pywavefront)
            _print_json(report.to_dict())
            return 0 if report.ok else 2

        if args.command == "history":
            session = GarmentSession(args.project)
            _print_json(session.history())
            return 0

        if args.command == "edit":
            session = GarmentSession(args.project)
            replacement = None
            if args.ticket_json:
                replacement = SeamTicket.from_json(
                    Path(args.ticket_json).read_text(encoding="utf-8"))
            pairs = [_parse_pair(item) for item in args.add_pair]
            result = session.edit_seam(
                args.seam, ticket=replacement, add_pairs=pairs or None,
                remove_pair_ids=args.remove_pair or None,
                actor=args.actor, note=args.note)
            _print_json(result.to_dict())
            return 0

        if args.command == "make-bad-ticket":
            ticket = make_degenerate_ticket(seam_id=args.seam)
            out = Path(args.out) if args.out else (
                Path(args.project) / "tickets" / "seam_center.bad.json")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(ticket.to_json(), encoding="utf-8")
            _print_json({"bad_ticket": str(out), "ticket_id": ticket.ticket_id})
            return 0

    except GarmentError as exc:
        payload = getattr(exc, "to_dict", lambda: {"message": str(exc)})()
        _print_json({"error": payload}, indent=2)
        return 3
    except FileNotFoundError as exc:
        _print_json({"error": {"type": "FileNotFoundError", "message": str(exc)}})
        return 4

    parser.error("unknown command")
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
