"""Exact minimum-ticket selection for one issuance.

The problem is a small set-cover problem with additional reading-consistency
and behavioral-equivalence constraints.  The search enumerates ticket subsets
by increasing size, so the first feasible subset has the minimum possible
number of distinct ticket numbers (a ticket covering several categories still
counts once).  Instances on site are small; the exhaustive search also makes
the returned credential independently auditable.
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from .catalog import SigningTable
from .model import (EPSILON_TARGET, FeasibilityReport, ISSUANCE_FORMAT,
                    SymbolReplacement)
from .tickets import (TicketRegistry, build_replacement_map,
                       check_consistency, ticket_to_dict)

Gate = Callable[[Mapping[str, SymbolReplacement]], Mapping[str, Any]]


def _public_target(target: Any) -> Any:
    if target == EPSILON_TARGET:
        return "<epsilon-transition>"
    return target


def _serialize_map(replacement_map: Mapping[str, SymbolReplacement]
                   ) -> Dict[str, Any]:
    return {
        source: {
            "target": _public_target(replacement.resolved_target()),
            "to_epsilon": replacement.to_epsilon,
            "reading": replacement.reading,
            "evidence_id": replacement.evidence_id,
        } for source, replacement in replacement_map.items()}


def optimize_issuance(*,
                      issuance_id: str,
                      required_category_ids: Sequence[str],
                      table: SigningTable,
                      registry: TicketRegistry,
                      candidate_ticket_ids: Optional[Sequence[str]] = None,
                      gate: Optional[Gate] = None
                      ) -> FeasibilityReport:
    """ Find the minimum-ticket feasible selection for an issuance.

    Parameters
    ----------
    issuance_id : str
        Identifier of the 出件 (issuance/release event).
    required_category_ids : sequence of str
        Categories that must be covered by the selected tickets.
    table : SigningTable
        The signing table with category metadata and symbol membership.
    registry : TicketRegistry
        All candidate tickets.
    candidate_ticket_ids : sequence of str, optional
        Restrict the search to these ticket numbers (default: all tickets).
    gate : callable, optional
        ``gate(replacement_map) -> report`` whose ``"ok"`` flag must be true;
        used to enforce agreement with archived old-port verdicts.
    """
    required = list(required_category_ids)
    unknown = [category_id for category_id in required
               if category_id not in table]
    if unknown:
        raise KeyError("Unknown categories in issuance %s: %s"
                       % (issuance_id, unknown))

    if candidate_ticket_ids is None:
        candidates = registry.tickets
        candidate_ids = [ticket.ticket_id for ticket in candidates]
    else:
        candidate_ids = list(candidate_ticket_ids)
        candidates = registry.by_ids(candidate_ids)

    overlapping = table.overlapping_symbols(required)
    report = FeasibilityReport(
        issuance_id=issuance_id,
        feasible=False,
        required_categories=required,
        candidate_ticket_ids=candidate_ids,
        consistency={"overlapping_symbols": overlapping})

    required_set = set(required)
    n_candidates = len(candidates)
    subsets_evaluated = 0
    last_diagnostics: Dict[str, Any] = {}

    for size in range(0, n_candidates + 1):
        for combination in itertools.combinations(range(n_candidates), size):
            subsets_evaluated += 1
            selected = [candidates[index] for index in combination]
            outcome = _evaluate_subset(
                selected, required_set, overlapping, gate)
            if outcome["feasible"]:
                report.feasible = True
                report.optimal_ticket_ids = [
                    ticket.ticket_id for ticket in selected]
                report.ticket_count = len(selected)
                report.replacement_map = _serialize_map(
                    outcome["replacement_map"])
                report.category_coverage = outcome["coverage"]
                report.consistency = outcome["consistency"]
                report.gate = outcome["gate"]
                report.subsets_evaluated = subsets_evaluated
                return report
            last_diagnostics = outcome["diagnostics"]

    report.subsets_evaluated = subsets_evaluated
    report.conflicts = last_diagnostics.get("conflicts", [])
    report.reasons = last_diagnostics.get("reasons", [])
    report.consistency = last_diagnostics.get(
        "consistency", report.consistency)
    report.category_coverage = last_diagnostics.get("coverage", {})
    return report


def _evaluate_subset(selected: List[Any],
                     required_set: set,
                     overlapping: Mapping[str, List[str]],
                     gate: Optional[Gate]) -> Dict[str, Any]:
    coverage: Dict[str, List[str]] = {}
    for ticket in selected:
        for category_id in ticket.categories:
            coverage.setdefault(category_id, []).append(ticket.ticket_id)
    missing = sorted(required_set - set(coverage))

    consistency = check_consistency(selected, overlapping)
    reasons: List[str] = []
    conflicts = consistency["conflicts"]
    if conflicts:
        reasons.append("reading-conflict on shared exact symbol(s)")
    if missing:
        reasons.append("categories without a selected ticket: %s"
                       % ", ".join(missing))

    replacement_map: Dict[str, SymbolReplacement] = {}
    gate_report: Dict[str, Any] = {"ok": True}
    if not conflicts:
        replacement_map = build_replacement_map(selected)
        if gate is not None:
            gate_report = dict(gate(replacement_map))
            if not gate_report.get("ok", False):
                reasons.append("behavioral-equivalence gate failed against "
                               "archived verdicts")

    feasible = not reasons
    return {
        "feasible": feasible,
        "coverage": {category_id: coverage.get(category_id, [])
                      for category_id in sorted(required_set)},
        "consistency": consistency,
        "replacement_map": replacement_map,
        "gate": gate_report,
        "diagnostics": {
            "reasons": reasons,
            "conflicts": conflicts,
            "coverage": coverage,
            "consistency": consistency,
        },
    }


def build_credential(report: FeasibilityReport,
                     table: SigningTable,
                     registry: TicketRegistry,
                     *,
                     credential_id: str,
                     issued_at: Optional[str] = None,
                     artifacts: Optional[List[Dict[str, Any]]] = None
                     ) -> Dict[str, Any]:
    """ Assemble the auditable minimum-ticket credential document. """
    if not report.feasible or report.optimal_ticket_ids is None:
        raise ValueError("Cannot build a credential for an infeasible "
                         "issuance %s" % report.issuance_id)
    selected = registry.by_ids(report.optimal_ticket_ids)
    issued_at = issued_at or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    category_aliases = {
        category_id: table.alias_for_category(category_id)
        for category_id in report.required_categories}
    return {
        "format": ISSUANCE_FORMAT,
        "credential_id": credential_id,
        "issuance_id": report.issuance_id,
        "issued_at": issued_at,
        "status": "feasible-minimum-ticket-credential",
        "ticket_count": len(selected),
        "distinct_ticket_numbers": sorted(
            {ticket.ticket_id for ticket in selected}),
        "ticket_ids_in_selection_order": [
            ticket.ticket_id for ticket in selected],
        "tickets": [ticket_to_dict(ticket) for ticket in selected],
        "required_categories": list(report.required_categories),
        "category_coverage": report.category_coverage,
        "category_whole_ticket_aliases": category_aliases,
        "approved_replacement_map": report.replacement_map,
        "consistency": report.consistency,
        "equivalence_with_archive": {
            "ok": report.gate.get("ok", True),
            "records": report.gate.get("records", []),
            "mismatches": report.gate.get("mismatches", []),
        },
        "search": {
            "algorithm": "exhaustive subsets ordered by increasing size",
            "candidate_ticket_ids": list(report.candidate_ticket_ids),
            "subsets_evaluated": report.subsets_evaluated,
            "minimum_ticket_count": report.ticket_count,
        },
        "artifacts": artifacts or [],
        "rules": [
            "Each selected ticket contributes exactly one distinct ticket "
            "number even when it covers several categories.",
            "The approved reading of an original symbol shared by two "
            "categories is identical across all selected tickets.",
            "Rewritten labels reproduce the archived old-port accept/reject "
            "decisions on aligned words; out-of-scope words are unchanged.",
            "Unmarked legacy display edges without supplementary evidence "
            "remain legacy epsilon readings and are not promoted to literal "
            "letters.",
        ],
    }


def credential_markdown(credential: Mapping[str, Any]) -> str:
    """ Render a short human-readable credential report. """
    lines = [
        "# 凭据 / Credential %s" % credential["credential_id"],
        "",
        "- 出件 / Issuance: `%s`" % credential["issuance_id"],
        "- 签发时间 / Issued at: `%s`" % credential["issued_at"],
        "- 票数 / Distinct tickets: **%d**" % credential["ticket_count"],
        "- 票号 / Ticket numbers: `%s`"
        % ", ".join(credential["distinct_ticket_numbers"]),
        "- 搜索 / Search: evaluated %d subsets"
        % credential["search"]["subsets_evaluated"],
        "",
        "## 类别覆盖 / Category coverage",
    ]
    for category_id, ticket_ids in credential["category_coverage"].items():
        alias = credential["category_whole_ticket_aliases"].get(category_id)
        alias_text = " (alias `%s`)" % alias if alias else ""
        lines.append("- `%s`%s <- tickets `%s`"
                     % (category_id, alias_text, ", ".join(ticket_ids)))
    lines.extend(["", "## 批准替换 / Approved replacements"])
    for source, replacement in \
            credential["approved_replacement_map"].items():
        target = replacement["target"]
        reading = replacement["reading"]
        evidence = replacement.get("evidence_id") or "-"
        lines.append("- exact `%s` -> `%s` (`%s`, evidence `%s`)"
                     % (source, target, reading, evidence))
    equivalence = credential["equivalence_with_archive"]
    lines.extend([
        "",
        "## 旧读口一致性 / Archive equivalence",
        "- equivalent: **%s**" % equivalence["ok"],
        "- checked records: %d" % len(equivalence["records"]),
    ])
    if equivalence["mismatches"]:
        lines.append("- mismatches: %d" % len(equivalence["mismatches"]))
    lines.append("")
    return "\n".join(lines)
