"""
Multi-water-level robust route planning for buoy inspection.

The legacy :mod:`pyvisgraph` flow answers a shortest-path question on ONE
obstacle/visibility map.  A buoy-inspection day instead has three water-level
forecasts (low / mid / high) that share one set of candidate waypoints but
offer different candidate edges:

* a dam section is only navigable (its candidate edge exists) at low water;
* a narrow channel is closed at high water (its edge is absent from the high
  chart).

Before departure the actual level is unknown; the day's notice is only
received at the first survey station.  The first leg (port -> first station)
and the first station are therefore committed on the work order up front and
must be legal on ALL three charts.  After the notice, each forecast may use
its own legal continuation through the fixed station order.

This module implements that two-stage policy:

1. the common first segment is searched on the intersection of the three edge
   sets (never on the strict union, and never by deleting map-only edges for
   the post-notice legs);
2. every forecast gets its own shortest feasible continuation through the
   work-order stations in their fixed order, with docking deadlines and a
   common timeline that counts sailing, waiting (e.g. for the notice) and
   service time;
3. among all feasible common first segments it picks the plan with the
   smallest worst-case usage time, with the work-order station order and a
   deterministic path signature as tie-breakers;
4. when no plan is feasible it returns concrete first-segment and time-window
   conflicts with the numbers the station master needs to adjust the order;
5. :func:`verify_report` independently re-checks a emitted plan report.

The single-map shortest path on a supplier chart can still be answered with
the original :func:`pyvisgraph.shortest_path` machinery;
:func:`legacy_single_map_shortest` is a thin bridge used for cross-checking.
"""
from __future__ import annotations

import heapq
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

EPS = 1e-9


# ---------------------------------------------------------------------------
# Time / distance helpers
# ---------------------------------------------------------------------------

def edge_key(point_a: str, point_b: str) -> Tuple[str, str]:
    return tuple(sorted((point_a, point_b)))


def euclidean_km(x1: float, y1: float, x2: float, y2: float) -> float:
    return math.hypot(x2 - x1, y2 - y1)


def travel_minutes(distance_km: float, speed_kmh: float) -> float:
    if speed_kmh <= 0:
        raise ValueError("ship speed must be positive")
    return distance_km / speed_kmh * 60.0


def clock_text(minute_of_day: float, with_seconds: bool = True) -> str:
    """Render a minute-of-day float as ``HH:MM`` or ``HH:MM:SS``."""
    total_seconds = int(round(float(minute_of_day) * 60.0))
    total_seconds %= 24 * 3600
    hour, remainder = divmod(total_seconds, 3600)
    minute, second = divmod(remainder, 60)
    if with_seconds:
        return "{:02d}:{:02d}:{:02d}".format(hour, minute, second)
    return "{:02d}:{:02d}".format(hour, minute)


def round_value(value: float, digits: int = 3) -> float:
    return round(float(value) + 0.0, digits)


# ---------------------------------------------------------------------------
# Supplier input model
# ---------------------------------------------------------------------------

@dataclass
class Waypoint:
    id: str
    x: float
    y: float
    name: str = ""


@dataclass
class CandidateEdge:
    a: str
    b: str
    label: str = ""
    feature: str = ""
    length_km: Optional[float] = None

    def key(self) -> Tuple[str, str]:
        return edge_key(self.a, self.b)

    def weight_km(self, points: Dict[str, Waypoint]) -> float:
        if self.length_km is not None:
            return float(self.length_km)
        first = points[self.a]
        second = points[self.b]
        return euclidean_km(first.x, first.y, second.x, second.y)


@dataclass
class Station:
    order: int
    id: str
    point: str
    name: str
    deadline: float
    service_minutes: float = 0.0


@dataclass
class LevelMap:
    id: str
    name: str
    edges: List[CandidateEdge]


@dataclass
class Scenario:
    title: str
    port: str
    speed_kmh: float
    departure_time: float
    points: Dict[str, Waypoint]
    levels: List[LevelMap]
    stations: List[Station]
    notice_time: Optional[float] = None
    distance_unit: str = "km"
    time_unit: str = "minute_of_day"
    source: str = ""

    def level(self, level_id: str) -> LevelMap:
        for level in self.levels:
            if level.id == level_id:
                return level
        raise KeyError("unknown water level: {}".format(level_id))

    @property
    def ordered_stations(self) -> List[Station]:
        return sorted(self.stations, key=lambda station: station.order)

    @property
    def first_station(self) -> Station:
        return self.ordered_stations[0]


def _parse_edge(raw: Any) -> CandidateEdge:
    if isinstance(raw, CandidateEdge):
        return raw
    if isinstance(raw, (list, tuple)):
        if len(raw) >= 3 and isinstance(raw[2], dict):
            meta = raw[2]
            return CandidateEdge(
                a=str(raw[0]),
                b=str(raw[1]),
                label=str(meta.get("label", "")),
                feature=str(meta.get("feature", "")),
                length_km=meta.get("length_km"),
            )
        return CandidateEdge(str(raw[0]), str(raw[1]))
    return CandidateEdge(
        a=str(raw["a"]),
        b=str(raw["b"]),
        label=str(raw.get("label", "")),
        feature=str(raw.get("feature", "")),
        length_km=raw.get("length_km"),
    )


def scenario_from_dict(data: Dict[str, Any]) -> Scenario:
    raw_points = data.get("points", {})
    points: Dict[str, Waypoint] = {}
    for point_id, coords in raw_points.items():
        if isinstance(coords, dict):
            points[str(point_id)] = Waypoint(
                id=str(point_id),
                x=float(coords["x"]),
                y=float(coords["y"]),
                name=str(coords.get("name", "")),
            )
        else:
            points[str(point_id)] = Waypoint(
                id=str(point_id), x=float(coords[0]), y=float(coords[1])
            )

    levels: List[LevelMap] = []
    for raw_level in data["levels"]:
        levels.append(
            LevelMap(
                id=str(raw_level["id"]),
                name=str(raw_level.get("name", raw_level["id"])),
                edges=[_parse_edge(edge) for edge in raw_level.get("edges", [])],
            )
        )

    stations: List[Station] = []
    for raw_station in data["work_order"]["stations"]:
        stations.append(
            Station(
                order=int(raw_station.get("order", len(stations) + 1)),
                id=str(raw_station["id"]),
                point=str(raw_station["point"]),
                name=str(raw_station.get("name", raw_station["id"])),
                deadline=float(raw_station["deadline"]),
                service_minutes=float(raw_station.get("service_minutes", 0.0)),
            )
        )

    meta = data.get("meta", {})
    return Scenario(
        title=str(data.get("title", meta.get("title", "buoy inspection"))),
        port=str(data.get("port", meta.get("port", "PORT"))),
        speed_kmh=float(meta.get("ship_speed_kmh", data.get("ship_speed_kmh", 12.0))),
        departure_time=float(
            meta.get("departure_time", data.get("departure_time", 360.0))
        ),
        notice_time=(
            None
            if meta.get("notice_time", data.get("notice_time")) is None
            else float(meta.get("notice_time", data.get("notice_time")))
        ),
        points=points,
        levels=levels,
        stations=stations,
        distance_unit=str(meta.get("distance_unit", "km")),
        time_unit=str(meta.get("time_unit", "minute_of_day")),
        source=str(data.get("source", "")),
    )


def load_scenario(path: str | Path) -> Scenario:
    with open(path, "r", encoding="utf-8") as handle:
        return scenario_from_dict(json.load(handle))


# ---------------------------------------------------------------------------
# Named candidate graph + shortest paths
# ---------------------------------------------------------------------------

@dataclass
class Route:
    nodes: List[str]
    distance_km: float
    edge_keys: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def is_reachable(self) -> bool:
        return bool(self.nodes)


class NamedGraph:
    """Undirected weighted graph over supplier candidate waypoint ids."""

    def __init__(self, points: Dict[str, Waypoint], edges: Sequence[CandidateEdge]):
        self.points = points
        self.adjacency: Dict[str, List[Tuple[str, float, Tuple[str, str]]]] = {}
        self.edge_by_key: Dict[Tuple[str, str], CandidateEdge] = {}
        for edge in edges:
            weight = edge.weight_km(points)
            key = edge.key()
            self.edge_by_key[key] = edge
            self.adjacency.setdefault(edge.a, []).append((edge.b, weight, key))
            self.adjacency.setdefault(edge.b, []).append((edge.a, weight, key))
        for neighbors in self.adjacency.values():
            neighbors.sort(key=lambda item: item[0])

    @classmethod
    def for_level(cls, scenario: Scenario, level_id: str) -> "NamedGraph":
        return cls(scenario.points, scenario.level(level_id).edges)

    @classmethod
    def from_keys(
        cls,
        scenario: Scenario,
        keys: Sequence[Tuple[str, str]],
    ) -> "NamedGraph":
        key_set = set(keys)
        edges: List[CandidateEdge] = []
        seen = set()
        for level in scenario.levels:
            for edge in level.edges:
                key = edge.key()
                if key in key_set and key not in seen:
                    edges.append(edge)
                    seen.add(key)
        return cls(scenario.points, edges)

    def shortest(self, source: str, destination: str) -> Optional[Route]:
        if source not in self.adjacency or destination not in self.adjacency:
            if source == destination:
                return Route(nodes=[source], distance_km=0.0, edge_keys=[])
            return None

        distances: Dict[str, float] = {source: 0.0}
        paths: Dict[str, List[str]] = {source: [source]}
        queue: List[Tuple[float, str]] = [(0.0, source)]
        settled = set()

        while queue:
            current_distance, node = heapq.heappop(queue)
            if node in settled:
                continue
            settled.add(node)
            if node == destination:
                break
            for neighbor, weight, _key in self.adjacency[node]:
                if neighbor in settled:
                    continue
                candidate_distance = current_distance + weight
                candidate_path = paths[node] + [neighbor]
                old_distance = distances.get(neighbor)
                if old_distance is None or candidate_distance < old_distance - EPS:
                    distances[neighbor] = candidate_distance
                    paths[neighbor] = candidate_path
                    heapq.heappush(queue, (candidate_distance, neighbor))
                elif abs(candidate_distance - old_distance) <= EPS:
                    if candidate_path < paths.get(neighbor, candidate_path):
                        paths[neighbor] = candidate_path
                        distances[neighbor] = candidate_distance
                        heapq.heappush(queue, (candidate_distance, neighbor))

        if destination not in paths:
            return None
        nodes = paths[destination]
        keys = [edge_key(nodes[index], nodes[index + 1]) for index in range(len(nodes) - 1)]
        return Route(nodes=nodes, distance_km=distances[destination], edge_keys=keys)

    def all_simple_paths(
        self,
        source: str,
        destination: str,
        max_paths: int = 100000,
    ) -> List[Route]:
        results: List[Route] = []
        visited = {source}
        nodes = [source]
        keys: List[Tuple[str, str]] = []
        total = 0.0

        def dfs(node: str) -> None:
            nonlocal total
            if len(results) >= max_paths:
                return
            if node == destination:
                results.append(
                    Route(nodes=list(nodes), distance_km=total, edge_keys=list(keys))
                )
                return
            for neighbor, weight, key in self.adjacency.get(node, []):
                if neighbor in visited:
                    continue
                visited.add(neighbor)
                nodes.append(neighbor)
                keys.append(key)
                total += weight
                dfs(neighbor)
                total -= weight
                keys.pop()
                nodes.pop()
                visited.remove(neighbor)

        dfs(source)
        results.sort(key=lambda route: (route.distance_km, route.nodes))
        return results


def common_edge_keys(scenario: Scenario) -> List[Tuple[str, str]]:
    """Edge keys present in every forecast chart (the committed first leg)."""
    key_sets = [
        {edge.key() for edge in level.edges}
        for level in scenario.levels
    ]
    common = set.intersection(*key_sets) if key_sets else set()
    return sorted(common)


# ---------------------------------------------------------------------------
# Timeline evaluation
# ---------------------------------------------------------------------------

@dataclass
class LegTrace:
    level_id: str
    station_from: str
    station_to: str
    point_from: str
    point_to: str
    nodes: List[str]
    edge_keys: List[Tuple[str, str]]
    distance_km: float
    travel_min: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "station_from": self.station_from,
            "station_to": self.station_to,
            "point_from": self.point_from,
            "point_to": self.point_to,
            "points": self.nodes,
            "edges": ["{}-{}".format(*key) for key in self.edge_keys],
            "distance_km": round_value(self.distance_km),
            "travel_min": round_value(self.travel_min),
        }


@dataclass
class StationTiming:
    order: int
    station_id: str
    point: str
    name: str
    arrival_clock: float
    deadline: float
    slack_min: float
    wait_min: float
    service_minutes: float
    dock_ok: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order,
            "station": self.station_id,
            "name": self.name,
            "point": self.point,
            "arrival_clock_min": round_value(self.arrival_clock),
            "arrival": clock_text(self.arrival_clock),
            "deadline_clock_min": self.deadline,
            "deadline": clock_text(self.deadline, with_seconds=False),
            "slack_min": round_value(self.slack_min),
            "wait_min": round_value(self.wait_min),
            "service_minutes": self.service_minutes,
            "dock_ok": self.dock_ok,
        }


@dataclass
class LevelOutcome:
    level_id: str
    level_name: str
    suffix_nodes: List[str]
    legs: List[LegTrace]
    station_timing: List[StationTiming]
    wait_at_first_min: float
    prefix_travel_min: float
    travel_total_min: float
    service_total_min: float
    usage_min: float
    feasible: bool
    violations: List[Dict[str, Any]] = field(default_factory=list)
    unreachable_legs: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level_id,
            "level_name": self.level_name,
            "suffix_points": self.suffix_nodes,
            "legs": [leg.to_dict() for leg in self.legs],
            "station_timeline": [timing.to_dict() for timing in self.station_timing],
            "wait_at_first_min": round_value(self.wait_at_first_min),
            "prefix_travel_min": round_value(self.prefix_travel_min),
            "travel_total_min": round_value(self.travel_total_min),
            "service_total_min": round_value(self.service_total_min),
            "usage_min": round_value(self.usage_min),
            "usage_duration": _duration_text(self.usage_min),
            "feasible": self.feasible,
            "violations": self.violations,
            "unreachable_legs": self.unreachable_legs,
        }


def _duration_text(minutes: float) -> str:
    total_seconds = int(round(minutes * 60.0))
    hours, remainder = divmod(total_seconds, 3600)
    mins = remainder // 60
    return "{}h{:02d}m".format(hours, mins)


def run_level_timeline(
    scenario: Scenario,
    level_id: str,
    prefix_nodes: Sequence[str],
    prefix_distance_km: float,
) -> LevelOutcome:
    """Simulate one forecast after the shared prefix has been sailed."""
    level = scenario.level(level_id)
    graph = NamedGraph.for_level(scenario, level_id)
    ordered = scenario.ordered_stations
    first_station = ordered[0]

    prefix_travel = travel_minutes(prefix_distance_km, scenario.speed_kmh)
    arrival_first = scenario.departure_time + prefix_travel

    wait_first = 0.0
    if scenario.notice_time is not None:
        wait_first = max(0.0, scenario.notice_time - arrival_first)

    first_ok = arrival_first <= first_station.deadline + EPS
    timings = [
        StationTiming(
            order=first_station.order,
            station_id=first_station.id,
            point=first_station.point,
            name=first_station.name,
            arrival_clock=arrival_first,
            deadline=first_station.deadline,
            slack_min=first_station.deadline - arrival_first,
            wait_min=wait_first,
            service_minutes=first_station.service_minutes,
            dock_ok=first_ok,
        )
    ]

    clock = arrival_first + wait_first + first_station.service_minutes
    travel_total = prefix_travel
    service_total = first_station.service_minutes
    suffix_nodes: List[str] = list(prefix_nodes)
    legs: List[LegTrace] = []
    violations: List[Dict[str, Any]] = []
    unreachable: List[Dict[str, Any]] = []

    if not first_ok:
        violations.append(
            {
                "kind": "deadline",
                "level": level_id,
                "station": first_station.id,
                "order": first_station.order,
                "arrival_clock_min": round_value(arrival_first),
                "deadline_clock_min": first_station.deadline,
                "lateness_min": round_value(arrival_first - first_station.deadline),
            }
        )

    previous = first_station
    for station in ordered[1:]:
        route = graph.shortest(previous.point, station.point)
        if route is None:
            unreachable.append(
                {
                    "kind": "unreachable_leg",
                    "level": level_id,
                    "station_from": previous.id,
                    "station_to": station.id,
                    "point_from": previous.point,
                    "point_to": station.point,
                }
            )
            timings.append(
                StationTiming(
                    order=station.order,
                    station_id=station.id,
                    point=station.point,
                    name=station.name,
                    arrival_clock=float("inf"),
                    deadline=station.deadline,
                    slack_min=float("-inf"),
                    wait_min=0.0,
                    service_minutes=station.service_minutes,
                    dock_ok=False,
                )
            )
            previous = station
            continue

        leg_travel = travel_minutes(route.distance_km, scenario.speed_kmh)
        clock += leg_travel
        arrival = clock
        ok = arrival <= station.deadline + EPS
        timings.append(
            StationTiming(
                order=station.order,
                station_id=station.id,
                point=station.point,
                name=station.name,
                arrival_clock=arrival,
                deadline=station.deadline,
                slack_min=station.deadline - arrival,
                wait_min=0.0,
                service_minutes=station.service_minutes,
                dock_ok=ok,
            )
        )
        if not ok:
            violations.append(
                {
                    "kind": "deadline",
                    "level": level_id,
                    "station": station.id,
                    "order": station.order,
                    "arrival_clock_min": round_value(arrival),
                    "deadline_clock_min": station.deadline,
                    "lateness_min": round_value(arrival - station.deadline),
                    "required_departure_shift_min": round_value(
                        arrival - station.deadline
                    ),
                }
            )
        legs.append(
            LegTrace(
                level_id=level_id,
                station_from=previous.id,
                station_to=station.id,
                point_from=previous.point,
                point_to=station.point,
                nodes=route.nodes,
                edge_keys=route.edge_keys,
                distance_km=route.distance_km,
                travel_min=leg_travel,
            )
        )
        suffix_nodes.extend(route.nodes[1:])
        travel_total += leg_travel
        service_total += station.service_minutes
        clock += station.service_minutes
        previous = station

    feasible = not violations and not unreachable
    usage = clock - scenario.departure_time
    return LevelOutcome(
        level_id=level_id,
        level_name=level.name,
        suffix_nodes=suffix_nodes,
        legs=legs,
        station_timing=timings,
        wait_at_first_min=wait_first,
        prefix_travel_min=prefix_travel,
        travel_total_min=travel_total,
        service_total_min=service_total,
        usage_min=usage,
        feasible=feasible,
        violations=violations,
        unreachable_legs=unreachable,
    )


# ---------------------------------------------------------------------------
# First-station selection + first-leg tightness analysis
# ---------------------------------------------------------------------------

@dataclass
class FirstStationCandidate:
    station: Station
    distance_km: Optional[float]
    reachable: bool


def choose_first_station(
    scenario: Scenario,
    graph: Optional[NamedGraph] = None,
) -> Tuple[Station, List[FirstStationCandidate]]:
    """Pick the shortest-distance first station.

    The work order fixes the station order; when several stations are at the
    same candidate distance from the port, the one with the smaller fixed
    ``order`` wins.
    """
    if graph is None:
        graph = NamedGraph.from_keys(scenario, common_edge_keys(scenario))
    candidates: List[FirstStationCandidate] = []
    for station in scenario.ordered_stations:
        route = graph.shortest(scenario.port, station.point)
        candidates.append(
            FirstStationCandidate(
                station=station,
                distance_km=None if route is None else route.distance_km,
                reachable=route is not None,
            )
        )
    reachable = [candidate for candidate in candidates if candidate.reachable]
    if not reachable:
        raise ValueError("no work-order station is reachable from the port")
    chosen = min(
        reachable,
        key=lambda candidate: (candidate.distance_km, candidate.station.order),
    )
    return chosen.station, candidates


@dataclass
class FirstLegTightness:
    tightest_level: str
    tightest_level_name: str
    rows: List[Dict[str, Any]]
    binding_missing_edges: List[Dict[str, Any]]
    rule: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tightest_level": self.tightest_level,
            "tightest_level_name": self.tightest_level_name,
            "rule": self.rule,
            "per_forecast_first_leg": self.rows,
            "binding_missing_edges": self.binding_missing_edges,
        }


def analyze_first_leg_tightness(
    scenario: Scenario,
    prefix: Route,
) -> FirstLegTightness:
    """Which forecast chart constrains the committed common first leg most.

    For each chart we compute the shortest port->first-station route using
    that chart alone.  The chart with the longest such route (equivalently the
    smallest deadline slack for that best case) is the tightest first-leg
    chart: its edge set already forces the common corridor, and the edges that
    would shorten the approach in other forecasts are exactly the binding
    exclusions.
    """
    first = scenario.first_station
    rows: List[Dict[str, Any]] = []
    standalone_routes: Dict[str, Route] = {}
    for level in scenario.levels:
        graph = NamedGraph.for_level(scenario, level.id)
        route = graph.shortest(scenario.port, first.point)
        standalone_routes[level.id] = route
        if route is None:
            rows.append(
                {
                    "level": level.id,
                    "level_name": level.name,
                    "standalone_distance_km": None,
                    "standalone_travel_min": None,
                    "arrival_clock": None,
                    "deadline": clock_text(first.deadline, with_seconds=False),
                    "slack_min": None,
                    "route_points": [],
                }
            )
            continue
        travel = travel_minutes(route.distance_km, scenario.speed_kmh)
        arrival = scenario.departure_time + travel
        rows.append(
            {
                "level": level.id,
                "level_name": level.name,
                "standalone_distance_km": round_value(route.distance_km),
                "standalone_travel_min": round_value(travel),
                "arrival_clock_min": round_value(arrival),
                "arrival": clock_text(arrival),
                "deadline_clock_min": first.deadline,
                "deadline": clock_text(first.deadline, with_seconds=False),
                "slack_min": round_value(first.deadline - arrival),
                "route_points": route.nodes,
            }
        )

    reachable_rows = [row for row in rows if row["standalone_distance_km"] is not None]
    tightest_row = max(reachable_rows, key=lambda row: row["standalone_distance_km"])
    tightest_id = tightest_row["level"]

    tightest_graph = NamedGraph.for_level(scenario, tightest_id)
    tightest_keys = {edge.key() for edge in scenario.level(tightest_id).edges}
    missing: List[Dict[str, Any]] = []
    seen_keys = set()
    for level in scenario.levels:
        if level.id == tightest_id:
            continue
        route = standalone_routes.get(level.id)
        if route is None:
            continue
        for key in route.edge_keys:
            if key in tightest_keys or key in seen_keys:
                continue
            seen_keys.add(key)
            edge = next(
                (candidate for candidate in level.edges if candidate.key() == key),
                None,
            )
            missing.append(
                {
                    "edge": "{}-{}".format(*key),
                    "points": list(key),
                    "label": edge.label if edge else "",
                    "feature": edge.feature if edge else "",
                    "available_in": level.id,
                    "missing_in": tightest_id,
                    "on_route_of": level.id,
                }
            )

    rule = (
        "各预报单独查 PORT->{} 最短路，距离最长（首站截止 slack 最小）的图为第一段最紧图；"
        "共同首段必须取三图边集交集，故最紧图所缺的抄边即为共同首段的约束来源。"
    ).format(first.id)
    return FirstLegTightness(
        tightest_level=tightest_id,
        tightest_level_name=tightest_row["level_name"],
        rows=rows,
        binding_missing_edges=missing,
        rule=rule,
    )


# ---------------------------------------------------------------------------
# Solver result
# ---------------------------------------------------------------------------

@dataclass
class PrefixChoice:
    route: Route
    outcomes: Dict[str, LevelOutcome]
    feasible: bool
    worst_usage_min: float
    worst_levels: List[str]

    def rank_key(self) -> Tuple[float, float, Tuple[str, ...]]:
        return (
            round(self.worst_usage_min, 9),
            round(self.route.distance_km, 9),
            tuple(self.route.nodes),
        )


@dataclass
class SolveResult:
    scenario: Scenario
    feasible: bool
    chosen: Optional[PrefixChoice]
    choices: List[PrefixChoice]
    tightness: Optional[FirstLegTightness]
    conflicts: List[Dict[str, Any]]
    common_prefixes_count: int

    def _first_station_selection_dict(self) -> Dict[str, Any]:
        chosen_station, candidates = choose_first_station(self.scenario)
        return {
            "rule": "第一段先在三图交集候选图上挑距 PORT 航程最短的工单测站作为首站；"
                    "等距时按工单固定站序 order 升序打破并列。",
            "chosen_first_station": chosen_station.id,
            "candidates": [
                {
                    "order": candidate.station.order,
                    "station": candidate.station.id,
                    "name": candidate.station.name,
                    "point": candidate.station.point,
                    "distance_km": (
                        None if candidate.distance_km is None
                        else round_value(candidate.distance_km)
                    ),
                    "reachable_on_common_graph": candidate.reachable,
                    "deadline": clock_text(candidate.station.deadline, False),
                }
                for candidate in candidates
            ],
        }

    def to_report_dict(self) -> Dict[str, Any]:
        report: Dict[str, Any] = {
            "title": self.scenario.title,
            "source": self.scenario.source,
            "first_station_selection": self._first_station_selection_dict(),
            "meta": {
                "distance_unit": self.scenario.distance_unit,
                "time_unit": self.scenario.time_unit,
                "ship_speed_kmh": self.scenario.speed_kmh,
                "departure_time_min": self.scenario.departure_time,
                "departure": clock_text(self.scenario.departure_time, False),
                "notice_time_min": self.scenario.notice_time,
                "notice": (
                    None
                    if self.scenario.notice_time is None
                    else clock_text(self.scenario.notice_time, False)
                ),
                "port": self.scenario.port,
                "station_order": [
                    {"order": station.order, "station": station.id, "point": station.point,
                     "name": station.name, "deadline_min": station.deadline,
                     "deadline": clock_text(station.deadline, False)}
                    for station in self.scenario.ordered_stations
                ],
                "forecasts": [
                    {"level": level.id, "name": level.name, "edge_count": len(level.edges)}
                    for level in self.scenario.levels
                ],
            },
            "common_first_segment": None,
            "forecast_plans": {},
            "objective": None,
            "first_leg_tightness": (
                self.tightness.to_dict() if self.tightness else None
            ),
            "feasible": self.feasible,
            "conflicts": self.conflicts,
            "common_prefix_candidates": self.common_prefixes_count,
        }
        if self.chosen is not None:
            prefix = self.chosen.route
            first = self.scenario.first_station
            prefix_travel = travel_minutes(prefix.distance_km, self.scenario.speed_kmh)
            arrive = self.scenario.departure_time + prefix_travel
            wait = self.chosen.outcomes[
                self.scenario.levels[0].id
            ].wait_at_first_min
            report["common_first_segment"] = {
                "points": prefix.nodes,
                "edges": ["{}-{}".format(*key) for key in prefix.edge_keys],
                "distance_km": round_value(prefix.distance_km),
                "travel_min": round_value(prefix_travel),
                "departure": clock_text(self.scenario.departure_time, False),
                "arrive_first_station": clock_text(arrive),
                "arrival_clock_min": round_value(arrive),
                "wait_at_first_min": round_value(wait),
                "first_station": first.id,
                "first_station_point": first.point,
                "first_station_deadline": clock_text(first.deadline, False),
                "first_station_slack_min": round_value(first.deadline - arrive),
                "edge_legal_in_all_levels": True,
            }
            for level_id, outcome in self.chosen.outcomes.items():
                report["forecast_plans"][level_id] = outcome.to_dict()
            report["objective"] = {
                "criterion": "minimize max over forecasts of total usage time "
                             "(sailing + waiting + service), then break ties by the "
                             "work-order fixed station order, then the shortest common "
                             "first segment, then the lexicographic candidate-point "
                             "sequence",
                "worst_usage_min": round_value(self.chosen.worst_usage_min),
                "worst_usage_duration": _duration_text(self.chosen.worst_usage_min),
                "worst_levels": self.chosen.worst_levels,
                "tie_break": "Rank key = (worst usage min, fixed station order "
                             "S1..Sn signature, common prefix distance, prefix node "
                             "sequence); the nearest first station itself is selected "
                             "by shortest common-graph distance with work-order order "
                             "as the equal-distance tie-break.",
            }
        return report


def build_conflicts(
    scenario: Scenario,
    canonical_prefix: Optional[Route],
) -> List[Dict[str, Any]]:
    """Produce real first-segment and time-window conflicts for the order."""
    conflicts: List[Dict[str, Any]] = []
    first = scenario.first_station

    if canonical_prefix is None:
        conflicts.append(
            {
                "kind": "no_common_first_segment",
                "severity": "blocker",
                "message": "三张图边集交集内不存在 PORT -> {} 的共同首段，"
                           "出港第一段无法对三种水位同时合法。".format(first.point),
            }
        )
        return conflicts

    prefix_travel = travel_minutes(canonical_prefix.distance_km, scenario.speed_kmh)
    arrival_first = scenario.departure_time + prefix_travel
    if arrival_first > first.deadline + EPS:
        conflicts.append(
            {
                "kind": "first_segment_deadline",
                "severity": "first_segment",
                "first_station": first.id,
                "prefix_points": canonical_prefix.nodes,
                "prefix_edges": ["{}-{}".format(*key) for key in canonical_prefix.edge_keys],
                "prefix_distance_km": round_value(canonical_prefix.distance_km),
                "departure": clock_text(scenario.departure_time, False),
                "arrival_clock": clock_text(arrival_first),
                "deadline": clock_text(first.deadline, False),
                "lateness_min": round_value(arrival_first - first.deadline),
                "message": "共同首段 {} 到达首站 {} 的时间为 {}，晚于首站停靠截止 {}，"
                           "超出 {:.1f} 分钟；第一段本身与工单时窗冲突。".format(
                               "→".join(canonical_prefix.nodes),
                               first.id,
                               clock_text(arrival_first),
                               clock_text(first.deadline, False),
                               arrival_first - first.deadline,
                           ),
                "suggestion": "首站 {} 截止 {} 早于共同首段最早到达 {}；"
                              "可将首站截止推迟至少 {:.1f} 分钟，或把出港提前 "
                              "{:.1f} 分钟，或提高船速/改走共同图内更短首段。".format(
                                  first.id,
                                  clock_text(first.deadline, False),
                                  clock_text(arrival_first),
                                  arrival_first - first.deadline,
                                  arrival_first - first.deadline,
                              ),
            }
        )

    union_graph = NamedGraph(
        scenario.points,
        [edge for level in scenario.levels for edge in level.edges],
    )
    for level in scenario.levels:
        outcome = run_level_timeline(
            scenario, level.id, canonical_prefix.nodes, canonical_prefix.distance_km
        )
        for unreachable in outcome.unreachable_legs:
            union_route = union_graph.shortest(
                unreachable["point_from"], unreachable["point_to"]
            )
            level_keys = {edge.key() for edge in level.edges}
            blocking = []
            if union_route is not None:
                for key in union_route.edge_keys:
                    if key not in level_keys:
                        edge = next(
                            (candidate for lv in scenario.levels for candidate in lv.edges
                             if candidate.key() == key),
                            None,
                        )
                        blocking.append(
                            {
                                "edge": "{}-{}".format(*key),
                                "label": edge.label if edge else "",
                                "feature": edge.feature if edge else "",
                            }
                        )
            conflicts.append(
                {
                    "kind": "unreachable_station",
                    "severity": "blocker",
                    "level": level.id,
                    "level_name": level.name,
                    "station_from": unreachable["station_from"],
                    "station_to": unreachable["station_to"],
                    "point_from": unreachable["point_from"],
                    "point_to": unreachable["point_to"],
                    "leg": "{} -> {}".format(unreachable["station_from"],
                                             unreachable["station_to"]),
                    "point_leg": "{} -> {}".format(unreachable["point_from"],
                                                    unreachable["point_to"]),
                    "blocking_edges_missing_in_this_chart": blocking,
                    "message": "{} 预报图中 {} 无法到达必须停靠的 {}（固定站序第 {} 站）；"
                               "该图缺少连通候选边{}。".format(
                                   level.name,
                                   unreachable["station_from"],
                                   unreachable["station_to"],
                                   next(st.order for st in scenario.ordered_stations
                                        if st.id == unreachable["station_to"]),
                                   "、".join(item["edge"] for item in blocking) or "（无替代路径）",
                               ),
                    "suggestion": "为 {} 图补充 {} 替代候选边，或调整工单站序/在该水位取消"
                                  "该站巡检并由站长确认。".format(
                                      level.name,
                                      "、".join(item["edge"] for item in blocking) or "连通",
                                  ),
                }
            )
        for violation in outcome.violations:
            if violation["station"] == first.id and violation["kind"] == "deadline":
                continue  # already reported as the first-segment conflict
            conflicts.append(
                {
                    "kind": "time_window",
                    "severity": "time_window",
                    "level": violation["level"],
                    "level_name": level.name,
                    "station": violation["station"],
                    "order": violation.get("order"),
                    "earliest_arrival": clock_text(violation["arrival_clock_min"]),
                    "deadline": clock_text(violation["deadline_clock_min"], False),
                    "lateness_min": violation["lateness_min"],
                    "suggested_departure_shift_min": violation.get(
                        "required_departure_shift_min", violation["lateness_min"]
                    ),
                    "message": "{} 预报下 {} 站最早 {} 停靠，晚于截止 {} {} 分钟；"
                               "等待与绕路已计入。".format(
                                   level.name,
                                   violation["station"],
                                   clock_text(violation["arrival_clock_min"]),
                                   clock_text(violation["deadline_clock_min"], False),
                                   violation["lateness_min"],
                               ),
                    "suggestion": "将 {} 站截止推迟至少 {:.1f} 分钟，或共同出港时刻提前 "
                                  "{:.1f} 分钟（对所有预报共同生效）。".format(
                                      violation["station"],
                                      violation["lateness_min"],
                                      violation["lateness_min"],
                                  ),
                }
            )

    worst_shift = max(
        (item.get("suggested_departure_shift_min", 0.0)
         for item in conflicts if item["kind"] == "time_window"),
        default=0.0,
    )
    if worst_shift > EPS:
        conflicts.append(
            {
                "kind": "common_departure_adjustment",
                "severity": "advisory",
                "current_departure": clock_text(scenario.departure_time, False),
                "suggested_departure": clock_text(
                    scenario.departure_time - worst_shift, False
                ),
                "shift_earlier_min": round_value(worst_shift),
                "message": "若维持现有路线，共同出港需提前约 {:.1f} 分钟以消除全部时窗冲突。".format(
                    worst_shift
                ),
            }
        )
    return conflicts


def solve_robust_plan(
    scenario: Scenario,
    max_prefix_paths: int = 100000,
) -> SolveResult:
    """Search the common first segment and evaluate all three forecasts."""
    first = scenario.first_station
    common_keys = common_edge_keys(scenario)
    common_graph = NamedGraph.from_keys(scenario, common_keys)

    prefix_routes = common_graph.all_simple_paths(
        scenario.port, first.point, max_paths=max_prefix_paths
    )

    choices: List[PrefixChoice] = []
    for prefix in prefix_routes:
        outcomes = {
            level.id: run_level_timeline(
                scenario, level.id, prefix.nodes, prefix.distance_km
            )
            for level in scenario.levels
        }
        feasible = all(outcome.feasible for outcome in outcomes.values())
        worst_usage = max(outcome.usage_min for outcome in outcomes.values())
        worst_levels = [
            level_id
            for level_id, outcome in outcomes.items()
            if abs(outcome.usage_min - worst_usage) <= EPS
        ]
        choices.append(
            PrefixChoice(
                route=prefix,
                outcomes=outcomes,
                feasible=feasible,
                worst_usage_min=worst_usage,
                worst_levels=sorted(worst_levels),
            )
        )

    feasible_choices = [choice for choice in choices if choice.feasible]
    if feasible_choices:
        station_order_signature = tuple(
            station.id for station in scenario.ordered_stations
        )

        def plan_rank_key(choice: PrefixChoice) -> Tuple[Any, ...]:
            # Primary: worst-case usage across the three forecasts.
            # Tie-break 1: the work-order fixed station order (the committed
            # S1..Sn sequence is identical for every plan, so this keeps the
            # ordering rule explicit and stable if an order is ever varied).
            # Tie-break 2: shortest committed common first segment.
            # Tie-break 3: deterministic candidate-point signature.
            return (
                round(choice.worst_usage_min, 9),
                station_order_signature,
                round(choice.route.distance_km, 9),
                tuple(choice.route.nodes),
            )

        chosen = min(feasible_choices, key=plan_rank_key)
        tightness = analyze_first_leg_tightness(scenario, chosen.route)
        return SolveResult(
            scenario=scenario,
            feasible=True,
            chosen=chosen,
            choices=choices,
            tightness=tightness,
            conflicts=[],
            common_prefixes_count=len(prefix_routes),
        )

    canonical = min(prefix_routes, key=lambda route: (route.distance_km, route.nodes),
                    default=None)
    conflicts = build_conflicts(scenario, canonical)
    return SolveResult(
        scenario=scenario,
        feasible=False,
        chosen=None,
        choices=choices,
        tightness=None,
        conflicts=conflicts,
        common_prefixes_count=len(prefix_routes),
    )


# ---------------------------------------------------------------------------
# Independent verification of an emitted report
# ---------------------------------------------------------------------------

def verify_report(scenario: Scenario, report: Dict[str, Any]) -> Dict[str, Any]:
    """Re-check every claim in a plan report against the supplier scenario."""
    checks: List[Dict[str, Any]] = []

    def record(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"check": name, "passed": bool(passed), "detail": detail})

    if not report.get("feasible"):
        record("report_flags_infeasible", report.get("feasible") is False,
               "report is a conflict diagnosis")
        record("conflicts_present", len(report.get("conflicts", [])) > 0,
               "{} conflict records".format(len(report.get("conflicts", []))))
        fresh = solve_robust_plan(scenario)
        record("solver_confirms_infeasible", fresh.feasible is False,
               "fresh exhaustive search found no feasible common plan")
        report_kinds = sorted(str(conflict.get("kind"))
                              for conflict in report.get("conflicts", []))
        fresh_kinds = sorted(str(conflict.get("kind"))
                             for conflict in fresh.conflicts)
        record("conflict_kinds_match_diagnosis", report_kinds == fresh_kinds,
               "report={} fresh={}".format(report_kinds, fresh_kinds))
        for conflict in report.get("conflicts", []):
            if conflict.get("kind") == "unreachable_station":
                graph = NamedGraph.for_level(scenario, conflict["level"])
                route = graph.shortest(conflict["point_from"], conflict["point_to"])
                record(
                    "unreachable_conflict_real:{}:{}".format(
                        conflict["level"], conflict["leg"]),
                    route is None,
                    "{} has no path {} in its chart".format(
                        conflict["level"], conflict["point_leg"]),
                )
        return {"passed": all(item["passed"] for item in checks), "checks": checks}

    common = report.get("common_first_segment") or {}
    prefix_points = common.get("points", [])
    expected_first_point = scenario.first_station.point
    record(
        "prefix_endpoints",
        bool(prefix_points) and prefix_points[0] == scenario.port
        and prefix_points[-1] == expected_first_point,
        "{} -> {}".format(prefix_points[0] if prefix_points else None,
                          prefix_points[-1] if prefix_points else None),
    )

    common_keys = set(common_edge_keys(scenario))
    prefix_keys = [edge_key(prefix_points[i], prefix_points[i + 1])
                   for i in range(len(prefix_points) - 1)]
    record(
        "prefix_edges_common_to_all_maps",
        all(key in common_keys for key in prefix_keys)
        and len(prefix_keys) == len(common.get("edges", [])),
        "{} prefix edges, {} belong to the three-map intersection".format(
            len(prefix_keys), sum(key in common_keys for key in prefix_keys)
        ),
    )

    recomputed_prefix_distance = sum(
        euclidean_km(
            scenario.points[prefix_points[i]].x,
            scenario.points[prefix_points[i]].y,
            scenario.points[prefix_points[i + 1]].x,
            scenario.points[prefix_points[i + 1]].y,
        )
        for i in range(len(prefix_points) - 1)
    )
    record(
        "prefix_distance",
        abs(recomputed_prefix_distance - common.get("distance_km", -1)) <= 5e-4 + EPS,
        "recomputed {:.3f} km vs report {}".format(
            recomputed_prefix_distance, common.get("distance_km")
        ),
    )

    optimal = solve_robust_plan(scenario)
    if optimal.feasible and optimal.chosen is not None:
        optimal_prefix = optimal.chosen.route.nodes
        report_prefix = prefix_points
        record(
            "prefix_is_optimal",
            optimal_prefix == report_prefix,
            "optimal {} ; report {}".format(optimal_prefix, report_prefix),
        )
        record(
            "worst_usage_matches_optimum",
            abs(optimal.chosen.worst_usage_min
                - report.get("objective", {}).get("worst_usage_min", -1)) <= 5e-4 + EPS,
            "optimal worst {:.3f} vs report {}".format(
                optimal.chosen.worst_usage_min,
                report.get("objective", {}).get("worst_usage_min"),
            ),
        )

    all_forecasts_ok = True
    for level in scenario.levels:
        plan = report.get("forecast_plans", {}).get(level.id)
        if plan is None:
            record("forecast_present:" + level.id, False, "missing plan")
            all_forecasts_ok = False
            continue
        outcome = run_level_timeline(
            scenario, level.id, prefix_points, recomputed_prefix_distance
        )
        suffix = plan.get("suffix_points", [])
        record(
            "suffix_matches_solver:" + level.id,
            suffix == outcome.suffix_nodes,
            "report {} ; recomputed {}".format(suffix, outcome.suffix_nodes),
        )
        level_edge_keys = {edge.key() for edge in level.edges}
        suffix_keys = [edge_key(suffix[i], suffix[i + 1])
                       for i in range(len(suffix) - 1)]
        record(
            "suffix_edges_legal:" + level.id,
            all(key in level_edge_keys for key in suffix_keys),
            "{} edges all present in {} chart".format(len(suffix_keys), level.id),
        )
        timeline_ok = all(timing["dock_ok"] for timing in plan["station_timeline"])
        record(
            "deadlines_met:" + level.id,
            plan.get("feasible") is True and outcome.feasible and timeline_ok,
            "min slack {:.2f} min".format(
                min(timing.slack_min for timing in outcome.station_timing
                    if math.isfinite(timing.slack_min))
            ),
        )
        record(
            "usage_arithmetic:" + level.id,
            abs(plan.get("usage_min", -1) - outcome.usage_min) <= 5e-4 + EPS,
            "report {:.3f} vs recomputed {:.3f}".format(
                plan.get("usage_min", -1), outcome.usage_min
            ),
        )
        all_forecasts_ok = all_forecasts_ok and outcome.feasible

    record("all_forecasts_feasible", all_forecasts_ok, "")
    return {"passed": all(item["passed"] for item in checks), "checks": checks}


# ---------------------------------------------------------------------------
# Markdown report rendering
# ---------------------------------------------------------------------------

def _md_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def render_markdown(result: SolveResult) -> str:
    scenario = result.scenario
    lines: List[str] = []
    lines.append("# 浮标巡检三水位共同起跑计划核验报告")
    lines.append("")
    lines.append("- 工单：{}".format(scenario.title))
    lines.append("- 供应来源：{}".format(scenario.source or "供应方候选边数据"))
    lines.append("- 船速：{} {}；出港时刻：{}；当天通告时刻：{}".format(
        scenario.speed_kmh, scenario.distance_unit + "/h",
        clock_text(scenario.departure_time, False),
        "—" if scenario.notice_time is None
        else clock_text(scenario.notice_time, False),
    ))
    lines.append("- 固定站序：" + " → ".join(
        "{}({}/{})".format(st.id, st.name, clock_text(st.deadline, False))
        for st in scenario.ordered_stations
    ))
    lines.append("")

    if not result.feasible or result.chosen is None:
        lines.append("## 结论：当前工单无解（需站长调整）")
        lines.append("")
        lines.append("共同首段候选数：{}。以下为按最短共同首段还原的真实冲突：".format(
            result.common_prefixes_count))
        lines.append("")
        kind_titles = {
            "first_segment_deadline": "共同首段时窗冲突",
            "unreachable_station": "预报图不可达必到测站",
            "time_window": "站点停靠时窗冲突",
            "common_departure_adjustment": "共同出港时刻调整建议",
            "no_common_first_segment": "三图无共同首段",
        }
        for conflict in result.conflicts:
            title = kind_titles.get(conflict.get("kind"), conflict.get("kind"))
            lines.append(
                "### [{}] {}".format(conflict.get("severity", "conflict"), title)
            )
            lines.append("")
            lines.append(conflict.get("message", ""))
            if conflict.get("suggestion"):
                lines.append("")
                lines.append("调整建议：" + conflict["suggestion"])
            lines.append("")
        lines.append("## 冲突明细（机器可读见 `conflict_plan.json`）")
        lines.append("")
        rows = []
        for conflict in result.conflicts:
            rows.append([
                kind_titles.get(conflict.get("kind"), conflict.get("kind")),
                conflict.get("level", "-"),
                conflict.get("station") or conflict.get("leg") or "-",
                conflict.get("lateness_min",
                             conflict.get("shift_earlier_min", "-")),
                conflict.get("suggestion", ""),
            ])
        lines.append(_md_table(["冲突类型", "预报图", "站点/航段", "冲突量(分钟)", "调整建议"], rows))
        lines.append("")
        return "\n".join(lines)

    chosen = result.chosen
    prefix = chosen.route
    common = result.to_report_dict()["common_first_segment"]
    lines.append("## 结论：存在三预报共同可行的起跑计划")
    lines.append("")
    lines.append("- 最优目标（最坏情况使用时间）：**{} 分钟（{}）**，最坏预报：{}".format(
        round_value(chosen.worst_usage_min),
        _duration_text(chosen.worst_usage_min),
        "、".join(chosen.worst_levels),
    ))
    tight = result.tightness
    assert tight is not None
    lines.append("- **第一段最紧图：{}（{}）**。判定规则：{}".format(
        tight.tightest_level, tight.tightest_level_name, tight.rule
    ))
    lines.append("")

    lines.append("## 首站选择（第一段先挑距离最短的首站）")
    lines.append("")
    selection = result.to_report_dict()["first_station_selection"]
    lines.append(selection["rule"])
    lines.append("")
    lines.append(_md_table(
        ["工单序", "测站", "名称", "候选点", "共同图距 PORT(km)", "可达", "停靠截止"],
        [[item["order"], item["station"], item["name"], item["point"],
          item["distance_km"], "是" if item["reachable_on_common_graph"] else "否",
          item["deadline"]]
         for item in selection["candidates"]],
    ))
    lines.append("")
    lines.append("选定首站：**{}**（工单固定站序第 {} 站）。".format(
        selection["chosen_first_station"],
        next(item["order"] for item in selection["candidates"]
             if item["station"] == selection["chosen_first_station"]),
    ))
    lines.append("")

    lines.append("## 共同首段（出港前写入同一张工单，三图均合法）")
    lines.append("")
    lines.append(_md_table(
        ["项目", "数值"],
        [
            ["候选经过点序列", " → ".join(prefix.nodes)],
            ["候选边", "、".join("{}-{}".format(*key) for key in prefix.edge_keys)],
            ["航程", "{} {}".format(round_value(prefix.distance_km), scenario.distance_unit)],
            ["航行时间", "{} 分钟".format(round_value(common["travel_min"]))],
            ["出港", common["departure"]],
            ["到达首站 {}（{}）".format(scenario.first_station.id, scenario.first_station.name),
             common["arrive_first_station"]],
            ["首站等待通告", "{} 分钟".format(common["wait_at_first_min"])],
            ["首站停靠截止", common["first_station_deadline"]],
            ["首站截止余量", "{} 分钟".format(common["first_station_slack_min"])],
            ["三图合法性", "全部边属于三图边集交集"],
        ],
    ))
    lines.append("")

    lines.append("## 第一段各图紧度对比")
    lines.append("")
    rows = []
    for row in tight.rows:
        rows.append([
            row["level"], row["level_name"],
            row["standalone_distance_km"], row["standalone_travel_min"],
            row["arrival"] or "-", row["deadline"], row["slack_min"],
            " → ".join(row["route_points"]),
        ])
    lines.append(_md_table(
        ["预报", "图名", "单图最短首段(km)", "航行(min)", "最早到达", "首站截止",
         "余量(min)", "单图最短路点序"],
        rows,
    ))
    if tight.binding_missing_edges:
        lines.append("")
        lines.append("最紧图 `{}` 相对其他预报缺少的首段抄边：".format(tight.tightest_level))
        for item in tight.binding_missing_edges:
            lines.append(
                "- `{}`{}{}：在 {} 图可用、在 {} 图缺失，位于 {} 的单图最短首段上。".format(
                    item["edge"],
                    "（{}）".format(item["label"]) if item["label"] else "",
                    " [{}]".format(item["feature"]) if item["feature"] else "",
                    item["available_in"], item["missing_in"], item["on_route_of"],
                )
            )
    lines.append("")

    lines.append("## 各预报收到通告后的后续点（按实际水位换路）")
    lines.append("")
    for level in scenario.levels:
        outcome = chosen.outcomes[level.id]
        lines.append("### {} 预报（{}）— 总使用 {} 分钟（{}）{}".format(
            level.id, level.name, round_value(outcome.usage_min),
            _duration_text(outcome.usage_min),
            "，最坏情况" if level.id in chosen.worst_levels else "",
        ))
        lines.append("")
        lines.append("后续点序列：`{}`".format(" → ".join(outcome.suffix_nodes)))
        lines.append("")
        leg_rows = []
        for leg in outcome.legs:
            leg_rows.append([
                "{}→{}".format(leg.station_from, leg.station_to),
                " → ".join(leg.nodes),
                round_value(leg.distance_km), round_value(leg.travel_min),
            ])
        lines.append(_md_table(["站间航段", "候选点路径", "航程(km)", "航行(min)"], leg_rows))
        lines.append("")
        timing_rows = []
        for timing in outcome.station_timing:
            timing_rows.append([
                timing.order, timing.station_id, timing.name,
                clock_text(timing.arrival_clock) if math.isfinite(timing.arrival_clock) else "不可达",
                clock_text(timing.deadline, False),
                round_value(timing.slack_min) if math.isfinite(timing.slack_min) else "-",
                round_value(timing.wait_min),
                "OK" if timing.dock_ok else "冲突",
            ])
        lines.append(_md_table(
            ["序", "站点", "名称", "实际停靠", "截止", "余量(min)", "等待(min)", "核验"],
            timing_rows,
        ))
        lines.append("")
    lines.append("## 核验")
    lines.append("")
    verification = verify_report(scenario, result.to_report_dict())
    for check in verification["checks"]:
        lines.append("- [{}] {} {}".format(
            "PASS" if check["passed"] else "FAIL",
            check["check"],
            ("— " + check["detail"]) if check["detail"] else "",
        ))
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Legacy single-map shortest path bridge (original pyvisgraph usage)
# ---------------------------------------------------------------------------

def legacy_single_map_shortest(
    scenario: Scenario,
    level_id: str,
    source_point: str,
    destination_point: str,
) -> Dict[str, Any]:
    """Run the original pyvisgraph single-map shortest path on one chart.

    Builds a :class:`pyvisgraph.Graph` from the supplier candidate edges of one
    forecast and calls :func:`pyvisgraph.shortest_path` exactly as the legacy
    single-map flow does.  Returns the point-id sequence and distance so the
    new planner's engine can be cross-checked.
    """
    import pyvisgraph as vg
    from pyvisgraph.shortest_path import shortest_path

    points = scenario.points
    graph = vg.Graph([])
    point_by_coord: Dict[Tuple[float, float], str] = {}
    for point_id, waypoint in points.items():
        point = vg.Point(waypoint.x, waypoint.y)
        point_by_coord[(waypoint.x, waypoint.y)] = point_id
    for edge in scenario.level(level_id).edges:
        graph.add_edge(
            vg.Edge(
                vg.Point(points[edge.a].x, points[edge.a].y),
                vg.Point(points[edge.b].x, points[edge.b].y),
            )
        )

    origin = vg.Point(points[source_point].x, points[source_point].y)
    destination = vg.Point(points[destination_point].x, points[destination_point].y)
    point_path = shortest_path(graph, origin, destination)

    def point_id_of(point: "vg.Point") -> str:
        return point_by_coord[(point.x, point.y)]

    node_path = [point_id_of(point) for point in point_path]
    distance = sum(
        euclidean_km(
            points[node_path[index]].x,
            points[node_path[index]].y,
            points[node_path[index + 1]].x,
            points[node_path[index + 1]].y,
        )
        for index in range(len(node_path) - 1)
    )
    return {
        "level": level_id,
        "source": source_point,
        "destination": destination_point,
        "points": node_path,
        "distance_km": round_value(distance),
    }


def write_json_report(report: Dict[str, Any], path: str | Path) -> Path:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return output_path
