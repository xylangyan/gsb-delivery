"""Exact whole-leg selection with provable bounding-box pruning.

The sweep never samples the leg to infer a whole-segment answer. It partitions
the station axis at every approval endpoint and every exact crossing of
resolved distance functions, evaluates the selection exactly on each atom, and
uses bbox lower bounds only to decide whether a cold object is worth opening.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from .coldstore import ColdStore, ColdObjectUnreadable
from .geometry import (
    Poly,
    Point,
    crossing_roots,
    dist2_point_bbox,
    distance2_poly,
    fmt,
    fr,
    lb2_pieces,
    merge_ranges,
    negative_ranges,
    poly_eval,
    poly_min,
    poly_sub,
)
from .model import BoardRecord, SurveySpec


class DataIntegrityError(RuntimeError):
    """Raised when a cold coordinate or directory box violates its contract."""


def proxy_better(lb2: Fraction, orig_id: int, winner_q: Fraction, winner_id: int) -> bool:
    """Best-case lexicographic key comparison for an unresolved board.

    The true squared distance is >= the bbox lower bound, so ``(lb2, orig_id)``
    is the most favourable selection key the board could ever attain.
    """
    if lb2 < winner_q:
        return True
    if lb2 > winner_q:
        return False
    return orig_id < winner_id


@dataclass
class BoardEvidence:
    local_id: int
    orig_id: int
    role: str
    state: str
    coord: tuple[str, str] | None = None
    q_exact: str | None = None
    lb_exact: str | None = None
    fetch_ok: bool | None = None
    error: str | None = None
    proof: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        proof = None
        if self.proof is not None:
            proof = {}
            for key, value in self.proof.items():
                if key == "ranges_exact":
                    proof[key] = [[str(lo), str(hi)] for lo, hi in value]
                else:
                    proof[key] = value
        return {
            "local_id": self.local_id,
            "orig_id": self.orig_id,
            "role": self.role,
            "state": self.state,
            "coord": list(self.coord) if self.coord else None,
            "distance_sq_exact": self.q_exact,
            "bb_lower_bound_sq_exact": self.lb_exact,
            "cold_fetch_ok": self.fetch_ok,
            "error": self.error,
            "prune_proof": proof,
        }


@dataclass
class AtomVerdict:
    kind: str
    lo: Fraction
    hi: Fraction
    active_orig_ids: list[int]
    status: str
    chosen_orig_id: int | None
    chosen_local_id: int | None
    chosen_coord: tuple[str, str] | None
    chosen_distance_sq: str | None
    tie: bool
    tie_orig_ids: list[int]
    evidence: list[BoardEvidence]
    uncertainty: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom": self.kind,
            "station_lo": fmt(self.lo),
            "station_hi": fmt(self.hi),
            "active_orig_ids": self.active_orig_ids,
            "status": self.status,
            "chosen_orig_id": self.chosen_orig_id,
            "chosen_local_id": self.chosen_local_id,
            "chosen_coord": list(self.chosen_coord) if self.chosen_coord else None,
            "chosen_distance_sq_exact": self.chosen_distance_sq,
            "tie": self.tie,
            "tie_orig_ids": self.tie_orig_ids,
            "uncertainty": self.uncertainty,
            "boards": [item.to_dict() for item in self.evidence],
        }


@dataclass
class Transition:
    station: Fraction
    kind: str
    left_orig: int | None
    right_orig: int | None
    point_holder_orig: int | None
    tie_at_point: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "station": fmt(self.station),
            "station_exact": str(self.station),
            "kind": self.kind,
            "left_interval_board": self.left_orig,
            "right_interval_board": self.right_orig,
            "boundary_point_holder": self.point_holder_orig,
            "tie_at_boundary": self.tie_at_point,
            "detail": self.detail,
        }


@dataclass
class PointDecision:
    station: Fraction
    xy: Point
    backend: str
    rtree_order_local_ids: list[int]
    status: str
    chosen_orig_id: int | None
    chosen_local_id: int | None
    chosen_coord: tuple[str, str] | None
    chosen_distance: str | None
    tie: bool
    tie_orig_ids: list[int]
    evidence: list[BoardEvidence]
    uncertainty: list[dict[str, Any]]
    cold_attempts_before: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "station": fmt(self.station),
            "station_exact": str(self.station),
            "query_point_xy": [fmt(self.xy[0]), fmt(self.xy[1])],
            "directory_backend": self.backend,
            "rtree_point_query_order_local_ids": self.rtree_order_local_ids,
            "status": self.status,
            "used_orig_id": self.chosen_orig_id,
            "used_local_id": self.chosen_local_id,
            "used_coord": list(self.chosen_coord) if self.chosen_coord else None,
            "used_distance_exact": self.chosen_distance,
            "tie": self.tie,
            "tie_orig_ids": self.tie_orig_ids,
            "uncertainty": self.uncertainty,
            "boards": [item.to_dict() for item in self.evidence],
        }


@dataclass
class AnalysisResult:
    profile: str
    backend: str
    atoms: list[AtomVerdict]
    transitions: list[Transition]
    points: list[PointDecision]
    fetch_ledger: list[dict[str, Any]]
    cold_successful_reads: int
    cold_attempts: int
    pruned: list[dict[str, Any]]
    uncertainties: list[dict[str, Any]]
    directory_audit: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "directory_backend": self.backend,
            "cold_successful_reads": self.cold_successful_reads,
            "cold_attempts": self.cold_attempts,
            "fetch_ledger": self.fetch_ledger,
            "bb_pruned_boards": self.pruned,
            "uncertainties": self.uncertainties,
            "directory_audit": self.directory_audit,
            "transitions": [item.to_dict() for item in self.transitions],
            "atoms": [item.to_dict() for item in self.atoms],
            "point_queries": [item.to_dict() for item in self.points],
        }


class Analyzer:
    def __init__(self, spec: SurveySpec, directory: Any, cold: ColdStore):
        self.spec = spec
        self.directory = directory
        self.cold = cold
        self.coords: dict[int, Point] = {}
        self.records: dict[int, BoardRecord] = {}
        self.states: dict[int, str] = {}
        self.errors: dict[int, str] = {}
        self.prune_proofs: dict[int, dict[str, Any]] = {}
        self.directory_audit: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ run

    def analyze(self) -> AnalysisResult:
        self.directory_audit = self._audit_directory()

        for board in sorted(self.spec.boards, key=lambda item: item.orig_id):
            challenge = self.challenge_against_resolved(board)
            if challenge["possible"] is False and self.coords:
                self.states[board.orig_id] = "bb_pruned"
                self.prune_proofs[board.orig_id] = challenge
                continue
            try:
                coordinate = self.cold.get(board.orig_id)
            except ColdObjectUnreadable as exc:
                self.states[board.orig_id] = "unreadable"
                self.errors[board.orig_id] = exc.reason
                continue
            self._verify_coordinate_inside_box(board, coordinate)
            self.coords[board.orig_id] = coordinate
            self.records[board.orig_id] = board
            self.states[board.orig_id] = "resolved"

        atoms, _crits = self._build_final_atoms()
        transitions = self._build_transitions(atoms)
        uncertainties = self._build_uncertainties()

        pruned = [
            {
                "orig_id": orig_id,
                "local_id": self.spec.board_by_orig(orig_id).local_id,
                "reason": "bbox lower bound strictly (lexicographically) worse "
                "than a resolved eligible board over the whole approval interval",
                "possible_change_ranges": proof["ranges"],
                "checked_pieces": proof["piece_count"],
            }
            for orig_id, proof in sorted(self.prune_proofs.items())
        ]
        ledger = [
            {
                "orig_id": record.orig_id,
                "cold_object": record.object_name,
                "ok": record.ok,
                "reason": record.reason,
            }
            for record in self.cold.ledger
        ]
        return AnalysisResult(
            profile=self.spec.profile,
            backend=getattr(self.directory, "backend", "unknown"),
            atoms=atoms,
            transitions=transitions,
            points=[],
            fetch_ledger=ledger,
            cold_successful_reads=self.cold.successful_reads,
            cold_attempts=self.cold.attempts,
            pruned=pruned,
            uncertainties=uncertainties,
            directory_audit=self.directory_audit,
        )

    def attach_points(self, stations: list[str | Fraction]) -> list[PointDecision]:
        decisions = [self.query_at(station) for station in stations]
        return decisions

    # ------------------------------------------------------- directory audit

    def _audit_directory(self) -> list[dict[str, Any]]:
        audit_call = getattr(self.directory, "audit", None)
        if callable(audit_call):
            return audit_call(self.spec.boards)
        entries = {entry.local_id: entry for entry in self.directory.entries()}
        report = []
        for board in self.spec.boards:
            entry = entries.get(board.local_id)
            match = entry is not None and entry.bbox == board.bbox
            report.append(
                {
                    "local_id": board.local_id,
                    "orig_id": board.orig_id,
                    "index_present": entry is not None,
                    "bbox_matches_manifest_exact": match,
                    "max_abs_coordinate_diff": 0.0 if match else None,
                }
            )
        return report

    def _verify_coordinate_inside_box(self, board: BoardRecord, coordinate: Point) -> None:
        minx, miny, maxx, maxy = board.bbox
        inside = minx <= coordinate[0] <= maxx and miny <= coordinate[1] <= maxy
        self.directory_audit.append(
            {
                "check": "cold_coordinate_inside_bbox",
                "orig_id": board.orig_id,
                "cold_object": board.cold_object_name(),
                "coord": [fmt(coordinate[0]), fmt(coordinate[1])],
                "bbox": board.bbox_list(),
                "inside": inside,
            }
        )
        if not inside:
            raise DataIntegrityError(
                f"cold coordinate {coordinate} for board {board.orig_id} is outside "
                f"its directory bbox {board.bbox}"
            )

    # --------------------------------------------- bbox challenge proofs

    def _resolved_pairs(self) -> list[tuple[BoardRecord, Point]]:
        return [(self.records[oid], self.coords[oid]) for oid in self.coords]

    def challenge_against_resolved(self, candidate: BoardRecord) -> dict[str, Any]:
        """Exact proof whether ``candidate`` could beat resolved boards.

        Returns ``possible=False`` only when the bbox lower-bound key is
        worse than the resolved winner key at every station of the
        candidate's approval interval (endpoint inclusion honoured).
        """
        segment = self.spec.segment
        resolved = self._resolved_pairs()
        approval = candidate.approval
        start, end = approval.start, approval.end

        crits: set[Fraction] = {start, end}
        for record, _coord in resolved:
            crits.add(record.approval.start)
            crits.add(record.approval.end)
        for index, (record_left, coord_left) in enumerate(resolved):
            q_left = distance2_poly(segment, coord_left)
            for record_right, coord_right in resolved[index + 1 :]:
                q_right = distance2_poly(segment, coord_right)
                for root in crossing_roots(q_left, q_right, *segment.domain):
                    if start <= root <= end:
                        crits.add(root)
        ordered = sorted(value for value in crits if start <= value <= end)

        possible_ranges: list[tuple[Fraction, Fraction]] = []
        piece_count = 0
        for station in ordered:
            if approval.contains(station):
                piece_count += 1
                verdict = self._point_challenge(candidate, station, resolved)
                if verdict["possible"]:
                    possible_ranges.append((station, station))
        for lo, hi in zip(ordered, ordered[1:]):
            if hi <= lo:
                continue
            piece_count += 1
            verdict = self._open_challenge(candidate, lo, hi, resolved)
            if verdict["possible"]:
                possible_ranges.extend(verdict["ranges"])

        merged = merge_ranges(possible_ranges)
        return {
            "possible": bool(merged),
            "ranges": [[fmt(lo), fmt(hi)] for lo, hi in merged],
            "ranges_exact": merged,
            "piece_count": piece_count,
        }

    def _active_resolved_winner(
        self, station: Fraction, resolved: list[tuple[BoardRecord, Point]]
    ) -> tuple[BoardRecord, Point, Fraction] | None:
        active = [
            (record, coord)
            for record, coord in resolved
            if record.approval.contains(station)
        ]
        if not active:
            return None
        segment = self.spec.segment
        best: tuple[Fraction, int, BoardRecord, Point] | None = None
        for record, coord in active:
            q = poly_eval(distance2_poly(segment, coord), station)
            key = (q, record.orig_id)
            if best is None or key < (best[0], best[1]):
                best = (q, record.orig_id, record, coord)
        assert best is not None
        return (best[2], best[3], best[0])

    def _point_challenge(
        self,
        candidate: BoardRecord,
        station: Fraction,
        resolved: list[tuple[BoardRecord, Point]],
    ) -> dict[str, Any]:
        winner = self._active_resolved_winner(station, resolved)
        point = self.spec.segment.point_at(station)
        lb2 = dist2_point_bbox(point, candidate.bbox)
        if winner is None:
            return {"possible": True, "ranges": [(station, station)], "lb2": lb2}
        winner_record, _winner_coord, winner_q = winner
        possible = proxy_better(lb2, candidate.orig_id, winner_q, winner_record.orig_id)
        return {
            "possible": possible,
            "ranges": [(station, station)] if possible else [],
            "lb2": lb2,
            "winner_orig_id": winner_record.orig_id,
            "winner_q": winner_q,
        }

    def _open_challenge(
        self,
        candidate: BoardRecord,
        lo: Fraction,
        hi: Fraction,
        resolved: list[tuple[BoardRecord, Point]],
    ) -> dict[str, Any]:
        midpoint = (lo + hi) / 2
        winner = self._active_resolved_winner(midpoint, resolved)
        if winner is None:
            return {"possible": True, "ranges": [(lo, hi)]}
        winner_record, winner_coord, _winner_q = winner
        q_winner = distance2_poly(self.spec.segment, winner_coord)

        ranges: list[tuple[Fraction, Fraction]] = []
        for piece_lo, piece_hi, lb_poly in lb2_pieces(candidate.bbox, self.spec.segment, lo, hi):
            gap = poly_sub(lb_poly, q_winner)
            minimum_gap = poly_min(gap, piece_lo, piece_hi)
            if minimum_gap < 0:
                ranges.extend(negative_ranges(gap, piece_lo, piece_hi))
            elif minimum_gap == 0 and candidate.orig_id < winner_record.orig_id:
                roots = self._zero_roots_in(gap, piece_lo, piece_hi)
                for root in roots:
                    ranges.append((root, root))
        return {"possible": bool(ranges), "ranges": merge_ranges(ranges)}

    @staticmethod
    def _zero_roots_in(poly: Poly, lo: Fraction, hi: Fraction) -> list[Fraction]:
        from .geometry import poly_roots

        return poly_roots(poly, lo, hi)

    # ------------------------------------------------------------- final map

    def _critical_stations(self) -> list[Fraction]:
        crits: set[Fraction] = {Fraction(0), self.spec.segment.length}
        for board in self.spec.boards:
            crits.add(board.approval.start)
            crits.add(board.approval.end)
        resolved = self._resolved_pairs()
        for index, (_record_left, coord_left) in enumerate(resolved):
            q_left = distance2_poly(self.spec.segment, coord_left)
            for _record_right, coord_right in resolved[index + 1 :]:
                q_right = distance2_poly(self.spec.segment, coord_right)
                crits.update(crossing_roots(q_left, q_right, *self.spec.segment.domain))
        return sorted(crits)

    def _build_final_atoms(self) -> tuple[list[AtomVerdict], list[Fraction]]:
        crits = self._critical_stations()
        atoms: list[AtomVerdict] = []
        for index, station in enumerate(crits):
            atoms.append(self._make_atom("point", station, station))
            if index + 1 < len(crits):
                atoms.append(self._make_atom("open", station, crits[index + 1]))
        return atoms, crits

    def _make_atom(self, kind: str, lo: Fraction, hi: Fraction) -> AtomVerdict:
        representative = lo if kind == "point" else (lo + hi) / 2
        active = [
            board
            for board in self.spec.boards
            if board.approval.contains(representative)
        ]
        active_resolved = [
            (board, self.coords[board.orig_id])
            for board in active
            if board.orig_id in self.coords
        ]

        winner = self._active_resolved_winner(representative, active_resolved)
        chosen_orig: int | None = None
        chosen_local: int | None = None
        chosen_coord: tuple[str, str] | None = None
        chosen_q_text: str | None = None
        tie = False
        tie_ids: list[int] = []
        if winner is not None:
            winner_record, winner_coord, winner_q = winner
            chosen_orig = winner_record.orig_id
            chosen_local = winner_record.local_id
            chosen_coord = (fmt(winner_coord[0]), fmt(winner_coord[1]))
            chosen_q_text = fmt(winner_q)
            min_q = winner_q
            tie_ids = sorted(
                record.orig_id
                for record, coord in active_resolved
                if poly_eval(distance2_poly(self.spec.segment, coord), representative) == min_q
            )
            tie = len(tie_ids) > 1

        evidence: list[BoardEvidence] = []
        uncertainty: list[dict[str, Any]] = []
        for board in self.spec.boards:
            is_active = board in active
            state = self.states.get(board.orig_id, "unresolved")
            point_xy = self.spec.segment.point_at(representative)
            lb2 = dist2_point_bbox(point_xy, board.bbox)
            if not is_active:
                evidence.append(
                    BoardEvidence(
                        board.local_id, board.orig_id, board.role, "inactive",
                        lb_exact=fmt(lb2),
                    )
                )
                continue
            if state == "resolved" and board.orig_id in self.coords:
                coord = self.coords[board.orig_id]
                q = poly_eval(distance2_poly(self.spec.segment, coord), representative)
                evidence.append(
                    BoardEvidence(
                        board.local_id, board.orig_id, board.role, "resolved",
                        coord=(fmt(coord[0]), fmt(coord[1])),
                        q_exact=fmt(q), lb_exact=fmt(lb2), fetch_ok=True,
                    )
                )
            elif state == "bb_pruned":
                evidence.append(
                    BoardEvidence(
                        board.local_id, board.orig_id, board.role, "bb_pruned",
                        lb_exact=fmt(lb2), fetch_ok=False,
                        proof=self.prune_proofs.get(board.orig_id),
                    )
                )
            elif state == "unreadable":
                evidence.append(
                    BoardEvidence(
                        board.local_id, board.orig_id, board.role, "unreadable",
                        lb_exact=fmt(lb2), fetch_ok=False,
                        error=self.errors.get(board.orig_id),
                    )
                )
                challenge = self._challenge_for_atom(board, kind, lo, hi, active_resolved)
                if challenge["possible"]:
                    uncertainty.append(
                        {
                            "orig_id": board.orig_id,
                            "local_id": board.local_id,
                            "cold_object": board.cold_object_name(),
                            "reason": self.errors.get(board.orig_id),
                            "possible_change_ranges": challenge["ranges"],
                        }
                    )
            else:
                evidence.append(
                    BoardEvidence(
                        board.local_id, board.orig_id, board.role, state,
                        lb_exact=fmt(lb2),
                    )
                )

        status = "undecided" if uncertainty or winner is None and active else "unique"
        if winner is None and not active:
            status = "unique"
        return AtomVerdict(
            kind=kind,
            lo=lo,
            hi=hi,
            active_orig_ids=[board.orig_id for board in active],
            status=status,
            chosen_orig_id=chosen_orig,
            chosen_local_id=chosen_local,
            chosen_coord=chosen_coord,
            chosen_distance_sq=chosen_q_text,
            tie=tie,
            tie_orig_ids=tie_ids,
            evidence=evidence,
            uncertainty=uncertainty,
        )

    def _challenge_for_atom(
        self,
        candidate: BoardRecord,
        kind: str,
        lo: Fraction,
        hi: Fraction,
        active_resolved: list[tuple[BoardRecord, Point]],
    ) -> dict[str, Any]:
        if kind == "point":
            return self._point_challenge(candidate, lo, active_resolved)
        return self._open_challenge(candidate, lo, hi, active_resolved)

    def _build_transitions(self, atoms: list[AtomVerdict]) -> list[Transition]:
        crits = sorted({atom.lo for atom in atoms if atom.kind == "point"})
        point_by_station = {atom.lo: atom for atom in atoms if atom.kind == "point"}
        left_open: dict[Fraction, AtomVerdict] = {}
        right_open: dict[Fraction, AtomVerdict] = {}
        for atom in atoms:
            if atom.kind != "open":
                continue
            right_open[atom.lo] = atom
            left_open[atom.hi] = atom

        transitions: list[Transition] = []
        for index, station in enumerate(crits):
            if index == 0 or index == len(crits) - 1:
                continue
            point_atom = point_by_station[station]
            left_atom = left_open.get(station)
            right_atom = right_open.get(station)
            left_id = left_atom.chosen_orig_id if left_atom and left_atom.status == "unique" else None
            right_id = right_atom.chosen_orig_id if right_atom and right_atom.status == "unique" else None
            point_id = point_atom.chosen_orig_id if point_atom.status == "unique" else None
            tie_at_point = point_atom.tie

            is_approval_boundary = any(
                station in (board.approval.start, board.approval.end)
                for board in self.spec.boards
            )
            if left_id is not None and right_id is not None and left_id != right_id:
                kind = "approval_boundary" if is_approval_boundary else "geometric_crossover"
                detail = self._transition_detail(station, left_id, right_id, point_id, tie_at_point)
                transitions.append(
                    Transition(
                        station=station,
                        kind=kind,
                        left_orig=left_id,
                        right_orig=right_id,
                        point_holder_orig=point_id,
                        tie_at_point=tie_at_point,
                        detail=detail,
                    )
                )
            elif point_id is not None and point_id not in (left_id, right_id):
                transitions.append(
                    Transition(
                        station=station,
                        kind="boundary_point_only",
                        left_orig=left_id,
                        right_orig=right_id,
                        point_holder_orig=point_id,
                        tie_at_point=tie_at_point,
                        detail=(
                            f"station {fmt(station)} is the only approved point for board "
                            f"orig {point_id}; adjacent open intervals use orig "
                            f"{left_id if left_id is not None else right_id}"
                        ),
                    )
                )
        return transitions

    def _transition_detail(
        self,
        station: Fraction,
        left_id: int,
        right_id: int,
        point_id: int | None,
        tie_at_point: bool,
    ) -> str:
        parts = [f"switch at station x={fmt(station)} (exact {station})"]
        if tie_at_point:
            parts.append(
                f"distances tie exactly at the point; tie-break by original number "
                f"holds orig {point_id} at the boundary"
            )
        left_record = self.records.get(left_id)
        right_record = self.records.get(right_id)
        if left_record is not None and right_record is not None:
            equation = self._equation_text(left_record, right_record, station)
            if equation:
                parts.append(equation)
        return "; ".join(parts)

    def _equation_text(self, left: BoardRecord, right: BoardRecord, station: Fraction) -> str:
        if left.orig_id not in self.coords or right.orig_id not in self.coords:
            return ""
        q_left = distance2_poly(self.spec.segment, self.coords[left.orig_id])
        q_right = distance2_poly(self.spec.segment, self.coords[right.orig_id])
        if self.spec.segment.p0 == (Fraction(0), Fraction(0)) and self.spec.segment.p1 == (
            Fraction(10),
            Fraction(0),
        ):
            cl = self.coords[left.orig_id]
            cr = self.coords[right.orig_id]
            return (
                f"crossing solves (x-{fmt(cl[0])})^2+{fmt(cl[1])}^2 = "
                f"(x-{fmt(cr[0])})^2+{fmt(cr[1])}^2, root x={fmt(station)}"
            )
        roots = crossing_roots(q_left, q_right, station, station)
        if roots:
            return f"exact distance-equality root at s={fmt(roots[0])}"
        return ""

    def _build_uncertainties(self) -> list[dict[str, Any]]:
        uncertainties: list[dict[str, Any]] = []
        for board in self.spec.boards:
            if self.states.get(board.orig_id) != "unreadable":
                continue
            challenge = self.challenge_against_resolved(board)
            uncertainties.append(
                {
                    "orig_id": board.orig_id,
                    "local_id": board.local_id,
                    "role": board.role,
                    "cold_object": board.cold_object_name(),
                    "reason": self.errors.get(board.orig_id),
                    "bbox": board.bbox_list(),
                    "possible_change_ranges": challenge["ranges"],
                }
            )
        return uncertainties

    # ------------------------------------------------------------- point API

    def query_at(self, station: object) -> PointDecision:
        s = fr(station)
        point_xy = self.spec.segment.point_at(s)
        rtree_ids = list(self.directory.nearest_ids(point_xy, num_results=len(self.spec.boards)))
        order_index = {local_id: index for index, local_id in enumerate(rtree_ids)}

        active = [board for board in self.spec.boards if board.approval.contains(s)]
        candidates = sorted(
            active,
            key=lambda board: order_index.get(board.local_id, len(rtree_ids) + board.local_id),
        )

        evidence: list[BoardEvidence] = []
        uncertainty: list[dict[str, Any]] = []
        best: tuple[BoardRecord, Point, Fraction] | None = None
        resolved_q: dict[int, Fraction] = {}
        status = "unique"
        attempts_before = self.cold.attempts

        for board in candidates:
            lb2 = dist2_point_bbox(point_xy, board.bbox)
            if best is not None:
                winner_q = poly_eval(
                    distance2_poly(self.spec.segment, best[1]), s
                )
                if not proxy_better(lb2, board.orig_id, winner_q, best[0].orig_id):
                    evidence.append(
                        BoardEvidence(
                            board.local_id, board.orig_id, board.role, "bb_pruned_at_point",
                            lb_exact=fmt(lb2), fetch_ok=False,
                            proof={"against_orig_id": best[0].orig_id, "station": fmt(s)},
                        )
                    )
                    continue
            try:
                coordinate = self.cold.get(board.orig_id)
            except ColdObjectUnreadable as exc:
                evidence.append(
                    BoardEvidence(
                        board.local_id, board.orig_id, board.role, "unreadable",
                        lb_exact=fmt(lb2), fetch_ok=False, error=exc.reason,
                    )
                )
                uncertainty.append(
                    {
                        "orig_id": board.orig_id,
                        "local_id": board.local_id,
                        "cold_object": board.cold_object_name(),
                        "reason": exc.reason,
                        "station": fmt(s),
                        "bb_lower_bound_sq": fmt(lb2),
                    }
                )
                status = "undecided"
                continue

            q = dist2_points_safe(point_xy, coordinate)
            resolved_q[board.orig_id] = q
            self.coords.setdefault(board.orig_id, coordinate)
            self.records.setdefault(board.orig_id, board)
            evidence.append(
                BoardEvidence(
                    board.local_id, board.orig_id, board.role, "resolved",
                    coord=(fmt(coordinate[0]), fmt(coordinate[1])),
                    q_exact=fmt(q), lb_exact=fmt(lb2), fetch_ok=True,
                )
            )
            key = (q, board.orig_id)
            if best is None or key < (best[2], best[0].orig_id):
                best = (board, coordinate, q)

        chosen_orig = best[0].orig_id if best else None
        chosen_local = best[0].local_id if best else None
        chosen_coord = (fmt(best[1][0]), fmt(best[1][1])) if best else None
        chosen_distance = fmt(best[2]) if best else None
        tie_ids: list[int] = []
        tie = False
        if best is not None:
            min_q = best[2]
            tie_ids = sorted(
                orig_id
                for orig_id, q in resolved_q.items()
                if q == min_q
            )
            tie = len(tie_ids) > 1

        return PointDecision(
            station=s,
            xy=point_xy,
            backend=getattr(self.directory, "backend", "unknown"),
            rtree_order_local_ids=rtree_ids,
            status=status,
            chosen_orig_id=chosen_orig,
            chosen_local_id=chosen_local,
            chosen_coord=chosen_coord,
            chosen_distance=chosen_distance,
            tie=tie,
            tie_orig_ids=tie_ids,
            evidence=evidence,
            uncertainty=uncertainty,
            cold_attempts_before=attempts_before,
        )


def dist2_points_safe(left: Point, right: Point) -> Fraction:
    dx = left[0] - right[0]
    dy = left[1] - right[1]
    return dx * dx + dy * dy
