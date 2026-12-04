"""工单场景：赤道两站 A(0°E) / B(90°E)，目标图层取 A 的 ENU。

图结构（WGS84，1 m 量级增量；容差 0.05 m）：

  A 站链（锚点 a0）：
    a0 --e02--> a2 --e23--> a3
    a0 -> x1 的顺向增量按工单缺测（不建边），x1 成为孤点。
  B 站链（锚点 b0；b2 为下一绝对锚点）：
    b0 --e_b1(B 东向 1 m)--> b1 --e12(有签重测)--> b2
    b_abs1：B 站绝对 (1,0,0)，带 B 原点，与“纯增量向量”不是一回事。
  孤点补证：
    有签交叉重测 e_rx：x1 -> b2（B 系增量），b2 锚点反向连回孤点 x1；
    x1 --e_x1_34--> a4 --e45--> a5（补回孤点后可继续证明的后段）。
  换站冲突分量（仅牵涉 a2/a3，与 B 侧、外部区域不连通）：
    a3 --e_switch(换站边，B 东向 1 m，单独旋转方向正确)--> q
    a2 --e_loopback(A 系绕回路径，落点差 0.20 m)> q，超 0.05 m 容差。
  外部独立锚点区域：
    ext --e_ext--> ext2，无冲突分量牵连，照常出图。

两次复算：第一次全量（q 待核，其余照常出图）；第二次移除致冲突签单
T-LOOP 后重求（q 按换站边证实），旧版两条路径证据保留在 run1 JSON。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from engine import AbsolutePoint, Edge, RecheckEngine, Station

HERE = Path(__file__).resolve().parent
RUNS = HERE / "layer_runs"
TOLERANCE = 0.05  # 工单米制容差：5 cm

STATIONS = {
    "A": Station("A", lat=0.0, lon=0.0, alt=0.0),
    "B": Station("B", lat=0.0, lon=90.0, alt=0.0),
}


def build_graph() -> tuple[list[AbsolutePoint], list[Edge]]:
    points = [
        AbsolutePoint("a0", "A", (0.0, 0.0, 0.0), "T-ANCHOR-A"),
        AbsolutePoint("b0", "B", (0.0, 0.0, 0.0), "T-ANCHOR-B"),
        # B 站绝对 (1,0,0)：带 B 原点的绝对点，投到 A 图层在 9000 km 外
        AbsolutePoint("b_abs1", "B", (1.0, 0.0, 0.0), "T-ANCHOR-B1"),
        # 下一绝对锚点：与 b0->b1->b2 顺推链在容差内一致
        AbsolutePoint("b2", "B", (2.0, 0.0, 0.0), "T-ANCHOR-B2"),
        AbsolutePoint("ext", "A", (100.0, 0.0, 0.0), "T-ANCHOR-EXT"),
    ]

    edges = [
        # A 站顺向链（a0->x1 的顺向增量缺测，故意不建边）
        Edge("e02", "a0", "a2", "A", (2.0, 0.0, 0.0), "T-CHAIN-A"),
        Edge("e23", "a2", "a3", "A", (1.0, 0.0, 0.0), "T-CHAIN-A"),

        # B 站链：向东 1 m 增量，换在 A 图层必须旋转成 (0,0,-1)
        Edge("e_b1", "b0", "b1", "B", (1.0, 0.0, 0.0), "T-CHAIN-B"),
        Edge("e12", "b1", "b2", "B", (1.0, 0.0, 0.0), "T-RESURVEY", signed=True),

        # 有签交叉重测：原边方向 x1 -> b2；凭 b2 锚点反向连回孤点 x1
        Edge("e_rx", "x1", "b2", "B", (1.2, 0.0, 0.0), "T-RESURVEY", signed=True),
        # 孤点补回后的可证明后段（A 系局部增量）
        Edge("e_x1_34", "x1", "a4", "A", (0.0, 1.0, 0.0), "T-CHAIN-A"),
        Edge("e45", "a4", "a5", "A", (0.0, 1.0, 0.0), "T-CHAIN-A"),

        # 换站边：B 系东向 1 m，单独旋转方向正确（A 图层落点 (3,0,-1)）
        Edge("e_switch", "a3", "q", "B", (1.0, 0.0, 0.0), "T-SWITCH"),
        # 绕回同一点的另一条路径：A 系落点 (3,0,-0.8)，与换站边差 0.20 m
        Edge("e_loopback", "a2", "q", "A", (1.0, 0.0, -0.8), "T-LOOP"),

        # 外部独立锚点区域
        Edge("e_ext", "ext", "ext2", "A", (5.0, 0.0, 0.0), "T-EXT"),
    ]
    return points, edges


_ENGINE_EDGES: dict = {}


def serialize_result(result) -> dict:
    return {
        "target_station": result.target_station,
        "tolerance_m": result.tolerance,
        "excluded_tickets": sorted(result.excluded_tickets),
        "geometry_layer_ENU_A": {
            node: np.round(enu, 6).tolist()
            for node, enu in result.geometry_layer().items()
        },
        "pending_nodes": sorted(result.pending),
        "conflicts": [
            {
                "node": c.node,
                "gap_m": round(c.gap, 6),
                "tolerance_m": c.tolerance,
                "shortest_evidence": c.shortest_evidence(),
                "replay_loop": c.replay_loop(_ENGINE_EDGES),
            }
            for c in result.conflicts
        ],
    }


def main() -> None:
    RUNS.mkdir(exist_ok=True)
    points, edges = build_graph()
    _ENGINE_EDGES.update({e.edge_id: e for e in edges})

    print("=" * 78)
    print("第一次复算：全量")
    print("=" * 78)
    first = RecheckEngine(STATIONS, points, edges, "A", TOLERANCE).run()
    for node in sorted(set(first.proved) | set(first.pending)):
        print(first.provenance(node))
        print("-" * 78)
    for conflict in first.conflicts:
        print(conflict.shortest_evidence())
        print(conflict.replay_loop(_ENGINE_EDGES))
        print("-" * 78)
    print("交付几何图层节点:", sorted(first.geometry_layer()))
    (RUNS / "run1_full.json").write_text(
        json.dumps(serialize_result(first), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print()
    print("=" * 78)
    print("第二次复算：移除致冲突签单 T-LOOP 后重求（旧版证据保留 run1_full.json）")
    print("=" * 78)
    second = RecheckEngine(
        STATIONS, points, edges, "A", TOLERANCE, excluded_tickets=frozenset({"T-LOOP"})
    ).run()
    for node in sorted(set(second.proved) | set(second.pending)):
        print(second.provenance(node))
        print("-" * 78)
    for conflict in second.conflicts:
        print(conflict.shortest_evidence())
        print("-" * 78)
    print("交付几何图层节点:", sorted(second.geometry_layer()))
    (RUNS / "run2_drop_tloop.json").write_text(
        json.dumps(serialize_result(second), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
