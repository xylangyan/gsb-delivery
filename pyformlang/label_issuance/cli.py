"""Command line entry point for the label issuance reconciliation.

Usage
-----
``python -m pyformlang.label_issuance build [--output delivery]``
    Regenerates the signing table, tickets, two-version graph archives, the
    minimum-ticket credential (feasible issuance) and the shortest
    re-checkable difference words (conflicting issuance), then verifies every
    artifact from disk and writes ``verification_report.json``.

``python -m pyformlang.label_issuance verify [--output delivery]``
    Reopens the delivered archives and credential and replays all checks.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import scenario
from .archive import (read_archive, read_graph_dot, verify_fst_paper,
                      verify_three_way, write_two_version_archive,
                      sha256_file)
from .automata_ops import (BehavioralGate, evaluate_verdicts,
                           find_shortest_difference_words,
                           recheck_difference, rewrite_automaton)
from .catalog import SigningTable
from .model import (EPSILON_TARGET, VerdictRecord, read_json, to_jsonable,
                    write_json)
from .optimizer import build_credential, credential_markdown, optimize_issuance
from .tickets import TicketRegistry

GRAPH_DIRNAME = "graphs"
INFEASIBLE_DIRNAME = "infeasible"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_verdict_archive(path: str):
    data = read_json(path)
    records = [VerdictRecord(**row) for row in data["records"]]
    from .automata_ops import VerdictArchive
    return VerdictArchive(records)


def _plain_map(serialized_map: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    plain: Dict[str, Any] = {}
    for source, replacement in serialized_map.items():
        if replacement.get("to_epsilon"):
            plain[source] = EPSILON_TARGET
        else:
            plain[source] = replacement.get("target", source)
    return plain


def build_delivery(output_dir: str = "delivery") -> Dict[str, Any]:
    """ Generate the complete delivery bundle under ``output_dir``. """
    output_dir = os.path.abspath(output_dir)
    graphs_dir = os.path.join(output_dir, GRAPH_DIRNAME)
    infeasible_dir = os.path.join(output_dir, INFEASIBLE_DIRNAME)
    os.makedirs(infeasible_dir, exist_ok=True)

    site = scenario.build_site()

    table_path = os.path.join(output_dir, "signing_table.json")
    table_csv_path = os.path.join(output_dir, "signing_table.csv")
    tickets_path = os.path.join(output_dir, "tickets.json")
    verdicts_path = os.path.join(output_dir, "verdicts.json")
    site.table.write_json(table_path)
    site.table.write_csv(table_csv_path)
    site.registry.write_json(tickets_path)
    write_json(verdicts_path, {
        "format": "gsb1109-verdict-archive-1",
        "old_port": "authoritative original graphs before DOT conversion",
        "records": [to_jsonable(record)
                    for record in site.verdict_archive.records]})

    manifest = write_two_version_archive(
        graphs_dir, site.graphs, generated_at=_now(),
        extra_manifest={"task": "GSB1109-PERSONAL-62386",
                        "issuance_date": scenario.ISSUANCE_DATE})

    fst_path = os.path.join(graphs_dir, "fst_paper.dot")
    site.fst.write_as_dot(fst_path)

    gate_a = BehavioralGate(site.graphs, site.verdict_archive)
    report_a = optimize_issuance(
        issuance_id=scenario.ISSUANCE_A_ID,
        required_category_ids=scenario.REQUIRED_A,
        table=site.table, registry=site.registry,
        candidate_ticket_ids=scenario.TICKETS_A, gate=gate_a)
    if not report_a.feasible:
        raise RuntimeError(
            "Canonical issuance A is expected feasible but was not: %s"
            % report_a.reasons)

    artifacts = [
        {"kind": "signing-table", "path": "signing_table.json",
         "sha256": sha256_file(table_path)},
        {"kind": "signing-table-csv", "path": "signing_table.csv",
         "sha256": sha256_file(table_csv_path)},
        {"kind": "tickets", "path": "tickets.json",
         "sha256": sha256_file(tickets_path)},
        {"kind": "verdict-archive", "path": "verdicts.json",
         "sha256": sha256_file(verdicts_path)},
        {"kind": "graph-archive-manifest", "path": "graphs/manifest.json",
         "sha256": sha256_file(os.path.join(graphs_dir, "manifest.json"))},
        {"kind": "fst-rules", "path": "graphs/fst_paper.dot",
         "sha256": sha256_file(fst_path)},
    ]
    credential = build_credential(
        report_a, site.table, site.registry,
        credential_id=scenario.CREDENTIAL_A_ID, issued_at=_now(),
        artifacts=artifacts)
    credential_path = os.path.join(output_dir, "credential.json")
    credential_md_path = os.path.join(output_dir, "credential.md")
    write_json(credential_path, credential)
    with open(credential_md_path, "w", encoding="utf-8") as handle:
        handle.write(credential_markdown(credential))

    report_b = optimize_issuance(
        issuance_id=scenario.ISSUANCE_B_ID,
        required_category_ids=scenario.REQUIRED_B,
        table=site.table, registry=site.registry,
        candidate_ticket_ids=scenario.TICKETS_B)
    report_b_path = os.path.join(infeasible_dir, "issuance_b_report.json")
    write_json(report_b_path, report_b.to_dict())

    corrupted = read_graph_dot(
        os.path.join(graphs_dir, "v1", "small_entry_ok.dot"),
        port="v1", name="small_entry_ok_legacy_corrupt")
    authoritative = site.graphs["small_entry_ok"]
    shortest_overall = find_shortest_difference_words(
        authoritative, corrupted.automaton)
    shortest_nonempty = find_shortest_difference_words(
        authoritative, corrupted.automaton, include_empty=False)

    def serialize_diff(difference) -> Dict[str, Any]:
        replay = recheck_difference(authoritative, corrupted.automaton,
                                    difference.word)
        return {"word": difference.word,
                "symbol_count": difference.symbol_count,
                "old_accepted": difference.old_accepted,
                "new_accepted": difference.new_accepted,
                "replay": replay}

    diff_document = {
        "format": "gsb1109-difference-words-1",
        "issuance_id": scenario.ISSUANCE_B_ID,
        "infeasibility": {
            "feasible": report_b.feasible,
            "reasons": report_b.reasons,
            "conflicts": report_b.conflicts,
            "subsets_evaluated": report_b.subsets_evaluated,
        },
        "old_port": {
            "graph": "small_entry_ok",
            "reading": "authoritative graph with literal Symbol('ɛ') "
                       "(U+025B)",
            "archived_accept_empty": False,
            "archived_accept_glyph": True,
        },
        "candidate_new_port": {
            "file": "graphs/v1/small_entry_ok.dot",
            "port": "legacy-v1",
            "rule": "unmarked bare U+025B decoded as Epsilon, reproducing "
                    "the original round-trip corruption",
            "reopened_evidence": corrupted.evidence,
        },
        "shortest_overall": [serialize_diff(diff)
                              for diff in shortest_overall],
        "shortest_nonempty": [serialize_diff(diff)
                              for diff in shortest_nonempty],
        "recheck_instructions": [
            "python -m pyformlang.label_issuance verify --output "
            + os.path.basename(output_dir),
            "or run delivery/verify_delivery.py with the project venv",
        ],
    }
    differences_path = os.path.join(infeasible_dir, "differences.json")
    write_json(differences_path, diff_document)

    verification = verify_delivery(output_dir)
    return {
        "output_dir": output_dir,
        "credential_id": scenario.CREDENTIAL_A_ID,
        "minimum_ticket_count": report_a.ticket_count,
        "optimal_ticket_ids": report_a.optimal_ticket_ids,
        "issuance_b_feasible": report_b.feasible,
        "shortest_difference_words": [item["word"]
                                      for item in diff_document[
                                          "shortest_overall"]],
        "verification_ok": verification["ok"],
        "verification_report": os.path.join(output_dir,
                                            "verification_report.json"),
    }


def verify_delivery(output_dir: str = "delivery") -> Dict[str, Any]:
    """ Reopen every delivered artifact and re-run all acceptance checks. """
    output_dir = os.path.abspath(output_dir)
    graphs_dir = os.path.join(output_dir, GRAPH_DIRNAME)
    infeasible_dir = os.path.join(output_dir, INFEASIBLE_DIRNAME)
    report: Dict[str, Any] = {"format": "gsb1109-verification-report-1",
                              "output_dir": output_dir, "checks": []}

    def add_check(check_id: str, ok: bool, details: Any = None) -> None:
        report["checks"].append({"id": check_id, "ok": bool(ok),
                                 "details": details or {}})

    table = SigningTable.from_json(os.path.join(output_dir,
                                                 "signing_table.json"))
    registry = TicketRegistry.from_json(os.path.join(output_dir,
                                                     "tickets.json"))
    archive = read_archive(graphs_dir)
    add_check("archive-reopen", len(archive.v1) == 5 and len(archive.v2) == 5,
              {"v1_graphs": sorted(archive.v1), "v2_graphs": sorted(archive.v2)})

    three_way = verify_three_way(archive)
    add_check("three-way-literal-epsilon-empty", three_way["ok"], three_way)

    fst_check = verify_fst_paper(os.path.join(graphs_dir, "fst_paper.dot"))
    add_check("fst-two-rule-preservation", fst_check["ok"], fst_check)

    credential = read_json(os.path.join(output_dir, "credential.json"))
    verdict_archive = _load_verdict_archive(
        os.path.join(output_dir, "verdicts.json"))
    old_automata = {name: loaded.automaton
                    for name, loaded in archive.v2.items()}
    plain_map = _plain_map(credential["approved_replacement_map"])
    new_automata = {name: rewrite_automaton(loaded.automaton, plain_map)
                    for name, loaded in archive.v2.items()}
    equivalence = evaluate_verdicts(old_automata, verdict_archive,
                                    replacement_map=plain_map,
                                    new_automata=new_automata)
    add_check("credential-archive-equivalence", equivalence["ok"],
              {"mismatches": equivalence["mismatches"],
               "records_checked": len(equivalence["records"])})

    candidate_ids = credential["search"].get("candidate_ticket_ids") \
        or scenario.TICKETS_A

    def artifact_gate(replacement_map):
        gated_new = {name: rewrite_automaton(loaded.automaton,
                                               replacement_map)
                     for name, loaded in archive.v2.items()}
        return evaluate_verdicts(old_automata, verdict_archive,
                                 replacement_map, new_automata=gated_new)

    reoptimized = optimize_issuance(
        issuance_id=credential["issuance_id"],
        required_category_ids=credential["required_categories"],
        table=table, registry=registry,
        candidate_ticket_ids=candidate_ids, gate=artifact_gate)
    minimum_matches = reoptimized.feasible and \
        reoptimized.optimal_ticket_ids == \
        credential["ticket_ids_in_selection_order"] and \
        reoptimized.ticket_count == credential["ticket_count"]
    add_check("credential-is-minimum-ticket-selection", minimum_matches,
              {"delivered": credential["ticket_ids_in_selection_order"],
               "reoptimized": reoptimized.optimal_ticket_ids,
               "ticket_count": credential["ticket_count"],
               "subsets_evaluated": reoptimized.subsets_evaluated})

    report_b = read_json(os.path.join(infeasible_dir,
                                       "issuance_b_report.json"))
    add_check("issuance-b-infeasible-as-documented",
              report_b["feasible"] is False and bool(report_b["conflicts"]),
              {"reasons": report_b["reasons"],
               "conflicts": report_b["conflicts"]})

    differences = read_json(os.path.join(infeasible_dir,
                                        "differences.json"))
    old_literal = archive.v2["small_entry_ok"].automaton
    corrupted = archive.v1["small_entry_ok"].automaton
    replay_rows: List[Dict[str, Any]] = []
    all_replayed = True
    for group in ("shortest_overall", "shortest_nonempty"):
        for entry in differences.get(group, []):
            replay = recheck_difference(old_literal, corrupted,
                                        entry["word"])
            confirmed = replay["disagrees"] and \
                replay["old_accepted"] == entry["old_accepted"] and \
                replay["new_accepted"] == entry["new_accepted"]
            all_replayed = all_replayed and confirmed
            replay_rows.append({"group": group, "word": entry["word"],
                                "confirmed": confirmed, **replay})
    add_check("difference-words-replay", all_replayed,
              {"replays": replay_rows})

    min_overall = find_shortest_difference_words(old_literal, corrupted)
    min_nonempty = find_shortest_difference_words(
        old_literal, corrupted, include_empty=False)
    minimality_ok = [item.word for item in min_overall] == \
        [item["word"] for item in differences["shortest_overall"]] and \
        [item.word for item in min_nonempty] == \
        [item["word"] for item in differences["shortest_nonempty"]]
    add_check("difference-words-are-shortest", minimality_ok,
              {"recomputed_overall": [item.word for item in min_overall],
               "recomputed_nonempty": [item.word for item in min_nonempty]})

    report["ok"] = all(check["ok"] for check in report["checks"])
    report["generated_at"] = _now()
    write_json(os.path.join(output_dir, "verification_report.json"), report)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pyformlang.label_issuance",
        description="Label sign-off, minimum-ticket credentials and "
                    "shortest difference words for the pyformlang ɛ "
                    "migration site.")
    subparsers = parser.add_subparsers(dest="command")
    build_parser = subparsers.add_parser("build", help="Build the delivery")
    build_parser.add_argument("--output", default="delivery",
                              help="Output directory (default: delivery)")
    verify_parser = subparsers.add_parser("verify",
                                          help="Verify an existing delivery")
    verify_parser.add_argument("--output", default="delivery")
    args = parser.parse_args(argv)

    command = args.command or "build"
    if command == "build":
        summary = build_delivery(args.output)
        print("Built delivery in %s" % summary["output_dir"])
        print("Minimum credential tickets (%d): %s"
              % (summary["minimum_ticket_count"],
                 ", ".join(summary["optimal_ticket_ids"])))
        print("Issuance B feasible: %s" % summary["issuance_b_feasible"])
        print("Shortest difference words: %s"
              % summary["shortest_difference_words"])
        print("Verification OK: %s" % summary["verification_ok"])
        return 0 if summary["verification_ok"] else 1
    if command == "verify":
        report = verify_delivery(args.output)
        for check in report["checks"]:
            print("[%s] %s" % ("PASS" if check["ok"] else "FAIL",
                               check["id"]))
        print("Verification OK: %s" % report["ok"])
        return 0 if report["ok"] else 1
    parser.error("unknown command: %s" % command)
    return 2


if __name__ == "__main__":
    sys.exit(main())
