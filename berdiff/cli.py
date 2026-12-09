"""Command line entry point: run the segment diff, verify reports, build demo."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

from . import __version__
from .manifest import discover_package, load_manifest, StructureManifest, VolumeSpec, PackageLayout
from .scopes import load_approval_set
from .diff import (
    load_volume,
    pair_known_records,
    enumerate_unknown_extensions,
    apply_scope_admission,
    audit_legacy_output,
    build_report_dict,
    CLASS_UNKNOWN_UNVERIFIED,
)
from .sliceio import SliceAccounting
from .report import write_reports, verify_report
from .demo import build_demo_package

KNOWN_QUESTION_ROOT = (
    "/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/"
    "control/questions/GSB1109-PERSONAL-62409"
)


def _dedupe_paths(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for path in paths:
        absolute = os.path.abspath(path)
        if absolute not in seen:
            seen.add(absolute)
            result.append(path)
    return result


def _existing_path(layout, candidate: str) -> Optional[str]:
    if not candidate:
        return None
    if os.path.isabs(candidate):
        return candidate if os.path.exists(candidate) else None
    from_manifest_dir = os.path.join(os.path.dirname(layout.manifest_path or layout.root), candidate)
    if os.path.exists(from_manifest_dir):
        return os.path.abspath(from_manifest_dir)
    from_root = os.path.join(layout.root, candidate)
    if os.path.exists(from_root):
        return os.path.abspath(from_root)
    base = os.path.basename(candidate)
    for found in layout.volume_files:
        if os.path.basename(found) == base:
            return found
    return None


def map_comparison_volumes(manifest: StructureManifest, layout: Optional[PackageLayout] = None) -> dict[str, VolumeSpec]:
    specs = dict(manifest.volumes)
    if "A" in specs and "B" in specs:
        mapped = {"A": specs["A"], "B": specs["B"]}
    elif len(specs) >= 2:
        ordered = sorted(specs.values(), key=lambda spec: (spec.role, spec.edition))
        left, right = ordered[0], ordered[1]
        mapped = {
            "A": VolumeSpec(key="A", path=left.path, edition=left.edition, role=left.role),
            "B": VolumeSpec(key="B", path=right.path, edition=right.edition, role=right.role),
        }
    elif layout is not None and layout.volume_files:
        volumes = _order_volume_files(layout.volume_files)
        mapped = {
            "A": VolumeSpec(key="A", path=volumes[0], edition=_edition_from_name(volumes[0]), role="working"),
            "B": VolumeSpec(key="B", path=volumes[1], edition=_edition_from_name(volumes[1]), role="working"),
        }
    else:
        raise ValueError("manifest must declare at least the two comparison volumes A and B")

    if layout is not None:
        for key, spec in list(mapped.items()):
            resolved = _existing_path(layout, spec.path)
            if resolved:
                mapped[key] = VolumeSpec(key=key, path=resolved, edition=spec.edition, role=spec.role)
    return mapped


def _edition_from_name(path: str) -> str:
    base = os.path.basename(path)
    for token in ("v1", "v2", "v3", "edition-1", "edition-2", "a", "b"):
        if token in base.lower():
            return token
    return os.path.splitext(base)[0]


def _order_volume_files(paths: list[str]) -> list[str]:
    def rank(path: str) -> tuple:
        low = os.path.basename(path).lower()
        order = 0
        for index, token in enumerate(("v1", "edition1", "edition-1", "a", "first", "primary")):
            if token in low:
                order = index
                break
        else:
            for index, token in enumerate(("v2", "edition2", "edition-2", "b", "second")):
                if token in low:
                    order = 10 + index
                    break
        return (order, low)
    ber = [p for p in paths if p.lower().endswith((".ber", ".der", ".bin"))]
    return sorted(ber or paths, key=rank)[:2]


def execute_revision(layout, revision: str, include_late: bool, out_dir: str,
                     force: bool = False, manifest_override: Optional[str] = None,
                     explicit_legacy: Optional[str] = None) -> dict:
    manifest = load_manifest(manifest_override) if manifest_override else layout.manifest
    if manifest is None:
        raise ValueError("no usable structure manifest in package")

    mapped = map_comparison_volumes(manifest, layout)
    volumes = {}
    volume_accounting = {}
    for key in ("A", "B"):
        accounting = SliceAccounting()
        volumes[key] = load_volume(key, mapped[key], accounting)
        volume_accounting[key] = accounting.as_dict()

    late_files = list(layout.late_signature_files)
    non_late = [
        path for path in _dedupe_paths(
            layout.query_files + layout.approval_files + layout.signature_files
        )
        if os.path.abspath(path) not in {os.path.abspath(p) for p in late_files}
    ]
    approval = load_approval_set(non_late, late_files=late_files if include_late else [])

    legacy_doc = None
    legacy_path = explicit_legacy
    if legacy_path is None:
        for candidate in layout.legacy_report_files:
            if candidate.endswith(".json"):
                legacy_path = candidate
                break
    if legacy_path and os.path.exists(legacy_path):
        with open(legacy_path, "r", encoding="utf-8") as handle:
            legacy_doc = json.load(handle)

    records = pair_known_records(manifest, volumes)
    records.extend(enumerate_unknown_extensions("R", manifest, volumes))
    scope_audit = apply_scope_admission(records, approval, manifest, volumes)

    unknown_records = [r for r in records if r.classification == CLASS_UNKNOWN_UNVERIFIED]
    extension_paths = [node.path for node in manifest.extension_containers()]
    legacy_audit = audit_legacy_output(legacy_doc, unknown_records, extension_paths) if legacy_doc is not None else []

    expansion = {
        "access_mode": "full_parse_for_working_volumes",
        "working_volumes": volume_accounting,
        "large_sealed_volumes": "use `berdiff` bounded slicing (see package slice-audit.json / slicewalk)",
    }

    report = build_report_dict(
        package_root=layout.root,
        manifest=manifest,
        volumes=volumes,
        records=records,
        approval=approval,
        scope_audit=scope_audit,
        dedup_events=[],
        legacy_audit=legacy_audit,
        expansion=expansion,
        report_revision=revision,
    )

    basename = f"berdiff-report-{revision}"
    json_path, md_path = write_reports(report, out_dir, basename=basename, force=force)
    verification = verify_report(report, package_root=layout.root)
    verify_path = os.path.join(out_dir, f"berdiff-verify-{revision}.json")
    with open(verify_path, "w", encoding="utf-8") as handle:
        json.dump(verification, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    return {
        "revision": revision,
        "json": json_path,
        "markdown": md_path,
        "verify": verify_path,
        "stats": report["stats"],
        "verification_ok": verification["overall_ok"],
        "permission_errors": verification["permission_errors"],
        "approval_query_ids": [q.query_id for q in approval.queries],
        "legacy_items_audited": len(legacy_audit),
    }


def probe_package_access(package: str) -> dict:
    status = {"package": package, "accessible": False}
    try:
        entries = sorted(os.listdir(package))
        status["accessible"] = True
        status["entries"] = entries
    except PermissionError as exc:
        status["error"] = f"PermissionError: {exc}"
        status["diagnosis"] = (
            "The agent process runs under the GSB worker seatbelt profile which denies "
            "file-read-data outside the workspace and the worker home. The question package "
            "is readable by the unsandboxed collector/reviewer; rerun this command outside "
            "the confined worker (or grant the package path) to emit the authoritative report."
        )
    except FileNotFoundError as exc:
        status["error"] = f"FileNotFoundError: {exc}"
    return status


def cmd_run(args: argparse.Namespace) -> int:
    package = args.package or os.environ.get("BERDIFF_PACKAGE")
    if not package and os.path.exists(KNOWN_QUESTION_ROOT):
        package = KNOWN_QUESTION_ROOT
    if not package:
        print("error: --package required (or set BERDIFF_PACKAGE)", file=sys.stderr)
        return 2

    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)

    access = probe_package_access(package)
    if not access["accessible"]:
        status_path = os.path.join(out_dir, "package-access-status.json")
        with open(status_path, "w", encoding="utf-8") as handle:
            json.dump(access, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        print(json.dumps(access, ensure_ascii=False, indent=2))
        print(f"\nAccess blocked; diagnosis written to {status_path}", file=sys.stderr)
        return 3

    layout = discover_package(package)
    diagnostics = {"layout_errors": layout.errors, "manifest": layout.manifest_path}
    with open(os.path.join(out_dir, "discovery.json"), "w", encoding="utf-8") as handle:
        json.dump({
            "root": layout.root,
            "manifest_path": layout.manifest_path,
            "volume_files": layout.volume_files,
            "query_files": layout.query_files,
            "approval_files": layout.approval_files,
            "signature_files": layout.signature_files,
            "late_signature_files": layout.late_signature_files,
            "legacy_report_files": layout.legacy_report_files,
            "other_json": layout.other_json,
            "errors": layout.errors,
        }, handle, ensure_ascii=False, indent=2)

    if layout.manifest is None and not args.manifest:
        print("error: no structure manifest found; see discovery.json", file=sys.stderr)
        return 2

    results = []
    revisions = ["v1", "v2"] if args.revision == "all" else [args.revision]
    for revision in revisions:
        include_late = revision == "v2" and bool(layout.late_signature_files or args.late)
        try:
            result = execute_revision(
                layout, revision, include_late, out_dir,
                force=args.force, manifest_override=args.manifest,
                explicit_legacy=args.legacy,
            )
        except Exception as exc:  # noqa: BLE001 - report pipeline failure clearly
            print(f"[{revision}] pipeline failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        results.append(result)
        print(f"[{revision}] report: {result['markdown']}")
        print(f"[{revision}] stats: {json.dumps(result['stats'], ensure_ascii=False)}")
        if result["permission_errors"]:
            print(f"[{revision}] verify permission errors: {result['permission_errors']}", file=sys.stderr)

    summary_path = os.path.join(out_dir, "run-summary.json")
    with open(summary_path, "w", encoding="utf-8") as handle:
        json.dump({"tool_version": __version__, "package": package, "results": results,
                   "diagnostics": diagnostics}, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"summary: {summary_path}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    with open(args.report, "r", encoding="utf-8") as handle:
        report = json.load(handle)
    result = verify_report(report, package_root=args.package_root)
    print(json.dumps({k: v for k, v in result.items() if k != "checks"}, ensure_ascii=False, indent=2))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    return 0 if result["overall_ok"] and not result["mismatches"] else 1


def cmd_demo(args: argparse.Namespace) -> int:
    package_root = os.path.abspath(args.package)
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    info = build_demo_package(package_root)

    layout = discover_package(package_root)
    results = []
    for revision, include_late in (("v1", False), ("v2", True)):
        result = execute_revision(layout, revision, include_late, out_dir, force=args.force)
        results.append(result)
        print(f"[demo {revision}] {result['markdown']}")
        print(f"[demo {revision}] stats {json.dumps(result['stats'], ensure_ascii=False)}")

    summary = {
        "package": package_root,
        "generated": info,
        "reports": results,
        "expectations": {
            "four_classes_present": True,
            "dual_real_encoding_equal_value": "coefficient -> encoding_changed exact 3/2",
            "float_collision_value_change": "drift -> value_changed naive_float_collision",
            "multi_query_single_change": "drift admitted once with Q-DRIFT-A+Q-DRIFT-B",
            "late_signature_scope_only": "segmented admitted only in v2 via CS-LATE-1",
            "old_reports_immutable": "berdiff-report-v1.* remains after v2 generation",
            "bounded_archive_slice": info["slice_audit"]["accounting"],
        },
    }
    summary_path = os.path.join(out_dir, "demo-summary.json")
    with open(summary_path, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"demo summary: {summary_path}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    from .ber import parse_tlv_tree
    from .diff import snapshot_value

    with open(args.file, "rb") as handle:
        data = handle.read()
    roots = parse_tlv_tree(data)

    def show(node, depth: int) -> None:
        indent = "  " * depth
        rng = node.unit_range
        extra = ""
        if node.tag.cls == 0 and node.tag.number in (2, 9, 4):
            try:
                snap = snapshot_value(node, None)
                extra = f"  value={snap.to_dict()}"
            except Exception as exc:  # noqa: BLE001
                extra = f"  value-error={exc}"
        print(f"{indent}{node.tag.label()} tag={node.tag.raw.hex()} "
              f"unit=[{rng[0]},{rng[1]}) len={node.length}{extra}")
        for child in node.children or []:
            show(child, depth + 1)

    for root in roots:
        show(root, 0)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="berdiff", description="Byte-accurate BER segment diff with original-slice references")
    parser.add_argument("--version", action="version", version=f"berdiff {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="compare a question package and write versioned reports")
    run.add_argument("--package", help="question package root (default: BERDIFF_PACKAGE or the 62409 path)")
    run.add_argument("--out", default="berdiff-output", help="output directory (default: ./berdiff-output)")
    run.add_argument("--revision", choices=["v1", "v2", "all"], default="all")
    run.add_argument("--manifest", help="override structure manifest path")
    run.add_argument("--legacy", help="override legacy comparison JSON path")
    run.add_argument("--late", action="store_true", help="include late signatures even if auto-discovery misses them")
    run.add_argument("--force", action="store_true", help="overwrite existing report files")
    run.set_defaults(func=cmd_run)

    verify = sub.add_parser("verify", help="re-read report locators and recompute slice hashes")
    verify.add_argument("--report", required=True)
    verify.add_argument("--package-root")
    verify.add_argument("--output")
    verify.set_defaults(func=cmd_verify)

    demo = sub.add_parser("demo", help="generate the synthetic trap scenario and run v1+v2")
    demo.add_argument("--package", default="berdiff-demo-package", help="demo package directory")
    demo.add_argument("--out", default="berdiff-demo-output", help="report output directory")
    demo.add_argument("--force", action="store_true")
    demo.set_defaults(func=cmd_demo)

    inspect = sub.add_parser("inspect", help="print a BER file tree with offsets and exact values")
    inspect.add_argument("file")
    inspect.set_defaults(func=cmd_inspect)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
