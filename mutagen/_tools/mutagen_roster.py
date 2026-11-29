# Copyright (C) 2026  Mutagen contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Command line entry point for roster migrations."""

import argparse
import json
import sys

from mutagen.roster import RosterError, RosterMigration


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mutagen-roster",
        description="Plan, inspect and execute a roster alias migration.")
    parser.add_argument(
        "--manifest", required=True,
        help="path to the migration manifest JSON file")
    parser.add_argument(
        "--node", action="append", default=[], dest="nodes",
        help="path to a node dictionary JSON file (repeatable)")
    parser.add_argument(
        "--pending", default=None,
        help="path to the directory service's pending list JSON file")

    commands = parser.add_subparsers(dest="command")

    commands.add_parser(
        "preflight",
        help="check whether the batch can be migrated without changing "
             "anything")
    commands.add_parser(
        "plan", help="print the remaining atomic steps as JSON")
    commands.add_parser(
        "status", help="print the current state as JSON")
    commands.add_parser(
        "step", help="execute exactly one atomic step")

    run_parser = commands.add_parser(
        "run", help="execute steps until the next step is blocked")
    run_parser.add_argument(
        "--max-steps", type=int, default=None,
        help="stop after this many steps")

    resolve_parser = commands.add_parser(
        "resolve", help="resolve an alias or a direct JSON roster list")
    resolve_parser.add_argument("query")

    register_parser = commands.add_parser(
        "register-request",
        help="record a query that has already taken an alias")
    register_parser.add_argument("request_id")
    register_parser.add_argument("alias")
    register_parser.add_argument(
        "names", help="expected names as a JSON string array")

    complete_parser = commands.add_parser(
        "complete-request",
        help="mark a recorded request complete after checking its alias")
    complete_parser.add_argument("request_id")

    return parser


def _migration(args) -> RosterMigration:
    if not args.nodes:
        raise SystemExit("at least one --node is required")
    return RosterMigration(args.manifest, args.nodes, args.pending)


def _action_json(action) -> dict:
    return {
        "kind": action.kind,
        "description": action.description,
        "reason": action.reason,
    }


def main(argv):
    parser = _build_parser()
    args = parser.parse_args(argv[1:])
    if not args.command:
        parser.print_help(sys.stderr)
        return 2

    try:
        migration = _migration(args)

        if args.command == "preflight":
            result = migration.preflight()
            print(json.dumps({
                "kind": result.kind,
                "ready": result.feasible,
                "reason": result.reason,
                "involved": list(result.involved),
                "missing": result.missing,
                "waiting_requests": list(result.waiting_requests),
            }, ensure_ascii=False, indent=2))
            return 0 if result.feasible or \
                result.kind == "waiting" else 1

        if args.command == "plan":
            print(json.dumps(
                [_action_json(action)
                 for action in migration.next_actions()],
                ensure_ascii=False, indent=2))
            return 0

        if args.command == "status":
            print(json.dumps(
                migration.report(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "step":
            action = migration.step()
            if action is None:
                print(json.dumps({"step": None, "complete":
                                  migration.is_complete()}))
            else:
                print(json.dumps({
                    "step": _action_json(action),
                    "complete": migration.is_complete(),
                }, ensure_ascii=False, indent=2))
            return 0

        if args.command == "run":
            executed = migration.run(max_steps=args.max_steps)
            print(json.dumps({
                "executed": executed,
                "complete": migration.is_complete(),
                "next_actions": [
                    _action_json(action)
                    for action in migration.next_actions()],
            }, ensure_ascii=False, indent=2))
            return 0

        if args.command == "resolve":
            print(json.dumps(
                migration.resolve(args.query), ensure_ascii=False))
            return 0

        if args.command == "register-request":
            try:
                names = json.loads(args.names)
            except ValueError as exc:
                raise RosterError("invalid names JSON: %s" % exc)
            migration.register_request(args.request_id, args.alias, names)
            print(json.dumps({"registered": args.request_id}))
            return 0

        if args.command == "complete-request":
            migration.complete_request(args.request_id)
            print(json.dumps({"completed": args.request_id}))
            return 0
    except RosterError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1

    parser.print_help(sys.stderr)
    return 2


def entry_point():
    return main(sys.argv)
