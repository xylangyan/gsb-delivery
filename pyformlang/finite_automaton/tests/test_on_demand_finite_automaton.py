"""
Tests for the on-demand finite automata
"""
import itertools

from pyformlang.finite_automaton import (EpsilonNFA, State, Symbol, Epsilon,
                                         OnDemandEpsilonNFA,
                                         OnDemandDifference)


class TestOnDemandEpsilonNFA:
    """ Tests the on-demand decision of finite automata """

    # pylint: disable=missing-function-docstring, too-many-locals

    def test_accepts_matches_original(self):
        """ The on-demand accepts follows the original acceptance """
        right = get_split_branches_enfa()
        on_demand = right.to_on_demand()
        alphabet = [Symbol("a"), Symbol("b"), Symbol("c")]
        for length in range(4):
            for word in itertools.product(alphabet, repeat=length):
                assert on_demand.accepts(word) == right.accepts(word)

    def test_shared_long_prefixes(self):
        """ Queries sharing a long common prefix reuse the cached subsets """
        enfa = EpsilonNFA()
        n_states = 12
        states = [State(i) for i in range(n_states)]
        enfa.add_start_state(states[0])
        for i in range(n_states - 1):
            enfa.add_transition(states[i], Symbol("a"), states[i + 1])
        enfa.add_transition(states[-1], Symbol("b"), states[-1])
        enfa.add_final_state(states[-1])
        on_demand = enfa.to_on_demand()
        # Only the start subset is computed at creation
        assert on_demand.number_of_computed_subsets == 1
        common_prefix = [Symbol("a")] * (n_states - 1)
        word_b = common_prefix + [Symbol("b")]
        assert on_demand.accepts(word_b)
        # The common prefix computed one subset per symbol, plus the start
        assert on_demand.number_of_computed_subsets == n_states
        # A query sharing the long common prefix only computes the subsets
        # of its own suffix
        word_c = common_prefix + [Symbol("c")]
        assert not on_demand.accepts(word_c)
        assert on_demand.number_of_computed_subsets == n_states + 1
        word_d = common_prefix + [Symbol("d")]
        assert not on_demand.accepts(word_d)
        assert on_demand.number_of_computed_subsets == n_states + 1
        assert on_demand.accepts(word_b) == enfa.accepts(word_b)
        assert on_demand.accepts(word_c) == enfa.accepts(word_c)
        assert on_demand.accepts(word_d) == enfa.accepts(word_d)

    def test_large_automaton_not_determinized_upfront(self):
        """ A large automaton is not fully determinized for short queries """
        n_branches = 24
        right = EpsilonNFA()
        start = State("start")
        right.add_start_state(start)
        symbols = [Symbol("s" + str(i)) for i in range(n_branches)]
        for i in range(n_branches):
            branch = State("branch" + str(i))
            final = State("final" + str(i))
            right.add_transition(start, Epsilon(), branch)
            for symbol in symbols:
                right.add_transition(branch, symbol, branch)
            right.add_transition(branch, symbols[i], final)
            right.add_final_state(final)
        on_demand = OnDemandEpsilonNFA(right)
        # Creation does not explore the subsets
        assert on_demand.number_of_computed_subsets == 1
        queries = [[symbols[0]],
                   [symbols[0], symbols[1]],
                   [symbols[0], symbols[1], symbols[2]],
                   [symbols[5], symbols[5]]]
        for word in queries:
            assert on_demand.accepts(word) == right.accepts(word)
        # The full subset construction would reach 2 ** 24 subsets; the
        # short queries only visit a handful of them
        assert on_demand.number_of_computed_subsets <= len(queries) + 3

    def test_difference_small_example(self):
        """ The on-demand difference accepts b and c, and reports b first """
        left = EpsilonNFA()
        state0 = State("s0")
        state1 = State("s1")
        left.add_start_state(state0)
        left.add_final_state(state1)
        for symb in ("a", "b", "c"):
            left.add_transition(state0, Symbol(symb), state1)
        right = get_split_branches_enfa()
        difference = left.to_on_demand() - right
        assert isinstance(difference, OnDemandDifference)
        assert not difference.accepts([Symbol("a")])
        assert difference.accepts([Symbol("b")])
        assert difference.accepts([Symbol("c")])
        assert not difference.accepts([])
        # The legal alphabet is extended dynamically with the left-only
        # symbol "c"
        assert difference.symbols == {Symbol("a"), Symbol("b"), Symbol("c")}
        witness = difference.get_shortest_witness(
            [Symbol("a"), Symbol("b"), Symbol("c")])
        assert witness == [Symbol("b")]
        # The witness is checked with the original acceptance interface
        assert left.accepts(witness)
        assert not right.accepts(witness)
        # The rejection ground of "a" is its acceptance by the right side
        assert right.accepts([Symbol("a")])

    def test_difference_empty_word_not_signed_surviving(self):
        """ The empty word is not a witness when the right automaton \
        reaches a final state through epsilon transitions """
        left = EpsilonNFA()
        state0 = State("l0")
        left.add_start_state(state0)
        left.add_final_state(state0)
        right = EpsilonNFA()
        state1 = State("r0")
        state2 = State("r1")
        right.add_start_state(state1)
        right.add_transition(state1, Epsilon(), state2)
        right.add_final_state(state2)
        difference = left.to_on_demand().get_difference(right)
        assert left.accepts([])
        assert right.accepts([])
        assert not difference.accepts([])
        assert difference.get_shortest_witness() is None

    def test_difference_no_witness_terminates(self):
        """ A difference without any witness terminates with a conclusion """
        left = EpsilonNFA()
        state0 = State("l0")
        state1 = State("l1")
        left.add_start_state(state0)
        left.add_final_state(state1)
        left.add_transition(state0, Symbol("a"), state1)
        right = EpsilonNFA()
        state2 = State("r0")
        state3 = State("r1")
        right.add_start_state(state2)
        right.add_final_state(state3)
        right.add_transition(state2, Symbol("a"), state3)
        right.add_transition(state2, Symbol("b"), state3)
        difference = left.to_on_demand() - right
        assert difference.accepts([Symbol("b")]) is False
        assert difference.get_shortest_witness([Symbol("a"),
                                                Symbol("b")]) is None

    def test_difference_large_right_automaton(self):
        """ The difference of a large automaton is decided on demand """
        n_branches = 24
        right = EpsilonNFA()
        start = State("start")
        right.add_start_state(start)
        left_symbols = [Symbol("s0"), Symbol("s1")]
        right_symbols = [Symbol("s" + str(i))
                         for i in range(2, 2 + n_branches)]
        for i, symbol_i in enumerate(right_symbols):
            branch = State("branch" + str(i))
            final = State("final" + str(i))
            right.add_transition(start, Epsilon(), branch)
            for symbol in right_symbols:
                right.add_transition(branch, symbol, branch)
            right.add_transition(branch, symbol_i, final)
            right.add_final_state(final)
        # The left automaton accepts the words over {s0, s1} of length 2
        left = EpsilonNFA()
        states = [State("l" + str(i)) for i in range(3)]
        left.add_start_state(states[0])
        left.add_final_state(states[2])
        for symbol in left_symbols:
            left.add_transition(states[0], symbol, states[1])
            left.add_transition(states[1], symbol, states[2])
        difference = left.to_on_demand() - right
        # Creation and short queries do not determinize the right automaton
        assert difference.number_of_computed_subsets <= 4
        word = [Symbol("s0"), Symbol("s1")]
        assert difference.accepts(word) == \
            (left.accepts(word) and not right.accepts(word))
        assert difference.number_of_computed_subsets <= 8
        witness = difference.get_shortest_witness(
            left_symbols + right_symbols)
        assert witness == [Symbol("s0"), Symbol("s0")]
        assert left.accepts(witness)
        assert not right.accepts(witness)

    def test_witness_respects_given_order(self):
        """ The witness is the first one in the given lexicographic order """
        left = EpsilonNFA()
        state0 = State("s0")
        state1 = State("s1")
        left.add_start_state(state0)
        left.add_final_state(state1)
        for symb in ("a", "b"):
            left.add_transition(state0, Symbol(symb), state1)
        right = get_split_branches_enfa()
        difference = OnDemandDifference(left, right)
        assert difference.get_shortest_witness(
            [Symbol("a"), Symbol("b")]) == [Symbol("b")]
        assert difference.get_shortest_witness(
            [Symbol("b"), Symbol("a")]) == [Symbol("b")]
        assert difference.get_shortest_witness() == [Symbol("b")]


def get_split_branches_enfa():
    """ Gives an ENFA which splits from the start state into two branches
    through epsilon transitions. Reading "a" can reach a final state as
    well as a non-final state. "b" is registered but labels no edge.
    Accepts a
    """
    enfa = EpsilonNFA()
    states = [State(i) for i in range(5)]
    enfa.add_start_state(states[0])
    enfa.add_transition(states[0], Epsilon(), states[1])
    enfa.add_transition(states[0], Epsilon(), states[2])
    enfa.add_transition(states[1], Symbol("a"), states[3])
    enfa.add_transition(states[2], Symbol("a"), states[4])
    enfa.add_final_state(states[3])
    enfa.add_symbol(Symbol("b"))
    return enfa
