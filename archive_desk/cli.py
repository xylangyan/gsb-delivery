import argparse
import os
from typing import Any, Dict, List, Optional

from archive_desk.document_builder import build_document
from archive_desk.io import (
    emit_stage,
    native_rdf_available,
    reconcile,
    write_report_payload,
)
from archive_desk.model import WorkOrderError, load_work_order
from archive_desk.planner import assert_work_order_integrity, plan_stages, validate_reference_graph


def _registration_rows(plan) -> List[Dict[str, Any]]:
    rows = []
    for registration in plan.registrations:
        rows.append(
            {
                "versions": registration.versions,
                "document_ref_id": registration.document_ref_id,
                "document_uri": registration.uri,
                "rdf_node": registration.node(),
                "archive_ids": registration.archive_ids,
                "checksums": {
                    version: f"{checksum.algorithm}:{checksum.value}"
                    for version, checksum in registration.checksums.items()
                },
                "tail_id": registration.tail_id,
                "candidate_label": registration.candidate_label,
                "fee": registration.fee,
                "evidence_backed": registration.evidence_backed,
                "original_document_ref_aliases": registration.aliases,
                "warnings": registration.warnings,
            }
        )
    return rows


def run(
    work_order_path: str,
    out_dir: str,
    plan_only: bool = False,
    selected_stages: Optional[List[int]] = None,
) -> Dict[str, Any]:
    work_order = load_work_order(work_order_path)
    assert_work_order_integrity(work_order)
    graph_check = validate_reference_graph(work_order)
    plans, shadows = plan_stages(work_order)

    os.makedirs(out_dir, exist_ok=True)
    native_rdf = native_rdf_available()
    report: Dict[str, Any] = {
        "work_order": os.path.abspath(work_order_path),
        "plan_only": plan_only,
        "reference_graph_check": graph_check,
        "native_rdf_backend_available": native_rdf,
        "rdf_reader_mode": "native-spdx-tools" if native_rdf else "stdlib-fallback",
        "rdf_verification_note": (
            "rdflib is installed; RDF outputs are written and re-read by the native spdx-tools RDF backend."
            if native_rdf
            else "rdflib is not installed in this offline environment, so the native spdx-tools RDF backend "
            "cannot run; RDF outputs are written and re-read by the stdlib fallback that mirrors the native "
            "graph term for term. Install rdflib and re-run to obtain native RDF verification without any "
            "other change."
        ),
        "stages": [],
        "namespace_shadow_probes": [
            {
                "candidate_label": probe.label,
                "uri": probe.uri,
                "version": probe.version,
                "merged_document_namespace": probe.document_namespace,
                "rdf_node": probe.node,
                "resolved_as_local_element": probe.resolved_as_local,
                "note": probe.note,
            }
            for probe in shadows
        ],
    }

    if plan_only:
        report["stages"] = [_plan_summary(plan) for plan in plans]
        report_path = os.path.join(out_dir, "reconciliation-report.json")
        write_report_payload(report_path, report)
        return report

    for plan in plans:
        if selected_stages is not None and plan.stage_number not in selected_stages:
            continue
        document, unredeemable = build_document(work_order, plan)
        format_results, writers = emit_stage(work_order, plan, document, out_dir)
        reconciliation_rows = reconcile(work_order, plan, format_results)
        stage_report = _plan_summary(plan)
        stage_report.update(
            {
                "unredeemable_claims": unredeemable,
                "writers": writers,
                "outputs": {result.format: result.path for result in format_results},
                "readers": {result.format: result.reader for result in format_results},
                "native_read": {result.format: result.native_read for result in format_results},
                "reconciliation": reconciliation_rows,
                "read_failures": [
                    failure for result in format_results for failure in result.failures
                ],
            }
        )
        report["stages"].append(stage_report)

    report_path = os.path.join(out_dir, "reconciliation-report.json")
    write_report_payload(report_path, report)
    return report


def _plan_summary(plan) -> Dict[str, Any]:
    return {
        "stage_number": plan.stage_number,
        "name": plan.name,
        "withdrawn_candidate_labels": plan.withdrawn_labels,
        "total_fee": plan.total_fee,
        "registrations": _registration_rows(plan),
        "node_collisions": [
            {
                "rdf_node": collision.node,
                "versions": collision.versions,
                "claim_ids": collision.claim_ids,
            }
            for collision in plan.collisions
        ],
        "unfulfillable_claim_ids": plan.unfulfillable_claim_ids,
        "warnings": plan.warnings,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Merge verified SPDX 2.3 external-document relationships into one register and emit minimal-fee "
            "JSON and RDF/XML outputs without accessing document addresses."
        )
    )
    parser.add_argument("work_order", help="path to the work order JSON (manifests, claims, local evidence)")
    parser.add_argument(
        "-o",
        "--out-dir",
        default="archive-output",
        help="directory for the merged JSON/RDF outputs and the reconciliation report",
    )
    parser.add_argument(
        "--plan-only",
        action="store_true",
        help="only run reference-graph and URI decomposition validation; do not serialize any document",
    )
    parser.add_argument(
        "--stages",
        help="comma-separated stage numbers to fully serialize (default: all stages)",
    )
    args = parser.parse_args()
    selected_stages = (
        [int(number) for number in args.stages.split(",") if number] if args.stages else None
    )
    try:
        report = run(args.work_order, args.out_dir, args.plan_only, selected_stages)
    except WorkOrderError as error:
        parser.exit(2, f"work order rejected: {error}\n")
    graph_check = report["reference_graph_check"]
    print(
        "reference graph: "
        f"{len(graph_check['node_owners'])} nodes, "
        f"{len(graph_check['ambiguous_nodes'])} ambiguous, "
        f"{len(graph_check['namespace_shadow_candidate_labels'])} namespace-shadow candidates, "
        f"{len(graph_check['findings'])} findings"
    )
    for stage in report["stages"]:
        print(
            f"stage {stage['stage_number']} {stage['name']}: fee={stage['total_fee']} "
            f"registrations={len(stage['registrations'])} "
            f"unredeemable={len(stage.get('unredeemable_claims', []))} "
            f"collisions={len(stage['node_collisions'])} "
            f"read_failures={len(stage.get('read_failures', []))}"
        )
    print(f"report: {os.path.abspath(os.path.join(args.out_dir, 'reconciliation-report.json'))}")
    print(f"native RDF backend available: {report['native_rdf_backend_available']}")
    if not report["native_rdf_backend_available"]:
        print("RDF verified via stdlib fallback only; install rdflib to enable native spdx-tools RDF re-read.")


if __name__ == "__main__":
    main()
