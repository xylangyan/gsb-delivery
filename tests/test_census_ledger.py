#!/usr/bin/env python3
# encoding: utf-8
"""Tests for the GSB1109-PERSONAL-59986 census mileage / maintenance ledger."""
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from census_ledger.catalog import (  # noqa: E402
    apply_ticket,
    diff_catalog_versions,
    load_amendments,
    load_catalog,
    pair_touches_bands,
)
from census_ledger.chain import chain_from_dict, load_chain, load_observations, validate_chain  # noqa: E402
from census_ledger.ledger import assemble_ledger_dict, compute_ledger  # noqa: E402
from census_ledger.model import to_jsonable  # noqa: E402

CASE_DIR = REPO_ROOT / "census_case" / "GSB1109-PERSONAL-59986"


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CASE_DIR / "map_catalog_v1.json")


@pytest.fixture(scope="module")
def chain(catalog):
    observations, pairs = load_observations(CASE_DIR / "observations.json")
    return load_chain(CASE_DIR / "lattice_best_census_v1.json", observations, pairs)


@pytest.fixture(scope="module")
def ledger_v1(catalog, chain):
    issues, gaps = validate_chain(chain, catalog)
    assert not gaps
    assert not [issue for issue in issues if issue.severity == "error"]
    return compute_ledger(chain, catalog, gaps=gaps)


def test_map_geometry_matches_prompt(catalog):
    assert catalog.nodes["A"].xy == (0.0, 0.0)
    assert catalog.nodes["B"].xy == (10.0, 0.0)
    assert catalog.nodes["C"].xy == (10.0, 4.0)
    assert catalog.nodes["D"].xy == (20.0, 4.0)
    assert catalog.edges["AB"].length_m == 10.0
    assert catalog.edges["BC"].length_m == 4.0
    assert catalog.edges["CD"].length_m == 10.0
    assert catalog.edges["BC"].point_at(1.0) == (10.0, 1.0)
    assert catalog.edges["BC"].point_at(3.0) == (10.0, 3.0)
    assert catalog.edges["CB"].point_at(1.0) == (10.0, 3.0)
    assert catalog.edges["CB"].point_at(3.0) == (10.0, 1.0)


def test_pair_totals_and_directed_edge_mileage(ledger_v1):
    by_pair = {pl.pair_id: pl for pl in ledger_v1["pair_ledgers"]}
    assert by_pair["P-01"].total_m == pytest.approx(12.0)
    assert by_pair["P-02"].total_m == pytest.approx(11.0)
    assert by_pair["P-03"].total_m == pytest.approx(16.0)
    assert ledger_v1["totals"]["route_m"] == pytest.approx(39.0)

    p1_edges = {(row.edge_id, row.t_from, row.t_to): row.length_m
                for row in by_pair["P-01"].edge_rows}
    assert p1_edges[("AB", 8.0, 10.0)] == pytest.approx(2.0)
    assert p1_edges[("BC", 0.0, 4.0)] == pytest.approx(4.0)
    assert p1_edges[("CB", 0.0, 4.0)] == pytest.approx(4.0)
    assert p1_edges[("BA", 0.0, 2.0)] == pytest.approx(2.0)

    p2_edges = {row.edge_id: row.length_m for row in by_pair["P-02"].edge_rows}
    assert p2_edges == {"AB": 2.0, "BC": 4.0, "CD": 5.0}
    p3_edges = {row.edge_id: row.length_m for row in by_pair["P-03"].edge_rows}
    assert p3_edges == {"DC": 5.0, "CB": 4.0, "BA": 7.0}


def test_county_bc_segment_two_passes_with_route_boundaries(ledger_v1):
    county = next(a for a in ledger_v1["region_attributions"] if a.region_id == "MR-BC-COUNTY")
    p1_passes = [record for record in county.passes if record.pair_id == "P-01"]
    assert len(p1_passes) == 2

    forward, backward = p1_passes
    assert forward.edge_id == "BC"
    assert forward.orientation_sign == 1
    assert forward.edge_interval == (1.0, 3.0)
    assert forward.route_interval_pair == (3.0, 5.0)
    assert forward.length_m == pytest.approx(2.0)
    assert forward.entry_xy == (10.0, 1.0)
    assert forward.exit_xy == (10.0, 3.0)

    assert backward.edge_id == "CB"
    assert backward.orientation_sign == -1
    assert backward.edge_interval == (1.0, 3.0)
    assert backward.route_interval_pair == (7.0, 9.0)
    assert backward.length_m == pytest.approx(2.0)
    assert backward.entry_xy == (10.0, 3.0)
    assert backward.exit_xy == (10.0, 1.0)

    assert sum(record.length_m for record in p1_passes) == pytest.approx(4.0)
    assert county.pass_count == 4
    assert county.gross_m == pytest.approx(8.0)
    assert county.signed_m == pytest.approx(0.0)


def test_opposite_directions_are_not_cancelled_in_attribution(ledger_v1):
    county = next(a for a in ledger_v1["region_attributions"] if a.region_id == "MR-BC-COUNTY")
    signed_p1 = sum(r.length_m * r.orientation_sign
                    for r in county.passes if r.pair_id == "P-01")
    assert signed_p1 == pytest.approx(0.0)
    assert county.gross_m > abs(county.signed_m) or county.gross_m == 8.0
    assert county.gross_m == pytest.approx(8.0)


def test_non_emitting_nodes_are_not_observation_ids(chain):
    obs_ids = set(chain.observations)
    assert obs_ids == {"OBS-0001", "OBS-0002", "OBS-0003", "OBS-0004"}
    for pair in chain.pairs:
        for state in chain.states(pair.pair_id):
            if state.is_non_emitting:
                assert state.emitting_obs_id is None
                assert state.obs_ne > 0
            else:
                assert state.emitting_obs_id in obs_ids
    all_chain_obs = {s.emitting_obs_id for p in chain.pairs for s in chain.states(p.pair_id)
                     if s.emitting_obs_id}
    assert all_chain_obs <= obs_ids
    assert "B" not in obs_ids and "C" not in obs_ids


def test_half_open_shared_endpoints_counted_once(ledger_v1):
    p1 = next(pl for pl in ledger_v1["pair_ledgers"] if pl.pair_id == "P-01")
    bc_step_passes = [r for r in p1.passes if r.state_id == "LB-P01-1"]
    assert sum(r.length_m for r in bc_step_passes) == pytest.approx(4.0)
    boundaries = {(event.route_m, event.region_id) for event in p1.boundary_events}
    assert (3.0, "MR-BC-SOUTH|MR-BC-COUNTY") in boundaries or any(
        event.route_m == 3.0 and "MR-BC-COUNTY" in event.region_id
        for event in p1.boundary_events
    )
    route_length_covered = sum(r.length_m for r in p1.passes)
    assert route_length_covered == pytest.approx(p1.total_m)
    assert p1.coverage_ok


def test_region_and_owner_totals(ledger_v1):
    by_region = {a.region_id: a for a in ledger_v1["region_attributions"]}
    assert by_region["MR-AB-EAST"].gross_m == pytest.approx(8.0)
    assert by_region["MR-AB-MID"].gross_m == pytest.approx(4.0)
    assert by_region["MR-AB-WEST"].gross_m == pytest.approx(1.0)
    assert by_region["MR-BC-SOUTH"].gross_m == pytest.approx(4.0)
    assert by_region["MR-BC-NORTH"].gross_m == pytest.approx(4.0)
    assert by_region["MR-CD-SW"].gross_m == pytest.approx(6.0)
    assert by_region["MR-CD-MID"].gross_m == pytest.approx(4.0)
    assert by_region["MR-CD-NE"].gross_m == pytest.approx(0.0)
    assert ledger_v1["totals"]["maintenance_gross_m"] == pytest.approx(39.0)
    owners = {bucket["owner"]: bucket for bucket in ledger_v1["owner_totals"]}
    assert owners["县公路段"]["gross_m"] == pytest.approx(8.0)
    assert owners["县公路段"]["pass_count"] == 4


def test_broken_chain_marks_bc_segments_unevidenced(catalog):
    raw = json.loads((CASE_DIR / "broken_chain_example.json").read_text(encoding="utf-8"))
    broken_chain = chain_from_dict(raw)
    issues, gaps = validate_chain(broken_chain, catalog)
    assert gaps and gaps[0]["missing_connector_edges"] == ["BC"]
    assert any(issue.code == "broken_chain" for issue in issues)
    report = compute_ledger(broken_chain, catalog, gaps=gaps)
    evidence = {status.region_id: status.status for status in report["evidence"]}
    assert evidence["MR-BC-COUNTY"] == "unevidenced_gap"
    assert evidence["MR-BC-SOUTH"] == "unevidenced_gap"
    assert evidence["MR-BC-NORTH"] == "unevidenced_gap"
    assert evidence["MR-AB-EAST"] == "traversed"
    assert evidence["MR-CD-SW"] == "traversed"
    assert report["totals"]["route_m"] == pytest.approx(7.0)


def test_amendment_diff_scope_and_v2_deltas(catalog, chain):
    tickets = load_amendments(CASE_DIR / "amendments.json")
    ticket = next(t for t in tickets if t["status"] == "approved")
    catalog_v2 = apply_ticket(catalog, ticket, new_version="v2-ticket")
    mid = catalog_v2.regions["MR-CD-MID"]
    assert mid.canonical_interval == (2.0, 8.0)
    mid_segments = [s for s in catalog_v2.segments if s.region_id == "MR-CD-MID"]
    assert {(s.edge_id, s.start, s.end) for s in mid_segments} == {
        ("CD", 2.0, 8.0), ("DC", 2.0, 8.0)}

    diff = diff_catalog_versions(catalog, catalog_v2)
    assert set(diff) == {"CD", "DC"}
    assert [(band["start"], band["end"]) for band in diff["CD"]] == [(2.0, 3.0), (7.0, 8.0)]
    assert [(band["start"], band["end"]) for band in diff["DC"]] == [(2.0, 3.0), (7.0, 8.0)]
    cd_bands = {(band["start"], band["end"]): band for band in diff["CD"]}
    assert cd_bands[(2.0, 3.0)]["old_region_ids"] == ["MR-CD-SW"]
    assert cd_bands[(2.0, 3.0)]["new_region_ids"] == ["MR-CD-MID"]
    assert cd_bands[(7.0, 8.0)]["old_region_ids"] == ["MR-CD-NE"]
    assert cd_bands[(7.0, 8.0)]["new_region_ids"] == ["MR-CD-MID"]

    scope_pairs = {}
    for pair in chain.pairs:
        intervals = [(s.edge_id, s.t_from, s.t_to) for s in chain.states(pair.pair_id)]
        hits = []
        for bands in diff.values():
            hits.extend(pair_touches_bands(intervals, bands))
        scope_pairs[pair.pair_id] = bool(hits)
    assert scope_pairs == {"P-01": False, "P-02": True, "P-03": True}

    ledger_v2_full = compute_ledger(chain, catalog_v2)
    v2_by_pair = {pl.pair_id: pl for pl in ledger_v2_full["pair_ledgers"]}
    v1_by_pair = {pl.pair_id: pl for pl in compute_ledger(chain, catalog)["pair_ledgers"]}
    merged = [v2_by_pair["P-02"], v2_by_pair["P-03"], v1_by_pair["P-01"]]
    ledger_v2 = assemble_ledger_dict(chain, catalog_v2, merged)
    v2_attr = {a.region_id: a for a in ledger_v2["region_attributions"]}
    assert v2_attr["MR-CD-MID"].gross_m == pytest.approx(6.0)
    assert v2_attr["MR-CD-SW"].gross_m == pytest.approx(4.0)
    assert v2_attr["MR-CD-NE"].gross_m == pytest.approx(0.0)
    p1_county_v2 = [r for a in ledger_v2["region_attributions"] if a.region_id == "MR-BC-COUNTY"
                    for r in a.passes if r.pair_id == "P-01"]
    assert [(r.route_interval_pair[0], r.route_interval_pair[1]) for r in p1_county_v2] == [(3.0, 5.0), (7.0, 9.0)]


def test_cli_end_to_end_writes_artifacts(tmp_path):
    from census_ledger.cli import run_all
    headline = run_all(with_native=False, case_dir=CASE_DIR, out_dir=tmp_path)
    assert headline["pair_totals_v1"] == {"P-01": 12.0, "P-02": 11.0, "P-03": 16.0}
    assert headline["scope"]["recomputed"] == ["P-02", "P-03"]
    assert headline["scope"]["retained"] == ["P-01"]
    v1 = json.loads((tmp_path / "ledger_v1.json").read_text(encoding="utf-8"))
    v2 = json.loads((tmp_path / "ledger_v2.json").read_text(encoding="utf-8"))
    manifest = json.loads((tmp_path / "recompute_manifest.json").read_text(encoding="utf-8"))
    assert manifest["retained_pairs"] == ["P-01"]
    assert any(item["pair_id"] == "P-01" and item["result_source"] == "v1_retained"
               for item in v2["recompute_manifest"])
    county_p1 = [
        p for a in v1["ledger"]["region_attributions"] if a["region_id"] == "MR-BC-COUNTY"
        for p in a["passes"] if p["pair_id"] == "P-01"
    ]
    assert [p["route_interval_pair"] for p in county_p1] == [[3.0, 5.0], [7.0, 9.0]]
    assert (tmp_path / "census_report.md").exists()
    assert (tmp_path / "broken_chain_report.json").exists()


def test_native_matcher_confirms_p1_order_and_cumulative(catalog, chain):
    from census_ledger.native_check import run_dense_pair
    check = run_dense_pair(catalog, chain, "P-01")
    assert check["skeleton_is_subsequence"] is True
    assert check["native_pi_cumulative_m"] == pytest.approx(12.0, abs=1e-6)
    assert check["declared_chain_m"] == 12.0
