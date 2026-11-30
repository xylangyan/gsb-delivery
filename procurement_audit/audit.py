"""迁移审计主流程。

判定规则（数据组只关心命中哪些采购单）：

* EQUIVALENT（可迁）：旧串的全部解释在允许业务域内命中同一批单；
* DIVERGENT（不可迁）：存在解释命中不同的单，给出一条可区分的原条件范围
  和一张订单/域内反例；
* PENDING_REVIEW（待核）：域约束或订单数据不足以决定某段，保留人工核验。

解释按布尔语义归并，长串不会为每棵重复括号树生成记录。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from lark import Token, Tree

from .ambiguity import (
    AmbiguitySpan,
    Interpretation,
    _eval,
    _expand,
    _root_form,
    ambiguous_spans,
    build_ambiguous_parser,
    interpretations_of,
)
from .domain import Domain
from .grammar import parse_canonical, parse_legacy_standard


class Verdict(str, Enum):
    EQUIVALENT = "EQUIVALENT"          # 批准域内所有解释取数一致，可以迁移
    DIVERGENT = "DIVERGENT"            # 解释之间命中不同，禁止迁移
    PENDING_REVIEW = "PENDING_REVIEW"  # 域约束不足，保留待核


@dataclass
class InterpretationResult:
    paren_form: str
    domain_hit_rows: set
    order_hits: set
    raw_tree_count: int


@dataclass
class Witness:
    """能区分两种解释的订单与原条件词范围。"""

    order_id: str
    order_values: dict
    distinguishing_span: AmbiguitySpan
    span_results: dict[str, bool]
    source: str  # "order" 表示真实采购单，"domain" 表示域内反例


@dataclass
class AuditReport:
    text: str
    verdict: Verdict
    interpretations: list[InterpretationResult]
    canonical_form: str
    syntactically_ambiguous: bool
    ambiguous_spans: list[AmbiguitySpan]
    witness: Witness | None = None
    pending_order_ids: set = field(default_factory=set)
    notes: list[str] = field(default_factory=list)

    @property
    def migratable(self) -> bool:
        return self.verdict is Verdict.EQUIVALENT


def _row_key(assignment: dict) -> tuple:
    return tuple(sorted(assignment.items()))


def _eval_on_domain(tree: Tree, domain: Domain) -> set:
    hit_rows = set()
    for assignment in domain.assignments():
        if _eval(tree, dict(assignment)) is True:
            hit_rows.add(_row_key(assignment))
    return hit_rows


def _eval_on_orders(tree: Tree, orders: list[dict]) -> tuple[set, set]:
    hits, unknown = set(), set()
    variables = sorted(
        {
            token.value
            for token in tree.scan_values(lambda v: isinstance(v, Token))
            if token.type == "COND"
        }
    )
    for order in orders:
        env = {name: order.get(name) for name in variables}
        result = _eval(tree, env)
        if result is None:
            unknown.add(order["id"])
        elif result is True:
            hits.add(order["id"])
    return hits, unknown


def _distinguishing_span(
    text: str, env: dict
) -> tuple[AmbiguitySpan, dict] | None:
    """在所有歧义范围里找最小的、其两种括法在 env 下求值不同的范围。"""
    candidates = []
    for span in ambiguous_spans(text):
        sub_tree = build_ambiguous_parser().parse(span.text)
        alternatives = _expand(sub_tree)
        values = {_root_form(alt): _eval(alt, dict(env)) for alt in alternatives}
        if len(set(values.values())) > 1:
            candidates.append((span.end - span.start, span, values))
    if not candidates:
        return None
    _, span, values = min(candidates, key=lambda item: item[0])
    return AmbiguitySpan(span.start, span.end, span.text, sorted(values)), values


def audit_condition(text: str, domain: Domain, orders: list[dict]) -> AuditReport:
    interps: list[Interpretation] = interpretations_of(text)
    spans = ambiguous_spans(text)

    results: list[InterpretationResult] = []
    pending: set = set()
    for interp in interps:
        domain_hits = _eval_on_domain(interp.tree, domain)
        order_hits, unknown_orders = _eval_on_orders(interp.tree, orders)
        pending |= unknown_orders
        results.append(
            InterpretationResult(
                paren_form=interp.paren_form,
                domain_hit_rows=domain_hits,
                order_hits=order_hits,
                raw_tree_count=interp.raw_tree_count,
            )
        )

    canonical_form = _root_form(parse_canonical(text))
    legacy_standard_form = _root_form(parse_legacy_standard(text))
    notes = []
    if canonical_form == legacy_standard_form:
        notes.append("标准规则选树：旧语法默认消歧与新词法选出同一棵树，既有调用不变。")

    domain_sets = [result.domain_hit_rows for result in results]
    order_sets = [result.order_hits for result in results]
    domain_equivalent = len({frozenset(s) for s in domain_sets}) == 1
    order_equivalent = len({frozenset(s) for s in order_sets}) == 1

    witness = None
    if not domain_equivalent:
        witness = _build_witness(text, results, domain, orders)

    if pending:
        verdict = Verdict.PENDING_REVIEW
        notes.append(
            f"订单 {sorted(pending)} 缺少条件取值，域约束不足以决定对应片段，保留待核。"
        )
    elif domain_equivalent and order_equivalent:
        verdict = Verdict.EQUIVALENT
        if len(interps) > 1:
            notes.append(
                "批准域内各解释取数等价，可迁移；但原语法仍存在另一种括法，"
                "新词法按 and 优先于 or 固定解释。"
            )
    else:
        verdict = Verdict.DIVERGENT

    return AuditReport(
        text=text,
        verdict=verdict,
        interpretations=results,
        canonical_form=canonical_form,
        syntactically_ambiguous=len(interps) > 1,
        ambiguous_spans=spans,
        witness=witness,
        pending_order_ids=pending,
        notes=notes,
    )


def _build_witness(
    text: str,
    results: list[InterpretationResult],
    domain: Domain,
    orders: list[dict],
) -> Witness | None:
    first = results[0]
    second = next(
        item for item in results[1:] if item.domain_hit_rows != first.domain_hit_rows
    )
    differing_rows = sorted(first.domain_hit_rows ^ second.domain_hit_rows)

    matched = None
    witness_assignment = None
    for row in differing_rows:
        env = dict(row)
        candidate = next(
            (
                order
                for order in orders
                if all(order.get(name) == value for name, value in env.items())
            ),
            None,
        )
        if candidate is not None:
            matched = candidate
            witness_assignment = env
            break
    if witness_assignment is None:
        witness_assignment = dict(differing_rows[0])

    env = dict(witness_assignment)
    span_info = _distinguishing_span(text, env)
    if span_info is None:
        return None
    span, span_results = span_info

    if matched is not None:
        return Witness(
            order_id=matched["id"],
            order_values={k: matched.get(k) for k in domain.variables},
            distinguishing_span=span,
            span_results=span_results,
            source="order",
        )

    synthetic_id = "DOMAIN-WITNESS(no-matching-order)"
    return Witness(
        order_id=synthetic_id,
        order_values=env,
        distinguishing_span=span,
        span_results=span_results,
        source="domain",
    )
