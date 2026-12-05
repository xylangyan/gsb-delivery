"""R-tree directory of board bounding boxes.

Two backends implement the same small directory protocol:

* :class:`RtreeDirectory` uses the stock ``rtree.index.Index`` (libspatialindex)
  with persisted ``.idx``/``.dat`` files; ordinary point/nearest and
  intersection queries are issued exactly as in normal R-tree usage.
* :class:`PureBoxDirectory` is a dependency-free equivalent used when the
  native library is unavailable (for example this sandbox) and in unit tests.
  It answers the same queries over the same fixed boxes.

The directory only carries local board numbers and fixed bounding-box
coordinates; original numbers and real calibration coordinates live in the
manifest and cold store.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from .geometry import BBox, Point, bbox_from, dist2_point_bbox


class Entry:
    __slots__ = ("local_id", "bbox")

    def __init__(self, local_id: int, bbox: BBox):
        self.local_id = local_id
        self.bbox = bbox


class Directory(Protocol):
    backend: str

    def entries(self) -> list[Entry]: ...

    def nearest_ids(self, point: Point, num_results: int) -> list[int]: ...

    def intersection_ids(self, box: BBox) -> list[int]: ...

    def close(self) -> None: ...


class PureBoxDirectory:
    backend = "pure-box-directory"

    def __init__(self, entries: list[Entry]):
        self._entries = list(entries)

    @classmethod
    def from_json(cls, path: str | Path) -> "PureBoxDirectory":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = [Entry(int(item["local_id"]), bbox_from(item["bbox"])) for item in payload["entries"]]
        return cls(entries)

    def to_json(self, path: str | Path) -> None:
        payload = {
            "backend": self.backend,
            "entries": [
                {"local_id": entry.local_id, "bbox": [str(v) for v in entry.bbox]}
                for entry in self._entries
            ],
        }
        Path(path).write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def entries(self) -> list[Entry]:
        return list(self._entries)

    def nearest_ids(self, point: Point, num_results: int) -> list[int]:
        scored = sorted(
            self._entries,
            key=lambda entry: (dist2_point_bbox(point, entry.bbox), entry.local_id),
        )
        return [entry.local_id for entry in scored[: max(0, num_results)]]

    def intersection_ids(self, box: BBox) -> list[int]:
        minx, miny, maxx, maxy = box
        result = []
        for entry in self._entries:
            ex_minx, ex_miny, ex_maxx, ex_maxy = entry.bbox
            if ex_minx <= maxx and ex_maxx >= minx and ex_miny <= maxy and ex_maxy >= miny:
                result.append(entry.local_id)
        return sorted(result)

    def audit(self, records: list) -> list[dict]:
        entries = {entry.local_id: entry for entry in self._entries}
        report = []
        for record in records:
            entry = entries.get(record.local_id)
            match = entry is not None and entry.bbox == record.bbox
            report.append(
                {
                    "local_id": record.local_id,
                    "orig_id": record.orig_id,
                    "index_present": entry is not None,
                    "bbox_matches_manifest_exact": match,
                    "max_abs_coordinate_diff": 0.0 if match else None,
                }
            )
        return report

    def close(self) -> None:
        return None


def rtree_available() -> bool:
    try:
        import rtree.index  # noqa: F401
    except Exception:
        return False
    return True


class RtreeDirectory:
    backend = "rtree.index.Index+libspatialindex"

    def __init__(self, index: object, entries: list[Entry]):
        self._index = index
        self._entries = {entry.local_id: entry for entry in entries}

    @classmethod
    def build(cls, entries: list[Entry], prefix: str | Path) -> "RtreeDirectory":
        from rtree import index

        prefix_path = Path(prefix)
        prefix_path.parent.mkdir(parents=True, exist_ok=True)
        tree = index.Index(str(prefix_path), overwrite=True)
        for entry in entries:
            tree.insert(entry.local_id, [float(value) for value in entry.bbox])
        tree.close()
        reopened = index.Index(str(prefix_path))
        return cls(reopened, entries)

    @classmethod
    def open(cls, prefix: str | Path, entries: list[Entry]) -> "RtreeDirectory":
        from rtree import index

        tree = index.Index(str(Path(prefix)))
        return cls(tree, entries)

    def entries(self) -> list[Entry]:
        return [self._entries[local_id] for local_id in sorted(self._entries)]

    def nearest_ids(self, point: Point, num_results: int) -> list[int]:
        px, py = float(point[0]), float(point[1])
        coordinates = (px, py, px, py)
        ids = self._index.nearest(coordinates, num_results=num_results)  # type: ignore[attr-defined]
        return [int(local_id) for local_id in ids]

    def intersection_ids(self, box: BBox) -> list[int]:
        coordinates = tuple(float(value) for value in box)
        ids = self._index.intersection(coordinates)  # type: ignore[attr-defined]
        return [int(local_id) for local_id in ids]

    def audit(self, records: list) -> list[dict]:
        union = (
            min(record.bbox[0] for record in records),
            min(record.bbox[1] for record in records),
            max(record.bbox[2] for record in records),
            max(record.bbox[3] for record in records),
        )
        items = list(
            self._index.intersection(
                tuple(float(value) for value in union), objects=True  # type: ignore[attr-defined]
            )
        )
        stored = {int(item.id): [float(value) for value in item.bbox] for item in items}
        report = []
        for record in records:
            stored_box = stored.get(record.local_id)
            if stored_box is None:
                report.append(
                    {
                        "local_id": record.local_id,
                        "orig_id": record.orig_id,
                        "index_present": False,
                        "bbox_matches_manifest_exact": False,
                        "max_abs_coordinate_diff": None,
                    }
                )
                continue
            diffs = [abs(stored_box[index] - float(record.bbox[index])) for index in range(4)]
            max_diff = max(diffs)
            report.append(
                {
                    "local_id": record.local_id,
                    "orig_id": record.orig_id,
                    "index_present": True,
                    "bbox_matches_manifest_exact": max_diff <= 1e-12,
                    "max_abs_coordinate_diff": max_diff,
                    "stored_bbox": stored_box,
                }
            )
        return report

    def close(self) -> None:
        close = getattr(self._index, "close", None)
        if callable(close):
            close()


def build_directory(
    records: list,
    data_dir: str | Path,
    backend: str = "auto",
) -> tuple[Directory, dict]:
    """Materialise the directory for a profile and open it.

    Always writes the portable ``box_index.json`` snapshot. When the native
    R-tree stack is available and ``backend`` is ``auto``/``rtree``, also
    builds and opens a real persisted R-tree. Returns the opened directory and
    a build-info dict describing which backend is serving queries.
    """
    data_path = Path(data_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    entries = [Entry(record.local_id, record.bbox) for record in records]
    PureBoxDirectory(entries).to_json(data_path / "box_index.json")

    info = {"requested": backend, "rtree_native_available": rtree_available(), "served_by": None}

    use_rtree = backend == "rtree" or (backend == "auto" and info["rtree_native_available"])
    if use_rtree:
        if not info["rtree_native_available"]:
            if backend == "rtree":
                raise RuntimeError(
                    "rtree backend requested but libspatialindex_c could not be loaded"
                )
        else:
            try:
                rtree_dir = RtreeDirectory.build(entries, data_path / "rtree" / "boards")
                info["served_by"] = rtree_dir.backend
                info["rtree_prefix"] = str(data_path / "rtree" / "boards")
                return rtree_dir, info
            except Exception as exc:  # pragma: no cover - environment dependent
                info["rtree_build_error"] = f"{type(exc).__name__}: {exc}"

    pure_dir = PureBoxDirectory.from_json(data_path / "box_index.json")
    info["served_by"] = pure_dir.backend
    return pure_dir, info


def open_directory_from_json(data_dir: str | Path) -> PureBoxDirectory:
    return PureBoxDirectory.from_json(Path(data_dir) / "box_index.json")
