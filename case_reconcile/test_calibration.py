#!/usr/bin/env python3
"""对账引擎的可重查校验：

1. 用工单明示的小单 A/B + 纸票 7/8（真实 traceback 文本 + as_dict 结构）核对
   题目给出的两条权威结论（正常两件全固定；更正 8 的文件名为库存外路径后只装一件且无固定边）；
2. 用真实 tblib 验证 strict 文本规则：非缩进异常类型行之后的另一段打印不进帧链；
3. 不可读票被剔除；f_lineno 差异(90/99)不影响以 tb_lineno 为准的相配；
4. 对随机小图用穷举所有最大匹配交叉验证 最大规模/固定边/票可未配/规范示例/双清单。

可直接运行：.venv/bin/python case_reconcile/test_calibration.py
也可被 pytest 收集。
"""

from __future__ import annotations

import itertools
import os
import random
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import reconcile as rc  # noqa: E402
from tblib import Traceback, TracebackParseError  # noqa: E402

COMMON_FILE = "/srv/line/dispatch_stack.py"
COMMON_METHOD = "run_dispatch"
COMMON_TB_LINENO = 137

TICKET_TEXT = (
    "Traceback (most recent call last):\n"
    f'  File "{COMMON_FILE}", line {COMMON_TB_LINENO}, in {COMMON_METHOD}\n'
    "    raise RuntimeError(\"stack count mismatch\")\n"
    "RuntimeError: stack count mismatch\n"
)

UNKNOWN_FILE = "/inventory/missing/outside_stock_path.py"
TICKET_8_UNKNOWN_TEXT = TICKET_TEXT.replace(COMMON_FILE, UNKNOWN_FILE)


def make_original(oid: str, machine: str, f_lineno: int, shift: str = "白班") -> rc.Original:
    as_dict = {
        "tb_frame": {
            "f_globals": {"__file__": COMMON_FILE, "__name__": "dispatch_stack"},
            "f_locals": {"stack": ["a", "b"]},
            "f_code": {"co_filename": COMMON_FILE, "co_name": COMMON_METHOD},
            "f_lineno": f_lineno,
        },
        "tb_lineno": COMMON_TB_LINENO,
        "tb_next": None,
        "原号": oid,
        "采集机台": machine,
        "班": shift,
    }
    frames = rc.frames_from_dict(as_dict)
    return rc.Original(oid=oid, machine=machine, shift=shift, frames=frames, raw=as_dict)


def make_ticket(tid: str, machines: list[str], text: str = TICKET_TEXT, strict: bool = True,
                order: int | None = None, shift: str = "白班") -> rc.Ticket:
    ticket = rc.Ticket(
        tid=tid,
        order=order if order is not None else int(tid),
        text=text,
        strict=strict,
        machines=tuple(machines),
        shift=shift,
        product=f"P-{tid}",
    )
    ticket.frames = rc.frames_from_text(text, strict)
    return ticket


def mini_case(ticket8_text: str = TICKET_TEXT):
    tickets = [
        make_ticket("7", ["甲", "乙"], order=0),
        make_ticket("8", ["乙"], text=ticket8_text, order=1),
    ]
    originals = [
        make_original("A", "甲", f_lineno=90),
        make_original("B", "乙", f_lineno=99),
    ]
    return tickets, originals


def check(cond: bool, message: str, failures: list[str]) -> None:
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {message}")
    if not cond:
        failures.append(message)


def test_mini_normal(failures: list[str]) -> None:
    print("\n== 小单正常情形：7 可甲/乙，8 只可乙 ==")
    tickets, originals = mini_case()
    report = rc.reconcile(tickets, originals)
    c = report["counts"]
    check(c["maximum_bindings"] == 2, f"最大装订数=2（实际 {c['maximum_bindings']}）", failures)
    check(c["fixed_edges_count"] == 2, f"固定边 2 条（实际 {c['fixed_edges_count']}）", failures)
    fixed = {(r["ticket"], r["original"]) for r in report["fixed_relations"]}
    check(fixed == {("7", "A"), ("8", "B")}, f"固定关系恰为 7-A 与 8-B（实际 {sorted(fixed)}）", failures)

    example = [(a["ticket"], a["original"]) for a in report["maximum_example"]["assignments"]]
    check(example == [("7", "A"), ("8", "B")], f"规范最大示例按纸票次序为 7→A, 8→B（实际 {example}）", failures)
    seq = report["maximum_example"]["original_sequence_in_ticket_order"]
    check(seq == ["A", "B"], f"原号序列 [A,B]（实际 {seq}）", failures)

    per_ticket = {t["ticket"]: t for t in report["tickets"]}
    check(per_ticket["7"]["candidate_originals"] == ["A", "B"],
          f"票7候选原号 [A,B]（实际 {per_ticket['7']['candidate_originals']}）", failures)
    check(per_ticket["8"]["candidate_originals"] == ["B"],
          f"票8候选原号 [B]（实际 {per_ticket['8']['candidate_originals']}）", failures)
    check(per_ticket["7"]["can_be_unmatched_in_same_size"] is False, "票7在规模2的最大单中不可能未配", failures)
    check(per_ticket["8"]["can_be_unmatched_in_same_size"] is False, "票8在规模2的最大单中不可能未配", failures)

    groups = report["groups"]
    machines_proj = {(g["machine"], g["projection"]): g for g in groups}
    check(any(g["machine"] == "甲" and g["original_count"] == 1 and g["original_range"]["min"] == "A" for g in groups),
          "甲机组归组含原号 A（范围 A~A，计数1）", failures)
    check(any(g["machine"] == "乙" and g["original_count"] == 1 and g["original_range"]["min"] == "B" for g in groups),
          "乙机组归组含原号 B（范围 B~B，计数1）", failures)
    check(all(g["ticket_count"] >= 1 for g in groups), "每个投影组都有可配纸票计数", failures)


def test_mini_counterfactual(failures: list[str]) -> None:
    print("\n== 更正票8文件名为库存外路径：只能装订一件，7-A/7-B 均可能且无固定 ==")
    tickets, originals = mini_case(ticket8_text=TICKET_8_UNKNOWN_TEXT)
    report = rc.reconcile(tickets, originals, check_edge=("7", "A"))
    c = report["counts"]
    check(c["maximum_bindings"] == 1, f"最大装订数=1（实际 {c['maximum_bindings']}）", failures)
    check(c["fixed_edges_count"] == 0, f"固定边 0 条（实际 {c['fixed_edges_count']}）", failures)
    per_ticket = {t["ticket"]: t for t in report["tickets"]}
    check(per_ticket["8"]["candidate_originals"] == [], "更正后票8无任何兼容原件", failures)
    check(per_ticket["7"]["candidate_originals"] == ["A", "B"], "票7仍可配 A/B", failures)
    check(per_ticket["7"]["can_be_unmatched_in_same_size"] is False, "规模1时票7必被装订（唯一可装票）", failures)
    check(per_ticket["8"]["can_be_unmatched_in_same_size"] is True, "票8在同大(规模1)清单中始终未配", failures)

    checks = report["edge_checks"]
    check(len(checks) == 1 and checks[0]["edge"] == {"ticket": "7", "original": "A"}, "请核边 7-A 被记录", failures)
    dual = checks[0]["same_size_lists"]
    check(dual["contains"] == {"7": "A"}, f"包含 7-A 的同大清单为 {{7:A}}（实际 {dual['contains']}）", failures)
    check(dual["excludes"] == {"7": "B"}, f"不包含 7-A 的同大清单为 {{7:B}}（实际 {dual['excludes']}）", failures)
    check(checks[0]["is_fixed"] is False, "7-A 为非固定边", failures)


def test_strict_trap(failures: list[str]) -> None:
    print("\n== 严格文本格式陷阱：非缩进异常类型行后的另一段打印不构成帧链 ==")
    trap_text = (
        "Traceback (most recent call last):\n"
        '  File "/srv/line/real_worker.py", line 21, in do_work\n'
        "        do_work()\n"
        "ValueError: boom at the non-indented exception line\n"
        "另有一段打印（不是本票帧链）：\n"
        '  File "/srv/line/phantom_paragraph.py", line 999, in phantom_frame\n'
        "        phantom()\n"
        "PhantomError: should not be parsed\n"
    )
    strict_frames = rc.frames_from_text(trap_text, strict=True)
    check(len(strict_frames) == 1, f"strict=True 只读出 1 帧（实际 {len(strict_frames)}: {strict_frames}）", failures)
    if strict_frames:
        f = strict_frames[0]
        check(f.filename == "/srv/line/real_worker.py" and f.lineno == 21 and f.method == "do_work",
              f"保留的是真实帧 real_worker.py:21 do_work（实际 {f}）", failures)

    lenient_frames = rc.frames_from_text(trap_text, strict=False)
    check(len(lenient_frames) == 2, f"strict=False 会把后段打印的帧也读出（2 帧，实际 {len(lenient_frames)}）", failures)
    check(any(f.filename == "/srv/line/phantom_paragraph.py" for f in lenient_frames),
          "非严格读法确实会纳入幻影段（证明 strict 设置必须按票使用）", failures)

    # 纸面帧没写方法名时不核方法
    no_method_text = (
        "Traceback (most recent call last):\n"
        f'  File "{COMMON_FILE}", line {COMMON_TB_LINENO}\n'
        "RuntimeError: x\n"
    )
    frames = rc.frames_from_text(no_method_text, strict=True)
    check(len(frames) == 1 and frames[0].method is None, "省略 `, in 方法` 时 method=None（免核）", failures)
    ledger = make_original("A", "甲", 90).frames
    check(rc.frames_match(frames, ledger), "缺方法名的纸帧与带方法名的结构帧在其余字段一致时判定相配", failures)

    # 完全读不出帧的票
    bad_text = "设备故障单：屏幕无显示，机台指示灯红灯。\n没有任何 File 行。\n"
    ticket = rc.Ticket(tid="X", order=99, text=bad_text, strict=True, machines=("甲",), shift="白班")
    try:
        ticket.frames = rc.frames_from_text(bad_text, True)
        ticket.parse_error = None
    except TracebackParseError as exc:
        ticket.frames = None
        ticket.parse_error = str(exc)
    check(ticket.readable is False and ticket.parse_error, "无帧文本被记为不可读并带原因", failures)

    tickets, originals = mini_case()
    tickets.append(ticket)
    report = rc.reconcile(tickets, originals)
    unread = {u["ticket"] for u in report["unreadable_tickets"]}
    check("X" in unread and report["counts"]["tickets_unreadable"] == 1, "不可读票 X 进入 unreadable 且不参加配对", failures)
    check(report["counts"]["maximum_bindings"] == 2, "不可读票不影响小单最大装订数=2", failures)


def brute_force_analysis(ticket_ids, orig_ids, adj):
    pairs = [(t, o) for t in ticket_ids for o in adj.get(t, [])]
    max_k = -1
    max_matchings: list[frozenset[tuple[str, str]]] = []
    for r in range(len(pairs) + 1):
        for combo in itertools.combinations(pairs, r):
            lt = [p[0] for p in combo]
            ro = [p[1] for p in combo]
            if len(set(lt)) != len(lt) or len(set(ro)) != len(ro):
                continue
            if r > max_k:
                max_k = r
                max_matchings = [frozenset(combo)]
            elif r == max_k:
                max_matchings.append(frozenset(combo))
    fixed = set()
    allowed = set()
    for t, o in pairs:
        if any((t, o) in m for m in max_matchings):
            allowed.add((t, o))
        if all((t, o) in m for m in max_matchings):
            fixed.add((t, o))
    can_unmatch = {}
    for t in ticket_ids:
        can_unmatch[t] = any(t not in {tt for tt, _ in m} for m in max_matchings)
    rank = {o: i for i, o in enumerate(sorted(orig_ids, key=rc.natural_key))}
    best_seq = None
    for m in max_matchings:
        assign = {t: o for t, o in m}
        seq = tuple(rank[assign[t]] if t in assign else float("inf") for t in ticket_ids)
        if best_seq is None or seq < best_seq:
            best_seq = seq
    canon = {}
    for m in max_matchings:
        assign = {t: o for t, o in m}
        seq = tuple(rank[assign[t]] if t in assign else float("inf") for t in ticket_ids)
        if seq == best_seq:
            canon = assign
            break
    return max_k, fixed, allowed, can_unmatch, canon


def test_random_graphs(failures: list[str], trials: int = 3000) -> None:
    print(f"\n== 随机图穷举交叉验证（{trials} 组） ==")
    rng = random.Random(20261207)
    for trial in range(trials):
        nl = rng.randint(0, 5)
        nr = rng.randint(0, 5)
        ticket_ids = [f"T{i}" for i in range(nl)]
        orig_ids = [f"O{i}" for i in range(nr)]
        adj: dict[str, list[str]] = {t: [] for t in ticket_ids}
        for t in ticket_ids:
            for o in orig_ids:
                if rng.random() < rng.choice([0.0, 0.25, 0.5, 0.75, 1.0]):
                    adj[t].append(o)
        for t in adj:
            adj[t] = rc.sorted_ids(adj[t])

        tickets = [rc.Ticket(tid=t, order=i, text="", strict=True, machines=(), shift=None) for i, t in enumerate(ticket_ids)]
        originals = [rc.Original(oid=o, machine="M", shift=None, frames=[]) for o in orig_ids]
        engine = rc.MatchingEngine(tickets, originals, adj)
        k = engine.global_max()
        base = engine.maximum_matching()
        fixed = set(engine.fixed_edges(base, k))
        canon_list = engine.canonical_example(k)
        canon = {a["ticket"]: a["original"] for a in canon_list if a["original"] is not None}
        unmatch = {t: engine.ticket_can_be_unmatched(t, k) for t in ticket_ids}

        bk, bfixed, ballowed, bunmatch, bcanon = brute_force_analysis(ticket_ids, orig_ids, adj)
        if k != bk:
            failures.append(f"trial {trial}: k engine={k} brute={bk} adj={adj}")
            return
        if fixed != bfixed:
            failures.append(f"trial {trial}: fixed engine={sorted(fixed)} brute={sorted(bfixed)} adj={adj}")
            return
        if unmatch != bunmatch:
            failures.append(f"trial {trial}: unmatch engine={unmatch} brute={bunmatch} adj={adj}")
            return
        if canon != bcanon:
            failures.append(f"trial {trial}: canon engine={canon} brute={bcanon} adj={adj}")
            return
        # 双清单性质按边的理论分类核对
        for t in ticket_ids:
            for o in adj[t]:
                dual = engine.edge_dual_lists(t, o, k)
                in_some = (t, o) in ballowed
                in_all = (t, o) in bfixed
                if in_some:
                    if not dual["contains_is_max"] or len(dual["contains"]) != k or dual["contains"].get(t) != o:
                        failures.append(f"trial {trial}: contains-list bad for allowed edge {t}:{o} dual={dual}")
                        return
                else:
                    if dual["contains_is_max"] or dual["contains_size"] == k:
                        failures.append(f"trial {trial}: non-allowed edge {t}:{o} should not have max contains-list")
                        return
                if not in_all:
                    if not dual["excludes_is_max"] or len(dual["excludes"]) != k:
                        failures.append(f"trial {trial}: excludes-list should be max for non-fixed edge {t}:{o}")
                        return
                    if dual["excludes"].get(t) == o:
                        failures.append(f"trial {trial}: excludes-list still contains edge {t}:{o}")
                        return
                else:
                    if dual["excludes_is_max"] or dual["excludes_size"] >= k:
                        failures.append(f"trial {trial}: fixed edge {t}:{o} exclusion must shrink size")
                        return
    print(f"[{ 'PASS' if not failures else 'FAIL' }] {trials} 组随机图的 规模/固定边/可未配/规范示例/双清单 全部与穷举一致")


def main() -> int:
    failures: list[str] = []
    test_mini_normal(failures)
    test_mini_counterfactual(failures)
    test_strict_trap(failures)
    test_random_graphs(failures)
    print("\n" + ("=" * 60))
    if failures:
        print(f"校验失败 {len(failures)} 项：")
        for f in failures:
            print(" -", f)
        return 1
    print("全部校验通过：引擎逻辑与工单小单的权威结论、tblib 真实解析规则、穷举结果一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
