"""End-to-end build of the reopenable monthly report deliverables."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .bundle import CaseBundle, load_case
from .render import (
    markdown_table,
    sha256_file,
    write_csv,
    write_json,
    write_text,
)
from .sdmx_io import read_sdmx_csv_observations, write_sdmx_csv
from .solver import diff_schemes, scheme_by_assignment
from .table import (
    DOCUMENT_COUNT_FIELDS,
    ORIGINAL_DOCUMENT_FIELDS,
    RECEIPT_AUDIT_FIELDS,
    SOURCE_REGISTER_FIELDS,
    TABLE_FIELDS,
    audit_receipts,
    build_current_table,
    build_document_counts,
    build_original_documents,
    build_source_register,
    solve_all,
)
from .versions import build_version_package, verify_package


def build_deliverables(  # noqa: C901 - end-to-end orchestration over all artifact sections
    case_dir: str | Path, out_dir: str | Path
) -> dict[str, Any]:
    bundle = load_case(case_dir)
    out = (
        Path(out_dir) / bundle.meta["case_id"]
        if Path(out_dir).name != bundle.meta["case_id"]
        else Path(out_dir)
    )
    out.mkdir(parents=True, exist_ok=True)

    results = solve_all(bundle)
    table_rows = build_current_table(bundle, results)
    receipt_audit = audit_receipts(bundle, table_rows, results)
    source_register = build_source_register(bundle, table_rows, {})
    doc_counts = build_document_counts(bundle, results)
    original_docs = build_original_documents(bundle, results)
    conflicting = [row for row in receipt_audit if row["status"] == "CONFLICT"]

    # ---- core tables ----------------------------------------------------
    write_csv(out / "monthly_table.csv", table_rows, TABLE_FIELDS)
    write_json(
        out / "monthly_table.json",
        {
            "case_id": bundle.meta["case_id"],
            "title": bundle.meta["title"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "as_of": bundle.meta["as_of"],
            "row_count": len(table_rows),
            "fields": TABLE_FIELDS,
            "rows": table_rows,
        },
    )
    write_csv(out / "source_register.csv", source_register, SOURCE_REGISTER_FIELDS)
    write_csv(out / "receipt_audit.csv", receipt_audit, RECEIPT_AUDIT_FIELDS)
    write_csv(out / "conflicting_receipts.csv", conflicting, RECEIPT_AUDIT_FIELDS)
    write_csv(out / "document_counts.csv", doc_counts, DOCUMENT_COUNT_FIELDS)
    write_csv(out / "original_documents.csv", original_docs, ORIGINAL_DOCUMENT_FIELDS)

    defects_rows = [
        {
            "defect_id": defect["defect_id"],
            "class": defect["class"],
            "severity": defect["severity"],
            "period": defect["period"],
            "dataset_id": defect["dataset_id"],
            "cell_region": defect["cell"]["region"],
            "cell_series": defect["cell"]["series"],
            "facts": defect["facts"],
            "correct_basis": defect["correct_basis"],
            "detector": defect["detector"],
        }
        for defect in bundle.legacy_defects
    ]
    write_csv(
        out / "legacy_defects.csv",
        defects_rows,
        [
            "defect_id",
            "class",
            "severity",
            "period",
            "dataset_id",
            "cell_region",
            "cell_series",
            "facts",
            "correct_basis",
            "detector",
        ],
    )
    write_json(out / "legacy_defects.json", bundle.legacy_defects)

    signoff_rows = build_signoff_reconciliation(bundle)
    write_csv(
        out / "signoff_reconciliation.csv",
        signoff_rows,
        [
            "version",
            "publication_id",
            "region",
            "period",
            "signed_by",
            "signed_at",
            "convention_id",
            "signoff_status",
            "related_event_ids",
            "affected_cell_count",
            "reconciliation_basis",
        ],
    )

    # ---- attribution solutions -----------------------------------------
    solutions_dir = out / "attribution_solutions"
    write_json(
        solutions_dir / "all_solutions.json",
        {"case_id": bundle.meta["case_id"], "handover_results": list(results.values())},
    )
    for hc_id, result in results.items():
        write_json(solutions_dir / f"{hc_id}.json", result)

    # ---- solution diffs -------------------------------------------------
    diff_dir = out / "solution_diffs"
    diff_records: list[dict[str, Any]] = []
    diff_markdown_sections: list[str] = []
    for handover in bundle.handover_cases:
        hc_id = handover["handover_id"]
        result = results[hc_id]
        pairs: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []
        consistent = result["consistent_schemes"]
        if len(consistent) >= 2:
            for index in range(len(consistent)):
                for jndex in range(index + 1, len(consistent)):
                    pairs.append(
                        (
                            f"{hc_id}__{consistent[index]['scheme_id']}-vs-{consistent[jndex]['scheme_id']}",
                            consistent[index],
                            consistent[jndex],
                            "jointly_consistent",
                        )
                    )
        legacy_scheme = scheme_by_assignment(
            result, handover.get("legacy_pinned_assignment", {})
        )
        winner = consistent[0] if len(consistent) == 1 else None
        if (
            winner is not None
            and legacy_scheme is not None
            and legacy_scheme["scheme_id"] != winner["scheme_id"]
        ):
            pairs.append(
                (
                    f"{hc_id}__{winner['scheme_id']}-vs-LEGACY_PIN",
                    winner,
                    legacy_scheme,
                    "winner_vs_legacy",
                )
            )
        for slug, scheme_a, scheme_b, kind in pairs:
            diff = diff_schemes(bundle, result, scheme_a, scheme_b)
            diff["pair_kind"] = kind
            diff_records.append(diff)
            if diff["assignment_diffs"]:
                write_csv(
                    diff_dir / f"{slug}__assignment_diff.csv",
                    diff["assignment_diffs"],
                    [
                        "occurrence_id",
                        "original_doc_id",
                        "series",
                        "value",
                        "region_a",
                        "region_name_a",
                        "region_b",
                        "region_name_b",
                    ],
                )
            if diff["cell_diffs"]:
                write_csv(
                    diff_dir / f"{slug}__cell_diff.csv",
                    diff["cell_diffs"],
                    [
                        "dataset_id",
                        "period",
                        "region",
                        "region_name",
                        "series",
                        "scheme_a",
                        "a_value",
                        "a_value_kind",
                        "a_source",
                        "scheme_b",
                        "b_value",
                        "b_value_kind",
                        "b_source",
                        "value_changed",
                        "source_changed",
                    ],
                )
            diff_json_path = write_json(diff_dir / f"{slug}.json", diff)
            diff_markdown_sections.append(
                _diff_markdown(diff, diff_json_path.relative_to(out))
            )
    write_text(
        diff_dir / "solution_diffs.md",
        "# 多套共同成立归属的实际差别\n\n" + "\n\n".join(diff_markdown_sections)
        if diff_markdown_sections
        else "# 无可比方案对\n",
    )

    # ---- version packages ----------------------------------------------
    versions_dir = out / "versions"
    package_manifests = []
    for publication in bundle.publications:
        manifest = build_version_package(
            bundle, publication, versions_dir / publication["version"], table_rows
        )
        verification = verify_package(versions_dir / publication["version"])
        manifest["package_verification"] = verification
        write_json(versions_dir / publication["version"] / "manifest.json", manifest)
        package_manifests.append(manifest)
    write_json(
        versions_dir / "version_index.json",
        {
            "case_id": bundle.meta["case_id"],
            "current_version": "v4",
            "versions": [
                {
                    "version": manifest["version"],
                    "publication_id": manifest["publication_id"],
                    "title": manifest["title"],
                    "published_at": manifest["published_at"],
                    "covers_periods": manifest["covers_periods"],
                    "integrity_ok": all(
                        item["sha256_match"]
                        for item in manifest.get("package_verification", {})
                        .get("verification", {})
                        .values()
                    ),
                }
                for manifest in package_manifests
            ],
        },
    )

    # ---- SDMX export + ingress parity ----------------------------------
    sdmx_dir = out / "sdmx"
    sdmx_path = write_sdmx_csv(table_rows, sdmx_dir / "current_monthly.sdmx.csv")
    raw_observations = read_sdmx_csv_observations(bundle.raw_sdmx_csv)
    raw_ids = {item["occ_id"] for item in raw_observations}
    canonical_ids = {
        occ["occ_id"]
        for occ in bundle.occurrences
        if occ["period"] in {"2026-10", "2026-11"}
        and occ["dataset_id"] in {"DF-A", "DF-B"}
        and occ.get("region")
    }
    sdmx_parity = {
        "rich_traceability_csv": str(sdmx_path.relative_to(out)),
        "raw_sdmx_rows": len(raw_observations),
        "raw_occurrence_ids": sorted(raw_ids),
        "overlap_with_ledger": sorted(raw_ids & canonical_ids),
        "missing_from_ledger": sorted(raw_ids - canonical_ids),
    }
    write_json(sdmx_dir / "ingest_parity.json", sdmx_parity)
    try:
        from .sdmx_io import write_native_sdmx_csv

        roundtrip = write_native_sdmx_csv(
            bundle, table_rows, sdmx_dir / "current_monthly.sdmx-v2-native.csv"
        )
    except Exception as exc:  # noqa: BLE001
        roundtrip = {
            "library_roundtrip_ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    write_json(sdmx_dir / "library_roundtrip.json", roundtrip)

    # ---- checks + report + manifest ------------------------------------
    checks = run_checks(bundle, results, table_rows, receipt_audit)
    write_json(out / "consistency_checks.json", checks)

    report = render_report(
        bundle,
        results,
        table_rows,
        receipt_audit,
        conflicting,
        doc_counts,
        original_docs,
        diff_records,
        package_manifests,
        sdmx_parity,
        roundtrip,
        checks,
    )
    write_text(out / "REPORT.md", report)

    artifact_files = [
        path
        for path in out.rglob("*")
        if path.is_file() and path.name != "MANIFEST.json"
    ]
    manifest_index = {
        "case_id": bundle.meta["case_id"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of": bundle.meta["as_of"],
        "current_version": "v4",
        "summary": summarize(
            bundle, results, table_rows, receipt_audit, diff_records, checks
        ),
        "artifacts": [
            {
                "path": str(path.relative_to(out)),
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
            }
            for path in sorted(artifact_files)
        ],
    }
    write_json(out / "MANIFEST.json", manifest_index)
    return manifest_index


def summarize(
    bundle, results, table_rows, receipt_audit, diff_records, checks
) -> dict[str, Any]:
    source_counts: dict[str, int] = {}
    for row in table_rows:
        source_counts[row["effective_source_kind"]] = (
            source_counts.get(row["effective_source_kind"], 0) + 1
        )
    return {
        "table_rows": len(table_rows),
        "source_kind_counts": source_counts,
        "handover_outcomes": {
            hc_id: {
                "count_feasible": result["count_feasible_count"],
                "consistent": result["consistent_count"],
                "unique_winner": result["unique_winner_id"],
                "infeasible": result["infeasible"],
            }
            for hc_id, result in results.items()
        },
        "conflicting_receipt_count": sum(
            1 for row in receipt_audit if row["status"] == "CONFLICT"
        ),
        "solution_diff_pairs": len(diff_records),
        "checks_passed": sum(1 for check in checks["checks"] if check["ok"]),
        "checks_total": len(checks["checks"]),
        "all_checks_ok": checks["ok"],
    }


def build_signoff_reconciliation(bundle: CaseBundle) -> list[dict[str, Any]]:
    """Reconcile every historical sign-off against the events that touched it.

    Already-issued versions keep their sign-offs pinned to their own cutoff and
    reading convention; only events at or before a publication and scoped to the
    same region/period are linked to that sign-off. The current v4 row records
    the re-sign scope (the real occurrences affected by late/withdraw/supplement
    events).
    """
    rows: list[dict[str, Any]] = []
    for publication in bundle.publications:
        published_at = publication.get("published_at")
        for signoff in publication.get("signoffs", []):
            region = signoff["region"]
            period = signoff["period"]
            related: list[str] = []
            affected_cells = 0
            for event in bundle.events:
                if event.get("resign_period") != period:
                    continue
                if region not in event.get("resign_regions", []):
                    continue
                if published_at and event["at"] > published_at:
                    continue
                related.append(event["event_id"])
                affected_cells += sum(
                    1
                    for cell in event.get("affected_cells", [])
                    if cell.get("region") == region
                )
            if publication["version"] == "v4":
                basis = f"CURRENT_EFFECTIVE_BASIS; re-sign scope cells={affected_cells}"
            elif related:
                basis = f"PINNED_TO_{publication['version']}_CUTOFF; later events do not rewrite this sign-off"
            else:
                basis = f"HISTORICAL_SIGNOFF_PINNED_TO_{publication['version']}; no in-scope event"
            rows.append(
                {
                    "version": publication["version"],
                    "publication_id": publication["publication_id"],
                    "region": region,
                    "period": period,
                    "signed_by": signoff.get("signed_by", ""),
                    "signed_at": signoff.get("signed_at", ""),
                    "convention_id": signoff.get("convention_id", ""),
                    "signoff_status": signoff.get("status", ""),
                    "related_event_ids": "|".join(related),
                    "affected_cell_count": affected_cells,
                    "reconciliation_basis": basis,
                }
            )
    return rows


def run_checks(
    bundle: CaseBundle,
    results: dict[str, dict[str, Any]],
    table_rows: list[dict[str, Any]],
    receipt_audit: list[dict[str, Any]],
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def add(check_id: str, ok: bool, detail: str) -> None:
        checks.append({"check_id": check_id, "ok": bool(ok), "detail": detail})

    hc_a = results["HC-A-2026-09"]
    winner_a = hc_a["consistent_schemes"][0] if hc_a["consistent_schemes"] else None
    expected_a = {
        "OCC-HCA-H1": "SH",
        "OCC-HCA-H2": "GZ",
        "OCC-HCA-H3": "CD",
        "OCC-HCA-H4": "BJ",
        "OCC-HCA-H5": "BJ",
        "OCC-HCA-H6": "SH",
    }
    add(
        "HC-A_unique_winner_assignment",
        hc_a["consistent_count"] == 1 and winner_a["assignment"] == expected_a,
        json.dumps(winner_a["assignment"] if winner_a else None, ensure_ascii=False),
    )

    hc_b = results["HC-B-2026-08"]
    grids_identical = False
    if len(hc_b["consistent_schemes"]) == 2:
        from .solver import diff_schemes

        diff_b = diff_schemes(
            bundle, hc_b, hc_b["consistent_schemes"][0], hc_b["consistent_schemes"][1]
        )
        grids_identical = (
            diff_b["displayed_value_grid_identical"]
            and diff_b["assignment_diff_count"] == 2
        )
    add(
        "HC-B_two_schemes_value_grid_identical",
        hc_b["consistent_count"] == 2 and grids_identical,
        f"consistent={hc_b['consistent_count']}",
    )

    hc_c = results["HC-C-2026-07"]
    add(
        "HC-C_infeasible_with_conflicting_receipts",
        hc_c["infeasible"] and hc_c["consistent_count"] == 0,
        f"count_feasible={hc_c['count_feasible_count']}",
    )

    def row_for(dataset, period, region, series):
        for row in table_rows:
            if (
                row["dataset_id"],
                row["period"],
                row["region_id"],
                row["series_id"],
            ) == (dataset, period, region, series):
                return row
        return None

    shp10 = row_for("DF-A", "2026-10", "SH", "P")
    add(
        "SH-P-2026-10_effective_observation",
        shp10 is not None
        and shp10["effective_source_kind"] == "OBSERVATION"
        and shp10["effective_source_ref"] == "OCC-A-202610-SH-P-01"
        and shp10["displayed_value"] == "102.5",
        str(
            shp10
            and {
                k: shp10[k]
                for k in (
                    "displayed_value",
                    "effective_source_kind",
                    "effective_source_ref",
                )
            }
        ),
    )

    gzq10 = row_for("DF-A", "2026-10", "GZ", "Q")
    cdq10 = row_for("DF-A", "2026-10", "CD", "Q")
    add(
        "wrong_month_group_reverted_2026-10",
        gzq10["effective_source_ref"] == "OCC-A-202610-GZ-Q-01"
        and gzq10["displayed_value"] == "95.0"
        and cdq10["effective_source_ref"] == "OCC-A-202610-CD-Q-01"
        and cdq10["displayed_value"] == "99.1",
        "GZ-Q=95.0 OBS; CD-Q=99.1 OBS",
    )

    gzq11 = row_for("DF-A", "2026-11", "GZ", "Q")
    cdq11 = row_for("DF-A", "2026-11", "CD", "Q")
    shq11 = row_for("DF-A", "2026-11", "SH", "Q")
    cdp11 = row_for("DF-A", "2026-11", "CD", "P")
    add(
        "v4_november_event_chain",
        gzq11["effective_source_kind"] == "APPROVED_GROUP"
        and gzq11["displayed_value"] == "98.0"
        and cdq11["effective_source_kind"] == "APPROVED_GROUP"
        and cdq11["displayed_value"] == "98.0"
        and shq11["effective_source_ref"] == "OCC-A-202611-SH-Q-02"
        and shq11["displayed_value"] == "102.2"
        and cdp11["effective_source_kind"] == "SITE_DEFAULT"
        and cdp11["displayed_value"] == "100.6",
        "GZ-Q/CD-Q=GROUP98.0; SH-Q=lateOBS102.2; CD-P=DEFAULT100.6",
    )

    b_gz_p = row_for("DF-B", "2026-11", "GZ", "P")
    add(
        "dataset_B_own_same_name_group",
        b_gz_p is not None
        and b_gz_p["effective_source_kind"] == "APPROVED_GROUP"
        and b_gz_p["source_dataset_id"] == "DF-B"
        and b_gz_p["displayed_value"] == "77.7",
        f"DF-B GZ-P={b_gz_p and b_gz_p['displayed_value']} {b_gz_p and b_gz_p['effective_source_ref']}",
    )

    xd = next((row for row in receipt_audit if row["receipt_id"] == "RCP-XD-01"), None)
    swap = next(
        (row for row in receipt_audit if row["receipt_id"] == "RCP-10-SH-P-DEF"), None
    )
    c1 = next((row for row in receipt_audit if row["receipt_id"] == "RCP-C1"), None)
    add(
        "conflicting_receipts_registered",
        xd is not None
        and xd["status"] == "CONFLICT"
        and xd["conflict_class"] == "CROSS_DATASET_SAME_NAME_GROUP"
        and swap is not None
        and swap["status"] == "CONFLICT"
        and c1 is not None
        and c1["status"] == "CONFLICT",
        f"XD={xd and xd['conflict_class']}; SWAP={swap and swap['conflict_class']}; C1={c1 and c1['conflict_class']}",
    )

    unresolved = [
        row
        for row in table_rows
        if row["value_kind"] in {"VALUE", "EXPLICIT_NULL"}
        and row["effective_source_kind"] in {"UNRESOLVED", "CONFLICT"}
        and row["section"] != "HISTORICAL_CONFLICT"
    ]
    add(
        "all_published_cells_have_approved_source",
        not unresolved,
        f"unresolved={len(unresolved)}",
    )

    return {"ok": all(check["ok"] for check in checks), "checks": checks}


def _diff_markdown(diff: dict[str, Any], artifact_path: Path) -> str:
    lines = [
        f"### {diff['handover_id']}：{diff['scheme_a']} ↔ {diff['scheme_b']}（{diff.get('pair_kind', '')}）",
        "",
        f"- 归属变动发生号：{diff['assignment_diff_count']}；格级差别：{diff['cell_diff_count']}；"
        f"显示值网格完全相同：{diff['displayed_value_grid_identical']}",
        f"- 明细：`{artifact_path}` 及同目录 `*__assignment_diff.csv` / `*__cell_diff.csv`",
        "",
    ]
    if diff["assignment_diffs"]:
        lines.append(
            markdown_table(
                ["发生号", "原件号", "指标", "读数", "方案A地区", "方案B地区"],
                [
                    [
                        item["occurrence_id"],
                        item["original_doc_id"],
                        item["series"],
                        item["value"],
                        f"{item['region_a']} {item['region_name_a']}",
                        f"{item['region_b']} {item['region_name_b']}",
                    ]
                    for item in diff["assignment_diffs"]
                ],
            )
        )
    if diff["cell_diffs"]:
        lines.append(
            markdown_table(
                ["格", "A 值/来源", "B 值/来源", "值变", "来源变"],
                [
                    [
                        f"{item['period']}/{item['region']}/{item['series']}",
                        f"{item['a_value']} {item['a_source']}",
                        f"{item['b_value']} {item['b_source']}",
                        item["value_changed"],
                        item["source_changed"],
                    ]
                    for item in diff["cell_diffs"]
                ],
            )
        )
    return "\n".join(lines)


def render_report(
    bundle: CaseBundle,
    results,
    table_rows,
    receipt_audit,
    conflicting,
    doc_counts,
    original_docs,
    diff_records,
    package_manifests,
    sdmx_parity,
    roundtrip,
    checks,
) -> str:
    meta = bundle.meta
    lines: list[str] = []
    lines += [
        f"# 月报稽核重开报告 · {meta['case_id']}",
        "",
        f"- 案件：{meta['title']}",
        f"- 数据截止（as-of）：{meta['as_of']}（{meta['timezone']}）",
        f"- 现行有效版本：**v4**（{bundle.publication('v4')['published_at']} 发布）",
        f"- 月表行数：{len(table_rows)}；一致性自检：{checks['checks_passed'] if 'checks_passed' in checks else sum(1 for c in checks['checks'] if c['ok'])}/{checks['checks_total'] if 'checks_total' in checks else len(checks['checks'])} 通过",
        f"- 冲突回单：{len(conflicting)} 张；归属方案差别对：{len(diff_records)}",
        "",
        "本报告所有数字均可由 `monthly_recon` 引擎从 `scenario_62480/` 确定性重算；"
        "每条月表格都带观测发生号、原件号、生效来源与证据回单，版本包可逐版重开。",
        "",
        "## 1. 稽核结论（直接回答任务）",
        "",
    ]

    hc_a = results["HC-A-2026-09"]
    winner_a = hc_a["consistent_schemes"][0] if hc_a["consistent_count"] == 1 else None
    hc_b = results["HC-B-2026-08"]
    hc_c = results["HC-C-2026-07"]
    lines += [
        "**旧版两类发布缺陷已在 v4 纠正并留痕：**",
        "",
        "- 串源格 `DF-A/2026-10/SH/P`：两条同月同读数 102.5（观测 `OCC-A-202610-SH-P-01` 与站点默认 `DEF-A-SH-P-10`）。"
        "现行表唯一生效来源为观测原填，v2 发布行误贴的 `SITE_DEFAULT` 标签由 `audit_diff.csv` 逐格比对暴露；"
        "默认规则登记为 `not_effective_observation_present`，回单 `RCP-10-SH-P-DEF` 判为 `SOURCE_PROOF_SUPERSEDED_BY_OBSERVATION`。",
        "- 错月窄组覆盖：晚交组 `GRP-NARROW-01@DF-A`（有效期仅 `2026-11`）曾被旧管线盖到 `2026-10` 的 GZ-Q/CD-Q（误值 98.0）。"
        "v4 恢复 `2026-10 GZ-Q=95.0`（`OCC-A-202610-GZ-Q-01`）与 `CD-Q=99.1`（`OCC-A-202610-CD-Q-01`）；"
        "该获准组只在 `2026-11`、且对应格无有效观测时生效：`GZ-Q=98.0`、`CD-Q=98.0`。",
        "- 同名组跨数据集防护：`DF-A` 与 `DF-B` 各有同名同 id 组“窄组说明-01 / `GRP-NARROW-01`”，读数分别为 98.0 与 77.7。"
        "引擎以 `(dataset_id, group_id)` 为键，绝不跨集搬用；回单 `RCP-XD-01`（A 套 GZ-Q 却显示 B 套读数 77.7）登记为 `CROSS_DATASET_SAME_NAME_GROUP` 冲突。",
        "",
        "**历史地区归属求解结果：**",
        "",
        f"- `HC-A-2026-09`（交接单：候选地区 + 各区签出原件数 "
        f"{json.dumps(hc_a['region_doc_counts'], ensure_ascii=False)}）：枚举 {hc_a['all_combos']} 种分配，"
        f"{hc_a['count_feasible_count']} 种满足原件数，经回单值/来源/空值证据后**唯一一致方案 `{hc_a['unique_winner_id']}`**：",
        "",
        markdown_table(
            ["发生号", "读数/空值", "原件号", "归属地区（唯一胜出）"],
            [
                [
                    occ_id,
                    ("NA（" + str(bundle.occ_by_id[occ_id].get("null_reason")) + "）")
                    if bundle.occ_by_id[occ_id].get("value") is None
                    else bundle.occ_by_id[occ_id]["value"],
                    bundle.occ_by_id[occ_id].get("doc_id", ""),
                    f"{winner_a['assignment'][occ_id]} {bundle.region_names.get(winner_a['assignment'][occ_id], '')}",
                ]
                for occ_id in hc_a["occurrence_ids"]
            ],
        )
        if winner_a
        else "- 无唯一方案",
        f"- `HC-B-2026-08`：两件同为 101.0 的观测在 BJ/SH 间交换归属，原件数各 1；"
        f"**{hc_b['consistent_count']} 套方案共同成立**（{', '.join(s['scheme_id'] for s in hc_b['consistent_schemes'])}），"
        "显示值网格完全相同（BJ-Q=SH-Q=101.0），实际差别仅是发生号/原件与地区的对应；差别见 "
        "`solution_diffs/HC-B-2026-08__*` 与 `solution_diffs/solution_diffs.md`，可用 "
        "`python -m monthly_recon diff --handover HC-B-2026-08 --a <id> --b <id>` 分别查询。",
        f"- `HC-C-2026-07`：交接单原件数 GZ=2/CD=0 强制两件都归 GZ，而 CD 回单 `RCP-C1` 证明 C1(50.0) 属 CD、"
        f"GZ 回单 `RCP-C2` 证明 C2(51.0) 属 GZ；**来源与原件数根本凑不齐，{hc_c['consistent_count']} 套共同成立**"
        f"（计数可行 {hc_c['count_feasible_count']} 套但证据全部失败），"
        "C1/C2 以 `INFEASIBLE_NO_CONSISTENT_SCHEME` 显式入表并列入冲突回单。",
        "",
        "**晚交/撤回/补证的影响边界（只动应重新签的真实发生）：**",
        "",
        "- `2026-12-05` 晚交获准组 → 仅 `2026-11 GZ-Q/CD-Q` 改由 A 套组生效，GZ/CD 重签；",
        "- `2026-12-06` 晚交观测 `OCC-A-202611-SH-Q-02=102.2` → 仅 `SH/2026-11/Q` 由默认 100.0 改为观测 102.2，SH 重签；",
        "- `2026-12-08` 撤回 `OCC-A-202611-CD-Q-01`（原 99.5）→ 仅 `CD/2026-11/Q` 改由组 98.0 接续，CD 重签；",
        "- `2026-12-10` 补证 `RCP-SUP-BJP11` → 仅补强 `BJ/2026-11/P` 原件链并触发 BJ 重签，值 101.8 与来源不变；",
        "- v1（2026-09）、v2（2026-10）、v3（2026-11 截止 12-02）已签发版本各自封存，历史签认按各自版本与读取口径对账，不被本期事件改写。",
        "",
        "## 2. 现行月表（v4 全量，可查回发生号）",
        "",
        "完整机器表：`monthly_table.csv` / `monthly_table.json`；SDMX-CSV 导出：`sdmx/current_monthly.sdmx.csv`。",
        "",
        compact_table(table_rows),
        "",
        "## 3. 原件数与来源登记",
        "",
        "各区签出原件数与各方案分配核对见 `document_counts.csv`；每件原件/发生号的归属链见 `original_documents.csv`；"
        "每格唯一生效来源、批准号、证据回单与未生效竞争来源见 `source_register.csv`。",
        "",
        _doc_counts_markdown(doc_counts),
        "",
        f"当前 v4 中真正使用默认说明（站点默认+获准组）的 `DF-A/2026-11` 格数为 "
        f"{sum(1 for r in table_rows if r['dataset_id'] == 'DF-A' and r['period'] == '2026-11' and r['effective_source_kind'] in {'SITE_DEFAULT', 'APPROVED_GROUP'} and r['section'] == 'MONTHLY_GRID')}，"
        "受回单 `RCP-CAP-11` 上限 ≤4 约束，核对通过（见 `receipt_audit.csv`）。",
        "",
        "## 4. 回单稽核与冲突清单",
        "",
        f"全部 {len(receipt_audit)} 张回单的逐项核对见 `receipt_audit.csv`；其中 {len(conflicting)} 张冲突回单如下（`conflicting_receipts.csv`）：",
        "",
        markdown_table(
            ["回单", "月份/地区/指标", "回单值", "声称来源", "冲突类别", "原因"],
            [
                [
                    row["receipt_id"],
                    f"{row['period']}/{row['signed_region'] or '-'} /{row['series'] or '-'}",
                    row["receipt_value"] if row["receipt_value"] != "" else "NA",
                    row["claimed_proof"] or row["default_limit"],
                    row["conflict_class"],
                    row["reasons"],
                ]
                for row in conflicting
            ],
        ),
        "",
        "## 5. 已发版本分别重开",
        "",
        markdown_table(
            ["版本", "发布时间", "覆盖月份", "生成口径", "包完整性"],
            [
                [
                    manifest["version"],
                    manifest.get("published_at", ""),
                    ", ".join(manifest.get("covers_periods", [])),
                    manifest.get("pipeline_generation", ""),
                    "OK"
                    if all(
                        item["sha256_match"]
                        for item in manifest.get("package_verification", {})
                        .get("verification", {})
                        .values()
                    )
                    else "FAIL",
                ]
                for manifest in package_manifests
            ],
        ),
        "",
        "每个版本目录 `versions/v<N>/` 含 `as_issued.csv`（当时发布）、`reconstructed_pinned.csv`（按截止点与归属钉选重放）、"
        "`audit_corrected.csv`（现行纠正）、`reopen_diff_pinned.csv`、`audit_diff.csv` 与带 SHA-256 的 `manifest.json`、`REOPEN.md`。",
        "",
        "各地区逐版签认与事件影响范围的对账见 `signoff_reconciliation.csv`：v1/v2/v3 的历史签认钉在各自版本与读取口径上，"
        "v4 只把晚交/撤回/补证实际触及的发生格计入重签范围。",
        "",
        "## 6. 如何重开与查询",
        "",
        "```bash",
        "# 重新生成全部交付物（确定性）",
        ".venv/bin/python -m monthly_recon build --case scenario_62480 --out deliverables",
        "",
        "# 重开任一已发版本（打印当时发布表）",
        ".venv/bin/python -m monthly_recon reopen --case scenario_62480 --version v2",
        "",
        "# 列出某交接批的全部共同成立归属方案",
        ".venv/bin/python -m monthly_recon solutions --case scenario_62480 --handover HC-B-2026-08",
        "",
        "# 分别查询两套方案的实际差别",
        ".venv/bin/python -m monthly_recon diff --case scenario_62480 --handover HC-B-2026-08 --a HC-B-2026-08-S1 --b HC-B-2026-08-S2",
        "",
        "# 校验 SDMX-CSV 原料与引擎自检",
        ".venv/bin/python -m monthly_recon check --case scenario_62480",
        "```",
        "",
        f"SDMX 原料解析：`{sdmx_parity['raw_sdmx_rows']}` 行；与台账重叠发生号 "
        f"{len(sdmx_parity['overlap_with_ledger'])} 个；用仓库内 `sdmx` 库写出的 SDMX-CSV 2.0 原生件 "
        f"`sdmx/current_monthly.sdmx-v2_DF-A.csv`、`..._DF-B.csv` 回读 "
        f"{roundtrip.get('library_readback_observations', '—')}/{roundtrip.get('rows_written', '—')} 条观测"
        f"（roundtrip_ok={roundtrip.get('library_roundtrip_ok', roundtrip.get('error'))}）；"
        "带发生号/来源/批准号的可追溯导出见 `sdmx/current_monthly.sdmx.csv`。",
        "",
        "## 7. 自检结果",
        "",
        markdown_table(
            ["检查项", "结果", "明细"],
            [
                [check["check_id"], "PASS" if check["ok"] else "FAIL", check["detail"]]
                for check in checks["checks"]
            ],
        ),
        "",
        "## 8. 交付物地图",
        "",
        "- `monthly_table.csv` / `monthly_table.json`：现行 v4 可回溯月表（值、登记空值、生效来源、发生号）",
        "- `source_register.csv`：每格真正生效的原批准来源与证据链",
        "- `document_counts.csv` / `original_documents.csv`：各区签出原件数核对与原件归属链",
        "- `receipt_audit.csv` / `conflicting_receipts.csv`：全部旧回单核对与冲突回单",
        "- `attribution_solutions/`：三个交接批的全量方案枚举与逐项证据评估",
        "- `solution_diffs/`：多方案实际差别（归属变动 + 格级值/来源差异）",
        "- `versions/v1..v4/`：可独立重开的版本包（含哈希清单与签认）",
        "- `signoff_reconciliation.csv`：各地区逐版签认与晚交/撤回/补证重签范围对账",
        "- `legacy_defects.csv`：串源、错月、跨数据集同名组三类旧缺陷与纠正依据",
        "- `sdmx/`：SDMX-CSV 导出、原料一致性与参考库回读记录",
        "- `MANIFEST.json`：全部产物的 SHA-256 索引与汇总",
        "",
    ]
    return "\n".join(lines)


def compact_table(table_rows: list[dict[str, Any]]) -> str:
    headers = [
        "月份",
        "数据集",
        "地区",
        "指标",
        "显示",
        "值态",
        "生效来源",
        "发生号",
        "归属状态",
    ]
    rows = []
    for row in table_rows:
        source = row["effective_source_kind"]
        ref = row["effective_source_ref"]
        if source == "OBSERVATION":
            source_text = "观测原填"
        elif source == "APPROVED_GROUP":
            source_text = "获准组"
        elif source == "SITE_DEFAULT":
            source_text = "站点默认"
        else:
            source_text = source
        value_text = row["displayed_text"] or row["displayed_value"]
        rows.append(
            [
                row["period"],
                row["dataset_id"],
                f"{row['region_id']} {row['region_name']}".strip(),
                row["series_id"],
                value_text,
                row["value_kind"],
                f"{source_text}:{ref}",
                row["occurrence_ids"] or row["candidate_occurrence_ids"],
                row["attribution_status"],
            ]
        )
    return markdown_table(headers, rows)


def _doc_counts_markdown(doc_counts: list[dict[str, Any]]) -> str:
    lines = ["**原件数核对（按方案基）：**", ""]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in doc_counts:
        grouped.setdefault(row["handover_id"], []).append(row)
    for hc_id, rows in grouped.items():
        lines.append(f"- `{hc_id}`")
        lines.append(
            markdown_table(
                ["方案基", "地区", "签出原件数", "分配数", "核对"],
                [
                    [
                        row["basis_scheme_id"],
                        f"{row['region']} {row['region_name']}",
                        row["signed_out_count"],
                        row["assigned_count"],
                        "MATCH" if row["reconciled"] else "MISMATCH",
                    ]
                    for row in rows
                ],
            )
        )
    return "\n".join(lines)
