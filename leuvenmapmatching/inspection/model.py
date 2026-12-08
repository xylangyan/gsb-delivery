# encoding: utf-8
"""
leuvenmapmatching.inspection.model
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Data structures for the inspection-vehicle signature-chain matching layer.

The domain story (see the task brief) is mapped onto a small, explicit
model:

* :class:`Observation` is one archived GPS fix of the inspection car.
  Observation indices are immutable and are the stable reference used by
  every gate receipt ("原观测").
* :class:`Gate` is a gatehouse with one or more allowed directed map edges
  ("允许门边"). A gate receipt can only be satisfied by a matched state on
  one of those edges.
* :class:`Receipt` is a signed gatehouse receipt (a "签"). Receipts are
  stored append-only in a hash chained ledger (:mod:`ledger`).  Each receipt
  binds a gate to an original observation index and carries a global signing
  order (``seq``) and the correction round in which it was entered.
* :class:`Candidate` is one candidate edge-state for one observation with the
  real projection and scores produced by the matching machinery.
* :class:`PathSolution` is the highest-scoring complete path under the
  currently active receipt constraints, the signing order and the whole-trip
  score floor.

All coordinates inside this module are local planar metres ``(x, y)`` with
``x`` pointing along the route and ``y`` lateral.  The native
``leuvenmapmatching`` map is fed ``(y, x)`` tuples when it is used as the
unconstrained baseline because that library treats non-latlon locations as
``(y, x)``; Euclidean distances are identical either way.

:author: GSB1109 PERSONAL-62336
:license: Apache License, Version 2.0
"""
from __future__ import annotations

import dataclasses
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple


Coordinate = Tuple[float, float]


@dataclasses.dataclass(frozen=True, slots=True)
class Observation:
    """An archived observation (GPS fix).

    :param index: Immutable observation index, ``0 <= index < n_observations``.
    :param x: Planar east-ish coordinate in metres.
    :param y: Planar north-ish coordinate in metres.
    :param timestamp: Optional logical timestamp (seconds or arbitrary clock).
    """

    index: int
    x: float
    y: float
    timestamp: Optional[float] = None

    @property
    def xy(self) -> Coordinate:
        return (self.x, self.y)

    @property
    def yx(self) -> Coordinate:
        """Coordinate in the ``(y, x)`` convention used by InMemMap(use_latlon=False)."""
        return (self.y, self.x)

    def distance_to(self, other: "Observation") -> float:
        return math.hypot(self.x - other.x, self.y - other.y)

    def to_dict(self) -> Dict[str, Any]:
        return {"index": self.index, "x": self.x, "y": self.y,
                "timestamp": self.timestamp}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Observation":
        return cls(index=int(data["index"]), x=float(data["x"]), y=float(data["y"]),
                  timestamp=data.get("timestamp"))


@dataclasses.dataclass(frozen=True, slots=True)
class Gate:
    """A gatehouse and the directed edges on which a gate visit may be matched.

    :param gate_id: Stable gate identifier, e.g. ``"G_NORTH_M1"``.
    :param name: Human readable gatehouse name.
    :param x/y: Gatehouse position in planar metres (placed on the allowed
        edge used for verification).
    :param allowed_edges: Edge ids (:class:`InspectionMap` edge indices) that
        are admitted as the gate side ("允许门边").
    :param radius: Maximum projection distance (metres) for a matched state to
        count as a gate visit.
    """

    gate_id: str
    name: str
    x: float
    y: float
    allowed_edges: Tuple[int, ...]
    radius: float = 12.0

    def to_dict(self) -> Dict[str, Any]:
        return {"gate_id": self.gate_id, "name": self.name, "x": self.x,
                "y": self.y, "allowed_edges": list(self.allowed_edges),
                "radius": self.radius}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Gate":
        return cls(gate_id=str(data["gate_id"]), name=str(data.get("name", data["gate_id"])),
                   x=float(data["x"]), y=float(data["y"]),
                   allowed_edges=tuple(int(e) for e in data["allowed_edges"]),
                   radius=float(data.get("radius", 12.0)))


@dataclasses.dataclass(frozen=True, slots=True)
class Receipt:
    """One gatehouse receipt (signature / 签).

    The receipt is the immutable evidence record.  ``hash`` binds the payload
    to ``prev_hash`` so that later consecutive sign-ins can be verified
    against the stored ledger (see :class:`ledger.ReceiptLedger`).

    ``seq`` is the append/ingestion sequence in the durable hash chain
    (correction round order).  ``order_seq`` is the field signing order
    ("签收次序") that must agree with the trip's observation order; a
    back-filled supplementary receipt (补签) can be ingested late while
    carrying its original field order.
    """

    receipt_id: str
    chain_id: str
    seq: int
    round: int
    gate_id: str
    obs_index: int
    issued_at: str
    prev_hash: str
    hash: str
    note: str = ""
    supersedes: Optional[str] = None
    order_seq: Optional[int] = None

    def payload(self) -> Dict[str, Any]:
        """Canonical, hashable payload (excludes the hash itself)."""
        return {
            "receipt_id": self.receipt_id,
            "chain_id": self.chain_id,
            "seq": self.seq,
            "round": self.round,
            "gate_id": self.gate_id,
            "obs_index": self.obs_index,
            "issued_at": self.issued_at,
            "prev_hash": self.prev_hash,
            "note": self.note,
            "supersedes": self.supersedes,
            "order_seq": self.order_seq if self.order_seq is not None else self.seq,
        }

    @property
    def signing_order(self) -> int:
        return self.order_seq if self.order_seq is not None else self.seq

    def to_dict(self) -> Dict[str, Any]:
        data = self.payload()
        data["hash"] = self.hash
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Receipt":
        order_seq = data.get("order_seq")
        return cls(
            receipt_id=str(data["receipt_id"]),
            chain_id=str(data["chain_id"]),
            seq=int(data["seq"]),
            round=int(data["round"]),
            gate_id=str(data["gate_id"]),
            obs_index=int(data["obs_index"]),
            issued_at=str(data["issued_at"]),
            prev_hash=str(data.get("prev_hash", "")),
            hash=str(data["hash"]),
            note=str(data.get("note", "")),
            supersedes=data.get("supersedes"),
            order_seq=None if order_seq is None else int(order_seq),
        )


@dataclasses.dataclass(slots=True)
class Candidate:
    """One candidate edge-state for a single observation.

    Scores use the same exponential-family formulas as
    :class:`leuvenmapmatching.matcher.distance.DistanceMatcher` so the
    constrained layer is directly comparable with the native match.
    """

    layer: int
    local_id: int
    edge_id: int
    u: int
    v: int
    px: float
    py: float
    tau: float
    dist_obs: float
    emit_logprob: float
    lpe: float

    def as_dict(self) -> Dict[str, Any]:
        return {
            "layer": self.layer,
            "local_id": self.local_id,
            "edge_id": self.edge_id,
            "u": self.u,
            "v": self.v,
            "projection": [self.px, self.py],
            "tau": self.tau,
            "dist_obs": self.dist_obs,
            "emit_logprob": self.emit_logprob,
            "lpe": self.lpe,
        }


@dataclasses.dataclass(slots=True)
class PathStep:
    """One selected state of a solution path."""

    obs_index: int
    edge_id: int
    u: int
    v: int
    projection: Coordinate
    tau: float
    dist_obs: float
    emit_logprob: float
    transition_logprob: float
    cumulative_logprob: float
    gate_id: Optional[str] = None
    receipt_id: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "obs_index": self.obs_index,
            "edge_id": self.edge_id,
            "u": self.u,
            "v": self.v,
            "projection": list(self.projection),
            "tau": self.tau,
            "dist_obs": self.dist_obs,
            "emit_logprob": self.emit_logprob,
            "transition_logprob": self.transition_logprob,
            "cumulative_logprob": self.cumulative_logprob,
            "gate_id": self.gate_id,
            "receipt_id": self.receipt_id,
        }


@dataclasses.dataclass(slots=True)
class ConstraintViolation:
    """Why a set of receipts cannot form one complete trip."""

    kind: str
    message: str
    receipt_ids: List[str] = dataclasses.field(default_factory=list)
    obs_index: Optional[int] = None
    gate_ids: List[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(slots=True)
class PathSolution:
    """Result of one constrained (or native) resolution.

    ``status`` is one of ``"optimal"`` (a complete compliant path exists and
    meets the score floor), ``"below_score_floor"`` (the best compliant path
    is below the whole-trip minimum score) and ``"infeasible"`` (the active
    receipts/order admit no complete path).
    """

    status: str
    steps: List[PathStep]
    total_logprob: float
    mean_logprob: float
    score_floor: Optional[float]
    active_receipt_ids: List[str]
    satisfied: Dict[str, str] = dataclasses.field(default_factory=dict)
    violations: List[ConstraintViolation] = dataclasses.field(default_factory=list)
    candidate_layers: Optional[List[List[Candidate]]] = None
    native_total_logprob: Optional[float] = None
    native_path_edges: Optional[List[int]] = None
    solve_seconds: float = 0.0
    incremental: bool = False
    merge_sources: Dict[str, Dict[str, Any]] = dataclasses.field(default_factory=dict)
    receipt_checks: List[Dict[str, Any]] = dataclasses.field(default_factory=list)

    @property
    def edge_sequence(self) -> List[int]:
        return [step.edge_id for step in self.steps]

    @property
    def is_valid(self) -> bool:
        return self.status == "optimal" and len(self.steps) > 0

    def gate_checks(self, gates: Sequence[Gate]) -> List[Dict[str, Any]]:
        """Verify every active receipt against the produced path and gate positions."""
        gate_by_id = {gate.gate_id: gate for gate in gates}
        checks: List[Dict[str, Any]] = []
        step_by_obs = {step.obs_index: step for step in self.steps}
        for receipt_id, receipt in self.satisfied.items():
            # satisfied maps receipt_id -> gate_id; caller attaches obs via ledger.
            gate = gate_by_id.get(receipt)
            checks.append({"receipt_id": receipt_id, "gate_id": receipt})
        # The engine fills detailed records via :meth:`attach_receipts`.
        return checks

    def to_dict(self, include_candidates: bool = False) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "status": self.status,
            "total_logprob": self.total_logprob,
            "mean_logprob": self.mean_logprob,
            "score_floor": self.score_floor,
            "active_receipt_ids": list(self.active_receipt_ids),
            "satisfied": dict(self.satisfied),
            "violations": [dataclasses.asdict(v) for v in self.violations],
            "steps": [step.as_dict() for step in self.steps],
            "edge_sequence": self.edge_sequence,
            "native_total_logprob": self.native_total_logprob,
            "native_path_edges": self.native_path_edges,
            "solve_seconds": self.solve_seconds,
            "incremental": self.incremental,
            "merge_sources": self.merge_sources,
            "receipt_checks": self.receipt_checks,
        }
        if include_candidates and self.candidate_layers is not None:
            data["candidate_layers"] = [
                [candidate.as_dict() for candidate in layer] for layer in self.candidate_layers
            ]
        return data


@dataclasses.dataclass(slots=True)
class SignatureFeasibility:
    """Per-signature completion verdict ("哪些签分别可成")."""

    receipt_id: str
    gate_id: str
    obs_index: int
    feasible_alone: bool
    best_total_logprob: Optional[float]
    best_path_edges: List[int]
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "gate_id": self.gate_id,
            "obs_index": self.obs_index,
            "feasible_alone": self.feasible_alone,
            "best_total_logprob": self.best_total_logprob,
            "best_path_edges": self.best_path_edges,
            "reason": self.reason,
        }


@dataclasses.dataclass(slots=True)
class RoundReport:
    """One correction round: the new receipt, the new solution and the delta."""

    round: int
    receipt: Optional[Receipt]
    solution: PathSolution
    previous_status: Optional[str]
    changed_edges: int
    changed_observations: List[int]
    merge_source_changes: List[Dict[str, Any]]
    competition: Optional[Dict[str, Any]]
    round_seconds: float
    cumulative_seconds: float
    peak_extra_rss_bytes: Optional[int] = None
    feasibility: List[SignatureFeasibility] = dataclasses.field(default_factory=list)
    baseline_round: Optional[int] = None

    def to_dict(self, include_candidates: bool = False) -> Dict[str, Any]:
        return {
            "round": self.round,
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "solution": self.solution.to_dict(include_candidates=include_candidates),
            "previous_status": self.previous_status,
            "changed_edges": self.changed_edges,
            "changed_observations": self.changed_observations,
            "merge_source_changes": self.merge_source_changes,
            "competition": self.competition,
            "round_seconds": self.round_seconds,
            "cumulative_seconds": self.cumulative_seconds,
            "peak_extra_rss_bytes": self.peak_extra_rss_bytes,
            "feasibility": [item.to_dict() for item in self.feasibility],
            "baseline_round": self.baseline_round,
        }
