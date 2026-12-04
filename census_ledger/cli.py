"""Command-line entry point: build v1 ledger, apply the approved ticket as v2,
run the broken-chain demo and the native LeuvenMapMatching cross-check, and
write all artifacts plus the Chinese report.

Usage:
    .venv/bin/python -m census_ledger.cli all [--no-native]
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from .catalog import (
    apply_ticket,
    diff_catalog_versions,
    load_amendments,
    load_catalog,
    pair_touches_bands,
)
from .chain import chain_from_dict, load_chain, load_observations, validate_chain
from .ledger import assemble_ledger_dict, compute_ledger
from .model import to_jsonable
from .native_check import run_native_verification
from .report import render_report

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASE_DIR = REPO_ROOT / "census_case" / "GSB1109-PERSONAL-59986"
DEFAULT_OUT_DIR = REPO_ROOT / "census_out"


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(to_jsonable(payload), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def build_scope(chain, catalog_v1, catalog_v2, diff, ticket) -> dict[str, Any]:
    changed_bands_by_edge = diff
    pair_scope = []
    recomputed = []
    retained = []
    for pair in chain.pairs:
        step_intervals = [
            (state.edge_id, state.t_from, state.t_to)
            for state in chain.states(pair.pair_id)
        ]
        hits = []
        for edge_id, bands in changed_bands_by_edge.items():
            hits.extend(pair_touches_bands(step_intervals, bands))
        affected = bool(hits)
        if affected:
            recomputed.append(pair.pair_id)
            edges_hit = sorted({hit["edge"] for hit in hits})
            bands_hit = sorted({tuple(hit["changed_band"]) for hit in hits})
            reason = (
                f"链实际经过受影响有向边 {edges_hit}，并与变更片段带 "
                f"{[list(band) for band in bands_hit]} 相交（{len(hits)} 处裁切），按签单 v2 重算该对"
            )
        else:
            changed_edges = sorted(changed_bands_by_edge.keys())
            reason = f"该对链只经过 {sorted({s.edge_id for s in chain.states(pair.pair_id)})}，" \
                     f"不经过变更边 {changed_edges} 及其片段，沿用 v1 结果"
            retained.append(pair.pair_id)
        pair_scope.append({
            "pair_id": pair.pair_id,
            "recomputed": affected,
            "hits": hits,
            "reason": reason,
        })
    changed_region_ids = sorted({
        band_region
        for bands in diff.values() for band in bands
        for band_region in band["new_region_ids"] + band["old_region_ids"]
        if band_region
    })
    return {
        "ticket_id": ticket["ticket_id"],
        "ticket_status": ticket["status"],
        "ticket_title": ticket["title"],
        "catalog_v1": catalog_v1.version,
        "catalog_v2": catalog_v2.version,
        "changed_edges": sorted(diff.keys()),
        "changed_region_ids": changed_region_ids,
        "recomputed_pairs": recomputed,
        "retained_pairs": retained,
        "pair_scope": pair_scope,
    }


def run_broken_demo(catalog) -> dict[str, Any]:
    bundle_path = DEFAULT_CASE_DIR / "broken_chain_example.json"
    raw = json.loads(bundle_path.read_text(encoding="utf-8"))
    broken_chain = chain_from_dict(raw)
    issues, gaps = validate_chain(broken_chain, catalog)
    ledger = compute_ledger(broken_chain, catalog, gaps=gaps)
    return {
        "case_id": broken_chain.case_id,
        "pair_id": broken_chain.pairs[0].pair_id if broken_chain.pairs else None,
        "issues": [
            {"severity": issue.severity, "code": issue.code, "pair_id": issue.pair_id,
             "message": issue.message, "detail": issue.detail}
            for issue in issues
        ],
        "gaps": gaps,
        "gap_summary": (
            f"{len(gaps)} 处断开；缺失连接边 "
            + ", ".join(edge for gap in gaps for edge in gap.get("missing_connector_edges", []))
            if gaps else "未发现断链"
        ),
        "evidence": [
            {"region_id": status.region_id, "status": status.status, "reason": status.reason,
             "supporting_pass_ids": status.supporting_pass_ids, "gap_codes": status.gap_codes}
            for status in ledger["evidence"]
        ],
        "totals": ledger["totals"],
        "pair_ledger_summary": [
            {"pair_id": pl.pair_id, "total_m": pl.total_m,
             "edge_rows": [{"edge": row.edge_id, "length_m": row.length_m} for row in pl.edge_rows],
             "pass_count": len(pl.passes)}
            for pl in ledger["pair_ledgers"]
        ],
    }


def run_all(*, with_native: bool = True, case_dir: Path = DEFAULT_CASE_DIR,
            out_dir: Path = DEFAULT_OUT_DIR) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)

    catalog_v1 = load_catalog(case_dir / "map_catalog_v1.json")
    observations, pairs = load_observations(case_dir / "observations.json")
    chain = load_chain(case_dir / "lattice_best_census_v1.json", observations, pairs)

    issues, gaps = validate_chain(chain, catalog_v1)
    if gaps:
        raise RuntimeError(f"主案例冻结链存在断链: {[gap['pair_id'] for gap in gaps]}")
    error_issues = [issue for issue in issues if issue.severity == "error"]
    if error_issues:
        raise RuntimeError(f"主案例链校验失败: {[issue.message for issue in error_issues]}")

    ledger_v1 = compute_ledger(chain, catalog_v1, gaps=gaps)
    ledger_v1_path = out_dir / "ledger_v1.json"
    write_json(ledger_v1_path, {
        "catalog_file": "census_case/GSB1109-PERSONAL-59986/map_catalog_v1.json",
        "chain_file": "census_case/GSB1109-PERSONAL-59986/lattice_best_census_v1.json",
        "validation_issues": [issue.__dict__ for issue in issues],
        "ledger": ledger_v1,
    })
    v1_sha = sha256_file(ledger_v1_path)

    tickets = load_amendments(case_dir / "amendments.json")
    ticket = next(ticket for ticket in tickets if ticket["status"] == "approved")
    catalog_v2 = apply_ticket(catalog_v1, ticket, new_version="v2-ticket-T-20261205-07")
    diff = diff_catalog_versions(catalog_v1, catalog_v2)
    scope = build_scope(chain, catalog_v1, catalog_v2, diff, ticket)
    scope["ledger_v1_artifact_sha256"] = v1_sha

    ledger_v2_full = compute_ledger(chain, catalog_v2, gaps=gaps)
    v2_pair_by_id = {pl.pair_id: pl for pl in ledger_v2_full["pair_ledgers"]}
    v1_pair_by_id = {pl.pair_id: pl for pl in ledger_v1["pair_ledgers"]}
    merged_pair_ledgers = []
    recompute_manifest = []
    for pair in chain.pairs:
        scope_item = next(item for item in scope["pair_scope"] if item["pair_id"] == pair.pair_id)
        if scope_item["recomputed"]:
            pair_ledger = v2_pair_by_id[pair.pair_id]
            source = "v2_recomputed"
        else:
            pair_ledger = v1_pair_by_id[pair.pair_id]
            source = "v1_retained"
        merged_pair_ledgers.append(pair_ledger)
        recompute_manifest.append({
            "pair_id": pair.pair_id,
            "result_source": source,
            "total_m": pair_ledger.total_m,
            "pass_records": len(pair_ledger.passes),
        })
    ledger_v2 = assemble_ledger_dict(chain, catalog_v2, merged_pair_ledgers, gaps=gaps)

    write_json(out_dir / "ledger_v2.json", {
        "catalog_file": "census_case/GSB1109-PERSONAL-59986/amendments.json#T-20261205-07",
        "ticket_id": ticket["ticket_id"],
        "note": "受影响观测对按 v2 目录重算；未受影响对直接沿用 ledger_v1 的冻结结果（result_source=v1_retained）。",
        "recompute_manifest": recompute_manifest,
        "ledger": ledger_v2,
    })
    write_json(out_dir / "recompute_manifest.json", scope)
    write_json(out_dir / "catalog_diff_v1_v2.json", {"ticket_id": ticket["ticket_id"], "changed_bands": diff})

    broken_report = run_broken_demo(catalog_v1)
    write_json(out_dir / "broken_chain_report.json", broken_report)

    if with_native:
        verification = run_native_verification(chain, catalog_v1)
    else:
        verification = {"skipped": True, "summary": {}}
    write_json(out_dir / "native_verification.json", verification)

    report_md = render_report(
        chain=chain,
        catalog_v1=catalog_v1,
        ledger_v1=ledger_v1,
        catalog_v2=catalog_v2,
        ledger_v2=ledger_v2,
        scope=scope,
        verification=verification,
        broken_report=broken_report,
    )
    report_path = out_dir / "census_report.md"
    report_path.write_text(report_md, encoding="utf-8")

    headline = {
        "pair_totals_v1": {pl.pair_id: pl.total_m for pl in ledger_v1["pair_ledgers"]},
        "county_p1_passes": [
            {
                "pass_id": record.pass_id,
                "edge": record.edge_id,
                "route_interval": list(record.route_interval_pair),
                "length_m": record.length_m,
                "entry_xy": list(record.entry_xy),
                "exit_xy": list(record.exit_xy),
            }
            for attribution in ledger_v1["region_attributions"]
            if attribution.region_id == "MR-BC-COUNTY"
            for record in attribution.passes if record.pair_id == "P-01"
        ],
        "county_gross_m_v1": next(a.gross_m for a in ledger_v1["region_attributions"]
                                 if a.region_id == "MR-BC-COUNTY"),
        "scope": {"recomputed": scope["recomputed_pairs"], "retained": scope["retained_pairs"]},
        "native_summary": verification.get("summary", {}),
        "broken_unevidenced": [s["region_id"] for s in broken_report["evidence"]
                               if s["status"] == "unevidenced_gap"],
        "artifacts": {
            "report": display_path(report_path),
            "ledger_v1": display_path(out_dir / "ledger_v1.json"),
            "ledger_v2": display_path(out_dir / "ledger_v2.json"),
        },
    }
    write_json(out_dir / "headline_numbers.json", headline)
    print(json.dumps(headline, ensure_ascii=False, indent=2))
    return headline


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Census mileage & maintenance attribution ledger")
    parser.add_argument("command", nargs="?", default="all", choices=["all"])
    parser.add_argument("--no-native", action="store_true", help="skip native LeuvenMapMatching replay")
    args = parser.parse_args(argv)
    run_all(with_native=not args.no_native)


if __name__ == "__main__":
    main()
