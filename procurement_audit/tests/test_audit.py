"""procurement_audit 的行为测试，可直接用 pytest 运行。"""

from lark import Token

from procurement_audit.ambiguity import (
    ambiguous_spans,
    interpretations_of,
)
from procurement_audit.audit import Verdict, audit_condition
from procurement_audit.domain import Domain
from procurement_audit.grammar import parse_canonical, parse_legacy_standard

AMBIG = "A or B and C"
LONG = "A and B and C or A and B and D or A and B and E"

ORDERS = [
    {"id": "PO-1001", "A": True, "B": False, "C": False},
    {"id": "PO-1002", "A": False, "B": True, "C": True},
    {"id": "PO-1003", "A": False, "B": False, "C": True},
    {"id": "PO-1004", "A": True, "B": True, "C": True},
]


def test_legacy_grammar_has_two_interpretations():
    interps = interpretations_of(AMBIG)
    assert len(interps) == 2
    forms = {item.paren_form for item in interps}
    assert forms == {"A or (B and C)", "(A or B) and C"}


def test_truth_difference_when_a_true_c_false():
    interps = {item.paren_form: item for item in interpretations_of(AMBIG)}
    env = {"A": True, "B": False, "C": False}
    from procurement_audit.ambiguity import _eval

    assert _eval(interps["A or (B and C)"].tree, dict(env)) is True
    assert _eval(interps["(A or B) and C"].tree, dict(env)) is False


def test_divergent_report_gives_witness_order_and_span():
    report = audit_condition(AMBIG, Domain.unrestricted(("A", "B", "C")), ORDERS)
    assert report.verdict is Verdict.DIVERGENT
    assert not report.migratable
    hit_sets = {frozenset(item.order_hits) for item in report.interpretations}
    assert len(hit_sets) == 2
    assert report.witness is not None
    assert report.witness.order_id == "PO-1001"
    span = report.witness.distinguishing_span
    assert (span.start, span.end) == (0, 12)
    assert span.text == AMBIG
    assert set(report.witness.span_results.values()) == {True, False}


def test_c_always_true_domain_is_equivalent_but_still_ambiguous():
    domain = Domain.unrestricted(("A", "B", "C")).restricted(C=True)
    orders = [order for order in ORDERS if order["C"] is True]
    report = audit_condition(AMBIG, domain, orders)
    assert report.verdict is Verdict.EQUIVALENT
    assert report.migratable
    assert report.syntactically_ambiguous is True
    hit_sets = {frozenset(item.order_hits) for item in report.interpretations}
    assert len(hit_sets) == 1
    assert hit_sets.pop() == {"PO-1002", "PO-1004"}


def test_standard_tree_selection_matches_canonical_grammar():
    from procurement_audit.ambiguity import _root_form

    assert _root_form(parse_legacy_standard(AMBIG)) == _root_form(parse_canonical(AMBIG))
    assert _root_form(parse_canonical(AMBIG)) == "A or (B and C)"


def test_long_string_groups_by_semantics_not_per_tree():
    interps = interpretations_of(LONG)
    raw_total = sum(item.raw_tree_count for item in interps)
    assert raw_total == 1430          # Catalan C_8
    assert len(interps) == 4          # 仅 4 种互异布尔函数
    signatures = {item.truth_signature for item in interps}
    assert len(signatures) == 4


def test_long_string_diverges_with_real_order_witness():
    long_vars = ("A", "B", "C", "D", "E")
    orders = [
        {"id": "PO-2001", "A": True, "B": True, "C": True, "D": False, "E": False},
        {"id": "PO-2002", "A": True, "B": True, "C": False, "D": True, "E": False},
        {"id": "PO-2003", "A": True, "B": True, "C": False, "D": False, "E": True},
        {"id": "PO-2004", "A": False, "B": True, "C": True, "D": True, "E": True},
        {"id": "PO-2005", "A": True, "B": False, "C": True, "D": True, "E": True},
    ]
    report = audit_condition(LONG, Domain.unrestricted(long_vars), orders)
    assert report.verdict is Verdict.DIVERGENT
    assert report.witness is not None
    assert report.witness.source == "order"
    assert len({frozenset(i.order_hits) for i in report.interpretations}) > 1


def test_missing_condition_value_is_pending_not_guessed():
    orders = [
        {"id": "PO-3001", "A": True, "B": False},
        {"id": "PO-3002", "A": False, "B": True, "C": True},
    ]
    report = audit_condition(AMBIG, Domain.unrestricted(("A", "B", "C")), orders)
    assert report.verdict is Verdict.PENDING_REVIEW
    assert report.pending_order_ids == {"PO-3001"}


def test_ambiguous_spans_are_original_text_ranges():
    spans = ambiguous_spans(AMBIG)
    assert len(spans) == 1
    span = spans[0]
    assert (span.start, span.end) == (0, 12)
    assert span.text == AMBIG
    assert set(span.paren_options) == {"A or (B and C)", "(A or B) and C"}
    tokens = list(spans[0].__dict__.keys())
    assert "text" in tokens


def test_only_condition_terminals_count_as_variables():
    tree = parse_canonical(AMBIG)
    conds = {
        token.value
        for token in tree.scan_values(lambda v: isinstance(v, Token))
        if token.type == "COND"
    }
    assert conds == {"A", "B", "C"}


def test_domain_restriction_filters_assignments():
    domain = Domain.unrestricted(("A", "B")).restricted(A=True)
    assert all(row["A"] is True for row in domain.assignments())
    assert len(domain.assignments()) == 2
    assert domain.is_constant_true("A")
