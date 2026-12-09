# coding=utf-8
"""Tests for the opt-in parse evidence ("receipts") machinery.

These pin down the difference between a full log of every check that executed
(including failures and abandoned alternation branches) and the evidence of the
derivation the parser actually adopted.
"""
import tracemalloc
from unittest import TestCase

from parsimonious import Grammar, ParseTrace, TokenGrammar
from parsimonious.exceptions import LeftRecursionError, ParseError
from parsimonious.expressions import Expression
from parsimonious.utils import Token


class TraceSwitchTests(TestCase):
    def test_trace_off_returns_node(self):
        grammar = Grammar('root = "a"')
        result = grammar.parse('a')
        self.assertTrue(hasattr(result, 'expr'))

    def test_trace_on_returns_node_and_trace(self):
        grammar = Grammar('root = "a"')
        node, trace = grammar.parse('a', trace=True)
        self.assertIsInstance(trace, ParseTrace)
        self.assertEqual(node, grammar.parse('a'))
        self.assertEqual(trace.root.name, 'root')

    def test_match_supports_trace_without_full_consumption(self):
        grammar = Grammar('root = "a"')
        node, trace = grammar.match('ab', trace=True)
        self.assertEqual(node.end, 1)
        self.assertEqual(trace.root.consumed, (0, 1))


class RecordTests(TestCase):
    def setUp(self):
        self.grammar = Grammar(r'''
            root   = guard word
            guard  = !"b"
            word   = ~"[a-z]+"
        ''')
        self.node, self.trace = self.grammar.parse('abc', trace=True)

    def test_every_real_check_is_logged_with_position_and_verdict(self):
        records = self.trace.records
        self.assertTrue(all(r.start >= 0 for r in records))
        root = self.trace.find('root')
        self.assertTrue(root.success)
        self.assertEqual(root.consumed, (0, 3))

    def test_lookahead_consumes_nothing(self):
        guard = self.trace.find('guard')
        self.assertEqual(guard.consumed, (0, 0))
        self.assertEqual(guard.end, guard.start)

    def test_ordinary_failure_is_recorded_as_failure(self):
        # The negated inner check genuinely fails, which is what makes the
        # successful negative lookahead hold.
        negated_literal = next(r for r in self.trace.records
                               if r.negative and not r.success)
        self.assertEqual(negated_literal.consumed, (0, 0))
        self.assertIsNone(negated_literal.node)

    def test_named_and_anonymous_records(self):
        self.assertIn('guard', [r.name for r in self.trace.named_records])
        self.assertTrue(any(not r.name for r in self.trace.records))

    def test_leaf_has_no_dependencies(self):
        leaves = [r for r in self.trace.records if not r.children]
        self.assertTrue(leaves)
        self.assertEqual(leaves[0].children, ())

    def test_internal_dependencies_are_recorded(self):
        root = self.trace.find('root')
        child_names = {r.name for r in root.children}
        self.assertEqual(child_names, {'guard', 'word'})


class AbandonedBranchTests(TestCase):
    """The four receipt defects called out in the specification."""

    def setUp(self):
        # ``abandoned`` runs a probe at position 0 and then gives up; the
        # winning branch runs the very same probe at the same position.
        self.grammar = Grammar(r'''
            root      = abandoned / winner
            abandoned = "z" probe
            winner    = probe
            probe     = &"a" "a"
        ''')
        self.node, self.trace = self.grammar.parse('a', trace=True)

    def test_abandoned_checks_stay_out_of_adopted_evidence(self):
        adopted = {r.name for r in self.trace.accepted_records}
        self.assertNotIn('abandoned', adopted)
        # But the abandoned work is still visible in the full log.
        self.assertIn('abandoned',
                      [r.name for r in self.trace.records if r.name])
        self.assertTrue(any(not r.success for r in self.trace.records))

    def test_adopted_evidence_follows_the_real_parse_tree(self):
        adopted = [r.name for r in self.trace.accepted_occurrences() if r.name]
        self.assertEqual(adopted[0], 'root')
        self.assertIn('probe', adopted)

    def test_same_position_second_consult_is_not_dropped(self):
        grammar = Grammar(r'''
            root  = check check "a"
            check = &"a"
        ''')
        _, trace = grammar.parse('a', trace=True)
        occurrences = [r for r in trace.accepted_occurrences()
                       if r.name == 'check']
        # The branch consulted the named check twice at the same position...
        self.assertEqual(len(occurrences), 2)
        # ...but only one real evaluation ever ran; the other was a cache hit.
        real = trace.findall('check')
        self.assertEqual(len(real), 1)
        self.assertEqual(real[0].reused, 1)

    def test_equal_products_keep_distinct_named_and_negation_evidence(self):
        double_negation = Grammar(r'value = !!"a" "a"')
        positive = Grammar(r'value = &"a" "a"')

        node_a, trace_a = double_negation.parse('a', trace=True)
        node_b, trace_b = positive.parse('a', trace=True)

        # The finished values are identical...
        self.assertEqual(node_a.text, node_b.text)
        # ...while the named checks and nested-negation evidence differ.
        self.assertEqual(
            sorted(r.negation_depth for r in trace_a.records),
            [0, 0, 0, 1, 2])
        self.assertEqual(
            sorted(r.negation_depth for r in trace_b.records),
            [0, 0, 0, 0])
        failed_inside = [r for r in trace_a.records if not r.success]
        self.assertEqual(len(failed_inside), 1)
        self.assertTrue(failed_inside[0].negative)


class NegationTests(TestCase):
    def test_negation_depth_flips_inside_lookaheads(self):
        grammar = Grammar(r'''
            root = outer "a"
            outer = !inner
            inner = &"b"
        ''')
        _, trace = grammar.parse('a', trace=True)
        outer = trace.find('outer')
        inner = trace.find('inner')
        self.assertEqual(outer.negation_depth, 0)
        self.assertEqual(inner.negation_depth, 1)
        self.assertTrue(inner.negative)
        # The positive check nested inside the negative one still fails there.
        self.assertFalse(inner.success)

    def test_positive_lookahead_does_not_negate(self):
        grammar = Grammar(r'root = &"a" "a"')
        _, trace = grammar.parse('a', trace=True)
        self.assertFalse(any(r.negative for r in trace.records))

    def test_lookahead_interior_is_expanded_in_adopted_evidence(self):
        grammar = Grammar(r'''
            root  = guard "a"
            guard = !"b"
        ''')
        _, trace = grammar.parse('a', trace=True)
        adopted = trace.accepted_occurrences()
        # The guard node has no parse-tree children, yet its failed inner
        # check must be reachable from the adopted evidence.
        guard = trace.find('guard')
        self.assertIn(guard, adopted)
        interior = guard.children
        self.assertEqual(len(interior), 1)
        self.assertFalse(interior[0].success)
        self.assertTrue(interior[0].negative)


class SemanticsPreservedTests(TestCase):
    def test_traced_tree_equals_untraced_tree(self):
        grammar = Grammar(r'''
            root = (item / other)*
            item = "a" !"b"
            other = "c"
        ''')
        text = 'aac'
        self.assertEqual(grammar.parse(text), grammar.parse(text, trace=True)[0])

    def test_failure_raises_same_parse_error(self):
        grammar = Grammar('only_b = "b"')
        with self.assertRaises(ParseError) as plain:
            grammar.parse('a')
        with self.assertRaises(ParseError) as traced:
            grammar.parse('a', trace=True)
        self.assertEqual(plain.exception.pos, traced.exception.pos)
        self.assertEqual(plain.exception.expr, traced.exception.expr)

    def test_failed_parse_keeps_full_evidence(self):
        grammar = Grammar('seq = "a" "b" "c"')
        evidence = ParseTrace('abx')
        result = grammar['seq'].match_core('abx', 0, evidence.cache,
                                           evidence.error)
        self.assertIsNone(result)
        self.assertFalse(evidence.root.success)
        self.assertTrue(any(r.success for r in evidence.records))
        self.assertTrue(any(not r.success for r in evidence.records))
        self.assertEqual(evidence.accepted_occurrences(), [])

    def test_independent_inputs_do_not_share_evidence(self):
        grammar = Grammar('root = "a"')
        first = grammar.parse('a', trace=True)[1]
        second = grammar.parse('a', trace=True)[1]
        self.assertIsNot(first, second)
        self.assertIsNot(first.cache, second.cache)
        self.assertIsNot(first.records[0], second.records[0])

    def test_left_recursion_still_detected(self):
        grammar = Grammar(r'''
            expression = operator_expression / number_expression
            operator_expression = expression "+" number_expression
            number_expression = ~"[0-9]+"
        ''')
        with self.assertRaises(LeftRecursionError):
            grammar['operator_expression'].parse('1+2', trace=True)

    def test_token_grammar_tracing(self):
        grammar = TokenGrammar('foo = "a" "b"')
        node, trace = grammar.parse([Token('a'), Token('b')], trace=True)
        self.assertEqual(node.end, 2)
        self.assertEqual(trace.find('foo').name, 'foo')

    def test_custom_rule_tracing(self):
        grammar = Grammar(r'''
            bracketed = start digit end
            start = '['
            end = ']'
            real = '6'
        ''', digit=lambda text, pos, cache, error, grammar:
                grammar['real'].match_core(text, pos, cache, error))
        node, trace = grammar.parse('[6]', trace=True)
        self.assertEqual(node.text, '[6]')
        self.assertTrue(trace.find('bracketed').success)

    def test_bytes_grammar_tracing(self):
        grammar = Grammar(r'file = b"\xFF" ~b"[a]*" b"\xFF"')
        node, trace = grammar.parse(b'\xffaa\xff', trace=True)
        self.assertEqual(node.end, 4)
        self.assertEqual(trace.text, b'\xffaa\xff')


def _real_match_call_count(grammar, text):
    """Count genuine ``_uncached_match`` evaluations in a non-traced parse."""
    counter = {'n': 0}
    originals = {}

    def subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)

    for cls in subclasses(Expression):
        if '_uncached_match' in cls.__dict__:
            originals[cls] = cls._uncached_match

            def make(original):
                def wrapper(self, text, pos, cache, error):
                    counter['n'] += 1
                    return original(self, text, pos, cache, error)
                return wrapper

            cls._uncached_match = make(originals[cls])
    try:
        grammar.parse(text)
    finally:
        for cls, original in originals.items():
            cls._uncached_match = original
    return counter['n']


class SharedEvidenceTests(TestCase):
    """Acceptance scale: 100k positions with a heavily shared check."""

    POSITIONS = 100_000
    CONSULTS_PER_POSITION = 12

    def setUp(self):
        # At every position the same zero-width named guard is consulted 12
        # times; 11 of those are packrat hits on the first evaluation.
        self.grammar = Grammar(r'''
            root   = item*
            item   = guard{12} letter
            guard  = &letter
            letter = ~"[a-z]"
        ''')
        self.text = 'a' * self.POSITIONS

    def test_sharing_ratio_and_memory_budget(self):
        untraced_calls = _real_match_call_count(self.grammar, self.text)

        tracemalloc.start()
        try:
            self.grammar.parse(self.text)
            _, plain_peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        tracemalloc.start()
        try:
            _, trace = self.grammar.parse(self.text, trace=True)
            _, traced_peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        # Evidence adds no real grammar evaluations of its own.
        self.assertEqual(trace.match_calls, untraced_calls)

        guards = trace.findall('guard')
        consultations = len(guards) + sum(r.reused for r in guards)
        self.assertEqual(len(guards), self.POSITIONS)
        self.assertEqual(consultations,
                         self.POSITIONS * self.CONSULTS_PER_POSITION)
        # One real evaluation per position instead of twelve: under one tenth
        # of per-position independent checking.
        self.assertLess(len(guards) / consultations, 1 / 10)

        # Extra resident peak attributable purely to the evidence.
        self.assertLess((traced_peak - plain_peak) / 1048576, 64)
