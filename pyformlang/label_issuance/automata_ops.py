"""Relabeling, archived verdict checks and shortest difference words."""

from __future__ import annotations

from collections import deque
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from pyformlang.finite_automaton import EpsilonNFA, Epsilon, Symbol

from .model import (EPSILON_TARGET, DifferenceWord, VerdictArchive,
                    VerdictRecord, symbol_key)


def rewrite_word(word: Sequence[Any],
                 replacement_map: Mapping[str, Any]) -> List[Any]:
    """ Rewrite a word (sequence of symbols) through an approved map.

    ``replacement_map`` maps exact original symbol values to either a new
    symbol value or the :data:`EPSILON_TARGET` sentinel (the symbol is
    consumed by an empty move and therefore dropped from the word).  Symbols
    outside the approved scope are returned unchanged.
    """
    rewritten: List[Any] = []
    for element in word:
        key = symbol_key(element)
        replacement = replacement_map.get(key) if isinstance(key, str) \
            else replacement_map.get(key)
        if replacement is None:
            rewritten.append(element)
            continue
        target = replacement.resolved_target() if hasattr(
            replacement, "resolved_target") else replacement
        if target == EPSILON_TARGET:
            continue
        rewritten.append(target)
    return rewritten


def _map_symbol(symbol: Symbol, replacement_map: Mapping[str, Any]) -> Symbol:
    if isinstance(symbol, Epsilon):
        return Epsilon()
    key = symbol.value
    replacement = replacement_map.get(key)
    if replacement is None:
        return symbol
    target = replacement.resolved_target() if hasattr(
        replacement, "resolved_target") else replacement
    if target == EPSILON_TARGET:
        return Epsilon()
    if isinstance(target, Symbol):
        return target
    return Symbol(target)


def rewrite_automaton(automaton: EpsilonNFA,
                      replacement_map: Mapping[str, Any]) -> EpsilonNFA:
    """ Return a copy of ``automaton`` with every label rewritten.

    Epsilon transitions stay epsilon transitions unless an approved
    replacement explicitly maps their source... epsilon edges carry no
    original literal symbol and are never rewritten by a symbol map.
    """
    rewritten = EpsilonNFA()
    for start in automaton.start_states:
        rewritten.add_start_state(start.value)
    for final in automaton.final_states:
        rewritten.add_final_state(final.value)
    for source, symbol, target in automaton._transition_function.get_edges():
        new_symbol = _map_symbol(symbol, replacement_map)
        rewritten.add_transition(source.value, new_symbol, target.value)
    return rewritten


def evaluate_verdicts(old_automata: Mapping[str, EpsilonNFA],
                      archive: VerdictArchive,
                      replacement_map: Optional[Mapping[str, Any]] = None,
                      new_automata: Optional[Mapping[str, EpsilonNFA]] = None
                      ) -> Dict[str, Any]:
    """ Compare archived old-port verdicts with the new reading port.

    For each :class:`VerdictRecord` the archived decision is the expected
    one.  The authoritative old automaton is replayed on the original word
    (its acceptance must reproduce the archive), and the new port is replayed
    on the rewritten word when a replacement map is supplied.  When
    ``new_automata`` is given it is used instead of rewriting on the fly.
    """
    replacement_map = replacement_map or {}
    rows: List[Dict[str, Any]] = []
    all_consistent = True
    for record in archive.records:
        old_aut = old_automata[record.graph]
        old_word = list(record.word)
        old_reproduced = bool(old_aut.accepts(old_word)) == record.accepted
        new_word = rewrite_word(old_word, replacement_map)
        if new_automata is not None:
            new_aut = new_automata[record.graph]
        else:
            new_aut = rewrite_automaton(old_aut, replacement_map)
        new_accepted = bool(new_aut.accepts(new_word))
        agrees = new_accepted == record.accepted
        all_consistent = all_consistent and old_reproduced and agrees
        rows.append({
            "graph": record.graph,
            "word": [symbol_key(item) for item in record.word],
            "rewritten_word": [symbol_key(item) for item in new_word],
            "archived_accepted": record.accepted,
            "old_port_reproduces_archive": old_reproduced,
            "new_port_accepted": new_accepted,
            "agrees": agrees,
            "note": record.note,
        })
    return {"ok": all_consistent, "records": rows,
            "mismatches": [row for row in rows if not row["agrees"]
                          or not row["old_port_reproduces_archive"]]}


class BehavioralGate:
    """ Feasibility gate built from archived verdicts and old graphs.

    The gate is callable with a replacement map and returns the
    :func:`evaluate_verdicts` report; the optimizer only needs the ``ok``
    flag.
    """

    def __init__(self, old_automata: Mapping[str, EpsilonNFA],
                 archive: VerdictArchive):
        self._old_automata = old_automata
        self._archive = archive

    def __call__(self, replacement_map: Mapping[str, Any]) -> Dict[str, Any]:
        return evaluate_verdicts(self._old_automata, self._archive,
                                 replacement_map)

    def passes(self, replacement_map: Mapping[str, Any]) -> bool:
        return bool(self(replacement_map)["ok"])


def _config_accepts(closure: frozenset, automaton: EpsilonNFA) -> bool:
    return any(automaton.is_final_state(state) for state in closure)


def _step_config(config: Tuple[frozenset, frozenset],
                 old_aut: EpsilonNFA,
                 new_aut: EpsilonNFA,
                 symbol_key_value: Any,
                 alignment: Optional[Mapping[Any, Any]]) -> Tuple[frozenset,
                                                                 frozenset]:
    old_closure, new_closure = config
    old_next = old_aut._get_next_states_iterable(
        old_closure, Symbol(symbol_key_value))
    old_next_closure = frozenset(
        old_aut.eclose_iterable(old_next))
    new_key = alignment.get(symbol_key_value, symbol_key_value) \
        if alignment else symbol_key_value
    if new_key == EPSILON_TARGET:
        new_next = new_aut.eclose_iterable(new_closure)
    else:
        new_next = new_aut._get_next_states_iterable(
            new_closure, Symbol(new_key))
    new_next_closure = frozenset(
        new_aut.eclose_iterable(new_next))
    return old_next_closure, new_next_closure


def find_shortest_difference_words(
        old_aut: EpsilonNFA,
        new_aut: EpsilonNFA,
        *,
        alphabet: Optional[Sequence[Any]] = None,
        alignment: Optional[Mapping[Any, Any]] = None,
        max_words: int = 10,
        max_depth: Optional[int] = None,
        include_empty: bool = True
        ) -> List[DifferenceWord]:
    """ BFS for the shortest symbol-count words with differing acceptance.

    The search runs over the product of the two epsilon-closed state sets, so
    cycles (including long cycles) are handled and the returned words are
    shortest by number of consumed symbols (epsilon moves cost zero symbols).
    Words are returned in original/old-port symbol coordinates.  When
    ``include_empty`` is false the zero-symbol word ``[]`` is ignored, which
    yields the shortest non-empty difference word.
    """
    if alphabet is None:
        alphabet = []
        seen = set()
        for automaton in (old_aut, new_aut):
            for symbol in automaton.symbols:
                value = symbol.value
                if value not in seen:
                    seen.add(value)
                    alphabet.append(value)
    alphabet = list(alphabet)

    start_old = frozenset(
        old_aut.eclose_iterable(old_aut.start_states))
    start_new = frozenset(
        new_aut.eclose_iterable(new_aut.start_states))
    start_config = (start_old, start_new)

    queue = deque([(start_config, ())])
    visited = {start_config}
    depth = 0
    while queue:
        level_size = len(queue)
        level_mismatches: List[DifferenceWord] = []
        for _ in range(level_size):
            config, word = queue.popleft()
            old_accepted = _config_accepts(config[0], old_aut)
            new_accepted = _config_accepts(config[1], new_aut)
            if old_accepted != new_accepted:
                if include_empty or len(word) > 0:
                    level_mismatches.append(DifferenceWord(
                        word=list(word),
                        symbol_count=len(word),
                        old_accepted=old_accepted,
                        new_accepted=new_accepted,
                        replay={"old_graph": None, "new_graph": None}))
            if max_depth is not None and depth >= max_depth:
                continue
            for symbol_value in alphabet:
                next_config = _step_config(
                    config, old_aut, new_aut, symbol_value, alignment)
                if next_config not in visited:
                    visited.add(next_config)
                    queue.append((next_config, word + (symbol_value,)))
        if level_mismatches:
            unique: Dict[Tuple[Any, ...], DifferenceWord] = {}
            for diff in level_mismatches:
                key = tuple(diff.word)
                unique.setdefault(key, diff)
            return list(unique.values())[:max_words]
        depth += 1
        if max_depth is not None and depth > max_depth:
            break
    return []


def recheck_difference(old_aut: EpsilonNFA,
                       new_aut: EpsilonNFA,
                       word: Sequence[Any],
                       replacement_map: Optional[Mapping[str, Any]] = None
                       ) -> Dict[str, Any]:
    """ Replay one difference word against both ports and report verdicts. """
    old_word = list(word)
    new_word = rewrite_word(old_word, replacement_map or {})
    old_accepted = bool(old_aut.accepts(old_word))
    new_accepted = bool(new_aut.accepts(new_word))
    return {
        "word": [symbol_key(item) for item in old_word],
        "new_port_word": [symbol_key(item) for item in new_word],
        "old_accepted": old_accepted,
        "new_accepted": new_accepted,
        "disagrees": old_accepted != new_accepted,
    }
