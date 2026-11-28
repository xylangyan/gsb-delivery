"""Multi-station scan registration into a shared basemap.

The subpackage keeps every source scan in its own coordinate frame and only
records which cardinal pose was used to place it, so each basemap landmark
stays traceable to the original scan row/column.
"""

from .geometry import CARDINAL_ANGLES, Pose, fit_translation, pose_residuals, rotation_matrix
from .io import (
    StationFileConfig,
    basemap_point_cloud,
    read_provenance,
    read_station_scan,
    read_station_scans,
    write_basemap_pcd,
    write_provenance,
)
from .models import (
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
from .solver import BasemapResult, build_basemap

__all__ = [
    "CARDINAL_ANGLES",
    "BasemapResult",
    "Calibration",
    "CellRef",
    "Landmark",
    "ManualReview",
    "Marker",
    "MatchEdge",
    "Observation",
    "PairLicense",
    "Pose",
    "PoseSolution",
    "StationFileConfig",
    "StationScan",
    "basemap_point_cloud",
    "build_basemap",
    "fit_translation",
    "pose_residuals",
    "read_provenance",
    "read_station_scan",
    "read_station_scans",
    "rotation_matrix",
    "write_basemap_pcd",
    "write_provenance",
]
