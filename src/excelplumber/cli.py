"""CLI: excelplumber parse|inspect."""

import argparse
import dataclasses
import datetime
import json
import re
import sys
from decimal import Decimal

from .chunker import canonical_str, iter_chunks
from .config import ChunkOptions, ParseOptions
from .corrections import apply_mapped_correction, write_correction
from .errors import ExcelPlumberError, PendingReviewError
from .parser import parse as parse_file
from .reconcile import reconcile_workbooks, resolve_correction
from .window import WindowReader


class _Encoder(json.JSONEncoder):
    """Emits Decimal as a bare number literal and dates as ISO strings."""

    def default(self, o):
        if isinstance(o, Decimal):
            return float(o) if o != o.to_integral_value() else int(o)
        if isinstance(o, (datetime.date, datetime.datetime)):
            return canonical_str(o)
        return super().default(o)

    def iterencode(self, o, _one_shot=False):
        # Route Decimals through raw text so 0.1 does not become float noise.
        def scrub(obj):
            if isinstance(obj, Decimal):
                return _RawDecimal(obj)
            if isinstance(obj, dict):
                return {k: scrub(v) for k, v in obj.items()}
            if isinstance(obj, (list, tuple)):
                return [scrub(v) for v in obj]
            return obj

        return super().iterencode(scrub(o), _one_shot)


class _RawDecimal(float):
    """Carries a Decimal through json.dump with exact repr."""

    def __new__(cls, d: Decimal):
        obj = super().__new__(cls, float(d))
        obj._d = d
        return obj

    def __repr__(self) -> str:
        return canonical_str(self._d)


def _chunk_to_dict(c) -> dict:
    d = dataclasses.asdict(c)
    d["data"] = list(d["data"])
    return d


def _cmd_parse(args) -> int:
    popts = ParseOptions(sheet=args.sheet)
    copts = ChunkOptions(max_tokens=args.max_tokens, serializer=args.serializer)
    out = sys.stdout if args.out in (None, "-") else open(args.out, "w", encoding="utf-8")
    try:
        chunks = iter_chunks(args.file, options=copts, parse_options=popts)
        if args.format == "json":
            json.dump([_chunk_to_dict(c) for c in chunks], out, cls=_Encoder, indent=2)
            out.write("\n")
        else:
            for c in chunks:
                json.dump(_chunk_to_dict(c), out, cls=_Encoder)
                out.write("\n")
    finally:
        if out is not sys.stdout:
            out.close()
    return 0


def _cmd_inspect(args) -> int:
    popts = ParseOptions(sheet=args.sheet)
    blocks = parse_file(args.file, popts)
    for b in blocks:
        title = f" ({b.table_name})" if b.table_name else ""
        print(f"Table {b.table_index} on sheet {b.sheet_name!r}{title}")
        print(f"  rows {b.row_range[0]}..{b.row_range[1]}, {len(b.rows)} data row(s)")
        for col in b.columns:
            unit = f" [{col.unit}]" if col.unit else ""
            print(f"  - {col.name}: {col.dtype}{unit}")
        if b.footer_rows:
            print(f"  {len(b.footer_rows)} footer row(s) held out of data")
        for w in b.warnings:
            print(f"  ! {w}")
        print()
    return 0


def _parse_cli_value(text: str, value_type: str) -> object:
    if value_type == "str":
        return text
    if value_type == "bool":
        if text.lower() in ("1", "true", "yes", "y"):
            return True
        if text.lower() in ("0", "false", "no", "n"):
            return False
        raise SystemExit(f"error: cannot parse {text!r} as bool")
    if value_type == "number":
        try:
            return int(text) if re.fullmatch(r"[+-]?\d+", text) else float(text)
        except ValueError as exc:
            raise SystemExit(f"error: cannot parse {text!r} as number: {exc}") from exc
    # auto
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    try:
        return float(text)
    except ValueError:
        return text


def _cmd_window(args) -> int:
    with WindowReader(args.file) as reader:
        query = reader.window(args.sheet, args.range)
    payload = query.to_dict() if args.full else [c.to_dict() for c in query.cells]
    json.dump(payload, sys.stdout, cls=_Encoder, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_reconcile(args) -> int:
    sheets = [s.strip() for s in args.sheets.split(",") if s.strip()] if args.sheets else None
    report = reconcile_workbooks(args.old, args.new, sheets=sheets)
    json.dump(report.to_dict(), sys.stdout, cls=_Encoder, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_resolve(args) -> int:
    plan = resolve_correction(args.old, args.new, args.sheet, args.cell, new_sheet=args.new_sheet)
    json.dump(plan.to_dict(), sys.stdout, cls=_Encoder, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0 if plan.actionable else 3


def _cmd_correct(args) -> int:
    value = _parse_cli_value(args.value, args.value_type)
    result = write_correction(
        args.file, args.sheet, args.cell, value, args.out,
        resolve_anchor=not args.exact_cell,
    )
    json.dump(result.to_dict(), sys.stdout, cls=_Encoder, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_remap_correct(args) -> int:
    value = _parse_cli_value(args.value, args.value_type)
    try:
        result = apply_mapped_correction(
            args.old, args.new, args.sheet, args.old_cell, value,
            args.out, new_sheet=args.new_sheet,
        )
    except PendingReviewError as exc:
        payload = {"error": str(exc), "plan": exc.plan.to_dict() if exc.plan else None}
        json.dump(payload, sys.stderr, cls=_Encoder, ensure_ascii=False, indent=2)
        sys.stderr.write("\n")
        return 3
    json.dump(result.to_dict(), sys.stdout, cls=_Encoder, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="excelplumber")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("parse", help="parse a file into RAG-ready chunks")
    p.add_argument("file")
    p.add_argument("--out", default=None, help="output path, default stdout")
    p.add_argument("--max-tokens", type=int, default=512)
    p.add_argument("--sheet", default=None)
    p.add_argument("--format", choices=("jsonl", "json"), default="jsonl")
    p.add_argument("--serializer", default="pipe")
    p.set_defaults(fn=_cmd_parse)

    i = sub.add_parser("inspect", help="human-readable structure report")
    i.add_argument("file")
    i.add_argument("--sheet", default=None)
    i.set_defaults(fn=_cmd_inspect)

    w = sub.add_parser("window", help="read one small merged-aware query window as JSON")
    w.add_argument("file")
    w.add_argument("--sheet", required=True)
    w.add_argument("--range", required=True, help="A1 range, e.g. K100000:L100002 or A1")
    w.add_argument("--full", action="store_true", help="emit the whole WindowQuery envelope")
    w.set_defaults(fn=_cmd_window)

    rc = sub.add_parser("reconcile", help="map old workbook source cells to the new version")
    rc.add_argument("old")
    rc.add_argument("new")
    rc.add_argument("--sheets", default=None, help="comma-separated sheet names to pair")
    rc.set_defaults(fn=_cmd_reconcile)

    rs = sub.add_parser("resolve", help="resolve one old correction address to its new target")
    rs.add_argument("old")
    rs.add_argument("new")
    rs.add_argument("--sheet", required=True)
    rs.add_argument("--cell", required=True, help="old A1 address (may be a covered member)")
    rs.add_argument("--new-sheet", default=None)
    rs.set_defaults(fn=_cmd_resolve)

    c = sub.add_parser("correct", help="write a correction to the resolved anchor of a copy")
    c.add_argument("file")
    c.add_argument("--sheet", required=True)
    c.add_argument("--cell", required=True)
    c.add_argument("--value", required=True)
    c.add_argument("--value-type", choices=("auto", "str", "number", "bool"), default="auto")
    c.add_argument("--out", required=True)
    c.add_argument("--exact-cell", action="store_true", help="do not redirect covered cells to anchor")
    c.set_defaults(fn=_cmd_correct)

    mc = sub.add_parser(
        "remap-correct",
        help="route an old-address correction to the verified new anchor in a new copy",
    )
    mc.add_argument("old")
    mc.add_argument("new")
    mc.add_argument("--sheet", required=True)
    mc.add_argument("--old-cell", required=True)
    mc.add_argument("--value", required=True)
    mc.add_argument("--value-type", choices=("auto", "str", "number", "bool"), default="auto")
    mc.add_argument("--out", required=True)
    mc.add_argument("--new-sheet", default=None)
    mc.set_defaults(fn=_cmd_remap_correct)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except ExcelPlumberError as exc:
        print(f"error: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
