"""Command line entry points: ``python -m spotcheck demo|build``."""

from __future__ import annotations

import argparse
import json
import sys
import typing as T
from pathlib import Path

from .builder import build_product
from .ledger import write_ledger
from .model import SelectionItem
from .scenario import run_demo
from .source import SourceArchive
from .verify import verify_build


def _resolve_source_path(sheet_dir: Path, value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        direct = sheet_dir / candidate
        if direct.exists():
            return direct
        nested = sheet_dir / "sources" / candidate.name
        if nested.exists():
            return nested
        return direct
    return candidate


def _load_sheet(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _extract_jobs(sheet: dict, reader: T.Optional[str]) -> T.List[T.Tuple[str, T.List[SelectionItem]]]:
    if "readers" in sheet:
        readers = sheet["readers"]
        if reader is not None:
            if reader not in readers:
                raise SystemExit(f"reader {reader!r} not found; available: {sorted(readers)}")
            return [(reader, [SelectionItem.from_dict(item) for item in readers[reader]["selection"]])]
        return [
            (reader_id, [SelectionItem.from_dict(item) for item in spec["selection"]])
            for reader_id, spec in readers.items()
        ]
    product_id = sheet.get("product") or reader or "product"
    if "selection" not in sheet:
        raise SystemExit("sheet must contain either 'readers' or a top-level 'selection'")
    return [(product_id, [SelectionItem.from_dict(item) for item in sheet["selection"]])]


def cmd_build(args: argparse.Namespace) -> int:
    sheet_path = Path(args.sheet).resolve()
    sheet = _load_sheet(sheet_path)
    sheet_dir = sheet_path.parent
    sources = sheet.get("sources", {})
    files = {name: _resolve_source_path(sheet_dir, value) for name, value in sources.items()}
    archive = SourceArchive.from_files(files)

    jobs = _extract_jobs(sheet, args.reader)
    exit_code = 0
    for product_id, selection in jobs:
        build = build_product(archive, selection, product_id)
        if build.issues and not args.allow_issues:
            for issue in build.issues:
                print(f"PENDING [{issue.code}] {product_id}@{issue.position}: {issue.message}", file=sys.stderr)
        product_out = Path(args.out) if args.out else sheet_dir / "products" / f"{product_id}.conllu"
        ledger_out = Path(args.ledger) if args.ledger else sheet_dir / "ledger" / f"{product_id}.ledger.json"
        product_out.parent.mkdir(parents=True, exist_ok=True)
        ledger_out.parent.mkdir(parents=True, exist_ok=True)
        product_out.write_text(build.text, encoding="utf-8")
        write_ledger(build, ledger_out, sources_meta=archive.meta())
        verification = verify_build(build)
        verification_path = ledger_out.with_name(ledger_out.stem + ".verification.json")
        verification_path.write_text(json.dumps(verification, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            f"{product_id}: wrote {product_out} ({len(build.blocks)} sentences), "
            f"ledger {ledger_out}, readback_ok={verification['ok']}, issues={len(build.issues)}"
        )
        if not verification["ok"] or (build.issues and not args.allow_issues):
            exit_code = 1
            for check in verification["checks"]:
                if not check["ok"]:
                    print(f"  VERIFY FAIL {check['name']}: {check['detail']}", file=sys.stderr)
    return exit_code


def cmd_demo(args: argparse.Namespace) -> int:
    report = run_demo(args.out)
    for section in ("sample", "handoff", "pending", "cache"):
        print(f"[{section}] passed={report[section]['all_passed']}")
        for check in report[section]["checks"]:
            if not check["ok"]:
                print(f"  FAIL {check['name']}: {check.get('detail', '')}")
    print(f"ALL_PASSED={report['all_passed']}")
    return 0 if report["all_passed"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spotcheck", description="CoNLL-U spot-check product assembly")
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_parser = subparsers.add_parser("demo", help="run the full canonical scenario and write deliverables/")
    demo_parser.add_argument("--out", default=None, help="output root (default: <workspace>/deliverables)")
    demo_parser.set_defaults(func=cmd_demo)

    build_parser = subparsers.add_parser("build", help="assemble products from a review-sheet JSON")
    build_parser.add_argument("--sheet", required=True, help="path to review sheet JSON")
    build_parser.add_argument("--reader", default=None, help="reader id when the sheet defines multiple readers")
    build_parser.add_argument("--out", default=None, help="output CoNLL-U path (single reader only)")
    build_parser.add_argument("--ledger", default=None, help="output ledger JSON path (single reader only)")
    build_parser.add_argument("--allow-issues", action="store_true", help="exit 0 even when pending issues exist")
    build_parser.set_defaults(func=cmd_build)
    return parser


def main(argv: T.Optional[T.Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
