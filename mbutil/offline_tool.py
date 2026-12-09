"""Command-line entry point for the offline-map deliverables.

Usage:
    python -m mbutil.offline_tool build      <archive> [<spec>]
    python -m mbutil.offline_tool patch      <source> <destination>
    python -m mbutil.offline_tool delete     <source> <destination>
    python -m mbutil.offline_tool check      <archive> <spec> [more options]
    python -m mbutil.offline_tool stress     <archive> [--target-mb N]
"""

import argparse
import json
import os
import sys

from . import offline_audit
from . import offline_fixture
from . import offline_stress


def _dump(value):
    json.dump(value, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def cmd_build(args):
    spec = offline_fixture.build(args.archive, args.spec)
    if not args.spec:
        _dump({"archive": args.archive, "probes": len(spec["probes"])})


def cmd_patch(args):
    key = offline_fixture.patch_approved(args.source, args.destination)
    _dump({"source": args.source, "destination": args.destination,
           "replaced": [3, 1, 0], "image": key})


def cmd_delete(args):
    offline_fixture.remove_approved(args.source, args.destination)
    _dump({"source": args.source, "destination": args.destination,
           "removed": [2, 1, 0]})


def cmd_control(args):
    if args.kind == "image-keyed-grid":
        offline_fixture.image_keyed_grid_control(args.source, args.destination)
    _dump({"control": args.kind, "destination": args.destination})


def _summary_failed(readback):
    return len([p for p in readback["probes"] if not p.get("pass")])


def cmd_check(args):
    result = offline_audit.check(args.archive, args.spec,
                                 include_deletion=args.deleted,
                                 include_patched=args.patched)
    if args.control:
        result["control_archive"] = offline_audit.control_report(
            args.control, json.load(open(args.spec)))
    _dump(result)
    ok = result.get("pass", True)
    ok = ok and (result.get("readback_summary", {}).get("failed", 0) == 0)
    ok = ok and result.get("rendered", {}).get("pass", True)
    ok = ok and not result.get("layout_conflicts")
    ok = ok and result.get("memory", {}).get("within_limit", True)
    if "deletion" in result:
        ok = ok and result["deletion"]["sequence"]["all_pass"]
        ok = ok and result["deletion"]["parent"]["pass"]
        ok = ok and _summary_failed(result["deletion"]["full_readback"]) == 0
    if "patched" in result:
        ok = ok and result["patched"]["regression"]["pass"]
    return 0 if ok else 1


def cmd_stress(args):
    info = offline_stress.build_stress(
        args.archive, zoom_levels=args.zoom_levels,
        target_bytes=int(args.target_mb * 1024 * 1024))
    if args.probe:
        _dump({"archive": info,
               "probe": offline_stress.isolated_probe(args.archive)})
    else:
        _dump(info)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="mbutil.offline_tool")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build")
    build.add_argument("archive")
    build.add_argument("spec", nargs="?")
    build.set_defaults(func=cmd_build)

    patch = sub.add_parser("patch")
    patch.add_argument("source")
    patch.add_argument("destination")
    patch.set_defaults(func=cmd_patch)

    delete = sub.add_parser("delete")
    delete.add_argument("source")
    delete.add_argument("destination")
    delete.set_defaults(func=cmd_delete)

    check = sub.add_parser("check")
    check.add_argument("archive")
    check.add_argument("spec")
    check.add_argument("--deleted")
    check.add_argument("--patched")
    check.add_argument("--control")
    check.set_defaults(func=cmd_check)

    control = sub.add_parser("control")
    control.add_argument("kind", choices=["image-keyed-grid"])
    control.add_argument("source")
    control.add_argument("destination")
    control.set_defaults(func=cmd_control)

    stress = sub.add_parser("stress")
    stress.add_argument("archive")
    stress.add_argument("--target-mb", type=float, default=300)
    stress.add_argument("--zoom-levels", type=int, default=3)
    stress.add_argument("--probe", action="store_true")
    stress.set_defaults(func=cmd_stress)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
