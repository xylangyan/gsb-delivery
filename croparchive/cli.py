"""Command line interface for the crop-archive toolkit.

Examples
--------
Run the self-contained faithful demo (generates a signed-style instance, builds
the optimal v1 bundle, then applies a late ticket and builds the incremental
v2 release)::

    python crop_archive.py demo --out examples/demo_run

Build a real bundle from an audit sheet::

    python crop_archive.py build --audit /path/to/audit.json --out delivery/v1 \
        [--ticket tickets/T1.json] [--quota 3]

Re-open a finished bundle and independently verify every JPEG::

    python crop_archive.py verify-bundle --bundle delivery/v1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

from .fixture import build_demo_instance
from .manifest import Ticket, apply_ticket, load_manifest
from .producer import build_bundle, catalog_from_delivery
from .verify import verify_emitted_jpeg


def _print_summary(result) -> None:
    d = result.delivery
    print(json.dumps({
        "out_dir": result.out_dir,
        "release_ok": result.ok,
        "counts": d["counts"],
        "quota": d["quota_new_jpegs"],
        "quota_ok": result.plan.quota_ok,
        "conflicts": [{"kind": c.kind, "message": c.message}
                      for c in result.plan.conflicts],
        "new_jpegs": [r["file"] for r in d["new_jpegs"]],
        "historical_reused": [r.get("historical_id") for r in d["historical_reused"]],
        "defect_findings": [
            {"path": x["path"], "defects": x.get("defects", [])}
            for x in d.get("existing_archive_defects", []) if x.get("defects")
        ],
        "all_emitted_checks_ok": all(
            f["all_ok"] for f in d["verification"]),
    }, ensure_ascii=False, indent=2))


def cmd_demo(args: argparse.Namespace) -> int:
    out = os.path.abspath(args.out)
    instance = os.path.join(out, "instance")
    paths = build_demo_instance(instance)
    print(f"[demo] instance written to {instance}")

    manifest = load_manifest(paths["audit"])
    v1_dir = os.path.join(out, "release_v1")
    r1 = build_bundle(manifest, v1_dir)
    _print_summary(r1)
    if not r1.ok:
        print("[demo] v1 bundle reported failure", file=sys.stderr)
        return 2

    # Late ticket phase: T1 affects only L2.  Promote v1's issued JPEGs into
    # the catalog so unchanged layouts reuse them and stay queryable.
    with open(paths["ticket"], "r", encoding="utf-8") as fh:
        ticket_raw = json.load(fh)
    ticket = Ticket(id=ticket_raw["ticket_id"], affects=ticket_raw["affects"],
                    patch=ticket_raw.get("patch", {}))
    amended = apply_ticket(manifest, ticket)
    v1_catalog = catalog_from_delivery(
        os.path.join(v1_dir, "delivery_manifest.json"), v1_dir)
    amended.historical.extend(v1_catalog)

    v2_dir = os.path.join(out, "release_v2")
    r2 = build_bundle(amended, v2_dir)
    print("[demo] after late ticket T1:")
    _print_summary(r2)
    print(f"[demo] v2 new files: {[r['file'] for r in r2.delivery['new_jpegs']]}")
    if not r2.ok:
        print("[demo] v2 bundle reported failure", file=sys.stderr)
        return 2
    print("[demo] OK — inspect release_v1/report.md and release_v2/report.md")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.audit, input_root=args.input_root)
    if args.quota is not None:
        manifest.quota = int(args.quota)
    for ticket_path in args.ticket or []:
        with open(ticket_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        ticket = Ticket(id=str(raw.get("ticket_id", os.path.basename(ticket_path))),
                        affects=list(raw.get("affects", [])),
                        patch=raw.get("patch", {}) or {})
        manifest = apply_ticket(manifest, ticket)
    result = build_bundle(manifest, args.out)
    _print_summary(result)
    return 0 if result.ok else 2


def cmd_verify_bundle(args: argparse.Namespace) -> int:
    bundle = os.path.abspath(args.bundle)
    dm_path = os.path.join(bundle, "delivery_manifest.json")
    with open(dm_path, "r", encoding="utf-8") as fh:
        delivery = json.load(fh)
    audit_path = delivery.get("audit_manifest")
    manifest = load_manifest(audit_path) if audit_path and os.path.isfile(audit_path) else None

    failures = 0
    for rec in delivery.get("new_jpegs", []):
        jpath = os.path.join(bundle, rec["file"])
        data = open(jpath, "rb").read()
        ok_hash = __import__("croparchive.verify", fromlist=["hash_bytes"]).hash_bytes(data) == rec["sha256"]
        print(f"[verify] {rec['file']} sha256={'OK' if ok_hash else 'MISMATCH'}")
        if not ok_hash:
            failures += 1
        if manifest is not None:
            source = manifest.sources.get(rec["source_id"])
            source_bytes = open(manifest.resolve(source.path), "rb").read() if source else b""
            from .geometry import Rect
            checks = verify_emitted_jpeg(
                manifest, rec["source_id"], Rect(*rec["rect"]),
                rec["orientation"], tuple(rec.get("corner_sequence", [])),
                data, source_bytes)
            for c in checks:
                print(f"    - {c.name}: {'PASS' if c.ok else 'FAIL'} {c.detail}")
                if not c.ok:
                    failures += 1
    print(f"[verify] {'ALL CHECKS PASSED' if failures == 0 else str(failures) + ' FAILURES'}")
    return 0 if failures == 0 else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crop_archive",
        description="EXIF-aware minimum-file JPEG crop archive producer")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="generate and run the faithful demo instance")
    p_demo.add_argument("--out", default=os.path.join("examples", "demo_run"))
    p_demo.set_defaults(func=cmd_demo)

    p_build = sub.add_parser("build", help="build a bundle from an audit sheet")
    p_build.add_argument("--audit", required=True)
    p_build.add_argument("--out", required=True)
    p_build.add_argument("--input-root", default=None)
    p_build.add_argument("--ticket", action="append", default=[],
                         help="late ticket JSON (repeatable, applied in order)")
    p_build.add_argument("--quota", type=int, default=None)
    p_build.set_defaults(func=cmd_build)

    p_ver = sub.add_parser("verify-bundle", help="re-verify a finished bundle")
    p_ver.add_argument("--bundle", required=True)
    p_ver.set_defaults(func=cmd_verify_bundle)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
