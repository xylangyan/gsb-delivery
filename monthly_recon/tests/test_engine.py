"""Tests for the GSB1109-PERSONAL-62480 monthly reconciliation engine."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from monthly_recon.bundle import load_case
from monthly_recon.cli import main as cli_main
from monthly_recon.pipeline import build_deliverables, run_checks
from monthly_recon.provenance import resolve_cell
from monthly_recon.sdmx_io import read_sdmx_csv_observations, write_native_sdmx_csv
from monthly_recon.solver import diff_schemes
from monthly_recon.table import (
    audit_receipts,
    build_current_table,
    solve_all,
)
from monthly_recon.versions import verify_package

WORKSPACE = Path(__file__).resolve().parents[2]
CASE_DIR = WORKSPACE / "scenario_62480"

EXPECTED_HC_A_WINNER = {
    "OCC-HCA-H1": "SH",
    "OCC-HCA-H2": "GZ",
    "OCC-HCA-H3": "CD",
    "OCC-HCA-H4": "BJ",
    "OCC-HCA-H5": "BJ",
    "OCC-HCA-H6": "SH",
}


@pytest.fixture(scope="module")
def bundle():
    return load_case(CASE_DIR)


@pytest.fixture(scope="module")
def results(bundle):
    return solve_all(bundle)


@pytest.fixture(scope="module")
def table_rows(bundle, results):
    return build_current_table(bundle, results)


def _row(rows, dataset, period, region, series):
    for row in rows:
        if (row["dataset_id"], row["period"], row["region_id"], row["series_id"]) == (
            dataset,
            period,
            region,
            series,
        ):
            return row
    raise AssertionError(f"cell not found: {dataset} {period} {region} {series}")


def test_bundle_loads_all_ledgers(bundle):
    assert bundle.meta["case_id"] == "GSB1109-PERSONAL-62480"
    assert len(bundle.occurrences) == 28
    assert len(bundle.receipts) == 16
    assert len(bundle.handover_cases) == 3
    assert len(bundle.publications) == 4
    assert {group["group_id"] for group in bundle.groups} == {"GRP-NARROW-01"}
    assert {group["dataset_id"] for group in bundle.groups} == {"DF-A", "DF-B"}


def test_hc_a_unique_source_consistent_winner(bundle, results):
    result = results["HC-A-2026-09"]
    assert result["all_combos"] == 64
    assert result["count_feasible_count"] == 4
    assert result["consistent_count"] == 1
    winner = result["consistent_schemes"][0]
    assert winner["assignment"] == EXPECTED_HC_A_WINNER
    assert winner["scheme_id"] == "HC-A-2026-09-S3"
    failed = {
        scheme["scheme_id"]: scheme["violations"]
        for scheme in result["schemes"]
        if not scheme["consistent"]
    }
    assert any("RECEIPT_FAILED:RCP-A2" in violations for violations in failed.values())
    assert any("RECEIPT_FAILED:RCP-A3" in violations for violations in failed.values())


def test_hc_b_two_joint_solutions_with_identical_value_grid(bundle, results):
    result = results["HC-B-2026-08"]
    assert result["consistent_count"] == 2
    scheme_a, scheme_b = result["consistent_schemes"]
    assert scheme_a["assignment"]["OCC-HCB-01"] != scheme_b["assignment"]["OCC-HCB-01"]
    diff = diff_schemes(bundle, result, scheme_a, scheme_b)
    assert diff["assignment_diff_count"] == 2
    assert diff["displayed_value_grid_identical"] is True
    regions = {
        (item["region_a"], item["region_b"]) for item in diff["assignment_diffs"]
    }
    assert regions == {("BJ", "SH"), ("SH", "BJ")}


def test_hc_c_is_infeasible_and_flags_count_conflict(results):
    result = results["HC-C-2026-07"]
    assert result["infeasible"] is True
    assert result["consistent_count"] == 0
    assert result["count_feasible_count"] == 1
    naive = result["schemes"][0]
    assert naive["assignment"] == {"OCC-HCC-C1": "GZ", "OCC-HCC-C2": "GZ"}
    failed_receipts = {
        item["receipt_id"]: item["ok"] for item in naive["receipt_evaluations"]
    }
    assert failed_receipts["RCP-C1"] is False
    assert failed_receipts["RCP-C2"] is False


def test_explicit_null_is_preserved_and_not_default_filled(bundle):
    cell = resolve_cell(
        bundle,
        "DF-A",
        "2026-09",
        "BJ",
        "P",
        assignments=EXPECTED_HC_A_WINNER,
        convention_id="CONV-2026-09",
    )
    assert cell.value_kind == "EXPLICIT_NULL"
    assert cell.value is None
    assert cell.source_kind == "OBSERVATION"
    assert cell.source_ref == "OCC-HCA-H5"
    assert cell.displayed_text == "NA"


def test_observation_precedes_equal_value_default(bundle):
    cell = resolve_cell(bundle, "DF-A", "2026-10", "SH", "P")
    assert cell.value == 102.5
    assert cell.source_kind == "OBSERVATION"
    assert cell.source_ref == "OCC-A-202610-SH-P-01"
    default_competing = [
        item for item in cell.competing_sources if item["source_kind"] == "SITE_DEFAULT"
    ]
    assert (
        default_competing
        and default_competing[0]["status"] == "not_effective_observation_present"
    )


def test_approved_group_precedes_site_default_and_is_dataset_scoped(bundle):
    gz_q_11 = resolve_cell(
        bundle, "DF-A", "2026-11", "GZ", "Q", cutoff_at=bundle.meta["as_of"]
    )
    assert gz_q_11.source_kind == "APPROVED_GROUP"
    assert gz_q_11.source_dataset_id == "DF-A"
    assert gz_q_11.value == 98.0

    cd_p_11 = resolve_cell(
        bundle, "DF-A", "2026-11", "CD", "P", cutoff_at=bundle.meta["as_of"]
    )
    assert cd_p_11.source_kind == "SITE_DEFAULT"
    assert cd_p_11.source_ref == "DEF-A-CD-P-11"
    assert cd_p_11.value == 100.6

    df_b_gz_p = resolve_cell(
        bundle, "DF-B", "2026-11", "GZ", "P", cutoff_at=bundle.meta["as_of"]
    )
    assert df_b_gz_p.source_kind == "APPROVED_GROUP"
    assert df_b_gz_p.source_dataset_id == "DF-B"
    assert df_b_gz_p.value == 77.7


def test_withdrawal_and_late_events_drive_v4_cells(bundle):
    as_of = bundle.meta["as_of"]
    cd_q = resolve_cell(bundle, "DF-A", "2026-11", "CD", "Q", cutoff_at=as_of)
    assert cd_q.source_kind == "APPROVED_GROUP" and cd_q.value == 98.0

    v3_cutoff = "2026-12-02T18:00:00+08:00"
    cd_q_v3 = resolve_cell(bundle, "DF-A", "2026-11", "CD", "Q", cutoff_at=v3_cutoff)
    assert cd_q_v3.source_kind == "OBSERVATION"
    assert cd_q_v3.source_ref == "OCC-A-202611-CD-Q-01" and cd_q_v3.value == 99.5

    sh_q_v3 = resolve_cell(bundle, "DF-A", "2026-11", "SH", "Q", cutoff_at=v3_cutoff)
    assert sh_q_v3.source_kind == "SITE_DEFAULT" and sh_q_v3.value == 100.0
    sh_q_v4 = resolve_cell(bundle, "DF-A", "2026-11", "SH", "Q", cutoff_at=as_of)
    assert sh_q_v4.source_ref == "OCC-A-202611-SH-Q-02" and sh_q_v4.value == 102.2


def test_current_table_encodes_flagship_corrections(table_rows):
    shp10 = _row(table_rows, "DF-A", "2026-10", "SH", "P")
    assert shp10["displayed_value"] == "102.5"
    assert shp10["effective_source_kind"] == "OBSERVATION"
    assert shp10["effective_source_ref"] == "OCC-A-202610-SH-P-01"

    gzq10 = _row(table_rows, "DF-A", "2026-10", "GZ", "Q")
    assert gzq10["displayed_value"] == "95.0"
    assert gzq10["effective_source_ref"] == "OCC-A-202610-GZ-Q-01"

    hc_b_rows = [row for row in table_rows if row["period"] == "2026-08"]
    assert len(hc_b_rows) == 2
    assert all(
        "OCC-HCB-01|OCC-HCB-02" in row["candidate_occurrence_ids"] for row in hc_b_rows
    )

    conflict_rows = [
        row
        for row in table_rows
        if row["attribution_status"] == "INFEASIBLE_NO_CONSISTENT_SCHEME"
    ]
    assert {row["effective_source_ref"] for row in conflict_rows} == {
        "OCC-HCC-C1",
        "OCC-HCC-C2",
    }


def test_receipt_audit_classifies_four_conflicts(bundle, table_rows, results):
    audit = audit_receipts(bundle, table_rows, results)
    by_id = {row["receipt_id"]: row for row in audit}
    assert by_id["RCP-10-SH-P-DEF"]["status"] == "CONFLICT"
    assert (
        by_id["RCP-10-SH-P-DEF"]["conflict_class"]
        == "SOURCE_PROOF_SUPERSEDED_BY_OBSERVATION"
    )
    assert by_id["RCP-XD-01"]["status"] == "CONFLICT"
    assert by_id["RCP-XD-01"]["conflict_class"] == "CROSS_DATASET_SAME_NAME_GROUP"
    assert by_id["RCP-C1"]["status"] == "CONFLICT"
    assert by_id["RCP-C2"]["status"] == "CONFLICT"
    assert by_id["RCP-A2"]["status"] == "OK"
    assert by_id["RCP-CAP-11"]["status"] == "OK"


def test_run_checks_all_pass(bundle, results, table_rows):
    audit = audit_receipts(bundle, table_rows, results)
    checks = run_checks(bundle, results, table_rows, audit)
    assert checks["ok"] is True
    assert all(check["ok"] for check in checks["checks"])


def test_sdmx_raw_feed_parses_and_native_export_roundtrips(
    bundle, table_rows, tmp_path
):
    observations = read_sdmx_csv_observations(bundle.raw_sdmx_csv)
    assert len(observations) == 16
    assert any(
        item["occ_id"] == "OCC-A-202610-SH-P-01" and item["value"] == 102.5
        for item in observations
    )
    result = write_native_sdmx_csv(bundle, table_rows, tmp_path / "native.csv")
    assert result["library_roundtrip_ok"] is True
    assert result["rows_written"] == result["library_readback_observations"] == 29
    assert result["explicit_null_rows"] == 1
    assert sorted(item["dataset_id"] for item in result["native_csv_files"]) == [
        "DF-A",
        "DF-B",
    ]


def test_full_build_writes_reopenable_versions_and_manifest(tmp_path):
    manifest = build_deliverables(CASE_DIR, tmp_path)
    out = tmp_path / "GSB1109-PERSONAL-62480"
    assert manifest["summary"]["all_checks_ok"] is True
    for relative in [
        "monthly_table.csv",
        "monthly_table.json",
        "source_register.csv",
        "conflicting_receipts.csv",
        "document_counts.csv",
        "original_documents.csv",
        "receipt_audit.csv",
        "legacy_defects.csv",
        "REPORT.md",
        "MANIFEST.json",
        "attribution_solutions/all_solutions.json",
        "solution_diffs/solution_diffs.md",
        "versions/version_index.json",
        "sdmx/current_monthly.sdmx.csv",
        "sdmx/current_monthly.sdmx-v2_DF-A.csv",
        "sdmx/current_monthly.sdmx-v2_DF-B.csv",
    ]:
        assert (out / relative).exists(), relative

    def data_rows(path):
        with path.open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    v1_pinned = data_rows(out / "versions/v1/reopen_diff_pinned.csv")
    assert v1_pinned == []
    v3_pinned = data_rows(out / "versions/v3/reopen_diff_pinned.csv")
    assert v3_pinned == []
    v2_pinned = data_rows(out / "versions/v2/reopen_diff_pinned.csv")
    assert len(v2_pinned) == 1
    assert v2_pinned[0]["region"] == "SH" and v2_pinned[0]["series"] == "P"
    assert v2_pinned[0]["value_changed"] == "False"
    assert v2_pinned[0]["source_changed"] == "True"
    assert v2_pinned[0]["issued_source"] == "SITE_DEFAULT:DEF-A-SH-P-10"
    assert v2_pinned[0]["rebuilt_source"] == "OBSERVATION:OCC-A-202610-SH-P-01"

    for version in ["v1", "v2", "v3", "v4"]:
        verification = verify_package(out / "versions" / version)
        assert verification["ok"] is True, version

    index = json.loads(
        (out / "versions/version_index.json").read_text(encoding="utf-8")
    )
    assert index["current_version"] == "v4"
    assert all(item["integrity_ok"] for item in index["versions"])

    report = (out / "REPORT.md").read_text(encoding="utf-8")
    assert "GSB1109-PERSONAL-62480" in report
    assert "HC-B-2026-08" in report and "RCP-XD-01" in report


def test_cli_check_command_exits_zero():
    assert cli_main(["check", "--case", str(CASE_DIR)]) == 0


def test_cli_solutions_and_diff_commands(capsys):
    assert (
        cli_main(["solutions", "--case", str(CASE_DIR), "--handover", "HC-B-2026-08"])
        == 0
    )
    captured = capsys.readouterr()
    assert "HC-B-2026-08-S1" in captured.out
    assert (
        cli_main(
            [
                "diff",
                "--case",
                str(CASE_DIR),
                "--handover",
                "HC-B-2026-08",
                "--a",
                "HC-B-2026-08-S1",
                "--b",
                "HC-B-2026-08-S2",
                "--format",
                "json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["assignment_diff_count"] == 2
