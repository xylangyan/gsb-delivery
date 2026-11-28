"""Rigid, vertical-axis-only transforms between scan stations and the basemap.

Every accepted station pose is a right-angle rotation around the shared
vertical (z) axis followed by a translation.  The rotation angle is one of
0/90/180/270 degrees, matching the notched base directions the calibration
team can actually supply.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

# Right-angle rotation matrices around the z axis, indexed by quadrant:
# index k rotates by k * 90 degrees counter-clockwise in the xy plane.
_QUADRANT_ROTATIONS: tuple[npt.NDArray[np.float64], ...] = tuple(
    np.array(
        [
            [math.cos(math.pi / 2.0 * k), -math.sin(math.pi / 2.0 * k), 0.0],
            [math.sin(math.pi / 2.0 * k), math.cos(math.pi / 2.0 * k), 0.0],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    for k in range(4)
)

CARDINAL_ANGLES = (0, 90, 180, 270)


def rotation_matrix(angle_degrees: int) -> npt.NDArray[np.float64]:
    """Return the 3x3 rotation matrix for a cardinal z-axis angle."""

    if angle_degrees not in CARDINAL_ANGLES:
        raise ValueError(f"angle_degrees must be one of {CARDINAL_ANGLES}, got {angle_degrees}")
    return _QUADRANT_ROTATIONS[angle_degrees // 90].copy()


@dataclass(frozen=True)
class Pose:
    """A station-to-basemap pose: rotate around z, then translate.

    Attributes:
        station: Station identifier this pose belongs to.
        angle_degrees: Applied cardinal rotation in degrees.
        translation: ``(tx, ty, tz)`` translation in basemap coordinates.
    """

    station: str
    angle_degrees: int
    translation: npt.NDArray[np.float64]

    def __post_init__(self) -> None:
        if self.angle_degrees not in CARDINAL_ANGLES:
            raise ValueError(
                f"angle_degrees must be one of {CARDINAL_ANGLES}, got {self.angle_degrees}"
            )
        translation = np.asarray(self.translation, dtype=np.float64).reshape(3)
        object.__setattr__(self, "translation", translation)

    @property
    def rotation(self) -> npt.NDArray[np.float64]:
        return rotation_matrix(self.angle_degrees)

    def apply(self, points: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
        """Map station-frame ``points`` (Nx3) into basemap coordinates."""

        points = np.asarray(points, dtype=np.float64)
        if points.size == 0:
            return points.reshape(-1, 3).copy()
        return points.reshape(-1, 3) @ self.rotation.T + self.translation

    def inverse(self) -> Pose:
        """Return the basemap-to-station inverse pose."""

        inverse_rotation = self.rotation.T
        return Pose(
            station=self.station,
            angle_degrees=(-self.angle_degrees) % 360,
            translation=(-inverse_rotation @ self.translation),
        )

    def compose(self, other: Pose) -> Pose:
        """Return ``self o other`` (apply ``other`` first, then ``self``)."""

        return Pose(
            station=other.station,
            angle_degrees=(self.angle_degrees + other.angle_degrees) % 360,
            translation=self.translation + self.rotation @ other.translation,
        )


def fit_translation(
    source_points: npt.NDArray[np.float64],
    target_points: npt.NDArray[np.float64],
    angle_degrees: int,
) -> npt.NDArray[np.float64]:
    """Least-squares translation aligning rotated source points to targets.

    For a fixed cardinal rotation, the best translation is the mean offset
    between target points and rotated source points.
    """

    source = np.asarray(source_points, dtype=np.float64).reshape(-1, 3)
    target = np.asarray(target_points, dtype=np.float64).reshape(-1, 3)
    if source.shape != target.shape or len(source) == 0:
        raise ValueError("source and target must be non-empty Nx3 arrays of equal length")

    rotated = source @ rotation_matrix(angle_degrees).T
    return (target - rotated).mean(axis=0)


def pose_residuals(
    pose: Pose,
    source_points: npt.NDArray[np.float64],
    target_points: npt.NDArray[np.float64],
) -> npt.NDArray[np.float64]:
    """Euclidean distances between posed source points and target points."""

    source = np.asarray(source_points, dtype=np.float64).reshape(-1, 3)
    target = np.asarray(target_points, dtype=np.float64).reshape(-1, 3)
    if source.shape != target.shape or len(source) == 0:
        raise ValueError("source and target must be non-empty Nx3 arrays of equal length")

    return np.linalg.norm(pose.apply(source) - target, axis=1)
