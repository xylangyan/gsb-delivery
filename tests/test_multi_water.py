"""
Tests for the multi-water-level robust buoy-inspection planner.

Covers the two-stage policy that the task requires:

* the committed common first segment uses only edges legal on ALL three
  forecasts (the three-map intersection);
* post-notice continuations use each forecast's own edge set, so the
  low-water-only dam edge and the high-water-closed channel are never
  globally deleted;
* deadlines, ship speed and waiting/detour time are accounted;
* the optimizer minimizes worst-case usage and applies the documented
  tie-breaks (nearest first station with work-order order tie-break;
  deterministic prefix ranking);
* the infeasible path returns real reachability/time-window conflicts and
  the independent verifier confirms or rejects reports;
* the original single-map pyvisgraph shortest path still agrees.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pyvisgraph as vg  # noqa: E402
from pyvisgraph.multi_water import (  # noqa: E402
    CandidateEdge,
    LevelMap,
    Scenario,
    Station,
    Waypoint,
    choose_first_station,
    common_edge_keys,
    load_scenario,
    solve_robust_plan,
    verify_report,
    legacy_single_map_shortest,
)

DATA_DIR = REPO_ROOT / "data"


def load_main():
    return load_scenario(DATA_DIR / "buoy_inspection.json")


def load_conflict():
    return load_scenario(DATA_DIR / "buoy_conflict.json")


def make_synthetic(levels_edges, stations, speed=10.0, departure=0.0,
                   notice=None, port="PORT", points=None):
    """Build a Scenario from ``{level_id: [(a, b, kwargs), ...]}``."""
    points = points or {
        "PORT": (0.0, 0.0), "S1": (10.0, 0.0), "S2": (20.0, 0.0),
    }
    waypoints = {
        pid: Waypoint(id=pid, x=float(coords[0]), y=float(coords[1]))
        for pid, coords in points.items()
    }
    levels = []
    for level_id, edges in levels_edges.items():
        parsed = []
        for edge in edges:
            a, b = edge[0], edge[1]
            kwargs = edge[2] if len(edge) > 2 and isinstance(edge[2], dict) else {}
            parsed.append(CandidateEdge(a=a, b=b, **kwargs))
        levels.append(LevelMap(id=level_id, name=level_id, edges=parsed))
    return Scenario(
        title="synthetic", port=port, speed_kmh=speed, departure_time=departure,
        points=waypoints, levels=levels, stations=stations, notice_time=notice,
    )


def straight_stations(deadlines=(1000.0, 2000.0)):
    return [
        Station(order=1, id="S1", point="S1", name="首站", deadline=deadlines[0]),
        Station(order=2, id="S2", point="S2", name="二站", deadline=deadlines[1]),
    ]


# ---------------------------------------------------------------------------
# Shipped supplier instance A: feasible tight plan
# ---------------------------------------------------------------------------

class TestMainSupplierInstance:
    def setup_method(self):
        self.scenario = load_main()
        self.result = solve_robust_plan(self.scenario)

    def test_three_maps_and_shared_points(self):
        assert [level.id for level in self.scenario.levels] == ["low", "mid", "high"]
        point_ids = set(self.scenario.points)
        for level in self.scenario.levels:
            for edge in level.edges:
                assert edge.a in point_ids and edge.b in point_ids

    def test_common_keys_are_intersection_not_union(self):
        keys = set(common_edge_keys(self.scenario))
        assert ("C1", "PORT") in keys
        assert ("C2", "C3") in keys
        # low-only dam edges must NOT be in the common first-leg graph
        assert ("D1", "D2") not in keys
        assert ("D2", "S2") not in keys
        # high-closed narrow channel must NOT be common either
        assert ("CHa", "CHb") not in keys
        # low/mid-only port shortcut must not be common
        assert ("F1", "PORT") not in keys

    def test_feasible_and_common_prefix_is_southern_corridor(self):
        assert self.result.feasible
        chosen = self.result.chosen
        assert chosen is not None
        assert chosen.route.nodes == ["PORT", "C1", "C2", "C3", "S1"]
        report = self.result.to_report_dict()
        verification = verify_report(self.scenario, report)
        assert verification["passed"], [c for c in verification["checks"] if not c["passed"]]

    def test_tightest_first_leg_is_high_with_cause(self):
        tight = self.result.tightness
        assert tight is not None
        assert tight.tightest_level == "high"
        rows = {row["level"]: row for row in tight.rows}
        assert rows["high"]["standalone_distance_km"] == pytest.approx(25.408, abs=1e-3)
        assert rows["low"]["standalone_distance_km"] == pytest.approx(22.361, abs=1e-3)
        missing = {(item["edge"]) for item in tight.binding_missing_edges}
        assert "F1-PORT" in missing or "PORT-F1" in missing
        assert any(item["missing_in"] == "high" for item in tight.binding_missing_edges)

    def test_low_uses_dam_and_channel_after_notice(self):
        low = self.result.chosen.outcomes["low"]
        assert "D1" in low.suffix_nodes and "D2" in low.suffix_nodes
        assert "CHa" in low.suffix_nodes and "CHb" in low.suffix_nodes
        leg_s1_s2 = next(leg for leg in low.legs if leg.station_from == "S1")
        assert leg_s1_s2.nodes == ["S1", "D1", "D2", "S2"]

    def test_mid_uses_standard_corridor_and_channel(self):
        mid = self.result.chosen.outcomes["mid"]
        assert "D1" not in mid.suffix_nodes
        assert "T1" in mid.suffix_nodes and "T2" in mid.suffix_nodes
        assert "CHa" in mid.suffix_nodes and "CHb" in mid.suffix_nodes

    def test_high_avoids_closed_channel_and_detours(self):
        high = self.result.chosen.outcomes["high"]
        assert "CHa" not in high.suffix_nodes and "CHb" not in high.suffix_nodes
        assert "H1" in high.suffix_nodes and "H2" in high.suffix_nodes
        leg_s2_s3 = next(leg for leg in high.legs if leg.station_from == "S2")
        assert leg_s2_s3.nodes == ["S2", "H1", "H2", "S3"]

    def test_all_deadlines_met_with_real_slack(self):
        for level_id, outcome in self.result.chosen.outcomes.items():
            assert outcome.feasible, level_id
            for timing in outcome.station_timing:
                assert timing.dock_ok
                assert timing.slack_min >= -1e-6
        high = self.result.chosen.outcomes["high"]
        s3 = next(t for t in high.station_timing if t.station_id == "S3")
        assert s3.slack_min == pytest.approx(12.814, abs=0.05)

    def test_wait_for_notice_is_counted(self):
        low = self.result.chosen.outcomes["low"]
        first = low.station_timing[0]
        # arrival 07:48:54, notice 07:55 -> ~6.1 min wait at S1
        assert first.wait_min == pytest.approx(6.107, abs=0.05)
        assert low.wait_at_first_min == pytest.approx(6.107, abs=0.05)
        # usage = travel + wait + service; worst case is high and unique
        assert self.result.chosen.worst_levels == ["high"]
        assert self.result.chosen.worst_usage_min == pytest.approx(353.963, abs=0.05)

    def test_report_json_round_trips_and_verifies_from_disk(self, tmp_path):
        report = self.result.to_report_dict()
        path = tmp_path / "plan.json"
        path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert verify_report(self.scenario, loaded)["passed"]

    def test_tampered_report_fails_verification(self):
        report = self.result.to_report_dict()
        # Tamper with the high forecast feasibility flag and usage.
        report["forecast_plans"]["high"]["feasible"] = False
        report["forecast_plans"]["high"]["usage_min"] = 1.0
        verification = verify_report(self.scenario, report)
        assert not verification["passed"]
        failed = {check["check"] for check in verification["checks"] if not check["passed"]}
        assert any("usage_arithmetic:high" in name for name in failed)


# ---------------------------------------------------------------------------
# Shipped supplier instance B: infeasible conflict diagnosis
# ---------------------------------------------------------------------------

class TestConflictSupplierInstance:
    def setup_method(self):
        self.scenario = load_conflict()
        self.result = solve_robust_plan(self.scenario)

    def test_infeasible_and_conflict_kinds(self):
        assert self.result.feasible is False
        kinds = [conflict["kind"] for conflict in self.result.conflicts]
        assert "first_segment_deadline" in kinds
        assert "unreachable_station" in kinds
        assert "time_window" in kinds

    def test_high_cannot_reach_mandatory_s2_with_blocking_edge(self):
        unreachable = [c for c in self.result.conflicts
                        if c["kind"] == "unreachable_station"][0]
        assert unreachable["level"] == "high"
        assert unreachable["station_to"] == "S2"
        edges = {item["edge"] for item in unreachable["blocking_edges_missing_in_this_chart"]}
        assert "CH1-CH2" in edges

    def test_first_segment_and_time_window_numbers_are_real(self):
        first_conflict = next(c for c in self.result.conflicts
                              if c["kind"] == "first_segment_deadline")
        assert first_conflict["lateness_min"] == pytest.approx(4.91, abs=0.05)
        window = [c for c in self.result.conflicts if c["kind"] == "time_window"]
        assert {c["level"] for c in window} == {"low", "mid"}
        assert all(c["lateness_min"] == pytest.approx(10.0, abs=0.05) for c in window)

    def test_conflict_report_verifies(self):
        report = self.result.to_report_dict()
        verification = verify_report(self.scenario, report)
        assert verification["passed"], [c for c in verification["checks"] if not c["passed"]]
        check_names = {check["check"] for check in verification["checks"]}
        assert "solver_confirms_infeasible" in check_names
        assert "unreachable_conflict_real:high:S1 -> S2" in check_names


# ---------------------------------------------------------------------------
# Generic optimizer / tie-break semantics on synthetic graphs
# ---------------------------------------------------------------------------

class TestOptimizationSemantics:
    def test_nearest_first_station_with_order_tie_break(self):
        points = {
            "PORT": (0.0, 0.0),
            "SB": (0.0, 5.0),
            "SA": (5.0, 0.0),
        }
        stations = [
            Station(order=1, id="S_B", point="SB", name="等距站B", deadline=1000),
            Station(order=2, id="S_A", point="SA", name="等距站A", deadline=1000),
        ]
        scenario = make_synthetic(
            {"all": [("PORT", "SB"), ("PORT", "SA")]},
            stations, points=points,
        )
        chosen, candidates = choose_first_station(scenario)
        distances = {c.station.id: c.distance_km for c in candidates}
        assert distances["S_B"] == pytest.approx(5.0)
        assert distances["S_A"] == pytest.approx(5.0)
        # equal distance -> fixed work-order order wins (order 1)
        assert chosen.id == "S_B"

    def test_nearest_distance_beats_order(self):
        points = {"PORT": (0.0, 0.0), "NEAR": (3.0, 0.0), "FAR": (10.0, 0.0)}
        stations = [
            Station(order=1, id="FAR_ST", point="FAR", name="工单首站但远", deadline=1000),
            Station(order=2, id="NEAR_ST", point="NEAR", name="更近但序2", deadline=1000),
        ]
        scenario = make_synthetic(
            {"all": [("PORT", "NEAR"), ("PORT", "FAR")]},
            stations, points=points,
        )
        chosen, _ = choose_first_station(scenario)
        # The helper implements "first pick the shortest-distance first
        # station"; the work-order fixed order is the tie-break only.
        assert chosen.id == "NEAR_ST"

    def test_equal_worst_usage_prefers_shorter_common_prefix(self):
        # notice so late that waiting absorbs prefix travel for both paths
        points = {"PORT": (0.0, 0.0), "PA": (5.0, 0.0),
                  "L1": (0.0, 5.0), "L2": (10.0, 5.0), "S1": (10.0, 0.0)}
        edges = [
            ("PORT", "PA"), ("PA", "S1"),                 # length 10
            ("PORT", "L1"), ("L1", "L2"), ("L2", "S1"),  # length 20
        ]
        scenario = make_synthetic(
            {level: edges for level in ("low", "mid", "high")},
            [Station(order=1, id="S1", point="S1", name="首站", deadline=5000)],
            speed=10.0, departure=0.0, notice=1000.0, points=points,
        )
        result = solve_robust_plan(scenario)
        assert result.feasible
        assert result.common_prefixes_count == 2
        assert result.chosen.route.nodes == ["PORT", "PA", "S1"]

    def test_lexicographic_tie_break_for_equal_length_prefixes(self):
        points = {"PORT": (0.0, 0.0), "A": (1.0, 0.0), "B": (2.0, 0.0),
                  "S1": (3.0, 0.0)}
        edges = [
            ("PORT", "A", {"length_km": 5.0}), ("A", "S1", {"length_km": 5.0}),
            ("PORT", "B", {"length_km": 5.0}), ("B", "S1", {"length_km": 5.0}),
        ]
        scenario = make_synthetic(
            {level: edges for level in ("low", "mid", "high")},
            [Station(order=1, id="S1", point="S1", name="首站", deadline=5000)],
            speed=10.0, departure=0.0, points=points,
        )
        result = solve_robust_plan(scenario)
        assert result.feasible
        assert result.chosen.route.nodes == ["PORT", "A", "S1"]

    def test_deadline_miss_is_infeasible_with_conflict(self):
        edges = [("PORT", "S1")]
        scenario = make_synthetic(
            {level: edges for level in ("low", "mid", "high")},
            [Station(order=1, id="S1", point="S1", name="首站", deadline=1.0)],
            speed=10.0, departure=0.0,
        )
        result = solve_robust_plan(scenario)
        assert not result.feasible
        kinds = [c["kind"] for c in result.conflicts]
        assert "first_segment_deadline" in kinds
        conflict = next(c for c in result.conflicts if c["kind"] == "first_segment_deadline")
        # PORT->S1 is 10 km at 10 km/h = 60 min; deadline 1 -> 59 min late
        assert conflict["lateness_min"] == pytest.approx(59.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Legacy pyvisgraph single-map path keeps working and agrees
# ---------------------------------------------------------------------------

class TestLegacySingleMapCompatibility:
    def test_legacy_api_importable(self):
        assert hasattr(vg, "VisGraph")
        assert hasattr(vg, "Point") and hasattr(vg, "Graph") and hasattr(vg, "Edge")

    def test_legacy_bridge_matches_planner_on_main_legs(self):
        scenario = load_main()
        result = solve_robust_plan(scenario)
        for level_id, outcome in result.chosen.outcomes.items():
            for leg in outcome.legs:
                legacy = legacy_single_map_shortest(
                    scenario, level_id, leg.point_from, leg.point_to
                )
                assert legacy["points"] == leg.nodes
                assert legacy["distance_km"] == pytest.approx(
                    leg.distance_km, abs=5e-4
                )

    def test_original_shortest_path_on_raw_graph(self):
        graph = vg.Graph([])
        origin = vg.Point(0.0, 0.0)
        destination = vg.Point(3.0, 4.0)
        graph.add_edge(vg.Edge(origin, vg.Point(3.0, 0.0)))
        graph.add_edge(vg.Edge(vg.Point(3.0, 0.0), destination))
        graph.add_edge(vg.Edge(origin, destination))
        from pyvisgraph.shortest_path import shortest_path
        path = shortest_path(graph, origin, destination)
        # direct edge length 5 vs two-edge route 3+5=8 -> direct wins
        assert len(path) == 2
        assert path[0] == origin and path[1] == destination
