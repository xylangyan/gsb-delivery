"""Domain models for the census mileage and maintenance-attribution ledger."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Optional

from .geometry import XY, distance


@dataclass(frozen=True)
class Node:
    node_id: str
    xy: XY


@dataclass(frozen=True)
class DirectedEdge:
    edge_id: str
    source: str
    target: str
    nodes: dict[str, Node]

    @property
    def p1(self) -> XY:
        return self.nodes[self.source].xy

    @property
    def p2(self) -> XY:
        return self.nodes[self.target].xy

    @property
    def length_m(self) -> float:
        return distance(self.p1, self.p2)

    def point_at(self, offset_m: float) -> XY:
        """Point at ``offset_m`` from the source end along this directed edge."""
        length = self.length_m
        ratio = offset_m / length if length > 0 else 0.0
        return (
            self.p1[0] + ratio * (self.p2[0] - self.p1[0]),
            self.p1[1] + ratio * (self.p2[1] - self.p1[1]),
        )


@dataclass(frozen=True)
class MaintSegment:
    segment_id: str
    edge_id: str
    start: float
    end: float
    region_id: str

    @property
    def length_m(self) -> float:
        return self.end - self.start


@dataclass(frozen=True)
class Region:
    region_id: str
    name: str
    owner: str
    admin_level: str
    canonical_edge: str
    canonical_interval: tuple[float, float]
    headline: bool = False


@dataclass
class Catalog:
    version: str
    nodes: dict[str, Node]
    edges: dict[str, DirectedEdge]
    segments: list[MaintSegment]
    regions: dict[str, Region]
    raw: dict[str, Any] = field(default_factory=dict)

    def segments_on(self, edge_id: str) -> list[MaintSegment]:
        return [segment for segment in self.segments if segment.edge_id == edge_id]

    def region(self, region_id: str) -> Region:
        return self.regions[region_id]

    def tiling_gaps(self) -> dict[str, list[tuple[float, float]]]:
        """Return per-edge uncovered intervals relative to the full edge length."""
        gaps: dict[str, list[tuple[float, float]]] = {}
        for edge_id, edge in self.edges.items():
            intervals = sorted((s.start, s.end) for s in self.segments_on(edge_id))
            uncovered: list[tuple[float, float]] = []
            cursor = 0.0
            for start, end in intervals:
                if start > cursor + 1e-9:
                    uncovered.append((cursor, start))
                cursor = max(cursor, end)
            if cursor < edge.length_m - 1e-9:
                uncovered.append((cursor, edge.length_m))
            if uncovered:
                gaps[edge_id] = uncovered
        return gaps


@dataclass(frozen=True)
class Observation:
    obs_id: str
    seq: int
    xy: XY
    note: str = ""


@dataclass(frozen=True)
class Pair:
    pair_id: str
    from_obs: str
    to_obs: str
    title: str = ""
    prompt_fact: str = ""


@dataclass(frozen=True)
class ChainState:
    """One ordered lattice_best state resolved to a directed-edge traversal."""
    state_id: str
    pair_id: str
    obs_seq: int
    obs_ne: int
    is_emitting: bool
    emitting_obs_id: Optional[str]
    role: str
    edge_id: str
    t_from: float
    t_to: float
    prev_state: Optional[str] = None

    @property
    def step_length_m(self) -> float:
        return self.t_to - self.t_from

    @property
    def is_non_emitting(self) -> bool:
        return self.obs_ne != 0


@dataclass
class Chain:
    case_id: str
    pairs: list[Pair]
    states_by_pair: dict[str, list[ChainState]]
    observations: dict[str, Observation]
    raw: dict[str, Any] = field(default_factory=dict)

    def states(self, pair_id: str) -> list[ChainState]:
        return self.states_by_pair[pair_id]

    def all_states(self) -> list[ChainState]:
        result: list[ChainState] = []
        for pair in self.pairs:
            result.extend(self.states_by_pair[pair.pair_id])
        return result


@dataclass
class PassRecord:
    """One independent traversal of one maintenance fragment on one route pass."""
    pass_id: str
    pair_id: str
    state_id: str
    pass_order_in_pair: int
    edge_id: str
    edge_direction: str
    region_id: str
    region_name: str
    owner: str
    admin_level: str
    segment_id: str
    canonical_edge: str
    orientation_sign: int
    edge_interval: tuple[float, float]
    route_interval_pair: tuple[float, float]
    length_m: float
    entry_xy: XY
    exit_xy: XY


@dataclass
class EdgeMileageRow:
    pair_id: str
    state_id: str
    edge_id: str
    source_node: str
    target_node: str
    t_from: float
    t_to: float
    length_m: float
    kind: str


@dataclass
class BoundaryEvent:
    pair_id: str
    route_m: float
    xy: XY
    event_kind: str
    edge_id: str
    region_id: str
    segment_id: str
    shared_with: list[str] = field(default_factory=list)


@dataclass
class ChainIssue:
    severity: str
    code: str
    pair_id: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class PairLedger:
    pair_id: str
    from_obs: str
    to_obs: str
    title: str
    total_m: float
    edge_rows: list[EdgeMileageRow]
    edge_summary: list[dict[str, Any]]
    passes: list[PassRecord]
    boundary_events: list[BoundaryEvent]
    coverage_ok: bool
    coverage_residual_m: float
    issues: list[ChainIssue]


@dataclass
class RegionAttribution:
    region_id: str
    name: str
    owner: str
    admin_level: str
    canonical_edge: str
    canonical_interval: tuple[float, float]
    pass_count: int
    gross_m: float
    signed_m: float
    passes: list[PassRecord]


@dataclass
class EvidenceStatus:
    region_id: str
    status: str  # traversed | not_traversed | unevidenced_gap
    reason: str
    supporting_pass_ids: list[str] = field(default_factory=list)
    gap_codes: list[str] = field(default_factory=list)


def to_jsonable(obj: Any) -> Any:
    """Convert dataclasses/nested structures to plain JSON-ready data."""
    if hasattr(obj, "__dataclass_fields__"):
        return {key: to_jsonable(value) for key, value in asdict(obj).items()}
    if isinstance(obj, dict):
        return {key: to_jsonable(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(value) for value in obj]
    return obj
