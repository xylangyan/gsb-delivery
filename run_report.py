"""Run every signed business document and print the offline claim report.

Usage::

    python run_report.py            # human-readable summary
    python run_report.py --json     # machine-readable report

The report is fully offline and version-pinned: each document is answered
against the catalogue version and language recorded on its signature.
"""

from __future__ import annotations

import argparse
import json
import os

from shipment_claim.crosscheck import reconcile
from shipment_claim.registry import VersionedRegistry

ROOT = os.path.dirname(os.path.abspath(__file__))
ARCHIVES = os.path.join(ROOT, "shipment_claim", "archives")
LOCALES = os.path.join(ROOT, "src", "pycountry", "locales")
MANIFESTS = os.path.join(ROOT, "shipment_claim", "manifests")


def build_report() -> dict:
    registry = VersionedRegistry(ARCHIVES, LOCALES, MANIFESTS)
    report = {
        "versions": registry.versions,
        "resolutions": [],
        "continuity": [],
        "readback": [],
        "code_collisions": [],
        "reconciliation": [],
    }

    for document in registry.documents:
        local_name = document["local_name"]
        resolution = registry.resolve(document["document_id"], local_name)
        report["resolutions"].append(
            {
                "document_id": resolution.document_id,
                "version": resolution.version,
                "language": resolution.language,
                "query": resolution.query,
                "status": resolution.status,
                "candidates": [
                    {
                        "region_code": c.region_code,
                        "country_code": c.country_code,
                        "country_name": c.country_name,
                        "region_type": c.region_type,
                        "canonical_label": c.canonical_label,
                        "actual_label": c.actual_label,
                        "ancestor_chain": list(c.ancestor_chain),
                        "supported_by": list(c.supported_by),
                    }
                    for c in resolution.candidates
                ],
                "rejected": [
                    {
                        "region_code": r.region_code,
                        "country_code": r.country_code,
                        "reason": r.reason,
                        "detail": r.detail,
                    }
                    for r in resolution.rejected
                ],
                "notes": resolution.notes,
            }
        )
        report["reconciliation"].append(
            reconcile(registry, document["document_id"], local_name)
        )

    report["continuity"].append(
        registry.trace_station("STN-FR59", "2025-01-15")
    )
    report["continuity"].append(
        registry.trace_station("STN-UNAUTHORIZED", "2025-01-15")
    )
    report["readback"].append(registry.readback("STN-FR59", "nl"))
    report["readback"].append(registry.readback("STN-BONAIRE"))
    report["code_collisions"].append(registry.historic_code_collision("BQ"))
    report["code_collisions"].append(registry.historic_code_collision("CS"))
    return report


def print_summary(report: dict) -> None:
    print("Offline versioned claim report")
    print("catalogues:", ", ".join(report["versions"]))
    print()
    print("== Document resolutions ==")
    for item in report["resolutions"]:
        print(
            f"[{item['status'].upper():8}] {item['document_id']} "
            f"v={item['version']} lang={item['language']} "
            f"query={item['query']!r}"
        )
        for candidate in item["candidates"]:
            chain = " > ".join(candidate["ancestor_chain"]) or "(top-level)"
            print(
                f"    candidate {candidate['region_code']} "
                f"({candidate['country_code']} {candidate['country_name']}) "
                f"label={candidate['actual_label']!r} chain={chain}"
            )
        for rejected in item["rejected"]:
            print(
                f"    rejected  {rejected['region_code']} "
                f"reason={rejected['reason']}"
            )
        for note in item["notes"]:
            print(f"    note      {note}")
    print()
    print("== Identity continuity ==")
    for item in report["continuity"]:
        print(f"  {item['station_id']}: {item['outcome']} {item.get('reason', '')}")
    print()
    print("== Warehouse read-back ==")
    for item in report["readback"]:
        if item.get("resolved"):
            print(
                f"  {item['station_id']}: {item['region_code']} "
                f"type={item['region_type']!r} "
                f"actual_label={item['actual_label']!r} v={item['version']}"
            )
        else:
            print(f"  {item['station_id']}: unresolved ({item.get('detail', '')})")
    print()
    print("== Reused-code collisions (distinct objects) ==")
    for item in report["code_collisions"]:
        current = item["current"]
        current_text = (
            f"{current['alpha_3']} {current['name']}" if current else "(absent)"
        )
        historic = "; ".join(
            f"{h['alpha_4']} {h['name']} (wd {h['withdrawal_date']}; "
            f"catalogues {','.join(h['versions'])})"
            for h in item["historic"]
        )
        print(f"  {item['alpha_2']}: current={current_text} | historic={historic}")
    print()
    all_ok = all(item["all_ok"] for item in report["reconciliation"])
    print(f"== Real-pycountry reconciliation: {'ALL MATCH' if all_ok else 'FAIL'} ==")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true",
                        help="emit the full machine-readable report")
    args = parser.parse_args()
    report = build_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print_summary(report)


if __name__ == "__main__":
    main()
