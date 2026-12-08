# encoding: utf-8
"""
leuvenmapmatching.inspection.spatial
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Memory-frugal directed road map for the inspection scenario.

The benchmark map has about 100k directed edges and 5k observations.  The
library's :class:`~leuvenmapmatching.map.inmem.InMemMap` falls back to a
linear edge scan when no ``rtree`` package is installed, so this module
provides a small dependency-free grid index plus exact point-to-segment
projection.  It also builds the native ``InMemMap`` used for the
no-signature native matching call.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..map.inmem import InMemMap


@dataclass(frozen=True, slots=True)
class Edge:
    """A directed map edge with cached geometry."""

    edge_id: int
    u: int
    v: int
    x1: float
    y1: float
    x2: float
    y2: float
    length: float


def project_point_to_segment(px: float, py: float,
                             x1: float, y1: float, x2: float, y2: float
                             ) -> Tuple[float, float, float, float]:
    """Project ``(px, py)`` onto segment ``(x1,y1)-(x2,y2)``.

    :return: ``(distance, proj_x, proj_y, tau)`` where ``tau`` is the
        clamped position on the segment in ``[0, 1]``.
    """
    dx = x2 - x1
    dy = y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-18:
        return math.hypot(px - x1, py - y1), x1, y1, 0.0
    tau = ((px - x1) * dx + (py - y1) * dy) / seg_len_sq
    tau_clamped = 0.0 if tau < 0.0 else (1.0 if tau > 1.0 else tau)
    qx = x1 + tau_clamped * dx
    qy = y1 + tau_clamped * dy
    return math.hypot(px - qx, py - qy), qx, qy, tau_clamped


class InspectionMap:
    """Directed graph with a uniform grid edge index.

    Node ids are integers.  Both directions of a road are separate directed
    edges (as in the native map convention where ``add_edge(a, b)`` only
    registers the ``a -> b`` direction).
    """

    def __init__(self, name: str = "inspection-map", cell_size: float = 40.0):
        self.name = name
        self.cell_size = float(cell_size)
        self.node_xy: Dict[int, Tuple[float, float]] = {}
        self._coord_to_node: Dict[Tuple[float, float], int] = {}
        self.edges: List[Edge] = []
        self.out_adj: Dict[int, List[int]] = {}
        self.in_adj: Dict[int, List[int]] = {}
        self.pair_to_edge: Dict[Tuple[int, int], int] = {}
        self._grid: Dict[Tuple[int, int], List[int]] = {}
        self._grid_built = False

    # ------------------------------------------------------------------ build
    def node_at(self, x: float, y: float, node_id: Optional[int] = None) -> int:
        """Return an existing node at the rounded coordinate or create one.

        Junction points shared by several polylines (split/merge nodes) must
        reuse the same node id for graph connectivity.
        """
        key = (round(float(x), 3), round(float(y), 3))
        existing = self._coord_to_node.get(key)
        if existing is not None:
            return existing
        if node_id is None:
            node_id = (max(self.node_xy.keys()) + 1) if self.node_xy else 0
        while node_id in self.node_xy:
            node_id += 1
        self.add_node(node_id, float(x), float(y))
        self._coord_to_node[key] = node_id
        return node_id

    def add_node(self, node_id: int, x: float, y: float) -> None:
        self.node_xy[node_id] = (float(x), float(y))
        self.out_adj.setdefault(node_id, [])
        self.in_adj.setdefault(node_id, [])

    def add_edge(self, u: int, v: int, x1: Optional[float] = None,
                 y1: Optional[float] = None, x2: Optional[float] = None,
                 y2: Optional[float] = None) -> int:
        """Add a directed edge ``u -> v``.

        Geometry defaults to the stored node coordinates.  Returns the edge
        id (its index in :attr:`edges`).
        """
        if u not in self.node_xy or v not in self.node_xy:
            raise ValueError(f"Endpoints {u}->{v} must be added as nodes first")
        if x1 is None:
            x1, y1 = self.node_xy[u]
        if x2 is None:
            x2, y2 = self.node_xy[v]
        edge_id = len(self.edges)
        length = math.hypot(x2 - x1, y2 - y1)
        self.edges.append(Edge(edge_id, u, v, x1, y1, x2, y2, length))
        self.out_adj.setdefault(u, []).append(edge_id)
        self.in_adj.setdefault(v, []).append(edge_id)
        self.pair_to_edge[(u, v)] = edge_id
        self._grid_built = False
        return edge_id

    def add_bidirectional(self, u: int, v: int,
                          x1: Optional[float] = None, y1: Optional[float] = None,
                          x2: Optional[float] = None, y2: Optional[float] = None
                          ) -> Tuple[int, int]:
        """Add both directed edges of an undirected road segment."""
        forward = self.add_edge(u, v, x1, y1, x2, y2)
        reverse = self.add_edge(v, u, x2 if x2 is not None else self.node_xy[v][0],
                                y2 if y2 is not None else self.node_xy[v][1],
                                x1 if x1 is not None else self.node_xy[u][0],
                                y1 if y1 is not None else self.node_xy[u][1])
        return forward, reverse

    def build_index(self) -> None:
        """Register every edge in the uniform grid (idempotent)."""
        if self._grid_built:
            return
        cell = self.cell_size
        grid: Dict[Tuple[int, int], List[int]] = {}
        for edge in self.edges:
            ix0 = math.floor(min(edge.x1, edge.x2) / cell)
            ix1 = math.floor(max(edge.x1, edge.x2) / cell)
            iy0 = math.floor(min(edge.y1, edge.y2) / cell)
            iy1 = math.floor(max(edge.y1, edge.y2) / cell)
            for ix in range(ix0, ix1 + 1):
                for iy in range(iy0, iy1 + 1):
                    grid.setdefault((ix, iy), []).append(edge.edge_id)
        self._grid = grid
        self._grid_built = True

    # ----------------------------------------------------------------- query
    def node_xy_of(self, node_id: int) -> Coordinate:
        return self.node_xy[node_id]

    def edge_endpoint(self, edge_id: int, at_end: bool) -> Coordinate:
        edge = self.edges[edge_id]
        return (edge.x2, edge.y2) if at_end else (edge.x1, edge.y1)

    def is_connected(self, edge_a: int, edge_b: int) -> bool:
        """True if edge ``a`` ends at the start node of edge ``b``."""
        a = self.edges[edge_a]
        b = self.edges[edge_b]
        return a.v == b.u

    def is_same_road(self, edge_a: int, edge_b: int) -> bool:
        """Same directed edge or the exact reverse directed edge."""
        if edge_a == edge_b:
            return True
        a = self.edges[edge_a]
        b = self.edges[edge_b]
        return a.u == b.v and a.v == b.u

    def nearby_edges(self, x: float, y: float, radius: float,
                     max_candidates: Optional[int] = None
                     ) -> List[Tuple[float, int, float, float, float]]:
        """Return edges within ``radius`` of ``(x, y)``.

        :return: list of ``(distance, edge_id, proj_x, proj_y, tau)`` sorted
            by distance ascending.
        """
        self.build_index()
        cell = self.cell_size
        ix0 = math.floor((x - radius) / cell)
        ix1 = math.floor((x + radius) / cell)
        iy0 = math.floor((y - radius) / cell)
        iy1 = math.floor((y + radius) / cell)
        seen: set = set()
        results: List[Tuple[float, int, float, float, float]] = []
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for edge_id in self._grid.get((ix, iy), ()):  # type: ignore[union-attr]
                    if edge_id in seen:
                        continue
                    seen.add(edge_id)
                    edge = self.edges[edge_id]
                    dist, qx, qy, tau = project_point_to_segment(
                        x, y, edge.x1, edge.y1, edge.x2, edge.y2)
                    if dist <= radius:
                        results.append((dist, edge_id, qx, qy, tau))
        results.sort(key=lambda item: (item[0], item[1]))
        if max_candidates is not None and len(results) > max_candidates:
            results = results[:max_candidates]
        return results

    def edges_on_gate(self, gate_x: float, gate_y: float,
                      allowed_edge_ids: Sequence[int],
                      tolerance: float = 30.0) -> List[Tuple[float, int, float, float, float]]:
        """Project the gate position onto its declared allowed edges."""
        out: List[Tuple[float, int, float, float, float]] = []
        for edge_id in allowed_edge_ids:
            edge = self.edges[edge_id]
            dist, qx, qy, tau = project_point_to_segment(
                gate_x, gate_y, edge.x1, edge.y1, edge.x2, edge.y2)
            if dist <= tolerance:
                out.append((dist, edge_id, qx, qy, tau))
        out.sort(key=lambda item: (item[0], item[1]))
        return out

    # ------------------------------------------------------- native interop
    def to_native_map(self, name: Optional[str] = None) -> InMemMap:
        """Build a library :class:`InMemMap` (``use_latlon=False``) view.

        The native map stores locations as ``(y, x)`` for non-latlon maps;
        Euclidean scoring is coordinate-order invariant.
        """
        graph: Dict[int, Tuple[Tuple[float, float], List[int]]] = {}
        for node_id, (x, y) in self.node_xy.items():
            # InMemMap(use_latlon=False) expects locations as (y, x).
            neighbour_nodes = [self.edges[eid].v for eid in self.out_adj.get(node_id, [])]
            graph[node_id] = ((y, x), neighbour_nodes)
        native = InMemMap(name or (self.name + "-native"), use_latlon=False,
                          use_rtree=False, graph=graph)
        return native

    def stats(self) -> Dict[str, int]:
        return {"nodes": len(self.node_xy), "directed_edges": len(self.edges),
                "grid_cells": len(self._grid)}


class GridEdgeIndex:
    """Standalone grid index used by the scenario generator for route queries."""

    def __init__(self, cell_size: float = 50.0):
        self.cell_size = cell_size
        self.cells: Dict[Tuple[int, int], List[int]] = {}

    def register(self, edge_id: int, x1: float, y1: float, x2: float, y2: float) -> None:
        cell = self.cell_size
        for ix in range(math.floor(min(x1, x2) / cell), math.floor(max(x1, x2) / cell) + 1):
            for iy in range(math.floor(min(y1, y2) / cell), math.floor(max(y1, y2) / cell) + 1):
                self.cells.setdefault((ix, iy), []).append(edge_id)
