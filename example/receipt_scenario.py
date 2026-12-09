#!/usr/bin/env python3
# -----------------------------------------------------------------------------
# receipt_scenario.py
#
# 称重机收件器 (ply.receipt) —— 题目叙述样例的可运行演示与自检。
#
# 记录形态:  编号 : « " 物料 " » \n
#
# 运行:
#     python example/receipt_scenario.py            # 人类可读报告 + 自检
#     python example/receipt_scenario.py --json     # 输出完整 JSON 报告
#
# 退出码为 0 表示叙述中的全部关键不变量都成立。
# -----------------------------------------------------------------------------

import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(os.path.dirname(_HERE), "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from ply.receipt import (  # noqa: E402
    ILLEGAL_LABEL,
    SEALED_UNCLOSED,
    WITHDRAWN,
    Span,
    story_scenario,
)


def build_checks(receiver):
    records = receiver.accepted()
    errors = receiver.errors()
    checks = []

    def check(name, condition, detail=""):
        checks.append((name, bool(condition), detail))

    by_branch = {(r.recorder, r.branch): r for r in records}
    jia = next((r for r in records if r.roll_id == "甲试收"), None)
    yi = next((r for r in records if r.roll_id == "乙试收"), None)
    late = next((r for r in records if r.roll_id == "未齐分卷"), None)
    other = next((r for r in records if r.roll_id == "他号来件"), None)

    check("甲卷完整物料为 米箱", jia is not None and jia.material == "米箱",
          getattr(jia, "material", None))
    check("乙卷完整物料为 米袋（共享前缀不串卷）",
          yi is not None and yi.material == "米袋", getattr(yi, "material", None))
    check("甲/乙两卷记录编号均为 甲",
          jia is not None and yi is not None and jia.record_id == yi.record_id == "甲")
    check("米箱标记字符区间 [4,6) / UTF-8 字节区间 [7,13)",
          jia is not None and jia.material_span == Span(4, 6, 7, 13),
          str(getattr(jia, "material_span", None)))
    check("米袋标记同样落在 [4,6) / [7,13)",
          yi is not None and yi.material_span == Span(4, 6, 7, 13))

    sealed_error = next((e for e in errors if e.roll_id == "真封卷"), None)
    check("真封卷停于未闭合内引号 -> sealed_unclosed",
          sealed_error is not None and sealed_error.code == SEALED_UNCLOSED
          and sealed_error.open_layer == "inner"
          and sealed_error.span == Span(3, 5, 6, 10),
          str(getattr(sealed_error, "span", None)))

    check("晚到同卷正文补全 未齐分卷 -> 米箱",
          late is not None and late.material == "米箱")
    check("另一编号来件 丙/豆油 来源独立",
          other is not None and other.record_id == "丙" and other.material == "豆油")

    old_line_errors = [e for e in errors if e.roll_id == "旧行"]
    check("外引号先于内引号闭合的旧行 -> illegal_label",
          len(old_line_errors) == 1 and old_line_errors[0].code == ILLEGAL_LABEL
          and old_line_errors[0].span == Span(5, 6, 10, 12),
          str(old_line_errors[0].span if old_line_errors else None))

    routed = next((e for e in errors if e.recorder == "记录人乙"), None)
    check("换记录人后的错误回条只送给新记录人",
          routed is not None and routed.branch == "支三"
          and len(receiver.errors("记录人乙")) == 1
          and len(receiver.errors("记录人甲")) == 2)

    reopened = receiver.reopen("记录人乙", "支三")
    check("撤回支仍可重开已有回条",
          reopened.status == WITHDRAWN and len(reopened.errors) == 1)

    check("全部正式记录数为 4", len(records) == 4, str(len(records)))
    check("全部实际报错数为 3", len(errors) == 3, str(len(errors)))
    check("所有活动分支驻留增量归零", receiver.resident_bytes() == 0,
          str(receiver.resident_bytes()))
    return checks


def print_human(receiver, checks):
    print("=" * 72)
    print("称重机收件器 · 叙述样例")
    print("记录形态: 编号:«\"物料\"»\\n  (« » 为外层引号, \" 为内层引号)")
    print("=" * 72)
    for rec in receiver.accepted():
        span = rec.span
        print(f"[认收] 记录人={rec.recorder} 分支={rec.branch} 卷={rec.roll_id}")
        print(f"       编号={rec.record_id!r} 物料={rec.material!r}")
        print(f"       原串={rec.raw!r}")
        print(f"       字符区间=[{span.char_start},{span.char_end}) "
              f"UTF-8字节区间=[{span.byte_start},{span.byte_end})")
        mspan = rec.material_span
        if mspan:
            print(f"       物料标记 字符=[{mspan.char_start},{mspan.char_end}) "
                  f"字节=[{mspan.byte_start},{mspan.byte_end})")
    for err in receiver.errors():
        print(f"[回条] {err.code} 记录人={err.recorder} 分支={err.branch} "
              f"卷={err.roll_id} layer={err.open_layer}")
        print(f"       {err.message}")
        if err.span:
            print(f"       标记 字符=[{err.span.char_start},{err.span.char_end}) "
                  f"字节=[{err.span.byte_start},{err.span.byte_end})")
    print("-" * 72)
    failed = 0
    for name, ok, detail in checks:
        mark = "PASS" if ok else "FAIL"
        if not ok:
            failed += 1
        print(f"[{mark}] {name}" + (f"  -> {detail}" if detail and not ok else ""))
    print("-" * 72)
    print(f"共 {len(checks)} 项自检，失败 {failed} 项；"
          f"驻留字节 {receiver.resident_bytes()}")
    return failed


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    as_json = "--json" in argv
    receiver = story_scenario()
    checks = build_checks(receiver)
    if as_json:
        report = receiver.report()
        report["checks"] = [
            {"name": name, "ok": ok, "detail": detail}
            for name, ok, detail in checks
        ]
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if all(ok for _, ok, _ in checks) else 1
    failed = print_human(receiver, checks)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
