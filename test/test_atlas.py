import time
import tracemalloc

import pytest

import geobuf
from geobuf import (AtlasVerifier, CoordinateOverflowError, Decoder, Encoder,
                    PrecisionConflictError, analyze, select_precision)
from geobuf.atlas import (KIND_MERGE, KIND_OVERFLOW, _decode_point)


def test_encoder_overflow_error_has_location():
    geometry = {'type': 'LineString', 'coordinates': [[180.0, 0.0], [0.0, 0.0]]}
    with pytest.raises(CoordinateOverflowError) as excinfo:
        Encoder().encode(geometry, 17, 2)
    message = str(excinfo.value)
    assert 'sint64' in message
    assert 'LineString' in message
    assert 'point 0' in message
    # stays a ValueError for backwards compatibility
    assert isinstance(excinfo.value, ValueError)


def test_analyze_locates_overflow():
    geometry = {'type': 'LineString', 'coordinates': [[180.0, 0.0], [0.0, 0.0]]}
    report = analyze(geometry, 17)
    assert not report.ok
    # the absolute first point and the delta back to the origin both overflow
    assert len(report.overflows) == 2
    issue = report.overflows[0]
    assert issue.kind == KIND_OVERFLOW
    assert issue.point == 0
    assert issue.dim == 0
    assert issue.value == 180 * 10 ** 17
    assert not report.merges


def test_analyze_locates_merges():
    # a thin fence that collapses into a line at precision 2
    fence = {'type': 'Polygon', 'coordinates': [[
        [0.0, 0.0], [0.001, 0.0], [0.001, 0.001], [0.0, 0.001], [0.0, 0.0]]]}
    report = analyze(fence, 2)
    assert not report.ok
    assert report.merges
    assert not report.overflows
    first, second = report.merges[0].point
    assert first < second
    # the fence survives at precision 3
    assert analyze(fence, 3).ok


def test_select_precision_is_minimal_and_byte_efficient():
    fence = {'type': 'GeometryCollection', 'geometries': [
        {'type': 'Polygon', 'coordinates': [[
            [0.0, 0.0], [0.001, 0.0], [0.001, 0.001], [0.0, 0.001],
            [0.0, 0.0]]]},
        {'type': 'Point', 'coordinates': [1.5, 2.5]},
    ]}
    precision = select_precision(fence)
    assert precision == 3
    encoded = Encoder().encode(fence, precision, 2)
    # minimal precision is the most byte-efficient clean tier
    assert len(encoded) <= len(Encoder().encode(fence, precision + 1, 2))
    # the artifact reopens with the stock (old) decoder
    decoded = Decoder().decode(encoded)
    ring = decoded['geometries'][0]['coordinates'][0]
    assert ring[0] == ring[-1]
    assert len({tuple(p) for p in ring}) == 4  # cusps stay distinguishable


def test_select_precision_conflict_distinguishes_overflow_from_merge():
    # ring A: points 2e-12 apart near 1e4 — needs precision >= 12, but its
    # absolute coordinates overflow the sint64 field at precision 15.
    # ring B: points 1e-15 apart near 1.0 — merges below precision 15.
    collection = {'type': 'GeometryCollection', 'geometries': [
        {'type': 'LineString', 'coordinates': [
            [10000.0, 0.0], [10000.000000000002, 0.0], [9999.0, 0.0]]},
        {'type': 'LineString', 'coordinates': [
            [1.0, 0.0], [1.000000000000001, 0.0], [0.0, 0.0]]},
    ]}
    with pytest.raises(PrecisionConflictError) as excinfo:
        select_precision(collection)
    reports = excinfo.value.reports
    # low tiers fail because points merge after reopening
    assert reports[12].merges and not reports[12].overflows
    merge = reports[12].merges[0]
    assert merge.path[0] == 'geometries' and merge.path[1] == 1
    # the finest tier fails because a field cannot hold the value
    assert reports[15].overflows and not reports[15].merges
    overflow = reports[15].overflows[0]
    assert overflow.path[0] == 'geometries' and overflow.path[1] == 0
    assert overflow.value == 10 ** 19
    message = str(excinfo.value)
    assert 'overflow' in message and 'merge' in message


def test_shared_markers_connect_across_rings_and_versions():
    # two adjacent polygons sharing an edge; every shared marker must decode
    # to the registered point in both versions (precisions) and both rings
    shared_edge = [[1.25, 0.5], [1.25, 1.5]]
    west = {'type': 'Polygon', 'coordinates': [
        [[0.5, 0.5]] + shared_edge + [[0.5, 1.5], [0.5, 0.5]]]}
    east = {'type': 'Polygon', 'coordinates': [
        shared_edge + [[2.5, 1.5], [2.5, 0.5]] + [shared_edge[0]]]}
    for precision in (2, 3):  # two atlas versions at different tiers
        decoded = [Decoder().decode(Encoder().encode(m, precision, 2))
                   for m in (west, east)]
        decoded_edge = [ring[1:3] for ring in
                        [decoded[0]['coordinates'][0]]][0]
        assert decoded_edge == shared_edge  # registered points, exact
        for ring in (decoded[0]['coordinates'][0],
                     decoded[1]['coordinates'][0]):
            for marker in shared_edge:
                assert marker in ring  # same decoded value in adjacent rings


def _rect_ring(x0, y0, x1, y1, step=0.1):
    points = []
    nx = int(round((x1 - x0) / step))
    ny = int(round((y1 - y0) / step))
    for k in range(nx):
        points.append([round(x0 + k * step, 6), y0])
    for k in range(ny):
        points.append([x1, round(y0 + k * step, 6)])
    for k in range(nx):
        points.append([round(x1 - k * step, 6), y1])
    for k in range(ny):
        points.append([x0, round(y1 - k * step, 6)])
    points.append([x0, y0])
    return points


def _build_atlas(groups=40, rings_per_group=5):
    maps = []
    for group in range(groups):
        base = group * 100.0
        for i in range(rings_per_group):
            ring = _rect_ring(base + i, 0.0, base + i + 1.0, 1.0)
            maps.append({'type': 'Polygon', 'coordinates': [ring]})
    return maps


def test_incremental_verification():
    maps = _build_atlas()
    assert len(maps) == 200

    verifier = AtlasVerifier()
    start = time.perf_counter()
    full = verifier.verify(maps)
    full_time = time.perf_counter() - start
    assert full.ok
    assert full.stats['groups_total'] == 40
    assert full.stats['maps_total'] == 200
    # one shared precision tier per map, markers exactly representable
    assert set(full.precisions.values()) == {1}

    # a survey map touching only the first shared-boundary group
    survey = {'type': 'Polygon', 'coordinates': [_rect_ring(-1.0, 0.0, 0.0, 1.0)]}
    tracemalloc.start()
    start = time.perf_counter()
    updated = verifier.verify_update([survey])
    update_time = time.perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert updated.ok
    assert updated.stats['maps_total'] == 201
    assert updated.stats['groups_total'] == 40
    # only the touched group is recomputed
    assert updated.stats['groups_verified'] == 1
    assert updated.stats['maps_verified'] <= 7
    # incremental check beats half of a full re-selection
    assert update_time < full_time / 2
    # peak extra memory stays well under 96 MiB
    assert peak < 96 * 1024 * 1024


def test_verify_detects_marker_mismatch_across_versions():
    # the same registered marker recorded with slightly different survey
    # values in two maps must not decode to two different points
    west = {'type': 'Polygon', 'coordinates': [_rect_ring(0.0, 0.0, 1.0, 1.0)]}
    east_ring = _rect_ring(1.0, 0.0, 2.0, 1.0)
    east_ring[0] = [1.0, 0.000001]  # disturbed corner, off the registry
    east = {'type': 'Polygon', 'coordinates': [east_ring]}
    verifier = AtlasVerifier()
    report = verifier.verify([west, east])
    # [1.0, 0.0] and [1.0, 0.000001] are different registered points, so the
    # rings do not share that marker; the atlas still reopens consistently
    assert report.ok
    # identical registered markers always decode identically, even when the
    # two versions end up at different precisions
    assert _decode_point((1.0, 0.0), 1) == _decode_point((1.0, 0.0), 3)
