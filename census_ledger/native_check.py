"""Cross-check the stand-in chain with the real LeuvenMapMatching library.

The census ``lattice_best`` is the authoritative selected route and is not
re-chosen here. Instead each pair's declared walked polyline is replayed as a
dense meter-sampled trace through the native ``DistanceMatcher`` (the same
HMM/non-emitting machinery the census used), and the native selected directed
edge order plus native projected cumulative positions are compared against the
ledger chain. A sparse run on only the four original observations is also
recorded to document why the frozen census state / isomorphic stand-in is the
accounting source rather than a fresh sparse re-match.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from leuvenmapmatching.map.inmem import InMemMap  # noqa: E402
from leuvenmapmatching.matcher.distance import DistanceMatcher  # noqa: E402

from .geometry import distance, polyline_length, to_library_yx  # noqa: E402
from .model import Catalog, Chain  # noqa: E402


def build_native_map(catalog: Catalog) -> InMemMap:
    graph: dict[str, tuple[tuple[float, float], list[str]]] = {}
    for node_id, node in catalog.nodes.items():
        graph[node_id] = (to_library_yx(node.xy), [])
    for edge in catalog.edges.values():
        loc, neighbors = graph[edge.source]
        if edge.target not in neighbors:
            neighbors.append(edge.target)
    return InMemMap("gsb1109_59986_meter", graph=graph, use_latlon=False)


def sample_polyline(points_xy: list[tuple[float, float]], step_m: float = 1.0) -> list[tuple[float, float]]:
    """Densify an axis-aligned (or any straight) polyline at ~``step_m`` spacing."""
    sampled: list[tuple[float, float]] = [points_xy[0]]
    for start, end in zip(points_xy, points_xy[1:]):
        length = distance(start, end)
        count = max(1, int(round(length / step_m)))
        for index in range(1, count + 1):
            ratio = index / count
            sampled.append((
                start[0] + ratio * (end[0] - start[0]),
                start[1] + ratio * (end[1] - start[1]),
            ))
    return sampled


def pair_walk_polyline_xy(chain: Chain, catalog: Catalog, pair_id: str) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for state in chain.states(pair_id):
        edge = catalog.edges[state.edge_id]
        start_xy = edge.point_at(state.t_from)
        end_xy = edge.point_at(state.t_to)
        if not points or distance(points[-1], start_xy) > 1e-6:
            points.append(start_xy)
        points.append(end_xy)
    return points


def _shortkey_to_edge_id(shortkey: Any, catalog: Catalog) -> str:
    if isinstance(shortkey, tuple) and len(shortkey) == 2 and isinstance(shortkey[0], str):
        source, target = shortkey
        for edge in catalog.edges.values():
            if edge.source == source and edge.target == target:
                return edge.edge_id
        return f"{source}->{target}"
    return str(shortkey)


def _is_subsequence(expected: list[str], actual: list[str]) -> bool:
    cursor = 0
    for item in actual:
        if cursor < len(expected) and item == expected[cursor]:
            cursor += 1
    return cursor == len(expected)


def run_dense_pair(catalog: Catalog, chain: Chain, pair_id: str) -> dict[str, Any]:
    polyline_xy = pair_walk_polyline_xy(chain, catalog, pair_id)
    sampled_xy = sample_polyline(polyline_xy, step_m=1.0)
    path_yx = [to_library_yx(point) for point in sampled_xy]

    native_map = build_native_map(catalog)
    matcher = DistanceMatcher(
        native_map,
        max_dist_init=6.0,
        obs_noise=0.3,
        non_emitting_states=True,
        only_edges=True,
        avoid_goingback=False,
    )
    returned_path, last_idx = matcher.match(path_yx, unique=True)

    native_skeleton = [_shortkey_to_edge_id(key, catalog) for key in (returned_path or [])]
    lattice_skeleton = []
    pi_length = 0.0
    previous_pi = None
    state_rows = []
    for match in matcher.lattice_best or []:
        edge_m = match.edge_m
        edge_id = _shortkey_to_edge_id(match.shortkey, catalog) if edge_m.p2 is not None else f"NODE:{edge_m.l1}"
        lattice_skeleton.append(edge_id)
        pi = tuple(edge_m.pi) if edge_m.pi is not None else None
        if pi is not None:
            pi_xy = (pi[1], pi[0])
            if previous_pi is not None:
                pi_length += distance(previous_pi, pi_xy)
            previous_pi = pi_xy
        state_rows.append({
            "obs": match.obs,
            "obs_ne": match.obs_ne,
            "emitting": match.is_emitting(),
            "edge": edge_id,
            "ti": None if edge_m.ti is None else round(float(edge_m.ti), 4),
            "pi_yx": None if pi is None else [round(float(v), 4) for v in pi],
            "dist_obs": round(float(match.dist_obs), 4),
        })

    expected_skeleton = [state.edge_id for state in chain.states(pair_id)]
    declared_m = round(sum(state.step_length_m for state in chain.states(pair_id)), 6)
    return {
        "pair_id": pair_id,
        "native_matcher": "leuvenmapmatching.matcher.distance.DistanceMatcher",
        "settings": {
            "max_dist_init": 6.0, "obs_noise": 0.3, "non_emitting_states": True,
            "only_edges": True, "avoid_goingback": False, "dense_sample_step_m": 1.0,
        },
        "dense_observations": len(path_yx),
        "declared_chain_m": declared_m,
        "dense_polyline_m": round(polyline_length(sampled_xy), 6),
        "native_returned_node_path": native_skeleton,
        "native_lattice_edge_sequence": lattice_skeleton,
        "expected_canonical_skeleton": expected_skeleton,
        "skeleton_is_subsequence": _is_subsequence(expected_skeleton, native_skeleton),
        "native_pi_cumulative_m": round(pi_length, 4),
        "native_path_pred_distance_m": (
            round(matcher.path_pred_distance(), 4) if matcher.lattice_best else None
        ),
        "last_matched_index": last_idx,
        "native_states": state_rows,
    }


def run_sparse_original_trace(catalog: Catalog, chain: Chain) -> dict[str, Any]:
    observations = sorted(chain.observations.values(), key=lambda obs: obs.seq)
    path_yx = [to_library_yx(obs.xy) for obs in observations]
    native_map = build_native_map(catalog)
    matcher = DistanceMatcher(
        native_map,
        max_dist_init=3.0,
        obs_noise=2.0,
        obs_noise_ne=2.0,
        non_emitting_states=True,
        only_edges=True,
    )
    returned_path, last_idx = matcher.match(path_yx, unique=True)
    return {
        "observations_yx": [list(point) for point in path_yx],
        "native_returned_node_path": [_shortkey_to_edge_id(key, catalog) for key in (returned_path or [])],
        "native_lattice_edge_sequence": [
            _shortkey_to_edge_id(match.shortkey, catalog) if match.edge_m.p2 is not None
            else f"NODE:{match.edge_m.l1}"
            for match in (matcher.lattice_best or [])
        ],
        "last_matched_index": last_idx,
        "interpretation": (
            "仅用四个稀疏原观测重跑原生 HMM 时，同点起终的 P-01 会倾向零位移最短状态，"
            "不能复现普查冻结的 BC 绕行链；这正是题面声明 lattice_best 已选定、不换路线，"
            "并允许以同形本地替身核累计位置与顺序的原因。密集几何回放用于核验同一链形在原生匹配器下的顺序与累计位置。"
        ),
    }


def run_native_verification(chain: Chain, catalog: Catalog) -> dict[str, Any]:
    dense_checks = [run_dense_pair(catalog, chain, pair.pair_id) for pair in chain.pairs]
    sparse = run_sparse_original_trace(catalog, chain)
    all_skeleton_ok = all(check["skeleton_is_subsequence"] for check in dense_checks)
    cumulative_ok = all(
        abs(check["native_pi_cumulative_m"] - check["declared_chain_m"]) < 1.0
        for check in dense_checks
    )
    return {
        "library": "leuvenmapmatching (workspace snapshot, editable import)",
        "coordinate_convention": "prompt meter (x,y) converted to library (y,x); axis-aligned lengths invariant",
        "dense_pair_checks": dense_checks,
        "sparse_original_trace": sparse,
        "summary": {
            "all_skeleton_orders_confirmed": all_skeleton_ok,
            "all_native_pi_cumulative_within_1m": cumulative_ok,
        },
    }


def main() -> None:
    case_dir = REPO_ROOT / "census_case" / "GSB1109-PERSONAL-59986"
    out_dir = REPO_ROOT / "census_out"
    out_dir.mkdir(exist_ok=True)
    from .catalog import load_catalog
    from .chain import load_chain, load_observations

    catalog = load_catalog(case_dir / "map_catalog_v1.json")
    observations, pairs = load_observations(case_dir / "observations.json")
    chain = load_chain(case_dir / "lattice_best_census_v1.json", observations, pairs)
    report = run_native_verification(chain, catalog)
    (out_dir / "native_verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
