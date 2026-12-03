# -*- coding: utf-8 -*-
"""
Tests for the GSB1109-PERSONAL-59965 local integer-grid patch component
(``geobuf.patch``).

The scenario is the one fixed by the hand-over sheet: a precision-0
MultiPolygon whose first outer ring is (0,0),(8,0),(8,8),(0,8) with the first
point closed, an inner ring starting at (2,2), a second polygon and a second
Feature carrying the same id.
"""

import json

import pytest
from click.testing import CliRunner

from geobuf import Encoder, Decoder
from geobuf import geobuf_pb2
from geobuf.patch import (
    PatchConflictError,
    PatchSession,
    apply_orders,
    inspect_package,
    verify_receipt,
)
from geobuf.scripts.cli import cli


TASK_ID = "SITE-59965"


def build_site():
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": TASK_ID,
                "properties": {
                    "点位名称": "一号外环巡测段",
                    "环节编号": 59965,          # pos_int encoding
                    "偏移系数": 1.25,            # double encoding
                    "已复核": True,              # bool encoding
                    "备注": ["整数格", "精度0"],  # json_value encoding
                },
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [
                        [
                            [[0, 0], [8, 0], [8, 8], [0, 8], [0, 0]],
                            [[2, 2], [6, 2], [6, 6], [2, 6], [2, 2]],
                        ],
                        [[[10, 10], [12, 10], [12, 12], [10, 12], [10, 10]]],
                    ],
                },
            },
            {
                "type": "Feature",
                "id": TASK_ID,
                "properties": {"点位名称": "同ID备查点"},
                "geometry": {"type": "Point", "coordinates": [3, 3]},
            },
        ],
    }


@pytest.fixture
def prev_pbf():
    return Encoder().encode(build_site(), precision=0)


def review_batch():
    return {
        "batch_id": "PB-01",
        "orders": [
            {"order_id": "WO-01", "feature": 1, "path": [0], "ring": 0,
             "vertex": 0, "delta": [1, 0]},
            {"order_id": "WO-02", "feature": 1, "path": [0], "ring": 0,
             "vertex": 1, "delta": [1, 0]},
        ],
    }


def outer_ring(pbf):
    doc = Decoder().decode(pbf)
    return doc["features"][0]["geometry"]["coordinates"][0][0], doc


# ---------------------------------------------------------------------------
# Core acceptance scenario
# ---------------------------------------------------------------------------

def test_fixture_raw_structure_matches_sheet(prev_pbf):
    info = inspect_package(prev_pbf)
    assert info["precision"] == 0
    assert info["duplicate_ids"] == [{"id": TASK_ID, "occurrences": [1, 2]}]
    by_addr = {(tuple(r["geometry_path"]), r["ring"]): r for r in info["rings"]}
    outer = by_addr[((0,), 0)]
    assert outer["stored_length"] == 4
    assert outer["reopened_length"] == 5
    assert outer["raw_deltas"] == [0, 0, 8, 0, 0, 8, -8, 0]
    assert outer["reopened_quantized"] == [[0, 0], [8, 0], [8, 8], [0, 8], [0, 0]]
    inner = by_addr[((0,), 1)]
    assert inner["raw_deltas"] == [2, 2, 4, 0, 0, 4, -4, 0]
    second_poly = by_addr[((1,), 0)]
    assert second_poly["raw_deltas"] == [10, 10, 2, 0, 0, 2, -2, 0]


def test_main_two_east_moves_reopen_exactly_as_sheet(prev_pbf):
    result = apply_orders(prev_pbf, batches=[review_batch()])
    assert result.ok
    outer, doc = outer_ring(result.pbf)
    assert outer == [[1.0, 0.0], [9.0, 0.0], [8.0, 8.0], [0.0, 8.0], [1.0, 0.0]]

    coords = doc["features"][0]["geometry"]["coordinates"]
    assert coords[0][1] == [[2.0, 2.0], [6.0, 2.0], [6.0, 6.0], [2.0, 6.0], [2.0, 2.0]]
    assert coords[1][0] == [[10.0, 10.0], [12.0, 10.0], [12.0, 12.0],
                             [10.0, 12.0], [10.0, 10.0]]

    dup = doc["features"][1]
    assert dup["id"] == TASK_ID
    assert dup["geometry"]["coordinates"] == [3.0, 3.0]
    assert dup["properties"] == {"点位名称": "同ID备查点"}


def test_properties_value_types_keys_and_precision_preserved(prev_pbf):
    result = apply_orders(prev_pbf, batches=[review_batch()])
    doc = Decoder().decode(result.pbf)
    props = doc["features"][0]["properties"]
    assert props["环节编号"] == 59965 and isinstance(props["环节编号"], int)
    assert props["偏移系数"] == 1.25 and isinstance(props["偏移系数"], float)
    assert props["已复核"] is True and isinstance(props["已复核"], bool)
    assert props["备注"] == ["整数格", "精度0"]
    assert props["点位名称"] == "一号外环巡测段"

    before = geobuf_pb2.Data(); before.ParseFromString(prev_pbf)
    after = geobuf_pb2.Data(); after.ParseFromString(result.pbf)
    assert list(after.keys) == list(before.keys)
    assert after.precision == before.precision == 0
    assert after.dimensions == before.dimensions == 2
    # Feature property index pairs and value pools are untouched.
    f0b, f0a = before.feature_collection.features[0], after.feature_collection.features[0]
    assert list(f0a.properties) == list(f0b.properties)
    assert len(f0a.values) == len(f0b.values)
    f1b, f1a = before.feature_collection.features[1], after.feature_collection.features[1]
    assert list(f1a.properties) == list(f1b.properties)
    assert len(f1a.values) == len(f1b.values)


def test_receipt_verification_passes(prev_pbf):
    result = apply_orders(prev_pbf, batches=[review_batch()])
    report = verify_receipt(result.pbf, result.receipt)
    assert report["ok"], report
    assert report["summary"]["failed"] == 0
    # Receipt names the actual changed locations and before/after grid coords.
    locs = {(c["location"]["feature_occurrence"],
             tuple(c["location"]["geometry_path"]), c["location"]["ring"],
             c["location"]["signed_vertex"]) for c in result.receipt["applied_changes"]}
    assert (1, (0,), 0, 0) in locs
    assert (1, (0,), 0, 1) in locs
    by_uid = {c["point_uid"]: c for c in result.receipt["applied_changes"]}
    origin = next(c for c in result.receipt["applied_changes"]
                  if c["point_uid"].endswith("#pt0"))
    second = next(c for c in result.receipt["applied_changes"]
                   if c["point_uid"].endswith("#pt1"))
    assert origin["quantized_before"] == [0, 0]
    assert origin["quantized_after"] == [1, 0]
    assert origin["delta_applied"] == [1, 0]
    # Origin edit perturbs delta index 0 (own, +1) and index 2 (next boundary, -1).
    origin_trace = {(d["segment_index"], d["delta_added"])
                    for d in origin["raw_delta_perturbation"]}
    assert (0, 1) in origin_trace and (2, -1) in origin_trace
    # Second-vertex edit perturbs index 2 (own, +1) and index 4 (boundary, -1).
    second_trace = {(d["segment_index"], d["delta_added"])
                    for d in second["raw_delta_perturbation"]}
    assert (2, 1) in second_trace and (4, -1) in second_trace
    # Composed ring-level diff is exactly indices 0 (0->1) and 4 (0->-1);
    # the shared boundary index 2 nets to zero so the delta between the two
    # equally-shifted first vertices stays 8.
    ring_diff = {(d["segment_index"], d["before"], d["after"])
                for d in origin["ring_raw_delta_diff"]}
    assert ring_diff == {(0, 0, 1), (4, 0, -1)}


def test_original_package_bytes_not_modified(prev_pbf):
    original = prev_pbf
    apply_orders(prev_pbf, batches=[review_batch()])
    assert prev_pbf == original  # bytes object is immutable anyway; input not rewritten


# ---------------------------------------------------------------------------
# Seam closure alias alignment and conflicts
# ---------------------------------------------------------------------------

ALIAS_SAME = {
    "batch_id": "PB-02",
    "orders": [
        {"order_id": "WO-03", "feature": 1, "path": [0], "ring": 0,
         "vertex": 4, "delta": [1, 0]},
    ],
}

ALIAS_DIFFERENT = {
    "batch_id": "PB-03",
    "orders": [
        {"order_id": "WO-04", "feature": 1, "path": [0], "ring": 0,
         "vertex": 4, "target": [3, 0]},
    ],
}


def test_seam_alias_same_change_moves_origin_once(prev_pbf):
    main = apply_orders(prev_pbf, batches=[review_batch()])
    merged = apply_orders(prev_pbf, batches=[review_batch(), ALIAS_SAME])

    outer_main, _ = outer_ring(main.pbf)
    outer_merged, _ = outer_ring(merged.pbf)
    assert outer_merged == outer_main == [
        [1.0, 0.0], [9.0, 0.0], [8.0, 8.0], [0.0, 8.0], [1.0, 0.0]]
    # The merged batch plans the same edits -> byte-identical package.
    assert merged.pbf == main.pbf

    outer_raw = merged.receipt["inventory_after"][0]["raw_deltas"]
    assert outer_raw == [1, 0, 8, 0, -1, 8, -8, 0]
    alignment = merged.receipt["alias_alignments"]
    assert len(alignment) == 1
    sig_roles = sorted(s["signed_role"] for s in alignment[0]["signatures"])
    assert sig_roles == ["origin", "seam_closure"]
    assert alignment[0]["effective_delta"] == [1, 0]
    origin_change = next(c for c in merged.receipt["applied_changes"]
                         if c["point_uid"].endswith("#pt0"))
    assert origin_change["merged_once"] is True
    assert len(origin_change["merged_signatures"]) == 2


def test_alias_different_target_reports_two_signed_positions(prev_pbf):
    with pytest.raises(PatchConflictError) as excinfo:
        apply_orders(prev_pbf, batches=[review_batch(), ALIAS_DIFFERENT])
    conflicts = excinfo.value.conflicts
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["code"] == "incompatible_targets"
    assert conflict["alias_origin_seam_pair"] is True
    roles = sorted(s["signed_role"] for s in conflict["signatures"])
    assert roles == ["origin", "seam_closure"]
    by_vertex = {s["vertex"]: s for s in conflict["signatures"]}
    assert by_vertex[0]["delta"] == [1, 0]
    assert by_vertex[4]["target"] == [3, 0]
    message = conflict["message"]
    assert "序号0[原点(顶点0)]" in message
    assert "序号4[接缝末点/闭合别名(顶点4)]" in message
    assert "SITE-59965" in message


def test_conflict_non_strict_returns_receipt_without_package(prev_pbf):
    result = apply_orders(prev_pbf, batches=[review_batch(), ALIAS_DIFFERENT],
                          strict=False)
    assert result.pbf is None
    assert not result.ok
    assert result.receipt["conflicts"][0]["code"] == "incompatible_targets"


def test_two_batches_incompatible_on_same_actual_point(prev_pbf):
    team_a = {"batch_id": "PB-A", "orders": [
        {"order_id": "WO-A", "feature": 1, "path": [0], "ring": 0,
         "vertex": 0, "delta": [1, 0]}]}
    team_b = {"batch_id": "PB-B", "orders": [
        {"order_id": "WO-B", "feature": 1, "path": [0], "ring": 0,
         "vertex": 4, "delta": [2, 0]}]}
    with pytest.raises(PatchConflictError) as excinfo:
        apply_orders(prev_pbf, batches=[team_a, team_b])
    conflict = excinfo.value.conflicts[0]
    assert sorted(s["batch_id"] for s in conflict["signatures"]) == ["PB-A", "PB-B"]
    assert conflict["proposed_deltas"] == [[1, 0], [2, 0]]


def test_identical_cross_batch_signatures_dedupe(prev_pbf):
    team_a = {"batch_id": "PB-A", "orders": [
        {"order_id": "WO-A", "feature": 1, "path": [0], "ring": 0,
         "vertex": 0, "delta": [1, 0]}]}
    team_b = {"batch_id": "PB-B", "orders": [
        {"order_id": "WO-B", "feature": 1, "path": [0], "ring": 0,
         "vertex": 4, "delta": [1, 0]}]}
    result = apply_orders(prev_pbf, batches=[team_a, team_b])
    outer, _ = outer_ring(result.pbf)
    assert outer[0] == [1.0, 0.0] and outer[-1] == [1.0, 0.0]
    raw = result.receipt["inventory_after"][0]["raw_deltas"]
    # One origin-only +1: first delta becomes 1, the d1 boundary delta
    # shrinks from 8 to 7; a naive double application would give raw[0] == 2.
    assert raw[0] == 1 and raw[2] == 7 and raw[4] == 0


# ---------------------------------------------------------------------------
# Untouched cross-ring raw sequences
# ---------------------------------------------------------------------------

def test_untouched_rings_keep_raw_delta_sequences(prev_pbf):
    before = inspect_package(prev_pbf)
    result = apply_orders(prev_pbf, batches=[review_batch()])
    after = inspect_package(result.pbf)
    before_map = {(tuple(r["geometry_path"]), r["ring"]): r for r in before["rings"]}
    after_map = {(tuple(r["geometry_path"]), r["ring"]): r for r in after["rings"]}
    for key in [((0,), 1), ((1,), 0)]:
        assert after_map[key]["raw_deltas"] == before_map[key]["raw_deltas"]
        assert after_map[key]["quantized"] == before_map[key]["quantized"]
    # The targeted outer ring's length is unchanged for coordinate-only edits.
    assert after_map[((0,), 0)]["stored_length"] == 4


# ---------------------------------------------------------------------------
# Versioned archives: approved insert / revoke + late old orders
# ---------------------------------------------------------------------------

ADDR = {"feature": 1, "path": [0], "ring": 0}


def test_inserted_vertex_shifts_display_ordinals_but_not_identity(prev_pbf):
    session = PatchSession(prev_pbf)
    session.snapshot("archive-v1")
    session.insert_vertex(ADDR, at=1, quantized=[4, 0])
    session.snapshot("volume-v2-insert", parent="archive-v1")
    v2 = session.save()

    outer, _ = outer_ring(v2)
    assert outer == [[0.0, 0.0], [4.0, 0.0], [8.0, 0.0], [8.0, 8.0],
                     [0.0, 8.0], [0.0, 0.0]]
    info = inspect_package(v2)
    outer_info = {(tuple(r["geometry_path"]), r["ring"]): r for r in info["rings"]}[((0,), 0)]
    assert outer_info["stored_length"] == 5
    assert outer_info["reopened_length"] == 6

    late = {"batch_id": "PB-LATE", "version": "archive-v1", "orders": [
        {"order_id": "WO-LATE", "feature": 1, "path": [0], "ring": 0,
         "vertex": 1, "delta": [1, 0]}]}
    result = session.apply_orders([late])
    outer_late, doc = outer_ring(result.pbf)
    # v1 ordinal 1 was the original (8,0); in v2 it now sits at slot 2.
    # The newly inserted (4,0) occupying display ordinal 1 must NOT move.
    assert outer_late == [[0.0, 0.0], [4.0, 0.0], [9.0, 0.0], [8.0, 8.0],
                          [0.0, 8.0], [0.0, 0.0]]
    change = result.receipt["applied_changes"][0]
    assert change["location"]["signed_vertex"] == 1
    assert change["location"]["current_slot"] == 2
    assert change["quantized_before"] == [8, 0]
    assert change["quantized_after"] == [9, 0]
    # Later untouched originals do not drift after the insertion.
    assert outer_late[3] == [8.0, 8.0]
    assert outer_late[4] == [0.0, 8.0]
    # Other polygons / duplicate feature untouched.
    assert doc["features"][0]["geometry"]["coordinates"][0][1] == \
        build_site()["features"][0]["geometry"]["coordinates"][0][1]
    assert doc["features"][1]["geometry"]["coordinates"] == [3.0, 3.0]
    assert verify_receipt(result.pbf, result.receipt)["ok"]


def test_delete_vertex_rebuilds_sequence_and_closure(prev_pbf):
    session = PatchSession(prev_pbf)
    session.snapshot("archive-v1")
    session.delete_vertex(ADDR, at=3)  # revoke original (0,8)
    v2 = session.save()
    outer, _ = outer_ring(v2)
    assert outer == [[0.0, 0.0], [8.0, 0.0], [8.0, 8.0], [0.0, 0.0]]
    info = inspect_package(v2)
    ring = {(tuple(r["geometry_path"]), r["ring"]): r for r in info["rings"]}[((0,), 0)]
    assert ring["stored_length"] == 3
    assert ring["closed"] is True
    # Adjacent rings keep their own spans/sequences.
    inner = {(tuple(r["geometry_path"]), r["ring"]): r for r in info["rings"]}[((0,), 1)]
    assert inner["raw_deltas"] == [2, 2, 4, 0, 0, 4, -4, 0]


def test_correction_for_revoked_point_conflicts_and_keeps_previous_volume(prev_pbf):
    session = PatchSession(prev_pbf)
    session.snapshot("archive-v1")
    session.delete_vertex(ADDR, at=3)
    approved_v2 = session.save()
    session.snapshot("volume-v2-delete", parent="archive-v1")

    late_rev = {"batch_id": "PB-REV", "version": "archive-v1", "orders": [
        {"order_id": "WO-REV", "feature": 1, "path": [0], "ring": 0,
         "vertex": 3, "delta": [0, 1]}]}
    with pytest.raises(PatchConflictError) as excinfo:
        session.apply_orders([late_rev], strict=True)
    conflict = excinfo.value.conflicts[0]
    assert conflict["code"] == "point_revoked"
    assert conflict["point"]["point_uid"].endswith("#pt3")

    result = session.apply_orders([late_rev], strict=False)
    assert result.pbf is None
    assert result.receipt["conflicts"][0]["code"] == "point_revoked"
    # The approved previous volume is unchanged.
    assert session.save() == approved_v2


def test_versioned_target_uses_archive_grid(prev_pbf):
    """A target expressed in the declared archive grid is converted to delta."""
    session = PatchSession(prev_pbf)
    session.snapshot("archive-v1")
    # No structural change; target absolute (2,0) for v1 vertex 0.
    order = {"batch_id": "PB-T", "version": "archive-v1", "orders": [
        {"order_id": "WO-T", "feature": 1, "path": [0], "ring": 0,
         "vertex": 0, "target": [2, 0]}]}
    result = session.apply_orders([order])
    outer, _ = outer_ring(result.pbf)
    assert outer[0] == [2.0, 0.0] and outer[-1] == [2.0, 0.0]
    change = result.receipt["applied_changes"][0]
    assert change["delta_applied"] == [2, 0]


# ---------------------------------------------------------------------------
# Addressing robustness / other packages
# ---------------------------------------------------------------------------

def test_feature_index_zero_based_alias_and_geometry_collection_path():
    site = {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "id": "GC-1",
             "geometry": {"type": "GeometryCollection", "geometries": [
                 {"type": "Polygon", "coordinates": [
                     [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}]}},
        ],
    }
    pbf = Encoder().encode(site, precision=0)
    # Path [0] selects the Polygon inside the GeometryCollection.
    result = apply_orders(pbf, orders=[
        {"order_id": "WO-GC", "feature_index": 0, "path": [0], "ring": 0,
         "vertex": 0, "delta": [3, 0]}])
    doc = Decoder().decode(result.pbf)
    ring = doc["features"][0]["geometry"]["geometries"][0]["coordinates"][0]
    assert ring == [[3.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [3.0, 0.0]]


def test_empty_order_list_reserializes_and_decodes(prev_pbf):
    result = apply_orders(prev_pbf, orders=[])
    assert result.ok
    assert Decoder().decode(result.pbf) == Decoder().decode(prev_pbf)


def test_unknown_vertex_and_missing_ring_raise(prev_pbf):
    with pytest.raises(Exception):
        apply_orders(prev_pbf, orders=[
            {"feature": 1, "path": [0], "ring": 0, "vertex": 99, "delta": [1, 0]}])
    with pytest.raises(Exception):
        apply_orders(prev_pbf, orders=[
            {"feature": 1, "path": [9], "ring": 0, "vertex": 0, "delta": [1, 0]}])
    with pytest.raises(Exception):
        apply_orders(prev_pbf, orders=[
            {"feature": 9, "path": [], "ring": 0, "vertex": 0, "delta": [1, 0]}])


def test_non_integer_grid_delta_rejected(prev_pbf):
    with pytest.raises(Exception):
        apply_orders(prev_pbf, orders=[
            {"feature": 1, "path": [0], "ring": 0, "vertex": 0, "delta": [1.5, 0]}])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_patch_apply_verify_inspect(tmp_path, prev_pbf):
    pkg = tmp_path / "prev.pbf"
    pkg.write_bytes(prev_pbf)
    orders = tmp_path / "orders.json"
    orders.write_text(json.dumps(review_batch(), ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "patched.pbf"
    receipt = tmp_path / "receipt.json"

    runner = CliRunner()
    res = runner.invoke(cli, ["patch", "apply", "--package", str(pkg),
                             "--orders", str(orders), "--output", str(out),
                             "--receipt", str(receipt)])
    assert res.exit_code == 0, res.output
    assert out.exists() and receipt.exists()

    verify = runner.invoke(cli, ["patch", "verify", str(out), str(receipt)])
    assert verify.exit_code == 0, verify.output
    assert json.loads(verify.output)["ok"] is True

    inspect = runner.invoke(cli, ["patch", "inspect", str(pkg)])
    assert inspect.exit_code == 0
    info = json.loads(inspect.output)
    assert len(info["rings"]) == 3
    assert info["duplicate_ids"] == [{"id": TASK_ID, "occurrences": [1, 2]}]


def test_cli_conflict_exits_2_and_writes_no_package(tmp_path, prev_pbf):
    pkg = tmp_path / "prev.pbf"
    pkg.write_bytes(prev_pbf)
    combined = [review_batch(), ALIAS_DIFFERENT]
    orders = tmp_path / "combined.json"
    orders.write_text(json.dumps(combined, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "bad.pbf"
    receipt = tmp_path / "conflict.json"
    runner = CliRunner()
    res = runner.invoke(cli, ["patch", "apply", "--package", str(pkg),
                              "--orders", str(orders), "--output", str(out),
                              "--receipt", str(receipt)])
    assert res.exit_code == 2
    assert not out.exists()
    assert "incompatible_targets" in res.output
    assert json.loads(receipt.read_text(encoding="utf-8"))["conflicts"]
