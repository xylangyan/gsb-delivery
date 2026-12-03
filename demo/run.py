"""档案组对账报告：python -m demo.run。"""

from __future__ import annotations

from reconcile import PositionState
from reconcile import ReconciliationLedger
from demo.ledger import build_archive_ledger
from demo.ledger import build_option_table_ledger
from demo.ledger import build_small_ledger
from demo.ledger import build_swap_ledger


def _fmt_value(value, state) -> str:
    if state is PositionState.MISSING:
        return "<键缺失>"
    if state is PositionState.NONE_VALUE:
        return "None"
    return repr(value)


def print_directed(
    title: str, ledger: ReconciliationLedger, old: str, new: str
) -> None:
    print(f"\n=== {title}：有向变化（{old} -> {new}）===")
    transitions = ledger.directed_transitions(old, new)
    if not transitions:
        print("  无状态变化批单")
    for (old_state, new_state), info in sorted(transitions.items()):
        print(
            f"  {old_state} -> {new_state}: {info['count']} 件，"
            f"首个原批单号 {info['first_batch_no']}，全部 {info['batch_nos']}"
        )


def print_explain(ledger: ReconciliationLedger, batch_no: str) -> None:
    report = ledger.explain_batch(batch_no)
    print(f"\n--- 批单 {batch_no} 对账明细（argv={report['argv']}）---")
    for version, info in report["versions"].items():
        print(
            f"  [{version}] 清单 {info['manifest_id']}"
            f"（已撤回={info['manifest_withdrawn']}）"
        )
        if not info["accepted"]:
            print(f"    待处理：{info['error']}")
            continue
        print(f"    原始字典：{info['raw_dict']}")
        for read in info["reads"]:
            print(
                f"    取值位置 {read['position']} [{read['state']}] -> "
                f"{_fmt_value(read['value'], PositionState(read['state']))}"
                + (f"（类型 {read['value_type']}）" if read["value_type"] else "")
            )
        print(f"    收件键：{tuple(info['intake_key'])}")


def run_small() -> None:
    ledger = build_small_ledger()
    print_directed("小单", ledger, "old", "new")
    print_explain(ledger, "B001")
    print_explain(ledger, "B002")
    print("\n=== 小单：有限模板重核（调用计数）===")
    before = ledger.parse_calls
    ledger.directed_transitions("old", "new")
    print(f"  汇总阶段新增原库解析调用：{ledger.parse_calls - before} 次（全部命中模板缓存）")
    print(f"  3 张批单 / 2 版，实际解析调用累计：{ledger.parse_calls} 次（= 模板数 × 版本数）")


def run_swap() -> None:
    ledger = build_swap_ledger()
    print_directed("互换收件键", ledger, "pick-x", "pick-y")
    for batch_no in ("B101", "B102"):
        print_explain(ledger, batch_no)


def run_archive() -> None:
    ledger = build_archive_ledger()
    print_directed("长档 v3 -> v4", ledger, "hub-v3", "hub-v4")
    print_explain(ledger, "B203")
    print_explain(ledger, "B206")
    print_explain(ledger, "B204")

    print("\n=== 长档：按实际牵涉方案重核有限模板 ===")
    affected = ledger.affected_templates("hub-v3", "hub-v4")
    print(f"  方案已变更：{affected['scheme_changed']}")
    for item in affected["rechecked_templates"]:
        print(
            f"  重核 {item['template_id']} argv={item['argv']}："
            f"{item['old_key']} -> {item['new_key']}，变化={item['changed']}"
        )
    print(f"  原库解析调用累计：{ledger.parse_calls} 次（批单 6 张，模板仅 4 个）")

    print("\n=== 长档：补新版规则 v4r（新增 inspect 分支）===")
    supplement = ledger.affected_templates("hub-v4", "hub-v4r")
    for item in supplement["rechecked_templates"]:
        print(
            f"  重核 {item['template_id']}：变化={item['changed']}，"
            f"新键={item['new_key']}"
        )

    print("\n=== 长档：v4r -> v4c 清单换号但方案与读取口径相同 ===")
    before = ledger.parse_calls
    reused = ledger.affected_templates("hub-v4r", "hub-v4c")
    print(f"  沿用回条模板：{reused['reused_receipts']}")
    print(f"  重核模板：{len(reused['rechecked_templates'])} 个")
    print(f"  本次新增原库解析调用：{ledger.parse_calls - before} 次")

    print("\n=== 长档：移除有状态分支后仍被接受、却因属性解析顺序换仓 ===")
    b203 = ledger.explain_batch("B203")
    v3_info, v4_info = b203["versions"]["hub-v3"], b203["versions"]["hub-v4"]
    print(
        "  B203 两版均接受；v3 属性 station_id = "
        f"{v3_info['reads'][0]['value']!r}，v4 属性 station_id = "
        f"{v4_info['reads'][0]['value']!r}"
    )
    print(
        "  理由：v3 首分支强制 --station-id 前置，ParsedOptions 插入序为 "
        "--station-id...<station_id>，__getattr__ 归一化后取到 <station_id>；"
        "移除该分支后插入序变为 <station_id>...--station-id，"
        "__getattr__ 改取 --station-id 的值，字典键 <station_id> 两版不变。"
    )

    print("\n=== 长档：撤回 hub-v4 读取清单，旧签结果仍可查 ===")
    ledger.withdraw_manifest("hub-v4")
    report = ledger.explain_batch("B201")
    info = report["versions"]["hub-v4"]
    print(
            f"  B201 在 hub-v4 下：已撤回={info['manifest_withdrawn']}，"
            f"仍可查收件键={tuple(info['intake_key'])}"
        )

    print("\n=== 长档：按时段/来源查迁入迁出 ===")
    moves = ledger.migrations_by_period_and_source(
        "hub-v3", "hub-v4", period="2026-11", source="S4"
    )
    out_summary = [(m["batch_no"], m["from_key"], m["to_key"]) for m in moves["out"]]
    in_summary = [(m["batch_no"], m["from_key"], m["to_key"]) for m in moves["in"]]
    print(f"  迁出 {len(moves['out'])} 条：{out_summary}")
    print(f"  迁入 {len(moves['in'])} 条：{in_summary}")


def run_option_tables() -> None:
    ledger = build_option_table_ledger()
    print("\n=== 同 argv 不同历史选项表/读取清单版本 ===")
    for batch_no in ("B301", "B302"):
        print_explain(ledger, batch_no)
    transitions = ledger.directed_transitions("opt-default", "opt-nodefault")
    for (old_state, new_state), info in sorted(transitions.items()):
        print(
            f"  {old_state} -> {new_state}: {info['count']} 件，"
            f"首个 {info['first_batch_no']}"
        )


def main() -> None:
    run_small()
    run_swap()
    run_archive()
    run_option_tables()


if __name__ == "__main__":
    main()
