"""Read station scans from PCD files and write basemap products.

Each legacy scan file is read with its own coordinate frame and its own
empty-hole convention; source PCD files are opened read-only and never
rewritten.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Union

import numpy as np
import numpy.typing as npt

from .. import PointCloud
from .models import RGB, Marker, StationScan
from .solver import BasemapResult

PathLike = Union[str, Path]


@dataclass
class StationFileConfig:
    """How to interpret one legacy scan PCD.

    Attributes:
        path: PCD file path.
        name: Station name used in the basemap. Defaults to the file stem.
        empty_flat_cells: Grid flat indices that are empty holes.
        empty_sentinel_field: Field whose value marks an empty hole.
        empty_sentinel_value: Value that, together with the sentinel field,
            marks an empty hole.
        object_id_field: Field carrying the fixed object id.
        rgb_field: Field carrying packed RGB. ``None`` disables color.
    """

    path: PathLike
    name: Optional[str] = None
    empty_flat_cells: Set[int] = field(default_factory=set)
    empty_sentinel_field: Optional[str] = None
    empty_sentinel_value: float = 0.0
    object_id_field: Optional[str] = None
    rgb_field: Optional[str] = "rgb"


def _is_invalid_position(pc_data: npt.NDArray, index: int) -> bool:
    return any(not np.isfinite(float(pc_data[axis][index])) for axis in ("x", "y", "z"))


def _decode_marker_rgb(pc: PointCloud, pc_data: npt.NDArray, index: int) -> Optional[RGB]:
    if "rgb" not in pc.fields:
        return None
    packed = np.asarray(pc_data["rgb"][index], dtype=np.float32).reshape(1)
    red, green, blue = PointCloud.decode_rgb(packed).reshape(3)
    return int(red), int(green), int(blue)


def read_station_scan(config: Union[StationFileConfig, PathLike]) -> StationScan:
    """Read one scan, honoring that file's own empty-hole convention."""

    if not isinstance(config, StationFileConfig):
        config = StationFileConfig(path=config)

    path = Path(config.path)
    pc = PointCloud.from_path(path)
    pc_data = pc.pc_data
    width = int(pc.metadata.width)
    height = int(pc.metadata.height)
    total = width * height
    if pc.points != total:
        raise ValueError(
            f"{path}: organized grid expects {total} points but the PCD holds {pc.points}"
        )

    empty_cells: Set[int] = set(config.empty_flat_cells)
    rgb_field = config.rgb_field if config.rgb_field in pc.fields else None
    object_field = config.object_id_field if config.object_id_field in pc.fields else None
    if config.empty_sentinel_field is not None and config.empty_sentinel_field not in pc.fields:
        raise ValueError(f"{path}: sentinel field {config.empty_sentinel_field!r} is not present")

    markers: List[Marker] = []
    for flat_index in range(total):
        if flat_index in empty_cells or _is_invalid_position(pc_data, flat_index):
            empty_cells.add(flat_index)
            continue
        if config.empty_sentinel_field is not None and float(
            pc_data[config.empty_sentinel_field][flat_index]
        ) == float(config.empty_sentinel_value):
            empty_cells.add(flat_index)
            continue

        position = np.array(
            [
                float(pc_data["x"][flat_index]),
                float(pc_data["y"][flat_index]),
                float(pc_data["z"][flat_index]),
            ],
            dtype=np.float64,
        )
        rgb: Optional[RGB] = None
        if rgb_field is not None:
            packed = np.asarray(pc_data[rgb_field][flat_index], dtype=np.float32).reshape(1)
            red, green, blue = PointCloud.decode_rgb(packed).reshape(3)
            rgb = (int(red), int(green), int(blue))
        object_id = int(pc_data[object_field][flat_index]) if object_field is not None else None
        markers.append(
            Marker(
                row=flat_index // width,
                col=flat_index % width,
                position=position,
                rgb=rgb,
                object_id=object_id,
            )
        )

    return StationScan(
        name=config.name or path.stem,
        width=width,
        height=height,
        markers=markers,
        empty_cells=frozenset(empty_cells),
        source_path=str(path),
    )


def read_station_scans(
    configs: Sequence[Union[StationFileConfig, PathLike]],
) -> List[StationScan]:
    """Batch-read legacy scans, each with its own coordinates and convention."""

    return [read_station_scan(config) for config in configs]


def _structured_to_pointcloud(array: npt.NDArray) -> PointCloud:
    names = array.dtype.names
    assert names is not None
    return PointCloud.from_points(
        [array[name] for name in names],
        names,
        [array.dtype[name] for name in names],
    )


def basemap_point_cloud(result: BasemapResult) -> PointCloud:
    """Build the shared basemap PCD (one averaged point per landmark)."""

    landmarks = result.committed_landmarks()
    if not landmarks:
        return PointCloud.from_xyz_points(np.empty((0, 3), dtype=np.float32))

    positions = np.vstack([landmark.position for landmark in landmarks]).astype(np.float32)
    landmark_ids = np.array([landmark.landmark_id for landmark in landmarks], dtype=np.uint32)
    object_ids = np.array(
        [landmark.object_id if landmark.object_id is not None else 0 for landmark in landmarks],
        dtype=np.uint32,
    )

    has_rgb = any(landmark.rgb is not None for landmark in landmarks)
    if has_rgb:
        rgb_rows = np.zeros((len(landmarks), 3), dtype=np.uint8)
        for index, landmark in enumerate(landmarks):
            if landmark.rgb is not None:
                rgb_rows[index] = landmark.rgb
        packed_rgb = PointCloud.encode_rgb(rgb_rows)
        array = np.empty(
            len(landmarks),
            dtype=np.dtype(
                [
                    ("x", np.float32),
                    ("y", np.float32),
                    ("z", np.float32),
                    ("rgb", np.float32),
                    ("landmark_id", np.uint32),
                    ("object_id", np.uint32),
                ]
            ),
        )
        array["x"] = positions[:, 0]
        array["y"] = positions[:, 1]
        array["z"] = positions[:, 2]
        array["rgb"] = packed_rgb
        array["landmark_id"] = landmark_ids
        array["object_id"] = object_ids
        return _structured_to_pointcloud(array)

    array = np.empty(
        len(landmarks),
        dtype=np.dtype(
            [
                ("x", np.float32),
                ("y", np.float32),
                ("z", np.float32),
                ("landmark_id", np.uint32),
                ("object_id", np.uint32),
            ]
        ),
    )
    array["x"] = positions[:, 0]
    array["y"] = positions[:, 1]
    array["z"] = positions[:, 2]
    array["landmark_id"] = landmark_ids
    array["object_id"] = object_ids
    return _structured_to_pointcloud(array)


def write_basemap_pcd(result: BasemapResult, path: PathLike) -> None:
    """Write the shared basemap PCD without touching any source file."""

    basemap_point_cloud(result).save(path)


def write_provenance(result: BasemapResult, path: PathLike) -> None:
    """Write the basemap-to-source provenance (cells, poses, reviews) as JSON."""

    payload = result.to_dict()
    with open(path, mode="w", encoding="utf-8") as fp:
        json.dump(payload, fp, indent=2, ensure_ascii=False)
        fp.write("\n")


def read_provenance(path: PathLike) -> Dict[str, object]:
    """Read a previously written provenance JSON document."""

    with open(path, encoding="utf-8") as fp:
        data: Dict[str, object] = json.load(fp)
        return data
