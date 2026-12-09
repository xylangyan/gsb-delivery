"""Regression tests for the U+025B label / epsilon conflation.

The incident: a small graph ``entry -> ok`` whose only edge uses the literal
printed letter ``ɛ`` (``U+025B``) accepted only that single symbol.  After a
DOT export/import round trip the old registration collapsed the glyph into an
epsilon transition and the reloaded graph accepted the empty string.
"""

from pyformlang.finite_automaton import EpsilonNFA, Epsilon, Symbol
from pyformlang.finite_automaton.finite_automaton import to_symbol
from pyformlang.finite_automaton.label_codec import (
    LITERAL_OPEN_E, MARKER_ATTR, read_dot_graph)
from pyformlang.fst import FST


def test_string_glyph_is_literal_symbol_not_epsilon():
    symbol = to_symbol(LITERAL_OPEN_E)
    assert isinstance(symbol, Symbol)
    assert not isinstance(symbol, Epsilon)
    assert symbol.value == LITERAL_OPEN_E
    assert to_symbol("epsilon") is not None
    assert isinstance(to_symbol("epsilon"), Epsilon)


def test_incident_graph_is_literal_only_in_memory():
    automaton = EpsilonNFA()
    automaton.add_start_state("entry")
    automaton.add_final_state("ok")
    automaton.add_transition("entry", LITERAL_OPEN_E, "ok")

    literal_symbols = list(automaton.symbols)
    assert len(literal_symbols) == 1
    assert literal_symbols[0].value == LITERAL_OPEN_E
    assert not automaton.accepts([])
    assert automaton.accepts([LITERAL_OPEN_E])
    assert automaton.accepts([Symbol(LITERAL_OPEN_E)])
    assert not automaton.accepts(["a"])
    assert not automaton.accepts([LITERAL_OPEN_E, LITERAL_OPEN_E])


def test_incident_graph_survives_dot_roundtrip_as_literal(tmp_path):
    automaton = EpsilonNFA()
    automaton.add_start_state("entry")
    automaton.add_final_state("ok")
    automaton.add_transition("entry", Symbol(LITERAL_OPEN_E), "ok")

    dot_path = str(tmp_path / "small_entry_ok.dot")
    automaton.write_as_dot(dot_path)
    dot_text = open(dot_path, encoding="utf-8").read()
    assert MARKER_ATTR in dot_text
    assert LITERAL_OPEN_E in dot_text

    reloaded = EpsilonNFA.from_networkx(read_dot_graph(dot_path))
    edge = reloaded.label_evidence[0]
    assert edge["basis"] == "evidence_marker"
    assert edge["is_epsilon"] is False
    assert edge["symbol"] == LITERAL_OPEN_E
    assert len(reloaded.symbols) == 1
    assert list(reloaded.symbols)[0].value == LITERAL_OPEN_E

    assert not reloaded.accepts([])
    assert reloaded.accepts([LITERAL_OPEN_E])
    assert reloaded.accepts([Symbol(LITERAL_OPEN_E)])


def test_genuine_epsilon_survives_dot_roundtrip(tmp_path):
    automaton = EpsilonNFA()
    automaton.add_start_state("s")
    automaton.add_final_state("end")
    automaton.add_transition("s", Epsilon(), "m")
    automaton.add_transition("m", "a", "end")

    dot_path = str(tmp_path / "epsilon.dot")
    automaton.write_as_dot(dot_path)
    reloaded = EpsilonNFA.from_networkx(read_dot_graph(dot_path))

    epsilon_edges = [edge for edge in reloaded.label_evidence
                     if edge["is_epsilon"]]
    assert len(epsilon_edges) == 1
    assert epsilon_edges[0]["basis"] == "evidence_marker"
    assert reloaded.accepts(["a"])
    assert not reloaded.accepts([])


def test_unmarked_legacy_glyph_keeps_epsilon_reading(tmp_path):
    legacy_dot = (
        "digraph {\n"
        "s [is_start=True, is_final=False];\n"
        "end [is_start=False, is_final=True];\n"
        "s -> end [label=%s];\n"
        "}\n" % LITERAL_OPEN_E)
    dot_path = tmp_path / "legacy.dot"
    dot_path.write_text(legacy_dot, encoding="utf-8")

    legacy_port = EpsilonNFA.from_networkx(read_dot_graph(str(dot_path)))
    edge = legacy_port.label_evidence[0]
    assert edge["basis"] == "legacy_display"
    assert edge["is_epsilon"] is True
    assert legacy_port.accepts([])

    strict_port = EpsilonNFA.from_networkx(
        read_dot_graph(str(dot_path)), legacy_unmarked_glyph=False)
    strict_edge = strict_port.label_evidence[0]
    assert strict_edge["basis"] == "label"
    assert strict_edge["is_epsilon"] is False
    assert not strict_port.accepts([])
    assert strict_port.accepts([LITERAL_OPEN_E])


def test_networkx_in_memory_roundtrip_preserves_both_readings():
    # 0 --literal ɛ--> 1 --epsilon--> 2(final)
    automaton = EpsilonNFA()
    automaton.add_start_state(0)
    automaton.add_final_state(2)
    automaton.add_transition(0, Symbol(LITERAL_OPEN_E), 1)
    automaton.add_transition(1, Epsilon(), 2)

    reloaded = EpsilonNFA.from_networkx(automaton.to_networkx())
    evidence = {(edge["source"], edge["target"]): edge
                for edge in reloaded.label_evidence}
    assert evidence[(0, 1)]["symbol"] == LITERAL_OPEN_E
    assert evidence[(0, 1)]["is_epsilon"] is False
    assert evidence[(1, 2)]["is_epsilon"] is True
    # The literal glyph reaches state 1 and the epsilon closes into final 2.
    assert reloaded.accepts([LITERAL_OPEN_E])
    # Empty word cannot reach the final state (the epsilon edge starts at 1).
    assert not reloaded.accepts([])


def test_fst_paper_dot_file_roundtrip(tmp_path):
    fst = FST()
    fst.add_transitions(
        [(0, "I", 1, ["Je"]), (1, "am", 2, ["suis"]),
         (2, "alone", 3, ["tout", "seul"]),
         (2, "alone", 3, ["seul"])])
    fst.add_start_state(0)
    fst.add_final_state(3)

    dot_path = str(tmp_path / "fst.dot")
    fst.write_as_dot(dot_path)
    reloaded = FST.from_networkx(read_dot_graph(dot_path))
    translation = [list(result)
                    for result in reloaded.translate(["I", "am", "alone"])]
    assert translation == [["Je", "suis", "seul"],
                           ["Je", "suis", "tout", "seul"]]
    # The JSON labels must remain exact (no DOT quote leakage).
    labels = [data.get("label") for _u, _v, data
              in read_dot_graph(dot_path).edges(data=True)]
    assert any("I" in str(label) for label in labels)
