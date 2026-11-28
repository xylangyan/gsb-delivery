"""Enumerate licensed station poses and commit only unambiguous matches.

The solver never edits source scans.  It works on :class:`StationScan`
markers, keeps every marker's original grid cell, and records which pose was
finally used, so a basemap landmark can always be traced back to the exact
row/column of the scan that produced it.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import numpy.typing as npt

from .geometry import CARDINAL_ANGLES, Pose, fit_translation, rotation_matrix
from .models import (
    RGB,
    Calibration,
    CellRef,
    Landmark,
    ManualReview,
    Marker,
    MatchEdge,
    Observation,
    PairLicense,
    PoseSolution,
    StationScan,
)

Node = Tuple[str, int]


@dataclass
class _PairAngleResult:
    relative_angle: int
    translation: npt.NDArray[np.float64]
    edges: List[MatchEdge]


@dataclass
class BasemapResult:
    """Output of a basemap build."""

    landmarks: List[Landmark]
    reviews: List[ManualReview]
    poses: Dict[str, Pose]
    solutions: List[PoseSolution]
    scans: Dict[str, StationScan]

    def committed_landmarks(self) -> List[Landmark]:
        return [landmark for landmark in self.landmarks if landmark.committed]

    def cell_to_landmark(self) -> Dict[Node, int]:
        mapping: Dict[Node, int] = {}
        for landmark in self.landmarks:
            for observation in landmark.observations:
                mapping[(observation.station, observation.flat_index)] = landmark.landmark_id
        return mapping

    def to_dict(self) -> Dict[str, object]:
        return {
            "landmarks": [landmark.as_dict() for landmark in self.landmarks],
            "manual_reviews": [review.as_dict() for review in self.reviews],
            "used_poses": [
                {
                    "station": station,
                    "angle_degrees": pose.angle_degrees,
                    "translation": [float(v) for v in pose.translation],
                }
                for station, pose in sorted(self.poses.items())
            ],
            "pose_solutions": [
                {
                    "angles": dict(solution.angles),
                    "translations": {
                        station: [float(v) for v in translation]
                        for station, translation in sorted(solution.translations.items())
                    },
                    "score": solution.score,
                    "edges": [edge.as_dict() for edge in solution.edges],
                }
                for solution in self.solutions
            ],
        }


def _color_distance(rgb_a: Optional[RGB], rgb_b: Optional[RGB]) -> float:
    if rgb_a is None or rgb_b is None:
        return 0.0
    return float(max(abs(channel_a - channel_b) for channel_a, channel_b in zip(rgb_a, rgb_b)))


def _identity_compatible(marker_a: Marker, marker_b: Marker) -> bool:
    if marker_a.object_id is None or marker_b.object_id is None:
        return True
    return marker_a.object_id == marker_b.object_id


class _UnionFind:
    def __init__(self, nodes: Sequence[Node]) -> None:
        self.parent: Dict[Node, Node] = {node: node for node in nodes}

    def find(self, node: Node) -> Node:
        root = node
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[node] != node:
            self.parent[node], node = root, self.parent[node]
        return root

    def union(self, left: Node, right: Node) -> None:
        self.parent[self.find(left)] = self.find(right)


def _candidate_angle_sets(
    calibration: Calibration, station_names: List[str]
) -> Dict[str, Tuple[int, ...]]:
    """Propagate licensed relative angles outwards from the anchored station."""

    candidates: Dict[str, set[int]] = {calibration.anchor: {calibration.anchor_angle % 360}}
    pending = [calibration.anchor]
    seen_pairs: set[Tuple[str, str]] = set()

    while pending:
        base = pending.pop(0)
        for other in station_names:
            if other == base:
                continue
            pair_key = tuple(sorted((base, other)))
            if pair_key in seen_pairs:
                continue
            license_ = calibration.pair(base, other)
            if license_ is None:
                continue
            seen_pairs.add(pair_key)  # type: ignore[arg-type]
            if base not in candidates:
                continue
            propagated = {
                (base_angle + relative) % 360
                for base_angle in candidates[base]
                for relative in license_.allowed_angles
            }
            candidates[other] = candidates.get(other, set(CARDINAL_ANGLES)) & propagated
            if other not in pending:
                pending.append(other)

    missing = [name for name in station_names if name not in candidates or not candidates[name]]
    if missing:
        raise ValueError(
            f"Stations {missing} cannot be tied back to anchor {calibration.anchor!r} "
            "through the supplied pair licenses"
        )

    return {name: tuple(sorted(candidates[name])) for name in station_names}


def _greedy_one_to_one(edges: List[MatchEdge]) -> List[MatchEdge]:
    used_a: set[int] = set()
    used_b: set[int] = set()
    selected: List[MatchEdge] = []
    for edge in sorted(edges, key=lambda item: (item.distance, item.cell_a, item.cell_b)):
        if edge.cell_a in used_a or edge.cell_b in used_b:
            continue
        used_a.add(edge.cell_a)
        used_b.add(edge.cell_b)
        selected.append(edge)
    return selected


@dataclass(frozen=True)
class _MatchConfig:
    position_tolerance: float
    color_tolerance: float


@dataclass(frozen=True)
class _PairGeometry:
    base_name: str
    other_name: str
    base_markers: Dict[int, Marker]
    other_markers: Dict[int, Marker]
    rotation: npt.NDArray[np.float64]
    config: _MatchConfig


def _licensed_pairs(
    license_: PairLicense,
    base_scan: StationScan,
    other_scan: StationScan,
    geometry: _PairGeometry,
) -> Optional[List[Tuple[int, int]]]:
    if license_.cell_pairs is None:
        return None
    return [
        (base_cell, other_cell)
        for base_cell, other_cell in sorted(license_.cell_pairs)
        if base_cell in geometry.base_markers
        and other_cell in geometry.other_markers
        and base_cell not in base_scan.empty_cells
        and other_cell not in other_scan.empty_cells
    ]


def _cluster_translation(
    pairs: List[Tuple[int, int]], geometry: _PairGeometry
) -> npt.NDArray[np.float64]:
    implied = np.vstack(
        [
            geometry.base_markers[base_cell].position
            - geometry.rotation @ geometry.other_markers[other_cell].position
            for base_cell, other_cell in pairs
        ]
    )
    clusters: List[npt.NDArray[np.float64]] = []
    for candidate in implied:
        for cluster in clusters:
            if np.linalg.norm(candidate - cluster) <= geometry.config.position_tolerance:
                break
        else:
            clusters.append(candidate)
    return max(
        clusters,
        key=lambda cluster: int(
            np.sum(np.linalg.norm(implied - cluster, axis=1) <= geometry.config.position_tolerance)
        ),
    )


def _candidate_edges(
    pair_iter: List[Tuple[int, int]],
    geometry: _PairGeometry,
    translation: npt.NDArray[np.float64],
) -> List[MatchEdge]:
    edges: List[MatchEdge] = []
    for base_cell, other_cell in pair_iter:
        base_marker = geometry.base_markers[base_cell]
        other_marker = geometry.other_markers[other_cell]
        if not _identity_compatible(base_marker, other_marker):
            continue
        if _color_distance(base_marker.rgb, other_marker.rgb) > geometry.config.color_tolerance:
            continue
        distance = float(
            np.linalg.norm(
                base_marker.position - (geometry.rotation @ other_marker.position + translation)
            )
        )
        if distance <= geometry.config.position_tolerance:
            edges.append(
                MatchEdge(
                    geometry.base_name,
                    base_cell,
                    geometry.other_name,
                    other_cell,
                    distance,
                    base_marker.object_id,
                    other_marker.object_id,
                )
            )
    return edges


def _pair_edges_for_angle(
    base_scan: StationScan,
    other_scan: StationScan,
    license_: PairLicense,
    relative_angle: int,
    config: _MatchConfig,
) -> _PairAngleResult:
    rotation = rotation_matrix(relative_angle)
    geometry = _PairGeometry(
        base_name=base_scan.name,
        other_name=other_scan.name,
        base_markers={base_scan.flat_index(marker): marker for marker in base_scan.markers},
        other_markers={other_scan.flat_index(marker): marker for marker in other_scan.markers},
        rotation=rotation,
        config=config,
    )

    pairs = _licensed_pairs(license_, base_scan, other_scan, geometry)
    supplied_translation = license_.translation_for(relative_angle)
    if pairs is None and supplied_translation is None:
        raise ValueError(
            f"License between {base_scan.name!r} and {other_scan.name!r} supplies neither a "
            "translation nor licensed cell pairs; correspondences cannot be seeded"
        )

    if supplied_translation is not None:
        translation = supplied_translation.copy()
    elif pairs:
        translation = _cluster_translation(pairs, geometry)
    else:
        return _PairAngleResult(relative_angle, np.zeros(3), [])

    if pairs is None:
        pair_iter = [
            (base_cell, other_cell)
            for base_cell in geometry.base_markers
            if base_cell not in base_scan.empty_cells
            for other_cell in geometry.other_markers
            if other_cell not in other_scan.empty_cells
        ]
    else:
        pair_iter = pairs

    candidate_edges = _candidate_edges(pair_iter, geometry, translation)
    edges = _greedy_one_to_one(candidate_edges)

    if edges:
        source = np.vstack([geometry.other_markers[edge.cell_b].position for edge in edges])
        target = np.vstack([geometry.base_markers[edge.cell_a].position for edge in edges])
        fitted = fit_translation(source, target, relative_angle)
        if np.isfinite(license_.translation_tolerance) and supplied_translation is not None:
            if np.linalg.norm(fitted - supplied_translation) > license_.translation_tolerance:
                return _PairAngleResult(relative_angle, translation, [])
        translation = fitted
        verified: List[MatchEdge] = []
        for edge in edges:
            distance = float(
                np.linalg.norm(
                    geometry.base_markers[edge.cell_a].position
                    - (rotation @ geometry.other_markers[edge.cell_b].position + translation)
                )
            )
            if distance <= config.position_tolerance:
                verified.append(
                    MatchEdge(
                        edge.station_a,
                        edge.cell_a,
                        edge.station_b,
                        edge.cell_b,
                        distance,
                        edge.object_id_a,
                        edge.object_id_b,
                    )
                )
        edges = verified

    return _PairAngleResult(relative_angle, translation, edges)


def _propagate_translations(
    anchor: str,
    assignment: Dict[str, int],
    station_names: List[str],
    pair_results: Dict[Tuple[str, str], Dict[int, _PairAngleResult]],
) -> Dict[str, npt.NDArray[np.float64]]:
    """Propagate global translations from the zero-translation anchor."""

    translations: Dict[str, npt.NDArray[np.float64]] = {anchor: np.zeros(3, dtype=np.float64)}
    pending = [anchor]
    while pending:
        base = pending.pop(0)
        for other in station_names:
            if other == base or other in translations:
                continue
            pair_key = (base, other) if base < other else (other, base)
            by_angle = pair_results.get(pair_key)
            if by_angle is None:
                continue
            relative = (assignment[other] - assignment[base]) % 360
            result = by_angle.get(relative)
            if result is None or not result.edges:
                continue
            if base < other:
                local_translation = result.translation
            else:
                local_translation = -rotation_matrix(result.relative_angle).T @ result.translation
            translations[other] = (
                translations[base] + rotation_matrix(assignment[base]) @ local_translation
            )
            pending.append(other)

    for station in station_names:
        translations.setdefault(station, np.zeros(3, dtype=np.float64))
    return translations


def _build_solution(
    assignment: Dict[str, int],
    scans: Dict[str, StationScan],
    pair_results: Dict[Tuple[str, str], Dict[int, _PairAngleResult]],
    calibration: Calibration,
) -> PoseSolution:
    anchor = calibration.anchor
    station_names = sorted(scans)
    translations = _propagate_translations(anchor, assignment, station_names, pair_results)
    poses = {
        station: Pose(station, assignment[station], translations[station])
        for station in station_names
    }

    verified_by_pair: Dict[Tuple[str, str], List[MatchEdge]] = {}
    for (base, other), by_angle in pair_results.items():
        relative = (assignment[other] - assignment[base]) % 360
        result = by_angle.get(relative)
        if result is None:
            continue
        pair_edges: List[MatchEdge] = []
        for edge in result.edges:
            marker_a = scans[edge.station_a].marker_at(edge.cell_a)
            marker_b = scans[edge.station_b].marker_at(edge.cell_b)
            if marker_a is None or marker_b is None:
                continue
            distance = float(
                np.linalg.norm(
                    poses[edge.station_a].apply(marker_a.position)
                    - poses[edge.station_b].apply(marker_b.position)
                )
            )
            if distance <= calibration.position_tolerance:
                pair_edges.append(
                    MatchEdge(
                        edge.station_a,
                        edge.cell_a,
                        edge.station_b,
                        edge.cell_b,
                        distance,
                        marker_a.object_id,
                        marker_b.object_id,
                    )
                )
        # One marker is registered once per station but may be seen once by
        # every other station, so the one-to-one constraint is per pair.
        verified_by_pair[(base, other)] = _greedy_one_to_one(pair_edges)

    edges = [edge for pair_edges in verified_by_pair.values() for edge in pair_edges]
    return PoseSolution(assignment, translations, edges, len(edges))


def _commit_edges(
    solutions: List[PoseSolution], scans: Dict[str, StationScan]
) -> Tuple[List[MatchEdge], List[ManualReview]]:
    edge_sets = [solution.edge_keys() for solution in solutions]
    common = set.intersection(*(set(keys) for keys in edge_sets))

    edge_lookup: Dict[Tuple[str, int, str, int], MatchEdge] = {}
    for solution in solutions:
        for edge in solution.edges:
            edge_lookup[(edge.station_a, edge.cell_a, edge.station_b, edge.cell_b)] = edge

    stable: List[MatchEdge] = []
    for key in sorted(common):
        edge = edge_lookup[key]
        marker_a = scans[edge.station_a].marker_at(edge.cell_a)
        marker_b = scans[edge.station_b].marker_at(edge.cell_b)
        if (
            marker_a is not None
            and marker_b is not None
            and not _identity_compatible(marker_a, marker_b)
        ):
            continue
        stable.append(edge)

    reviews: List[ManualReview] = []
    if len(solutions) > 1:
        partners: Dict[Node, set[Node]] = {}
        for solution in solutions:
            seen: Dict[Node, Node] = {}
            for edge in solution.edges:
                seen[(edge.station_a, edge.cell_a)] = (edge.station_b, edge.cell_b)
                seen[(edge.station_b, edge.cell_b)] = (edge.station_a, edge.cell_a)
            for cell, partner in seen.items():
                partners.setdefault(cell, set()).add(partner)

        ambiguous_cells = {cell for cell, targets in partners.items() if len(targets) > 1}
        if ambiguous_cells:
            involved: set[Node] = set(ambiguous_cells)
            for cell in ambiguous_cells:
                involved.update(partners[cell])

            review_cells: List[CellRef] = []
            for station, flat_index in sorted(involved):
                marker = scans[station].marker_at(flat_index)
                if marker is None:
                    continue
                review_cells.append(CellRef(station, marker.row, marker.col, flat_index))

            evidence = [
                {
                    "solution_index": solution_index,
                    "angles": dict(solution.angles),
                    "translations": {
                        station: [float(v) for v in translation]
                        for station, translation in sorted(solution.translations.items())
                    },
                    "edges": [edge.as_dict() for edge in solution.edges],
                }
                for solution_index, solution in enumerate(solutions)
            ]
            reviews.append(
                ManualReview(
                    cells=review_cells,
                    reason="equally strong pose explanations match three edges but map one "
                    "station's cell to different objects; left for manual decision",
                    evidence=evidence,
                )
            )
            stable = [
                edge
                for edge in stable
                if (edge.station_a, edge.cell_a) not in involved
                and (edge.station_b, edge.cell_b) not in involved
            ]

    return stable, reviews


def _identity_collisions(
    scans: Dict[str, StationScan], poses: Dict[str, Pose], tolerance: float
) -> List[ManualReview]:
    """Coincident map positions carrying different fixed object ids."""

    placed: List[Tuple[Node, npt.NDArray[np.float64], Marker]] = []
    for scan in scans.values():
        for marker in scan.markers:
            node = (scan.name, scan.flat_index(marker))
            placed.append((node, poses[scan.name].apply(marker.position).reshape(3), marker))

    reviews: List[ManualReview] = []
    for index in range(len(placed)):
        for later in range(index + 1, len(placed)):
            (node_a, position_a, marker_a) = placed[index]
            (node_b, position_b, marker_b) = placed[later]
            if marker_a.object_id is None or marker_b.object_id is None:
                continue
            if marker_a.object_id == marker_b.object_id:
                continue
            if np.linalg.norm(position_a - position_b) > tolerance:
                continue
            reviews.append(
                ManualReview(
                    cells=[
                        CellRef(node_a[0], marker_a.row, marker_a.col, node_a[1]),
                        CellRef(node_b[0], marker_b.row, marker_b.col, node_b[1]),
                    ],
                    reason="coincident map positions carry different fixed object ids",
                    evidence=[
                        {
                            "station": node_a[0],
                            "object_id": marker_a.object_id,
                            "map_position": [float(v) for v in position_a],
                        },
                        {
                            "station": node_b[0],
                            "object_id": marker_b.object_id,
                            "map_position": [float(v) for v in position_b],
                        },
                    ],
                )
            )
    return reviews


def _enforce_single_cell_per_station(
    edges: List[MatchEdge], scans: Dict[str, StationScan]
) -> Tuple[List[MatchEdge], List[ManualReview]]:
    """Reject edges that would merge two different cells of one station.

    A station contributes at most one original cell to one landmark, so
    transitive closure must never identify two distinct cells of the same
    station. Conflicting edges are dropped and handed to manual review.
    """

    union_find = _UnionFind(
        [(scan.name, scan.flat_index(marker)) for scan in scans.values() for marker in scan.markers]
    )
    kept: List[MatchEdge] = []
    reviews: List[ManualReview] = []
    for edge in sorted(edges, key=lambda item: (item.distance, item.station_a, item.cell_a)):
        left = (edge.station_a, edge.cell_a)
        right = (edge.station_b, edge.cell_b)
        root_left = union_find.find(left)
        root_right = union_find.find(right)
        if root_left == root_right:
            kept.append(edge)
            continue

        def group_station_cells(root: Node) -> Dict[str, set[int]]:
            cells: Dict[str, set[int]] = {}
            for node in union_find.parent:
                if union_find.find(node) == root:
                    cells.setdefault(node[0], set()).add(node[1])
            return cells

        left_cells = group_station_cells(root_left)
        right_cells = group_station_cells(root_right)
        overlap = {
            station
            for station in left_cells.keys() & right_cells.keys()
            if left_cells[station] != right_cells[station]
        }
        if overlap:
            review_cells: List[CellRef] = []
            for node in sorted({left, right}):
                node_marker = scans[node[0]].marker_at(node[1])
                if node_marker is None:
                    continue
                review_cells.append(CellRef(node[0], node_marker.row, node_marker.col, node[1]))
            reviews.append(
                ManualReview(
                    cells=review_cells,
                    reason="merging this match would identify two different cells of the "
                    f"same station(s) {sorted(overlap)}; left for manual decision",
                    evidence=[edge.as_dict()],
                )
            )
            continue
        union_find.union(left, right)
        kept.append(edge)

    return kept, reviews


def _build_landmarks(
    scans: Dict[str, StationScan],
    poses: Dict[str, Pose],
    stable_edges: List[MatchEdge],
) -> List[Landmark]:
    nodes: List[Node] = []
    for scan in scans.values():
        for marker in scan.markers:
            nodes.append((scan.name, scan.flat_index(marker)))

    union_find = _UnionFind(nodes)
    for edge in stable_edges:
        union_find.union((edge.station_a, edge.cell_a), (edge.station_b, edge.cell_b))

    groups: Dict[Node, List[Node]] = {}
    for node in nodes:
        groups.setdefault(union_find.find(node), []).append(node)
    landmarks: List[Landmark] = []
    for landmark_id, root in enumerate(sorted(groups), start=1):
        members = groups[root]
        observations: List[Observation] = []
        map_positions: List[npt.NDArray[np.float64]] = []
        rgbs: List[RGB] = []
        object_ids: List[int] = []
        stations_seen: set[str] = set()
        for station, flat_index in sorted(members):
            scan = scans[station]
            station_marker = scan.marker_at(flat_index)
            if station_marker is None or station in stations_seen:
                continue
            stations_seen.add(station)
            map_position = poses[station].apply(station_marker.position).reshape(3)
            map_positions.append(map_position)
            if station_marker.rgb is not None:
                rgbs.append(station_marker.rgb)
            if station_marker.object_id is not None:
                object_ids.append(station_marker.object_id)
            observations.append(
                Observation(
                    station=station,
                    row=station_marker.row,
                    col=station_marker.col,
                    flat_index=flat_index,
                    source_path=scan.source_path,
                    angle_degrees=poses[station].angle_degrees,
                    translation=[float(v) for v in poses[station].translation],
                    local_position=[float(v) for v in station_marker.position],
                    map_position=[float(v) for v in map_position],
                    object_id=station_marker.object_id,
                    rgb=station_marker.rgb,
                )
            )

        rgb = rgbs[0] if rgbs and all(color == rgbs[0] for color in rgbs) else None
        object_id = object_ids[0] if object_ids and len(set(object_ids)) == 1 else None
        landmarks.append(
            Landmark(
                landmark_id=landmark_id,
                position=np.mean(np.vstack(map_positions), axis=0),
                observations=observations,
                rgb=rgb,
                object_id=object_id,
                committed=True,
            )
        )

    return landmarks


def build_basemap(scans: Sequence[StationScan], calibration: Calibration) -> BasemapResult:
    """Build the shared basemap under the calibration licenses.

    Only correspondences whose position and object identity agree across
    every equally-good pose explanation are committed; every competing
    explanation is retained as evidence on a manual-review record.
    """

    scan_map = {scan.name: scan for scan in scans}
    if calibration.anchor not in scan_map:
        raise ValueError(f"Anchor station {calibration.anchor!r} is missing from the scans")

    station_names = sorted(scan_map)
    angle_sets = _candidate_angle_sets(calibration, station_names)

    pair_results: Dict[Tuple[str, str], Dict[int, _PairAngleResult]] = {}
    for base in station_names:
        for other in station_names:
            if base >= other:
                continue
            license_ = calibration.pair(base, other)
            if license_ is None:
                continue
            pair_results[(base, other)] = {
                angle: _pair_edges_for_angle(
                    scan_map[base],
                    scan_map[other],
                    license_,
                    angle,
                    _MatchConfig(
                        calibration.position_tolerance,
                        calibration.color_tolerance,
                    ),
                )
                for angle in license_.allowed_angles
            }

    solutions: List[PoseSolution] = []
    for angle_values in product(*(angle_sets[name] for name in station_names)):
        assignment = dict(zip(station_names, angle_values))
        if not all(
            (assignment[other] - assignment[base]) % 360
            in calibration.pair(base, other).allowed_angles  # type: ignore[union-attr]
            for (base, other) in pair_results
        ):
            continue
        solutions.append(_build_solution(assignment, scan_map, pair_results, calibration))

    if not solutions:
        raise ValueError("No pose assignment satisfies the supplied pair licenses")

    best_score = max(solution.score for solution in solutions)
    best = [solution for solution in solutions if solution.score == best_score]
    best.sort(
        key=lambda solution: (
            tuple(solution.angles[name] for name in station_names),
            sum(float(edge.distance) for edge in solution.edges),
        )
    )
    primary = best[0]

    stable_edges, reviews = _commit_edges(best, scan_map)
    stable_edges, consistency_reviews = _enforce_single_cell_per_station(stable_edges, scan_map)
    reviews.extend(consistency_reviews)
    poses = {
        name: Pose(name, primary.angles[name], primary.translations[name]) for name in station_names
    }
    reviews.extend(_identity_collisions(scan_map, poses, calibration.position_tolerance))
    landmarks = _build_landmarks(scan_map, poses, stable_edges)

    return BasemapResult(
        landmarks=landmarks,
        reviews=reviews,
        poses=poses,
        solutions=best,
        scans=scan_map,
    )
