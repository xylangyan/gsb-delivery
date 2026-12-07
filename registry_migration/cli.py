"""Command line interface for the dual-reader registry migration.

Examples
--------
``python -m registry_migration build --archive data/small_sheet.jsonl \\
    --revision data/revision_withdraw_a.json --outdir deliverables``

``python -m registry_migration verify --outdir deliverables``
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .engine import (
    MASTER_DB_NAMES,
    apply_revision,
    assemble_report,
    regenerate_reports,
    run_build,
)
from .model import ReaderMode
from .reading import group_records
from .report import shared_document
from .store import IndexStore


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="registry_migration",
        description="Migrate offline file registrations with yarl WHATWG + RFC read keys.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser(
        "build", help="Parse an archive and export both indexes + reports."
    )
    build.add_argument(
        "--archive", required=True, help="Archive sheet (JSONL/JSON/TSV/CSV/txt)."
    )
    build.add_argument(
        "--revision",
        action="append",
        default=[],
        help="Revision patch JSON (repeatable, applied in order).",
    )
    build.add_argument("--outdir", default="deliverables", help="Output directory.")

    revise = sub.add_parser(
        "apply-revision",
        help="Append one revision to an existing index set using segment cache.",
    )
    revise.add_argument("--outdir", default="deliverables")
    revise.add_argument("--revision", required=True, help="Revision patch JSON.")

    report_cmd = sub.add_parser(
        "report", help="Reopen indexes and regenerate report artifacts."
    )
    report_cmd.add_argument("--outdir", default="deliverables")

    shared = sub.add_parser(
        "shared", help="Print cross-mode shared original registrations."
    )
    shared.add_argument("--outdir", default="deliverables")
    shared.add_argument(
        "--version", default=None, help="Version id (default: current)."
    )

    query = sub.add_parser("query-key", help="Query one read key in one index.")
    query.add_argument("--outdir", default="deliverables")
    query.add_argument("--mode", choices=[m.value for m in ReaderMode], required=True)
    query.add_argument(
        "--key-text", required=True, help="Printed key text or key signature."
    )
    query.add_argument("--version", default=None)

    verify = sub.add_parser(
        "verify",
        help="Reopen both indexes and recompute every key via yarl URL equality.",
    )
    verify.add_argument("--outdir", default="deliverables")
    return parser


def _open_stores(outdir: Path) -> dict[ReaderMode, IndexStore]:
    stores: dict[ReaderMode, IndexStore] = {}
    for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
        db_path = outdir / MASTER_DB_NAMES[mode]
        if not db_path.exists():
            raise SystemExit(f"missing index {db_path}; run `build` first")
        stores[mode] = IndexStore(db_path, mode, create=False)
    return stores


def _resolve_version(store: IndexStore, version: str | None) -> str:
    if version:
        known = {row["version_id"] for row in store.list_versions()}
        if version not in known:
            raise SystemExit(f"unknown version {version!r}; known: {sorted(known)}")
        return version
    current = store.current_version_id()
    if current is None:
        versions = store.list_versions()
        if not versions:
            raise SystemExit("index has no versions")
        current = versions[-1]["version_id"]
    return current


def _cmd_build(args: argparse.Namespace) -> int:
    outcome = run_build(args.archive, args.revision, args.outdir)
    print(f"Built indexes in {outcome.outdir}")
    for mode, path in outcome.index_paths.items():
        print(f"  {mode.value:6s} -> {path}")
    print(f"  conflicts -> {outcome.conflict_path}")
    print(f"  shared    -> {outcome.shared_path}")
    print(f"  report    -> {outcome.report_path}")
    for version in outcome.versions:
        w_conflicts = len(version["modes"]["whatwg"]["conflicts"])
        r_conflicts = len(version["modes"]["rfc"]["conflicts"])
        w_keys = len(version["modes"]["whatwg"]["groups"])
        r_keys = len(version["modes"]["rfc"]["groups"])
        print(
            f"  {version['version_id']} {version['label']}: "
            f"WHATWG keys={w_keys} conflicts={w_conflicts}; "
            f"RFC keys={r_keys} conflicts={r_conflicts}"
        )
    return 0


def _cmd_apply_revision(args: argparse.Namespace) -> int:
    result = apply_revision(args.outdir, args.revision)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    report = regenerate_reports(args.outdir)
    print(
        f"Regenerated report for {len(report['versions'])} version(s) in {args.outdir}"
    )
    return 0


def _cmd_shared(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir)
    stores = _open_stores(outdir)
    try:
        meta = stores[ReaderMode.WHATWG].meta_all()
        report = assemble_report(
            outdir=outdir,
            archive_source=meta.get("archive_source"),
            archive_sha256=meta.get("archive_sha256"),
            archive_record_count=int(meta.get("archive_record_count", "0") or 0),
            archive_segment_count=int(meta.get("archive_segment_count", "0") or 0),
            stores=stores,
        )
        document = shared_document(report)
        if args.version:
            document["versions"] = [
                version
                for version in document["versions"]
                if version["version_id"] == args.version
            ]
            if not document["versions"]:
                raise SystemExit(f"no shared data for version {args.version!r}")
        print(json.dumps(document, ensure_ascii=False, indent=2))
        return 0
    finally:
        for store in stores.values():
            store.close()


def _cmd_query_key(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir)
    mode = ReaderMode(args.mode)
    store = IndexStore(outdir / MASTER_DB_NAMES[mode], mode, create=False)
    try:
        version_id = _resolve_version(store, args.version)
        groups = store.load_groups(version_id)
        match = next(
            (
                group
                for group in groups
                if group["key_text"] == args.key_text
                or group["signature"] == args.key_text
            ),
            None,
        )
        if match is None:
            available = [group["key_text"] for group in groups]
            raise SystemExit(
                f"no key {args.key_text!r} in {mode.value} {version_id}; "
                f"available key texts: {available}"
            )
        conflicts = [
            conflict
            for conflict in store.load_conflicts(version_id)
            if conflict["key_signature"] == match["signature"]
        ]
        print(
            json.dumps(
                {
                    "version_id": version_id,
                    "mode": mode.value,
                    "group": match,
                    "conflicts": conflicts,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        store.close()


def _cmd_verify(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir)
    failures: list[str] = []
    for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
        db_path = outdir / MASTER_DB_NAMES[mode]
        store = IndexStore(db_path, mode, create=False)
        try:
            integrity = store.integrity_check()
            if integrity != "ok":
                failures.append(f"{mode.value}: integrity_check={integrity}")
            for version_row in store.list_versions():
                version_id = version_row["version_id"]
                records = store.load_registrations(version_id)
                expected_groups = group_records(records, mode)
                expected: dict[str, list[str]] = {}
                expected_status: dict[str, str] = {}
                for group in expected_groups:
                    signature = group.view.signature
                    expected[signature] = [
                        m.reg_id for m in sorted(group.members, key=lambda r: r.ordinal)
                    ]
                    file_nos: list[str] = []
                    for member in group.members:
                        if member.file_no not in file_nos:
                            file_nos.append(member.file_no)
                    expected_status[signature] = (
                        "clean" if len(file_nos) == 1 else "conflict"
                    )
                stored_groups = store.load_groups(version_id)
                stored = {group["signature"]: group for group in stored_groups}
                if set(stored) != set(expected):
                    failures.append(
                        f"{mode.value} {version_id}: key signature mismatch "
                        f"(missing={set(expected) - set(stored)}, extra={set(stored) - set(expected)})"
                    )
                for signature, member_ids in expected.items():
                    group = stored.get(signature)
                    if group is None:
                        continue
                    if group["member_reg_ids"] != member_ids:
                        failures.append(
                            f"{mode.value} {version_id} key {group['key_text']}: "
                            f"members {group['member_reg_ids']} != recomputed {member_ids}"
                        )
                    if group["status"] != expected_status[signature]:
                        failures.append(
                            f"{mode.value} {version_id} key {group['key_text']}: "
                            f"status {group['status']} != recomputed {expected_status[signature]}"
                        )
                for conflict in store.load_conflicts(version_id):
                    if expected_status.get(conflict["key_signature"]) != "conflict":
                        failures.append(
                            f"{mode.value} {version_id}: stored conflict for "
                            f"{conflict['key_text']} is not a conflict on recompute"
                        )
            for snapshot in sorted(
                (outdir / "snapshots").glob(f"{mode.value}_*.sqlite")
            ):
                snapshot_store = IndexStore(snapshot, mode, create=False)
                try:
                    if snapshot_store.integrity_check() != "ok":
                        failures.append(
                            f"snapshot {snapshot.name}: integrity check failed"
                        )
                finally:
                    snapshot_store.close()
            print(
                f"{mode.value}: verified {len(store.list_versions())} version(s) in {db_path}"
            )
        finally:
            store.close()
    if failures:
        print("VERIFY FAILED:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print(
        "VERIFY OK: all keys, members, statuses and snapshots recompute via yarl URL equality."
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "build": _cmd_build,
        "apply-revision": _cmd_apply_revision,
        "report": _cmd_report,
        "shared": _cmd_shared,
        "query-key": _cmd_query_key,
        "verify": _cmd_verify,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
