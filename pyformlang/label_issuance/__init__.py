"""Label issuance and reconciliation for the pyformlang ɛ migration site.

This package implements the signing-table / ticket / credential workflow
described in the GSB1109-PERSONAL-62386 task:

* :class:`~pyformlang.label_issuance.catalog.SigningTable` and
  :class:`~pyformlang.label_issuance.model.LabelCategory` model the
  sign-off table with categories, languages, effective dates and aliases;
* :class:`~pyformlang.label_issuance.tickets.TicketRegistry` and
  :class:`~pyformlang.label_issuance.model.Ticket` model tickets with one
  exact symbol replacement covering several categories;
* :func:`~pyformlang.label_issuance.optimizer.optimize_issuance` finds the
  minimum-ticket feasible credential under consistency and archive
  equivalence constraints;
* :mod:`~pyformlang.label_issuance.archive` writes and reopens the two
  version graph archives (legacy v1 glyph dialect and evidenced v2 dialect);
* :func:`~pyformlang.label_issuance.automata_ops.find_shortest_difference_words`
  returns shortest, replayable difference words when no feasible credential
  exists;
* :mod:`~pyformlang.label_issuance.scenario` instantiates the canonical site
  data and :mod:`~pyformlang.label_issuance.cli` builds and verifies the
  ``delivery/`` bundle.
"""

from .model import (LITERAL_OPEN_E, EPSILON_NAME, EPSILON_TARGET,
                    LabelCategory, SymbolReplacement, Ticket,
                    VerdictRecord, VerdictArchive, DifferenceWord,
                    FeasibilityReport)
from .catalog import SigningTable
from .tickets import (TicketRegistry, ticket_from_dict, ticket_to_dict,
                      build_replacement_map, check_consistency,
                      ReadingConflictError)
from .automata_ops import (rewrite_automaton, rewrite_word,
                          evaluate_verdicts, BehavioralGate,
                          find_shortest_difference_words, recheck_difference)
from .optimizer import optimize_issuance, build_credential, credential_markdown
from .archive import (GraphArchive, LoadedGraph, read_archive,
                      read_graph_dot, write_two_version_archive,
                      verify_three_way, verify_fst_paper)
from .scenario import (build_site, build_graphs, build_signing_table,
                      build_ticket_registry, build_verdict_archive,
                      ISSUANCE_A_ID, ISSUANCE_B_ID, CREDENTIAL_A_ID,
                      REQUIRED_A, REQUIRED_B, TICKETS_A, TICKETS_B)

__all__ = [
    "LITERAL_OPEN_E", "EPSILON_NAME", "EPSILON_TARGET",
    "LabelCategory", "SymbolReplacement", "Ticket",
    "VerdictRecord", "VerdictArchive", "DifferenceWord", "FeasibilityReport",
    "SigningTable", "TicketRegistry", "ticket_from_dict", "ticket_to_dict",
    "build_replacement_map", "check_consistency", "ReadingConflictError",
    "rewrite_automaton", "rewrite_word", "evaluate_verdicts",
    "BehavioralGate", "find_shortest_difference_words", "recheck_difference",
    "optimize_issuance", "build_credential", "credential_markdown",
    "GraphArchive", "LoadedGraph", "read_archive", "read_graph_dot",
    "write_two_version_archive", "verify_three_way", "verify_fst_paper",
    "build_site", "build_graphs", "build_signing_table",
    "build_ticket_registry", "build_verdict_archive",
    "ISSUANCE_A_ID", "ISSUANCE_B_ID", "CREDENTIAL_A_ID",
    "REQUIRED_A", "REQUIRED_B", "TICKETS_A", "TICKETS_B",
]
