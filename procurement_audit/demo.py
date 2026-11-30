"""采购筛选串迁移审计的可运行演示。

运行：python -m procurement_audit.demo
"""

from __future__ import annotations

from .ambiguity import interpretations_of
from .audit import Verdict, audit_condition
from .domain import Domain

AMBIGUOUS_TEXT = "A or B and C"
LONG_TEXT = "A and B and C or A and B and D or A and B and E"


def _banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def _print_report(report) -> None:
    print(f"原串        : {report.text}")
    print(f"新词法形式  : {report.canonical_form}")
    print(f"语法是否含混: {'是' if report.syntactically_ambiguous else '否'}")
    print(f"审计结论    : {report.verdict.value}（{'可迁移' if report.migratable else '不可直接迁移'}）")
    print("全部解释（按布尔语义归并）:")
    for item in report.interpretations:
        print(
            f"  - {item.paren_form:<28} 原始括号树 {item.raw_tree_count:>4} 棵"
            f" | 域内命中取值 {len(item.domain_hit_rows)} 组"
            f" | 命中订单 {sorted(item.order_hits)}"
        )
    if report.ambiguous_spans:
        print("原文中可两读的词范围:")
        for span in report.ambiguous_spans:
            print(f"  - [{span.start}:{span.end}] {span.text!r}")
            for option in span.paren_options:
                print(f"      读法: {option}")
    if report.witness is not None:
        witness = report.witness
        print(f"区分反例    : 订单 {witness.order_id}（来源 {witness.source}）")
        print(f"  订单取值  : {witness.order_values}")
        print(
            f"  出问题的原条件范围 [{witness.distinguishing_span.start}:"
            f"{witness.distinguishing_span.end}] {witness.distinguishing_span.text!r}"
        )
        for form, value in witness.span_results.items():
            print(f"      {form} -> {value}")
    if report.pending_order_ids:
        print(f"待核订单    : {sorted(report.pending_order_ids)}（条件取值缺失）")
    for note in report.notes:
        print(f"说明        : {note}")


def main() -> None:
    variables = ("A", "B", "C")

    _banner("场景 0：旧词法对含混串的全部解释（Lark Earley 枚举）")
    interps = interpretations_of(AMBIGUOUS_TEXT)
    print(f"原串: {AMBIGUOUS_TEXT}")
    for interp in interps:
        print(f"  解释: {interp.paren_form}（{interp.raw_tree_count} 棵原始树）")

    _banner("场景 1：A、B、C 的允许业务域（不受限），A 真 C 假时两种括法取数不同")
    full_domain = Domain.unrestricted(variables)
    orders_full = [
        {"id": "PO-1001", "A": True, "B": False, "C": False},
        {"id": "PO-1002", "A": False, "B": True, "C": True},
        {"id": "PO-1003", "A": False, "B": False, "C": True},
        {"id": "PO-1004", "A": True, "B": True, "C": True},
    ]
    _print_report(audit_condition(AMBIGUOUS_TEXT, full_domain, orders_full))

    _banner("场景 2：限制到 C 恒真——批准域内可认等价，但另一种原语法仍然存在")
    c_true_domain = full_domain.restricted(C=True)
    orders_c_true = [order for order in orders_full if order["C"] is True]
    _print_report(audit_condition(AMBIGUOUS_TEXT, c_true_domain, orders_c_true))

    _banner("场景 3：含多个相同公共条件的长合成串——按语义归并，不逐树出记录")
    long_vars = ("A", "B", "C", "D", "E")
    raw_count = sum(item.raw_tree_count for item in interpretations_of(LONG_TEXT))
    print(f"原串: {LONG_TEXT}")
    print(f"Earley 原始括号树合计: {raw_count} 棵；归并后语义解释: "
          f"{len(interpretations_of(LONG_TEXT))} 种")
    long_orders = [
        {"id": "PO-2001", "A": True, "B": True, "C": True, "D": False, "E": False},
        {"id": "PO-2002", "A": True, "B": True, "C": False, "D": True, "E": False},
        {"id": "PO-2003", "A": True, "B": True, "C": False, "D": False, "E": True},
        {"id": "PO-2004", "A": False, "B": True, "C": True, "D": True, "E": True},
        {"id": "PO-2005", "A": True, "B": False, "C": True, "D": True, "E": True},
    ]
    _print_report(audit_condition(LONG_TEXT, Domain.unrestricted(long_vars), long_orders))

    _banner("场景 4：域约束/订单数据不足——保留待核，不擅自判定")
    orders_pending = [
        {"id": "PO-3001", "A": True, "B": False},  # 缺 C
        {"id": "PO-3002", "A": False, "B": True, "C": True},
    ]
    _print_report(audit_condition(AMBIGUOUS_TEXT, full_domain, orders_pending))

    _banner("汇总：三种判定")
    print(f"  {Verdict.EQUIVALENT.value:<15} 所有解释在批准域内选同一批单 -> 可迁移")
    print(f"  {Verdict.DIVERGENT.value:<15} 解释间命中不同 -> 给区分条件范围与订单")
    print(f"  {Verdict.PENDING_REVIEW.value:<15} 域约束不足 -> 片段保留待核")


if __name__ == "__main__":
    main()
