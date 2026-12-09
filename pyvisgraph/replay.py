"""Local, deterministic dispatch replay.

This module is intentionally offline: it reads a JSON scenario from disk,
reproduces dispatch decisions, and writes/reads replay records.  It does not
contact any service and never mutates the static visibility graph.

Scenario schema (all coordinates are ``[x, y]`` and all times are seconds)::

    {
      "versions": [
        {
          "version": "v1",
          "obstacles": [[[x, y], ...], ...],
          "doors": [
            {"door_id": "D1", "p1": [2, 0], "p2": [4, 0],
             "window": [100, 104]}
          ],
          "corridors": [
            {"corridor_id": "straight",
             "points": [[0, 0], [2, 0], [4, 0], [5, 0], [7, 0]],
             "durations": [2, 2, 1, 2],
             "door_legs": {"1": "D1"},
             "bidirectional": true,
             "approved": true}
          ],
          "permits": [
            {"door_id": "D1", "action": "hold", "at": 102},
            {"door_id": "D1", "action": "revoke", "at": 103},
            {"door_id": "D1", "action": "rewindow",
             "window": [106, 110], "at": 104}
          ]
        }
      ],
      "orders": [
        {"order_id": "W1", "version": "v1",
         "origin": [0, 0], "destination": [7, 0], "depart": 101,
         "waypoints": [[[5, 0], 109], [[7, 0], 111]],
         "wait_limits": {"[2, 0]": 108},
         "allowed_corridors": ["straight"], "due": 112,
         "leg_durations": [["straight", 1, 3]]}
      ],
      "as_of": 103
    }

``wait_limits`` keys are ``"[x, y]"`` strings (JSON object keys cannot be
pairs).  ``leg_durations`` entries are ``[corridor_id, leg_index, seconds]``.

The CLI prints one JSON object per work order and, with ``--replay FILE``,
reopens stored records instead of dispatching again.
"""

from __future__ import division, print_function

import argparse
import json
import sys

from pyvisgraph.dispatch import (Door, Corridor, Dispatcher, MapVersion,
                                 WorkOrder)


def _pair(value):
    return (float(value[0]), float(value[1]))


def _wait_limit_key(value):
    return _pair(json.loads(value))


def load_scenario(document):
    """Build a :class:`Dispatcher` and orders from a parsed document."""
    versions = []
    for spec in document.get("versions", []):
        obstacles = [[_pair(point) for point in polygon]
                     for polygon in (spec.get("obstacles") or [])]
        version = MapVersion(spec["version"], obstacles)
        for door_spec in spec.get("doors", []):
            door = Door(door_spec.get("door_id"), _pair(door_spec["p1"]),
                        _pair(door_spec["p2"]),
                        window=door_spec.get("window"),
                        effective_from=door_spec.get("effective_from", 0))
            version.add_door(door, window=door_spec.get("window"),
                             effective_from=door_spec.get("effective_from", 0))
        for corridor_spec in spec.get("corridors", []):
            door_legs = {}
            for leg, door_id in (corridor_spec.get("door_legs") or {}).items():
                door_legs[int(leg)] = door_id
            corridor = Corridor(
                corridor_spec["corridor_id"],
                [_pair(point) for point in corridor_spec["points"]],
                durations=corridor_spec.get("durations"),
                door_legs=door_legs,
                bidirectional=corridor_spec.get("bidirectional", True),
                approved=corridor_spec.get("approved", True))
            version.add_corridor(corridor)
        for permit in spec.get("permits", []):
            door_id = permit["door_id"]
            action = permit.get("action", "grant")
            at = permit.get("at", 0)
            if action == "grant":
                version.grant_permit(door_id, permit["window"][0],
                                     permit["window"][1], at=at)
            elif action == "hold":
                version.hold_permit(door_id, at, reason=permit.get("reason"))
            elif action == "revoke":
                version.revoke_permit(door_id, at, reason=permit.get("reason"))
            elif action == "rewindow":
                version.change_permit_window(
                    door_id, permit["window"][0], permit["window"][1],
                    at, reason=permit.get("reason"))
            else:
                raise ValueError("unknown permit action %r" % (action,))
        versions.append(version)

    dispatcher = Dispatcher(versions)
    orders = []
    for spec in document.get("orders", []):
        wait_limits = {}
        for key, latest in (spec.get("wait_limits") or {}).items():
            wait_limits[_wait_limit_key(key)] = latest
        leg_durations = {}
        for item in spec.get("leg_durations") or []:
            leg_durations[(item[0], int(item[1]))] = item[2]
        orders.append(WorkOrder(
            spec["order_id"], spec["version"], _pair(spec["origin"]),
            _pair(spec["destination"]), depart=spec.get("depart", 0),
            waypoints=spec.get("waypoints"),
            due=spec.get("due"),
            wait_limits=wait_limits,
            allowed_corridors=spec.get("allowed_corridors"),
            leg_durations=leg_durations))
    return dispatcher, orders


def run_document(document):
    """Dispatch every order in a scenario and return JSON-ready results."""
    dispatcher, orders = load_scenario(document)
    as_of = document.get("as_of")
    results = dispatcher.dispatch_many(orders, as_of=as_of)
    return dispatcher, [result.as_dict() for result in results]


def _write_json(value, stream):
    json.dump(value, stream, sort_keys=True, separators=(",", ":"))
    stream.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="pyvisgraph-dispatch",
        description="Local dispatch and replay for approved corridors.")
    parser.add_argument("scenario", nargs="?",
                        help="scenario JSON file, or - for stdin")
    parser.add_argument("--save-records", metavar="FILE",
                        help="write dispatch records for later replay")
    parser.add_argument("--replay", metavar="RECORDS",
                        help="reopen previously written dispatch records")
    parser.add_argument("--record-id", action="append", default=[],
                        help="record id to replay (may be repeated)")
    parser.add_argument("--version", help="expected map version when reopening")
    args = parser.parse_args(argv)

    if args.replay:
        with open(args.replay, "rt") as handle:
            records = json.load(handle)
        if isinstance(records, dict):
            records = records.get("records", [records])
        selected = records
        if args.record_id:
            selected = [record for record in records
                        if record.get("record_id") in args.record_id]
        for record in selected:
            if args.version and record.get("version") != args.version:
                record = dict(record, status="stopped",
                              reason="version_mismatch", stage="reopen")
            record = dict(record, reopened=True)
            _write_json(record, sys.stdout)
        return 0

    if not args.scenario:
        parser.error("a scenario file or --replay is required")
    if args.scenario == "-":
        document = json.load(sys.stdin)
    else:
        with open(args.scenario, "rt") as handle:
            document = json.load(handle)
    dispatcher, results = run_document(document)
    for result in results:
        _write_json(result, sys.stdout)
    if args.save_records:
        with open(args.save_records, "wt") as handle:
            json.dump({"records": results}, handle, sort_keys=True,
                      separators=(",", ":"))
            handle.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
