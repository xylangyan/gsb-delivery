"""
On-demand (lazy) decision procedures for finite automata.

The classes of this module avoid determinizing the whole automaton
upfront. The subsets of states needed to answer a query are computed on
the fly and cached, so that creating the automaton and checking a few
short words only visits a small part of the (potentially huge) subset
construction.
"""

from collections import deque
from typing import Any, Iterable, List, Optional

from .epsilon import Epsilon
from .epsilon_nfa import EpsilonNFA
from .finite_automaton import to_symbol
from .symbol import Symbol


class _SubsetConstruction:
    """ On-demand subset construction for a single epsilon NFA

    Only the subsets of states which are actually reached by a query are
    computed, and they are cached so that queries sharing a common prefix
    reuse the previous computations.

    Parameters
    ----------
    enfa : :class:`~pyformlang.finite_automaton.EpsilonNFA`
        The automaton to determinize on demand
    """

    def __init__(self, enfa: EpsilonNFA):
        self._enfa = enfa
        self._start_subset = frozenset(
            enfa.eclose_iterable(enfa.start_states))
        self._steps = {}
        self._known_subsets = {self._start_subset}

    @property
    def enfa(self) -> EpsilonNFA:
        """ The underlying epsilon NFA """
        return self._enfa

    @property
    def start_subset(self) -> frozenset:
        """ The subset of states corresponding to the start state """
        return self._start_subset

    @property
    def number_of_computed_subsets(self) -> int:
        """ The number of subsets of states computed so far """
        return len(self._known_subsets)

    def step(self, subset: frozenset, symbol: Symbol) -> frozenset:
        """ Gives the subset reached from a subset by reading a symbol

        Parameters
        ----------
        subset : frozenset of :class:`~pyformlang.finite_automaton.State`
            The source subset of states
        symbol : :class:`~pyformlang.finite_automaton.Symbol`
            The symbol to read

        Returns
        ----------
        subset : frozenset of :class:`~pyformlang.finite_automaton.State`
            The epsilon closure of the states reached by the symbol
        """
        key = (subset, symbol)
        next_subset = self._steps.get(key)
        if next_subset is None:
            next_states = set()
            for state in subset:
                next_states.update(self._enfa(state, symbol))
            next_subset = frozenset(self._enfa.eclose_iterable(next_states))
            self._steps[key] = next_subset
            self._known_subsets.add(next_subset)
        return next_subset

    def is_accepting(self, subset: frozenset) -> bool:
        """ Checks whether a subset of states contains a final state

        Parameters
        ----------
        subset : frozenset of :class:`~pyformlang.finite_automaton.State`
            The subset of states to check

        Returns
        ----------
        is_accepting : bool
            Whether the subset contains a final state
        """
        return any(state in self._enfa.final_states for state in subset)


class OnDemandEpsilonNFA:
    """ An epsilon NFA decided on demand

    Behaves like the underlying
    :class:`~pyformlang.finite_automaton.EpsilonNFA` for membership
    queries, but only computes the subsets of states which are actually
    visited by the queries instead of determinizing the whole automaton.
    Queries sharing a long common prefix reuse the cached subsets.

    Parameters
    ----------
    enfa : :class:`~pyformlang.finite_automaton.EpsilonNFA`
        The automaton to wrap

    Examples
    --------

    >>> enfa = EpsilonNFA()
    >>> enfa.add_transitions([(0, "abc", 1), (0, "d", 1), \
    (0, "epsilon", 2)])
    >>> enfa.add_start_state(0)
    >>> enfa.add_final_state(1)
    >>> on_demand = OnDemandEpsilonNFA(enfa)
    >>> on_demand.accepts(["abc"])
    True

    >>> on_demand.accepts(["epsilon"])
    False

    """

    def __init__(self, enfa: EpsilonNFA):
        if isinstance(enfa, OnDemandEpsilonNFA):
            enfa = enfa.enfa
        self._subset_construction = _SubsetConstruction(enfa)

    @property
    def enfa(self) -> EpsilonNFA:
        """ The underlying epsilon NFA """
        return self._subset_construction.enfa

    @property
    def symbols(self):
        """ The symbols of the underlying automaton """
        return self.enfa.symbols

    @property
    def number_of_computed_subsets(self) -> int:
        """ The number of subsets of states computed so far """
        return self._subset_construction.number_of_computed_subsets

    def accepts(self, word: Iterable[Any]) -> bool:
        """ Checks whether the automaton accepts a given word

        Parameters
        ----------
        word : iterable of :class:`~pyformlang.finite_automaton.Symbol`
            A sequence of input symbols

        Returns
        ----------
        is_accepted : bool
            Whether the word is accepted or not
        """
        word = [to_symbol(x) for x in word]
        subset = self._subset_construction.start_subset
        for symbol in word:
            if symbol == Epsilon():
                continue
            subset = self._subset_construction.step(subset, symbol)
        return self._subset_construction.is_accepting(subset)

    def get_difference(self, other: Any) -> "OnDemandDifference":
        """ Computes the on-demand difference with another automaton

        Equivalent to:

          >>> automaton0 - automaton1

        Parameters
        ----------
        other : :class:`~pyformlang.finite_automaton.EpsilonNFA` or \
        :class:`~pyformlang.finite_automaton.OnDemandEpsilonNFA`
            The other automaton

        Returns
        ---------
        difference : \
        :class:`~pyformlang.finite_automaton.OnDemandDifference`
            The on-demand difference of the two automata
        """
        return OnDemandDifference(self, other)

    def __sub__(self, other):
        """ Computes the on-demand difference with another automaton

        Parameters
        ----------
        other : :class:`~pyformlang.finite_automaton.EpsilonNFA` or \
        :class:`~pyformlang.finite_automaton.OnDemandEpsilonNFA`
            The other automaton

        Returns
        ---------
        difference : \
        :class:`~pyformlang.finite_automaton.OnDemandDifference`
            The on-demand difference of the two automata
        """
        return self.get_difference(other)


class OnDemandDifference:
    """ The difference of two automata, decided on demand

    Represents the words accepted by the left automaton and rejected by
    the right automaton. Neither automaton is determinized upfront: the
    pairs of subsets of states are computed only when a query needs them.
    The legal alphabet is the union of the alphabets of both automata, so
    symbols registered on a single side are handled through the rejection
    semantics of the other side.

    Parameters
    ----------
    left : :class:`~pyformlang.finite_automaton.EpsilonNFA` or \
    :class:`~pyformlang.finite_automaton.OnDemandEpsilonNFA`
        The automaton whose accepted words are kept
    right : :class:`~pyformlang.finite_automaton.EpsilonNFA` or \
    :class:`~pyformlang.finite_automaton.OnDemandEpsilonNFA`
        The automaton whose accepted words are removed
    """

    def __init__(self, left: Any, right: Any):
        if isinstance(left, OnDemandEpsilonNFA):
            left = left.enfa
        if isinstance(right, OnDemandEpsilonNFA):
            right = right.enfa
        self._left = _SubsetConstruction(left)
        self._right = _SubsetConstruction(right)

    @property
    def symbols(self):
        """ The legal alphabet: the union of both alphabets """
        return self._left.enfa.symbols.union(self._right.enfa.symbols)

    @property
    def number_of_computed_subsets(self) -> int:
        """ The number of subsets computed so far, on both sides """
        return self._left.number_of_computed_subsets + \
            self._right.number_of_computed_subsets

    def _is_witness_pair(self, left_subset: frozenset,
                         right_subset: frozenset) -> bool:
        """ Checks whether a pair of subsets accepts the difference """
        return self._left.is_accepting(left_subset) \
            and not self._right.is_accepting(right_subset)

    def accepts(self, word: Iterable[Any]) -> bool:
        """ Checks whether the difference accepts a given word

        The word must be accepted by the left automaton and rejected by
        the right automaton.

        Parameters
        ----------
        word : iterable of :class:`~pyformlang.finite_automaton.Symbol`
            A sequence of input symbols

        Returns
        ----------
        is_accepted : bool
            Whether the word is accepted or not
        """
        word = [to_symbol(x) for x in word]
        left_subset = self._left.start_subset
        right_subset = self._right.start_subset
        for symbol in word:
            if symbol == Epsilon():
                continue
            left_subset = self._left.step(left_subset, symbol)
            right_subset = self._right.step(right_subset, symbol)
        return self._is_witness_pair(left_subset, right_subset)

    def _ordered_alphabet(self, symbols_order: Optional[Iterable[Any]]) \
            -> List[Symbol]:
        """ Gives the legal alphabet following the given lexicographic \
        order

        Symbols of the given order come first, in that order; the
        remaining legal symbols are appended, sorted by their value.
        """
        alphabet = self.symbols
        if symbols_order is None:
            return sorted(alphabet, key=lambda x: str(x.value))
        ordered = [to_symbol(symbol) for symbol in symbols_order]
        result = [symbol for symbol in ordered if symbol in alphabet]
        result += sorted((symbol for symbol in alphabet
                          if symbol not in ordered),
                         key=lambda x: str(x.value))
        return result

    def get_shortest_witness(self, symbols_order: Iterable[Any] = None) \
            -> Optional[List[Symbol]]:
        """ Finds the shortest word accepted by the difference

        Among the shortest words, the first one in the lexicographic
        order induced by the given order of symbols is returned. The
        search explores the pairs of subsets of states by increasing word
        length and terminates even when the difference is empty.

        Parameters
        ----------
        symbols_order : iterable of \
        :class:`~pyformlang.finite_automaton.Symbol`, optional
            The order of the symbols defining the lexicographic order

        Returns
        ----------
        witness : list of :class:`~pyformlang.finite_automaton.Symbol` \
        or None
            The shortest accepted word, or None if the difference is empty
        """
        alphabet = self._ordered_alphabet(symbols_order)
        start_pair = (self._left.start_subset, self._right.start_subset)
        if self._is_witness_pair(*start_pair):
            return []
        visited = {start_pair}
        to_process = deque([(start_pair, [])])
        while to_process:
            (left_subset, right_subset), word = to_process.popleft()
            for symbol in alphabet:
                next_pair = (self._left.step(left_subset, symbol),
                             self._right.step(right_subset, symbol))
                if next_pair in visited:
                    continue
                visited.add(next_pair)
                next_word = word + [symbol]
                if self._is_witness_pair(*next_pair):
                    return next_word
                to_process.append((next_pair, next_word))
        return None
