# encoding: utf-8
"""
leuvenmapmatching.inspection.scenario
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Deterministic verification world for the GSB1109 PERSONAL-62336 brief.

The world contains:

* a local directed map with **about 100k directed edges** built from two
  offset grid networks plus a hand-built "inspection corridor";
* **5000 archived observations** sampled along one continuous ground-truth
  trip that repeatedly uses the lower-scoring (south) candidate branch at
  several convergences;
* gates on the corridor branches and shared merge sections with explicit
  allowed edge sets;
* a 20-round supplementary-receipt script that includes the two required
  phenomena:
  - a tail-segment receipt whose addition changes the chosen path's source
    branch at an earlier merge point (``merge_source_change``);
  - two different gate receipts anchored to the *same original observation*
    and competing for disjoint allowed edges (``gate_competition``);
* deterministic persistence of the world so changes can be re-verified from
  stored receipts.

The generator is fully deterministic (fixed seed) and has no network or
optional-dependency requirements.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import json
import math
import os
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .model import Gate, Observation
from .spatial import InspectionMap


SEED = 20261209
N_OBSERVATIONS = 5000
LANE_OFFSET = 30.0          # half lateral separation of candidate lanes (m)
OBS_SIGMA = 5.0             # random GPS noise (m)
EARLY_BIAS_NORTH = 42.0     # north bias inside the early fork mid-section (m)
TAIL_BIAS_NORTH = 12.0      # north bias inside the tail fork mid-section (m)
MID_BIAS_NORTH = 0.0         # no systematic bias on the other sections


@dataclass(slots=True)
class BenchmarkWorld:
    name: str
    seed: int
    map_con: InspectionMap
    observations: List[Observation]
    gates: List[Gate]
    merge_points: List[Dict[str, Any]]
    round_script: List[Dict[str, Any]]
    truth_edge_sequence: List[int]
    truth_route_points: List[Tuple[float, float]]
    event_plan: Dict[str, Any]
    parameters: Dict[str, Any]

    def to_world_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "seed": self.seed,
            "n_observations": len(self.observations),
            "map_stats": self.map_con.stats(),
            "parameters": self.parameters,
            "nodes": [{"id": nid, "x": xy[0], "y": xy[1]}
                      for nid, xy in sorted(self.map_con.node_xy.items())],
            "edges": [{"id": e.edge_id, "u": e.u, "v": e.v}
                      for e in self.map_con.edges],
            "observations": [o.to_dict() for o in self.observations],
            "gates": [g.to_dict() for g in self.gates],
            "merge_points": self.merge_points,
            "round_script": self.round_script,
            "truth_edge_sequence": self.truth_edge_sequence,
            "event_plan": self.event_plan,
        }

    def save(self, directory: "os.PathLike[str] | str") -> Path:
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        world_path = target / "world.json"
        with world_path.open("w", encoding="utf-8") as handle:
            json.dump(self.to_world_dict(), handle, ensure_ascii=False)
        return world_path


def densify_polyline(points: Sequence[Tuple[float, float]], step: float = 18.0
                     ) -> List[Tuple[float, float]]:
    """Densify a polyline so every segment is at most ``step`` metres long."""
    out: List[Tuple[float, float]] = [points[0]]
    for (x1, y1), (x2, y2) in zip(points[:-1], points[1:]):
        length = math.hypot(x2 - x1, y2 - y1)
        n = max(1, int(math.ceil(length / step)))
        for k in range(1, n + 1):
            t = k / n
            out.append((x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
    return out


def resample_equal_arc(points: Sequence[Tuple[float, float]], count: int
                       ) -> List[Tuple[float, float]]:
    """Resample a polyline to ``count`` points at equal arc-length spacing."""
    cum = [0.0]
    for (x1, y1), (x2, y2) in zip(points[:-1], points[1:]):
        cum.append(cum[-1] + math.hypot(x2 - x1, y2 - y1))
    total = cum[-1]
    result: List[Tuple[float, float]] = []
    seg = 0
    for i in range(count):
        target = total * i / (count - 1)
        while seg < len(cum) - 2 and cum[seg + 1] < target:
            seg += 1
        seg_len = cum[seg + 1] - cum[seg]
        t = 0.0 if seg_len <= 1e-12 else (target - cum[seg]) / seg_len
        x1, y1 = points[seg]
        x2, y2 = points[seg + 1]
        result.append((x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
    return result


def build_background_grid(map_con: InspectionMap) -> None:
    """Add offset grid networks so the map has ~100k directed edges.

    The grids are deliberately offset and spaced so their lines do not
    coincide with the inspection corridor's merge stations (multiples of
    100 m) or its lanes (y = 0, +/-30 m); they provide the scale of a
    100k-edge local map while leaving the two corridor candidates as the
    dominant nearby edges.  The dense filler grid lives in a region east of
    the route.
    """
    node_counter = [0]

    def add_grid(x0: float, x1: float, dx: float, y0: float, y1: float, dy: float,
                 x_offset: float = 0.0, y_offset: float = 0.0) -> None:
        xs: List[float] = []
        x = x0 + x_offset
        while x <= x1 + 1e-9:
            xs.append(round(x, 3))
            x += dx
        ys: List[float] = []
        y = y0 + y_offset
        while y <= y1 + 1e-9:
            ys.append(round(y, 3))
            y += dy
        ids: Dict[Tuple[int, int], int] = {}
        for ix, gx in enumerate(xs):
            for iy, gy in enumerate(ys):
                nid = node_counter[0]
                node_counter[0] += 1
                map_con.add_node(nid, gx, gy)
                ids[(ix, iy)] = nid
        for ix in range(len(xs) - 1):
            for iy in range(len(ys)):
                map_con.add_bidirectional(ids[(ix, iy)], ids[(ix + 1, iy)])
        for ix in range(len(xs)):
            for iy in range(len(ys) - 1):
                map_con.add_bidirectional(ids[(ix, iy)], ids[(ix, iy + 1)])

    # Coarse offset grid around the corridor band: vertical lines sit ~50 m
    # from merge stations and horizontal lines ~20+ m from the corridor lanes.
    add_grid(-200.0, 10200.0, 100.0, -900.0, 900.0, 100.0,
             x_offset=50.0, y_offset=50.0)
    # Dense filler grid in a region well east of the inspection route.
    add_grid(11000.0, 15800.0, 27.0, -1800.0, 1800.0, 27.0,
             x_offset=0.0, y_offset=0.0)


def add_polyline_chain(map_con: InspectionMap,
                       points: Sequence[Tuple[float, float]]) -> List[int]:
    """Add a directed edge chain through ``points`` with shared node ids."""
    node_ids = [map_con.node_at(x, y) for x, y in points]
    edge_ids: List[int] = []
    for k in range(len(points) - 1):
        x1, y1 = points[k]
        x2, y2 = points[k + 1]
        edge_ids.append(map_con.add_edge(node_ids[k], node_ids[k + 1],
                                         x1, y1, x2, y2))
    return edge_ids


# (split_x, merge_x, cycle label) for the repeated-convergence corridor.
CYCLES: List[Tuple[float, float, str]] = [
    (200.0, 700.0, "E"),    # early cycle containing M_E
    (1100.0, 1900.0, "C2"),
    (2300.0, 3300.0, "C3"),
    (3700.0, 4700.0, "C4"),
    (5100.0, 6100.0, "C5"),
    (6500.0, 7400.0, "C6"),
    (8000.0, 9200.0, "T"),  # tail cycle with the competing gates
]


def build_corridor(map_con: InspectionMap) -> Dict[str, Any]:
    """Build the two-branch repeatedly-merging corridor with shared junctions."""
    spine_start = densify_polyline([(0.0, 0.0), (CYCLES[0][0], 0.0)])
    spine_start_edges = add_polyline_chain(map_con, spine_start)

    merge_info: List[Dict[str, Any]] = []
    gate_specs: List[Dict[str, Any]] = []
    truth_points: List[Tuple[float, float]] = list(spine_start)
    truth_edge_ids: List[int] = list(spine_start_edges)

    prev_merge_x = CYCLES[0][0]
    for cycle_index, (split_x, merge_x, label) in enumerate(CYCLES):
        if cycle_index > 0:
            connector = densify_polyline([(prev_merge_x, 0.0), (split_x, 0.0)])
            connector_edges = add_polyline_chain(map_con, connector)
            truth_edge_ids.extend(connector_edges)
            if truth_points[-1] != connector[0]:
                truth_points.append(connector[0])
            truth_points.extend(connector[1:])

        mid_x = (split_x + merge_x) / 2.0
        north_pts = densify_polyline([
            (split_x, 0.0),
            (split_x + 0.35 * (merge_x - split_x), LANE_OFFSET),
            (mid_x, LANE_OFFSET),
            (merge_x - 0.35 * (merge_x - split_x), LANE_OFFSET),
            (merge_x, 0.0),
        ], step=22.0)
        south_pts = densify_polyline([
            (split_x, 0.0),
            (split_x + 0.35 * (merge_x - split_x), -LANE_OFFSET),
            (mid_x, -LANE_OFFSET),
            (merge_x - 0.35 * (merge_x - split_x), -LANE_OFFSET),
            (merge_x, 0.0),
        ], step=22.0)
        north_edges = add_polyline_chain(map_con, north_pts)
        south_edges = add_polyline_chain(map_con, south_pts)

        merge_node = map_con.node_at(merge_x, 0.0)
        merge_info.append({
            "merge_id": f"M_{label}",
            "label": label,
            "x": merge_x,
            "node": merge_node,
            "north_last_edge": north_edges[-1],
            "south_last_edge": south_edges[-1],
            "north_first_edge": north_edges[0],
            "south_first_edge": south_edges[0],
            "north_edges": north_edges,
            "south_edges": south_edges,
        })
        gate_specs.append({
            "cycle": label, "split_x": split_x, "merge_x": merge_x,
            "mid_x": mid_x,
            "north_edges": north_edges, "south_edges": south_edges,
            "north_gate_x": mid_x, "south_gate_x": mid_x,
        })

        if truth_points[-1] != south_pts[0]:
            truth_points.append(south_pts[0])
        truth_points.extend(south_pts[1:])
        truth_edge_ids.extend(south_edges)
        prev_merge_x = merge_x

    final_tail = densify_polyline([(prev_merge_x, 0.0), (10000.0, 0.0)])
    final_tail_edges = add_polyline_chain(map_con, final_tail)
    truth_points.extend(final_tail[1:])
    truth_edge_ids.extend(final_tail_edges)

    return {"merges": merge_info, "gate_specs": gate_specs,
            "truth_points": truth_points, "truth_edge_ids": truth_edge_ids}


def generate_observations(corridor: Dict[str, Any], seed: int = SEED
                          ) -> List[Observation]:
    """Sample 5000 noisy fixes along the south-branch ground truth."""
    rng = random.Random(seed)
    clean = resample_equal_arc(corridor["truth_points"], N_OBSERVATIONS)
    observations: List[Observation] = []
    for index, (x, y) in enumerate(clean):
        bias = MID_BIAS_NORTH
        if 250.0 <= x <= 630.0:
            bias = EARLY_BIAS_NORTH
        elif 8200.0 <= x <= 8800.0:
            bias = TAIL_BIAS_NORTH
        noise_x = rng.gauss(0.0, OBS_SIGMA * 0.7)
        noise_y = rng.gauss(0.0, OBS_SIGMA)
        observations.append(Observation(
            index=index, x=x + noise_x, y=y + bias + noise_y,
            timestamp=float(index)))
    return observations


def find_obs_near_x(observations: Sequence[Observation], x: float) -> int:
    """Return the observation index nearest to ``x`` (route is x-monotone)."""
    best_index = 0
    best_dist = float("inf")
    for obs in observations:
        dist = abs(obs.x - x)
        if dist < best_dist:
            best_dist = dist
            best_index = obs.index
    return best_index


def build_gates(map_con: InspectionMap, corridor: Dict[str, Any],
                observations: Sequence[Observation]
                ) -> Tuple[List[Gate], List[Dict[str, Any]], Dict[str, int]]:
    """Create gates, merge descriptors and the gate->anchor-obs map."""
    gates: List[Gate] = []
    merge_points: List[Dict[str, Any]] = []
    anchors: Dict[str, int] = {}

    for info in corridor["merges"]:
        merge_points.append({
            "merge_id": f"M_{info['label']}",
            "node": info["node"],
            "x": info["x"],
            "branch_edges": {
                info["north_last_edge"]: "NORTH",
                info["south_last_edge"]: "SOUTH",
            },
        })

    # Shared merge gates at cycles C2/C3 (receipts allow both source edges, so
    # they do not pin the branch at the merge).  The anchor is placed within
    # a few metres of the declared last edges at the merge node.
    for label, gate_id in [("C2", "G_M2"), ("C3", "G_M3")]:
        info = next(m for m in corridor["merges"] if m["label"] == label)
        gates.append(Gate(gate_id=gate_id, name=f"门房-{label}合流",
                          x=info["x"], y=0.0,
                          allowed_edges=(info["north_last_edge"], info["south_last_edge"]),
                          radius=45.0))
        anchors[gate_id] = find_obs_near_x(observations, info["x"] - 14.0)

    # South-branch chain gates at C4/C5/C6 (the true lower-scoring branch).
    for label, gate_id in [("C4", "G_S4"), ("C5", "G_S5"), ("C6", "G_S6")]:
        info = next(m for m in corridor["merges"] if m["label"] == label)
        spec = next(g for g in corridor["gate_specs"] if g["cycle"] == label)
        allowed_edge = info["south_edges"][len(info["south_edges"]) // 2]
        gates.append(Gate(gate_id=gate_id, name=f"南门-{label}",
                          x=spec["south_gate_x"], y=-LANE_OFFSET,
                          allowed_edges=(allowed_edge,), radius=20.0))
        anchors[gate_id] = find_obs_near_x(observations, spec["south_gate_x"])

    # Tail competition: two different gates, ONE original observation anchor.
    # Each tail gate's allowed edges cover its whole candidate branch chain so
    # the receipts remain meaningful as the correction stream progresses
    # toward the tail confluence.
    tail_info = next(m for m in corridor["merges"] if m["label"] == "T")
    tail_spec = next(g for g in corridor["gate_specs"] if g["cycle"] == "T")
    competition_anchor = find_obs_near_x(observations, tail_spec["south_gate_x"])
    gates.append(Gate(gate_id="G_TAIL_N", name="尾段北门",
                      x=tail_spec["north_gate_x"], y=LANE_OFFSET,
                      allowed_edges=tuple(tail_info["north_edges"]), radius=25.0))
    gates.append(Gate(gate_id="G_TAIL_S", name="尾段南门",
                      x=tail_spec["south_gate_x"], y=-LANE_OFFSET,
                      allowed_edges=tuple(tail_info["south_edges"]), radius=25.0))
    anchors["G_TAIL_N"] = competition_anchor
    anchors["G_TAIL_S"] = competition_anchor

    # Gate at the tail confluence's south source edge (the merge point that
    # the late tail-segment sign resolves).
    tail_south_last = tail_info["south_last_edge"]
    tail_last_edge = map_con.edges[tail_south_last]
    gates.append(Gate(gate_id="G_TAIL_M_S", name="尾汇合南门房",
                      x=(tail_last_edge.x1 + tail_last_edge.x2) / 2.0,
                      y=(tail_last_edge.y1 + tail_last_edge.y2) / 2.0,
                      allowed_edges=(tail_south_last,), radius=30.0))
    anchors["G_TAIL_M_S"] = find_obs_near_x(observations, tail_info["x"] - 6.0)

    # Early merge south-source gate (the branch whose source must become the
    # unique compliant answer after the chain is closed by the tail entries).
    early_info = next(m for m in corridor["merges"] if m["label"] == "E")
    early_last = map_con.edges[early_info["south_last_edge"]]
    gates.append(Gate(gate_id="G_EARLY_S", name="较早合流南门房",
                      x=(early_last.x1 + early_last.x2) / 2.0,
                      y=(early_last.y1 + early_last.y2) / 2.0,
                      allowed_edges=(early_info["south_last_edge"],), radius=30.0))
    anchors["G_EARLY_S"] = find_obs_near_x(observations, early_info["x"] - 12.0)

    return gates, merge_points, anchors


def build_round_script(anchors: Dict[str, int]) -> List[Dict[str, Any]]:
    """Deterministic 20-round supplementary receipt script.

    The schedule is designed so the round-by-round exact solver exhibits the
    two required events; :func:`run_event_checks` verifies this against the
    real engine and the standalone verifier fails loudly otherwise.
    """
    script: List[Dict[str, Any]] = []

    def add(round_number: int, gate_id: str, obs_index: Optional[int] = None,
            note: str = "", supersedes: Optional[str] = None,
            receipt_id: Optional[str] = None,
            order_seq: Optional[int] = None) -> None:
        script.append({
            "round": round_number,
            "gate_id": gate_id,
            "obs_index": anchors[gate_id] if obs_index is None else int(obs_index),
            "note": note,
            "supersedes": supersedes,
            "receipt_id": receipt_id or f"R-{round_number:04d}",
            "order_seq": round_number if order_seq is None else int(order_seq),
        })

    a_m2 = anchors["G_M2"]
    for k, offset in enumerate((-3, -1, 1, 3)):
        add(k + 1, "G_M2", obs_index=a_m2 + offset,
            note="C2合流门房连续回执")
    a_m3 = anchors["G_M3"]
    for k, offset in enumerate((-3, -1, 1, 3)):
        add(5 + k, "G_M3", obs_index=a_m3 + offset,
            note="C3合流门房连续回执")
    add(9, "G_S4", note="南支C4门签")
    add(10, "G_S5", note="南支C5门签")
    add(11, "G_S6", note="南支C6门签")
    comp_anchor = anchors["G_TAIL_N"]
    add(12, "G_TAIL_N", obs_index=comp_anchor,
        note="尾段北门回执（与南门竞争同一原观测）")
    add(13, "G_TAIL_S", obs_index=comp_anchor,
        note="尾段南门回执（同一原观测竞争）")
    add(14, "G_TAIL_S", obs_index=comp_anchor + 2,
        note="尾段南门邻近补签")
    add(15, "G_TAIL_S", obs_index=comp_anchor + 12,
        note="尾段南门邻近补签")
    add(16, "G_TAIL_S", obs_index=comp_anchor + 24,
        note="复核签：R-0012北门记录为门房误记，予以更正",
        supersedes="R-0012")
    add(17, "G_TAIL_S", obs_index=comp_anchor + 80,
        note="尾段南门沿支链连续签入")
    add(18, "G_TAIL_S", obs_index=comp_anchor + 160,
        note="尾段南门沿支链连续签入")
    add(19, "G_TAIL_M_S", note="尾汇合点南门来源签（尾段签改变M_T来源）")
    # Late back-filled receipt for the earliest merge south source; its field
    # signing order is first in the chain although it is ingested last.
    add(20, "G_EARLY_S", note="较早合流点南门来源补签（全链闭合后签入）",
        order_seq=1)
    # Rounds 1-19 form the trip-ordered field chain after the back-filled one.
    for spec in script:
        if int(spec["round"]) <= 19:
            spec["order_seq"] = int(spec["round"]) + 1
    return script


def build_benchmark_world(name: str = "GSB1109-PERSONAL-62336-inspection",
                          seed: int = SEED) -> BenchmarkWorld:
    """Build the complete deterministic benchmark world."""
    map_con = InspectionMap(name=name, cell_size=45.0)
    build_background_grid(map_con)
    corridor = build_corridor(map_con)
    observations = generate_observations(corridor, seed=seed)
    gates, merge_points, anchors = build_gates(map_con, corridor, observations)
    script = build_round_script(anchors)
    map_con.build_index()

    competition_round = 13
    competition_obs = next(s["obs_index"] for s in script if s["round"] == competition_round)
    tail_merge_round = 19
    early_merge_round = 20
    return BenchmarkWorld(
        name=name, seed=seed, map_con=map_con, observations=observations,
        gates=gates, merge_points=merge_points, round_script=script,
        truth_edge_sequence=corridor["truth_edge_ids"],
        truth_route_points=corridor["truth_points"],
        event_plan={
            "required_events": ["tail_merge_source_change_M_T",
                                "early_merge_source_change_M_E",
                                "gate_competition_T"],
            "competition_round": competition_round,
            "competition_obs": competition_obs,
            "tail_merge_change_round": tail_merge_round,
            "tail_merge_id": "M_T",
            "early_merge_change_round": early_merge_round,
            "early_merge_id": "M_E",
            "supersede_round": 16,
        },
        parameters={
            "n_observations": N_OBSERVATIONS,
            "lane_offset": LANE_OFFSET,
            "obs_sigma": OBS_SIGMA,
            "early_bias_north": EARLY_BIAS_NORTH,
            "mid_bias_north": MID_BIAS_NORTH,
            "seed": seed,
        })


def load_world(directory: "os.PathLike[str] | str") -> BenchmarkWorld:
    """Rebuild a :class:`BenchmarkWorld` from a saved ``world.json``."""
    data = json.loads((Path(directory) / "world.json").read_text(encoding="utf-8"))
    map_con = InspectionMap(name=data["name"], cell_size=45.0)
    for node in data["nodes"]:
        map_con.add_node(int(node["id"]), float(node["x"]), float(node["y"]))
    for edge in data["edges"]:
        eid = int(edge["id"])
        u, v = int(edge["u"]), int(edge["v"])
        if eid != len(map_con.edges):
            raise RuntimeError("edge id ordering mismatch in world.json")
        x1, y1 = map_con.node_xy[u]
        x2, y2 = map_con.node_xy[v]
        map_con.add_edge(u, v, x1, y1, x2, y2)
    observations = [Observation.from_dict(o) for o in data["observations"]]
    gates = [Gate.from_dict(g) for g in data["gates"]]
    return BenchmarkWorld(
        name=data["name"], seed=int(data.get("seed", SEED)), map_con=map_con,
        observations=observations, gates=gates,
        merge_points=data["merge_points"], round_script=data["round_script"],
        truth_edge_sequence=data.get("truth_edge_sequence", []),
        truth_route_points=[], event_plan=data.get("event_plan", {}),
        parameters=data.get("parameters", {}))
