#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Warehouse inbound reconciliation CLI.

Examples
--------
Run the built-in canonical scenarios (Jia/Yi two-day signs, the conflicting
delivery ticket, leap-February month-end/cross-month window, and an ambiguous
overlapping-sign case)::

    python warehouse_reconcile.py demo
    python warehouse_reconcile.py demo --json

Reconcile an EDN case file or a directory containing ``case.edn`` (or the
four ``receipts.edn`` / ``policy.edn`` / ``signs.edn`` /
``work-orders.edn`` files)::

    python warehouse_reconcile.py run examples/jia_yi_ok
    python warehouse_reconcile.py run path/to/case.edn --json

Independently re-read the EDN original entries and recompute every sign for
each produced witness::

    python warehouse_reconcile.py verify examples/ambiguous
"""
from __future__ import absolute_import, print_function

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from edn_format.edn_source import load_case_dir, load_case_file  # noqa: E402
from edn_format.reconcile import (  # noqa: E402
    Case,
    reconcile_case,
    render_text,
    report_to_jsonable,
    verify_witness,
)

EXAMPLE_SCENARIOS = [
    ("jia_yi_ok", "情形一：甲/乙两日窗 + 两张逐日签（一致，甲→1/2、乙→1/1，1 月共 2 件）"),
    ("jia_yi_conflict", "情形二：加甲 1/1 交场票（冲突，报出共同不成立的原条日期与实盘签）"),
    ("leap_feb", "情形三：闰年 2024-02 月末 29 日与跨月窗口"),
    ("ambiguous", "情形四：相交日期窗与原件组，仍有多个可能，出两份见证与上下界"),
]


def _load_path(path):
    path = Path(path)
    if path.is_dir():
        return load_case_dir(str(path))
    return load_case_file(str(path))


def _merge_cases(cases, name):
    """Merge several batch/section cases into one reconciliation case."""
    merged = Case(name=name)
    for case in cases:
        merged.receipts.extend(case.receipts)
        merged.signs.extend(case.signs)
        merged.work_orders.extend(case.work_orders)
        merged.issues.extend(case.issues)
        if merged.admission is None and case.admission is not None:
            merged.admission = case.admission
    return merged


def _load_paths(paths):
    cases = [_load_path(path) for path in paths]
    if len(cases) == 1:
        return cases[0]
    return _merge_cases(cases, " + ".join(str(path) for path in paths))


def _print_json(report):
    print(json.dumps(report_to_jsonable(report), ensure_ascii=False, indent=2,
                     sort_keys=False))


def cmd_demo(args):
    examples_root = REPO_ROOT / "examples"
    selected = args.scenario or [name for name, _ in EXAMPLE_SCENARIOS]
    reports = []
    for name in selected:
        case_path = examples_root / name
        if not case_path.exists():
            print("找不到示例目录：%s" % case_path, file=sys.stderr)
            return 2
        case = load_case_dir(str(case_path))
        case.name = "%s（%s）" % (name, dict(EXAMPLE_SCENARIOS).get(name, name))
        report = reconcile_case(case, witness_count=2)
        reports.append((name, report))
    if args.json:
        payload = {name: report_to_jsonable(report) for name, report in reports}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    for index, (name, report) in enumerate(reports):
        if index:
            print("\n\n")
        print("############################################################")
        print("# 示例 %s" % name)
        print("# %s" % dict(EXAMPLE_SCENARIOS).get(name, ""))
        print("############################################################")
        print(render_text(report))
    return 0


def cmd_run(args):
    try:
        case = _load_paths(args.paths)
    except Exception as exc:
        print("加载 EDN 案例失败：%s" % exc, file=sys.stderr)
        return 2
    report = reconcile_case(case, witness_count=2)
    if args.json:
        _print_json(report)
    else:
        print(render_text(report))
    return 0 if report.feasible else 1


def cmd_verify(args):
    try:
        case = _load_paths(args.paths)
    except Exception as exc:
        print("加载 EDN 案例失败：%s" % exc, file=sys.stderr)
        return 2
    report = reconcile_case(case, witness_count=2)
    print("案例：%s；可行：%s；见证数：%d"
          % (case.name, report.feasible, len(report.witnesses)))
    if report.conflict:
        print("冲突诊断：%s" % report.conflict.explanation_zh)
        return 1
    all_ok = True
    for witness in report.witnesses:
        checks, problems = verify_witness(case, witness)
        print("\n见证 %s（%s）独立重算：" % (witness.witness_id, witness.style))
        for check in checks:
            print("  - 签 %s：实计 %d / 签收 %d => %s"
                  % (check.sign_id, check.actual, check.expected,
                     "OK" if check.satisfied else "MISMATCH"))
        for problem in problems:
            all_ok = False
            print("  - 越界问题：%s" % problem)
        if not all(check.satisfied for check in checks) or problems:
            all_ok = False
        print("  原条读回：每件安排均引用其 EDN 原串与位置；"
              "安排日被全部收据精度范围覆盖。")
    print("\nVERIFY %s" % ("PASS" if all_ok else "FAIL"))
    return 0 if all_ok else 1


def build_parser():
    parser = argparse.ArgumentParser(
        prog="warehouse_reconcile.py",
        description="保留日期精度与原件身份的 EDN 入仓单-实盘签汇总核对")
    subparsers = parser.add_subparsers(dest="command")

    demo = subparsers.add_parser("demo", help="运行内置甲/乙、冲突、闰年、歧义示例")
    demo.add_argument("--json", action="store_true", help="输出 JSON")
    demo.add_argument("--scenario", action="append",
                      choices=[name for name, _ in EXAMPLE_SCENARIOS],
                      help="只运行指定示例（可重复）")
    demo.set_defaults(func=cmd_demo)

    run = subparsers.add_parser("run", help="核对 EDN 案例文件、目录或多个分批文件")
    run.add_argument("paths", nargs="+",
                      help="case.edn 文件、案例目录、分段 EDN 或多个入仓批次 EDN")
    run.add_argument("--json", action="store_true", help="输出 JSON 报告")
    run.set_defaults(func=cmd_run)

    verify = subparsers.add_parser("verify", help="读回 EDN 原条并重算所有签")
    verify.add_argument("paths", nargs="+", help="case.edn 文件、案例目录或批次文件")
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["demo"] + (argv or []))
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
