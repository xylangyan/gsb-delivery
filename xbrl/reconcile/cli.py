"""Command line interface for the XBRL fact reconciliation engine.

Examples
--------
Run the self-contained scenario demo (curated inbox + three reopenable books +
ten-fold archive locality probe)::

    python -m xbrl.reconcile demo --workdir workdir/gsb62420

Reconcile an arbitrary inbox against an approved catalog::

    python -m xbrl.reconcile run --inbox /path/to/inbox \
        --catalog /path/to/catalog.json --out /path/to/out \
        --legacy /path/to/old_ledger.jsonl

Inspect / verify / reopen a versioned store::

    python -m xbrl.reconcile books --store workdir/demo/store
    python -m xbrl.reconcile verify --store workdir/demo/store --book annual-2025-signed
    python -m xbrl.reconcile reopen --store workdir/demo/store --book annual-2025-signed
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from xbrl.reconcile.catalog import ApprovedCatalog
from xbrl.reconcile.report import render_markdown
from xbrl.reconcile.scenario import DEFAULT_INBOX, DEFAULT_WORKDIR, run_demo
from xbrl.reconcile.store import LedgerStore
from xbrl.reconcile.xbrl_reader import read_inbox


def _cmd_demo(args: argparse.Namespace) -> int:
    evidence = run_demo(workdir=args.workdir, inbox=args.inbox, scale_base=args.scale_base)
    print(
        json.dumps(
            {
                "workdir": evidence["workdir"],
                "summary": evidence["summary"],
                "quarantined": [item["ticket_id"] for item in evidence["quarantine"]],
                "conflicts": [
                    {"cell": item["cell_key"], "sources": [source["ticket_id"] for source in item["sources"]]}
                    for item in evidence["conflicts"]
                ],
                "books": [
                    {"book_id": book["book_id"], "sealed": book["sealed_revision"], "verified": book["seal_verified"]}
                    for book in evidence["books"]
                ],
                "locality": [
                    {
                        "unrelated": run["unrelated_records"],
                        "index_total": run["index_total"],
                        "involved": run["involved_records"],
                        "scoped_rows": run["scoped_rows"],
                        "peak_mib": run["peak_memory_mib"],
                    }
                    for run in evidence["locality"]["runs"]
                ],
                "artifacts": evidence["artifacts"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    inbox = Path(args.inbox)
    catalog = ApprovedCatalog.load(args.catalog)
    ingestion = read_inbox(inbox, catalog)
    legacy_path = Path(args.legacy) if args.legacy else (inbox / "legacy" / "old_ledger.jsonl")
    if not legacy_path.exists():
        legacy_path = None
    from xbrl.reconcile.aggregate import reconcile

    result = reconcile(ingestion.records, catalog, legacy_path=legacy_path, book=args.book)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    result.to_json(out_dir / "reconciliation.json")
    (out_dir / "reconciliation.md").write_text(render_markdown(result), encoding="utf-8")
    print(
        f"records={result.total_records} eligible={result.eligible_records} "
        f"quarantined={len(result.quarantine)} cells={len(result.cells)} conflicts={len(result.conflicts)}"
    )
    print(f"wrote {out_dir / 'reconciliation.json'}")
    print(f"wrote {out_dir / 'reconciliation.md'}")
    for item in result.quarantine:
        print(
            f"QUARANTINE {item.record.source.ticket_id} {item.record.source.fact_id}: {[r['code'] for r in item.reasons]}"
        )
    for conflict in result.conflicts:
        print(f"CONFLICT {conflict.cell_key}: sources={[s['ticket_id'] for s in conflict.sources]}")
    for error in ingestion.errors:
        print(f"INGEST-ERROR {error.file}: {error.error}", file=sys.stderr)
    return 0


def _cmd_books(args: argparse.Namespace) -> int:
    store = LedgerStore(args.store)
    print(json.dumps([book.to_dict() for book in store.list_books()], ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    store = LedgerStore(args.store)
    ok = store.verify_seal(args.book, args.revision)
    print(
        json.dumps({"book": args.book, "revision": args.revision or "sealed", "seal_verified": ok}, ensure_ascii=False)
    )
    return 0 if ok else 2


def _cmd_reopen(args: argparse.Namespace) -> int:
    store = LedgerStore(args.store)
    handle = store.reopen_book(args.book, args.revision)
    print(
        json.dumps(
            {
                "book": handle.book_id,
                "reopened_from": handle.base_revision,
                "status": "working_copy_loaded",
                "events": [event["event"] for event in store.events(args.book)],
                "hint": "call LedgerStore.save_revision / sign_revision on the reopened handle to persist a new revision",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m xbrl.reconcile", description="XBRL 收件事实核对汇总引擎")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="运行内置场景端到端演示（含规模局部性探针）")
    demo.add_argument("--workdir", default=str(DEFAULT_WORKDIR), help="产物目录（默认 workdir/gsb1109-62420-demo）")
    demo.add_argument("--inbox", default=str(DEFAULT_INBOX), help="收件目录（默认 examples/reconcile/inbox）")
    demo.add_argument("--scale-base", type=int, default=2000, help="无关封存语料基准条数，探针会生成 1x 与 10x")
    demo.set_defaults(func=_cmd_demo)

    run = sub.add_parser("run", help="对任意收件目录执行核对汇总")
    run.add_argument("--inbox", required=True)
    run.add_argument("--catalog", required=True)
    run.add_argument("--out", required=True)
    run.add_argument("--legacy", default=None, help="旧账 JSONL（可选，默认探测 inbox/legacy/old_ledger.jsonl）")
    run.add_argument("--book", default=None)
    run.set_defaults(func=_cmd_run)

    books = sub.add_parser("books", help="列出台账簿")
    books.add_argument("--store", required=True)
    books.set_defaults(func=_cmd_books)

    verify = sub.add_parser("verify", help="校验封存摘要")
    verify.add_argument("--store", required=True)
    verify.add_argument("--book", required=True)
    verify.add_argument("--revision", default=None)
    verify.set_defaults(func=_cmd_verify)

    reopen = sub.add_parser("reopen", help="独立重开某一台账簿")
    reopen.add_argument("--store", required=True)
    reopen.add_argument("--book", required=True)
    reopen.add_argument("--revision", default=None)
    reopen.set_defaults(func=_cmd_reopen)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
