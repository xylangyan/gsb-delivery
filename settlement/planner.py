"""补账过账规划。

输入期初审批余量（按门店 × 费用类别）、必过明细与可选方案组，输出：

* ``PLAN_OK``：存在每次过账都不超审批余量的顺序，并给出费用最低的选择；
* ``PLAN_INFEASIBLE``：期末余额无法满足（无论怎么选都有账户为负）；
* ``PLAN_UNAUTHORIZED``：期末可以满足，但受更正链等先后约束，任何顺序都存在
  某次过账把账户打到审批余量之外。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Optional

from .model import BackfillRequest, Line, Option, OptionGroup, ZERO

Account = tuple[str, str]


class PlanStatus(str, Enum):
    OK = "PLAN_OK"
    INFEASIBLE = "PLAN_INFEASIBLE"
    UNAUTHORIZED = "PLAN_UNAUTHORIZED"


@dataclass(frozen=True)
class AccountViolation:
    account: Account
    final_balance: Decimal
    shortfall: Decimal


@dataclass(frozen=True)
class AuthorizationBlock:
    line_id: str
    account: Account
    balance_before: Decimal
    requested_delta: Decimal
    reason: str


@dataclass(frozen=True)
class Plan:
    status: PlanStatus
    request_id: str
    total_fee: Decimal
    posting_sequence: tuple[str, ...]
    chosen_options: tuple[str, ...]
    projected_balances: dict[Account, Decimal]
    violations: tuple[AccountViolation, ...] = ()
    blocks: tuple[AuthorizationBlock, ...] = ()
    detail: str = ""

    def is_postable(self) -> bool:
        return self.status is PlanStatus.OK


def _account(line: Line) -> Account:
    return line.store, line.category


def _line_deltas(lines: tuple[Line, ...]) -> dict[Account, Decimal]:
    deltas: dict[Account, Decimal] = {}
    for line in lines:
        account = _account(line)
        deltas[account] = deltas.get(account, ZERO) + line.delta
    return deltas


def _all_lines(request: BackfillRequest, chosen: tuple[Option, ...]) -> tuple[Line, ...]:
    lines = list(request.required)
    for option in chosen:
        lines.extend(option.lines)
    return tuple(lines)


def _precedence(lines: tuple[Line, ...]) -> dict[str, set[str]]:
    """line_id -> 必须先于它过账的本批 line_id 集合（更正链约束）。"""
    ids = {line.line_id for line in lines}
    deps: dict[str, set[str]] = {line.line_id: set() for line in lines}
    for line in lines:
        if line.corrects is not None and line.corrects in ids:
            deps[line.line_id].add(line.corrects)
    return deps


def _find_authorized_order(
    lines: tuple[Line, ...], opening: dict[Account, Decimal]
) -> tuple[Optional[tuple[str, ...]], Optional[AuthorizationBlock]]:
    """在更正链先后约束下搜索每次过账均被认可的顺序。

    先跑迭代式 Kahn 贪心（正增量优先、line_id 次序保证确定性），常见大批
    场景 O(n log n) 且无递归深度问题；贪心卡住时才进入有界回溯。
    """
    by_id = {line.line_id: line for line in lines}
    base_deps = _precedence(lines)
    greedy_order, blocked = _greedy_order(by_id, base_deps, opening)
    if greedy_order is not None and len(greedy_order) == len(by_id):
        return tuple(greedy_order), None
    if blocked is None:
        blocked = AuthorizationBlock(
            line_id=sorted(by_id)[0],
            account=_account(next(iter(by_id.values()))),
            balance_before=ZERO,
            requested_delta=ZERO,
            reason="不存在被认可的过账顺序",
        )
    # 贪心无解不代表无解：正/负增量交错时换序可能成立，进入有界回溯确认。
    order = _backtrack_order(by_id, base_deps, opening)
    if order is not None:
        return order, None
    return None, blocked


def _balance(balances: dict[Account, Decimal], opening: dict[Account, Decimal], account: Account) -> Decimal:
    return balances.get(account, opening.get(account, ZERO))


def _greedy_order(
    by_id: dict[str, Line],
    base_deps: dict[str, set[str]],
    opening: dict[Account, Decimal],
) -> tuple[Optional[list[str]], Optional[AuthorizationBlock]]:
    deps = {line_id: set(dep) for line_id, dep in base_deps.items()}
    remaining = set(by_id)
    balances: dict[Account, Decimal] = {}
    order: list[str] = []
    while remaining:
        ready = sorted(line_id for line_id in remaining if not deps[line_id])
        if not ready:
            line_id = sorted(remaining)[0]
            line = by_id[line_id]
            return None, AuthorizationBlock(
                line_id=line_id,
                account=_account(line),
                balance_before=_balance(balances, opening, _account(line)),
                requested_delta=line.delta,
                reason="更正链形成无法满足的先后约束",
            )
        ready.sort(key=lambda lid: (by_id[lid].delta < 0, lid))
        chosen = None
        for line_id in ready:
            line = by_id[line_id]
            account = _account(line)
            if _balance(balances, opening, account) + line.delta >= 0:
                chosen = line_id
                break
        if chosen is None:
            line = by_id[ready[0]]
            account = _account(line)
            return None, AuthorizationBlock(
                line_id=ready[0],
                account=account,
                balance_before=_balance(balances, opening, account),
                requested_delta=line.delta,
                reason="该笔过账将使审批余量为负，且其前置更正未过账前没有其他顺序可选",
            )
        line = by_id[chosen]
        account = _account(line)
        balances[account] = _balance(balances, opening, account) + line.delta
        order.append(chosen)
        remaining.remove(chosen)
        for other in remaining:
            deps[other].discard(chosen)
    return order, None


def _backtrack_order(
    by_id: dict[str, Line],
    base_deps: dict[str, set[str]],
    opening: dict[Account, Decimal],
) -> Optional[tuple[str, ...]]:
    import sys

    sys.setrecursionlimit(max(sys.getrecursionlimit(), len(by_id) + 200))
    balances: dict[Account, Decimal] = {}
    order: list[str] = []
    dead_ends: set[frozenset[str]] = set()
    node_budget = 20_000
    visited = 0

    def search(remaining: frozenset[str], deps: dict[str, frozenset[str]]) -> bool:
        nonlocal visited
        if not remaining:
            return True
        visited += 1
        if visited > node_budget or remaining in dead_ends:
            return False
        ready = [line_id for line_id in remaining if not deps[line_id]]
        ready.sort(key=lambda lid: (by_id[lid].delta < 0, lid))
        for line_id in ready:
            line = by_id[line_id]
            account = _account(line)
            before = _balance(balances, opening, account)
            if before + line.delta < 0:
                continue
            balances[account] = before + line.delta
            next_remaining = remaining - {line_id}
            next_deps = {
                lid: (deps[lid] - {line_id}) for lid in next_remaining
            }
            order.append(line_id)
            if search(next_remaining, next_deps):
                return True
            order.pop()
            balances[account] = before
        dead_ends.add(remaining)
        return False

    initial_deps = {line_id: frozenset(dep) for line_id, dep in base_deps.items()}
    if search(frozenset(by_id), initial_deps):
        return tuple(order)
    return None


def _evaluate(
    request: BackfillRequest,
    chosen: tuple[Option, ...],
    opening: dict[Account, Decimal],
) -> Plan:
    lines = _all_lines(request, chosen)
    final_balances: dict[Account, Decimal] = dict(opening)
    for account, delta in _line_deltas(lines).items():
        final_balances[account] = final_balances.get(account, ZERO) + delta
    total_fee = sum((line.fee for line in request.required), ZERO)
    total_fee += sum((option.fee for option in chosen), ZERO)

    violations = tuple(
        AccountViolation(account=account, final_balance=balance, shortfall=-balance)
        for account, balance in sorted(final_balances.items())
        if balance < 0
    )
    if violations:
        return Plan(
            status=PlanStatus.INFEASIBLE,
            request_id=request.request_id,
            total_fee=total_fee,
            posting_sequence=(),
            chosen_options=tuple(option.option_id for option in chosen),
            projected_balances=final_balances,
            violations=violations,
            detail="期末审批余量为负，任何选择都无法成立",
        )
    sequence, block = _find_authorized_order(lines, opening)
    if sequence is None:
        return Plan(
            status=PlanStatus.UNAUTHORIZED,
            request_id=request.request_id,
            total_fee=total_fee,
            posting_sequence=(),
            chosen_options=tuple(option.option_id for option in chosen),
            projected_balances=final_balances,
            blocks=(block,),
            detail="期末余额可满足，但不存在每次过账均经认可的顺序",
        )
    return Plan(
        status=PlanStatus.OK,
        request_id=request.request_id,
        total_fee=total_fee,
        posting_sequence=sequence,
        chosen_options=tuple(option.option_id for option in chosen),
        projected_balances=final_balances,
        detail="期末可满足且存在全程认可的过账顺序",
    )


def _enumerate_choices(groups: tuple[OptionGroup, ...]) -> list[tuple[Option, ...]]:
    """每组可跳过或选其中一个方案，去重后枚举全部组合。"""
    choices: list[tuple[Option, ...]] = [()]
    for group in groups:
        extended: list[tuple[Option, ...]] = []
        for current in choices:
            extended.append(current)
            for option in group.options:
                extended.append(current + (option,))
        choices = extended
    return choices


def plan_backfill(
    request: BackfillRequest, opening_balances: dict[Account, Decimal]
) -> Plan:
    """求费用最低且全程可认可的补账方案。

    方案组按笛卡尔积枚举（更正数量小），先过滤期末不成立者，再在可行集合中
    以总费用最低优先；同费用下选择过账笔数更少的方案。只要存在任何选择使期末
    非负，则整体结论不会是 INFEASIBLE，而是 UNAUTHORIZED。
    """
    best: Optional[Plan] = None
    best_key: Optional[tuple] = None
    fallback: Optional[Plan] = None
    for chosen in _enumerate_choices(request.option_groups):
        candidate = _evaluate(request, chosen, opening_balances)
        if candidate.status is PlanStatus.OK:
            key = (
                candidate.total_fee,
                len(candidate.posting_sequence),
                candidate.chosen_options,
            )
            if best_key is None or key < best_key:
                best, best_key = candidate, key
        elif candidate.status is PlanStatus.UNAUTHORIZED:
            if fallback is None or fallback.status is PlanStatus.INFEASIBLE:
                fallback = candidate
        elif fallback is None:
            fallback = candidate
    if best is not None:
        return best
    return fallback or Plan(
        status=PlanStatus.INFEASIBLE,
        request_id=request.request_id,
        total_fee=sum((line.fee for line in request.required), ZERO),
        posting_sequence=(),
        chosen_options=(),
        projected_balances=dict(opening_balances),
        detail="没有任何可选方案",
    )
