"""Tests for the pixel-to-zone reconciliation (街区汇交) workflow.

Every worked example in the task specification is reproduced here with tiny
aligned rasters and shapely boundaries:

* 1x3 row [2, 9, 4] with partially overlapping A/B zones (all_touched);
* the same scroll with a nodata middle cell and count shortfall reporting;
* the A=1/B=1 sign-off with one truthful unassigned cell;
* parent/child zone trees with signed value totals and the 8/8, 7/9, 6/10
  registrations;
* four-edge-connected blocks, diagonal-only failures and the 5/11 top/bottom
  scroll;
* tile-edge adjacency on a genuinely tiled GeoTIFF and windowed-only reads;
* the pure cell-table API, GeoJSON/CLI publication and backward compatibility
  of the original zonal_stats entry point.
"""

import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from affine import Affine
from click.testing import CliRunner
from shapely.geometry import box

import rasterstats.reconcile as reconcile_module
from rasterstats import reconcile_cells, reconcile_zones, zonal_stats
from rasterstats.cli import reconcile as reconcile_cli
from rasterstats.reconcile import result_to_geojson

# Unit-cell grid with the north edge of row 0 at y=1 (1x3 or 2x2 layouts).
UNIT_AFFINE = Affine(1, 0, 0, 0, -1, 1)

# A covers cell (0,0) and the left part of (0,1); B covers the right part of
# (0,1) and all of (0,2).  Under all_touched both touch the middle cell.
A_GEOM = box(0.0, 0.0, 1.6, 1.0)
B_GEOM = box(1.4, 0.0, 3.0, 1.0)

# The full 2x2 scroll: row 0 (values 2, 3) sits at y in [0, 1], row 1
# (values 5, 6) at y in [-1, 0].
GRID2_AFFINE = UNIT_AFFINE
FULL_2X2_GEOM = box(0.0, -1.0, 2.0, 1.0)
TOP_ROW_GEOM = box(0.0, 0.0, 2.0, 1.0)
BOTTOM_ROW_GEOM = box(0.0, -1.0, 2.0, 0.0)


def row_zones(a_count=2, b_count=1, a_total=None, b_total=None,
              a_contiguous=False, b_contiguous=False, priority=("B", "A")):
    zones = [
        {"id": "A", "geometry": A_GEOM, "count": a_count,
         "total": a_total, "contiguous": a_contiguous},
        {"id": "B", "geometry": B_GEOM, "count": b_count,
         "total": b_total, "contiguous": b_contiguous},
    ]
    return zones, {"priority_order": list(priority)}


def tree_zones(east_total, west_total, east_contiguous=False, west_contiguous=False,
               geom=FULL_2X2_GEOM, east_count=2, west_count=2,
               priority=("east_child", "west_child")):
    """One parent + one child per side; both children cover every cell."""
    zones = [
        {"id": "east", "geometry": geom, "count": east_count, "total": east_total},
        {"id": "east_child", "geometry": geom, "count": east_count,
         "parent": "east", "contiguous": east_contiguous},
        {"id": "west", "geometry": geom, "count": west_count, "total": west_total},
        {"id": "west_child", "geometry": geom, "count": west_count,
         "parent": "west", "contiguous": west_contiguous},
    ]
    return zones, {"priority_order": list(priority)}


def assert_partition_recomputes(raw, affine, result):
    """Independently recompute every zone report from raw pixels + map."""
    raw = np.asarray(raw)
    assignment_map = result["assignment_map"]
    by_zone = {}
    for key, zone_id in assignment_map.items():
        row, col = (int(v) for v in key.split(","))
        by_zone.setdefault(zone_id, []).append(int(raw[row, col]))
    for zone_id, report in result["zones"].items():
        if report["level"] == "leaf":
            expected = sorted(by_zone.get(zone_id, []))
            assert report["count"] == len(expected)
            assert sorted(p["value"] for p in report["pixels"]) == expected
            if expected:
                assert report["sum"] == sum(expected)
                assert report["min"] == min(expected)
                assert report["max"] == max(expected)
    # Parent reports must equal the union of their leaf assignments.
    for tree_node in result["tree"]:
        _assert_parent_matches_children(tree_node, result, raw)


def _assert_parent_matches_children(node, result, raw):
    report = node["report"]
    child_nodes = node["children"]
    if child_nodes:
        leaf_values = []
        leaf_cells = []
        for child in child_nodes:
            _assert_parent_matches_children(child, result, raw)
            child_report = child["report"]
            leaf_values.extend(p["value"] for p in child_report["pixels"])
            leaf_cells.extend((p["row"], p["col"]) for p in child_report["pixels"])
        assert report["count"] == len(leaf_values)
        assert report["sum"] == sum(leaf_values)
        assert sorted(p["value"] for p in report["pixels"]) == sorted(leaf_values)
        assert {(p["row"], p["col"]) for p in report["pixels"]} == set(leaf_cells)


# ---------------------------------------------------------------------------
# Worked example 1: the 1x3 row [2, 9, 4], counts A=2, B=1
# ---------------------------------------------------------------------------


def test_example1_a_gets_2_and_9_b_gets_4():
    zones, kwargs = row_zones()
    result = reconcile_zones(
        np.array([[2, 9, 4]], dtype="int16"),
        zones,
        affine=UNIT_AFFINE,
        nodata=-999,
        all_touched=True,
        **kwargs,
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["assignment_map"] == {
        "0,0": "A",
        "0,1": "A",
        "0,2": "B",
    }

    a_report = result["zones"]["A"]
    b_report = result["zones"]["B"]
    assert [p["value"] for p in a_report["pixels"]] == [2, 9]
    assert a_report["count"] == 2
    assert a_report["sum"] == 11
    assert [p["value"] for p in b_report["pixels"]] == [4]
    assert b_report["count"] == 1
    assert b_report["sum"] == 4

    middle = result["cells"][1]
    assert middle["key"] == "0,1"
    assert middle["first_choice"] == "B"  # registered priority puts B first
    assert middle["zone_id"] == "A"       # count feasibility overrides choice
    assert middle["first_choice_followed"] is False

    first = result["cells"][0]
    assert first["first_choice"] == "A"
    assert first["first_choice_followed"] is True
    last = result["cells"][2]
    assert last["first_choice"] == "B"
    assert last["first_choice_followed"] is True

    assert result["summary"]["first_choice_matches"] == 2
    assert_partition_recomputes(np.array([[2, 9, 4]]), UNIT_AFFINE, result)


def test_all_touched_candidate_set_matches_rasterization():
    # The partial overlaps only become candidates through all_touched; with
    # center-inside semantics the middle cell center (x=1.5) lies inside both
    # polygons anyway, so additionally assert the explicit candidate tables.
    zones, kwargs = row_zones()
    result = reconcile_zones(
        np.array([[2, 9, 4]], dtype="int16"), zones,
        affine=UNIT_AFFINE, nodata=-999, all_touched=True, **kwargs,
    )
    by_key = {c["key"]: c for c in result["cells"]}
    assert by_key["0,0"]["candidates"] == ["A"]
    assert set(by_key["0,1"]["candidates"]) == {"A", "B"}
    assert by_key["0,2"]["candidates"] == ["B"]


# ---------------------------------------------------------------------------
# Worked example 2: middle cell is nodata with the same clearance counts
# ---------------------------------------------------------------------------


def test_example2_nodata_middle_reports_stuck_cells_and_zones():
    zones, kwargs = row_zones()
    raw = np.array([[2, -999, 4]], dtype="int16")
    result = reconcile_zones(
        raw, zones, affine=UNIT_AFFINE, nodata=-999, all_touched=True, **kwargs,
    )

    assert result["ok"] is False
    assert result["assignment_map"] == {}
    assert result["zones"]["A"]["count"] == 0  # no delivered partition

    missing = result["missing"]
    assert len(missing) == 1
    blocked_cell = missing[0]
    assert blocked_cell["cell"] == [0, 1]
    assert blocked_cell["status"] == "nodata"
    assert set(blocked_cell["touched_by"]) == {"A", "B"}
    # The missing value must never be reinterpreted as zero for A.
    assert blocked_cell["value"] == -999

    codes = {issue["code"] for issue in result["blockers"]}
    assert "nodata_cell" in codes
    assert "count_shortfall" in codes

    shortfall = next(i for i in result["blockers"] if i["code"] == "count_shortfall")
    assert shortfall["zone_id"] == "A"
    assert shortfall["required"] == 2
    assert shortfall["valid_candidate_count"] == 1
    assert shortfall["shortfall"] == 1
    assert [c["cell"] for c in shortfall["available_cells"]] == [[0, 0]]
    assert shortfall["available_cells"][0]["value"] == 2
    assert [c["cell"] for c in shortfall["blocking_missing_cells"]] == [[0, 1]]

    # B can still be satisfied by the last valid cell; the report names the
    # actual stuck cell rather than silently zero-filling.
    assert any(i["code"] == "nodata_cell" and i["cell"] == [0, 1]
               for i in result["issues"])


def test_nan_cell_is_also_missing():
    zones, kwargs = row_zones()
    raw = np.array([[2.0, np.nan, 4.0]])
    result = reconcile_zones(
        raw, zones, affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is False
    assert result["missing"][0]["row"] == 0
    assert result["missing"][0]["col"] == 1


# ---------------------------------------------------------------------------
# Worked example 3: A=1, B=1 with one valid cell allowed to stay unassigned
# ---------------------------------------------------------------------------


def test_example3_one_spare_cell_has_truthful_reason():
    zones, kwargs = row_zones(a_count=1, b_count=1)
    result = reconcile_zones(
        np.array([[2, 9, 4]], dtype="int16"),
        zones, affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )

    assert result["ok"] is True
    # Canonical order tie-break keeps the earliest cell's first choice:
    # c0 -> A (value 2), contested middle c1 -> B (its registered choice,
    # value 9); the B-only last cell c2 stays unassigned.
    assert result["assignment_map"] == {
        "0,0": "A",
        "0,1": "B",
    }
    assert result["zones"]["A"]["pixels"][0]["value"] == 2
    assert result["zones"]["B"]["pixels"][0]["value"] == 9

    assert len(result["unassigned"]) == 1
    spare = result["unassigned"][0]
    assert spare["key"] == "0,2"
    assert spare["value"] == 4
    assert spare["status"] == "unassigned"
    reason = spare["reason"]
    assert reason["code"] == "quota_full"
    blocking_b = next(z for z in reason["blocking_zones"] if z["zone_id"] == "B")
    assert blocking_b["quota"] == 1
    assert blocking_b["assigned_cells"][0]["cell"] == [0, 1]
    assert blocking_b["assigned_cells"][0]["value"] == 9

    assert result["summary"]["assigned_cells"] == 2
    assert result["summary"]["unassigned_cells"] == 1
    assert_partition_recomputes(np.array([[2, 9, 4]]), UNIT_AFFINE, result)


def test_no_feasible_when_two_zones_cannot_be_served_together():
    # A needs 2 but only the first cell is a valid candidate (middle nodata);
    # even though B is fine, the joint delivery must be rejected.
    zones, kwargs = row_zones(a_count=2, b_count=1)
    result = reconcile_zones(
        np.array([[2, -999, 4]], dtype="int16"),
        zones, affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is False
    assert result["assignment_map"] == {}


# ---------------------------------------------------------------------------
# Uncovered cells
# ---------------------------------------------------------------------------


def test_cell_without_any_zone_is_uncovered():
    # Two small zones sit at opposite ends of a 1x4 raster; the union read
    # window spans all four cells, so the two middle cells are enumerated and
    # have no covering zone -> uncovered.
    zones = [
        {"id": "A", "geometry": box(0.01, 0.01, 0.99, 0.99), "count": 1},
        {"id": "B", "geometry": box(3.01, 0.01, 3.99, 0.99), "count": 1},
    ]
    result = reconcile_zones(
        np.array([[2, 9, 4, 7]], dtype="int16"),
        zones, affine=UNIT_AFFINE, nodata=-999,
        priority_order=["A", "B"],
    )
    assert result["ok"] is True
    assert result["assignment_map"] == {"0,0": "A", "0,3": "B"}
    assert {c["key"] for c in result["uncovered"]} == {"0,1", "0,2"}
    assert all(c["reason"]["code"] == "uncovered" for c in result["uncovered"])

    # The pure cell-table API reports the same status for explicit tables.
    pure = reconcile_cells(
        [
            {"row": 0, "col": 0, "value": 2, "candidates": ["A"]},
            {"row": 0, "col": 1, "value": 9, "candidates": []},
            {"row": 0, "col": 2, "value": 4, "candidates": []},
        ],
        [{"id": "A", "count": 1}],
    )
    assert pure["ok"] is True
    assert {c["key"] for c in pure["uncovered"]} == {"0,1", "0,2"}
    assert all(c["reason"]["code"] == "uncovered" for c in pure["uncovered"])


# ---------------------------------------------------------------------------
# Parent / child zone trees and signed value totals
# ---------------------------------------------------------------------------


FOUR_VALUES_1X4 = np.array([[2, 3, 5, 6]], dtype="int16")


def test_parent_child_total_8_8_picks_2_6_for_east_by_order():
    zones, kwargs = tree_zones(8, 8, geom=box(0.0, 0.0, 4.0, 1.0))
    result = reconcile_zones(
        FOUR_VALUES_1X4, zones, affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )

    assert result["ok"] is True
    # Old greedy priority would give East the first two cells {2,3}; the
    # signed total 8 forces {2,6} or {3,5}; order tie-break selects {2,6}.
    assert result["assignment_map"] == {
        "0,0": "east_child",
        "0,1": "west_child",
        "0,2": "west_child",
        "0,3": "east_child",
    }
    assert result["zones"]["east"]["sum"] == 8
    assert [p["value"] for p in result["zones"]["east"]["pixels"]] == [2, 6]
    assert result["zones"]["west"]["sum"] == 8
    assert [p["value"] for p in result["zones"]["west"]["pixels"]] == [3, 5]
    # Parent and child read the same dispatch.
    assert result["zones"]["east"]["count"] == result["zones"]["east_child"]["count"] == 2
    assert result["zones"]["east"]["sum"] == result["zones"]["east_child"]["sum"] == 8
    assert result["zones"]["west"]["sum"] == result["zones"]["west_child"]["sum"] == 8
    assert_partition_recomputes(FOUR_VALUES_1X4, UNIT_AFFINE, result)


def test_parent_child_registered_totals_7_9():
    zones, kwargs = tree_zones(7, 9, geom=box(0.0, 0.0, 4.0, 1.0))
    result = reconcile_zones(
        FOUR_VALUES_1X4, zones, affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is True
    assert result["assignment_map"] == {
        "0,0": "east_child",   # 2
        "0,1": "west_child",    # 3
        "0,2": "east_child",   # 5  -> 2+5=7
        "0,3": "west_child",    # 6  -> 3+6=9
    }
    assert result["zones"]["east"]["sum"] == 7
    assert result["zones"]["west"]["sum"] == 9
    assert result["zones"]["east_child"]["sum"] == 7
    assert result["zones"]["west_child"]["sum"] == 9
    assert_partition_recomputes(FOUR_VALUES_1X4, UNIT_AFFINE, result)


def test_parent_child_totals_6_10_have_no_joint_partition():
    zones, kwargs = tree_zones(6, 10, geom=box(0.0, 0.0, 4.0, 1.0))
    result = reconcile_zones(
        FOUR_VALUES_1X4, zones, affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is False
    codes = {i["code"] for i in result["blockers"]}
    assert "sum_unachievable" in codes
    east_issue = next(i for i in result["blockers"]
                      if i["code"] == "sum_unachievable" and i["zone_id"] == "east")
    # No two-cell subset of {2,3,5,6} sums to 6 or 10.
    assert 6 not in east_issue["achievable_totals"]
    west_issue = next(i for i in result["blockers"]
                      if i["code"] == "sum_unachievable" and i["zone_id"] == "west")
    assert 10 not in west_issue["achievable_totals"]
    # Global sum consistency and candidate sufficiency still hold.
    assert result["summary"]["valid_cells"] == 4
    assert result["summary"]["cells_total"] == 4


def test_cell_can_belong_to_children_of_different_parents():
    # Same four cells are candidates for one child under East AND one child
    # under West; the dispatch assigns each cell to exactly one leaf.
    zones, kwargs = tree_zones(8, 8)
    result = reconcile_zones(
        np.array([[2, 3], [5, 6]], dtype="int16"),
        zones, affine=GRID2_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is True
    destinations = list(result["assignment_map"].values())
    assert sorted(destinations) == ["east_child", "east_child",
                                   "west_child", "west_child"]
    # No cell appears under two leaves.
    assert len(result["assignment_map"]) == 4


# ---------------------------------------------------------------------------
# Four-edge-connected blocks
# ---------------------------------------------------------------------------

GRID2 = np.array([[2, 3], [5, 6]], dtype="int16")


def test_contiguity_not_required_allows_diagonal_pairs():
    zones, kwargs = tree_zones(8, 8, False, False)
    result = reconcile_zones(
        GRID2, zones, affine=GRID2_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is True
    # Canonical order gives East the diagonal {2 at (0,0), 6 at (1,1)}.
    assert result["assignment_map"] == {
        "0,0": "east_child",
        "0,1": "west_child",
        "1,0": "west_child",
        "1,1": "east_child",
    }


def test_both_locked_contiguous_diagonal_pairs_cannot_deliver():
    zones, kwargs = tree_zones(8, 8, True, True)
    result = reconcile_zones(
        GRID2, zones, affine=GRID2_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is False
    codes = {i["code"] for i in result["blockers"]}
    assert "contiguity_conflict" in codes
    conflict = next(i for i in result["blockers"]
                    if i["code"] == "contiguity_conflict")
    disconnected = {d["zone_id"]: d["cells"] for d in conflict["examples"][0]["disconnected"]}
    assert disconnected["east_child"] == [[0, 0], [1, 1]]
    assert disconnected["west_child"] == [[0, 1], [1, 0]]
    # The share and total checks alone pass for the diagonal pairs.
    assert result["summary"]["valid_cells"] == 4


def test_contiguous_totals_5_11_deliver_top_and_bottom_blocks():
    zones, kwargs = tree_zones(5, 11, True, True)
    result = reconcile_zones(
        GRID2, zones, affine=GRID2_AFFINE, nodata=-999, **kwargs,
    )
    assert result["ok"] is True
    assert result["assignment_map"] == {
        "0,0": "east_child",
        "0,1": "east_child",
        "1,0": "west_child",
        "1,1": "west_child",
    }
    east_child = result["zones"]["east_child"]
    west_child = result["zones"]["west_child"]
    assert east_child["sum"] == 5
    assert east_child["connected"] is True
    assert [(p["row"], p["col"], p["value"]) for p in east_child["pixels"]] == [
        (0, 0, 2),
        (0, 1, 3),
    ]
    assert all(p["first_choice_followed"] for p in east_child["pixels"])
    assert west_child["sum"] == 11
    assert west_child["connected"] is True
    assert [(p["row"], p["col"], p["value"]) for p in west_child["pixels"]] == [
        (1, 0, 5),
        (1, 1, 6),
    ]
    # Parent reads verify the same original numbers.
    assert result["zones"]["east"]["sum"] == 5
    assert result["zones"]["west"]["sum"] == 11
    assert_partition_recomputes(GRID2, GRID2_AFFINE, result)


def test_nodata_cell_cannot_bridge_contiguous_block():
    # 3-cell L-ish arrangement where a missing center would bridge two groups;
    # a locked zone needing a connected pair must fail when only diagonal-ish
    # valid cells remain.
    cells = [
        {"row": 0, "col": 0, "value": 2, "candidates": ["Z"]},
        {"row": 0, "col": 1, "value": None, "valid": False,
         "touched_by": ["Z"], "candidates": []},
        {"row": 1, "col": 1, "value": 6, "candidates": ["Z"]},
    ]
    result = reconcile_cells(
        cells,
        [{"id": "Z", "count": 2, "total": 8, "contiguous": True}],
    )
    assert result["ok"] is False
    assert any(i["code"] == "contiguity_conflict" for i in result["blockers"])


# ---------------------------------------------------------------------------
# Tiles / cold storage
# ---------------------------------------------------------------------------


def _write_tiled_seam_tif(path: Path) -> None:
    transform = Affine(1, 0, 100, 0, -1, 200)
    data = np.full((32, 32), 7, dtype="int16")
    # Four working cells straddle the 16-column tile seam (cols 15/16).
    data[0, 15] = 2
    data[0, 16] = 3
    data[1, 15] = 5
    data[1, 16] = 6
    with rasterio.open(
        path, "w", driver="GTiff", height=32, width=32, count=1,
        dtype="int16", crs="EPSG:32632", transform=transform,
        tiled=True, blockxsize=16, blockysize=16,
    ) as dst:
        dst.write(data, 1)


def test_tile_edge_neighbors_stay_connected(tmp_path):
    tif = tmp_path / "seam.tif"
    _write_tiled_seam_tif(tif)
    # Transform origin (100, 200): cell (r, c) spans x[100+c,101+c],
    # y[200-r-1, 200-r].  Top pair crosses x=116 (the tile seam col 15|16).
    zones = [
        {"id": "E", "geometry": box(115, 199, 117, 200),
         "count": 2, "total": 5, "contiguous": True},
        {"id": "W", "geometry": box(115, 198, 117, 199),
         "count": 2, "total": 11, "contiguous": True},
    ]
    result = reconcile_zones(str(tif), zones)
    assert result["ok"] is True
    assert result["assignment_map"] == {
        "0,15": "E",
        "0,16": "E",
        "1,15": "W",
        "1,16": "W",
    }
    assert result["zones"]["E"]["connected"] is True
    assert result["zones"]["W"]["connected"] is True


def test_only_zone_related_windows_are_read(tmp_path, monkeypatch):
    tif = tmp_path / "seam.tif"
    _write_tiled_seam_tif(tif)

    recorded = []
    real_raster = reconcile_module.Raster

    class SpyRaster(real_raster):
        def read(self, **kwargs):
            recorded.append(kwargs.get("window"))
            return super().read(**kwargs)

    monkeypatch.setattr(reconcile_module, "Raster", SpyRaster)
    zones = [
        {"id": "E", "geometry": box(115, 199, 117, 200), "count": 2, "total": 5},
        {"id": "W", "geometry": box(115, 198, 117, 199), "count": 2, "total": 11},
    ]
    result = reconcile_zones(str(tif), zones)
    assert result["ok"] is True
    assert recorded == [((0, 2), (15, 17))]
    assert result["raster"]["read_window"] == [[0, 2], [15, 17]]


# ---------------------------------------------------------------------------
# Pure cell API, GeoJSON and CLI publication
# ---------------------------------------------------------------------------


def test_reconcile_cells_dict_api_and_aliases():
    cells = [
        {"row": 0, "col": 0, "value": 2, "candidates": ["A"]},
        {"row": 0, "col": 1, "value": 9, "candidates": ["A", "B"]},
        {"row": 0, "col": 2, "value": 4, "candidates": ["B"]},
    ]
    zones = [
        {"id": "A", "count": 2},
        {"id": "B", "count": 1},
    ]
    result = reconcile_cells(cells, zones, priority_order=["B", "A"])
    assert result["ok"] is True
    assert result["assignment_map"] == {"0,0": "A", "0,1": "A", "0,2": "B"}

    # Module-level aliases and package exports point at the same entry points.
    assert reconcile_module.reconcile is reconcile_module.reconcile_zones
    from rasterstats import allocate_pixels, solve_partition
    from rasterstats import reconcile_cells as pkg_reconcile_cells
    from rasterstats import reconcile_zones as pkg_reconcile_zones

    assert pkg_reconcile_zones is reconcile_zones
    assert pkg_reconcile_cells is reconcile_cells
    assert solve_partition.__name__ == "reconcile_cells"
    assert allocate_pixels.__name__ == "reconcile_zones"


def test_result_to_geojson_has_every_cell_destination():
    zones, kwargs = row_zones()
    result = reconcile_zones(
        np.array([[2, 9, 4]], dtype="int16"), zones,
        affine=UNIT_AFFINE, nodata=-999, **kwargs,
    )
    geojson = result_to_geojson(result)
    assert geojson["type"] == "FeatureCollection"
    cell_features = [f for f in geojson["features"]
                      if f["properties"].get("kind") is None]
    assert len(cell_features) == 3
    destinations = {f["properties"]["key"]: f["properties"]["zone_id"]
                   for f in cell_features}
    assert destinations == {"0,0": "A", "0,1": "A", "0,2": "B"}
    # Cell centres use the affine transform: cell (0,1) centre is (1.5, 0.5).
    middle = next(f for f in cell_features if f["properties"]["key"] == "0,1")
    assert middle["geometry"]["coordinates"] == [1.5, 0.5]
    zone_features = [f for f in geojson["features"]
                     if f["properties"].get("kind") == "zone_report"]
    assert {f["properties"]["id"] for f in zone_features} == {"A", "B"}


def test_cli_reconcile_writes_report(tmp_path):
    tif = tmp_path / "cells.tif"
    with rasterio.open(
        tif, "w", driver="GTiff", height=1, width=3, count=1, dtype="int16",
        transform=UNIT_AFFINE,
    ) as dst:
        dst.write(np.array([[2, 9, 4]], dtype="int16"), 1)

    geojson_path = tmp_path / "zones.geojson"
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"zone_id": "A", "cleared": 2},
                "geometry": A_GEOM.__geo_interface__,
            },
            {
                "type": "Feature",
                "properties": {"zone_id": "B", "cleared": 1},
                "geometry": B_GEOM.__geo_interface__,
            },
        ],
    }
    geojson_path.write_text(json.dumps(fc), encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(
        reconcile_cli,
        [
            str(geojson_path),
            "--raster", str(tif),
            "--count-field", "cleared",
            "--priority-order", "B,A",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["assignment_map"] == {"0,0": "A", "0,1": "A", "0,2": "B"}
    assert payload["zones"]["A"]["sum"] == 11
    assert payload["zones"]["B"]["sum"] == 4

    # --geojson publishes cell point features.
    result_geo = runner.invoke(
        reconcile_cli,
        [str(geojson_path), "-r", str(tif), "--count-field", "cleared",
         "--priority-order", "B,A", "--geojson"],
    )
    assert result_geo.exit_code == 0, result_geo.output
    geo_payload = json.loads(result_geo.output)
    assert geo_payload["type"] == "FeatureCollection"
    assert len(geo_payload["features"]) >= 3


def test_original_zonal_stats_call_still_works():
    stats = zonal_stats(
        [A_GEOM.__geo_interface__],
        np.array([[2, 9, 4]], dtype="int16"),
        affine=UNIT_AFFINE,
        stats=["count", "sum", "mean"],
        all_touched=True,
        nodata=-999,
    )
    assert stats[0]["count"] == 2
    assert stats[0]["sum"] == 11


def test_reconcile_reads_geojson_and_tif_paths(tmp_path):
    tif = tmp_path / "cells.tif"
    with rasterio.open(
        tif, "w", driver="GTiff", height=1, width=3, count=1, dtype="int16",
        transform=UNIT_AFFINE,
    ) as dst:
        dst.write(np.array([[2, 9, 4]], dtype="int16"), 1)

    geojson_path = tmp_path / "zones.geojson"
    geojson_path.write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature",
             "properties": {"zone_id": "A", "count": 2, "priority": 1},
             "geometry": A_GEOM.__geo_interface__},
            {"type": "Feature",
             "properties": {"zone_id": "B", "count": 1, "priority": 0},
             "geometry": B_GEOM.__geo_interface__},
        ],
    }), encoding="utf-8")

    result = reconcile_zones(str(tif), str(geojson_path))
    assert result["ok"] is True
    assert result["assignment_map"] == {"0,0": "A", "0,1": "A", "0,2": "B"}
    # Numeric priority 0 for B makes the middle cell's first choice B.
    assert result["cells"][1]["first_choice"] == "B"


def test_compatibility_modules_and_main_namespace():
    import rasterstats.allocation as allocation
    import rasterstats.assignment as assignment
    import rasterstats.main as main_module

    assert allocation.reconcile_zones is reconcile_zones
    assert allocation.allocate_zones is reconcile_zones
    assert allocation.allocate_cells is reconcile_cells
    assert assignment.assign_pixels is reconcile_zones
    assert assignment.assign_cells is reconcile_cells
    assert main_module.reconcile_zones is reconcile_zones
    assert main_module.reconcile_cells is reconcile_cells

    import rasterstats

    assert rasterstats.reconcile_zones is reconcile_zones
    assert rasterstats.reconcile_cells is reconcile_cells
    assert rasterstats.allocate_pixels is reconcile_zones
    assert rasterstats.assign_pixels is reconcile_zones
    # The submodule stays importable as a module (not shadowed by a callable).
    import rasterstats.reconcile as rc_module

    assert hasattr(rc_module, "reconcile_zones")
    assert callable(rc_module.reconcile)


def test_chinese_property_aliases_are_accepted():
    cells = [
        {"row": 0, "col": 0, "value": 2, "候选区": ["甲"]},
        {"row": 0, "col": 1, "value": 9, "候选区": ["甲", "乙"]},
        {"row": 0, "col": 2, "value": 4, "候选区": ["乙"]},
    ]
    zones = [
        {"id": "甲", "清点数": 2},
        {"id": "乙", "清点数": 1},
    ]
    result = reconcile_cells(cells, zones, priority_order=["乙", "甲"])
    assert result["ok"] is True
    assert result["assignment_map"] == {"0,0": "甲", "0,1": "甲", "0,2": "乙"}
    assert result["zones"]["甲"]["sum"] == 11
    assert result["zones"]["乙"]["sum"] == 4


def test_work_order_manifest_entry_point():
    from rasterstats.reconcile import reconcile_order, reconcile_work_order

    order = {
        "raster": np.array([[2, 9, 4]], dtype="int16"),
        "affine": [1, 0, 0, 0, -1, 1],
        "nodata": -999,
        "all_touched": True,
        "zones": [
            {"id": "A", "geometry": A_GEOM, "count": 2},
            {"id": "B", "geometry": B_GEOM, "count": 1},
        ],
        "priority_order": ["B", "A"],
    }
    result = reconcile_work_order(order)
    assert result["ok"] is True
    assert result["assignment_map"] == {"0,0": "A", "0,1": "A", "0,2": "B"}
    assert reconcile_order is reconcile_work_order

    cell_order = {
        "cells": [
            {"row": 0, "col": 0, "value": 2, "candidates": ["A"]},
            {"row": 0, "col": 1, "value": 9, "candidates": ["A", "B"]},
            {"row": 0, "col": 2, "value": 4, "candidates": ["B"]},
        ],
        "zones": [{"id": "A", "count": 2}, {"id": "B", "count": 1}],
        "priority_order": ["B", "A"],
    }
    pure = reconcile_work_order(cell_order)
    assert pure["ok"] is True
    assert pure["assignment_map"] == {"0,0": "A", "0,1": "A", "0,2": "B"}

    with pytest.raises(Exception):
        reconcile_work_order({"zones": []})
