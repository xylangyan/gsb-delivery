"""Command-line entry point for the local reconciliation service.

Examples
--------
    python -m reconcile demo
    python -m reconcile run --case data/cases/small_shift.json \
        --evidence data/evidence/t1_t2.json --gap R2:R3
    python -m reconcile book add book.json --kind attribution \
        --receipt R2 --point jia/p501 --tid E1
    python -m reconcile archive-run --archive data/long_archive \
        --key GSB1109-PERSONAL-62277 --shift alpha-four-receipts \
        --bson-receipts --gap R2:R3
    python -m reconcile statement --case data/cases/single_device.json --out reports/
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from .archive import LongArchive, load_case_file, load_evidence_file
from .book import EvidenceBook
from .demo import DemoRunner
from .engine import solve
from .model import Ticket
from .report import render_result, render_statement_with_tickets, write_json, write_text
from .scenario import ARCHIVE_DIR, REPORTS_DIR


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _parse_gap(value: str) -> tuple[str, str]:
    if ":" not in value:
        raise argparse.ArgumentTypeError(f"gap must be FROM:TO (receipt ids), got {value!r}")
    frm, to = value.split(":", 1)
    if not frm or not to:
        raise argparse.ArgumentTypeError(f"gap must be FROM:TO, got {value!r}")
    return frm.strip(), to.strip()


def _evidence_from_args(args: argparse.Namespace) -> list[dict]:
    tickets: list[dict] = []
    if getattr(args, "book", None):
        tickets.extend(t.to_plain() for t in EvidenceBook.load(args.book).tickets)
    if getattr(args, "evidence", None):
        tickets.extend(load_evidence_file(args.evidence))
    return tickets


def _cmd_demo(args: argparse.Namespace) -> int:
    runner = DemoRunner(root=Path(args.root) if args.root else None,
                       out_dir=Path(args.out) if args.out else None)
    outcome = runner.run()
    summary = outcome["checks"]
    print(f"[demo] 检查 {summary['passed']}/{summary['total_checks']} 通过")
    for check in summary["checks"]:
        if not check["passed"]:
            print(f"  FAIL {check['name']}: {check['detail']}")
    print(f"[demo] 文本报告: {outcome['report_path']}")
    print(f"[demo] 结构化结果: {outcome['json_path']}")
    print(f"[demo] 对账单目录: {outcome['statements_dir']}")
    if args.print_report:
        print("\n" + outcome["report_text"])
    return 0 if not summary["failed"] else 1


def _cmd_run(args: argparse.Namespace) -> int:
    case = load_case_file(args.case)
    tickets = _evidence_from_args(args)
    result = solve(case, tickets, max_worlds=args.max_worlds)
    gap_pairs = [_parse_gap(item) for item in args.gap]
    text = render_result(result, gap_pairs=gap_pairs)
    if args.text_out:
        write_text(args.text_out, text)
        print(f"[run] 报告已写入 {args.text_out}")
    if args.json_out:
        write_json(args.json_out, result.to_plain())
        print(f"[run] JSON 已写入 {args.json_out}")
    if not args.text_out and not args.json_out:
        print(text)
    elif args.show:
        print(text)
    # "整批无解" is a valid reconciliation result rendered in the report, not
    # an execution failure, so the entry point exits successfully.
    return 0


def _cmd_book_init(args: argparse.Namespace) -> int:
    book = EvidenceBook()
    path = book.save(args.path)
    print(f"[book] 已初始化空证据簿 {path}")
    return 0


def _cmd_book_add(args: argparse.Namespace) -> int:
    book = EvidenceBook.load(args.path) if Path(args.path).exists() else EvidenceBook(path=Path(args.path))
    payload: dict = {"kind": args.kind, "tid": args.tid}
    if args.kind == "attribution":
        payload.update(receipt=args.receipt, point=args.point)
    else:
        payload.update(frm=args.frm, to=args.to, delta_us=args.delta)
    ticket = book.add(payload)
    path = book.save()
    print(f"[book] 已加入 {ticket.tid} ({ticket.kind})，当前 {len(book)} 张: {path}")
    return 0


def _cmd_book_withdraw(args: argparse.Namespace) -> int:
    book = EvidenceBook.load(args.path)
    ticket = book.withdraw(args.tid)
    path = book.save()
    print(f"[book] 已撤回 {ticket.tid}，当前 {len(book)} 张: {path}")
    return 0


def _cmd_book_list(args: argparse.Namespace) -> int:
    book = EvidenceBook.load(args.path)
    if not book.tickets:
        print(f"[book] {args.path} 为空（未定状态）")
    for ticket in book.tickets:
        print(f"  {ticket.tid}\t{ticket.kind}\t{ticket.to_plain()}")
    return 0


def _cmd_statement(args: argparse.Namespace) -> int:
    case = load_case_file(args.case)
    tickets = [Ticket.from_plain(item, index=i) for i, item in enumerate(_evidence_from_args(args))]
    result = solve(case, tickets, max_worlds=args.max_worlds)
    if not result.worlds:
        print("[statement] 当前证据下整批无解，无法出具涵盖去向的对账单；"
              "请先按 run 报告处理冲突证据。")
        return 2
    out_dir = Path(args.out) if args.out else REPORTS_DIR / "statements"
    out_dir.mkdir(parents=True, exist_ok=True)
    targets = result.worlds
    if args.world is not None:
        targets = [result.world_by_index(args.world - 1)]
    for world in targets:
        stem = f"{case.shift_id}-{world.wid}"
        txt = render_statement_with_tickets(case, world, tickets)
        txt_path = write_text(out_dir / f"{stem}-对账单.txt", txt)
        json_path = write_json(out_dir / f"{stem}-对账单.json", world.to_plain(case))
        print(f"[statement] {world.wid} 对账单: {txt_path}")
        print(f"[statement] {world.wid} 结构化: {json_path}")
    return 0


def _cmd_archive_list(args: argparse.Namespace) -> int:
    archive = LongArchive.load(args.archive)
    for item in archive.describe():
        print(f"{item['business_key']}/{item['shift_id']}  "
              f"receipt_ranges={item['receipt_ranges']} point_ranges={item['point_ranges']} "
              f"bson_ranges={item['bson_ranges']} devices={item['devices']}")
    return 0


def _cmd_archive_run(args: argparse.Namespace) -> int:
    archive = LongArchive.load(args.archive)
    case = archive.load_bundle(args.key, args.shift, from_bson_receipts=args.bson_receipts)
    tickets = _evidence_from_args(args)
    result = solve(case, tickets, max_worlds=args.max_worlds)
    gap_pairs = [_parse_gap(item) for item in args.gap]
    text = render_result(result, gap_pairs=gap_pairs)
    if args.text_out:
        write_text(args.text_out, text)
        print(f"[archive-run] 报告已写入 {args.text_out}")
    if args.json_out:
        write_json(args.json_out, result.to_plain())
        print(f"[archive-run] JSON 已写入 {args.json_out}")
    if not args.text_out and not args.json_out:
        print(text)
    elif args.show:
        print(text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reconcile",
        description="旧 BSON 收件与设备微秒测点的本机对账入口（同业务键、校时统一、顺序约束、补证重核）")
    parser.add_argument("--utf8", action="store_true", help="ignored; UTF-8 is configured by default")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="按题面证据顺序跑完整脚本化核验并写出报告")
    p_demo.add_argument("--root", help="工作区根目录（默认包上级）")
    p_demo.add_argument("--out", help="报告输出目录（默认 reports/）")
    p_demo.add_argument("--print-report", action="store_true", help="在 stdout 打印完整报告")
    p_demo.set_defaults(func=_cmd_demo)

    p_run = sub.add_parser("run", help="对单个普通 JSON 案件文件对账")
    p_run.add_argument("--case", required=True, help="CaseBundle 纯映射 JSON")
    p_run.add_argument("--evidence", help="证据 JSON（列表或 {'tickets': [...]}）")
    p_run.add_argument("--book", help="证据簿 JSON（可 add/withdraw）")
    p_run.add_argument("--gap", action="append", default=[],
                       help="指定收件有向间距，格式 起点收件:终点收件，可重复")
    p_run.add_argument("--json-out", help="结构化结果输出路径")
    p_run.add_argument("--text-out", help="文本报告输出路径")
    p_run.add_argument("--show", action="store_true", help="写文件同时打印报告")
    p_run.add_argument("--max-worlds", type=int, default=None)
    p_run.add_argument("--allow-no-solution", action="store_true",
                       help="无解时仍返回 0（默认无解返回 0 也可，此开关保留语义）")
    p_run.set_defaults(func=_cmd_run)

    p_book = sub.add_parser("book", help="管理证据簿（补证/撤回的持久化覆盖层）")
    book_sub = p_book.add_subparsers(dest="book_command", required=True)
    p_init = book_sub.add_parser("init", help="新建空证据簿")
    p_init.add_argument("path")
    p_init.set_defaults(func=_cmd_book_init)

    p_add = book_sub.add_parser("add", help="加入一张补证票")
    p_add.add_argument("path")
    p_add.add_argument("--kind", required=True, choices=["attribution", "receipt_interval", "point_interval"])
    p_add.add_argument("--tid", default=None)
    p_add.add_argument("--receipt", help="attribution: 收件号")
    p_add.add_argument("--point", help="attribution/point_interval: 测点引用 device/pid")
    p_add.add_argument("--frm", help="interval: 起点引用（收件号或 device/pid）")
    p_add.add_argument("--to", help="interval: 终点引用")
    p_add.add_argument("--delta", type=int, help="interval: 有向微秒数 t(to)-t(frm)")
    p_add.set_defaults(func=_cmd_book_add)

    p_withdraw = book_sub.add_parser("withdraw", help="按 tid 撤回补证")
    p_withdraw.add_argument("path")
    p_withdraw.add_argument("tid")
    p_withdraw.set_defaults(func=_cmd_book_withdraw)

    p_list = book_sub.add_parser("list", help="列出证据簿")
    p_list.add_argument("path")
    p_list.set_defaults(func=_cmd_book_list)

    p_stmt = sub.add_parser("statement", help="为可行去向出具完整对账单")
    p_stmt.add_argument("--case", required=True)
    p_stmt.add_argument("--evidence")
    p_stmt.add_argument("--book")
    p_stmt.add_argument("--world", type=int, default=None, help="只出第 N 份解释（1 起）")
    p_stmt.add_argument("--out", help="输出目录（默认 reports/statements/）")
    p_stmt.add_argument("--max-worlds", type=int, default=None)
    p_stmt.set_defaults(func=_cmd_statement)

    p_list_arch = sub.add_parser("archive-list", help="列出长档中按范围登记的业务键/班次")
    p_list_arch.add_argument("--archive", default=str(ARCHIVE_DIR))
    p_list_arch.set_defaults(func=_cmd_archive_list)

    p_arch_run = sub.add_parser("archive-run", help="从范围登记长档加载一个业务键/班次并对账")
    p_arch_run.add_argument("--archive", default=str(ARCHIVE_DIR))
    p_arch_run.add_argument("--key", required=True, dest="key")
    p_arch_run.add_argument("--shift", required=True)
    p_arch_run.add_argument("--bson-receipts", action="store_true",
                            help="收件时刻从拼接 BSON 流的 0x09 列读取")
    p_arch_run.add_argument("--evidence")
    p_arch_run.add_argument("--book")
    p_arch_run.add_argument("--gap", action="append", default=[])
    p_arch_run.add_argument("--json-out")
    p_arch_run.add_argument("--text-out")
    p_arch_run.add_argument("--show", action="store_true")
    p_arch_run.add_argument("--max-worlds", type=int, default=None)
    p_arch_run.set_defaults(func=_cmd_archive_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (KeyError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
