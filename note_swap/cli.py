# -*- coding: utf-8 -*-
"""Command line interface for the inspection-table ``note`` swap.

Examples
--------
Release a clean batch into a provenance archive (marker ``?``):

    python -m note_swap process inspection.csv --archive ./arch/run1 \\
        --encoding utf-8 --marker '?' --block-size 65536

Use the approved space-prefixed legacy marker and a lock sidecar:

    python -m note_swap process inspection-latin1.csv --archive ./arch/run2 \\
        --encoding latin-1 --marker ' ?' --locks locks.json

Direct atomic swap to a single repair CSV:

    python -m note_swap swap in.csv out/swapped.csv --marker '?'

Reopen an archive and verify / locate bytes:

    python -m note_swap verify ./arch/run1
    python -m note_swap locate ./arch/run1 --row 7 --role manual
    python -m note_swap locate ./arch/run1 --defect D000003
    python -m note_swap block-check in.csv --sizes 1,3,7,64,4096
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from . import __version__
from .engine import (
    BatchUnderReview,
    NoteSwapError,
    locate_cell,
    locate_defect,
    process_batch,
    swap_file,
    verify_archive,
)
from .policy import LEGACY_MARKERS, LockSet
from .ports import compare_block_sizes


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="note-swap",
        description="Swap the device/manual duplicate 'note' columns of inspection CSV batches "
        "with three-state row classification, two-port cross-check and byte-level archive.",
    )
    parser.add_argument("--version", action="version", version=f"note_swap {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--encoding", default="utf-8", help="declared source encoding (default utf-8; try latin-1)")
    common.add_argument(
        "--marker",
        choices=list(LEGACY_MARKERS),
        default=None,
        help="the single authorized legacy missing marker: '?' or ' ?' (space preserved)",
    )
    common.add_argument("--block-size", type=int, default=65536, help="strict scanner block size in bytes")
    common.add_argument("--locks", default=None, help="JSON lock policy file preserving original writings")
    common.add_argument("--lock", action="append", default=[], help="lock spec ROW:role[:value-or-offset], repeatable")
    common.add_argument("--parallel", action="store_true", help="drive both read ports on parallel threads")

    p_process = sub.add_parser("process", parents=[common], help="build archive + gated swapped CSV")
    p_process.add_argument("source", help="source inspection CSV (hundreds of MiB supported, streaming)")
    p_process.add_argument("--archive", default=None, help="archive directory to create/populate")
    p_process.add_argument("--out-root", default=None, help="root for auto-named archives when --archive omitted")
    p_process.add_argument("--force", action="store_true", help="refresh an existing archive directory")
    p_process.add_argument("--json", action="store_true", help="print the full report as JSON")

    p_swap = sub.add_parser("swap", parents=[common], help="streaming atomic swap to one destination CSV")
    p_swap.add_argument("source")
    p_swap.add_argument("destination")
    p_swap.add_argument("--json", action="store_true")

    p_verify = sub.add_parser("verify", help="reopen archive source.csv and swapped.csv and re-verify")
    p_verify.add_argument("archive")
    p_verify.add_argument("--json", action="store_true")

    p_locate = sub.add_parser("locate", help="reopen files and locate a cell or recorded defect byte window")
    p_locate.add_argument("archive")
    p_locate.add_argument("--row", type=int, default=None, help="1-based data row number")
    p_locate.add_argument("--role", choices=["device", "manual"], default=None)
    p_locate.add_argument("--defect", default=None, help="defect id such as D000001 or byte offset")
    p_locate.add_argument("--json", action="store_true", help="print JSON (default prints a readable report)")

    p_blocks = sub.add_parser("block-check", help="scan at multiple block sizes and compare signatures")
    p_blocks.add_argument("source")
    p_blocks.add_argument("--encoding", default="utf-8")
    p_blocks.add_argument("--sizes", default="1,2,3,7,64,4096,65536")
    p_blocks.add_argument("--json", action="store_true")

    return parser


def _locks_from_args(args: argparse.Namespace) -> Optional[LockSet]:
    rules: List = []
    if args.locks:
        file_locks = LockSet.from_file(args.locks)
        rules.extend(file_locks.rules)
    for spec in args.lock:
        rules.append(LockSet._parse_cli_spec(spec))
    return LockSet(rules) if rules else None


def _print_review(report) -> None:
    print(f"[待核] batch held for review: {report.blocker_total} blocking cell(s)")
    if report.archive:
        print(f"  archive : {report.archive}")
    if report.review_path:
        print(f"  report  : {report.review_path}")
    blockers_path = f"{report.archive}/blockers.jsonl" if report.archive else None
    if blockers_path:
        print(f"  cells   : {blockers_path}")
    for blocker in report.blockers[:20]:
        cell = blocker.get("cell", {})
        coordinates = " ".join(
            f"{key}={value!r}"
            for key, value in cell.items()
            if key in ("data_row", "role", "column_index", "offset_start", "raw_repr", "raw_hex")
        )
        print(f"  - [{blocker.get('code')}] {coordinates}")
        print(f"      {blocker.get('message')}")
    if report.blocker_total > len(report.blockers):
        print(f"  ... {report.blocker_total - len(report.blockers)} more in blockers.jsonl")


def _print_ready(report) -> None:
    print("[完成] batch released")
    print(f"  archive : {report.archive}")
    print(f"  product : {report.swapped}")
    print(f"  manifest: {report.manifest_path}")
    counts = report.counts
    if counts:
        print("  states  : " + ", ".join(f"{key}={value}" for key, value in sorted(counts.items())))
    readback = report.readback or {}
    if readback:
        print(
            f"  readback: ok={readback.get('ok')} cells={readback.get('note_cells_checked')} "
            f"forms={json.dumps(readback.get('form_counts', {}), ensure_ascii=False)}"
        )
        print(
            f"  quoting : quoted_text={readback.get('quoted_text_total', 0)} "
            f"locked_verbatim={readback.get('locked_verbatim_total', 0)}"
        )
    if report.defect_total:
        print(f"  defects : {report.defect_total} recorded in defects.jsonl (use `note-swap locate --defect`)")


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "process":
            locks = _locks_from_args(args)
            report = process_batch(
                args.source,
                archive_dir=args.archive,
                encoding=args.encoding,
                marker=args.marker,
                block_size=args.block_size,
                locks=locks,
                parallel_ports=args.parallel,
                force=args.force,
                out_root=args.out_root,
            )
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            elif report.status == "review":
                _print_review(report)
            else:
                _print_ready(report)
            return 0 if report.status == "ready" else 3

        if args.command == "swap":
            locks = _locks_from_args(args)
            try:
                report = swap_file(
                    args.source,
                    args.destination,
                    encoding=args.encoding,
                    marker=args.marker,
                    block_size=args.block_size,
                    locks=locks,
                    parallel_ports=args.parallel,
                )
            except BatchUnderReview as exc:
                if args.json:
                    print(json.dumps(exc.report.to_dict(), ensure_ascii=False, indent=2))
                else:
                    _print_review(exc.report)
                return 3
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"[完成] swapped CSV written atomically: {report.swapped}")
                print(f"  readback ok={report.readback.get('ok')} forms={report.readback.get('form_counts')}")
            return 0

        if args.command == "verify":
            readback = verify_archive(args.archive)
            if args.json:
                print(json.dumps(readback, ensure_ascii=False, indent=2))
            else:
                summary = {
                    "ok": readback["ok"],
                    **{
                        key: value
                        for key, value in readback.items()
                        if key not in ("locked_verbatim_cells", "quoted_text_cells", "mismatches")
                    },
                }
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                if not readback["ok"]:
                    for mismatch in readback["mismatches"][:20]:
                        print(f"  MISMATCH {mismatch}")
            return 0 if readback["ok"] else 4

        if args.command == "locate":
            if args.defect:
                result = locate_defect(args.archive, args.defect)
            elif args.row is not None and args.role:
                result = locate_cell(args.archive, args.row, args.role)
            else:
                parser.error("locate requires either --defect ID or both --row N and --role {device,manual}")
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            else:
                _print_locate(result)
            return 0

        if args.command == "block-check":
            sizes = [int(part) for part in args.sizes.split(",") if part.strip()]
            result = compare_block_sizes(args.source, encoding=args.encoding, block_sizes=tuple(sizes))
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["consistent"] else 4

    except (NoteSwapError, FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    parser.error(f"unknown command {args.command!r}")
    return 2


def _print_locate(result: dict) -> None:
    if "defect" in result:
        defect = result["defect"]
        print(f"defect {defect.get('id')} at source offset {defect.get('offset')} ({defect.get('kind')})")
        src = result.get("source_reopen") or {}
        print(f"  source reopen [{src.get('requested_span')}] exact={src.get('exact_repr')}")
        prod = result.get("product_reopen")
        if prod:
            print(f"  product reopen [{prod.get('requested_span')}] exact={prod.get('exact_repr')}")
            print(f"  same bytes in product: {result.get('same_bytes_in_product')}")
        return
    print(f"row {result['data_row']} / {result['role']} ({result['source_cell']['state']})")
    src = result.get("source_reopen")
    if src:
        print(f"  source {src['path']} [{src['requested_span']}] raw={src['exact_repr']}")
    else:
        print("  source: no original byte span (physically missing column position)")
    print(f"    parsed={result['source_cell'].get('strict_parsed')!r} marker_flags="
          f"strict={result['source_cell'].get('strict_marker')} lenient={result['source_cell'].get('lenient_marker')}")
    prod = result.get("product_reopen")
    if prod:
        print(f"  product {prod['path']} [{prod['requested_span']}] raw={prod['exact_repr']} form={result['product_cell'].get('out_form')}")


if __name__ == "__main__":
    raise SystemExit(main())
