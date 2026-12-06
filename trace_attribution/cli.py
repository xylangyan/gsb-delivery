"""Command line interface for trace attribution and reconciliation.

Examples (from the workspace root, using the frozen project virtualenv)::

    .venv/bin/python -m trace_attribution.cli attribute \
        --segy task/data/small4.segy \
        --sheet task/sheets/sheet_joint4.json \
        --out task/out/sheet_joint4.manifest.json \
        --csv task/out/sheet_joint4.csv

    .venv/bin/python -m trace_attribution.cli reconcile \
        --segy task/data/small4.segy \
        --manifest task/out/sheet_joint4.manifest.json \
        --out task/out/sheet_joint4.reconciliation.json

    .venv/bin/python -m trace_attribution.cli scan \
        --segy task/data/small5.segy --keys inline_number,crossline_number
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from .api import resolve_segy_path, run_attribution
from .reconcile import (load_manifest, reconcile_manifest,
                        write_reconciliation_report)
from .report import write_manifest_csv, write_manifest_json
from .segy_index import scan_volume
from .sheet import ReceiptError, load_receipt


def _add_common_segy(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--segy", help="path to the SEG-Y volume")
    parser.add_argument("--endian", default=">", choices=(">", "<"),
                        help="SEG-Y byte order (default: big-endian '>')")


def _cmd_attribute(args: argparse.Namespace) -> int:
    if not args.sheet:
        print("error: --sheet is required", file=sys.stderr)
        return 2

    receipt = load_receipt(args.sheet)
    sheet_path = Path(args.sheet)
    resolved_segy = resolve_segy_path(args.segy, receipt, sheet_path)

    manifest = run_attribution(resolved_segy, receipt, receipt_path=sheet_path,
                               endian=args.endian)

    if args.reconcile or args.reconcile_out:
        report = reconcile_manifest(resolved_segy, manifest,
                                    max_traces=args.reconcile_max)
        manifest["reconciliation"] = report
        reconcile_out = Path(args.reconcile_out) if args.reconcile_out else None
        if reconcile_out is None and args.out:
            reconcile_out = Path(args.out).with_suffix(".reconciliation.json")
        if reconcile_out is not None:
            write_reconciliation_report(report, reconcile_out)
            print("reconciliation: {} traces re-read, all_checks_passed={} -> {}".format(
                len(report["traces"]), report["all_checks_passed"], reconcile_out))

    manifest_out = Path(args.out) if args.out else None
    csv_out = Path(args.csv) if args.csv else None
    if manifest_out is not None and csv_out is None and args.write_csv:
        csv_out = manifest_out.with_suffix(".csv")
    if manifest_out is not None:
        write_manifest_json(manifest, manifest_out)
    if csv_out is not None:
        write_manifest_csv(manifest, csv_out)
    if manifest_out is not None:
        print("manifest -> {}".format(manifest_out))
    if csv_out is not None:
        print("csv      -> {}".format(csv_out))

    for row in manifest["stations"]:
        if row["status"] == "signed":
            print("  {}/{:<16} -> trace {:>4}  header_offset={:<8} "
                  "samples=[{},{})".format(
                      row["voyage_id"], row["station_id"], row["trace_number"],
                      row["trace_header_offset"],
                      row["sample_range"]["sample_index_start"],
                      row["sample_range"]["sample_index_end"]))
        else:
            print("  {}/{:<16} -> {} (candidates={})".format(
                row["voyage_id"], row["station_id"], row["status"],
                row["candidate_trace_count"]))

    print("status={} mandatory={}/{} optional={}/{}".format(
        manifest["status"],
        manifest["objective"]["mandatory_signed"],
        manifest["objective"]["mandatory_total"],
        manifest["objective"]["optional_signed"],
        manifest["objective"]["optional_total"]))
    if manifest["diagnostics"]["dead_end"]:
        dead_end = manifest["diagnostics"]["dead_end"]
        print("BLOCKED: {} / {} - {}".format(
            dead_end["stuck_voyage_id"], dead_end["stuck_station_id"],
            dead_end["summary"]), file=sys.stderr)
        return 3
    return 0 if manifest["status"] == "complete" else 3


def _cmd_reconcile(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    traces = None
    if args.traces:
        traces = [int(part) for part in args.traces.split(",") if part.strip()]
    report = reconcile_manifest(args.segy, manifest, traces=traces,
                                max_traces=args.max_traces)
    out_path = Path(args.out) if args.out else Path(args.manifest).with_suffix(
        ".reconciliation.json")
    write_reconciliation_report(report, out_path)
    print(json.dumps({
        "all_checks_passed": report["all_checks_passed"],
        "selected_trace_numbers": report["selected_trace_numbers"],
        "out": str(out_path),
    }, ensure_ascii=False, indent=2))
    return 0 if report["all_checks_passed"] else 4


def _cmd_scan(args: argparse.Namespace) -> int:
    keys = None
    if args.keys:
        from .sheet import parse_condition_key
        keys = [parse_condition_key(name.strip()) for name in args.keys.split(",") if name.strip()]
    volume = scan_volume(args.segy, endian=args.endian, extra_keys=keys or ())
    print("file={} traces={} format={} bps={} header_start=3600".format(
        args.segy, volume.num_traces, volume.sample_type, volume.bytes_per_sample))
    for trace in volume.traces:
        key_text = " ".join("{}={}".format(key, trace.key_values.get(key))
                            for key in (args.keys.split(",") if args.keys else []))
        print("{:>4} offset={:<8} samples={:<4} sample_bytes={:<6} {}".format(
            trace.ordinal, trace.header_offset, trace.sample_count,
            trace.sample_byte_length, key_text))
    return 0


def _cmd_fixtures(args: argparse.Namespace) -> int:
    from .fixtures import build_all_fixtures
    paths = build_all_fixtures(Path(args.out_dir))
    for name, path in paths.items():
        print("{} -> {}".format(name, path))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trace_attribution",
        description="Attribute SEG-Y physical traces to ordered voyage stations.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_attr = sub.add_parser("attribute", help="solve a receipt and write a manifest")
    _add_common_segy(p_attr)
    p_attr.add_argument("--sheet", required=True, help="station receipt JSON")
    p_attr.add_argument("--out", help="manifest JSON output path")
    p_attr.add_argument("--csv", help="CSV output path (default beside --out)")
    p_attr.add_argument("--no-csv", dest="write_csv", action="store_false",
                        help="do not write a CSV beside the JSON manifest")
    p_attr.set_defaults(write_csv=True)
    p_attr.add_argument("--reconcile", action="store_true",
                        help="also re-read signed traces through Segpy")
    p_attr.add_argument("--reconcile-out", help="reconciliation report JSON path")
    p_attr.add_argument("--reconcile-max", type=int, default=None,
                        help="thin reconciled traces to at most this many")
    p_attr.set_defaults(func=_cmd_attribute)

    p_rec = sub.add_parser("reconcile", help="re-read traces and audit a manifest")
    p_rec.add_argument("--segy", required=True)
    p_rec.add_argument("--manifest", required=True)
    p_rec.add_argument("--out")
    p_rec.add_argument("--traces", help="comma-separated physical ordinals")
    p_rec.add_argument("--max-traces", type=int, default=None)
    p_rec.set_defaults(func=_cmd_reconcile)

    p_scan = sub.add_parser("scan", help="header-only sequential scan table")
    _add_common_segy(p_scan)
    p_scan.add_argument("--keys", help="comma-separated header field names")
    p_scan.set_defaults(func=_cmd_scan)

    p_fix = sub.add_parser("fixtures", help="build the worked-example SEG-Y volumes")
    p_fix.add_argument("--out-dir", default="task/data")
    p_fix.set_defaults(func=_cmd_fixtures)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ReceiptError, ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
