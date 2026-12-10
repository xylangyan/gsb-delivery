"""Pixel-to-zone reconciliation (街区汇交).

The classic :func:`rasterstats.zonal_stats` call summarises every zone
independently, so when one measured pixel is touched by two signed survey
zones the same pixel would be counted twice.  This module implements the
county-level *reconciliation* workflow described by the 街区汇交 work order:

* candidate pixels are derived with the caller's ``all_touched`` convention
  against the raster the boundaries are already aligned to;
* nodata / missing pixels are never assigned and can never pad a zone's
  confirmed pixel count;
* every terminal (leaf) zone receives exactly its confirmed non-missing pixel
  count, and parent zones are satisfied by aggregating the same leaf
  assignment -- a pixel is dispatched to at most one leaf of the zone tree;
* signed value totals and optional four-edge-connected blocks are enforced
  together with the counts;
* among all feasible partitions the solver maximises how many pixels land on
  their registered first choice (the highest-priority covering zone);
* remaining ties are resolved deterministically by the supplied zone order and
  the raster (row-major) cell order.

The entry points are :func:`reconcile_zones` (raster + vector boundaries) and
:func:`reconcile_cells` (explicit grid observations, useful for tests and for
callers that already hold a pixel table).  Both return a plain JSON-friendly
result dictionary; every zone statistic in the result is recomputed directly
from the original pixel values and the chosen partition.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from affine import Affine
from shapely import Geometry
from shapely.geometry import shape

from rasterstats.io import Raster, bounds_window, read_features
from rasterstats.utils import rasterize_geom

__all__ = [
    "GridCell",
    "ReconciliationError",
    "ZoneSpec",
    "allocate_cells",
    "allocate_pixels",
    "allocate_zones",
    "assign_cells",
    "assign_pixels",
    "reconcile",
    "reconcile_cells",
    "reconcile_order",
    "reconcile_pixels",
    "reconcile_work_order",
    "reconcile_zones",
    "result_to_geojson",
    "solve_partition",
]


class ReconciliationError(ValueError):
    """Raised when the reconciliation input cannot be interpreted."""


# ---------------------------------------------------------------------------
# Input field aliases
# ---------------------------------------------------------------------------

_ID_KEYS = (
    "zone_id",
    "zoneid",
    "zone",
    "zone_name",
    "zonename",
    "name",
    "id",
    "gid",
    "fid",
    "code",
    "objid",
    "ZONE_ID",
    "ZONEID",
    "OBJID",
    "区编号",
    "区名",
    "编号",
    "名称",
)

_COUNT_KEYS = (
    "confirmed_count",
    "confirmed_pixel_count",
    "clear_count",
    "cleared_count",
    "clear_pixels",
    "signed_count",
    "count_signed",
    "signed_pixel_count",
    "pixel_count",
    "valid_pixel_count",
    "n_pixels",
    "npixels",
    "quota",
    "required_count",
    "required",
    "share_count",
    "pieces",
    "count",
    "n",
    "件数",
    "清点数",
    "确认数",
    "已签数",
    "签认数",
    "份额",
    "格数",
)

_TOTAL_KEYS = (
    "signed_sum",
    "signed_total",
    "value_total",
    "total_value",
    "total_sum",
    "target_sum",
    "required_sum",
    "sum_total",
    "pixel_sum",
    "value_sum",
    "sum",
    "total",
    "amount",
    "总量",
    "签总量",
    "合计",
    "值总量",
    "数值总量",
)

_PRIORITY_KEYS = (
    "priority",
    "priority_rank",
    "priority_order",
    "rank",
    "order",
    "preference",
    "preferred_order",
    "prio",
    "weight",
    "优先级",
    "原区优先级",
    "优先顺序",
)

_PARENT_KEYS = (
    "parent",
    "parent_id",
    "parent_zone",
    "parent_zone_id",
    "parentid",
    "mother",
    "mother_id",
    "mother_zone",
    "母区",
    "母区编号",
    "上级区",
)

_CONTIGUOUS_KEYS = (
    "contiguous",
    "is_contiguous",
    "contiguity",
    "require_contiguous",
    "connected",
    "edge_connected",
    "four_connected",
    "4_connected",
    "single_block",
    "one_block",
    "continuous",
    "contiguously",
    "连片",
    "连续",
    "四边连续",
    "锁连片",
)

_TRUE_TOKENS = {"1", "true", "t", "yes", "y", "on", "是", "真", "锁", "连片", "需要"}
_FALSE_TOKENS = {"0", "false", "f", "no", "n", "off", "否", "假", "不"}

_CELL_ROW_KEYS = ("row", "r", "y", "row_index", "i", "行")
_CELL_COL_KEYS = ("col", "c", "x", "column", "col_index", "j", "列")
_CELL_VALUE_KEYS = ("value", "val", "v", "pixel_value", "z", "值")
_CELL_VALID_KEYS = ("valid", "is_valid", "ok", "usable", "有效")
_CELL_ZONE_KEYS = ("candidates", "zones", "zone_ids", "allowed_zones", "covers", "候选区", "允许区")
_CELL_TOUCH_KEYS = ("touched_by", "touched", "touch_zones", "触及区")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ZoneSpec:
    """One zone node (a leaf survey zone or a parent report zone)."""

    id: str
    order: int = 0
    geometry: Any = None
    parent: str | None = None
    count: int | None = None
    total: float | None = None
    contiguous: bool = False
    priority: int = 0
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class GridCell:
    """One raster cell participating in the reconciliation."""

    row: int
    col: int
    value: Any = None
    valid: bool = True
    candidates: tuple[str, ...] = ()
    touched_by: tuple[str, ...] = ()
    first_choice: str | None = None
    key: str = ""


# ---------------------------------------------------------------------------
# Small parsing helpers
# ---------------------------------------------------------------------------


def _pick(mapping: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _native(value: Any) -> Any:
    """Convert numpy/scalar values to JSON-friendly Python natives."""
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    return value


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return round(float(value))
    text = str(value).strip()
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float, np.integer, np.floating)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, np.integer)):
        return int(value) != 0
    if isinstance(value, (float, np.floating)):
        return float(value) != 0.0
    token = str(value).strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    return default


def _coerce_geometry(raw: Any) -> Geometry | None:
    if raw is None:
        return None
    if isinstance(raw, Geometry):
        return raw
    if hasattr(raw, "__geo_interface__"):
        try:
            return shape(raw.__geo_interface__)
        except Exception:  # pragma: no cover - defensive
            return shape(raw)
    if isinstance(raw, Mapping):
        if "geometry" in raw and isinstance(raw["geometry"], Mapping):
            return shape(raw["geometry"])
        if raw.get("type") in {
            "Point",
            "LineString",
            "Polygon",
            "MultiPoint",
            "MultiLineString",
            "MultiPolygon",
        }:
            return shape(dict(raw))
    if isinstance(raw, str):
        from shapely import wkt

        try:
            return wkt.loads(raw)
        except Exception:
            return None
    return None


def _as_id_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [str(v) for v in value if v is not None]
    return [str(value)]


# ---------------------------------------------------------------------------
# Zone record normalisation
# ---------------------------------------------------------------------------


def _record_items(
    zones: Any,
    layer: int | str = 0,
    engine: str | None = None,
    chunk_size: int = 65536,
) -> list[dict[str, Any]]:
    """Turn any supported zone source into a list of raw record dicts."""
    if isinstance(zones, str) or hasattr(zones, "__fspath__"):
        return list(
            read_features(zones, layer=layer, engine=engine, chunk_size=chunk_size)
        )

    if isinstance(zones, Geometry):
        return [{"id": "zone-0", "geometry": zones}]

    if isinstance(zones, Mapping):
        ztype = zones.get("type")
        if ztype == "FeatureCollection" and isinstance(zones.get("features"), Sequence):
            return list(zones["features"])
        if ztype == "Feature":
            return [dict(zones)]
        # Mapping of id -> spec, or a single flat spec.
        if any(
            isinstance(v, Mapping) and ("geometry" in v or "geom" in v or "type" in v)
            for v in zones.values()
        ):
            records = []
            for key, spec in zones.items():
                if isinstance(spec, Mapping):
                    record = dict(spec)
                    record.setdefault("id", key)
                    records.append(record)
                else:
                    records.append({"id": key, "geometry": spec})
            return records
        return [dict(zones)]

    if isinstance(zones, Sequence) or hasattr(zones, "__iter__"):
        records = []
        for index, item in enumerate(zones):
            if isinstance(item, Geometry):
                records.append({"id": f"zone-{index}", "geometry": item})
            elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
                records.append({"id": item[0], "geometry": item[1]})
            elif isinstance(item, Mapping):
                records.append(dict(item))
            elif hasattr(item, "__geo_interface__"):
                records.append({"id": f"zone-{index}", "geometry": item})
            else:
                raise ReconciliationError(
                    f"Unrecognised zone record at index {index}: {type(item)!r}"
                )
        return records

    raise ReconciliationError(f"Unrecognised zones source: {type(zones)!r}")


def _flatten_children(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Expand nested ``children`` trees into flat records with parent links."""
    flat: list[dict[str, Any]] = []

    def walk(record: Mapping[str, Any], inherited_parent: str | None) -> None:
        children = record.get("children") or record.get("子区")
        record = dict(record)
        if inherited_parent is not None and not _pick(record, _PARENT_KEYS):
            record["parent"] = inherited_parent
        child_records = (
            children
            if isinstance(children, Sequence) and not isinstance(children, str)
            else []
        )
        record.pop("children", None)
        record.pop("子区", None)
        flat.append(record)
        parent_id = str(_pick(record, _ID_KEYS, default=f"zone-{len(flat)}"))
        for child in child_records:
            if isinstance(child, Mapping):
                walk(child, parent_id)

    for record in records:
        walk(record, None)
    return flat


def _override_value(table: Any, key: str, index: int) -> Any:
    if isinstance(table, Mapping):
        return table.get(key)
    if isinstance(table, Sequence) and not isinstance(table, str) and index < len(table):
        return table[index]
    return None


def build_zones(
    zones: Any,
    *,
    counts: Mapping[str, Any] | Sequence[Any] | None = None,
    totals: Mapping[str, Any] | Sequence[Any] | None = None,
    priorities: Mapping[str, Any] | Sequence[Any] | None = None,
    parents: Mapping[str, str] | None = None,
    contiguous: Mapping[str, Any] | Sequence[Any] | None = None,
    priority_order: Sequence[str] | None = None,
    layer: int | str = 0,
    engine: str | None = None,
    chunk_size: int = 65536,
) -> list[ZoneSpec]:
    """Parse zone records and sign-off overrides into ordered :class:`ZoneSpec`."""
    records = _flatten_children(
        _record_items(zones, layer=layer, engine=engine, chunk_size=chunk_size)
    )

    parent_map = parents if isinstance(parents, Mapping) else {}
    contiguous_map = contiguous if isinstance(contiguous, Mapping) else None

    resolved: list[ZoneSpec] = []
    explicit_priority: dict[str, int] = {}
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise ReconciliationError(f"Zone record {index} must be a mapping")

        is_feature = record.get("type") == "Feature" and (
            "properties" in record or "geometry" in record
        )
        if is_feature:
            properties = dict(record.get("properties") or {})
            geometry_raw = record.get("geometry")
            feature_id = record.get("id")
        else:
            properties = dict(record)
            geometry_raw = _pick(record, ("geometry", "geom", "shape", "边界", "区界"))
            feature_id = record.get("id")

        zone_id = str(
            _pick(
                properties,
                _ID_KEYS,
                default=feature_id if feature_id is not None else f"zone-{index}",
            )
        )

        count_raw = _override_value(counts, zone_id, index)
        if count_raw is None:
            count_raw = _pick(properties, _COUNT_KEYS)
        total_raw = _override_value(totals, zone_id, index)
        if total_raw is None:
            total_raw = _pick(properties, _TOTAL_KEYS)
        priority_raw = _override_value(priorities, zone_id, index)
        if priority_raw is None:
            priority_raw = _pick(properties, _PRIORITY_KEYS)
        parent_raw = parent_map.get(zone_id) if parent_map else None
        if parent_raw is None:
            parent_raw = _pick(properties, _PARENT_KEYS)
        contiguous_raw = _override_value(contiguous, zone_id, index)
        if contiguous_raw is None and contiguous_map is not None:
            contiguous_raw = contiguous_map.get(zone_id)
        if contiguous_raw is None:
            contiguous_raw = _pick(properties, _CONTIGUOUS_KEYS)

        geometry = _coerce_geometry(geometry_raw)
        parsed_priority = _parse_int(priority_raw) if priority_raw is not None else None
        if parsed_priority is not None:
            explicit_priority[zone_id] = parsed_priority

        resolved.append(
            ZoneSpec(
                id=zone_id,
                order=index,
                geometry=geometry,
                parent=(
                    str(parent_raw)
                    if parent_raw is not None and parent_raw != ""
                    else None
                ),
                count=_parse_int(count_raw),
                total=_parse_float(total_raw),
                contiguous=_parse_bool(contiguous_raw, default=False),
                priority=parsed_priority if parsed_priority is not None else 0,
                properties=properties,
            )
        )

    ids = [zone.id for zone in resolved]
    if len(set(ids)) != len(ids):
        raise ReconciliationError(f"Duplicate zone ids: {ids}")

    id_set = set(ids)
    for zone in resolved:
        if zone.parent is not None and zone.parent not in id_set:
            raise ReconciliationError(
                f"Zone {zone.id!r} references unknown parent {zone.parent!r}"
            )

    # Resolve the priority ranking: explicit priority_order wins, then numeric
    # priority values (smaller = higher priority), then supplied order.
    if priority_order:
        rank_by_id: dict[str, int] = {}
        for rank, zone_id in enumerate(priority_order):
            if zone_id not in id_set:
                raise ReconciliationError(
                    f"priority_order references unknown zone {zone_id!r}; known: {ids}"
                )
            rank_by_id[zone_id] = rank
        next_rank = len(priority_order)
        for zone in resolved:
            if zone.id not in rank_by_id:
                rank_by_id[zone.id] = next_rank + zone.order
        for zone in resolved:
            zone.priority = rank_by_id[zone.id]
    else:
        ranked = sorted(
            resolved,
            key=lambda z: (
                z.id not in explicit_priority,
                explicit_priority.get(z.id, 0),
                z.order,
            ),
        )
        for rank, zone in enumerate(ranked):
            zone.priority = rank

    return resolved


def build_tree(
    zones: Sequence[ZoneSpec],
) -> tuple[dict[str, list[str]], dict[str, str | None], list[ZoneSpec]]:
    """Return children map, parent map and the ordered leaf zones."""
    children: dict[str, list[str]] = {zone.id: [] for zone in zones}
    parent_of: dict[str, str | None] = {zone.id: zone.parent for zone in zones}
    order_of = {zone.id: zone.order for zone in zones}
    for zone in zones:
        if zone.parent is not None:
            children[zone.parent].append(zone.id)
    for child_ids in children.values():
        child_ids.sort(key=lambda zid: order_of[zid])

    leaf_ids = [zone.id for zone in zones if not children[zone.id]]
    leaf_set = set(leaf_ids)
    leaves = [zone for zone in zones if zone.id in leaf_set]
    return children, parent_of, leaves


def subtree_leaf_ids(zone_id: str, children: Mapping[str, Sequence[str]]) -> list[str]:
    """All terminal leaf ids underneath ``zone_id`` (including itself if leaf)."""
    result: list[str] = []
    stack = [zone_id]
    while stack:
        current = stack.pop()
        kids = list(children.get(current, ()))
        if not kids:
            result.append(current)
        else:
            stack.extend(reversed(kids))
    return result


# ---------------------------------------------------------------------------
# Cell extraction from a raster + aligned boundaries
# ---------------------------------------------------------------------------


def _union_windows(windows: Sequence[tuple[tuple[int, int], tuple[int, int]]]):
    r0 = min(w[0][0] for w in windows)
    r1 = max(w[0][1] for w in windows)
    c0 = min(w[1][0] for w in windows)
    c1 = max(w[1][1] for w in windows)
    return ((r0, r1), (c0, c1))


def _valid_array(data: np.ndarray, mask: Any, nodata: Any) -> np.ndarray:
    valid = np.ones(data.shape, dtype=bool)
    if mask is not None:
        valid &= ~np.asarray(mask, dtype=bool)
    if nodata is not None:
        try:
            valid &= data != nodata
        except (TypeError, ValueError):
            pass
    if np.issubdtype(np.asarray(data).dtype, np.floating):
        valid &= ~np.isnan(np.asarray(data, dtype=float))
    return valid


def extract_cells(
    raster: Any,
    zones: Sequence[ZoneSpec],
    *,
    affine: Affine | None = None,
    nodata: Any = None,
    band: int = 1,
    all_touched: bool = True,
    boundless: bool = True,
    cell_preferences: Mapping[str, Any] | None = None,
) -> tuple[list[GridCell], dict[str, Any]]:
    """Windowed-read the zone-related tiles and build the global cell table.

    Only the union of the zone bounding windows is read from a file raster
    (rasterio decodes just the tiles intersecting those windows); cell
    coordinates stay global ``(row, col)`` indices so adjacency across read
    shards / tiles is never split.
    """
    if not zones:
        raise ReconciliationError("At least one zone is required")

    geometries = [(z.id, z.geometry) for z in zones if z.geometry is not None]
    if not geometries:
        raise ReconciliationError("No zone geometry could be parsed")

    with Raster(raster, affine=affine, nodata=nodata, band=band) as rast:
        height, width = rast.shape
        windows = [bounds_window(geom.bounds, rast.affine) for _, geom in geometries]
        union = _union_windows(windows)
        (row_start, row_stop), (col_start, col_stop) = union

        sub = rast.read(window=union, boundless=boundless)
        sub_array = sub.array
        if isinstance(sub_array, np.ma.MaskedArray):
            data = np.asarray(sub_array)
            mask = np.ma.getmaskarray(sub_array)
        else:
            data = np.asarray(sub_array)
            mask = None
        valid_mask = _valid_array(data, mask, sub.nodata)

        touch_masks: dict[str, np.ndarray] = {}
        for zone_id, geom in geometries:
            touch_masks[zone_id] = rasterize_geom(
                geom, like=sub, all_touched=all_touched
            )

        raster_info = {
            "shape": [int(height), int(width)],
            "affine": [float(v) for v in tuple(rast.affine)],
            "nodata": None if rast.nodata is None else _native(rast.nodata),
            "band": int(band),
            "all_touched": bool(all_touched),
            "read_window": [
                [int(row_start), int(row_stop)],
                [int(col_start), int(col_stop)],
            ],
        }

    _children, _parent_of, leaves = build_tree(zones)
    leaf_set = {z.id for z in leaves}
    priority_of = {z.id: z.priority for z in zones}
    order_of = {z.id: z.order for z in zones}

    preference_overrides: dict[str, list[str]] = {}
    if cell_preferences:
        for key, value in cell_preferences.items():
            preference_overrides[str(key)] = _as_id_list(value)

    cells: list[GridCell] = []
    local_h, local_w = valid_mask.shape
    for i in range(local_h):
        global_row = row_start + i
        for j in range(local_w):
            global_col = col_start + j
            if not (0 <= global_row < height and 0 <= global_col < width):
                continue
            touched = tuple(
                zid for zid, _ in geometries if bool(touch_masks[zid][i, j])
            )
            touched_leaves = [zid for zid in touched if zid in leaf_set]
            candidates = sorted(
                touched_leaves,
                key=lambda zid: (priority_of[zid], order_of[zid]),
            )

            key = f"{global_row},{global_col}"
            if key in preference_overrides:
                override = [
                    zid for zid in preference_overrides[key] if zid in candidates
                ]
                if override:
                    candidates = override + [
                        zid for zid in candidates if zid not in override
                    ]

            first_choice = candidates[0] if candidates else None
            value = _native(data[i, j]) if data.size else None
            valid = bool(valid_mask[i, j])

            cells.append(
                GridCell(
                    row=int(global_row),
                    col=int(global_col),
                    value=value,
                    valid=valid,
                    candidates=tuple(candidates),
                    touched_by=touched,
                    first_choice=first_choice,
                    key=key,
                )
            )

    cells.sort(key=lambda cell: (cell.row, cell.col))
    return cells, raster_info


def cells_from_records(records: Sequence[Mapping[str, Any] | GridCell]) -> list[GridCell]:
    """Build :class:`GridCell` objects from plain mappings (pure solver input)."""
    cells: list[GridCell] = []
    for index, record in enumerate(records):
        if isinstance(record, GridCell):
            cells.append(record)
            continue
        row = _parse_int(_pick(record, _CELL_ROW_KEYS))
        col = _parse_int(_pick(record, _CELL_COL_KEYS))
        if row is None or col is None:
            raise ReconciliationError(
                f"Cell record {index} requires row and col: {record!r}"
            )
        value = _pick(record, _CELL_VALUE_KEYS)
        valid_raw = _pick(record, _CELL_VALID_KEYS)
        if valid_raw is None:
            valid = value is not None and not (
                isinstance(value, float) and math.isnan(value)
            )
        else:
            valid = _parse_bool(valid_raw, default=True)
        candidates = tuple(
            _as_id_list(_pick(record, _CELL_ZONE_KEYS, default=[]))
        )
        touched = tuple(
            _as_id_list(_pick(record, _CELL_TOUCH_KEYS, default=candidates))
        )
        first = _pick(record, ("first_choice", "preferred", "首选"))
        cells.append(
            GridCell(
                row=row,
                col=col,
                value=_native(value),
                valid=valid,
                candidates=candidates,
                touched_by=touched,
                first_choice=str(first) if first is not None else None,
                key=f"{row},{col}",
            )
        )
    cells.sort(key=lambda cell: (cell.row, cell.col))
    return cells


# ---------------------------------------------------------------------------
# The constraint solver
# ---------------------------------------------------------------------------


def _values_equal(a: Any, b: float, tol: float = 1e-9) -> bool:
    if a is None:
        return False
    try:
        return abs(float(a) - float(b)) <= tol * max(
            1.0, abs(float(b)), abs(float(a))
        )
    except (TypeError, ValueError):
        return bool(a == b)


def _connected(coords: set[tuple[int, int]]) -> bool:
    if len(coords) <= 1:
        return True
    start = next(iter(coords))
    seen = {start}
    stack = [start]
    while stack:
        row, col = stack.pop()
        for neighbor in (
            (row - 1, col),
            (row + 1, col),
            (row, col - 1),
            (row, col + 1),
        ):
            if neighbor in coords and neighbor not in seen:
                seen.add(neighbor)
                stack.append(neighbor)
    return len(seen) == len(coords)


def _stats(values: Sequence[Any]) -> dict[str, Any]:
    native = [_native(v) for v in values if v is not None]
    count = len(native)
    if count == 0:
        return {"count": 0, "sum": 0, "mean": None, "min": None, "max": None}
    if all(isinstance(v, int) and not isinstance(v, bool) for v in native):
        total: Any = sum(native)
    else:
        total = float(sum(float(v) for v in native))
    return {
        "count": count,
        "sum": total,
        "mean": float(total) / count,
        "min": min(native),
        "max": max(native),
    }


def _combinations(items: Sequence[Any], k: int):
    def recurse(start: int, picked: list[Any]):
        if len(picked) == k:
            yield tuple(picked)
            return
        for i in range(start, len(items)):
            picked.append(items[i])
            yield from recurse(i + 1, picked)
            picked.pop()

    yield from recurse(0, [])


def _subset_sum_possible(values: Sequence[Any], k: int, target: float) -> bool:
    """Exact subset-sum feasibility for choosing exactly ``k`` values."""
    numbers = [float(v) for v in values if v is not None]
    if k < 0 or k > len(numbers):
        return False
    if k == 0:
        return _values_equal(0, target)
    if len(numbers) <= 24:
        for combo in _combinations(numbers, k):
            if _values_equal(sum(combo), target):
                return True
        return False
    scale = 1_000_000 if all(float(v).is_integer() for v in numbers) else 1
    dp: list[set[int]] = [set() for _ in range(k + 1)]
    dp[0].add(0)
    for value in numbers:
        scaled = round(float(value) * scale)
        for size in range(k, 0, -1):
            for current in list(dp[size - 1]):
                dp[size].add(current + scaled)
    target_scaled = round(float(target) * scale)
    return any(abs(s - target_scaled) <= 1 for s in dp[k])


@dataclass
class _Problem:
    zones: list[ZoneSpec]
    cells: list[GridCell]
    children: dict[str, list[str]]
    parent_of: dict[str, str | None]
    leaves: list[ZoneSpec]
    raster_info: dict[str, Any] | None = None


def _search_assignments(
    problem: _Problem,
    *,
    enforce_contiguity: bool = True,
    collect_limit: int | None = None,
) -> tuple[list[list[str | None]], dict[str, Any]]:
    """Enumerate feasible partitions plus search counters.

    The search walks cells in a constrained-first order for pruning, but the
    assignment array stays indexed by canonical cell order, which is what the
    deterministic tie-break uses.
    """
    zones = problem.zones
    cells = problem.cells
    children = problem.children
    leaf_ids = [z.id for z in problem.leaves]
    leaf_index = {zid: i for i, zid in enumerate(leaf_ids)}
    n = len(cells)

    node_ids = [z.id for z in zones]
    count_target = {z.id: z.count for z in zones if z.count is not None}
    sum_target = {z.id: z.total for z in zones if z.total is not None}
    contiguous_leaves = {z.id for z in problem.leaves if z.contiguous}

    subtree = {zid: subtree_leaf_ids(zid, children) for zid in node_ids}
    subtree_set = {zid: set(ids) for zid, ids in subtree.items()}

    search_order = sorted(
        range(n),
        key=lambda i: (
            0 if not cells[i].valid or not cells[i].candidates else 1,
            len(cells[i].candidates),
            cells[i].row,
            cells[i].col,
        ),
    )

    assignment: list[str | None] = [None] * n
    decided = [False] * n
    leaf_count = {zid: 0 for zid in leaf_ids}
    node_count = {zid: 0 for zid in node_ids}
    node_sum: dict[str, float] = {zid: 0.0 for zid in node_ids}
    coords = {zid: set() for zid in leaf_ids}

    solutions: list[list[str | None]] = []
    visits = 0

    def remaining_indices() -> list[int]:
        return [i for i in range(n) if not decided[i]]

    def node_reachable_remaining(node_id: str) -> list[int]:
        leaves_here = subtree_set[node_id]
        return [
            i
            for i in remaining_indices()
            if cells[i].valid and any(cand in leaves_here for cand in cells[i].candidates)
        ]

    def prune() -> bool:
        for node_id, target in count_target.items():
            if node_count[node_id] > target:
                return True
            reachable = node_reachable_remaining(node_id)
            if node_count[node_id] + len(reachable) < target:
                return True
        for node_id, target in sum_target.items():
            current = node_sum[node_id]
            count_goal = count_target.get(node_id)
            reachable = node_reachable_remaining(node_id)
            values = [cells[i].value for i in reachable if cells[i].valid]
            if count_goal is not None:
                need = count_goal - node_count[node_id]
                if need < 0:
                    return True
                if need == 0:
                    if not _values_equal(current, target):
                        return True
                    continue
                ordered = sorted(float(v) for v in values if v is not None)
                if need > len(ordered):
                    return True
                low = sum(ordered[:need])
                high = sum(ordered[-need:])
                eps = 1e-9 * max(1.0, abs(target))
                if target < current + low - eps or target > current + high + eps:
                    return True
            elif not values and not _values_equal(current, target):
                return True
        return False

    def complete_ok() -> bool:
        for node_id, target in count_target.items():
            if node_count[node_id] != target:
                return False
        for node_id, target in sum_target.items():
            if not _values_equal(node_sum[node_id], target):
                return False
        if enforce_contiguity:
            for leaf_id in contiguous_leaves:
                if not _connected(coords[leaf_id]):
                    return False
        return True

    def add_assignment(cell_index: int, zone_id: str | None) -> None:
        cell = cells[cell_index]
        assignment[cell_index] = zone_id
        decided[cell_index] = True
        if zone_id is not None:
            leaf_count[zone_id] += 1
            coords[zone_id].add((cell.row, cell.col))
            value = float(cell.value) if cell.value is not None else 0.0
            for node_id in node_ids:
                if zone_id in subtree_set[node_id]:
                    node_count[node_id] += 1
                    node_sum[node_id] += value

    def remove_assignment(cell_index: int, zone_id: str | None) -> None:
        cell = cells[cell_index]
        assignment[cell_index] = None
        decided[cell_index] = False
        if zone_id is not None:
            leaf_count[zone_id] -= 1
            coords[zone_id].discard((cell.row, cell.col))
            value = float(cell.value) if cell.value is not None else 0.0
            for node_id in node_ids:
                if zone_id in subtree_set[node_id]:
                    node_count[node_id] -= 1
                    node_sum[node_id] -= value

    def dfs(position: int) -> None:
        nonlocal visits
        visits += 1
        if collect_limit is not None and len(solutions) >= collect_limit:
            return
        if position == len(search_order):
            if complete_ok():
                solutions.append(list(assignment))
            return
        if prune():
            return

        cell_index = search_order[position]
        cell = cells[cell_index]

        options: list[str | None] = []
        if cell.valid:
            for candidate in cell.candidates:
                if candidate not in leaf_index:
                    continue
                caps_ok = all(
                    node_count[node_id] < count_target[node_id]
                    for node_id in node_ids
                    if candidate in subtree_set[node_id] and node_id in count_target
                )
                if caps_ok:
                    options.append(candidate)
            options.append(None)
        else:
            options.append(None)

        for zone_id in options:
            add_assignment(cell_index, zone_id)
            dfs(position + 1)
            remove_assignment(cell_index, zone_id)
            if collect_limit is not None and len(solutions) >= collect_limit:
                return

    dfs(0)
    counters = {"visits": visits, "solutions": len(solutions)}
    return solutions, counters


def _assignment_key(
    assignment: Sequence[str | None], problem: _Problem
) -> tuple[int, tuple[int, ...], tuple[int, ...]]:
    cells = problem.cells
    zone_order_index = {z.id: z.order for z in problem.zones}
    sentinel = len(problem.zones)
    matches = 0
    flags: list[int] = []
    signature: list[int] = []
    for index, cell in enumerate(cells):
        zone_id = assignment[index]
        followed = int(
            zone_id is not None
            and cell.first_choice is not None
            and zone_id == cell.first_choice
        )
        matches += followed
        flags.append(followed)
        signature.append(
            zone_order_index.get(zone_id, sentinel)
            if zone_id is not None
            else sentinel
        )
    return matches, tuple(flags), tuple(signature)


def _key_better(candidate: tuple, best: tuple | None) -> bool:
    if best is None:
        return True
    c_matches, c_flags, c_sig = candidate
    b_matches, b_flags, b_sig = best
    if c_matches != b_matches:
        return c_matches > b_matches
    if c_flags != b_flags:
        return c_flags > b_flags
    return c_sig < b_sig


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def _diagnose(
    problem: _Problem,
    relaxed_solutions: list[list[str | None]] | None = None,
) -> list[dict[str, Any]]:
    zones = problem.zones
    cells = problem.cells
    children = problem.children
    zone_by_id = {z.id: z for z in zones}
    issues: list[dict[str, Any]] = []

    for zone in zones:
        leaf_ids = subtree_leaf_ids(zone.id, children)
        explicit_counts = [
            zone_by_id[zid].count
            for zid in leaf_ids
            if zone_by_id[zid].count is not None
        ]
        if zone.count is not None and len(explicit_counts) == len(leaf_ids):
            if sum(explicit_counts) != zone.count:
                issues.append({
                    "code": "tree_count_mismatch",
                    "severity": "error",
                    "zone_id": zone.id,
                    "message": (
                        f"母区 {zone.id} 清点数 {zone.count} 与其末级子区件数之和 "
                        f"{sum(explicit_counts)} 不一致"
                    ),
                    "expected": zone.count,
                    "child_count_sum": sum(explicit_counts),
                })
        if zone.total is not None:
            child_totals = [
                zone_by_id[zid].total
                for zid in leaf_ids
                if zone_by_id[zid].total is not None
            ]
            if len(child_totals) == len(leaf_ids) and not _values_equal(
                sum(child_totals), zone.total
            ):
                issues.append({
                    "code": "tree_total_mismatch",
                    "severity": "error",
                    "zone_id": zone.id,
                    "message": (
                        f"母区 {zone.id} 签总量 {zone.total} 与其末级子区签总量之和 "
                        f"{sum(child_totals)} 不一致"
                    ),
                    "expected": zone.total,
                    "child_total_sum": sum(child_totals),
                })

    missing_cells: list[dict[str, Any]] = []
    uncovered_cells: list[dict[str, Any]] = []
    for cell in cells:
        coord = [cell.row, cell.col]
        if not cell.valid:
            missing_cells.append({
                "code": "nodata_cell",
                "severity": "error",
                "cell": coord,
                "row": cell.row,
                "col": cell.col,
                "value": _native(cell.value),
                "touched_by": list(cell.touched_by),
                "candidates": list(cell.candidates),
                "message": (
                    f"格 ({cell.row},{cell.col}) 为缺测像元"
                    + (
                        f"，被区 {', '.join(cell.touched_by)} 的 all_touched 界址触及"
                        if cell.touched_by
                        else ""
                    )
                    + "；有实体但 nodata，不能给任何区凑件数"
                ),
            })
        elif not cell.candidates:
            uncovered_cells.append({
                "code": "uncovered",
                "severity": "info",
                "cell": coord,
                "row": cell.row,
                "col": cell.col,
                "value": cell.value,
                "message": f"格 ({cell.row},{cell.col}) 没有任何调查区覆盖，出未覆盖",
            })
    issues.extend(missing_cells)
    issues.extend(uncovered_cells)

    for zone in zones:
        leaf_ids = set(subtree_leaf_ids(zone.id, children))
        reachable = [
            c for c in cells
            if c.valid and any(zid in leaf_ids for zid in c.candidates)
        ]
        reachable_values = [c.value for c in reachable]
        touched_missing = [
            c for c in cells
            if not c.valid and any(zid in leaf_ids for zid in c.touched_by)
        ]

        if zone.count is not None and len(reachable) < zone.count:
            issues.append({
                "code": "count_shortfall",
                "severity": "error",
                "zone_id": zone.id,
                "required": zone.count,
                "valid_candidate_count": len(reachable),
                "available_cells": [
                    {"cell": [c.row, c.col], "value": _native(c.value)}
                    for c in reachable
                ],
                "blocking_missing_cells": [
                    {
                        "cell": [c.row, c.col],
                        "value": _native(c.value),
                        "touched_by": list(c.touched_by),
                    }
                    for c in touched_missing
                ],
                "shortfall": zone.count - len(reachable),
                "message": (
                    f"区 {zone.id} 已签非缺测像元数 {zone.count}，但 all_touched 口径下"
                    f"只有 {len(reachable)} 个有效候选格"
                    + (
                        f"；缺测格 {[[c.row, c.col] for c in touched_missing]} 不能计件"
                        if touched_missing
                        else ""
                    )
                ),
            })

        if zone.total is not None and zone.count is not None:
            if not _subset_sum_possible(reachable_values, zone.count, zone.total):
                achievable = []
                if len(reachable_values) <= 24:
                    achievable = sorted(
                        {
                            round(sum(combo), 9)
                            for combo in _combinations(
                                reachable_values, zone.count
                            )
                        }
                    )[:20]
                issues.append({
                    "code": "sum_unachievable",
                    "severity": "error",
                    "zone_id": zone.id,
                    "required_total": zone.total,
                    "required_count": zone.count,
                    "candidate_values": [_native(v) for v in reachable_values],
                    "achievable_totals": achievable,
                    "message": (
                        f"区 {zone.id} 要求 {zone.count} 格且原值合计 {zone.total}，"
                        "但候选有效格中不存在这样的组合"
                    ),
                })

    locked_leaves = [z for z in problem.leaves if z.contiguous]
    if locked_leaves and relaxed_solutions:
        any_connected = False
        examples = []
        for assignment in relaxed_solutions[:20]:
            per_leaf: dict[str, set[tuple[int, int]]] = {
                z.id: set() for z in problem.leaves
            }
            for index, zone_id in enumerate(assignment):
                if zone_id is not None:
                    cell = cells[index]
                    per_leaf[zone_id].add((cell.row, cell.col))
            bad = []
            for leaf in locked_leaves:
                coords = per_leaf[leaf.id]
                if _connected(coords):
                    any_connected = True
                else:
                    bad.append({
                        "zone_id": leaf.id,
                        "cells": [[r, c] for r, c in sorted(coords)],
                        "connected": False,
                        "message": (
                            f"末级区 {leaf.id} 分派格 {sorted(coords)} 不满足四边连续；"
                            "缺测格与未划给它的格不能作过桥"
                        ),
                    })
            if bad and len(examples) < 5:
                examples.append({
                    "assignment": {
                        cells[i].key: zone_id
                        for i, zone_id in enumerate(assignment)
                        if zone_id
                    },
                    "disconnected": bad,
                })
        if not any_connected:
            issues.append({
                "code": "contiguity_conflict",
                "severity": "error",
                "locked_zones": [z.id for z in locked_leaves],
                "examples": examples,
                "message": (
                    "份额与值合计单独看都能满足，但所有候选划分中被锁连片的末级区都无法"
                    "构成四边连续的一块，整卷不能交"
                ),
            })

    if not [i for i in issues if i.get("severity") == "error"]:
        issues.append({
            "code": "no_feasible_partition",
            "severity": "error",
            "message": "没有找到同时满足件数、合计与连片条件的实际划分",
        })
    return issues


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------


def _unassigned_reason(
    cell: GridCell,
    assignment: Sequence[str | None],
    problem: _Problem,
) -> dict[str, Any]:
    zone_by_id = {z.id: z for z in problem.zones}
    assigned_by_zone: dict[str, list[GridCell]] = {z.id: [] for z in problem.zones}
    for index, zone_id in enumerate(assignment):
        if zone_id is not None:
            assigned_by_zone.setdefault(zone_id, []).append(problem.cells[index])

    blocking = []
    all_full = True
    for candidate in cell.candidates:
        zone = zone_by_id.get(candidate)
        assigned_cells = assigned_by_zone.get(candidate, [])
        quota = zone.count if zone is not None else None
        is_full = quota is None or len(assigned_cells) >= quota
        all_full = all_full and is_full
        blocking.append({
            "zone_id": candidate,
            "quota": quota,
            "assigned_count": len(assigned_cells),
            "assigned_cells": [
                {"cell": [c.row, c.col], "value": _native(c.value)}
                for c in assigned_cells
            ],
        })

    if all_full and cell.candidates:
        code = "quota_full"
        message = "该有效格未被选中：所有可覆盖区的已签件数份额均已由其他格满足"
    elif cell.candidates:
        code = "not_selected"
        message = "该有效格未进入最优划分：按先满足件数、再沿第一选择与给定顺序的规则未被选中"
    else:
        code = "uncovered"
        message = "没有调查区覆盖该格"
    return {"code": code, "message": message, "blocking_zones": blocking}


def _tree_view(
    zones: Sequence[ZoneSpec],
    children: Mapping[str, list[str]],
    zone_reports: Mapping[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    by_id = {z.id: z for z in zones}
    roots = [z.id for z in zones if z.parent is None]
    roots.sort(key=lambda zid: by_id[zid].order)

    def node(zid: str) -> dict[str, Any]:
        zone = by_id[zid]
        return {
            "id": zid,
            "parent_id": zone.parent,
            "level": "leaf" if not children.get(zid) else "parent",
            "report": zone_reports.get(zid),
            "children": [node(child) for child in children.get(zid, [])],
        }

    return [node(root) for root in roots]


def _build_result(
    problem: _Problem,
    best: list[str | None] | None,
    best_key: tuple | None,
    search_counters: dict[str, Any],
    issues: list[dict[str, Any]],
) -> dict[str, Any]:
    zones = problem.zones
    cells = problem.cells
    children = problem.children
    parent_of = problem.parent_of
    feasible = best is not None

    assignment_map: dict[str, str] = {}
    assigned_indices: dict[str, list[int]] = {z.id: [] for z in zones}
    if feasible:
        for index, zone_id in enumerate(best):
            if zone_id is not None:
                assignment_map[cells[index].key] = zone_id
                assigned_indices.setdefault(zone_id, []).append(index)

    cell_records: list[dict[str, Any]] = []
    for index, cell in enumerate(cells):
        zone_id = best[index] if feasible else None
        if not cell.valid:
            status = "nodata"
            reason: dict[str, Any] | None = {
                "code": "nodata",
                "message": "缺测像元，不能分配给任何区，也不能作连片过桥",
            }
        elif not cell.candidates:
            status = "uncovered"
            reason = {"code": "uncovered", "message": "没有调查区覆盖该格，出未覆盖"}
        elif zone_id is not None:
            status = "assigned"
            reason = None
        else:
            status = "unassigned"
            reason = (
                _unassigned_reason(cell, best or [None] * len(cells), problem)
                if feasible
                else {
                    "code": "allocation_not_delivered",
                    "message": "划分不可行，本格未派；详见 blockers",
                }
            )

        cell_records.append({
            "row": cell.row,
            "col": cell.col,
            "cell": [cell.row, cell.col],
            "key": cell.key,
            "value": _native(cell.value),
            "valid": bool(cell.valid),
            "status": status,
            "zone_id": zone_id,
            "zone": zone_id,
            "parent_id": parent_of.get(zone_id) if zone_id else None,
            "first_choice": cell.first_choice,
            "first_choice_followed": bool(
                zone_id is not None
                and cell.first_choice is not None
                and zone_id == cell.first_choice
            ),
            "candidates": list(cell.candidates),
            "touched_by": list(cell.touched_by),
            "reason": reason,
        })

    zone_reports: dict[str, dict[str, Any]] = {}
    for zone in zones:
        leaf_ids = subtree_leaf_ids(zone.id, children)
        values: list[Any] = []
        pixels: list[dict[str, Any]] = []
        hits = 0
        for leaf_id in leaf_ids:
            for cell_index in assigned_indices.get(leaf_id, []):
                cell = cells[cell_index]
                values.append(cell.value)
                followed = (
                    cell.first_choice is not None and best[cell_index] == cell.first_choice
                )
                pixels.append({
                    "row": cell.row,
                    "col": cell.col,
                    "cell": [cell.row, cell.col],
                    "value": _native(cell.value),
                    "first_choice": cell.first_choice,
                    "first_choice_followed": bool(followed),
                })
                if followed:
                    hits += 1
        pixels.sort(key=lambda p: (p["row"], p["col"]))
        stats = _stats(values)
        coords = {(p["row"], p["col"]) for p in pixels}
        report = {
            "id": zone.id,
            "zone_id": zone.id,
            "order": zone.order,
            "parent_id": zone.parent,
            "children": list(children.get(zone.id, [])),
            "is_leaf": not children.get(zone.id),
            "level": "leaf" if not children.get(zone.id) else "parent",
            "signed_count": zone.count,
            "signed_total": zone.total,
            "contiguous_required": bool(zone.contiguous),
            "connected": _connected(coords) if zone.contiguous else None,
            "first_choice_hits": hits,
            "pixels": pixels,
            **stats,
        }
        if zone.count is not None:
            report["count_matches_signed"] = stats["count"] == zone.count
        if zone.total is not None:
            report["total_matches_signed"] = _values_equal(stats["sum"], zone.total)
        zone_reports[zone.id] = report

    assignments = [
        {
            "row": cell.row,
            "col": cell.col,
            "cell": [cell.row, cell.col],
            "key": cell.key,
            "value": _native(cell.value),
            "zone_id": best[index] if feasible else None,
            "zone": best[index] if feasible else None,
        }
        for index, cell in enumerate(cells)
        if feasible and best[index] is not None
    ]

    unassigned = [r for r in cell_records if r["status"] == "unassigned"]
    uncovered = [r for r in cell_records if r["status"] == "uncovered"]
    missing = [r for r in cell_records if r["status"] == "nodata"]
    # On an infeasible delivery every diagnostic error is a blocker; on a
    # successful partition nodata/uncovered cells are reported in their own
    # lists and do not block the signed quotas.
    blockers = (
        [issue for issue in issues if issue.get("severity") == "error"]
        if not feasible
        else []
    )

    matches = best_key[0] if best_key else 0
    candidate_first_total = sum(1 for c in cells if c.valid and c.candidates)

    return {
        "ok": feasible,
        "feasible": feasible,
        "status": "ok" if feasible else "infeasible",
        "all_touched": (
            problem.raster_info.get("all_touched", True)
            if problem.raster_info
            else True
        ),
        "tie_break": "zone-order then row-major cell order",
        "raster": problem.raster_info,
        "cells": cell_records,
        "pixels": cell_records,
        "assignments": assignments,
        "assignment_map": assignment_map,
        "zones": zone_reports,
        "zone_reports": zone_reports,
        "tree": _tree_view(zones, children, zone_reports),
        "unassigned": unassigned,
        "uncovered": uncovered,
        "missing": missing,
        "issues": issues,
        "blockers": blockers,
        "search": search_counters,
        "summary": {
            "cells_total": len(cells),
            "valid_cells": sum(1 for c in cells if c.valid),
            "assigned_cells": len(assignments),
            "unassigned_cells": len(unassigned),
            "uncovered_cells": len(uncovered),
            "missing_cells": len(missing),
            "zones_total": len(zones),
            "leaf_zones_total": len(problem.leaves),
            "first_choice_matches": matches,
            "first_choice_candidate_cells": candidate_first_total,
        },
    }


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def reconcile_cells(
    cells: Any,
    zones: Any,
    *,
    counts: Mapping[str, Any] | Sequence[Any] | None = None,
    totals: Mapping[str, Any] | Sequence[Any] | None = None,
    priorities: Mapping[str, Any] | Sequence[Any] | None = None,
    parents: Mapping[str, str] | None = None,
    contiguous: Mapping[str, Any] | Sequence[Any] | None = None,
    priority_order: Sequence[str] | None = None,
    cell_preferences: Mapping[str, Any] | None = None,
    tie_break: str = "order",
) -> dict[str, Any]:
    """Reconcile an explicit cell table against zone specifications.

    Parameters
    ----------
    cells:
        Sequence of mappings (or :class:`GridCell`) with ``row``/``col`` and
        ``value`` plus ``candidates`` (zone ids touching the cell under the
        chosen rasterisation convention).
    zones:
        Zone records in any form accepted by :func:`build_zones` (plain spec
        dicts, GeoJSON features/FeatureCollections, a ``{id: spec}`` mapping
        or a vector path).  Counts/totals/priority/parent/contiguity may also
        be supplied through the dedicated mapping arguments.
    priority_order:
        Best-first ordering of zone ids used to derive each cell's registered
        first choice when no explicit per-cell preference is given.
    tie_break:
        Only ``"order"`` is supported: equal optimums are resolved by the
        supplied zone order and row-major cell order.

    Returns
    -------
    dict
        Full reconciliation result with per-cell destinations, per-zone and
        parent/child recomputed statistics, the canonical partition and
        structured diagnostics when no feasible partition exists.
    """
    zone_specs = build_zones(
        zones,
        counts=counts,
        totals=totals,
        priorities=priorities,
        parents=parents,
        contiguous=contiguous,
        priority_order=priority_order,
    )
    grid_cells = cells_from_records(cells)
    _apply_priority_to_cells(grid_cells, zone_specs, cell_preferences)

    children, parent_of, leaves = build_tree(zone_specs)
    problem = _Problem(
        zones=zone_specs,
        cells=grid_cells,
        children=children,
        parent_of=parent_of,
        leaves=leaves,
    )

    best, best_key, counters = _solve_best(problem)

    if best is None:
        relaxed, _ = _search_assignments(
            problem, enforce_contiguity=False, collect_limit=64
        )
        issues = _diagnose(problem, relaxed)
    else:
        issues = [
            issue
            for issue in _diagnose(problem, None)
            if issue.get("code") != "no_feasible_partition"
        ]

    return _build_result(problem, best, best_key, counters, issues)


def reconcile_zones(
    raster: Any,
    zones: Any,
    *,
    affine: Affine | None = None,
    nodata: Any = None,
    band: int = 1,
    all_touched: bool = True,
    boundless: bool = True,
    counts: Mapping[str, Any] | Sequence[Any] | None = None,
    totals: Mapping[str, Any] | Sequence[Any] | None = None,
    priorities: Mapping[str, Any] | Sequence[Any] | None = None,
    parents: Mapping[str, str] | None = None,
    contiguous: Mapping[str, Any] | Sequence[Any] | None = None,
    priority_order: Sequence[str] | None = None,
    cell_preferences: Mapping[str, Any] | None = None,
    tie_break: str = "order",
    layer: int | str = 0,
    engine: str | None = None,
    chunk_size: int = 65536,
) -> dict[str, Any]:
    """Reconcile overlapping zones against a local raster.

    Raster/vector driver for :func:`reconcile_cells`.  It opens only the
    windows/tiles intersecting the supplied aligned boundaries, rasterises
    each zone with ``all_touched`` (default ``True``, matching the caller's
    existing work-order convention), removes nodata cells from the assignable
    set, solves the quota/priority/tree/contiguity problem and returns the
    published partition plus statistics recomputed from the original pixels.

    The original :func:`rasterstats.zonal_stats` call is unaffected.
    """
    zone_specs = build_zones(
        zones,
        counts=counts,
        totals=totals,
        priorities=priorities,
        parents=parents,
        contiguous=contiguous,
        priority_order=priority_order,
        layer=layer,
        engine=engine,
        chunk_size=chunk_size,
    )
    grid_cells, raster_info = extract_cells(
        raster,
        zone_specs,
        affine=affine,
        nodata=nodata,
        band=band,
        all_touched=all_touched,
        boundless=boundless,
        cell_preferences=cell_preferences,
    )
    _apply_priority_to_cells(grid_cells, zone_specs, cell_preferences)

    children, parent_of, leaves = build_tree(zone_specs)
    problem = _Problem(
        zones=zone_specs,
        cells=grid_cells,
        children=children,
        parent_of=parent_of,
        leaves=leaves,
        raster_info=raster_info,
    )

    best, best_key, counters = _solve_best(problem)

    if best is None:
        relaxed, _ = _search_assignments(
            problem, enforce_contiguity=False, collect_limit=64
        )
        issues = _diagnose(problem, relaxed)
    else:
        issues = [
            issue
            for issue in _diagnose(problem, None)
            if issue.get("code") != "no_feasible_partition"
        ]

    return _build_result(problem, best, best_key, counters, issues)


def reconcile_work_order(
    order: Mapping[str, Any],
    *,
    raster: Any = None,
    zones: Any = None,
) -> dict[str, Any]:
    """Run reconciliation from a single work-order / sign-off mapping.

    The mapping may use the same keyword names as :func:`reconcile_zones`
    (``counts``, ``totals``, ``priorities``, ``parents``, ``contiguous``,
    ``priority_order``, ``cell_preferences``, ``all_touched``, ``nodata``,
    ``band``, ``affine``) plus a few Chinese aliases (``raster``/``栅格``,
    ``zones``/``区界``, ``counts``/``清点数``, ``totals``/``总量``).  When
    the order already contains explicit ``cells`` observations,
    :func:`reconcile_cells`` is used; otherwise the raster driver runs.
    """
    if not isinstance(order, Mapping):
        raise ReconciliationError("work order must be a mapping")
    order = dict(order)

    raster = raster if raster is not None else order.get(
        "raster", order.get("raster_path", order.get("栅格"))
    )
    zones = zones if zones is not None else order.get(
        "zones",
        order.get("zone_layer", order.get("boundaries", order.get("区界"))),
    )

    priority_order = order.get("priority_order") or order.get(
        "priority_order_ids", order.get("原区优先级")
    )
    affine = order.get("affine")
    if isinstance(affine, (list, tuple)):
        affine = Affine(*affine)

    common = {
        "counts": order.get("counts") or order.get("clear_counts") or order.get("清点数"),
        "totals": order.get("totals")
        or order.get("value_totals")
        or order.get("总量")
        or order.get("签总量"),
        "priorities": order.get("priorities") or order.get("priority_map"),
        "parents": order.get("parents"),
        "contiguous": order.get("contiguous"),
        "priority_order": priority_order,
        "cell_preferences": order.get("cell_preferences") or order.get("preferences"),
        "tie_break": order.get("tie_break", "order"),
    }

    cells = order.get("cells")
    if cells is not None:
        return reconcile_cells(cells, zones, **common)

    if raster is None or zones is None:
        raise ReconciliationError(
            "work order must provide raster and zones (or explicit cells)"
        )

    return reconcile_zones(
        raster,
        zones,
        affine=affine,
        nodata=order.get("nodata"),
        band=int(order.get("band", 1) or 1),
        all_touched=bool(order.get("all_touched", True)),
        boundless=bool(order.get("boundless", True)),
        layer=order.get("layer", 0),
        engine=order.get("engine"),
        chunk_size=int(order.get("chunk_size", 65536) or 65536),
        **common,
    )


reconcile_order = reconcile_work_order


def _apply_priority_to_cells(
    cells: list[GridCell],
    zones: Sequence[ZoneSpec],
    cell_preferences: Mapping[str, Any] | None,
) -> None:
    priority_of = {z.id: z.priority for z in zones}
    order_of = {z.id: z.order for z in zones}
    for cell in cells:
        if cell_preferences and cell.key in cell_preferences:
            ordered_override = [
                zid
                for zid in _as_id_list(cell_preferences[cell.key])
                if zid in cell.candidates
            ]
            if ordered_override:
                cell.candidates = tuple(
                    ordered_override
                    + [zid for zid in cell.candidates if zid not in ordered_override]
                )
        if cell.candidates:
            ordered = sorted(
                cell.candidates,
                key=lambda zid: (priority_of.get(zid, 1 << 30), order_of.get(zid, 1 << 30)),
            )
            cell.candidates = tuple(ordered)
            if cell.first_choice is None or cell.first_choice not in cell.candidates:
                cell.first_choice = cell.candidates[0]


def _solve_best(problem: _Problem):
    solutions, counters = _search_assignments(problem)
    best = None
    best_key = None
    for candidate in solutions:
        key = _assignment_key(candidate, problem)
        if _key_better(key, best_key):
            best = candidate
            best_key = key
    return best, best_key, counters


# Convenience aliases -------------------------------------------------------

reconcile = reconcile_zones
reconcile_pixels = reconcile_cells
solve_partition = reconcile_cells
allocate_pixels = reconcile_zones
allocate_zones = reconcile_zones
allocate_cells = reconcile_cells
assign_pixels = reconcile_zones
assign_cells = reconcile_cells


def result_to_geojson(
    result: Mapping[str, Any], *, include_zones: bool = True
) -> dict[str, Any]:
    """Serialise a result as a GeoJSON FeatureCollection.

    Every processed cell becomes a point feature at the cell centre carrying
    its destination, original value and reason; zone reports are emitted as
    null-geometry summary features keyed by zone id (no full boundaries are
    pulled for drawing).
    """
    features: list[dict[str, Any]] = []
    raster_info = result.get("raster") or {}
    affine_values = raster_info.get("affine")
    transform = Affine(*affine_values) if affine_values else Affine(1, 0, 0, 0, -1, 0)

    for cell in result.get("cells", []):
        row, col = cell["row"], cell["col"]
        x, y = transform * (col + 0.5, row + 0.5)
        properties = {k: v for k, v in cell.items() if k != "cell"}
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [float(x), float(y)]},
            "properties": properties,
        })

    if include_zones:
        for report in (result.get("zones") or {}).values():
            features.append({
                "type": "Feature",
                "geometry": None,
                "properties": {"kind": "zone_report", **report},
            })

    return {"type": "FeatureCollection", "features": features}
