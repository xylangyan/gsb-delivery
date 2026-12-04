"""Command line entry point for carrier-audit reviews.

Examples
--------
python -m carrier_audit.cli audit cases/small_sample_meter.json
python -m carrier_audit.cli correct cases/correction_case.json
python -m carrier_audit.cli evidence cases/large_roll.json --byte B063
python -m carrier_audit.cli bridge cases/small_sample_original.json
python -m carrier_audit.cli write-cases cases
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .bridge import replay_window
from .correction import resolve_correction
from .model import _parse_window, load_correction, load_window
from .process import classify_window
from .roll import build_roll_evidence


def load_window_any(path: str) -> "object":
    """Load a window file, unwrapping a correction document's nested window."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "timeline" not in data and isinstance(data.get("window"), dict):
        return _parse_window(data["window"])
    return load_window(path)


def _print_byte_table(result) -> None:
    counts = result.label_counts()
    print(f"窗口 {result.window.case_id}：{result.window.title}")
    print(f"可行引脚过程数：{len(result.assignments)}；一致={result.consistent}")
    if result.conflicts:
        print("记录冲突：")
        for problem in result.conflicts:
            print(f"  - {problem}")
    print("\n字节载波核定：")
    for byte_id in sorted(result.byte_verdicts):
        verdict = result.byte_verdicts[byte_id]
        levels = "/".join(str(level) for level in sorted(verdict.feasible_levels)) or "-"
        print(f"  {byte_id:>6}  {verdict.label:<18} 可行电平 {levels:<5} {verdict.basis}")
    print("\n分类汇总：")
    for label, ids in counts.items():
        print(f"  {label:<18} {', '.join(ids) if ids else '(无)'}")


def cmd_audit(args: argparse.Namespace) -> int:
    window = load_window_any(args.path)
    result = classify_window(window)
    _print_byte_table(result)
    return 0 if result.consistent else 2


def cmd_correct(args: argparse.Namespace) -> int:
    spec = load_correction(args.path)
    result = resolve_correction(spec)
    print(f"采集头 {spec.head_id} 秒表更正：列明候选偏移 {list(spec.candidates)}（单位 Δ={spec.step_seconds:g}s）")
    print(f"状态日志唯一引脚过程赋值数：{result.status_assignment_count}")
    print("同一真实引脚过程的槽位电平：" + ", ".join(f"s{s}={lvl}" for s, lvl in sorted(result.status_slot_levels.items())))
    for verdict in result.offsets:
        flag = "可行" if verdict.feasible else "不可行"
        print(f"\n偏移 delta={verdict.delta:+d}：{flag}（可行过程 {verdict.feasible_process_count}）")
        for label in verdict.labels:
            print(
                f"  关卡 {label.gate.gate_id} 字节 {label.gate.byte_id} p={label.gate.byte_position} "
                f"-> s={label.aligned_slot} CD={label.level} => {label.label} "
                f"[交割标签 {label.delivery_tag}]"
            )
        for counterexample in verdict.counterexamples:
            print(
                f"  反例: {counterexample.gate_id}/{counterexample.byte_id} delta={counterexample.delta:+d} "
                f"对齐 s={counterexample.aligned_slot}，抄表 CD={counterexample.gate_observed_cd}，"
                f"同一过程 CD={counterexample.process_cd}；{counterexample.reason}"
            )
        if verdict.note:
            print(f"  备注: {verdict.note}")
    print(f"\n可行偏移：{list(result.feasible_offsets)}")
    print(f"选定偏移（唯一可行）：{result.selected_offset}")
    return 0 if result.selected_offset is not None or result.feasible_offsets else 2


def cmd_evidence(args: argparse.Namespace) -> int:
    window = load_window_any(args.path)
    evidence = build_roll_evidence(window, args.byte)
    print(evidence.range_accounting_text)
    print(f"时钟位置：t={evidence.clock_t:g}s（slot {evidence.slot}，步长 {evidence.step_seconds:g}s）")
    print(f"交割标签：{evidence.ledger_label}；直接证据标签：{evidence.evidential_label}；见证电平 CD={evidence.witness_level}")
    print(f"依据：{evidence.basis}")
    print(f"段 {evidence.segment.segment_id}：{evidence.segment.accounting}")
    print(f"整窗通知相容：{evidence.all_notifications_compatible}（{len(evidence.compatibility)} 个读点）")
    print("\n通知相容性表：")
    for item in evidence.compatibility:
        recorded = "-" if item.recorded_byte is None else f"0x{item.recorded_byte:02x}"
        simulated = "-" if item.simulated_byte is None else f"0x{item.simulated_byte:02x}"
        print(
            f"  order={item.order:>2} slot={str(item.slot):>3} t={item.t:>5g} mask=0x{item.mask:02x} "
            f"{(item.trigger or '-'):<7} 记录={recorded:<5} 模拟={simulated:<5} 相容={item.ok}"
        )
    if args.json:
        payload = {
            "byte_id": evidence.byte_id,
            "clock_t": evidence.clock_t,
            "slot": evidence.slot,
            "ledger_label": evidence.ledger_label,
            "evidential_label": evidence.evidential_label,
            "witness_level": evidence.witness_level,
            "all_notifications_compatible": evidence.all_notifications_compatible,
            "compatibility": [
                {
                    "order": item.order,
                    "slot": item.slot,
                    "recorded": item.recorded_byte,
                    "simulated": item.simulated_byte,
                    "ok": item.ok,
                }
                for item in evidence.compatibility
            ],
        }
        print("\n" + json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if evidence.all_notifications_compatible else 2


def cmd_bridge(args: argparse.Namespace) -> int:
    window = load_window_any(args.path)
    result = classify_window(window)
    if result.witness is None:
        print("no feasible process; cannot replay")
        return 2
    levels = [result.witness[index] for index in range(len(window.reads))]
    replay = replay_window(window, levels)
    print(f"原生小桥 PortManager 回放：{replay.window_id} ok={replay.ok}")
    print(f"激活首报（窗口前基线）：{None if replay.activation_payload is None else '0x%02x' % replay.activation_payload}")
    for index, (actual, expected) in enumerate(zip(replay.per_read_payloads, replay.recorded_payloads)):
        actual_text = "静默" if actual is None else f"0x{actual:02x}"
        expected_text = "静默" if expected is None else f"0x{expected:02x}"
        print(f"  read#{index} t={window.reads[index].t:>4g} 桥发={actual_text:<5} 库记={expected_text:<5}")
    print("真实客户端解析器状态字节：" + ", ".join(f"0x{b:02x}" for b in replay.client_decoded_states))
    for mismatch in replay.mismatches:
        print(f"  不一致: {mismatch}")
    return 0 if replay.ok else 2


def cmd_write_cases(args: argparse.Namespace) -> int:
    from .fixtures import write_case_files

    for path in write_case_files(args.directory):
        print(path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="carrier_audit", description="RFC2217 载波复核工具")
    sub = parser.add_subparsers(dest="command", required=True)

    audit = sub.add_parser("audit", help="复核一个连接窗口的字节载波分类")
    audit.add_argument("path")
    audit.set_defaults(func=cmd_audit)

    correct = sub.add_parser("correct", help="求解旧秒表更正的可行偏移、交割标签与反例")
    correct.add_argument("path")
    correct.set_defaults(func=cmd_correct)

    evidence = sub.add_parser("evidence", help="给出指定字节与整窗通知相容的时钟/载波证据")
    evidence.add_argument("path")
    evidence.add_argument("--byte", default=None)
    evidence.add_argument("--json", action="store_true")
    evidence.set_defaults(func=cmd_evidence)

    bridge = sub.add_parser("bridge", help="用原生 RFC2217 小桥与替身回放校对状态字节")
    bridge.add_argument("path")
    bridge.set_defaults(func=cmd_bridge)

    write = sub.add_parser("write-cases", help="生成全部规范案例 JSON")
    write.add_argument("directory", nargs="?", default="cases")
    write.set_defaults(func=cmd_write_cases)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
