# -*- coding: utf-8 -*-
"""Command line entry point for the edition-relation audit.

Examples
--------
python -m edition_audit roster --ledger sample
python -m edition_audit pair 9780826497529 9780201616224 --ledger sample
python -m edition_audit pair 0826497527 9780201616224 --ledger sample --state original
python -m edition_audit recheck --order K-RED-B-ADD-C-001 --ledger sample
python -m edition_audit task --batch BATCH-AUTH-20261204-01 --ledger formal
python -m edition_audit editions 9780826497529
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .approve import assess_pair, assess_pair_checkpoints
from .ledger import Ledger
from .roster import render_roster_markdown, render_roster_text
from .selftest import run_self_checks
from .task import run_order_task


def _json_dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def _label(ledger: Ledger, isbn13: Optional[str]) -> str:
    if not isbn13:
        return "未验证"
    info = ledger.books.get(isbn13) or {}
    label = info.get("label")
    return f"{label}({isbn13})" if label else isbn13


def _print_pair_human(ledger: Ledger, assessment, history=None) -> None:
    a, b = assessment.a, assessment.b
    print("=" * 78)
    print("按一对书查询版次关系与凭据")
    print("=" * 78)
    print(f"  输入口径: {assessment.raw_a}  ~  {assessment.raw_b}")
    print(f"  isbnlib 验证后: {_label(ledger, a)}  ~  {_label(ledger, b)}")
    if not assessment.valid:
        print("  结果: 存在 isbnlib 无法验证的 ISBN，不能立书核对。")
        return
    if assessment.same_book:
        print("  结论: 两个书号经 isbnlib 归一为同一册（ISBN-10/13 等价写法），"
              "不是一对需要核准的异书版次关系。")
        return
    state_name = assessment.state
    print(f"  核对状态口径: {state_name}")
    verdict = "已核准（≥2 家独立目录各有源内路径）" if assessment.approved else (
        f"未核准（仅 {assessment.source_count} 家目录有源内路径，阈值 {assessment.threshold}）"
    )
    print(f"  核准结论: {verdict}  [status={assessment.status}]")
    print("-" * 78)
    if not assessment.source_paths:
        print("  各目录自有回执链中均未找到这一对书的路径。")
    for sid, path in assessment.source_paths.items():
        print(f"  ● 来源 {ledger.source_name(sid)} [{sid}] —— 源内路径（{path.hops} 跳）:")
        chain = " → ".join(
            f"{_label(ledger, node)}" for node in path.nodes
        )
        print(f"      链: {chain}")
        for step in path.steps:
            ev_desc = "; ".join(
                f"{ev.receipt_id}(原发生号 {ev.occurrence_no or '-'}, "
                f"出口 {ev.export_id or '-'})"
                for ev in step.evidence
            )
            print(
                f"      边 {_label(ledger, step.from_isbn13)} ↔ "
                f"{_label(ledger, step.to_isbn13)}: {ev_desc}"
            )
    print("-" * 78)
    if assessment.display_connected and assessment.display_path:
        dp = assessment.display_path
        print("  显示归并视图（全部目录回执并集，等同 isbnlib editions merge 的合显）:")
        print("      连通: 是；路径: " + " → ".join(_label(ledger, n) for n in dp.nodes))
        for step in dp.steps:
            sources = sorted({ev.source_id for ev in step.evidence})
            print(
                f"      边 {_label(ledger, step.from_isbn13)} ↔ "
                f"{_label(ledger, step.to_isbn13)} 由来源 {sources} 的回执见证"
            )
        print("  注意: 归并显示连通不等于核准；核准只认至少两家独立目录各自的源内链。")
    else:
        print("  显示归并视图: 不连通。")
    all_evidence = sorted(
        {rid for p in assessment.source_paths.values() for rid in p.receipt_ids}
    )
    print(f"  可查原凭据回执号: {', '.join(all_evidence) if all_evidence else '（无）'}")
    if history:
        print("-" * 78)
        print("  各改单检查点状态（旧签仍可查原链与撤回依据）:")
        print("  " + f"{'检查点':<26}{'状态':<16}{'核准':<6}{'来源数':<6}{'见证来源':<20}{'变化'}")
        for entry in history:
            print(
                f"  {entry['checkpoint']:<26}{entry['status']:<16}"
                f"{str(entry['approved']):<6}{entry['source_count']:<6}"
                f"{','.join(entry['witness_sources']) or '-':<20}{entry['change_from_previous']}"
            )
    print("=" * 78)


def _print_task_human(ledger: Ledger, report) -> None:
    print("=" * 78)
    print(f"查询任务前后对比  改单 {report.order_id} [{report.order_kind}]")
    print(report.order_title)
    print("=" * 78)
    scope = report.scope
    print(f"  原子合并替换: {report.atomic}；逐笔中间签发状态更新数: {len(report.persisted_status_updates)}")
    print(f"  牵涉回执(明确替代): {', '.join(scope['superseded_receipt_ids'])}")
    print(f"  牵涉新回执: {', '.join(scope['replacement_receipt_ids']) or '（无）'}")
    print(f"  实际涉及来源: {', '.join(report.recomputed_sources)}")
    print(f"  增量重算来源图: {', '.join(report.recomputed_sources) or '（无）'}；"
          f"复用未变来源图: {', '.join(report.reused_sources) or '（无）'}")
    print(f"  复核书对: {', '.join(report.rechecked_pair_ids)}；"
          f"跳过(范围外): {', '.join(report.skipped_pair_ids) or '（无）'}")
    print("-" * 78)
    for diff in report.pair_diffs:
        b, a = diff.before, diff.after
        print(f"  ● {diff.pair.pair_id} {diff.pair.label or ''} "
              f"{diff.pair.old_isbn} ~ {diff.pair.new_isbn}")
        print(f"      范围: {'牵涉' if diff.in_scope else '范围外复用'}（{diff.scope_reason}）")
        if not diff.recomputed:
            print("      结果: 未重算，沿用基线评估（不遍历无关来源）")
            continue
        print(
            f"      前: status={b.status} approved={b.approved} "
            f"sources={b.witness_sources} receipts={sorted({r for p in b.source_paths.values() for r in p.receipt_ids})}"
        )
        print(
            f"      后: status={a.status} approved={a.approved} "
            f"sources={a.witness_sources} receipts={sorted({r for p in a.source_paths.values() for r in p.receipt_ids})}"
        )
        print(f"      变化: {diff.change_kind}  changed={diff.changed}")
    if report.probes:
        print("-" * 78)
        print("  单回执移除冗余探针（只读 what-if，不落签发状态）:")
        for probe in report.probes:
            print(
                f"      撤 {probe.superseded_receipt_id} / 对 {probe.pair_id}: "
                f"单撤后仍有路={probe.route_remains}；剩余来源={probe.remaining_sources}；"
                f"剩余凭据={probe.remaining_path_receipts}"
            )
    print("=" * 78)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="edition_audit",
        description="馆藏换库号版次关系回执核验：本地清册 + 按一对书查询 + 改单/批量任务复核",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_roster = sub.add_parser("roster", help="输出本地清册（来源归属/回执/缺空/改单/关注对）")
    p_roster.add_argument("--ledger", default="sample", help="sample|formal|路径（默认 sample）")
    p_roster.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    p_roster.add_argument("--out", help="把渲染结果写入文件")

    p_pair = sub.add_parser("pair", help="按一对书查询关系与凭据")
    p_pair.add_argument("isbn_a")
    p_pair.add_argument("isbn_b")
    p_pair.add_argument("--ledger", default="sample")
    p_pair.add_argument("--state", default="current",
                         help="current|original|某改单号（检查点）")
    p_pair.add_argument("--history", action="store_true", help="输出各改单检查点历史")
    p_pair.add_argument("--format", choices=["text", "json"], default="text")

    p_recheck = sub.add_parser("recheck", help="按改单号只复核牵涉书对的旧链/新链")
    p_recheck.add_argument("--order", required=True)
    p_recheck.add_argument("--ledger", default="sample")
    p_recheck.add_argument("--pairs", nargs="*", help="限定 pair_id（默认清册全部关注对）")
    p_recheck.add_argument("--no-probes", action="store_true")
    p_recheck.add_argument("--format", choices=["text", "json"], default="text")

    p_task = sub.add_parser("task", help="关注书对清单 × 批量更正的前后原子对比")
    p_task.add_argument("--batch", default="BATCH-AUTH-20261204-01")
    p_task.add_argument("--ledger", default="formal")
    p_task.add_argument("--pairs", nargs="*")
    p_task.add_argument("--no-probes", action="store_true")
    p_task.add_argument("--format", choices=["text", "json"], default="text")

    p_editions = sub.add_parser("editions", help="普通 isbnlib editions 入口（保持原集合）")
    p_editions.add_argument("isbn")
    p_editions.add_argument("--service", default="merge",
                             choices=["merge", "any", "openl", "thingl", "wiki"])

    p_selftest = sub.add_parser("selftest", help="运行小样/正式目录全流程断言")
    p_selftest.add_argument("--format", choices=["text", "json"], default="text")

    return parser


def _cmd_roster(args) -> int:
    if args.ledger == "all":
        ledgers = [Ledger.load("sample"), Ledger.load("formal")]
    else:
        ledgers = [Ledger.load(args.ledger)]
    if args.format == "json":
        payload = [
            {
                "ledger_id": ledger.ledger_id,
                "title": ledger.title,
                "threshold": ledger.threshold,
                "sources": list(ledger.sources.values()),
                "attributions": list(ledger.attributions.values()),
                "base_receipts": [r.to_dict() for r in ledger.base_receipts],
                "expected_slots": [s.__dict__ for s in ledger.expected_slots],
                "orders": [o.to_dict() for o in ledger.orders_sorted()],
                "watchlist": [w.__dict__ for w in ledger.watchlist],
            }
            for ledger in ledgers
        ]
        text = _json_dump(payload if len(payload) > 1 else payload[0])
    elif args.format == "markdown":
        text = "\n\n---\n\n".join(render_roster_markdown(ledger) for ledger in ledgers)
    else:
        text = "\n\n".join(render_roster_text(ledger) for ledger in ledgers)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
        print(f"清册已写入 {args.out}（{len(text)} 字符）")
    else:
        print(text)
    return 0


def _cmd_pair(args) -> int:
    ledger = Ledger.load(args.ledger)
    assessment = assess_pair(ledger, args.isbn_a, args.isbn_b, state=args.state)
    history = assess_pair_checkpoints(ledger, args.isbn_a, args.isbn_b) if args.history else None
    if args.format == "json":
        payload = assessment.to_dict(ledger)
        if history:
            payload["checkpoint_history"] = history
        print(_json_dump(payload))
        return 0
    _print_pair_human(ledger, assessment, history)
    return 0


def _cmd_recheck(args) -> int:
    ledger = Ledger.load(args.ledger)
    report = run_order_task(
        ledger, order_id=args.order, pair_ids=args.pairs, run_probes=not args.no_probes
    )
    if args.format == "json":
        print(_json_dump(report.to_dict(ledger)))
    else:
        _print_task_human(ledger, report)
    return 0


def _cmd_task(args) -> int:
    ledger = Ledger.load(args.ledger)
    report = run_order_task(
        ledger, order_id=args.batch, pair_ids=args.pairs, run_probes=not args.no_probes
    )
    if args.format == "json":
        print(_json_dump(report.to_dict(ledger)))
    else:
        _print_task_human(ledger, report)
    return 0


def _cmd_editions(args) -> int:
    # The ordinary isbnlib entry point is intentionally untouched: it keeps
    # returning its original merged/provider set (network dependent).
    try:
        import isbnlib

        result = isbnlib.editions(args.isbn, service=args.service)
    except Exception as exc:  # environment/network/plugin limitations
        print(
            _json_dump(
                {
                    "isbn": args.isbn,
                    "service": args.service,
                    "error": (
                        "ordinary isbnlib.editions is unavailable in this "
                        f"environment: {type(exc).__name__}: {exc}"
                    ),
                    "hint": "the local receipt audit uses `pair`/`task` and "
                    "only relies on isbnlib._core ISBN validation",
                }
            ),
            file=sys.stderr,
        )
        return 3
    print(_json_dump({"isbn": args.isbn, "service": args.service, "editions": result}))
    return 0


def _cmd_selftest(args) -> int:
    results = run_self_checks()
    failed = [r for r in results if not r.ok]
    if args.format == "json":
        print(_json_dump({"checks": [r.to_dict() for r in results], "passed": not failed}))
    else:
        for check in results:
            mark = "PASS" if check.ok else "FAIL"
            print(f"[{mark}] {check.name}: {check.detail}")
        print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "roster": _cmd_roster,
        "pair": _cmd_pair,
        "recheck": _cmd_recheck,
        "task": _cmd_task,
        "editions": _cmd_editions,
        "selftest": _cmd_selftest,
    }
    try:
        return handlers[args.command](args)
    except (FileNotFoundError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
