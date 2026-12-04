"""Load frozen lattice_best chains and validate cumulative positions/order."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .geometry import EPS, distance
from .model import Catalog, Chain, ChainIssue, ChainState, Observation, Pair


def load_observations(path: str | Path) -> tuple[dict[str, Observation], list[Pair]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    observations = {
        row["obs_id"]: Observation(
            obs_id=row["obs_id"],
            seq=int(row["seq"]),
            xy=(float(row["xy"][0]), float(row["xy"][1])),
            note=row.get("note", ""),
        )
        for row in raw["observations"]
    }
    pairs = [
        Pair(
            pair_id=row["pair_id"],
            from_obs=row["from_obs"],
            to_obs=row["to_obs"],
            title=row.get("title", ""),
            prompt_fact=row.get("prompt_fact", ""),
        )
        for row in raw["pairs"]
    ]
    return observations, pairs


def load_chain(path: str | Path,
               observations: Optional[dict[str, Observation]] = None,
               pairs: Optional[list[Pair]] = None) -> Chain:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return chain_from_dict(raw, observations=observations, pairs=pairs)


def chain_from_dict(raw: dict[str, Any],
                    observations: Optional[dict[str, Observation]] = None,
                    pairs: Optional[list[Pair]] = None) -> Chain:
    if observations is None:
        observations = {
            row["obs_id"]: Observation(
                obs_id=row["obs_id"],
                seq=int(row.get("seq", index)),
                xy=(float(row["xy"][0]), float(row["xy"][1])),
            )
            for index, row in enumerate(raw.get("observations", []))
        }
    if pairs is None:
        pairs = [
            Pair(
                pair_id=row["pair_id"],
                from_obs=row["from_obs"],
                to_obs=row["to_obs"],
                title=row.get("title", ""),
            )
            for row in raw.get("pairs", [])
        ]
    pairs_by_id = {pair.pair_id: pair for pair in pairs}
    states_by_pair: dict[str, list[ChainState]] = {}
    chain_pairs = raw.get("pairs", [])
    for pair_block in chain_pairs:
        pair_id = pair_block["pair_id"]
        if pair_id not in pairs_by_id:
            pairs.append(Pair(pair_id=pair_id, from_obs=pair_block.get("from_obs", ""),
                              to_obs=pair_block.get("to_obs", "")))
            pairs_by_id[pair_id] = pairs[-1]
        states = []
        for row in pair_block["states"]:
            states.append(ChainState(
                state_id=row["state_id"],
                pair_id=pair_id,
                obs_seq=int(row.get("obs_seq", 0)),
                obs_ne=int(row.get("obs_ne", 0)),
                is_emitting=bool(row.get("is_emitting", row.get("obs_ne", 0) == 0)),
                emitting_obs_id=row.get("emitting_obs_id"),
                role=row.get("role", ""),
                edge_id=row["edge"],
                t_from=float(row["t_from"]),
                t_to=float(row["t_to"]),
                prev_state=row.get("prev"),
            ))
        states_by_pair[pair_id] = states
    return Chain(
        case_id=raw.get("case_id", "unknown"),
        pairs=pairs,
        states_by_pair=states_by_pair,
        observations=observations,
        raw=raw,
    )


def chain_positions(chain: Chain, catalog: Catalog) -> list[dict[str, Any]]:
    """Cumulative arc positions of every state boundary along each pair route."""
    result = []
    for pair in chain.pairs:
        cursor = 0.0
        for state in chain.states(pair.pair_id):
            edge = catalog.edges[state.edge_id]
            start_xy = edge.point_at(state.t_from)
            end_xy = edge.point_at(state.t_to)
            result.append({
                "pair_id": pair.pair_id,
                "state_id": state.state_id,
                "edge": state.edge_id,
                "route_start_m": round(cursor, 9),
                "route_end_m": round(cursor + state.step_length_m, 9),
                "start_xy": [round(v, 6) for v in start_xy],
                "end_xy": [round(v, 6) for v in end_xy],
                "length_m": round(state.step_length_m, 9),
            })
            cursor += state.step_length_m
    return result


def _shortest_connector(catalog: Catalog, start_node: str, end_node: str) -> list[str]:
    """Directed graph shortest path of edge ids from ``start_node`` to ``end_node``.

    Returns edge ids in travel order; empty list when the nodes coincide;
    ``None``-ish via raise when unreachable (caller treats as unresolved gap).
    """
    adjacency: dict[str, list[tuple[str, str]]] = {}
    for edge_id, edge in catalog.edges.items():
        adjacency.setdefault(edge.source, []).append((edge.target, edge_id))
    queue: list[tuple[str, list[str]]] = [(start_node, [])]
    visited = {start_node}
    while queue:
        node, path = queue.pop(0)
        if node == end_node:
            return path
        for next_node, edge_id in adjacency.get(node, []):
            if next_node not in visited:
                visited.add(next_node)
                queue.append((next_node, path + [edge_id]))
    raise KeyError(f"No directed connector from {start_node} to {end_node}")


def validate_chain(chain: Chain, catalog: Catalog) -> tuple[list[ChainIssue], list[dict[str, Any]]]:
    """Validate observation anchors, emitting/non-emitting bookkeeping and connectivity.

    Returns issues and a per-gap list describing missing connector edges.
    """
    issues: list[ChainIssue] = []
    gaps: list[dict[str, Any]] = []
    obs_ids = set(chain.observations)

    for pair in chain.pairs:
        states = chain.states(pair.pair_id)
        if not states:
            issues.append(ChainIssue("error", "empty_pair", pair.pair_id,
                                     f"观测对 {pair.pair_id} 没有任何匹配状态"))
            continue

        pair_obs_ids = {pair.from_obs, pair.to_obs}
        for obs_id in pair_obs_ids:
            if obs_id not in chain.observations:
                issues.append(ChainIssue("error", "missing_observation", pair.pair_id,
                                         f"观测对引用了未登记的原观测编号 {obs_id}"))

        for index, state in enumerate(states):
            if state.edge_id not in catalog.edges:
                issues.append(ChainIssue("error", "unknown_edge", pair.pair_id,
                                         f"状态 {state.state_id} 引用地图档不存在的有向边 {state.edge_id}",
                                         {"state_id": state.state_id, "edge": state.edge_id}))
                continue
            edge = catalog.edges[state.edge_id]
            if state.t_from < -EPS or state.t_to > edge.length_m + EPS or state.t_to <= state.t_from:
                issues.append(ChainIssue("error", "bad_interval", pair.pair_id,
                                         f"状态 {state.state_id} 的遍历区间 [{state.t_from},{state.t_to}] "
                                         f"超出有向边 {state.edge_id} 长度 {edge.length_m}",
                                         {"state_id": state.state_id}))
            if state.is_emitting:
                obs_id = state.emitting_obs_id
                if obs_id is None or obs_id not in chain.observations:
                    issues.append(ChainIssue("error", "emitting_without_obs", pair.pair_id,
                                             f"发射状态 {state.state_id} 缺少合法原观测编号",
                                             {"state_id": state.state_id}))
                else:
                    obs_xy = chain.observations[obs_id].xy
                    anchor_offset = state.t_from if state.role.startswith("pair_start") else state.t_to
                    anchor_xy = edge.point_at(anchor_offset)
                    if distance(obs_xy, anchor_xy) > 1e-6:
                        issues.append(ChainIssue("error", "anchor_mismatch", pair.pair_id,
                                                 f"发射状态 {state.state_id} 的观测 {obs_id} 坐标 "
                                                 f"{obs_xy} 与链上锚点 {anchor_xy} 不一致",
                                                 {"obs_id": obs_id, "obs_xy": obs_xy,
                                                  "anchor_xy": anchor_xy}))
            else:
                if state.emitting_obs_id is not None:
                    issues.append(ChainIssue("warning", "ne_with_obs_id", pair.pair_id,
                                             f"非发射状态 {state.state_id} 携带了原观测编号 "
                                             f"{state.emitting_obs_id}；非发射节点不得登记为新原观测",
                                             {"state_id": state.state_id}))

        for prev_state, next_state in zip(states, states[1:]):
            if prev_state.edge_id not in catalog.edges or next_state.edge_id not in catalog.edges:
                continue
            prev_edge = catalog.edges[prev_state.edge_id]
            next_edge = catalog.edges[next_state.edge_id]
            end_xy = prev_edge.point_at(prev_state.t_to)
            start_xy = next_edge.point_at(next_state.t_from)
            if distance(end_xy, start_xy) > 1e-6:
                start_node = prev_edge.target
                end_node = next_edge.source
                missing_edges: list[str] = []
                unresolved = False
                try:
                    missing_edges = _shortest_connector(catalog, start_node, end_node)
                except KeyError:
                    unresolved = True
                gap = {
                    "pair_id": pair.pair_id,
                    "after_state": prev_state.state_id,
                    "before_state": next_state.state_id,
                    "gap_start_xy": [round(v, 6) for v in end_xy],
                    "gap_end_xy": [round(v, 6) for v in start_xy],
                    "from_node": start_node,
                    "to_node": end_node,
                    "missing_connector_edges": missing_edges,
                    "unresolved": unresolved,
                }
                gaps.append(gap)
                if missing_edges:
                    issues.append(ChainIssue(
                        "error", "broken_chain", pair.pair_id,
                        f"匹配链在 {prev_state.state_id}({prev_state.edge_id} 末端 {start_node}) 与 "
                        f"{next_state.state_id}({next_state.edge_id} 始端 {end_node}) 之间断开；"
                        f"缺少连接有向边 {missing_edges}",
                        gap))
                else:
                    issues.append(ChainIssue(
                        "error", "broken_chain_unresolved", pair.pair_id,
                        f"匹配链断开且地图档中找不到 {start_node}→{end_node} 的连接路径", gap))

        if len(states) >= 2:
            first = states[0]
            last = states[-1]
            if first.is_emitting and first.emitting_obs_id != pair.from_obs:
                issues.append(ChainIssue("warning", "pair_start_obs_mismatch", pair.pair_id,
                                         f"首状态发射观测 {first.emitting_obs_id} 与对端 {pair.from_obs} 不一致"))
            if last.is_emitting and last.emitting_obs_id != pair.to_obs:
                issues.append(ChainIssue("warning", "pair_end_obs_mismatch", pair.pair_id,
                                          f"末状态发射观测 {last.emitting_obs_id} 与对端 {pair.to_obs} 不一致"))

    registry_ids = set(chain.observations)
    chain_obs_ids = {state.emitting_obs_id for pair in chain.pairs
                     for state in chain.states(pair.pair_id) if state.is_emitting and state.emitting_obs_id}
    if chain_obs_ids - registry_ids:
        issues.append(ChainIssue("error", "unknown_chain_obs", "-",
                                 f"链上出现观测登记表之外的编号 {sorted(chain_obs_ids - registry_ids)}"))
    return issues, gaps
