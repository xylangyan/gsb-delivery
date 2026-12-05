"""
Tests for the original-map slope-window occlusion sign-off added to
pyvisgraph (``pyvisgraph.occlusion``).

The small survey map from the task statement is used throughout:

* origin O = (0, 0), rays R_m(t) = (t, m*t) in the positive-x half-plane;
* contour A: rectangle [2, 3] x [0, 1] (fence);
* contour B: rectangle [4, 5] x [-1, 3] (barrier);
* approved slope window m in [-1, 1].

Every open/closed boundary and every representative direction is checked with
the exact Fraction ray/edge geometry; the sweep itself is event-driven over
the original vertex turning directions.
"""
from __future__ import division

import json
import time
from fractions import Fraction
from pathlib import Path

import pytest

import pyvisgraph as vg
from pyvisgraph.graph import Point, Graph
from pyvisgraph.occlusion import (
    OcclusionSignoff,
    OcclusionTable,
    build_occlusion_table,
    build_signoff_table,
    certify_occlusion,
    ray_first_contact,
    polygons_from_graph,
    load_map_file,
    validate_supported_input,
)
import pyvisgraph.occlusion_table as occlusion_table_alias

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_MAP_JSON = REPO_ROOT / "examples" / "data" / "survey_small_map.json"


def frac_point(values):
    """Build an exact (x, y) Fraction pair from (x, y) or (x, y_num, y_den)."""
    if len(values) == 2:
        return Fraction(values[0]), Fraction(values[1])
    return Fraction(values[0]), Fraction(values[1], values[2])


def make_a():
    # A = [2, 3] x [0, 1], CCW order. Edge ids:
    # 0 bottom (2,0)->(3,0); 1 right (3,0)->(3,1);
    # 2 top (3,1)->(2,1);    3 left (2,1)->(2,0).
    return [Point(2, 0), Point(3, 0), Point(3, 1), Point(2, 1)]


def make_b():
    # B = [4, 5] x [-1, 3], CCW order. Edge ids:
    # 0 bottom (4,-1)->(5,-1); 1 right (5,-1)->(5,3);
    # 2 top (5,3)->(4,3);      3 left (4,3)->(4,-1).
    return [Point(4, -1), Point(5, -1), Point(5, 3), Point(4, 3)]


@pytest.fixture
def original_table():
    return build_occlusion_table(
        [make_a(), make_b()],
        origin=(0, 0),
        slope_window=(-1, 1),
        contour_names=["A", "B"],
        validate=True,
    )


def first_keys(table, slope):
    return tuple(sorted(c.key for c in table.first_at(slope)))


# ---------------------------------------------------------------------------
# Package surface
# ---------------------------------------------------------------------------

def test_public_api_exported():
    assert vg.OcclusionSignoff is OcclusionSignoff
    assert vg.OcclusionTable is OcclusionTable
    assert vg.build_occlusion_table is build_occlusion_table
    assert vg.build_signoff_table is build_signoff_table
    assert vg.certify_occlusion is certify_occlusion
    assert vg.ray_first_contact is ray_first_contact
    assert occlusion_table_alias.OcclusionSignoff is OcclusionSignoff
    # Tuple coordinates and string slopes are accepted end-to-end.
    table = OcclusionSignoff(
        [[(2, 0), (3, 0), (3, 1), (2, 1)]],
        origin=(0, 0), slope_window=("0", "1/2"), contour_names=["A"])
    assert first_keys(table, "1/4") == ((0, 3),)


# ---------------------------------------------------------------------------
# Original map: maximal archival segments with open/closed semantics
# ---------------------------------------------------------------------------

def test_original_range_table_matches_statement(original_table):
    summary = [
        (r.slope_notation(), r.status, r.contour_name, r.edge_id,
         r.lo_closed, r.hi_closed)
        for r in original_table.ranges
    ]
    assert summary == [
        ("[-1, -1/4)", "clear", None, None, True, False),
        ("[-1/4, 0)", "occluded", "B", 3, True, False),
        ("[0, 1/2]", "occluded", "A", 3, True, True),
        ("(1/2, 3/4]", "occluded", "B", 3, False, True),
        ("(3/4, 1]", "clear", None, None, False, True),
    ]


def test_clear_ranges_are_the_unoccluded_parts(original_table):
    clear = [(r.m_lo, r.m_hi, r.lo_closed, r.hi_closed)
             for r in original_table.clear_ranges()]
    assert clear == [
        (Fraction(-1), Fraction(-1, 4), True, False),
        (Fraction(3, 4), Fraction(1), False, True),
    ]
    occluded = [(r.contour_name, r.edge_label) for r in original_table.occluded_ranges()]
    assert occluded == [("B", "B.left#3"), ("A", "A.left#3"), ("B", "B.left#3")]


# ---------------------------------------------------------------------------
# Every open/closed boundary: exact real intersection + corner double evidence
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("slope,expected_keys,point,t", [
    ("-1",  (), None, None),
    ("-1/4", ((1, 0), (1, 3)), (4, -1), 4),
    ("-1/5", ((1, 3),), (4, -4, 5), 4),
    ("0",    ((0, 0), (0, 3)), (2, 0), 2),
    ("1/3",  ((0, 3),), (2, 2, 3), 2),
    ("1/2",  ((0, 2), (0, 3)), (2, 1), 2),
    ("3/5",  ((1, 3),), (4, 12, 5), 4),
    ("3/4",  ((1, 2), (1, 3)), (4, 3), 4),
    ("1",    (), None, None),
])
def test_boundary_ray_exact_evidence(original_table, slope, expected_keys, point, t):
    verdict = original_table.verdict_at(slope)
    assert tuple(sorted(c.key for c in verdict.first)) == expected_keys
    if point is None:
        assert verdict.first == [] and verdict.first_t is None
        return
    assert verdict.first_t == Fraction(t)
    expected_point = frac_point(point)
    assert all(c.point.pair() == expected_point for c in verdict.first)


def test_corner_shared_by_two_original_edges_both_cited(original_table):
    # m=1/2 passes exactly through A's top-left corner (2,1), endpoint of
    # A.top#2 and A.left#3: both original edges must be evidence.
    verdict = original_table.verdict_at(Fraction(1, 2))
    labels = sorted(c.edge.label() for c in verdict.first)
    assert labels == ["A.left#3", "A.top#2"]
    assert all(c.endpoint is not None for c in verdict.first)


def test_radial_along_original_edge_counts_first_contact(original_table):
    # m=0 is the x-axis: A.bottom#0 lies along the ray from (2,0) to (3,0).
    # First actual contact is the nearer endpoint (2,0), shared with A.left#3.
    verdict = original_table.verdict_at(0)
    by_key = {c.key: c for c in verdict.first}
    assert set(by_key) == {(0, 0), (0, 3)}
    radial = by_key[(0, 0)]
    assert radial.overlapping is True
    assert radial.endpoint == 0
    assert radial.point.pair() == (Fraction(2), Fraction(0))
    assert by_key[(0, 3)].point.pair() == (Fraction(2), Fraction(0))


def test_m_half_ray_also_enters_B_behind_A(original_table):
    # The m=1/2 ray first meets A's top-left corner, but the same ray then
    # really intersects B's left and right edges. The archive first-hit answer
    # stays A with its two edges; the full chain remains inspectable.
    verdict = original_table.verdict_at("1/2")
    chain = [(c.key, c.t, c.point.pair()) for c in verdict.contacts]
    assert ((0, 2), Fraction(2), (Fraction(2), Fraction(1))) in chain
    assert ((0, 3), Fraction(2), (Fraction(2), Fraction(1))) in chain
    assert ((1, 3), Fraction(4), (Fraction(4), Fraction(2))) in chain
    assert ((1, 1), Fraction(5), (Fraction(5), Fraction(5, 2))) in chain
    assert verdict.first_contour_ids == [0]


# ---------------------------------------------------------------------------
# Representative interior slopes verified by real geometry
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("slope,edge_key,point", [
    ("-9/40", (1, 3), (4, -9, 10)),
    ("-1/10", (1, 3), (4, -2, 5)),
    ("-1/8",  (1, 3), (4, -1, 2)),
    ("1/6",   (0, 3), (2, 1, 3)),
    ("1/4",   (0, 3), (2, 1, 2)),
    ("5/12",  (0, 3), (2, 5, 6)),
    ("11/20", (1, 3), (4, 11, 5)),
    ("5/8",   (1, 3), (4, 5, 2)),
    ("27/40", (1, 3), (4, 27, 10)),
])
def test_representative_interior_rays(original_table, slope, edge_key, point):
    first = original_table.verdict_at(slope).first[0]
    assert first.key == edge_key
    if len(point) == 2:
        expected = (Fraction(point[0]), Fraction(point[1]))
    else:
        expected = (Fraction(point[0]), Fraction(point[1], point[2]))
    assert first.point.pair() == expected


def test_band_midpoints_are_exact_representatives(original_table):
    for band in original_table.bands:
        assert band.midpoint == (band.m_lo + band.m_hi) / 2
        assert band.verdict.slope == band.midpoint
        # No corner event lies inside a cell, so a blocked cell has exactly
        # one first edge while a clear cell has none.
        assert len(band.verdict.first) in (0, 1)


# ---------------------------------------------------------------------------
# Dense exact rational grid: independent classification of the whole window
# ---------------------------------------------------------------------------

def test_dense_exact_grid_classification(original_table):
    for k in range(-400, 401):
        m = Fraction(k, 400)
        verdict = original_table.verdict_at(m)
        if 0 <= m <= Fraction(1, 2):
            assert verdict.blocked and verdict.first_contour_ids[0] == 0, m
        elif Fraction(-1, 4) <= m < 0 or Fraction(1, 2) < m <= Fraction(3, 4):
            assert verdict.blocked and verdict.first_contour_ids[0] == 1, m
        else:
            assert not verdict.blocked, m


def test_query_outside_window_rejected(original_table):
    with pytest.raises(ValueError):
        original_table.verdict_at(2)


# ---------------------------------------------------------------------------
# Event-driven structure: rows come from original turning directions
# ---------------------------------------------------------------------------

def test_events_are_vertex_turning_directions_plus_window(original_table):
    expected_slopes = [
        Fraction(-1), Fraction(-1, 4), Fraction(-1, 5), Fraction(0),
        Fraction(1, 3), Fraction(1, 2), Fraction(3, 5), Fraction(3, 4),
        Fraction(1),
    ]
    assert [row.slope for row in original_table.events] == expected_slopes
    assert len(original_table.bands) == len(expected_slopes) - 1
    # Every event row carries the original vertex directions that create it.
    by_slope = {row.slope: row for row in original_table.events}
    assert {d["contour_name"] for d in by_slope[Fraction(1, 2)].vertex_directions} == {"A"}
    assert by_slope[Fraction(1, 2)].vertex_directions[0]["vertex_id"] == 3
    assert by_slope[Fraction(0)].vertex_directions  # A has two vertices on m=0


def test_edge_change_queryable_even_across_contours(original_table):
    changes = original_table.edge_changes()
    assert [(c["slope"], c["left_edge"], c["right_edge"]) for c in changes] == [
        ("-1/4", None, "B.left#3"),
        ("0", "B.left#3", "A.left#3"),
        ("1/2", "A.left#3", "B.left#3"),
        ("3/4", "B.left#3", None),
    ]


def test_same_contour_edge_switch_at_corner_is_queryable():
    # Square C = [2,3] x [2,3], window [0,2]. Around m=1 the first-hit edge
    # switches from C.bottom#0 (rays 2/3 < m < 1) to C.left#3 (1 < m < 3/2);
    # at m=1 the ray hits corner (2,2) shared by both edges.
    square = [[Point(2, 2), Point(3, 2), Point(3, 3), Point(2, 3)]]
    table = OcclusionSignoff(square, slope_window=(0, 2), contour_names=["C"])
    summary = [(r.slope_notation(), r.status, r.edge_id, r.lo_closed, r.hi_closed)
               for r in table.ranges]
    assert summary == [
        ("[0, 2/3)", "clear", None, True, False),
        ("[2/3, 1]", "occluded", 0, True, True),
        ("[1, 3/2]", "occluded", 3, True, True),
        ("(3/2, 2]", "clear", None, False, True),
    ]
    verdict = table.verdict_at(Fraction(1))
    assert tuple(sorted(c.key for c in verdict.first)) == ((0, 0), (0, 3))
    assert verdict.first[0].point.pair() == (Fraction(2), Fraction(2))
    change = [c for c in table.edge_changes() if c["slope"] == "1"][0]
    assert change["left_contour"] == "C" and change["right_contour"] == "C"
    assert change["left_edge"] == "C.bottom#0"
    assert change["right_edge"] == "C.left#3"
    # The corner evidence is attached to both adjacent range boundaries.
    bottom_range = table.ranges[1]
    left_range = table.ranges[2]
    assert bottom_range.hi_boundary.slope == Fraction(1)
    assert left_range.lo_boundary.slope == Fraction(1)
    assert len(bottom_range.hi_boundary.verdict.first) == 2


# ---------------------------------------------------------------------------
# Approved alternative version: A removed, B alone fully certifiable
# ---------------------------------------------------------------------------

def test_alternate_version_without_a_inline():
    table = build_occlusion_table(
        [make_b()], slope_window=(-1, 1), contour_names=["B"])
    summary = [(r.slope_notation(), r.status, r.contour_name, r.edge_id,
                r.lo_closed, r.hi_closed) for r in table.ranges]
    assert summary == [
        ("[-1, -1/4)", "clear", None, None, True, False),
        ("[-1/4, 3/4]", "occluded", "B", 3, True, True),
        ("(3/4, 1]", "clear", None, None, False, True),
    ]
    for k in range(-100, 301):
        m = Fraction(k, 400)
        verdict = table.verdict_at(m)
        if Fraction(-1, 4) <= m <= Fraction(3, 4):
            assert verdict.blocked and verdict.first_contour_ids == [0], m
        else:
            assert not verdict.blocked, m
    assert first_keys(table, "-1/4") == ((0, 0), (0, 3))
    assert first_keys(table, "3/4") == ((0, 2), (0, 3))
    assert table.first_at(0)[0].point.pair() == (Fraction(4), Fraction(0))


def test_both_versions_loaded_from_local_json_and_old_table_kept():
    data = load_map_file(SAMPLE_MAP_JSON)
    assert data["origin"] == [0, 0]
    original = data["versions"]["original"]
    alternate = data["versions"]["approved_without_A"]

    def build(version):
        polygons = [[Point(x, y) for x, y in poly] for poly in version["polygons"]]
        return build_occlusion_table(
            polygons, origin=tuple(data["origin"]),
            slope_window=tuple(data["slope_window"]),
            contour_names=version["contour_names"], validate=True)

    old_table = build(original)
    new_table = build(alternate)

    # The old table is still re-checked against the original map.
    assert [r.slope_notation() for r in old_table.ranges] == [
        "[-1, -1/4)", "[-1/4, 0)", "[0, 1/2]", "(1/2, 3/4]", "(3/4, 1]"]
    assert first_keys(old_table, "1/2") == ((0, 2), (0, 3))
    # The approved A-removed version certifies all of B's [-1/4, 3/4].
    assert [r.slope_notation() for r in new_table.ranges] == [
        "[-1, -1/4)", "[-1/4, 3/4]", "(3/4, 1]"]
    # The two tables are independent records.
    assert len(old_table.contours) == 2 and len(new_table.contours) == 1


# ---------------------------------------------------------------------------
# Archival serialization
# ---------------------------------------------------------------------------

def test_archive_json_is_serializable_and_exact(original_table):
    archive = original_table.to_archive()
    text = json.dumps(archive, ensure_ascii=False)  # raises on non-JSON types
    assert archive["schema"] == "pyvisgraph.occlusion.signoff/v1"
    assert archive["origin"] == ["0", "0"]
    assert archive["slope_window"] == {"m_min": "-1", "m_max": "1"}
    # Exact rational strings survive for every boundary evidence.
    boundary_slopes = {row["slope"] for row in archive["boundary_checks"]}
    assert {"-1/4", "-1/5", "0", "1/3", "1/2", "3/5", "3/4", "1"} <= boundary_slopes
    m_half = next(row for row in archive["boundary_checks"] if row["slope"] == "1/2")
    edge_labels = sorted(e["edge_label"] for e in m_half["verdict"]["first"])
    assert edge_labels == ["A.left#3", "A.top#2"]
    parsed = json.loads(original_table.to_json())
    assert len(parsed["ranges"]) == 5
    rendered = original_table.render_text()
    assert "A.top#2" in rendered and "A.left#3" in rendered
    assert "完全无遮挡" in rendered


# ---------------------------------------------------------------------------
# Interoperability with the existing pyvisgraph Graph / VisGraph
# ---------------------------------------------------------------------------

def test_accepts_pyvisgraph_graph_and_roundtrips_rings():
    graph = Graph([make_a(), make_b()])
    table_from_graph = OcclusionSignoff(graph, slope_window=(-1, 1),
                                        contour_names=["A", "B"])
    assert [r.slope_notation() for r in table_from_graph.ranges] == [
        "[-1, -1/4)", "[-1/4, 0)", "[0, 1/2]", "(1/2, 3/4]", "(3/4, 1]"]
    rings = polygons_from_graph(graph)
    assert len(rings) == 2
    table_from_rings = build_occlusion_table(
        rings, slope_window=(-1, 1), contour_names=["A", "B"])
    assert [(r.m_lo, r.m_hi, r.edge_id) for r in table_from_rings.ranges] == \
           [(r.m_lo, r.m_hi, r.edge_id) for r in table_from_graph.ranges]


def test_existing_visibility_graph_and_shortest_path_still_work():
    world = vg.VisGraph()
    world.build([make_a(), make_b()], status=False)
    assert len(world.graph.get_points()) == 8
    path = world.shortest_path(Point(0, 0), Point(6, 4))
    assert len(path) >= 2
    # The sign-off module does not touch the visibility graph state.
    assert Point(0, 0) not in world.visgraph


def test_visgraph_method_builds_signoff_from_original_graph():
    world = vg.VisGraph()
    world.build([make_a(), make_b()], status=False)
    table = world.occlusion_signoff(
        slope_window=(-1, 1), contour_names=["A", "B"])
    assert [r.slope_notation() for r in table.ranges] == [
        "[-1, -1/4)", "[-1/4, 0)", "[0, 1/2]", "(1/2, 3/4]", "(3/4, 1]"]
    assert first_keys(table, "1/2") == ((0, 2), (0, 3))
    # Building the sign-off leaves the ordinary vis graph queryable.
    assert len(world.shortest_path(Point(0, 0), Point(6, 4))) >= 2


def test_visgraph_signoff_without_build_raises():
    with pytest.raises(RuntimeError):
        vg.VisGraph().occlusion_signoff()


def test_single_ray_helper_matches_table():
    verdict = ray_first_contact(
        [[(2, 0), (3, 0), (3, 1), (2, 1)],
         [(4, -1), (5, -1), (5, 3), (4, 3)]],
        "1/2", origin=(0, 0), contour_names=["A", "B"])
    assert tuple(sorted(c.key for c in verdict.first)) == ((0, 2), (0, 3))


# ---------------------------------------------------------------------------
# Input contract
# ---------------------------------------------------------------------------

def test_polygon_not_on_positive_x_side_raises():
    bad = [[Point(0, 1), Point(1, 0), Point(1, 1)]]
    with pytest.raises(ValueError, match="positive-x"):
        OcclusionSignoff(bad, slope_window=(0, 1))


def test_topology_validator_accepts_sample():
    problems = validate_supported_input([make_a(), make_b()])
    assert problems == []


def test_topology_validator_detects_crossing_boundaries():
    crossing = [
        [(2, 0), (4, 2), (4, 0)],
        [(2, 2), (4, 0), (4, 2)],
    ]
    problems = validate_supported_input(crossing)
    assert problems and any("intersect" in p for p in problems)


# ---------------------------------------------------------------------------
# Large map: event-driven sweep scales with turning directions, no slope grid
# ---------------------------------------------------------------------------

def test_large_map_event_sweep_invariants_and_speed():
    rectangles = []
    for i in range(120):
        gx, gy = i % 12, i // 12
        x0, y0 = 3 + 4 * gx, -5 + 4 * gy
        rectangles.append([(x0, y0), (x0 + 1, y0),
                           (x0 + 1, y0 + 1), (x0, y0 + 1)])
    started = time.perf_counter()
    table = build_occlusion_table(rectangles, origin=(0, 0), slope_window=(-3, 3))
    elapsed = time.perf_counter() - started
    assert elapsed < 10.0

    # Ranges form a contiguous partition of the approved window.
    assert table.ranges[0].m_lo == Fraction(-3)
    assert table.ranges[-1].m_hi == Fraction(3)
    for left, right in zip(table.ranges, table.ranges[1:]):
        assert left.m_hi == right.m_lo

    # Number of table events is bounded by window ends + vertex directions.
    assert len(table.events) <= 1 + 4 * len(rectangles) + 1

    # Every open cell's verdict agrees with the merged range regime.
    event_slopes = set(table._event_index)
    for band in table.bands:
        mid = band.midpoint
        verdict = table.verdict_at(mid)
        rng = table.range_at(mid)
        if rng.is_clear:
            assert not verdict.blocked
        else:
            assert verdict.first[0].key == (rng.contour_id, rng.edge_id)

    # Dense exact grid cross-check away from event slopes.
    checked = 0
    for k in range(-180, 181):
        m = Fraction(k, 60)  # step 1/60 over [-3, 3]
        if m in event_slopes:
            continue
        verdict = table.verdict_at(m)
        rng = table.range_at(m)
        if rng.is_clear:
            assert not verdict.blocked
        else:
            assert verdict.first[0].key == (rng.contour_id, rng.edge_id)
        checked += 1
    assert checked > 200
