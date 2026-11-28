"""Data models for multi-station scan registration into a shared basemap.

A station scan keeps the acquisition pose of the scanner: every marker is
stored in that scan's own coordinates together with its original grid
row/column.  Source PCD files are never modified -- these models only carry
references and derived data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Tuple

import numpy as np
import numpy.typing as npt

from .geometry import rotation_matrix

RGB = Tuple[int, int, int]


@dataclass(frozen=True)
class CellRef:
    """Reference to one original grid cell of one station scan."""

    station: str
    row: int
    col: int
    flat_index: int

    def as_dict(self) -> Dict[str, object]:
        return {
            "station": self.station,
            "row": self.row,
            "col": self.col,
            "flat_index": self.flat_index,
        }


@dataclass
class Marker:
    """One detected marker in a station's own coordinate frame."""

    row: int
    col: int
    position: npt.NDArray[np.float64]
    rgb: Optional[RGB] = None
    object_id: Optional[int] = None

    def __post_init__(self) -> None:
        self.position = np.asarray(self.position, dtype=np.float64).reshape(3)

    def flat_index(self, width: int) -> int:
        return self.row * width + self.col


@dataclass
class StationScan:
    """A single scan: grid geometry, markers, empty cells and source PCD.

    `empty_cells` holds the flat grid indices of empty holes.  Empty holes
    are part of the scan's own convention and are never used to build
    correspondences.
    """

    name: str
    width: int
    height: int
    markers: List[Marker] = field(default_factory=list)
    empty_cells: FrozenSet[int] = frozenset()
    source_path: Optional[str] = None

    def flat_index(self, marker: Marker) -> int:
        return marker.flat_index(self.width)

    def marker_at(self, flat_index: int) -> Optional[Marker]:
        for marker in self.markers:
            if self.flat_index(marker) == flat_index:
                return marker
        return None

    def positions(self) -> npt.NDArray[np.float64]:
        if not self.markers:
            return np.empty((0, 3), dtype=np.float64)
        return np.vstack([marker.position for marker in self.markers])


@dataclass(frozen=True)
class PairLicense:
    """Calibration license for one ordered station pair ``(base, other)``.

    Attributes:
        other: The other station of the pair.
        allowed_angles: Cardinal angles of `other` relative to `base`.
        translation: Known displacement of `other` relative to `base`,
            if the calibration team supplied one. It applies to every
            allowed angle; use `translations_by_angle` when each angle has
            its own displacement.
        translations_by_angle: Optional per-angle displacement mapping.
            When supplied it takes precedence over `translation`.
        translation_tolerance: Maximum accepted deviation from the supplied
            translation. Ignored when no translation is supplied.
        cell_pairs: Explicitly licensed ``(base_flat, other_flat)`` cell
            pairs. ``None`` means no field correspondence list was supplied,
            so geometry governs; an empty set means nothing is licensed.
    """

    other: str
    allowed_angles: Tuple[int, ...]
    translation: Optional[npt.NDArray[np.float64]] = None
    translations_by_angle: Optional[Dict[int, npt.NDArray[np.float64]]] = None
    translation_tolerance: float = float("inf")
    cell_pairs: Optional[FrozenSet[Tuple[int, int]]] = None

    def __post_init__(self) -> None:
        if self.translation is not None:
            object.__setattr__(
                self, "translation", np.asarray(self.translation, dtype=np.float64).reshape(3)
            )
        if self.translations_by_angle is not None:
            normalized = {
                angle % 360: np.asarray(value, dtype=np.float64).reshape(3)
                for angle, value in self.translations_by_angle.items()
            }
            object.__setattr__(self, "translations_by_angle", normalized)
        angles = tuple(angle % 360 for angle in self.allowed_angles)
        object.__setattr__(self, "allowed_angles", angles)

    def translation_for(self, angle_degrees: int) -> Optional[npt.NDArray[np.float64]]:
        """Return the displacement associated with a specific angle."""

        angle = angle_degrees % 360
        if self.translations_by_angle is not None:
            return self.translations_by_angle.get(angle)
        return self.translation


@dataclass
class Calibration:
    """All calibration inputs: anchor pose, pair licenses and tolerances."""

    anchor: str
    pair_licenses: Dict[Tuple[str, str], PairLicense] = field(default_factory=dict)
    anchor_angle: int = 0
    position_tolerance: float = 1.0
    color_tolerance: float = 0.0

    def pair(self, base: str, other: str) -> Optional[PairLicense]:
        """Return the license of a pair, normalizing its direction."""

        if (base, other) in self.pair_licenses:
            return self.pair_licenses[(base, other)]

        reverse = self.pair_licenses.get((other, base))
        if reverse is None:
            return None

        reversed_pairs: Optional[FrozenSet[Tuple[int, int]]] = None
        if reverse.cell_pairs is not None:
            reversed_pairs = frozenset((b, a) for a, b in reverse.cell_pairs)

        reversed_by_angle: Optional[Dict[int, npt.NDArray[np.float64]]] = None
        if reverse.translations_by_angle is not None:
            reversed_by_angle = {}
            for reverse_angle, reverse_translation in reverse.translations_by_angle.items():
                forward_angle = (-reverse_angle) % 360
                reversed_by_angle[forward_angle] = (
                    -rotation_matrix(forward_angle) @ reverse_translation
                )

        reversed_translation: Optional[npt.NDArray[np.float64]] = None
        if reverse.translation is not None and len(reverse.allowed_angles) == 1:
            forward_angle = (-reverse.allowed_angles[0]) % 360
            reversed_translation = -rotation_matrix(forward_angle) @ reverse.translation

        return PairLicense(
            other=other,
            allowed_angles=tuple((-angle) % 360 for angle in reverse.allowed_angles),
            translation=reversed_translation,
            translations_by_angle=reversed_by_angle,
            translation_tolerance=reverse.translation_tolerance,
            cell_pairs=reversed_pairs,
        )

    def stations(self) -> List[str]:
        names = {self.anchor}
        for (base, other), license_ in self.pair_licenses.items():
            names.add(base)
            names.add(other)
            names.add(license_.other)
        return sorted(names)


@dataclass(frozen=True)
class MatchEdge:
    """A licensed marker match between two stations."""

    station_a: str
    cell_a: int
    station_b: str
    cell_b: int
    distance: float
    object_id_a: Optional[int] = None
    object_id_b: Optional[int] = None

    def key(self) -> Tuple[str, str]:
        return tuple(sorted((self.station_a, self.station_b)))  # type: ignore[return-value]

    def as_dict(self) -> Dict[str, object]:
        return {
            "station_a": self.station_a,
            "cell_a": self.cell_a,
            "station_b": self.station_b,
            "cell_b": self.cell_b,
            "distance": self.distance,
            "object_id_a": self.object_id_a,
            "object_id_b": self.object_id_b,
        }


@dataclass
class PoseSolution:
    """One internally consistent assignment of poses to every station."""

    angles: Dict[str, int]
    translations: Dict[str, npt.NDArray[np.float64]]
    edges: List[MatchEdge]
    score: int

    def edge_keys(self) -> FrozenSet[Tuple[str, int, str, int]]:
        return frozenset(
            (edge.station_a, edge.cell_a, edge.station_b, edge.cell_b) for edge in self.edges
        )


@dataclass
class Observation:
    """One station's view of a basemap landmark, retaining provenance."""

    station: str
    row: int
    col: int
    flat_index: int
    source_path: Optional[str]
    angle_degrees: int
    translation: List[float]
    local_position: List[float]
    map_position: List[float]
    object_id: Optional[int] = None
    rgb: Optional[RGB] = None

    def cell_ref(self) -> CellRef:
        return CellRef(self.station, self.row, self.col, self.flat_index)

    def as_dict(self) -> Dict[str, object]:
        return {
            "station": self.station,
            "cell": CellRef(self.station, self.row, self.col, self.flat_index).as_dict(),
            "source_pcd": self.source_path,
            "used_pose": {
                "angle_degrees": self.angle_degrees,
                "translation": self.translation,
            },
            "local_position": self.local_position,
            "map_position": self.map_position,
            "object_id": self.object_id,
            "rgb": list(self.rgb) if self.rgb is not None else None,
        }


@dataclass
class Landmark:
    """One entry of the shared basemap."""

    landmark_id: int
    position: npt.NDArray[np.float64]
    observations: List[Observation] = field(default_factory=list)
    rgb: Optional[RGB] = None
    object_id: Optional[int] = None
    committed: bool = True
    note: Optional[str] = None

    def stations(self) -> List[str]:
        return sorted({observation.station for observation in self.observations})

    def as_dict(self) -> Dict[str, object]:
        return {
            "landmark_id": self.landmark_id,
            "map_position": [float(v) for v in self.position],
            "rgb": list(self.rgb) if self.rgb is not None else None,
            "object_id": self.object_id,
            "committed": self.committed,
            "note": self.note,
            "observations": [observation.as_dict() for observation in self.observations],
        }


@dataclass
class ManualReview:
    """A cell that cannot safely be recognized as one object yet."""

    cells: List[CellRef]
    reason: str
    evidence: List[Dict[str, object]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, object]:
        return {
            "cells": [cell.as_dict() for cell in self.cells],
            "reason": self.reason,
            "evidence": self.evidence,
        }
