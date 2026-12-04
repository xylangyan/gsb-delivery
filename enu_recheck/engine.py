"""多采集站轨迹拼接到同一 ENU 图层的 ECEF 复核引擎。

规则（按工单）：

* 绝对点带各自采集站原点，先转 ECEF，再统一投到目标站 ENU 图层。
* 有向边的增量只表达采集当时该站局部方向，必须经 pymap3d 旋转换算到
  ECEF；换站边不得把源站增量直接当作目标站坐标。
* 沿已知原边允许反向补证（边可正向、反向各用一次，证据里如实标注）；
  有签交叉重测的逆向来源单独标注。
* 同一节点出现多个来源时，按工单米制容差对 *实际 ECEF 位置* 核差；
  互相不相容的节点冻结为待核，不按路径早晚擅自取舍，也不得再作为
  其他节点的证明基座（不动点冻结，防止矛盾扩散到无关分量）。
* 只有在绝对坐标下被证实（锚点本身，或与已证实点容差相容）的节点
  才交几何图层；只被冲突分量引用的外部独立锚点区域照常出图。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pymap3d as pm


# --------------------------------------------------------------------------- #
# 基础数据
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Station:
    name: str
    lat: float
    lon: float
    alt: float = 0.0

    def enu_basis(self) -> np.ndarray:
        """行向量为该站 ENU 三轴的 ECEF 单位向量（按站缓存，签单变动不重算）。"""
        if not hasattr(self, "_basis_cache"):
            rows = [
                pm.enu2ecefv(a, b, c, self.lat, self.lon, deg=True)
                for a, b, c in ((1, 0, 0), (0, 1, 0), (0, 0, 1))
            ]
            object.__setattr__(self, "_basis_cache", np.asarray(rows, dtype=float))
        return self._basis_cache


@dataclass(frozen=True)
class AbsolutePoint:
    node: str
    station: str
    enu: tuple[float, float, float]
    ticket: str

    def ecef(self, stations: dict[str, Station]) -> np.ndarray:
        st = stations[self.station]
        return np.asarray(
            pm.enu2ecef(*self.enu, st.lat, st.lon, st.alt, deg=True), dtype=float
        )


@dataclass(frozen=True)
class Edge:
    """有向原边：src -> dst，增量 (e,n,u) 属于 edge_station 当时的局部方向。

    signed=True 表示有签交叉重测，逆向使用时证据中单独标注来源。
    """

    edge_id: str
    src: str
    dst: str
    station: str
    enu: tuple[float, float, float]
    ticket: str
    signed: bool = False

    def ecef_vector(self, stations: dict[str, Station]) -> np.ndarray:
        st = stations[self.station]
        return np.asarray(pm.enu2ecefv(*self.enu, st.lat, st.lon, deg=True), dtype=float)


# --------------------------------------------------------------------------- #
# 证据链
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TraceStep:
    kind: str  # "anchor" | "edge_fwd" | "edge_rev"
    ref: str
    station: str
    ticket: str
    note: str = ""


@dataclass(frozen=True)
class Trace:
    node: str
    ecef: np.ndarray
    steps: tuple[TraceStep, ...]

    def chain_text(self) -> str:
        bits = []
        for step in self.steps:
            if step.kind == "anchor":
                bits.append(f"{step.ref}(绝对锚点/{step.station})")
            elif step.kind == "edge_fwd":
                bits.append(f"--{step.ref}[正向/{step.station}]-->")
            else:
                bits.append(f"--{step.ref}[逆向/{step.station}/{step.note}]-->")
        return " ".join(bits) + f" => {self.node}"

    def edge_ids(self) -> tuple[str, ...]:
        return tuple(s.ref for s in self.steps if s.kind != "anchor")

    def node_path(self, edges: dict[str, Edge]) -> list[str]:
        """证据链经过的节点序列（含锚点与终点）。"""
        path = [self.steps[0].ref]
        for step in self.steps[1:]:
            edge = edges[step.ref]
            path.append(edge.dst if step.kind == "edge_fwd" else edge.src)
        return path


# --------------------------------------------------------------------------- #
# 复核结果
# --------------------------------------------------------------------------- #


@dataclass
class Component:
    node: str
    ecef: np.ndarray
    trace: Trace
    tickets: frozenset[str]
    status: str  # "proved" | "pending"


@dataclass
class Conflict:
    node: str
    gap: float
    tolerance: float
    components: tuple[Component, ...]

    def shortest_evidence(self) -> str:
        ordered = sorted(self.components, key=lambda c: len(c.trace.steps))
        lines = [
            f"节点 {self.node} 矛盾：ECEF 实测落差 {self.gap:.6f} m > 容差 "
            f"{self.tolerance:.3f} m，最短两条证据链："
        ]
        for comp in ordered[:2]:
            lines.append(
                f"  - 位置 {np.round(comp.ecef, 4)} 签单 {sorted(comp.tickets)} "
                f"链长 {len(comp.trace.steps)}: {comp.trace.chain_text()}"
            )
        return "\n".join(lines)

    def replay_loop(self, edges: dict[str, Edge]) -> str:
        """沿两条证据链回放成闭合环：锚1 -> 矛盾节点 -> 退回锚2，再闭合。"""
        first, second = self.components[0], self.components[1]
        path1 = first.trace.node_path(edges)
        path2 = second.trace.node_path(edges)
        walk = path1 + list(reversed(path2[:-1]))
        anchor1, anchor2 = path1[0], path2[0]
        if anchor1 != anchor2:
            walk.append(anchor1)
            closure_note = "两锚点为不同绝对点，末段由 ECEF 绝对坐标闭合"
        else:
            closure_note = "回到出发锚点，边链闭合"
        closure = float(np.linalg.norm(first.ecef - second.ecef))
        return (
            "可回放闭合环: "
            + " -> ".join(walk)
            + f"（{closure_note}），闭合差 {closure:.6f} m（容差 {self.tolerance:.3f} m）"
        )


@dataclass
class RecheckResult:
    target_station: str
    tolerance: float
    layer_enu: dict[str, np.ndarray]
    proved: dict[str, Component]
    pending: dict[str, list[Component]]
    conflicts: list[Conflict]
    excluded_tickets: frozenset[str]

    def geometry_layer(self) -> dict[str, np.ndarray]:
        """只交付在同一绝对坐标下证实的节点。"""
        return {node: self.layer_enu[node] for node in sorted(self.proved)}

    def provenance(self, node: str) -> str:
        if node in self.proved:
            comp = self.proved[node]
            lines = [
                f"[已证实] {node} 图层 ENU={np.round(self.layer_enu[node], 6)}",
                f"  实际站/锚: {comp.trace.steps[0].station}",
                f"  证据链: {comp.trace.chain_text()}",
                f"  原有向边: {list(comp.trace.edge_ids())}",
                f"  逆向来源: {[s.ref for s in comp.trace.steps if s.kind == 'edge_rev']}",
                f"  签单: {sorted(comp.tickets)}",
            ]
            return "\n".join(lines)
        comps = self.pending.get(node, ())
        lines = [f"[待核] {node} 存在 {len(comps)} 个分量（容差不相容，冻结，不作证明基座）:"]
        for comp in comps:
            lines.append(
                f"  位置 {np.round(comp.ecef, 4)} 签单 {sorted(comp.tickets)}: "
                f"{comp.trace.chain_text()}"
            )
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 复核引擎
# --------------------------------------------------------------------------- #


class RecheckEngine:
    def __init__(
        self,
        stations: dict[str, Station],
        points: list[AbsolutePoint],
        edges: list[Edge],
        target_station: str,
        tolerance: float,
        excluded_tickets: frozenset[str] = frozenset(),
    ):
        self.stations = stations
        self.target = stations[target_station]
        self.tolerance = tolerance
        self.excluded = set(excluded_tickets)
        self.points = [p for p in points if p.ticket not in self.excluded]
        self.edges = [e for e in edges if e.ticket not in self.excluded]

    # ----- 几何换算 ----------------------------------------------------- #

    def _to_layer_enu(self, ecef: np.ndarray) -> np.ndarray:
        return np.asarray(
            pm.ecef2enu(*ecef, self.target.lat, self.target.lon, self.target.alt, deg=True),
            dtype=float,
        )

    def _edge_deltas(self, edge: Edge) -> dict[str, np.ndarray]:
        vec = edge.ecef_vector(self.stations)
        return {edge.dst: vec, edge.src: -vec}

    # ----- 容差聚类 ----------------------------------------------------- #

    @staticmethod
    def _cluster(traces: list[Trace], tolerance: float) -> list[list[Trace]]:
        clusters: list[list[Trace]] = []
        for trace in traces:
            for cluster in clusters:
                if np.linalg.norm(trace.ecef - cluster[0].ecef) <= tolerance:
                    cluster.append(trace)
                    break
            else:
                clusters.append([trace])
        return clusters

    def _adjacency(self) -> dict[str, list[tuple[str, str, Edge, str]]]:
        adjacency: dict[str, list[tuple[str, str, Edge, str]]] = {}
        for edge in self.edges:
            adjacency.setdefault(edge.src, []).append(
                ("edge_fwd", edge.dst, edge, "")
            )
            note = "有签交叉重测" if edge.signed else "原边反向补证"
            adjacency.setdefault(edge.dst, []).append(
                ("edge_rev", edge.src, edge, note)
            )
        return adjacency

    def _incoming_observations(self, node: str) -> int:
        """直接射入该节点的观测数：正向终点边 + 有签边反向重测。"""
        forward = sum(1 for edge in self.edges if edge.dst == node)
        reverse = sum(
            1 for edge in self.edges if edge.signed and edge.src == node
        )
        return forward + reverse

    def _enumerate(self, blocked: set[str]) -> dict[str, list[Trace]]:
        """锚点引导 BFS；blocked 节点整体移出图，不能作证明基座。"""
        adjacency = self._adjacency()
        candidates: dict[str, list[Trace]] = {}
        queue: list[Trace] = []
        for point in self.points:
            if point.node in blocked:
                continue
            step = TraceStep("anchor", point.node, point.station, point.ticket)
            trace = Trace(point.node, point.ecef(self.stations), (step,))
            candidates.setdefault(point.node, []).append(trace)
            queue.append(trace)

        while queue:
            current = queue.pop(0)
            for kind, next_node, edge, note in adjacency.get(current.node, ()):
                if next_node in blocked or edge.edge_id in current.edge_ids():
                    continue
                next_ecef = current.ecef + self._edge_deltas(edge)[next_node]
                step = TraceStep(kind, edge.edge_id, edge.station, edge.ticket, note)
                trace = Trace(next_node, next_ecef, current.steps + (step,))
                bucket = candidates.setdefault(next_node, [])
                if any(
                    t.edge_ids() == trace.edge_ids()
                    and np.allclose(t.ecef, trace.ecef, atol=1e-9)
                    for t in bucket
                ):
                    continue
                bucket.append(trace)
                queue.append(trace)
        return candidates

    # ----- 硬冲突冻结 + 出图判定 ---------------------------------------- #

    def run(self) -> RecheckResult:
        blocked: set[str] = set()
        captured_conflicts: dict[str, tuple[dict[str, list[Trace]], list[Trace]]] = {}

        while True:
            candidates = self._enumerate(blocked)
            multi = {
                node: traces
                for node, traces in candidates.items()
                if len(self._cluster(traces, self.tolerance)) > 1
            }
            if not multi:
                break
            # 硬冲突：多条直接观测射入同一节点且 ECEF 不相容，必须冻结；
            # 仅经冲突点反向污染的节点（单观测）会在剪枝后自动恢复证实。
            hard = [
                node for node in multi if self._incoming_observations(node) >= 2
            ] or list(multi)
            for node in hard:
                captured_conflicts[node] = (candidates, multi[node])
                blocked.add(node)

        final_candidates = self._enumerate(blocked)

        proved_comp: dict[str, Component] = {}
        pending: dict[str, list[Component]] = {}
        conflict_objs: list[Conflict] = []
        layer_enu: dict[str, np.ndarray] = {}

        for node, traces in sorted(final_candidates.items()):
            best = min(traces, key=lambda t: len(t.steps))
            components = [
                Component(
                    node=node,
                    ecef=trace.ecef,
                    trace=trace,
                    tickets=frozenset(s.ticket for s in trace.steps),
                    status="proved",
                )
                for trace in traces
            ]
            proved_comp[node] = next(c for c in components if c.trace is best)
            layer_enu[node] = self._to_layer_enu(best.ecef)

        for node, (_, conflict_traces) in sorted(captured_conflicts.items()):
            components = [
                Component(
                    node=node,
                    ecef=trace.ecef,
                    trace=trace,
                    tickets=frozenset(s.ticket for s in trace.steps),
                    status="pending",
                )
                for trace in conflict_traces
            ]
            clusters = self._cluster(conflict_traces, self.tolerance)
            reps = sorted(
                (clusters[0][0], clusters[1][0]), key=lambda t: len(t.steps)
            )
            rep_comps = [
                next(c for c in components if c.trace is trace) for trace in reps
            ]
            gap = float(np.linalg.norm(reps[0].ecef - reps[1].ecef))
            conflict_objs.append(
                Conflict(node, gap, self.tolerance, tuple(rep_comps))
            )
            pending[node] = components

        return RecheckResult(
            target_station=self.target.name,
            tolerance=self.tolerance,
            layer_enu=layer_enu,
            proved=proved_comp,
            pending=pending,
            conflicts=conflict_objs,
            excluded_tickets=frozenset(self.excluded),
        )
