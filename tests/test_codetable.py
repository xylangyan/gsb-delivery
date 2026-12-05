# Tests for the common code-table reconciliation (GSB1109-PERSONAL-60062).
#
# These tests pin the narrative scenario from the task statement:
#   * code 7 is the shared pending pixel of zones 甲/乙 (grass vs water);
#   * stage 1 signed counts make the two zones separately explainable but
#     jointly infeasible;
#   * revising 乙's counts leaves exactly one table with 7 -> 草;
#   * adding pending code 8 (林/田) makes 甲's majority vary across the two
#     truly feasible tables; signing overlapping zone 丙 resolves code 8;
#   * extremes always carry complete, globally legal witness tables and the
#     receipt self-check rejects mixed endpoints from different tables;
#   * rasterstats' own center and all_touched intakes supply the histograms,
#     with masked/NoData cells excluded under the original caliber.
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from rasterstats import zonal_stats
from rasterstats.codetable import (
    InfeasibleCodeTableError,
    collect_code_histograms,
    merge_histograms,
    normalize_candidate_table,
    reconcile_code_tables,
    validate_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_PATH = REPO_ROOT / "examples" / "reconcile_common_codetable.py"


def _load_demo_module():
    spec = importlib.util.spec_from_file_location("gsb1109_demo", DEMO_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


demo = _load_demo_module()


@pytest.fixture(scope="module")
def scenario(tmp_path_factory):
    workdir = tmp_path_factory.mktemp("gsb1109_scenario")
    tif_path, zones_path = demo.build_fixture(workdir)
    return SimpleNamespace(
        workdir=workdir,
        tif=tif_path,
        zones=zones_path,
        codes=demo.build_code_array(),
    )


@pytest.fixture(scope="module")
def center_evidence(scenario):
    return collect_code_histograms(scenario.zones, scenario.tif, all_touched=False)


def _count_map(evidence):
    return {hist.zone_id: dict(hist.counts) for hist in evidence}


def test_center_histograms_match_the_narrative(scenario, center_evidence):
    counts = _count_map(center_evidence)
    assert counts == demo.EXPECTED_CENTER
    # The original-code histogram keeps every raw code; NoData (255) is gone.
    all_codes = {code for zone in counts.values() for code in zone}
    assert {1, 2, 7, 8} <= all_codes
    assert 255 not in all_codes


def test_plain_categorical_usage_still_returns_raw_code_table(scenario):
    stats = zonal_stats(scenario.zones, scenario.tif, categorical=True)
    assert [stat for stat in stats] == [
        {1: 1, 2: 1, 7: 1, 8: 3},
        {2: 1, 7: 1},
        {8: 3},
    ]


def test_all_touched_caliber_rechecks_counts_and_overlap(scenario):
    touched = collect_code_histograms(scenario.zones, scenario.tif, all_touched=True)
    counts = _count_map(touched)
    assert counts == demo.EXPECTED_TOUCHED

    center = _count_map(collect_code_histograms(scenario.zones, scenario.tif))
    # The shared code-7 pixel is read into both zones under both calibers.
    assert center["甲"][7] == center["乙"][7] == 1
    assert counts["甲"][7] == counts["乙"][7] == 1
    # Boundary witness code 9 only appears under all_touched.
    assert 9 not in center["甲"] and 9 not in center["乙"]
    assert counts["甲"][9] == 1 and counts["乙"][9] == 1

    center_audit = demo.overlap_audit(scenario.codes, all_touched=False)
    touched_audit = demo.overlap_audit(scenario.codes, all_touched=True)
    assert center_audit["pairs"]["甲∩乙"]["valid_code_histogram"] == {"7": 1}
    assert touched_audit["pairs"]["甲∩乙"]["valid_code_histogram"] == {"7": 1, "8": 1}


def test_stage1_each_zone_explainable_but_no_common_table(center_evidence):
    result = reconcile_code_tables(
        center_evidence, demo.PENDING_7, demo.SIGNED_STAGE1
    )
    assert result.status == "infeasible"
    assert result.tables == []

    diagnoses = {
        conflict["zone"]: conflict
        for conflict in result.conflicts
        if conflict["type"] == "zone_diagnosis"
    }
    assert diagnoses["甲"]["satisfiable_alone"] is True
    assert diagnoses["乙"]["satisfiable_alone"] is True
    assert diagnoses["甲"]["forced_mappings"]["7"] == "草"
    assert diagnoses["乙"]["forced_mappings"]["7"] == "水"

    conflicts = [c for c in result.conflicts if c["type"] == "mapping_conflict"]
    assert len(conflicts) == 1
    assert conflicts[0]["code"] == 7
    assert conflicts[0]["mappings_by_zone"] == {"甲": "草", "乙": "水"}

    with pytest.raises(InfeasibleCodeTableError):
        result.extremes("甲", "草")


def test_stage2_revised_b_signature_yields_only_7_grass(center_evidence):
    result = reconcile_code_tables(
        center_evidence, demo.PENDING_7, demo.SIGNED_STAGE2
    )
    assert result.status == "unique"
    assert len(result.tables) == 1
    table = result.unique_table
    # String lookup (as from a JSON receipt) resolves to the int original code.
    assert table["7"] == "草"
    assert table[7] == "草"

    for zone_id, signed in demo.SIGNED_STAGE2.items():
        recomputed = result.recomputed_counts(table, zone_id)
        for category, expected in signed.items():
            assert recomputed[category] == expected

    receipt = result.to_receipt(extreme_queries=[("甲", "草"), ("乙", "草"), ("乙", "水")])
    assert validate_receipt(receipt) == []
    assert receipt["self_check"]["valid"] is True
    assert receipt["feasible_tables"][0]["7"] == "草"


def test_stage3a_code8_ambiguous_majority_flips_with_witness_tables(center_evidence):
    result = reconcile_code_tables(
        center_evidence, demo.PENDING_7_8, demo.SIGNED_STAGE2
    )
    assert result.status == "ambiguous"
    assert len(result.tables) == 2
    assert result.unresolved_codes() == {8: ("林", "田")}

    forest = result.extremes("甲", "林")
    field = result.extremes("甲", "田")
    grass = result.extremes("甲", "草")

    assert (forest.minimum, forest.maximum) == (0, 3)
    assert (field.minimum, field.maximum) == (0, 3)
    assert (grass.minimum, grass.maximum) == (2, 2)

    assert len(forest.min_tables) == 1
    assert forest.min_tables[0]["8"] == "田"
    assert len(forest.max_tables) == 1
    assert forest.max_tables[0]["8"] == "林"
    assert field.max_tables[0]["8"] == "田"
    # Both ends of the fixed grass count are witnessed by every feasible table.
    assert len(grass.min_tables) == len(grass.max_tables) == 2

    # Every witness is one complete global table legal for ALL signed zones.
    witnesses = set(forest.min_tables + forest.max_tables + field.min_tables + field.max_tables)
    assert witnesses <= set(result.tables)
    for table in witnesses:
        for zone_id, signed in demo.SIGNED_STAGE2.items():
            recomputed = result.recomputed_counts(table, zone_id)
            for category, expected in signed.items():
                assert recomputed.get(category, 0) == expected

    majority = result.majority_options("甲")
    assert set(majority) == {"林", "田"}
    assert majority["林"][0]["8"] == "林"
    assert majority["田"][0]["8"] == "田"

    receipt = result.to_receipt(
        extreme_queries=[("甲", "林"), ("甲", "田"), ("甲", "草")],
        majority_zones=["甲"],
    )
    assert validate_receipt(receipt) == []
    assert receipt["status"] == "ambiguous"
    assert len(receipt["feasible_tables"]) == 2
    assert receipt["majority"][0]["zone"] == "甲"


def test_stage3b_signing_overlapping_zone_c_resolves_code8(center_evidence):
    result = reconcile_code_tables(
        center_evidence, demo.PENDING_7_8, demo.SIGNED_STAGE3B
    )
    assert result.status == "unique"
    table = result.unique_table
    assert table["7"] == "草"
    assert table["8"] == "林"

    receipt = result.to_receipt(extreme_queries=[("丙", "林"), ("丙", "田"), ("甲", "林")])
    assert validate_receipt(receipt) == []
    by_category = {entry["category"]: entry for entry in receipt["extremes"] if entry["zone"] == "丙"}
    assert by_category["林"]["min"] == by_category["林"]["max"] == 3
    assert by_category["田"]["min"] == by_category["田"]["max"] == 0
    assert receipt["feasible_tables"][0] == {"1": "草", "2": "水", "7": "草", "8": "林"}


def test_receipt_validation_rejects_mixed_table_endpoints(center_evidence):
    result = reconcile_code_tables(
        center_evidence, demo.PENDING_7_8, demo.SIGNED_STAGE2
    )
    receipt = result.to_receipt(extreme_queries=[("甲", "林")])
    assert validate_receipt(receipt) == []

    # Tamper with the global max: the receipt must expose the mismatch.
    tampered = json.loads(json.dumps(receipt))
    tampered["extremes"][0]["max"] = 99
    errors = validate_receipt(tampered)
    assert any("global max" in error for error in errors)

    # A feasible table that attains the *other* end must not be listed as a
    # max witness: the endpoint value check catches the wrong witness.
    wrong_endpoint = json.loads(json.dumps(receipt))
    wrong_endpoint["extremes"][0]["max_witness_tables"] = [
        {"1": "草", "2": "水", "7": "草", "8": "田"}
    ]
    errors = validate_receipt(wrong_endpoint)
    assert any("recomputes" in error and "not endpoint" in error for error in errors)

    # A zone-local table (7 -> 水, explainable for 乙 alone) is not a globally
    # feasible common table and must be rejected as a receipt witness even if
    # it happens to reproduce the queried endpoint in this one zone.
    mixed = json.loads(json.dumps(receipt))
    mixed["extremes"][0]["max_witness_tables"] = [
        {"1": "草", "2": "水", "7": "水", "8": "林"}
    ]
    errors = validate_receipt(mixed)
    assert any("not one of the receipt's globally feasible tables" in error for error in errors)


def test_candidate_table_rows_and_string_code_keys(tmp_path):
    table = normalize_candidate_table(
        [
            {"原码": "7", "候选类别": ["草", "水"]},
            {"code": 1, "candidates": "草"},
        ]
    )
    assert table == {7: ("草", "水"), 1: ("草",)}

    # Simulate JSON/CSV-loaded evidence and signing table with string codes.
    histograms = {
        "甲": {"1": 1, "2": 1, "7": 1, "8": 3},
        "乙": {"2": 1, "7": 1},
        "丙": {"8": 3},
    }
    candidates = {"1": "草", "2": "水", "7": ["草", "水"], "8": ["林", "田"]}
    signed = {
        "甲": {"草": 2, "水": 1},
        "乙": {"草": 1, "水": 1},
        "丙": {"林": 3, "田": 0},
    }
    result = reconcile_code_tables(histograms, candidates, signed)
    assert result.status == "unique"
    assert result.unique_table["7"] == "草"
    assert result.unique_table["8"] == "林"


def test_unknown_original_code_kept_as_its_own_label():
    histograms = {"甲": {7: 2, 99: 4}}
    result = reconcile_code_tables(
        histograms, {7: ["草", "水"]}, {"甲": {"草": 2}}
    )
    assert result.status == "unique"
    table = result.unique_table
    assert table[7] == "草"
    assert table[99] == 99
    recomputed = result.recomputed_counts(table, "甲")
    assert recomputed["草"] == 2
    assert recomputed[99] == 4


def test_multi_tile_histograms_merge_into_one_common_table():
    # Same zone read from two map tiles: counts sum into one evidence map.
    tile_one = {"甲": {1: 1, 7: 1}, "乙": {7: 1}}
    tile_two = {"甲": {2: 1, 8: 3}, "乙": {2: 1}, "丙": {8: 3}}
    merged = merge_histograms(tile_one, tile_two)
    assert merged == {
        "甲": {1: 1, 7: 1, 2: 1, 8: 3},
        "乙": {7: 1, 2: 1},
        "丙": {8: 3},
    }

    result = reconcile_code_tables(merged, demo.PENDING_7_8, demo.SIGNED_STAGE3B)
    assert result.status == "unique"
    assert result.unique_table["7"] == "草"
    assert result.unique_table["8"] == "林"


def test_demo_script_runs_and_writes_valid_receipts(tmp_path):
    workdir = tmp_path / "demo_work"
    proc = subprocess.run(
        [sys.executable, str(DEMO_PATH), "--workdir", str(workdir)],
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, f"demo failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    expected_receipts = [
        "receipt_stage1_infeasible.json",
        "receipt_stage2_unique_7_grass.json",
        "receipt_stage3a_ambiguous_code8.json",
        "receipt_stage3b_resolved.json",
    ]
    receipts = {}
    for name in expected_receipts:
        path = workdir / name
        assert path.exists(), f"missing receipt {name}"
        receipt = json.loads(path.read_text(encoding="utf-8"))
        assert validate_receipt(receipt) == []
        assert receipt["self_check"]["valid"] is True
        receipts[name] = receipt

    assert receipts["receipt_stage1_infeasible.json"]["status"] == "infeasible"
    stage2 = receipts["receipt_stage2_unique_7_grass.json"]
    assert stage2["status"] == "unique"
    assert stage2["feasible_tables"][0]["7"] == "草"
    stage3a = receipts["receipt_stage3a_ambiguous_code8.json"]
    assert stage3a["status"] == "ambiguous"
    assert stage3a["n_feasible_tables"] == 2
    stage3b = receipts["receipt_stage3b_resolved.json"]
    assert stage3b["status"] == "unique"
    assert stage3b["feasible_tables"][0] == {"1": "草", "2": "水", "7": "草", "8": "林"}

    # Fixture artifacts are the small raster and the zone GeoJSON.
    assert (workdir / "land_original_codes.tif").exists()
    assert (workdir / "zones.geojson").exists()

    # Reused original-code histogram evidence and overlap audit are persisted.
    center_evidence = json.loads((workdir / "code_histograms_center.json").read_text("utf-8"))
    assert center_evidence == {"甲": {"1": 1, "2": 1, "7": 1, "8": 3},
                               "乙": {"2": 1, "7": 1},
                               "丙": {"8": 3}}
    assert (workdir / "code_histograms_all_touched.json").exists()
    assert (workdir / "overlap_audit.json").exists()

    # The final deliverable is one common code table in JSON and CSV.
    common_json = json.loads((workdir / "common_code_table.json").read_text(encoding="utf-8"))
    assert common_json == {"1": "草", "2": "水", "7": "草", "8": "林"}
    csv_text = (workdir / "common_code_table.csv").read_text(encoding="utf-8-sig")
    assert "original_code,category" in csv_text
    assert "7,草" in csv_text and "8,林" in csv_text
