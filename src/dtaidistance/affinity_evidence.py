# -*- coding: UTF-8 -*-
"""Pair-level evidence for optimal affinity DTW alignments.

The coordinate convention is the same as :func:`dtaidistance.dtw.best_path`:
pair ``(i, j)`` contains the zero-based original sample indices
``s1[i]`` and ``s2[j]``.  The optional ``pair_one_based`` field makes the
one-based sample numbers explicit for downstream rules.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

Pair = Tuple[int, int]
Path = Tuple[Pair, ...]

STATUS_REQUIRED = "required"
STATUS_PARTIAL = "partial"
STATUS_SUBOPTIMAL = "suboptimal_reachable"
STATUS_UNREACHABLE = "unreachable"

_NEG_INF = float("-inf")


@dataclass(frozen=True)
class PathWitness:
    path: Path
    score: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": [list(pair) for pair in self.path],
            "path_one_based": [[i + 1, j + 1] for i, j in self.path],
            "score": self.score,
        }


@dataclass(frozen=True)
class PairEvidence:
    pair: Pair
    pair_one_based: Pair
    status: str
    on_optimal_path: bool
    reachable_on_complete_path: bool
    optimal_score: float
    best_containing_score: Optional[float]
    score_gap: Optional[float]
    excluding_optimal: bool
    containing_witness: Optional[PathWitness]
    excluding_witness: Optional[PathWitness]
    best_excluding_score: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pair": list(self.pair),
            "pair_one_based": list(self.pair_one_based),
            "status": self.status,
            "on_optimal_path": self.on_optimal_path,
            "reachable_on_complete_path": self.reachable_on_complete_path,
            "optimal_score": self.optimal_score,
            "best_containing_score": self.best_containing_score,
            "score_gap": self.score_gap,
            "excluding_optimal": self.excluding_optimal,
            "containing_witness": (
                self.containing_witness.to_dict()
                if self.containing_witness is not None
                else None
            ),
            "excluding_witness": (
                self.excluding_witness.to_dict()
                if self.excluding_witness is not None
                else None
            ),
            "best_excluding_score": self.best_excluding_score,
        }


@dataclass(frozen=True)
class MatrixAudit:
    existing_score: Optional[float]
    canonical_score: float
    atol: float
    score_matches: bool
    compatible: bool
    cross_validated: bool
    tail_issues: List[Dict[str, Any]]
    restart_cells: List[Dict[str, Any]]
    value_mismatch_count: int
    value_mismatches: List[Dict[str, Any]]
    notes: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "existing_score": self.existing_score,
            "canonical_score": self.canonical_score,
            "atol": self.atol,
            "score_matches": self.score_matches,
            "compatible": self.compatible,
            "cross_validated": self.cross_validated,
            "tail_issues": self.tail_issues,
            "restart_cells": self.restart_cells,
            "value_mismatch_count": self.value_mismatch_count,
            "value_mismatches": self.value_mismatches,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class AffinityPairReport:
    s1_length: int
    s2_length: int
    window: int
    penalty: float
    psi: Tuple[int, int, int, int]
    gamma: float
    tau: float
    delta: float
    delta_factor: float
    atol: float
    optimal_score: Optional[float]
    entries: Tuple[Pair, ...]
    terminals: Tuple[Pair, ...]
    legal_pairs: Tuple[Pair, ...]
    global_witness: Optional[PathWitness]
    pairs: Dict[Pair, PairEvidence]
    matrix_audit: Optional[MatrixAudit]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "s1_length": self.s1_length,
            "s2_length": self.s2_length,
            "window": self.window,
            "penalty": self.penalty,
            "psi": list(self.psi),
            "gamma": self.gamma,
            "tau": self.tau,
            "delta": self.delta,
            "delta_factor": self.delta_factor,
            "atol": self.atol,
            "optimal_score": self.optimal_score,
            "entries": [list(pair) for pair in self.entries],
            "terminals": [list(pair) for pair in self.terminals],
            "legal_pairs": [list(pair) for pair in self.legal_pairs],
            "global_witness": (
                self.global_witness.to_dict()
                if self.global_witness is not None
                else None
            ),
            "pairs": {
                f"{pair[0]},{pair[1]}": evidence.to_dict()
                for pair, evidence in self.pairs.items()
            },
            "matrix_audit": (
                self.matrix_audit.to_dict()
                if self.matrix_audit is not None
                else None
            ),
        }

    def required_pairs(self) -> List[Pair]:
        return [pair for pair, evidence in self.pairs.items()
                if evidence.status == STATUS_REQUIRED]

    def partial_pairs(self) -> List[Pair]:
        return [pair for pair, evidence in self.pairs.items()
                if evidence.status == STATUS_PARTIAL]

    def optimal_pairs(self) -> List[Pair]:
        return [pair for pair, evidence in self.pairs.items()
                if evidence.on_optimal_path]


def _as_values(sequence: Sequence[Any]) -> List[float]:
    try:
        return [float(value) for value in sequence]
    except (TypeError, ValueError) as exc:
        raise TypeError("s1 and s2 must be one-dimensional numeric sequences") from exc


def normalize_psi(psi: Optional[Sequence[int]]) -> Tuple[int, int, int, int]:
    if psi is None:
        return (0, 0, 0, 0)
    if isinstance(psi, (int, float)) and not isinstance(psi, bool):
        value = int(psi)
        return (value, value, value, value)
    try:
        values = tuple(psi)
    except TypeError as exc:
        raise TypeError("psi must be an integer or a four-element sequence") from exc
    if len(values) == 1:
        value = int(values[0])
        return (value, value, value, value)
    if len(values) != 4:
        raise ValueError("psi must contain four values: "
                         "(begin s1, end s1, begin s2, end s2)")
    normalized = tuple(int(value) for value in values)
    if any(value < 0 for value in normalized):
        raise ValueError("psi values must be non-negative")
    return normalized


def _window_intervals(n: int, m: int, window: int) -> List[Tuple[int, int]]:
    if window is None:
        window = max(n, m)
    window = int(window)
    first_extra = max(0, n - m)
    second_extra = max(0, m - n)
    intervals = []
    for i in range(n):
        begin = max(0, i - first_extra - window + 1)
        end = min(m, i + second_extra + window)
        intervals.append((begin, end))
    return intervals


def _boundary_sets(
    n: int,
    m: int,
    intervals: Sequence[Tuple[int, int]],
    psi: Tuple[int, int, int, int],
) -> Tuple[FrozenSet[Pair], FrozenSet[Pair]]:
    psi_1b, psi_1e, psi_2b, psi_2e = psi
    entries = set()

    for i in range(min(psi_1b + 1, n)):
        pair = (i, 0)
        begin, end = intervals[i]
        if begin <= 0 < end:
            entries.add(pair)

    for j in range(min(psi_2b + 1, m)):
        pair = (0, j)
        begin, end = intervals[0]
        if begin <= j < end:
            entries.add(pair)

    terminals = set()

    for offset in range(min(psi_1e + 1, n)):
        i = n - 1 - offset
        pair = (i, m - 1)
        begin, end = intervals[i]
        if begin <= m - 1 < end:
            terminals.add(pair)

    for offset in range(min(psi_2e + 1, m)):
        j = m - 1 - offset
        pair = (n - 1, j)
        begin, end = intervals[n - 1]
        if begin <= j < end:
            terminals.add(pair)

    return frozenset(entries), frozenset(terminals)


def affinity_value(x: float, y: float, gamma: float = 1.0) -> float:
    return math.exp(-float(gamma) * (float(x) - float(y)) ** 2)


def path_score(
    path: Path,
    weights: Mapping[Pair, float],
    penalty: float,
) -> float:
    if not path:
        return _NEG_INF
    score = weights[path[0]]
    for previous, current in zip(path, path[1:]):
        score += weights[current]
        di = current[0] - previous[0]
        dj = current[1] - previous[1]
        if (di, dj) in ((1, 0), (0, 1)):
            score -= penalty
        elif (di, dj) != (1, 1):
            raise ValueError(f"Illegal DTW step between {previous} and {current}")
    return score


def _forward_dp(
    values1: Sequence[float],
    values2: Sequence[float],
    intervals: Sequence[Tuple[int, int]],
    entries: FrozenSet[Pair],
    penalty: float,
    gamma: float,
    forbidden: FrozenSet[Pair] = frozenset(),
) -> Tuple[Dict[Pair, float], Dict[Pair, Optional[Pair]], Dict[Pair, float]]:
    n = len(values1)
    weights: Dict[Pair, float] = {}
    scores: Dict[Pair, float] = {}
    parents: Dict[Pair, Optional[Pair]] = {}

    for i in range(n):
        begin, end = intervals[i]
        for j in range(begin, end):
            pair = (i, j)
            if pair in forbidden:
                continue
            weight = affinity_value(values1[i], values2[j], gamma)
            weights[pair] = weight

            best_predecessor = _NEG_INF
            parent: Optional[Pair] = None
            if pair in entries:
                best_predecessor = 0.0
                parent = None

            candidates: List[Tuple[float, Optional[Pair]]] = []
            source_predecessor = (i - 1, j)
            if i > 0 and source_predecessor in scores:
                candidates.append((
                    scores[source_predecessor] - penalty,
                    source_predecessor,
                ))
            target_predecessor = (i, j - 1)
            if j > 0 and target_predecessor in scores:
                candidates.append((
                    scores[target_predecessor] - penalty,
                    target_predecessor,
                ))
            diagonal_predecessor = (i - 1, j - 1)
            if i > 0 and j > 0 and diagonal_predecessor in scores:
                candidates.append((scores[diagonal_predecessor],
                                   diagonal_predecessor))

            for candidate_score, candidate_parent in candidates:
                if candidate_score > best_predecessor:
                    best_predecessor = candidate_score
                    parent = candidate_parent

            if math.isinf(best_predecessor) and best_predecessor < 0:
                continue
            scores[pair] = weight + best_predecessor
            parents[pair] = parent

    return scores, parents, weights


def _backward_dp(
    values1: Sequence[float],
    values2: Sequence[float],
    intervals: Sequence[Tuple[int, int]],
    terminals: FrozenSet[Pair],
    penalty: float,
    gamma: float,
    weights: Mapping[Pair, float],
) -> Tuple[Dict[Pair, float], Dict[Pair, Optional[Pair]]]:
    n = len(values1)
    m = len(values2)
    suffix_scores: Dict[Pair, float] = {}
    next_parents: Dict[Pair, Optional[Pair]] = {}

    for i in range(n - 1, -1, -1):
        begin, end = intervals[i]
        for j in range(end - 1, begin - 1, -1):
            pair = (i, j)
            weight = weights[pair]
            best_continuation = _NEG_INF
            next_pair: Optional[Pair] = None

            if pair in terminals:
                best_continuation = 0.0
                next_pair = None

            diagonal_next = (i + 1, j + 1)
            if i + 1 < n and j + 1 < m and diagonal_next in suffix_scores:
                candidate = suffix_scores[diagonal_next]
                if candidate > best_continuation:
                    best_continuation = candidate
                    next_pair = diagonal_next

            source_next = (i + 1, j)
            if i + 1 < n and source_next in suffix_scores:
                candidate = suffix_scores[source_next] - penalty
                if candidate > best_continuation:
                    best_continuation = candidate
                    next_pair = source_next

            target_next = (i, j + 1)
            if j + 1 < m and target_next in suffix_scores:
                candidate = suffix_scores[target_next] - penalty
                if candidate > best_continuation:
                    best_continuation = candidate
                    next_pair = target_next

            if math.isinf(best_continuation) and best_continuation < 0:
                continue
            suffix_scores[pair] = weight + best_continuation
            next_parents[pair] = next_pair

    return suffix_scores, next_parents


def _reconstruct_prefix(pair: Pair, parents: Mapping[Pair, Optional[Pair]]) -> Path:
    reversed_path = [pair]
    current = pair
    while parents.get(current) is not None:
        current = parents[current]  # type: ignore[assignment]
        reversed_path.append(current)
    reversed_path.reverse()
    return tuple(reversed_path)


def _reconstruct_suffix(
    pair: Pair,
    next_parents: Mapping[Pair, Optional[Pair]],
) -> Path:
    path = [pair]
    current = pair
    while next_parents.get(current) is not None:
        current = next_parents[current]  # type: ignore[assignment]
        path.append(current)
    return tuple(path)


def _best_path(
    values1: Sequence[float],
    values2: Sequence[float],
    intervals: Sequence[Tuple[int, int]],
    entries: FrozenSet[Pair],
    terminals: FrozenSet[Pair],
    penalty: float,
    gamma: float,
    forbidden: FrozenSet[Pair] = frozenset(),
) -> Tuple[Optional[float], Optional[Path]]:
    scores, parents, weights = _forward_dp(
        values1, values2, intervals, entries, penalty, gamma, forbidden)
    terminal_scores = [(scores[terminal], terminal)
                       for terminal in terminals if terminal in scores]
    if not terminal_scores:
        return None, None
    _, terminal = max(terminal_scores, key=lambda item: item[0])
    prefix = _reconstruct_prefix(terminal, parents)
    score = path_score(prefix, weights, penalty)
    return score, prefix


def _strict_affinity_cells(
    values1: Sequence[float],
    values2: Sequence[float],
    window: int,
    penalty: float,
    psi: Tuple[int, int, int, int],
    gamma: float,
    tau: float,
    delta: float,
    delta_factor: float,
) -> Dict[Pair, float]:
    n = len(values1)
    m = len(values2)
    psi_1b, psi_1e, psi_2b, psi_2e = psi
    intervals = _window_intervals(n, m, window)
    matrix = [[_NEG_INF for _ in range(m + 1)] for _ in range(n + 1)]
    for j in range(min(psi_2b + 1, m + 1)):
        matrix[0][j] = 0.0
    for i in range(min(psi_1b + 1, n + 1)):
        matrix[i][0] = 0.0

    cells: Dict[Pair, float] = {}
    for i in range(n):
        old_row = i
        new_row = i + 1
        begin, end = intervals[i]
        for j in range(begin, end):
            pair = (i, j)
            affinity = affinity_value(values1[i], values2[j], gamma)
            previous = max(
                matrix[old_row][j],
                matrix[old_row][j + 1] - penalty,
                matrix[new_row][j] - penalty,
            )
            if affinity < tau:
                value = delta + delta_factor * previous
            else:
                value = affinity + previous
            matrix[new_row][j + 1] = value
            cells[pair] = value
    return cells


def audit_existing_affinity_matrix(
    s1: Sequence[Any],
    s2: Sequence[Any],
    *,
    window: int,
    penalty: float,
    psi: Optional[Sequence[int]],
    gamma: float = 1.0,
    tau: float = 0.0,
    delta: float = 0.0,
    delta_factor: float = 1.0,
    atol: float = 1e-12,
    existing_score: Optional[float] = None,
    existing_matrix: Any = None,
) -> MatrixAudit:
    values1 = _as_values(s1)
    values2 = _as_values(s2)
    n = len(values1)
    m = len(values2)
    normalized_psi = normalize_psi(psi)
    intervals = _window_intervals(n, m, window)
    entries, terminals = _boundary_sets(n, m, intervals, normalized_psi)

    canonical_score, _ = _best_path(
        values1, values2, intervals, entries, terminals,
        penalty, gamma,
    )
    canonical_score = canonical_score if canonical_score is not None else _NEG_INF
    strict_cells = _strict_affinity_cells(
        values1, values2, window, penalty, normalized_psi,
        gamma, tau, delta, delta_factor,
    )

    notes: List[str] = []
    tail_issues: List[Dict[str, Any]] = []
    restart_cells: List[Dict[str, Any]] = []
    value_mismatches: List[Dict[str, Any]] = []

    score = existing_score
    matrix = existing_matrix
    if matrix is None or score is None:
        from . import dtw

        try:
            score, matrix = dtw.warping_paths_affinity(
                values1,
                values2,
                window=window,
                penalty=penalty,
                psi=normalized_psi,
                psi_neg=False,
                gamma=gamma,
                tau=tau,
                delta=delta,
                delta_factor=delta_factor,
                use_c=False,
            )
        except Exception as exc:
            issue = {
                "type": "existing_affinity_unavailable",
                "error": repr(exc),
            }
            return MatrixAudit(
                existing_score=None,
                canonical_score=canonical_score,
                atol=atol,
                score_matches=False,
                compatible=False,
                cross_validated=False,
                tail_issues=[issue],
                restart_cells=[],
                value_mismatch_count=0,
                value_mismatches=[],
                notes=(
                    "The original dtaidistance affinity result could not be "
                    "computed for the supplied boundary settings.",
                ),
            )
    score = float(score)

    terminal_coordinates: List[Tuple[Pair, Pair, str]] = []
    psi_1b, psi_1e, psi_2b, psi_2e = normalized_psi
    ic = min(m, m + window - 1)
    for offset in range(min(psi_1e + 1, n)):
        pair = (n - 1 - offset, m - 1)
        coordinate = (n - offset, ic)
        terminal_coordinates.append((pair, coordinate, "end_s1"))
    for offset in range(min(psi_2e + 1, m)):
        pair = (n - 1, m - 1 - offset)
        coordinate = (n, m - offset)
        terminal_coordinates.append((pair, coordinate, "end_s2"))

    for pair, coordinate, axis in terminal_coordinates:
        begin, end = intervals[pair[0]]
        legal = begin <= pair[1] < end
        try:
            candidate_value = float(matrix[coordinate[0], coordinate[1]])
        except (IndexError, TypeError, ValueError):
            candidate_value = _NEG_INF
        if not legal:
            tail_issues.append({
                "type": "tail_candidate_outside_window",
                "axis": axis,
                "pair": list(pair),
                "matrix_coordinate": list(coordinate),
                "existing_value": candidate_value,
            })
        if not math.isfinite(candidate_value):
            tail_issues.append({
                "type": "tail_candidate_nonfinite",
                "axis": axis,
                "pair": list(pair),
                "matrix_coordinate": list(coordinate),
                "existing_value": candidate_value,
            })

    if not math.isfinite(score) and math.isfinite(canonical_score):
        tail_issues.append({
            "type": "existing_score_nonfinite",
            "existing_score": score,
            "canonical_score": canonical_score,
        })

    mismatch_count = 0
    for pair, strict_value in strict_cells.items():
        i, j = pair
        try:
            original_value = float(matrix[i + 1, j + 1])
        except (IndexError, TypeError, ValueError):
            original_value = _NEG_INF
        if not math.isfinite(original_value) or not math.isfinite(strict_value):
            if original_value != strict_value:
                mismatch_count += 1
                if len(value_mismatches) < 20:
                    value_mismatches.append({
                        "pair": list(pair),
                        "matrix_coordinate": [i + 1, j + 1],
                        "existing_value": original_value,
                        "strict_legal_value": strict_value,
                    })
            continue
        if abs(original_value - strict_value) > atol:
            mismatch_count += 1
            if len(value_mismatches) < 20:
                value_mismatches.append({
                    "pair": list(pair),
                    "matrix_coordinate": [i + 1, j + 1],
                    "existing_value": original_value,
                    "strict_legal_value": strict_value,
                })
        if original_value == 0.0 and strict_value < -atol:
            restart_cells.append({
                "pair": list(pair),
                "matrix_coordinate": [i + 1, j + 1],
                "existing_zero_value": original_value,
                "strict_legal_value": strict_value,
                "reason": "negative legal recurrence was clamped to zero and "
                          "can restart a path inside the matrix",
            })

    score_matches = math.isfinite(score) and abs(score - canonical_score) <= atol
    compatible = (
        score_matches
        and not tail_issues
        and not restart_cells
        and mismatch_count == 0
    )
    cross_validated = compatible

    if restart_cells:
        notes.append(
            "Existing affinity matrix contains internal zero-clamped cells; "
            "their zero values are not legal starts for an already started path."
        )
    if any(issue["type"] == "existing_score_nonfinite" for issue in tail_issues):
        notes.append(
            "Existing affinity end selection returned a non-finite score for "
            "the independent tail-psi configuration."
        )
    if not score_matches:
        notes.append(
            "Existing affinity score differs from the boundary-constrained "
            "legal-path optimum beyond the absolute tolerance."
        )
    if compatible:
        notes.append(
            "Existing affinity matrix matches the independent legal recurrence; "
            "cross-validation succeeded."
        )

    return MatrixAudit(
        existing_score=score,
        canonical_score=canonical_score,
        atol=atol,
        score_matches=score_matches,
        compatible=compatible,
        cross_validated=cross_validated,
        tail_issues=tail_issues,
        restart_cells=restart_cells,
        value_mismatch_count=mismatch_count,
        value_mismatches=value_mismatches,
        notes=tuple(notes),
    )


def analyze_affinity_pairs(
    s1: Sequence[Any],
    s2: Sequence[Any],
    pairs: Sequence[Pair],
    *,
    window: Optional[int] = None,
    penalty: float = 0.0,
    psi: Optional[Sequence[int]] = None,
    gamma: float = 1.0,
    tau: float = 0.0,
    delta: float = 0.0,
    delta_factor: float = 1.0,
    atol: float = 1e-12,
    compare_existing: bool = False,
) -> AffinityPairReport:
    """Classify requested original-sample pairs on all tied optimal paths.

    The DP only visits pairs inside the window band and the psi-approved
    entry/exit arms.  It never enumerates all paths and never treats a
    zero-clamped internal matrix cell as a new path start.
    """
    values1 = _as_values(s1)
    values2 = _as_values(s2)
    n = len(values1)
    m = len(values2)
    if n == 0 or m == 0:
        raise ValueError("s1 and s2 must be non-empty")
    if atol < 0:
        raise ValueError("atol must be non-negative")

    normalized_psi = normalize_psi(psi)
    if window is None:
        window = max(n, m)
    window = int(window)
    penalty = float(penalty)
    intervals = _window_intervals(n, m, window)
    entries, terminals = _boundary_sets(n, m, intervals, normalized_psi)

    forward_scores, forward_parents, weights = _forward_dp(
        values1, values2, intervals, entries, penalty, gamma)
    suffix_scores, suffix_parents = _backward_dp(
        values1, values2, intervals, terminals, penalty, gamma, weights)

    terminal_scores = [
        (forward_scores[terminal], terminal)
        for terminal in terminals
        if terminal in forward_scores
    ]
    if not terminal_scores:
        requested_evidence = {}
        for requested_pair in pairs:
            pair = (int(requested_pair[0]), int(requested_pair[1]))
            requested_evidence[pair] = PairEvidence(
                pair=pair,
                pair_one_based=(pair[0] + 1, pair[1] + 1),
                status=STATUS_UNREACHABLE,
                on_optimal_path=False,
                reachable_on_complete_path=False,
                optimal_score=_NEG_INF,
                best_containing_score=None,
                score_gap=None,
                excluding_optimal=False,
                containing_witness=None,
                excluding_witness=None,
                best_excluding_score=None,
            )
        return AffinityPairReport(
            s1_length=n,
            s2_length=m,
            window=window,
            penalty=penalty,
            psi=normalized_psi,
            gamma=float(gamma),
            tau=float(tau),
            delta=float(delta),
            delta_factor=float(delta_factor),
            atol=float(atol),
            optimal_score=None,
            entries=tuple(sorted(entries)),
            terminals=tuple(sorted(terminals)),
            legal_pairs=tuple(sorted(weights)),
            global_witness=None,
            pairs=requested_evidence,
            matrix_audit=None,
        )

    optimal_score = max(score for score, _ in terminal_scores)
    _, global_terminal = max(terminal_scores, key=lambda item: item[0])
    global_path = _reconstruct_prefix(global_terminal, forward_parents)
    global_score = path_score(global_path, weights, penalty)
    global_witness = PathWitness(path=global_path, score=global_score)

    audit = None
    if compare_existing:
        audit = audit_existing_affinity_matrix(
            values1, values2,
            window=window,
            penalty=penalty,
            psi=normalized_psi,
            gamma=gamma,
            tau=tau,
            delta=delta,
            delta_factor=delta_factor,
            atol=atol,
        )

    evidence_by_pair: Dict[Pair, PairEvidence] = {}
    for requested_pair in pairs:
        pair = (int(requested_pair[0]), int(requested_pair[1]))
        if pair not in weights:
            evidence_by_pair[pair] = PairEvidence(
                pair=pair,
                pair_one_based=(pair[0] + 1, pair[1] + 1),
                status=STATUS_UNREACHABLE,
                on_optimal_path=False,
                reachable_on_complete_path=False,
                optimal_score=optimal_score,
                best_containing_score=None,
                score_gap=None,
                excluding_optimal=False,
                containing_witness=None,
                excluding_witness=global_witness,
                best_excluding_score=global_score,
            )
            continue

        through_path: Optional[Path] = None
        through_score: Optional[float] = None
        if pair in forward_scores and pair in suffix_scores:
            prefix = _reconstruct_prefix(pair, forward_parents)
            suffix = _reconstruct_suffix(pair, suffix_parents)
            through_path = prefix + suffix[1:]
            through_score = path_score(through_path, weights, penalty)

        excluding_score, excluding_path = _best_path(
            values1, values2, intervals, entries, terminals,
            penalty, gamma, forbidden=frozenset({pair}),
        )
        excluding_tied = (
            excluding_score is not None
            and abs(excluding_score - optimal_score) <= atol
        )
        on_optimal = (
            through_score is not None
            and abs(through_score - optimal_score) <= atol
        )

        containing_witness = None
        if through_path is not None and through_score is not None:
            containing_witness = PathWitness(
                path=through_path, score=through_score)

        excluding_witness = None
        if excluding_tied and excluding_path is not None:
            excluding_witness = PathWitness(
                path=excluding_path, score=excluding_score)
        elif not on_optimal:
            excluding_witness = global_witness

        if through_score is None:
            status = STATUS_UNREACHABLE
            reachable = False
            score_gap = None
            best_containing = None
        elif on_optimal and excluding_tied:
            status = STATUS_PARTIAL
            reachable = True
            score_gap = 0.0
            best_containing = through_score
        elif on_optimal:
            status = STATUS_REQUIRED
            reachable = True
            score_gap = 0.0
            best_containing = through_score
        else:
            status = STATUS_SUBOPTIMAL
            reachable = True
            best_containing = through_score
            score_gap = optimal_score - through_score

        evidence_by_pair[pair] = PairEvidence(
            pair=pair,
            pair_one_based=(pair[0] + 1, pair[1] + 1),
            status=status,
            on_optimal_path=on_optimal,
            reachable_on_complete_path=reachable,
            optimal_score=optimal_score,
            best_containing_score=best_containing,
            score_gap=score_gap,
            excluding_optimal=excluding_tied,
            containing_witness=containing_witness,
            excluding_witness=excluding_witness,
            best_excluding_score=excluding_score,
        )

    return AffinityPairReport(
        s1_length=n,
        s2_length=m,
        window=window,
        penalty=penalty,
        psi=normalized_psi,
        gamma=float(gamma),
        tau=float(tau),
        delta=float(delta),
        delta_factor=float(delta_factor),
        atol=float(atol),
        optimal_score=optimal_score,
        entries=tuple(sorted(entries)),
        terminals=tuple(sorted(terminals)),
        legal_pairs=tuple(sorted(weights)),
        global_witness=global_witness,
        pairs=evidence_by_pair,
        matrix_audit=audit,
    )


analyze_pair_coverage = analyze_affinity_pairs
pair_evidence = analyze_affinity_pairs
