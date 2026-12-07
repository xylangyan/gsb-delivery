# -*- coding: utf-8; -*-
"""证据模型与穷尽式历史重建。

核心原则（题面业务合同）：

- 每条原参数恰出现一次；一条历史 = 初始阶段候选赋值 + 全部原参数的
  一个原子执行次序（满足已知先后边）+ 同一条可核经过推导出的
  逐参数结果、批汇总与结束阶段。
- 批内原位置次序由工单固定为硬先后；跨批只有“已核的原发生先后”
  才加硬边；除此之外不假定整批排完，允许逐参数原子交错。
- 条件更新语义与 ``Cursor`` 汇总读法复用 :mod:`gsb1109.contract`，
  不在重建器里另造一套行数规则。
- 确定不了的次序/槽位保留为多套完整有效经过；无解时给出不相容的
  次序环、总计矛盾或查验阶段失败。
"""

from __future__ import annotations

import dataclasses
import itertools
from typing import Optional

from .contract import (
    RC_CHANGED,
    RC_MISSED,
    CasResult,
    StageStore,
    cursor_aggregate_rowcount,
)

Stage = int


@dataclasses.dataclass(frozen=True)
class Param:
    """一条原参数：对单个键的条件阶段更新。"""

    pid: str
    batch: str
    slot: int  # 原批内位置，1-based
    key: str
    old: Stage
    new: Stage
    note: str = ""

    @property
    def ref(self) -> str:
        return f"{self.batch} 批·原槽 {self.slot}（{self.pid}）"

    @property
    def transition(self) -> str:
        return f"{self.key}: {self.old}→{self.new}"

    def named_row(self) -> dict[str, object]:
        return {"key": self.key, "old_stage": self.old, "new_stage": self.new}


@dataclasses.dataclass(frozen=True)
class BatchEvidence:
    """一批的旧档证据：原参数（按原位置）+ 可选汇总/逐参数结果。"""

    bid: str
    params: list[Param]
    recorded_total: Optional[int] = None
    recorded_results: Optional[list[int]] = None
    archive_note: str = ""

    def pids(self) -> list[str]:
        return [p.pid for p in self.params]


@dataclasses.dataclass(frozen=True)
class Case:
    """一个待重建的案卷。"""

    name: str
    initial_candidates: dict[str, tuple[Stage, ...]]
    batches: list[BatchEvidence]
    cross_edges: tuple[tuple[str, str], ...] = ()
    # 已知完整提交先后时，给出全部 pid 的固定全局次序（样本一）。
    global_order: Optional[tuple[str, ...]] = None
    # 回执/查验钉死的槽位结果：(batch_id, slot_1based) -> rowcount
    receipts: dict[tuple[str, int], int] = dataclasses.field(
        default_factory=dict
    )
    final_stages: Optional[dict[str, Stage]] = None
    description: str = ""

    def all_params(self) -> list[Param]:
        return [p for batch in self.batches for p in batch.params]

    def param_by_pid(self) -> dict[str, Param]:
        return {p.pid: p for p in self.all_params()}

    def param_at(self, bid: str, slot: int) -> Param:
        batch = next(b for b in self.batches if b.bid == bid)
        return batch.params[slot - 1]


@dataclasses.dataclass(frozen=True)
class Step:
    """全局经过中的一步：实际读到哪行、写到哪行。"""

    seq: int
    pid: str
    batch: str
    slot: int
    key: str
    old_expected: Stage
    new_stage: Stage
    before: Optional[Stage]
    after: Optional[Stage]
    rowcount: int

    @property
    def changed(self) -> bool:
        return self.rowcount == RC_CHANGED

    @classmethod
    def from_cas(
        cls, seq: int, param: Param, result: CasResult
    ) -> "Step":
        return cls(
            seq=seq,
            pid=param.pid,
            batch=param.batch,
            slot=param.slot,
            key=param.key,
            old_expected=param.old,
            new_stage=param.new,
            before=result.before,
            after=result.after,
            rowcount=result.rowcount,
        )


@dataclasses.dataclass
class History:
    """一套完整有效的原阶段赋值 + 操作经过。"""

    case: Case
    initial: dict[str, Stage]
    order: tuple[str, ...]
    steps: list[Step]
    slot_rowcount: dict[str, int]
    batch_totals: dict[str, int]
    final_stages: dict[str, Stage]
    violations: list[str] = dataclasses.field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.violations

    def outcome_vector(self) -> tuple[int, ...]:
        """按案卷规范顺序（批顺序 × 原槽位）的逐参数 rowcount。"""
        return tuple(
            self.slot_rowcount[p.pid] for p in self.case.all_params()
        )


@dataclasses.dataclass
class Attempt:
    """一次候选经过及其证据核验结果（含被否决原因，供报告引用）。"""

    initial: dict[str, Stage]
    order: tuple[str, ...]
    history: History


def precedence_edges(case: Case) -> set[tuple[str, str]]:
    """所有硬先后边：批内原槽位链 + 已核跨批边。"""
    edges: set[tuple[str, str]] = set()
    for batch in case.batches:
        pids = batch.pids()
        for left, right in itertools.combinations(range(len(pids)), 2):
            edges.add((pids[left], pids[right]))
    edges.update(case.cross_edges)
    return edges


def _order_respects(order: tuple[str, ...], edges: set[tuple[str, str]]) -> bool:
    position = {pid: index for index, pid in enumerate(order)}
    return all(position[before] < position[after] for before, after in edges)


def _evaluate(
    case: Case,
    initial: dict[str, Stage],
    order: tuple[str, ...],
    steps: list[Step],
    slot_rowcount: dict[str, int],
    final_stages: dict[str, Stage],
) -> list[str]:
    """用同一条经过核验全部保留证据，返回违规说明列表。"""
    violations: list[str] = []

    for (bid, slot), expected_rc in case.receipts.items():
        param = case.param_at(bid, slot)
        actual = slot_rowcount[param.pid]
        if actual != expected_rc:
            violations.append(
                f"回执冲突：{param.ref} 被钉为 rowcount={expected_rc}，"
                f"但该经过给出 {actual}"
            )

    for batch in case.batches:
        actual_slots = [slot_rowcount[p.pid] for p in batch.params]

        if batch.recorded_results is not None:
            if actual_slots != list(batch.recorded_results):
                violations.append(
                    f"逐参数结果不符：{batch.bid} 批档案保存 "
                    f"{list(batch.recorded_results)}，经过给出 {actual_slots}"
                )

        if batch.recorded_total is not None:
            aggregate = cursor_aggregate_rowcount(
                [{"rowcount": rc} for rc in actual_slots]
            )
            if aggregate != batch.recorded_total:
                violations.append(
                    f"批总计不符：{batch.bid} 批 Cursor.rowcount 记录为 "
                    f"{batch.recorded_total}，按现有读法从经过槽位算得 "
                    f"{aggregate}（槽位 {actual_slots}）"
                )

    if case.final_stages is not None:
        for key, expected in case.final_stages.items():
            actual = final_stages.get(key)
            if actual != expected:
                violations.append(
                    f"结束阶段查验不符：键 {key} 核验终态为 {expected}，"
                    f"该经过终态为 {actual}"
                )

    return violations


def build_history(
    case: Case,
    initial: dict[str, Stage],
    order: tuple[str, ...],
) -> History:
    """在内存台账上按给定全局次序原子执行，生成唯一可核经过。"""
    store = StageStore(dict(initial))
    by_pid = case.param_by_pid()
    steps: list[Step] = []
    slot_rowcount: dict[str, int] = {}
    for seq, pid in enumerate(order, start=1):
        param = by_pid[pid]
        result = store.apply_cas(param.key, param.old, param.new)
        steps.append(Step.from_cas(seq, param, result))
        slot_rowcount[pid] = result.rowcount

    batch_totals: dict[str, int] = {}
    for batch in case.batches:
        batch_totals[batch.bid] = cursor_aggregate_rowcount(
            [{"rowcount": slot_rowcount[p.pid]} for p in batch.params]
        )

    final_stages = store.snapshot()
    violations = _evaluate(
        case, initial, order, steps, slot_rowcount, final_stages
    )
    return History(
        case=case,
        initial=dict(initial),
        order=tuple(order),
        steps=steps,
        slot_rowcount=slot_rowcount,
        batch_totals=batch_totals,
        final_stages=final_stages,
        violations=violations,
    )


def candidate_orders(case: Case) -> list[tuple[str, ...]]:
    """列出满足硬先后边的全部全局原子次序。"""
    all_pids = [p.pid for p in case.all_params()]
    if case.global_order is not None:
        fixed = tuple(case.global_order)
        if sorted(fixed) != sorted(all_pids):
            raise ValueError(
                f"global_order 必须恰好包含每条原参数一次：{fixed} vs {all_pids}"
            )
        return [fixed]

    edges = precedence_edges(case)
    orders: list[tuple[str, ...]] = []
    for permutation in itertools.permutations(all_pids):
        if _order_respects(permutation, edges):
            orders.append(permutation)
    return orders


def initial_assignments(case: Case) -> list[dict[str, Stage]]:
    keys = list(case.initial_candidates.keys())
    assignments: list[dict[str, Stage]] = []
    for values in itertools.product(*(case.initial_candidates[k] for k in keys)):
        assignments.append(dict(zip(keys, values, strict=True)))
    return assignments


def solve(case: Case) -> list[History]:
    """穷尽所有初始赋值 × 合法交错次序，返回全部完整有效经过。"""
    valid: list[History] = []
    for initial in initial_assignments(case):
        for order in candidate_orders(case):
            history = build_history(case, initial, order)
            if history.valid:
                valid.append(history)
    return valid


def enumerate_attempts(case: Case) -> list[History]:
    """枚举全部候选经过（含被否决者及原因），供报告核对。"""
    attempts: list[History] = []
    for initial in initial_assignments(case):
        for order in candidate_orders(case):
            attempts.append(build_history(case, initial, order))
    return attempts


def derive_demanded_rowcounts(case: Case) -> dict[str, int]:
    """从回执钉值 + 批总计算术推出各槽位被要求的 rowcount。

    普通槽位结果只可能是 1（真改）或 0（没中）；Cursor 汇总对这些
    槽位即求和。回执优先，其余槽位按“已知总计 - 已钉值之和”补齐。
    若同一批无法唯一补齐则只返回已钉值（诊断方再判矛盾）。
    """
    demanded: dict[str, int] = {}
    for (bid, slot), rc in case.receipts.items():
        demanded[case.param_at(bid, slot).pid] = rc

    for batch in case.batches:
        if batch.recorded_total is None:
            continue
        pids = batch.pids()
        pinned = {pid: demanded[pid] for pid in pids if pid in demanded}
        unknown = [pid for pid in pids if pid not in demanded]
        pinned_sum = sum(pinned.values())
        remaining = batch.recorded_total - pinned_sum
        if not unknown:
            continue
        if remaining == len(unknown):
            for pid in unknown:
                demanded[pid] = RC_CHANGED
        elif remaining == 0:
            for pid in unknown:
                demanded[pid] = RC_MISSED
        # 其余情形（如负数槽位或多解）不强行补齐。
    return demanded


def detect_cycle(edges: set[tuple[str, str]]) -> list[str]:
    """在有向边集中找一个环，返回环上节点（按边顺序，首尾不重复）。"""
    graph: dict[str, list[str]] = {}
    for source, target in edges:
        graph.setdefault(source, []).append(target)
    for node in graph:
        graph.setdefault(node, [])

    color: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> Optional[list[str]]:
        color[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if color.get(nxt, 0) == 0:
                cycle = dfs(nxt)
                if cycle is not None:
                    return cycle
            elif color.get(nxt) == 1:
                index = stack.index(nxt)
                return stack[index:] + [nxt]
        stack.pop()
        color[node] = 2
        return None

    for node in graph:
        if color.get(node, 0) == 0:
            cycle = dfs(node)
            if cycle is not None:
                return cycle
    return []


def build_conflict_order_graph(
    case: Case, demanded: dict[str, int]
) -> tuple[set[tuple[str, str]], list[str]]:
    """按被要求的逐槽结果推导 CAS 依赖边，返回 (边集, 次序环)。

    推导规则（仅用于解释无解；穷尽求解器才是权威判定）：

    - 批内工单链与已核跨批边为硬边；
    - 被要求“真改(1)”的参数若其旧阶段不等于键初始值，则必须由
      同键上 ``new == 该旧阶段`` 且同样被要求真改的参数先写入
      （生产者边 q→p）；
    - 被要求“没中(0)”的参数若其旧阶段恰由某个被要求真改的同键
      参数 q 写入（``q.new == p.old``，且初始不是 p.old），
      则 p 必须排在 q 之前读到旧值（没中依赖边 p→q）。
    """
    edges = precedence_edges(case)
    params = case.param_by_pid()
    initial = next(iter(initial_assignments(case)), {})

    by_key: dict[str, list[Param]] = {}
    for param in case.all_params():
        by_key.setdefault(param.key, []).append(param)

    for pid, rc in demanded.items():
        param = params[pid]
        if rc == RC_CHANGED and initial.get(param.key) != param.old:
            for producer in by_key.get(param.key, []):
                if (
                    producer.pid != pid
                    and producer.new == param.old
                    and demanded.get(producer.pid) == RC_CHANGED
                ):
                    edges.add((producer.pid, pid))
        if rc == RC_MISSED:
            for producer in by_key.get(param.key, []):
                if (
                    producer.pid != pid
                    and producer.new == param.old
                    and demanded.get(producer.pid) == RC_CHANGED
                    and initial.get(param.key) != param.old
                ):
                    edges.add((pid, producer.pid))

    cycle = detect_cycle(edges)
    return edges, cycle


@dataclasses.dataclass
class ConflictDiagnosis:
    """不相容案卷的结构化诊断。"""

    case: Case
    valid_count: int
    demanded: dict[str, int]
    demanded_vector: tuple[int, ...]
    rescue_vector_reachable: bool
    reachable_vectors: set[tuple[int, ...]]
    cycle: list[str]
    graph_edges: set[tuple[str, str]]
    total_contradictions: list[str]
    checkpoint_contradictions: list[str]
    receipt_satisfying_orders: list[tuple[str, ...]]


def diagnose_conflict(case: Case) -> ConflictDiagnosis:
    """对无解案卷给出卡住的次序环 / 总计矛盾 / 查验阶段失败。"""
    valid = solve(case)
    demanded = derive_demanded_rowcounts(case)
    edges, cycle = build_conflict_order_graph(case, demanded)

    canonical_pids = [p.pid for p in case.all_params()]
    demanded_vector = tuple(demanded.get(pid, RC_MISSED) for pid in canonical_pids)
    reachable_vectors = {
        history.outcome_vector() for history in enumerate_attempts(case)
    }
    rescue_vector_reachable = demanded_vector in reachable_vectors

    total_contradictions: list[str] = []
    for batch in case.batches:
        if batch.recorded_total is None:
            continue
        pinned_sum = sum(
            case.receipts.get((batch.bid, p.slot), 0) for p in batch.params
        )
        receipt_count = sum(
            1 for p in batch.params if (batch.bid, p.slot) in case.receipts
        )
        if receipt_count and pinned_sum > batch.recorded_total:
            total_contradictions.append(
                f"{batch.bid} 批档案总计 Cursor.rowcount={batch.recorded_total}，"
                f"但回执钉死的槽位 rowcount 之和已为 {pinned_sum}（仅回执槽），"
                "总计不可能成立"
            )

    checkpoint_contradictions: list[str] = []
    if case.final_stages:
        for key, expected in case.final_stages.items():
            writers = [
                p
                for p in case.all_params()
                if p.key == key and p.new == expected
            ]
            receipt_hits = [
                p
                for p in writers
                if case.receipts.get((p.batch, p.slot)) == RC_CHANGED
            ]
            demanded_hits = [
                p for p in writers if demanded.get(p.pid) == RC_CHANGED
            ]
            if not receipt_hits and not demanded_hits:
                checkpoint_contradictions.append(
                    f"键 {key} 核验终态 {expected} 需要写入者命中，"
                    f"但按总计补齐的要求该写入者被要求没中："
                    f"{[p.ref + p.transition for p in writers]}"
                )

    receipt_satisfying_orders: list[tuple[str, ...]] = []
    for history in enumerate_attempts(case):
        receipt_bad = [
            v for v in history.violations if v.startswith("回执冲突")
        ]
        if not receipt_bad:
            receipt_satisfying_orders.append(history.order)

    return ConflictDiagnosis(
        case=case,
        valid_count=len(valid),
        demanded=demanded,
        demanded_vector=demanded_vector,
        rescue_vector_reachable=rescue_vector_reachable,
        reachable_vectors=reachable_vectors,
        cycle=cycle,
        graph_edges=edges,
        total_contradictions=total_contradictions,
        checkpoint_contradictions=checkpoint_contradictions,
        receipt_satisfying_orders=receipt_satisfying_orders,
    )
