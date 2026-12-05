"""Original-map angular occlusion sign-off for survey rays.

This module is an additive companion to :mod:`pyvisgraph.vis_graph`.  The
ordinary visibility graph and shortest-path queries keep working exactly as
before; this module only produces archival evidence for survey lines.

Model
-----
The station stands at ``origin`` (default ``(0, 0)``).  Every survey ray in
the positive-x half-plane that can be written with a finite slope ``m`` is::

    R_m(t) = origin + t * (1, m),  t >= 0

so a direction is identified by the exact rational slope ``m = dy / dx``.
Only simple polygons lying strictly on the positive-x side of the origin are
supported (every original vertex has ``x > origin.x``); polygon boundaries do
not intersect each other.

For every approved slope window ``[m_lo, m_hi]`` the table is built from the
*actual turning directions* of the original contours: the slope of the ray
through every original vertex is an event.  Between two consecutive events the
first-hit original edge is stable, so the table never walks a grid of decimal
slopes.  Event slopes themselves are checked with the real ray/edge geometry:
a ray through a corner reports every original edge incident to that first
contact point (two edges for a corner), and a ray collinear with an original
edge reports the radial overlap starting at the nearer endpoint.

All geometry is evaluated with :class:`fractions.Fraction`, so boundary slopes
such as ``0``, ``1/4``, ``1/2`` or ``3/4`` are decided exactly.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from pyvisgraph.graph import Edge, Graph, Point

Number = Union[int, float, str, Fraction]
PointLike = Union[Point, Sequence[Number]]
PolygonLike = Sequence[PointLike]

__all__ = [
    "MapCoord",
    "MapEdge",
    "Contour",
    "ContactEvidence",
    "RayVerdict",
    "BoundaryRow",
    "BandRow",
    "ArchiveRange",
    "OcclusionSignoff",
    "OcclusionTable",
    "build_occlusion_table",
    "build_signoff_table",
    "certify_occlusion",
    "ray_first_contact",
    "polygons_from_graph",
    "load_map_file",
]


# ---------------------------------------------------------------------------
# Exact number / coordinate helpers
# ---------------------------------------------------------------------------

def as_fraction(value: Number) -> Fraction:
    """Convert a coordinate/slope to an exact :class:`Fraction`.

    Integers and :class:`Fraction` pass through; strings such as ``"1/2"``
    or ``"0.5"`` are parsed exactly; floats are converted to their exact
    binary rational value (the true geometry of the supplied number).
    """
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value)
    if isinstance(value, str):
        return Fraction(value.strip())
    if hasattr(value, "as_integer_ratio"):
        return Fraction(*value.as_integer_ratio())
    return Fraction(value)


def _coord_pair(point: PointLike) -> Tuple[Fraction, Fraction]:
    if isinstance(point, Point):
        return as_fraction(point.x), as_fraction(point.y)
    if isinstance(point, (tuple, list)) and len(point) == 2:
        return as_fraction(point[0]), as_fraction(point[1])
    raise TypeError("point must be a pyvisgraph.Point or a (x, y) pair, "
                    "got %r" % (point,))


def _is_point_like(obj: Any) -> bool:
    if isinstance(obj, Point):
        return True
    if isinstance(obj, (tuple, list)) and len(obj) == 2:
        return all(isinstance(v, (int, float, str, Fraction)) for v in obj)
    return False


# ---------------------------------------------------------------------------
# Evidence data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MapCoord:
    """An exact map coordinate."""
    x: Fraction
    y: Fraction

    def pair(self) -> Tuple[Fraction, Fraction]:
        return self.x, self.y

    def float_pair(self) -> Tuple[float, float]:
        return float(self.x), float(self.y)

    def archive(self) -> List[str]:
        return [str(self.x), str(self.y)]


@dataclass(frozen=True)
class MapEdge:
    """One original edge with its stable identity inside a contour."""
    contour_id: int
    contour_name: str
    edge_id: int
    p1: MapCoord
    p2: MapCoord
    role: str = "edge"
    original: Optional[Edge] = field(default=None, compare=False, repr=False)

    @property
    def key(self) -> Tuple[int, int]:
        return self.contour_id, self.edge_id

    def label(self) -> str:
        return "%s.%s#%d" % (self.contour_name, self.role, self.edge_id)

    def archive(self) -> Dict[str, Any]:
        return {
            "contour_id": self.contour_id,
            "contour_name": self.contour_name,
            "edge_id": self.edge_id,
            "role": self.role,
            "label": self.label(),
            "p1": self.p1.archive(),
            "p2": self.p2.archive(),
        }


@dataclass
class Contour:
    """An original simple polygon (contour) with ordered vertices/edges."""
    contour_id: int
    name: str
    vertices: List[MapCoord]
    edges: List[MapEdge]

    def vertex_slope(self, index: int, origin: MapCoord) -> Fraction:
        v = self.vertices[index]
        dx = v.x - origin.x
        dy = v.y - origin.y
        return dy / dx


@dataclass(frozen=True)
class ContactEvidence:
    """Evidence that one original edge is touched by a ray at one point."""
    slope: Fraction
    t: Fraction
    point: MapCoord
    edge: MapEdge
    endpoint: Optional[int] = None  # 0 -> p1, 1 -> p2, None -> interior
    overlapping: bool = False       # ray lies along this original edge

    @property
    def key(self) -> Tuple[int, int]:
        return self.edge.key

    def archive(self) -> Dict[str, Any]:
        return {
            "slope": str(self.slope),
            "t_x": str(self.t),
            "point": self.point.archive(),
            "contour_id": self.edge.contour_id,
            "contour_name": self.edge.contour_name,
            "edge_id": self.edge.edge_id,
            "edge_role": self.edge.role,
            "edge_label": self.edge.label(),
            "edge_p1": self.edge.p1.archive(),
            "edge_p2": self.edge.p2.archive(),
            "at_endpoint": self.endpoint,
            "overlapping_edge": self.overlapping,
        }


@dataclass
class RayVerdict:
    """Exact real-geometry intersection result for one ray slope."""
    slope: Fraction
    first_t: Optional[Fraction]
    first: List[ContactEvidence]
    contacts: List[ContactEvidence]

    @property
    def blocked(self) -> bool:
        return bool(self.first)

    @property
    def first_keys(self) -> List[Tuple[int, int]]:
        return [c.key for c in self.first]

    @property
    def first_contour_ids(self) -> List[int]:
        seen = []
        for c in self.first:
            if c.edge.contour_id not in seen:
                seen.append(c.edge.contour_id)
        return seen

    def archive(self) -> Dict[str, Any]:
        return {
            "slope": str(self.slope),
            "blocked": self.blocked,
            "first_t_x": str(self.first_t) if self.first_t is not None else None,
            "first": [c.archive() for c in self.first],
            "all_contacts": [c.archive() for c in self.contacts],
        }

    def signature_archive(self) -> Dict[str, Any]:
        """First-hit evidence only (no later contacts along the ray)."""
        return {
            "slope": str(self.slope),
            "blocked": self.blocked,
            "first_t_x": str(self.first_t) if self.first_t is not None else None,
            "first": [c.archive() for c in self.first],
        }


@dataclass
class BoundaryRow:
    """A table row at an actual turning direction / window endpoint."""
    slope: Fraction
    is_window_start: bool
    is_window_end: bool
    vertex_directions: List[Dict[str, Any]]
    verdict: RayVerdict

    def archive(self) -> Dict[str, Any]:
        return {
            "slope": str(self.slope),
            "kind": ("window_start" if self.is_window_start else "")
                    + ("+window_end" if self.is_window_end else "")
                    + ("+vertex" if self.vertex_directions else ""),
            "vertex_directions": self.vertex_directions,
            "verdict": self.verdict.archive(),
        }

    def signature_archive(self) -> Dict[str, Any]:
        return {
            "slope": str(self.slope),
            "is_window_start": self.is_window_start,
            "is_window_end": self.is_window_end,
            "vertex_directions": self.vertex_directions,
            "verdict": self.verdict.signature_archive(),
        }


@dataclass
class BandRow:
    """A table row for the open slope cell between two event directions."""
    m_lo: Fraction
    m_hi: Fraction
    midpoint: Fraction
    verdict: RayVerdict

    def archive(self) -> Dict[str, Any]:
        return {
            "m_lo": str(self.m_lo),
            "m_hi": str(self.m_hi),
            "open_interval": True,
            "representative_slope": str(self.midpoint),
            "verdict": self.verdict.archive(),
        }


@dataclass
class ArchiveRange:
    """A maximal archival segment with a stable first-hit edge regime.

    ``lo_closed``/``hi_closed`` state whether the endpoint slope itself is
    signed off under this range's first-hit regime.  At a corner the exact
    endpoint verdict may cite two original edges; that verdict is kept on
    ``lo_boundary``/``hi_boundary`` and may be shared by two adjacent ranges
    when the first-hit edge switches at the corner.
    """
    index: int
    status: str  # "occluded" or "clear"
    m_lo: Fraction
    m_hi: Fraction
    lo_closed: bool
    hi_closed: bool
    contour_id: Optional[int]
    contour_name: Optional[str]
    edge_id: Optional[int]
    edge_label: Optional[str]
    representative: RayVerdict
    lo_boundary: Optional[BoundaryRow]
    hi_boundary: Optional[BoundaryRow]

    @property
    def is_clear(self) -> bool:
        return self.status == "clear"

    def slope_notation(self) -> str:
        left = "[" if self.lo_closed else "("
        right = "]" if self.hi_closed else ")"
        return "%s%s, %s%s" % (left, _fmt_m(self.m_lo), _fmt_m(self.m_hi), right)

    def archive(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "status": self.status,
            "interval": self.slope_notation(),
            "m_lo": str(self.m_lo),
            "m_hi": str(self.m_hi),
            "lo_closed": self.lo_closed,
            "hi_closed": self.hi_closed,
            "contour_id": self.contour_id,
            "contour_name": self.contour_name,
            "first_edge_id": self.edge_id,
            "first_edge_label": self.edge_label,
            "representative_check": self.representative.signature_archive(),
            "lo_boundary": self.lo_boundary.signature_archive() if self.lo_boundary else None,
            "hi_boundary": self.hi_boundary.signature_archive() if self.hi_boundary else None,
        }


def _fmt_m(m: Fraction) -> str:
    """Human-friendly exact slope: integers without denominator."""
    if m.denominator == 1:
        return str(m.numerator)
    return "%d/%d" % (m.numerator, m.denominator)


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def polygons_from_graph(graph: Graph) -> List[List[Point]]:
    """Reconstruct ordered polygon rings from a pyvisgraph :class:`Graph`.

    ``Graph.polygons`` maps polygon id to the set of original obstacle edges.
    The rings are walked through incident edges so the returned polygons are
    again in vertex order and can be fed to :class:`OcclusionSignoff`.
    """
    polygons: List[List[Point]] = []
    for pid in sorted(graph.polygons.keys()):
        ring_edges = list(graph.polygons[pid])
        if len(ring_edges) < 3:
            continue
        adjacency: Dict[Point, List[Edge]] = {}
        for edge in ring_edges:
            adjacency.setdefault(edge.p1, []).append(edge)
            adjacency.setdefault(edge.p2, []).append(edge)
        first_edge = ring_edges[0]
        start = first_edge.p1
        ring: List[Point] = [start, first_edge.get_adjacent(start)]
        previous = first_edge
        current = ring[1]
        for _ in range(len(ring_edges) + 1):
            choices = [e for e in adjacency.get(current, []) if e is not previous]
            if not choices:
                break
            edge = choices[0]
            nxt = edge.get_adjacent(current)
            if nxt == start:
                break
            ring.append(nxt)
            previous = edge
            current = nxt
        polygons.append(ring)
    return polygons


def _normalize_polygons(
    polygons: Union[Graph, PolygonLike],
    contour_names: Optional[Sequence[str]] = None,
) -> Tuple[List[List[MapCoord]], List[str]]:
    if isinstance(polygons, Graph):
        polygons = polygons_from_graph(polygons)

    # A single flat polygon (list of points) is accepted as a convenience.
    if isinstance(polygons, (list, tuple)) and len(polygons) > 0 and _is_point_like(polygons[0]):
        polygons = [list(polygons)]  # type: ignore[arg-type]

    normalized: List[List[MapCoord]] = []
    names: List[str] = []
    for cid, polygon in enumerate(polygons):
        if not isinstance(polygon, (list, tuple)):
            raise TypeError("each contour must be a list of points")
        coords = [_coord_pair(p) for p in polygon]
        if len(coords) > 1 and coords[0] == coords[-1]:
            coords = coords[:-1]  # tolerate an explicit closing duplicate
        if len(coords) < 3:
            raise ValueError("contour %d must have at least 3 vertices" % cid)
        if len(set(coords)) != len(coords):
            # Repeated non-closing vertices would make the ring degenerate.
            seen = set()
            for c in coords:
                if c in seen:
                    raise ValueError("contour %d has repeated vertices" % cid)
                seen.add(c)
        normalized.append([MapCoord(x, y) for x, y in coords])
        if contour_names is not None:
            try:
                names.append(str(contour_names[cid]))
            except IndexError:
                names.append("P%d" % cid)
        else:
            names.append("P%d" % cid)
    if not normalized:
        raise ValueError("at least one polygon is required")
    return normalized, names


def _edge_role(
    p1: MapCoord, p2: MapCoord,
    min_x: Fraction, max_x: Fraction, min_y: Fraction, max_y: Fraction,
) -> str:
    """Tag axis-aligned rectangle edges with bottom/top/left/right roles."""
    if p1.y == p2.y:
        if p1.y == min_y and min_y != max_y:
            return "bottom"
        if p1.y == max_y and min_y != max_y:
            return "top"
        return "horizontal"
    if p1.x == p2.x:
        if p1.x == min_x and min_x != max_x:
            return "left"
        if p1.x == max_x and min_x != max_x:
            return "right"
        return "vertical"
    return "edge"


# ---------------------------------------------------------------------------
# Exact ray / original-edge geometry
# ---------------------------------------------------------------------------

def ray_edge_contact(
    slope: Fraction,
    origin: MapCoord,
    edge: MapEdge,
) -> Optional[ContactEvidence]:
    """Return the first ray/edge contact for one original edge.

    The ray is ``origin + t*(1, slope)`` with ``t >= 0`` (``t`` is the
    delta-x parameter, which orders contacts along the positive-x ray).
    Returns ``None`` when the ray does not meet the segment.  When the ray is
    collinear with the edge (an original radial edge), the nearer endpoint is
    reported with ``overlapping_edge=True``.
    """
    ax = edge.p1.x - origin.x
    ay = edge.p1.y - origin.y
    bx = edge.p2.x - origin.x
    by = edge.p2.y - origin.y
    dx = bx - ax
    dy = by - ay
    m = slope

    denom = dy - m * dx  # cross(edge direction, ray direction (1, m))

    if denom != 0:
        # Solve A + u*(B-A) = (t, m*t) in origin-relative coordinates.
        u_num = m * ax - ay
        u = u_num / denom
        t = (ax * dy - ay * dx) / denom
        if u < 0 or u > 1 or t < 0:
            return None
        if u == 0:
            endpoint = 0
            point = edge.p1
        elif u == 1:
            endpoint = 1
            point = edge.p2
        else:
            endpoint = None
            tx = origin.x + t
            ty = origin.y + m * t
            point = MapCoord(tx, ty)
        return ContactEvidence(
            slope=m, t=t, point=point, edge=edge,
            endpoint=endpoint, overlapping=False,
        )

    # Ray direction is parallel to the edge.  A parallel edge only meets the
    # ray if its supporting line passes through the origin.
    if ax * dy - ay * dx != 0:  # cross(A, B-A) != 0  -> distinct parallel line
        return None
    # Collinear supporting line.  The input contract guarantees both edge
    # endpoints are on the positive-x side, so the radial overlap starts at
    # the endpoint with the smaller delta-x (the first actual contact).
    if ax <= bx:
        t = ax
        point = edge.p1
        endpoint = 0
    else:
        t = bx
        point = edge.p2
        endpoint = 1
    if t < 0:
        return None
    return ContactEvidence(
        slope=m, t=t, point=point, edge=edge,
        endpoint=endpoint, overlapping=True,
    )


def trace_ray(
    slope: Number,
    contours: Sequence[Contour],
    origin: MapCoord,
) -> RayVerdict:
    """Intersect one exact slope ray with every original edge.

    Contacts are sorted by their along-ray parameter ``t``.  ``first``
    contains every original edge attaining the minimum ``t`` -- a corner
    contact therefore carries both incident edges as evidence.
    """
    m = as_fraction(slope)
    contacts: List[ContactEvidence] = []
    for contour in contours:
        edge_spans = getattr(contour, "_slope_spans", None)
        for edge in contour.edges:
            # Cheap exact interval pruning: a ray can only meet an edge when
            # its slope lies between the two endpoint direction slopes.
            span = edge_spans.get(edge.key) if edge_spans is not None else None
            if span is not None and not (span[0] <= m <= span[1]):
                continue
            contact = ray_edge_contact(m, origin, edge)
            if contact is not None:
                contacts.append(contact)
    contacts.sort(key=lambda c: (c.t, c.edge.contour_id, c.edge.edge_id))
    if contacts:
        first_t = contacts[0].t
        first = [c for c in contacts if c.t == first_t]
    else:
        first_t = None
        first = []
    return RayVerdict(slope=m, first_t=first_t, first=first, contacts=contacts)


def ray_first_contact(
    polygons: Union[Graph, PolygonLike],
    slope: Number,
    origin: PointLike = (0, 0),
    contour_names: Optional[Sequence[str]] = None,
) -> RayVerdict:
    """Convenience: exact first-contact verdict for a single ray."""
    coords, names = _normalize_polygons(polygons, contour_names)
    origin_coord = MapCoord(*_coord_pair(origin))
    contours = [_build_contour(cid, name, verts)
                for cid, (name, verts) in enumerate(zip(names, coords))]
    return trace_ray(slope, contours, origin_coord)


def _build_contour(cid: int, name: str, vertices: List[MapCoord]) -> Contour:
    xs = [v.x for v in vertices]
    ys = [v.y for v in vertices]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    edges: List[MapEdge] = []
    n = len(vertices)
    for i, p1 in enumerate(vertices):
        p2 = vertices[(i + 1) % n]
        role = _edge_role(p1, p2, min_x, max_x, min_y, max_y)
        edges.append(MapEdge(
            contour_id=cid, contour_name=name, edge_id=i,
            p1=p1, p2=p2, role=role,
        ))
    return Contour(contour_id=cid, name=name, vertices=vertices, edges=edges)


def _attach_spans(contours: Sequence[Contour], origin: MapCoord) -> None:
    for contour in contours:
        spans: Dict[Tuple[int, int], Tuple[Fraction, Fraction]] = {}
        for edge in contour.edges:
            m1 = (edge.p1.y - origin.y) / (edge.p1.x - origin.x)
            m2 = (edge.p2.y - origin.y) / (edge.p2.x - origin.x)
            spans[edge.key] = (min(m1, m2), max(m1, m2))
        contour._slope_spans = spans  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Topology validation (optional, O(E^2); the input contract already guarantees
# simple, mutually non-intersecting polygons on the positive-x side).
# ---------------------------------------------------------------------------

def validate_supported_input(
    polygons: Union[Graph, PolygonLike],
    origin: PointLike = (0, 0),
) -> List[str]:
    """Validate the documented input contract; return a list of problems."""
    coords_list, _ = _normalize_polygons(polygons)
    origin_coord = MapCoord(*_coord_pair(origin))
    problems: List[str] = []
    all_edges: List[MapEdge] = []
    for cid, verts in enumerate(coords_list):
        for v in verts:
            if v.x <= origin_coord.x:
                problems.append(
                    "contour %d vertex %s is not strictly on the positive-x "
                    "side of origin" % (cid, v.archive()))
        for i, p1 in enumerate(verts):
            p2 = verts[(i + 1) % len(verts)]
            all_edges.append(MapEdge(cid, "P%d" % cid, i, p1, p2))
    # Exact segment intersection check.  Adjacent edges of one ring share an
    # endpoint (the corner) and are allowed; every other intersection (including
    # contacts between different contours) violates the boundary contract.
    for i, e1 in enumerate(all_edges):
        for e2 in all_edges[i + 1:]:
            shares_endpoint = (
                e1.p1 == e2.p1 or e1.p1 == e2.p2
                or e1.p2 == e2.p1 or e1.p2 == e2.p2
            )
            if shares_endpoint:
                continue
            if _segments_intersect_exact(e1, e2):
                problems.append(
                    "boundaries intersect: %s and %s" % (e1.label(), e2.label()))
    return problems


def _cross(a: MapCoord, b: MapCoord, c: MapCoord) -> Fraction:
    return ((b.x - a.x) * (c.y - a.y)
            - (b.y - a.y) * (c.x - a.x))


def _on_segment(a: MapCoord, b: MapCoord, p: MapCoord) -> bool:
    return (min(a.x, b.x) <= p.x <= max(a.x, b.x)
            and min(a.y, b.y) <= p.y <= max(a.y, b.y))


def _segments_intersect_exact(e1: MapEdge, e2: MapEdge) -> bool:
    a, b = e1.p1, e1.p2
    c, d = e2.p1, e2.p2
    o1 = _cross(a, b, c)
    o2 = _cross(a, b, d)
    o3 = _cross(c, d, a)
    o4 = _cross(c, d, b)
    if o1 == 0 and _on_segment(a, b, c):
        return True
    if o2 == 0 and _on_segment(a, b, d):
        return True
    if o3 == 0 and _on_segment(c, d, a):
        return True
    if o4 == 0 and _on_segment(c, d, b):
        return True
    return (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0) and o1 != 0 and o2 != 0 and o3 != 0 and o4 != 0


# ---------------------------------------------------------------------------
# The sign-off table
# ---------------------------------------------------------------------------

class OcclusionSignoff:
    """Event-driven original-map angular occlusion sign-off for one window.

    Construct with the same polygon list accepted by
    :meth:`pyvisgraph.VisGraph.build` (list of lists of
    :class:`pyvisgraph.Point` or ``(x, y)`` pairs), an origin and one approved
    slope window.  The resulting object exposes the exact boundary checks
    (``events``), the open-cell checks (``bands``) and the merged archival
    segments (``ranges``), plus :meth:`verdict_at` for any slope.
    """

    def __init__(
        self,
        polygons: Union[Graph, PolygonLike],
        origin: PointLike = (0, 0),
        slope_window: Sequence[Number] = (-1, 1),
        contour_names: Optional[Sequence[str]] = None,
        validate: bool = False,
    ) -> None:
        self.origin = MapCoord(*_coord_pair(origin))
        window = list(slope_window)
        if len(window) != 2:
            raise ValueError("slope_window must be a (m_min, m_max) pair")
        self.m_lo = as_fraction(window[0])
        self.m_hi = as_fraction(window[1])
        if self.m_lo > self.m_hi:
            self.m_lo, self.m_hi = self.m_hi, self.m_lo

        raw_coords, names = _normalize_polygons(polygons, contour_names)
        self._check_positive_x_side(raw_coords, self.origin.x)
        if validate:
            problems = validate_supported_input(polygons, origin)
            if problems:
                raise ValueError("unsupported input map: " + "; ".join(problems[:5]))
        self.contours: List[Contour] = [
            _build_contour(cid, name, verts)
            for cid, (name, verts) in enumerate(zip(names, raw_coords))
        ]
        _attach_spans(self.contours, self.origin)

        self.events: List[BoundaryRow] = []
        self.bands: List[BandRow] = []
        self.ranges: List[ArchiveRange] = []
        self._event_index: Dict[Fraction, BoundaryRow] = {}
        self._build_table()

    # -- construction ------------------------------------------------------

    @staticmethod
    def _check_positive_x_side(raw_coords: Sequence[List[MapCoord]],
                               origin_x: Fraction) -> None:
        """The finite-slope half-plane model requires every vertex dx > 0."""
        for cid, vertices in enumerate(raw_coords):
            for vertex in vertices:
                if vertex.x <= origin_x:
                    raise ValueError(
                        "contour %d vertex (%s, %s) is not strictly on the "
                        "positive-x side of origin x=%s; only polygons with "
                        "x > origin.x are supported"
                        % (cid, vertex.x, vertex.y, origin_x))

    def _vertex_directions(self) -> Dict[Fraction, List[Dict[str, Any]]]:
        directions: Dict[Fraction, List[Dict[str, Any]]] = {}
        for contour in self.contours:
            for vid, vertex in enumerate(contour.vertices):
                slope = contour.vertex_slope(vid, self.origin)
                if self.m_lo <= slope <= self.m_hi:
                    directions.setdefault(slope, []).append({
                        "contour_id": contour.contour_id,
                        "contour_name": contour.name,
                        "vertex_id": vid,
                        "point": [str(vertex.x), str(vertex.y)],
                        "slope": str(slope),
                    })
        return directions

    def _build_table(self) -> None:
        vertex_directions = self._vertex_directions()
        critical = sorted(set([self.m_lo, self.m_hi]) | set(vertex_directions.keys()))

        for slope in critical:
            verdict = trace_ray(slope, self.contours, self.origin)
            row = BoundaryRow(
                slope=slope,
                is_window_start=slope == self.m_lo,
                is_window_end=slope == self.m_hi,
                vertex_directions=vertex_directions.get(slope, []),
                verdict=verdict,
            )
            self.events.append(row)
            self._event_index[slope] = row

        for i in range(len(critical) - 1):
            lo, hi = critical[i], critical[i + 1]
            midpoint = (lo + hi) / 2
            verdict = trace_ray(midpoint, self.contours, self.origin)
            self.bands.append(BandRow(m_lo=lo, m_hi=hi, midpoint=midpoint, verdict=verdict))

        self.ranges = self._merge_ranges(critical)

    def _regime_key(self, verdict: RayVerdict) -> Tuple[Any, ...]:
        if not verdict.blocked:
            return ("clear",)
        first = verdict.first
        # Open cells have a unique first edge; use its stable identity.
        return ("hit", first[0].edge.contour_id, first[0].edge.edge_id)

    def _compatible_with_range(self, verdict: RayVerdict,
                               status: str, cid: Optional[int], eid: Optional[int]) -> bool:
        if status == "clear":
            return not verdict.blocked
        if not verdict.blocked:
            return False
        return any(c.edge.contour_id == cid and c.edge.edge_id == eid
                   for c in verdict.first)

    def _merge_ranges(self, critical: List[Fraction]) -> List[ArchiveRange]:
        ranges: List[ArchiveRange] = []
        i = 0
        while i < len(self.bands):
            key = self._regime_key(self.bands[i].verdict)
            j = i
            while j + 1 < len(self.bands) and self._regime_key(self.bands[j + 1].verdict) == key:
                j += 1

            lo_slope = critical[i]
            hi_slope = critical[j + 1]
            lo_row = self._event_index[lo_slope]
            hi_row = self._event_index[hi_slope]
            midpoint = (lo_slope + hi_slope) / 2
            representative = trace_ray(midpoint, self.contours, self.origin)

            if key[0] == "clear":
                status = "clear"
                cid = eid = None
                label = None
            else:
                status = "occluded"
                cid, eid = key[1], key[2]
                edge = self._find_edge(cid, eid)
                label = edge.label() if edge is not None else "%d#%d" % (cid, eid)

            lo_closed = self._compatible_with_range(lo_row.verdict, status, cid, eid)
            hi_closed = self._compatible_with_range(hi_row.verdict, status, cid, eid)

            ranges.append(ArchiveRange(
                index=len(ranges),
                status=status,
                m_lo=lo_slope,
                m_hi=hi_slope,
                lo_closed=lo_closed,
                hi_closed=hi_closed,
                contour_id=cid,
                contour_name=self._contour_name(cid),
                edge_id=eid,
                edge_label=label,
                representative=representative,
                lo_boundary=lo_row,
                hi_boundary=hi_row,
            ))
            i = j + 1
        return ranges

    def _find_edge(self, contour_id: int, edge_id: int) -> Optional[MapEdge]:
        for contour in self.contours:
            if contour.contour_id == contour_id and 0 <= edge_id < len(contour.edges):
                return contour.edges[edge_id]
        return None

    def _contour_name(self, contour_id: Optional[int]) -> Optional[str]:
        if contour_id is None:
            return None
        for contour in self.contours:
            if contour.contour_id == contour_id:
                return contour.name
        return None

    # -- query API ---------------------------------------------------------

    def verdict_at(self, slope: Number) -> RayVerdict:
        """Exact real-geometry first-contact verdict for any slope."""
        m = as_fraction(slope)
        if not (self.m_lo <= m <= self.m_hi):
            raise ValueError("slope %s outside approved window [%s, %s]"
                             % (_fmt_m(m), _fmt_m(self.m_lo), _fmt_m(self.m_hi)))
        return trace_ray(m, self.contours, self.origin)

    def first_at(self, slope: Number) -> List[ContactEvidence]:
        """Evidence list for the true first contact at ``slope``."""
        return self.verdict_at(slope).first

    def range_at(self, slope: Number) -> ArchiveRange:
        """Return the archival range governing an interior slope value.

        Boundary slopes return the range that claims the endpoint under the
        table's closed/open semantics; use :meth:`verdict_at` for the exact
        point verdict (which may carry two edges at a corner).
        """
        m = as_fraction(slope)
        for rng in self.ranges:
            inside = (rng.m_lo <= m <= rng.m_hi)
            if inside:
                if m == rng.m_lo and not rng.lo_closed:
                    continue
                if m == rng.m_hi and not rng.hi_closed:
                    continue
                return rng
        # A boundary owned by the neighbouring regime: return the adjacent
        # range whose endpoint signature explains the direction.
        for rng in self.ranges:
            if m == rng.m_lo or m == rng.m_hi:
                return rng
        raise KeyError("no range for slope %s" % _fmt_m(m))

    def clear_ranges(self) -> List[ArchiveRange]:
        return [r for r in self.ranges if r.is_clear]

    def occluded_ranges(self) -> List[ArchiveRange]:
        return [r for r in self.ranges if not r.is_clear]

    def edge_changes(self) -> List[Dict[str, Any]]:
        """Every slope where the first-hit regime changes between ranges.

        Even adjacent ranges on the same contour with a changed first edge
        are reported here, together with the exact boundary evidence.
        """
        changes: List[Dict[str, Any]] = []
        for left, right in zip(self.ranges, self.ranges[1:]):
            slope = right.m_lo
            assert slope == left.m_hi
            boundary = self._event_index.get(slope)
            changes.append({
                "slope": str(slope),
                "left_range": left.slope_notation(),
                "left_contour": left.contour_name,
                "left_edge": left.edge_label,
                "right_range": right.slope_notation(),
                "right_contour": right.contour_name,
                "right_edge": right.edge_label,
                "boundary_verdict": boundary.signature_archive() if boundary else None,
            })
        return changes

    # -- archival output ----------------------------------------------------

    def to_archive(self) -> Dict[str, Any]:
        """JSON-serializable archival evidence record (exact rational strings)."""
        return {
            "schema": "pyvisgraph.occlusion.signoff/v1",
            "kind": "original-map-slope-occlusion",
            "origin": [str(self.origin.x), str(self.origin.y)],
            "slope_window": {
                "m_min": str(self.m_lo),
                "m_max": str(self.m_hi),
            },
            "contours": [
                {
                    "contour_id": c.contour_id,
                    "name": c.name,
                    "vertices": [v.archive() for v in c.vertices],
                    "edges": [e.archive() for e in c.edges],
                }
                for c in self.contours
            ],
            "ranges": [r.archive() for r in self.ranges],
            "boundary_checks": [row.archive() for row in self.events],
            "cell_checks": [row.archive() for row in self.bands],
            "edge_changes": self.edge_changes(),
        }

    def to_json(self, indent: int = 2, ensure_ascii: bool = False) -> str:
        return json.dumps(self.to_archive(), indent=indent, ensure_ascii=ensure_ascii)

    def render_text(self) -> str:
        """Human-readable Chinese archival table with exact slopes/edges."""
        lines: List[str] = []
        lines.append("原图角向遮挡核签表（原点 (%s, %s)，批准斜率窗口 [%s, %s]）" % (
            _fmt_m(self.origin.x), _fmt_m(self.origin.y),
            _fmt_m(self.m_lo), _fmt_m(self.m_hi)))
        lines.append("射线模型 R_m(t) = 原点 + t*(1, m)，t>=0；斜率均为精确有理数。")
        lines.append("")
        lines.append("一、归档段（每段给出真实首先接触的原轮廓与原边）")
        for rng in self.ranges:
            if rng.is_clear:
                lines.append("  %-14s 完全无遮挡" % rng.slope_notation())
            else:
                lines.append("  %-14s 首触轮廓 %s（id=%d）原边 %s" % (
                    rng.slope_notation(), rng.contour_name, rng.contour_id,
                    rng.edge_label))
                rep = rng.representative.first[0]
                lines.append("      段内代表核：m=%s 首触点 (%s, %s)，t_x=%s" % (
                    _fmt_m(rep.slope), _fmt_m(rep.point.x), _fmt_m(rep.point.y),
                    _fmt_m(rep.t)))
                for boundary in (rng.lo_boundary, rng.hi_boundary):
                    if boundary is None:
                        continue
                    ev = boundary.verdict
                    if not ev.blocked:
                        lines.append("      边界 m=%s：逐射线复核为无障碍" % _fmt_m(boundary.slope))
                        continue
                    evidence = "、".join(
                        "%s@(%s,%s)" % (
                            c.edge.label(),
                            _fmt_m(c.point.x), _fmt_m(c.point.y))
                        for c in ev.first)
                    flags = []
                    if boundary.is_window_start:
                        flags.append("窗口下端")
                    if boundary.is_window_end:
                        flags.append("窗口上端")
                    if boundary.vertex_directions:
                        flags.append("经过原顶点")
                    lines.append("      边界 m=%s%s：第一次实际接触 t_x=%s，证据 %s" % (
                        _fmt_m(boundary.slope),
                        "（%s）" % "、".join(flags) if flags else "",
                        _fmt_m(ev.first_t), evidence))
        lines.append("")
        lines.append("二、所有转折方向/开闭边界逐射线复核")
        for row in self.events:
            if row.verdict.blocked:
                evidence = "；".join(
                    "[%s] %s 于 (%s,%s)%s" % (
                        c.edge.label(),
                        "角点/端点" if c.endpoint is not None else "边内",
                        _fmt_m(c.point.x), _fmt_m(c.point.y),
                        "（沿原边重叠）" if c.overlapping else "")
                    for c in row.verdict.first)
                chain = " -> ".join(
                    "%s@t=%s" % (c.edge.label(), _fmt_m(c.t))
                    for c in row.verdict.contacts)
                lines.append("  m=%-6s 首触: %s" % (_fmt_m(row.slope), evidence))
                lines.append("           全射线相交链: %s" % chain)
            else:
                lines.append("  m=%-6s 无任何原轮廓相交（无障碍）" % _fmt_m(row.slope))
        lines.append("")
        lines.append("三、同轮廓换边可查的方向变更点")
        changes = self.edge_changes()
        if not changes:
            lines.append("  （无）")
        for ch in changes:
            left = ("%s/%s" % (ch["left_contour"], ch["left_edge"])) if ch["left_edge"] else "无障碍"
            right = ("%s/%s" % (ch["right_contour"], ch["right_edge"])) if ch["right_edge"] else "无障碍"
            lines.append("  m=%s: %s -> %s" % (ch["slope"], left, right))
        return "\n".join(lines)

    def __repr__(self) -> str:
        return "OcclusionSignoff(origin=%s, window=[%s, %s], ranges=%d, events=%d)" % (
            self.origin.pair(), _fmt_m(self.m_lo), _fmt_m(self.m_hi),
            len(self.ranges), len(self.events))


# Descriptive alias matching the "angular occlusion table" wording.
OcclusionTable = OcclusionSignoff


def build_occlusion_table(
    polygons: Union[Graph, PolygonLike],
    origin: PointLike = (0, 0),
    slope_window: Sequence[Number] = (-1, 1),
    contour_names: Optional[Sequence[str]] = None,
    validate: bool = False,
) -> OcclusionSignoff:
    """Build the event-driven original-map occlusion sign-off table."""
    return OcclusionSignoff(
        polygons, origin=origin, slope_window=slope_window,
        contour_names=contour_names, validate=validate)


# Additional readable aliases.
build_signoff_table = build_occlusion_table
certify_occlusion = build_occlusion_table


def load_map_file(path: Union[str, bytes, Any]) -> Dict[str, Any]:
    """Load a local floor-plan JSON file used as the archival map source.

    Expected schema::

        {"origin": [0, 0], "slope_window": [-1, 1],
         "contour_names": ["A", "B"],
         "polygons": [[[x, y], ...], ...]}

    A file may also contain ``"versions"`` mapping version name to a mapping
    with ``polygons``/``contour_names``; callers pick the version they need.
    """
    if hasattr(path, "read"):
        data = json.load(path)
    else:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    return data
