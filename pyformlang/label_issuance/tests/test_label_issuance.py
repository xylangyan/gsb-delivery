"""Tests for the signing-table / ticket / credential / difference-word
subsystem and the two-version graph archive."""

import json
import os
from pathlib import Path

import pytest

from pyformlang.finite_automaton import EpsilonNFA, Epsilon, Symbol

from pyformlang.label_issuance import (
    BehavioralGate, DifferenceWord, LITERAL_OPEN_E, SigningTable,
    TicketRegistry, build_credential, find_shortest_difference_words,
    optimize_issuance, read_archive, recheck_difference, rewrite_automaton,
    verify_three_way, write_two_version_archive)
from pyformlang.label_issuance.automata_ops import evaluate_verdicts
from pyformlang.label_issuance.catalog import LabelCategory
from pyformlang.label_issuance.model import (
    EPSILON_TARGET, SymbolReplacement, Ticket, VerdictArchive,
    VerdictRecord)
from pyformlang.label_issuance.scenario import (
    CATEGORY_CYCLE_BASE, CATEGORY_CYCLE_EXT, CATEGORY_FST,
    CATEGORY_LIT, CATEGORY_LEGACY_EPS, ISSUANCE_A_ID, ISSUANCE_B_ID,
    REQUIRED_A, REQUIRED_B, TICKETS_A, TICKETS_B, build_site)
from pyformlang.label_issuance.cli import build_delivery, verify_delivery


def test_signing_table_overlap_alias_and_dates():
    site = build_site()
    table = site.table
    assert len(table) == 5
    overlap = table.overlapping_symbols(REQUIRED_A)
    assert set(overlap["c"]) == {CATEGORY_CYCLE_BASE, CATEGORY_CYCLE_EXT}
    all_overlap = table.overlapping_symbols()
    assert set(all_overlap[LITERAL_OPEN_E]) == {CATEGORY_LIT,
                                                 CATEGORY_LEGACY_EPS}
    assert table.alias_for_category(CATEGORY_LIT) == \
        "ALIAS-OPEN-E-LITERAL"
    assert table.get(CATEGORY_LIT).active_on("2026-12-10")
    assert not table.get(CATEGORY_LIT).active_on("2025-01-01")
    by_symbol = table.categories_for_symbol(LITERAL_OPEN_E)
    assert {c.category_id for c in by_symbol} == {CATEGORY_LIT,
                                                   CATEGORY_LEGACY_EPS}


def test_minimum_credential_for_issuance_a_is_three_tickets():
    site = build_site()
    gate = BehavioralGate(site.graphs, site.verdict_archive)
    report = optimize_issuance(
        issuance_id=ISSUANCE_A_ID, required_category_ids=REQUIRED_A,
        table=site.table, registry=site.registry,
        candidate_ticket_ids=TICKETS_A, gate=gate)
    assert report.feasible is True
    assert report.ticket_count == 3
    assert report.optimal_ticket_ids == ["T-2601", "T-2603", "T-2605"]
    assert report.gate["ok"] is True
    # T-2603 alone covers both cycle categories; coverage records it once.
    assert report.category_coverage[CATEGORY_CYCLE_BASE] == ["T-2603"]
    assert report.category_coverage[CATEGORY_CYCLE_EXT] == ["T-2603"]

    credential = build_credential(
        report, site.table, site.registry, credential_id="CRED-TEST")
    assert credential["ticket_count"] == 3
    assert credential["distinct_ticket_numbers"] == [
        "T-2601", "T-2603", "T-2605"]
    assert credential["equivalence_with_archive"]["ok"] is True
    assert len(credential["equivalence_with_archive"]["records"]) == 19


def test_issuance_b_conflict_is_infeasible_and_reports_conflict():
    site = build_site()
    report = optimize_issuance(
        issuance_id=ISSUANCE_B_ID, required_category_ids=REQUIRED_B,
        table=site.table, registry=site.registry,
        candidate_ticket_ids=TICKETS_B)
    assert report.feasible is False
    assert report.optimal_ticket_ids is None
    assert any(conflict["source"] == LITERAL_OPEN_E
               for conflict in report.conflicts)
    assert any("reading-conflict" in reason for reason in report.reasons)
    with pytest.raises(ValueError):
        build_credential(report, site.table, site.registry,
                         credential_id="CRED-BAD")


def test_ticket_covering_multiple_categories_counts_once():
    table = SigningTable([
        LabelCategory("C1", "one", ["en"], "2026-01-01", ["x"]),
        LabelCategory("C2", "two", ["en"], "2026-01-01", ["x", "y"]),
    ])
    registry = TicketRegistry([
        Ticket("T1", SymbolReplacement("x", "x", reading="ok"),
               ["C1", "C2"]),
        Ticket("T2", SymbolReplacement("y", "y", reading="ok"), ["C2"]),
    ])
    report = optimize_issuance(issuance_id="I", required_category_ids=["C1",
                                                                      "C2"],
                              table=table, registry=registry)
    assert report.feasible is True
    assert report.optimal_ticket_ids == ["T1"]
    assert report.ticket_count == 1
    assert report.category_coverage["C1"] == ["T1"]
    assert report.category_coverage["C2"] == ["T1"]


def test_consistency_rejects_same_source_different_reading():
    table = SigningTable([
        LabelCategory("C1", "one", ["en"], "2026-01-01", ["e"]),
        LabelCategory("C2", "two", ["en"], "2026-01-01", ["e"]),
    ])
    registry = TicketRegistry([
        Ticket("T1", SymbolReplacement("e", "literal-e",
                                        reading="literal"), ["C1"]),
        Ticket("T2", SymbolReplacement("e", None, to_epsilon=True,
                                        reading="epsilon"), ["C2"]),
    ])
    report = optimize_issuance(issuance_id="I",
                               required_category_ids=["C1", "C2"],
                               table=table, registry=registry)
    assert report.feasible is False
    assert report.conflicts[0]["source"] == "e"


def test_table_and_ticket_json_roundtrip(tmp_path):
    site = build_site()
    table_path = tmp_path / "table.json"
    tickets_path = tmp_path / "tickets.json"
    site.table.write_json(str(table_path))
    site.registry.write_json(str(tickets_path))
    table = SigningTable.from_json(str(table_path))
    registry = TicketRegistry.from_json(str(tickets_path))
    assert len(table) == 5
    assert len(registry) == 7
    assert registry.get("T-2602").replacement.to_epsilon is True
    data = json.loads(table_path.read_text(encoding="utf-8"))
    assert data["categories"][0]["effective_date"] == "2026-01-15"


def test_rewrite_automaton_and_word():
    automaton = EpsilonNFA()
    automaton.add_start_state("s")
    automaton.add_final_state("f")
    automaton.add_transition("s", Symbol("ɛ"), "f")
    automaton.add_transition("f", Epsilon(), "s")

    mapping = {"ɛ": SymbolReplacement("ɛ", "OPEN_E")}
    rewritten = rewrite_automaton(automaton, mapping)
    assert rewritten.accepts(["OPEN_E"])
    assert not rewritten.accepts([LITERAL_OPEN_E])

    epsilon_map = {"ɛ": SymbolReplacement("ɛ", None, to_epsilon=True)}
    rewritten_eps = rewrite_automaton(automaton, epsilon_map)
    assert rewritten_eps.accepts([])
    from pyformlang.label_issuance.automata_ops import rewrite_word
    assert rewrite_word(["a", LITERAL_OPEN_E, "b"],
                        {"ɛ": SymbolReplacement("ɛ", None,
                                                to_epsilon=True)}) == \
        ["a", "b"]
    assert rewrite_word(["a", "z"], {}) == ["a", "z"]


def test_shortest_difference_finds_empty_then_glyph():
    site = build_site()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        manifest = write_two_version_archive(
            os.path.join(tmp, "graphs"), site.graphs)
        archive = read_archive(os.path.join(tmp, "graphs"))
        assert len(manifest["graphs"]) == 5
        three_way = verify_three_way(archive)
        assert three_way["ok"], [c for c in three_way["checks"]
                                 if not c["ok"]]

        authoritative = site.graphs["small_entry_ok"]
        corrupted = archive.v1["small_entry_ok"].automaton
        shortest = find_shortest_difference_words(
            authoritative, corrupted)
        assert [diff.word for diff in shortest] == [[]]
        assert shortest[0].old_accepted is False
        assert shortest[0].new_accepted is True

        nonempty = find_shortest_difference_words(
            authoritative, corrupted, include_empty=False)
        assert [diff.word for diff in nonempty] == [[LITERAL_OPEN_E]]
        replay = recheck_difference(authoritative, corrupted, [])
        assert replay["disagrees"] is True
        replay_glyph = recheck_difference(authoritative, corrupted,
                                           [LITERAL_OPEN_E])
        assert replay_glyph["old_accepted"] is True
        assert replay_glyph["new_accepted"] is False


def test_difference_bfs_handles_long_cycle_shortest_length():
    # Old language accepts the 3-cycle word a b c a b c; the new graph drops
    # the closing q3->q1 edge, so the shortest distinguishing word is the
    # full six-symbol cycle traversal (the prefixes still end non-final).
    old = EpsilonNFA()
    old.add_start_state("q0")
    old.add_final_state("q3")
    old.add_transition("q0", "a", "q1")
    old.add_transition("q1", "b", "q2")
    old.add_transition("q2", "c", "q3")
    old.add_transition("q3", "a", "q1")

    new = EpsilonNFA()
    new.add_start_state("q0")
    new.add_final_state("q3")
    new.add_transition("q0", "a", "q1")
    new.add_transition("q1", "b", "q2")
    new.add_transition("q2", "c", "q3")

    diffs = find_shortest_difference_words(old, new)
    assert diffs, "expected a difference word"
    shortest = diffs[0]
    assert shortest.symbol_count == 6
    assert shortest.word == ["a", "b", "c", "a", "b", "c"]
    assert shortest.old_accepted is True
    assert shortest.new_accepted is False


def test_verdict_evaluation_reproduces_archive():
    site = build_site()
    report = evaluate_verdicts(site.graphs, site.verdict_archive)
    assert report["ok"] is True
    assert not report["mismatches"]


def test_end_to_end_build_and_verify_in_tmp(tmp_path):
    output = str(tmp_path / "delivery")
    summary = build_delivery(output)
    assert summary["verification_ok"] is True
    assert summary["minimum_ticket_count"] == 3
    assert summary["optimal_ticket_ids"] == ["T-2601", "T-2603", "T-2605"]
    assert summary["issuance_b_feasible"] is False
    assert summary["shortest_difference_words"] == [[]]

    verification = verify_delivery(output)
    assert verification["ok"] is True
    failed = [check["id"] for check in verification["checks"]
              if not check["ok"]]
    assert failed == []

    credential = json.loads(
        (Path(output) / "credential.json").read_text(encoding="utf-8"))
    assert credential["ticket_count"] == 3
    differences = json.loads(
        (Path(output) / "infeasible" / "differences.json").read_text(
            encoding="utf-8"))
    assert differences["shortest_overall"][0]["word"] == []
    assert differences["shortest_nonempty"][0]["word"] == [LITERAL_OPEN_E]


def test_committed_delivery_bundle_verifies():
    delivery_dir = Path(__file__).resolve().parents[3] / "delivery"
    if not delivery_dir.exists():
        pytest.skip("committed delivery bundle not present")
    report = verify_delivery(str(delivery_dir))
    assert report["ok"] is True
