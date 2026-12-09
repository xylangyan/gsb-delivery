"""The canonical site instance described by the task.

The builders here instantiate the concrete workplace data used to produce the
deliverables under ``delivery/``:

* ``small_entry_ok`` — the incident graph with states ``entry``/``ok`` and one
  confirmed literal edge labelled ``ɛ`` (U+025B); its authoritative
  behaviour is to accept only the single symbol ``ɛ`` and reject the empty
  word;
* ``legacy_epsilon`` and ``epsilon_to_final`` — early graph files whose bare
  ``ɛ`` display genuinely denotes an epsilon transition;
* ``rules_v1`` / ``rules_v2`` — the two finite-state rule versions with
  normal labels and longer cycles (including a multi-character loop label);
* ``fst_paper`` — the English/French FST rule set from the repository example;
* the signing table and the ticket pool used by the minimum-ticket optimizer
  and by the infeasible conflict analysis.

The data is deliberately small and fully deterministic so the credentials and
difference words can be regenerated and independently re-checked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping

from pyformlang.finite_automaton import EpsilonNFA, Epsilon, Symbol
from pyformlang.fst import FST

from .catalog import SigningTable
from .model import (LITERAL_OPEN_E, LabelCategory, VerdictRecord,
                    SymbolReplacement, Ticket)
from .tickets import TicketRegistry
from .automata_ops import VerdictArchive

ISSUANCE_A_ID = "ISS-20261210-A-NEW-ISSUANCE"
ISSUANCE_B_ID = "ISS-20261210-B-LEGACY-GLYPH-CONFLICT"
CREDENTIAL_A_ID = "CRED-20261210-A-0001"
ISSUANCE_DATE = "2026-12-10"

CATEGORY_LIT = "CAT-OPEN-E-LIT"
CATEGORY_LEGACY_EPS = "CAT-OPEN-E-LEGACY"
CATEGORY_CYCLE_BASE = "CAT-CYCLE-BASE"
CATEGORY_CYCLE_EXT = "CAT-CYCLE-EXT"
CATEGORY_FST = "CAT-FST-IAMALONE"

REQUIRED_A = [CATEGORY_LIT, CATEGORY_CYCLE_BASE, CATEGORY_CYCLE_EXT,
              CATEGORY_FST]
REQUIRED_B = [CATEGORY_LIT, CATEGORY_LEGACY_EPS]
TICKETS_A = ["T-2601", "T-2603", "T-2604", "T-2605", "T-2606"]
TICKETS_B = ["T-2601", "T-2602"]


def build_small_entry_ok() -> EpsilonNFA:
    """ Authoritative incident graph: entry --literal ɛ--> ok. """
    automaton = EpsilonNFA()
    automaton.add_start_state("entry")
    automaton.add_final_state("ok")
    automaton.add_transition("entry", Symbol(LITERAL_OPEN_E), "ok")
    return automaton


def build_legacy_epsilon() -> EpsilonNFA:
    """ Early graph: bare ɛ display stands for a real epsilon move. """
    automaton = EpsilonNFA()
    automaton.add_start_state("s")
    automaton.add_final_state("end")
    automaton.add_transition("s", Epsilon(), "m")
    automaton.add_transition("m", Epsilon(), "m")
    automaton.add_transition("m", "a", "end")
    return automaton


def build_epsilon_to_final() -> EpsilonNFA:
    """ Minimal graph accepting the empty word through a real epsilon edge. """
    automaton = EpsilonNFA()
    automaton.add_start_state("entry")
    automaton.add_final_state("ok")
    automaton.add_transition("entry", Epsilon(), "ok")
    return automaton


def build_rules_v1() -> EpsilonNFA:
    """ First finite-state rule version with a three-symbol long cycle. """
    automaton = EpsilonNFA()
    automaton.add_start_state("q0")
    automaton.add_final_state("q3")
    automaton.add_transition("q0", "a", "q1")
    automaton.add_transition("q1", "b", "q2")
    automaton.add_transition("q2", "c", "q3")
    automaton.add_transition("q3", "a", "q1")
    automaton.add_transition("q1", "longloop", "q1")
    return automaton


def build_rules_v2() -> EpsilonNFA:
    """ Second rule version: keeps v1 scope and adds a longer four-cycle. """
    automaton = EpsilonNFA()
    automaton.add_start_state("q0")
    automaton.add_final_state("q3")
    automaton.add_transition("q0", "a", "q1")
    automaton.add_transition("q1", "b", "q2")
    automaton.add_transition("q2", "c", "q3")
    automaton.add_transition("q3", "a", "q1")
    automaton.add_transition("q3", "d", "q4")
    automaton.add_transition("q4", "a", "q1")
    automaton.add_transition("q1", "longloop", "q1")
    return automaton


def build_fst_paper() -> FST:
    """ The repository's English/French FST rule example. """
    fst = FST()
    fst.add_transitions(
        [(0, "I", 1, ["Je"]), (1, "am", 2, ["suis"]),
         (2, "alone", 3, ["tout", "seul"]),
         (2, "alone", 3, ["seul"])])
    fst.add_start_state(0)
    fst.add_final_state(3)
    return fst


def build_graphs() -> Dict[str, EpsilonNFA]:
    return {
        "small_entry_ok": build_small_entry_ok(),
        "legacy_epsilon": build_legacy_epsilon(),
        "epsilon_to_final": build_epsilon_to_final(),
        "rules_v1": build_rules_v1(),
        "rules_v2": build_rules_v2(),
    }


def build_signing_table() -> SigningTable:
    return SigningTable([
        LabelCategory(
            category_id=CATEGORY_LIT,
            name="字面开E字母（仓票确认件）",
            languages=["zh-CN", "en"],
            effective_date="2026-01-15",
            symbols=[LITERAL_OPEN_E],
            ticket_alias="ALIAS-OPEN-E-LITERAL",
            scope_graphs=["small_entry_ok"],
            evidence_class="confirmed_literal",
            note="The entry->ok edge is the single literal U+025B symbol; "
                 "supplementary evidence EV-SMALL-ENTRY-OK-001 is on file."),
        LabelCategory(
            category_id=CATEGORY_LEGACY_EPS,
            name="早年图档空转移显示符",
            languages=["legacy"],
            effective_date="2024-06-01",
            symbols=[LITERAL_OPEN_E],
            ticket_alias="ALIAS-OPEN-E-LEGACY",
            scope_graphs=["legacy_epsilon", "epsilon_to_final"],
            evidence_class="display_only",
            note="Bare ɛ in early DOT files is the historical epsilon "
                 "display; no literal-letter confirmation exists."),
        LabelCategory(
            category_id=CATEGORY_CYCLE_BASE,
            name="三拍长循环普通标签",
            languages=["en"],
            effective_date="2025-06-01",
            symbols=["a", "b", "c"],
            ticket_alias="ALIAS-CYCLE-ABC",
            scope_graphs=["rules_v1", "rules_v2"],
            evidence_class="normal",
            note="Normal labels of the a-b-c long cycle; their admissible "
                 "range must be preserved."),
        LabelCategory(
            category_id=CATEGORY_CYCLE_EXT,
            name="扩展循环与多字符环标签",
            languages=["en", "fr"],
            effective_date="2025-07-01",
            symbols=["c", "d", "longloop"],
            ticket_alias="ALIAS-CYCLE-EXT",
            scope_graphs=["rules_v2"],
            evidence_class="normal",
            note="Shared exact symbol c with CAT-CYCLE-BASE and the "
                 "multi-character single symbol longloop self-loop."),
        LabelCategory(
            category_id=CATEGORY_FST,
            name="英译法有限状态规则标签",
            languages=["en", "fr"],
            effective_date="2025-09-15",
            symbols=["I", "am", "alone"],
            ticket_alias="ALIAS-IAM-ALONE",
            scope_graphs=["fst_paper"],
            evidence_class="normal",
            note="Labels of the two-version FST rule site (paper example)."),
    ])


def build_ticket_registry() -> TicketRegistry:
    return TicketRegistry([
        Ticket(
            ticket_id="T-2601",
            alias="TICKET-OPEN-E-LITERAL-CONFIRM",
            replacement=SymbolReplacement(
                source=LITERAL_OPEN_E, target=LITERAL_OPEN_E,
                to_epsilon=False, reading="confirmed_literal",
                evidence_id="EV-SMALL-ENTRY-OK-001"),
            categories=[CATEGORY_LIT],
            evidence_ids=["EV-SMALL-ENTRY-OK-001"],
            note="Approves the exact printed glyph U+025B as a literal "
                 "letter; the symbol value is unchanged but the reading is "
                 "backed by the original graph and archived verdict."),
        Ticket(
            ticket_id="T-2602",
            alias="TICKET-OPEN-E-LEGACY-EPS",
            replacement=SymbolReplacement(
                source=LITERAL_OPEN_E, target=None, to_epsilon=True,
                reading="epsilon_display",
                evidence_id="EV-LEGACY-DOT-V1-002"),
            categories=[CATEGORY_LEGACY_EPS],
            evidence_ids=["EV-LEGACY-DOT-V1-002"],
            note="Legacy reading for early unmarked DOT files: bare ɛ is a "
                 "genuine epsilon transition."),
        Ticket(
            ticket_id="T-2603",
            alias="TICKET-CYCLE-SHARED-C",
            replacement=SymbolReplacement(
                source="c", target="c", reading="normal_label"),
            categories=[CATEGORY_CYCLE_BASE, CATEGORY_CYCLE_EXT],
            note="One ticket covering two explicitly written categories "
                 "that share the exact symbol c; counted once by ticket "
                 "number."),
        Ticket(
            ticket_id="T-2604",
            alias="TICKET-LONGLOOP",
            replacement=SymbolReplacement(
                source="longloop", target="longloop",
                reading="normal_label"),
            categories=[CATEGORY_CYCLE_EXT],
            note="Preserves the multi-character loop label as one symbol."),
        Ticket(
            ticket_id="T-2605",
            alias="TICKET-FST-I",
            replacement=SymbolReplacement(
                source="I", target="I", reading="fst_label"),
            categories=[CATEGORY_FST],
            note="Preserves the FST input label I."),
        Ticket(
            ticket_id="T-2606",
            alias="TICKET-OPEN-E-CANONICAL-TOKEN",
            replacement=SymbolReplacement(
                source=LITERAL_OPEN_E, target="U+025B",
                reading="canonical_literal_token",
                evidence_id="EV-SMALL-ENTRY-OK-001"),
            categories=[CATEGORY_LIT],
            evidence_ids=["EV-SMALL-ENTRY-OK-001"],
            note="Alternative approval that canonicalizes the glyph into an "
                 "ASCII token; conflicts with T-2601 if both are selected "
                 "for the same source symbol."),
        Ticket(
            ticket_id="T-2607",
            alias="TICKET-DECOY-UNRELATED",
            replacement=SymbolReplacement(
                source="am", target="am", reading="fst_label"),
            categories=[CATEGORY_FST],
            note="Another ticket for the FST category; the optimizer may "
                 "choose T-2605 or T-2607 but only one is needed."),
    ])


def build_verdict_archive() -> VerdictArchive:
    return VerdictArchive([
        VerdictRecord("small_entry_ok", [], False,
                      "Literal-only graph rejects the empty string"),
        VerdictRecord("small_entry_ok", [LITERAL_OPEN_E], True,
                      "The original graph accepts only this single symbol"),
        VerdictRecord("small_entry_ok", ["a"], False),
        VerdictRecord("small_entry_ok",
                      [LITERAL_OPEN_E, LITERAL_OPEN_E], False,
                      "No cycle on the literal edge"),
        VerdictRecord("legacy_epsilon", [], False),
        VerdictRecord("legacy_epsilon", ["a"], True,
                      "Epsilon closure s -> m"),
        VerdictRecord("legacy_epsilon", ["a", "a"], False),
        VerdictRecord("epsilon_to_final", [], True,
                      "Real epsilon edge into a final state"),
        VerdictRecord("epsilon_to_final", [LITERAL_OPEN_E], False,
                      "The glyph is not an input symbol here"),
        VerdictRecord("rules_v1", ["a", "b", "c"], True),
        VerdictRecord("rules_v1", ["a", "b", "c", "a", "b", "c"], True,
                      "One traversal of the longer 3-cycle"),
        VerdictRecord("rules_v1", ["a", "longloop", "b", "c"], True,
                      "Multi-character symbol self-loop"),
        VerdictRecord("rules_v1", ["a", "b"], False),
        VerdictRecord("rules_v1", [], False),
        VerdictRecord("rules_v2", ["a", "b", "c"], True),
        VerdictRecord("rules_v2", ["a", "b", "c", "a", "b", "c"], True,
                      "The v1 long cycle remains admissible in v2"),
        VerdictRecord("rules_v2",
                      ["a", "b", "c", "d", "a", "b", "c"], True,
                      "Extended longer 4-cycle"),
        VerdictRecord("rules_v2", ["a", "longloop", "b", "c"], True),
        VerdictRecord("rules_v2", [], False),
    ])


@dataclass
class Site:
    table: SigningTable
    registry: TicketRegistry
    graphs: Dict[str, EpsilonNFA] = field(default_factory=build_graphs)
    fst: FST = field(default_factory=build_fst_paper)
    verdict_archive: VerdictArchive = field(default_factory=build_verdict_archive)


def build_site() -> Site:
    return Site(table=build_signing_table(),
                registry=build_ticket_registry(),
                graphs=build_graphs(),
                fst=build_fst_paper(),
                verdict_archive=build_verdict_archive())
