"""结算服务命令行客户端。

示例：

````bash
python -m settlement.cli --store ./ledger voucher --file ticket.ion
python -m settlement.cli --store ./ledger submit --file request.ion
python -m settlement.cli --store ./ledger retry --file request.ion --binary
python -m settlement.cli --store ./ledger reopen --period 2026-11
python -m settlement.cli --store ./ledger query balance --store S1 --category C1
python -m settlement.cli --store ./ledger query request --request-id R1
python -m settlement.cli --store ./ledger query version --version 3 --store S1 --category C1
python -m settlement.cli --store ./ledger snapshot
````
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from .errors import SettlementError
from .ionio import dump_one, is_binary
from .ledger import LedgerService


def _read_payload(path: str) -> bytes | str:
    data = Path(path).read_bytes()
    return data if is_binary(data) else data.decode("utf-8")


def _emit(value: Any, binary: bool) -> None:
    payload = dump_one(value, binary=binary)
    if binary:
        sys.stdout.buffer.write(payload)
    else:
        sys.stdout.write(payload.decode("utf-8"))
        sys.stdout.write("\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="settlement", description="Ion 财务结算服务客户端")
    parser.add_argument("--store", required=True, help="账本目录")
    sub = parser.add_subparsers(dest="command", required=True)

    voucher = sub.add_parser("voucher", help="接收并校验 Ion 原票")
    voucher.add_argument("--file", required=True)

    opening = sub.add_parser("opening", help="设置期初审批余量")
    opening.add_argument("--period", required=True)
    opening.add_argument("--balance", action="append", default=[],
                         help="格式 STORE:CATEGORY:AMOUNT，可重复")

    submit = sub.add_parser("submit", help="提交补单")
    submit.add_argument("--file", required=True)
    submit.add_argument("--binary", action="store_true", help="输出二进制 Ion")

    retry = sub.add_parser("retry", help="按 request_id 幂等重试同一补单")
    retry.add_argument("--file", required=True)
    retry.add_argument("--binary", action="store_true")

    close = sub.add_parser("close", help="封版期间")
    close.add_argument("--period", required=True)
    reopen = sub.add_parser("reopen", help="重开历史期间")
    reopen.add_argument("--period", required=True)

    query = sub.add_parser("query", help="查询账本")
    query_sub = query.add_subparsers(dest="query", required=True)

    q_balance = query_sub.add_parser("balance")
    q_balance.add_argument("--store", dest="query_store", required=True)
    q_balance.add_argument("--category", dest="query_category", required=True)

    q_request = query_sub.add_parser("request")
    q_request.add_argument("--request-id", required=True)
    q_request.add_argument("--binary", action="store_true")

    q_version = query_sub.add_parser("version")
    q_version.add_argument("--version", type=int, required=True)
    q_version.add_argument("--store", dest="query_store", required=True)
    q_version.add_argument("--category", dest="query_category", required=True)

    q_entries = query_sub.add_parser("entries")
    q_entries.add_argument("--store", dest="query_store")
    q_entries.add_argument("--category", dest="query_category")

    sub.add_parser("snapshot", help="生成快照并压实 WAL")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    service = LedgerService(args.store)
    try:
        if args.command == "voucher":
            voucher = service.ingest_voucher(_read_payload(args.file))
            print(f"accepted {voucher.voucher_id} fingerprint={voucher.fingerprint}")
        elif args.command == "opening":
            balances = {}
            for item in args.balance:
                store, category, amount = item.split(":", 2)
                balances[(store, category)] = Decimal(amount)
            service.set_opening_balances(args.period, balances)
            print(f"opening balances set for {args.period}")
        elif args.command in ("submit", "retry"):
            result = service.submit_backfill(_read_payload(args.file))
            _emit(result, args.binary)
            if not args.binary:
                print(f"idempotent_replay={result['idempotent_replay']}")
        elif args.command == "close":
            service.close_period(args.period)
            print(f"period {args.period} closed")
        elif args.command == "reopen":
            service.reopen_period(args.period)
            print(f"period {args.period} reopened")
        elif args.command == "snapshot":
            service.create_snapshot()
            print(f"snapshot written at version {service.version}")
        elif args.command == "query":
            _run_query(service, args)
        return 0
    except SettlementError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _run_query(service: LedgerService, args: argparse.Namespace) -> None:
    if args.query == "balance":
        print(service.get_balance(args.query_store, args.query_category))
    elif args.query == "version":
        print(service.get_balance_at_version(
            args.query_store, args.query_category, args.version
        ))
    elif args.query == "request":
        record = service.get_request(args.request_id)
        if record is None:
            print(f"unknown request {args.request_id}", file=sys.stderr)
            raise SystemExit(3)
        if record.result is None:
            print(
                f"{record.request_id} status={record.status.value} "
                f"complete={record.complete} (等待重试完成)"
            )
        else:
            _emit(record.result, args.binary)
    elif args.query == "entries":
        entries = service.get_entries(
            store=args.query_store, category=args.query_category
        )
        for entry in entries:
            print(
                f"v{entry.version} {entry.line.store}/{entry.line.category} "
                f"{entry.line.line_id} actual={entry.line.actual} "
                f"balance={entry.balance_after} request={entry.request_id}"
            )


if __name__ == "__main__":
    raise SystemExit(main())
