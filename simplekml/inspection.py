"""Shift-aware, non-overlapping inspection map export built on simplekml.

This module turns a *handover sheet* (shifts, authorized rectangular source
ranges, per-source Region/Lod pixel bands and source priority) into KML in
which the map layers really switch:

* overlapping team boxes are cut into disjoint, priority-winning product
  tiles (rectangle partition);
* high-detail tiles get a complementary overview fallback band with a
  non-overlapping ``Lod`` range, so the overview layer fills every range the
  high layer cannot show (below its pixel threshold);
* revision windows and rollbacks are modelled as half-open time segments and
  every product feature carries its own ``TimeSpan``;
* business landmarks shared by several source images are emitted exactly once
  per time segment, assigned to the winning product tile by its actual visible
  range (never twice at the same place/time);
* every product layer carries ``ExtendedData`` provenance pointing at the exact
  authorized source image it was derived from.

The companion reader/evaluator (:func:`read_kml` / :func:`evaluate`) reads the
*written* KML back and reproduces the offline terminal's Region/Lod + TimeSpan
selection against a fixed local viewport rig, so exports can be verified on
this machine without Google Earth or a network.

Area and time boundaries follow the handover sheet's half-open rule:

* rectangles are ``[west, east) x [south, north)``;
* time ranges are ``[begin, end)``.

The pixel metric used by the local rig is the integer screen-pixel extent of a
Region box under a deterministic equirectangular calibration
(:class:`ProjectionRig`); it is deliberately fixed so threshold crossings are
reproducible.  The KML itself still uses the standard ``Region``/``Lod``
elements (inclusive ``minLodPixels``/``maxLodPixels`` semantics).
"""

from __future__ import annotations

import json
import math
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from simplekml.kml import Kml
from simplekml.region import LatLonAltBox, Lod, Region
from simplekml.timeprimitive import TimeSpan

KML_NS = "http://www.opengis.net/kml/2.2"

#: Data names written into every product feature's ``ExtendedData``.
DATA_LAYER_ID = "inspectionLayerId"
DATA_SHIFT_ID = "shiftId"
DATA_SEGMENT_ID = "segmentId"
DATA_SOURCE_ID = "authorizedSourceId"
DATA_SOURCE_NAME = "authorizedSourceName"
DATA_SOURCE_IMAGE = "authorizedSourceImage"
DATA_SOURCE_PRIORITY = "sourcePriority"
DATA_PRODUCT_KIND = "productKind"
DATA_ROLE = "sourceRole"
DATA_DERIVATION = "derivation"
DATA_BOX_WEST = "effectiveWest"
DATA_BOX_EAST = "effectiveEast"
DATA_BOX_SOUTH = "effectiveSouth"
DATA_BOX_NORTH = "effectiveNorth"
DATA_LOD_MIN = "lodMinPixels"
DATA_LOD_MAX = "lodMaxPixels"
DATA_BUSINESS_ID = "businessId"
DATA_OWNER_LAYER = "ownerLayerId"
DATA_DEDUP = "dedupRule"

DOC_RIG_LAT = "rigMetersPerDegreeLat"
DOC_RIG_LON = "rigMetersPerDegreeLon"
DOC_RIG_NAME = "rigName"
DOC_RULES = "handoverHalfOpenRules"
DOC_ENTRY = "exportEntry"


class HandoverError(ValueError):
    """Raised when a handover sheet is incomplete or inconsistent."""


# ---------------------------------------------------------------------------
# Half-open geometry and time
# ---------------------------------------------------------------------------

def parse_iso(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (trailing ``Z`` accepted) into datetime."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


@dataclass(frozen=True)
class TimeRange:
    """Half-open time interval ``[begin, end)`` (``end=None`` means open)."""

    begin: datetime
    end: Optional[datetime] = None

    @classmethod
    def of(cls, begin_text: str, end_text: Optional[str] = None) -> "TimeRange":
        begin = parse_iso(begin_text)
        if begin is None:
            raise HandoverError("TimeRange requires a begin timestamp")
        return cls(begin=begin, end=parse_iso(end_text))

    def contains(self, instant: datetime) -> bool:
        return self.begin <= instant and (self.end is None or instant < self.end)

    def begin_text(self) -> str:
        return self.begin.isoformat()

    def end_text(self) -> Optional[str]:
        return self.end.isoformat() if self.end is not None else None


@dataclass(frozen=True)
class Rect:
    """Axis-aligned geographic rectangle with the half-open convention.

    Membership is ``west <= lon < east`` and ``south <= lat < north``.  The
    east and north edges therefore belong to the neighbouring box, matching the
    handover sheet's area boundary rule.
    """

    west: float
    east: float
    south: float
    north: float

    def __post_init__(self) -> None:
        if not (self.west < self.east and self.south < self.north):
            raise HandoverError(
                f"Invalid half-open rectangle {self!r}: need west<east and south<north"
            )

    @property
    def width_deg(self) -> float:
        return self.east - self.west

    @property
    def height_deg(self) -> float:
        return self.north - self.south

    def contains(self, lon: float, lat: float) -> bool:
        return (
            self.west <= lon < self.east
            and self.south <= lat < self.north
        )

    def intersects(self, other: "Rect") -> bool:
        """Half-open intersection test (edge-only contact is not overlap)."""
        return (
            max(self.west, other.west) < min(self.east, other.east)
            and max(self.south, other.south) < min(self.north, other.north)
        )

    def overlaps_closed(self, other: "Rect") -> bool:
        """Closed-edge overlap test used for viewport culling."""
        return (
            max(self.west, other.west) <= min(self.east, other.east)
            and max(self.south, other.south) <= min(self.north, other.north)
        )

    def intersection(self, other: "Rect") -> Optional["Rect"]:
        west = max(self.west, other.west)
        east = min(self.east, other.east)
        south = max(self.south, other.south)
        north = min(self.north, other.north)
        if west < east and south < north:
            return Rect(west, east, south, north)
        return None

    def difference_parts(self, other: "Rect") -> list["Rect"]:
        """Return the disjoint half-open rectangles covering ``self - other``."""
        overlap = self.intersection(other)
        if overlap is None:
            return [self]
        parts: list[Rect] = []
        # West strip: full latitude span, longitude [self.west, overlap.west)
        if self.west < overlap.west:
            parts.append(Rect(self.west, overlap.west, self.south, self.north))
        # East strip: longitude [overlap.east, self.east)
        if overlap.east < self.east:
            parts.append(Rect(overlap.east, self.east, self.south, self.north))
        # Middle band below the overlap
        if self.south < overlap.south:
            parts.append(
                Rect(overlap.west, overlap.east, self.south, overlap.south)
            )
        # Middle band above the overlap
        if overlap.north < self.north:
            parts.append(
                Rect(overlap.west, overlap.east, overlap.north, self.north)
            )
        return parts

    def compact(self, digits: int = 4) -> str:
        return (
            f"[{self.west:.{digits}f},{self.east:.{digits}f})"
            f"x[{self.south:.{digits}f},{self.north:.{digits}f})"
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "west": self.west,
            "east": self.east,
            "south": self.south,
            "north": self.north,
        }


# ---------------------------------------------------------------------------
# Handover sheet domain model
# ---------------------------------------------------------------------------

@dataclass
class Shift:
    """An inspection shift with a half-open ``[begin, end)`` schedule."""

    id: str
    name: str
    begin: str
    end: str

    @property
    def begin_dt(self) -> datetime:
        return parse_iso(self.begin)  # type: ignore[return-value]

    @property
    def end_dt(self) -> datetime:
        return parse_iso(self.end)  # type: ignore[return-value]

    @property
    def time_range(self) -> TimeRange:
        return TimeRange(self.begin_dt, self.end_dt)


@dataclass
class SourceLayer:
    """One authorized source image from the handover sheet.

    ``box`` is the authorized rectangular range (half-open).  ``shift_ids``
    lists the shifts in which this source is commissioned.  ``time_ranges``
    optionally narrows availability inside a shift (revision windows); an
    empty tuple means the whole shift.  ``supersedes`` lists source ids that
    are suspended for as long as this source is active (a revision re-issuing
    the authorized range).
    """

    id: str
    name: str
    image: str
    box: Rect
    priority: int = 0
    shift_ids: tuple[str, ...] = ()
    min_lod_pixels: int = 0
    max_lod_pixels: int = -1
    time_ranges: tuple[TimeRange, ...] = ()
    supersedes: tuple[str, ...] = ()
    role: str = "detail"  # "overview" | "detail" | "revision"
    note: str = ""


@dataclass
class BusinessLandmark:
    """A business landmark (device) that may appear in several source images."""

    id: str
    name: str
    lon: float
    lat: float
    source_ids: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Viewport:
    """A fixed local test viewport.

    The viewport is defined by its pixel size, centre and ground resolution
    (metres per pixel); the projection rig turns Region boxes into pixel
    extents and the viewport into a geographic window for culling.
    """

    name: str
    width_px: int
    height_px: int
    center_lon: float
    center_lat: float
    meters_per_pixel: float
    note: str = ""


@dataclass(frozen=True)
class ProjectionRig:
    """Deterministic equirectangular calibration for local pixel checks."""

    name: str = "fixed-local-equirect-rig-v1"
    meters_per_degree_lat: float = 111000.0
    meters_per_degree_lon: float = 85000.0


@dataclass
class HandoverSheet:
    """The complete handover data: district, shifts, sources, landmarks."""

    name: str
    district: Rect
    shifts: list[Shift]
    sources: list[SourceLayer]
    landmarks: list[BusinessLandmark] = field(default_factory=list)
    rig: ProjectionRig = field(default_factory=ProjectionRig)
    viewports: list[Viewport] = field(default_factory=list)

    def shift(self, shift_id: str) -> Shift:
        for shift in self.shifts:
            if shift.id == shift_id:
                return shift
        raise HandoverError(f"Unknown shift id {shift_id!r}")

    def source(self, source_id: str) -> SourceLayer:
        for source in self.sources:
            if source.id == source_id:
                return source
        raise HandoverError(f"Unknown source id {source_id!r}")

    def overview_source(self, shift_id: str) -> Optional[SourceLayer]:
        overviews = [
            source
            for source in self.sources
            if shift_id in source.shift_ids and source.role == "overview"
        ]
        if not overviews:
            return None
        return min(overviews, key=lambda s: s.priority)


# ---------------------------------------------------------------------------
# Planned product layers
# ---------------------------------------------------------------------------

@dataclass
class TimeSegment:
    id: str
    index: int
    begin: datetime
    end: datetime
    label: str = ""


@dataclass
class PlannedTile:
    """One product map layer written as a GroundOverlay."""

    id: str
    shift_id: str
    segment_id: str
    segment_begin: str
    segment_end: str
    source_id: str
    source_name: str
    image_href: str
    priority: int
    box: Rect
    lod_min: int
    lod_max: int
    kind: str  # "owner" | "lod_fallback"
    role: str
    derivation: str


@dataclass
class PlannedLandmark:
    """One de-duplicated business landmark Placemark for one time segment."""

    id: str
    business_id: str
    name: str
    lon: float
    lat: float
    shift_id: str
    segment_id: str
    begin: str
    end: str
    source_id: str
    source_name: str
    owner_tile_id: str
    arrangement: str


@dataclass
class InspectionPlan:
    sheet_name: str
    shift: Shift
    segments: list[TimeSegment]
    tiles: list[PlannedTile]
    landmarks: list[PlannedLandmark]

    def manifest_dict(self, sheet: Optional[HandoverSheet] = None) -> dict:
        return {
            "sheet": self.sheet_name,
            "exportEntry": "simplekml.inspection.export_shift",
            "halfOpenRules": {
                "area": "[west, east) x [south, north)",
                "time": "[begin, end)",
            },
            "shift": asdict(self.shift),
            "segments": [
                {
                    "id": seg.id,
                    "index": seg.index,
                    "begin": seg.begin.isoformat(),
                    "end": seg.end.isoformat(),
                    "label": seg.label,
                }
                for seg in self.segments
            ],
            "tiles": [
                {
                    **{
                        key: value
                        for key, value in asdict(tile).items()
                        if key != "box"
                    },
                    "box": tile.box.to_dict(),
                }
                for tile in self.tiles
            ],
            "landmarks": [asdict(mark) for mark in self.landmarks],
            "rig": asdict(sheet.rig) if sheet is not None else None,
            "viewports": [asdict(vp) for vp in sheet.viewports] if sheet else [],
        }


# ---------------------------------------------------------------------------
# Viewport pixel projection (fixed local rig)
# ---------------------------------------------------------------------------

def projected_pixels(
    box: Rect, viewport: Viewport, rig: ProjectionRig = ProjectionRig()
) -> tuple[float, float, int]:
    """Return ``(width_px, height_px, lod_metric)`` for a Region box.

    The LOD metric is the integer floor of the larger projected screen extent,
    i.e. the whole-screen pixel size the fixed local rig assigns to a Region.
    """
    width_px = box.width_deg * rig.meters_per_degree_lon / viewport.meters_per_pixel
    height_px = box.height_deg * rig.meters_per_degree_lat / viewport.meters_per_pixel
    metric = int(math.floor(max(width_px, height_px) + 1e-9))
    return width_px, height_px, metric


def viewport_ground_rect(
    viewport: Viewport, rig: ProjectionRig = ProjectionRig()
) -> Rect:
    """Geographic rectangle covered by the viewport window."""
    lon_span = viewport.width_px * viewport.meters_per_pixel / rig.meters_per_degree_lon
    lat_span = viewport.height_px * viewport.meters_per_pixel / rig.meters_per_degree_lat
    return Rect(
        viewport.center_lon - lon_span / 2.0,
        viewport.center_lon + lon_span / 2.0,
        viewport.center_lat - lat_span / 2.0,
        viewport.center_lat + lat_span / 2.0,
    )


def lod_contains(metric_px: int, min_pixels: int, max_pixels: int) -> bool:
    """Standard KML Lod range test; ``maxLodPixels < 0`` means unbounded."""
    if metric_px < min_pixels:
        return False
    if max_pixels is not None and max_pixels >= 0 and metric_px > max_pixels:
        return False
    return True


# ---------------------------------------------------------------------------
# Planner: shifts + authorized boxes + Lod bands + priority -> switchable tiles
# ---------------------------------------------------------------------------

def _segment_label(segment_index: int, active: list[SourceLayer], suspended: set[str]) -> str:
    revisions = [s for s in active if s.role == "revision" and s.id not in suspended]
    if revisions:
        return "修订窗口：" + "、".join(s.name for s in revisions)
    details = [s for s in active if s.role in ("detail", "revision") and s.id not in suspended]
    if details:
        return "常规高层现场：" + "、".join(s.name for s in details)
    return "仅上层示意"


def plan_shift(sheet: HandoverSheet, shift_id: str) -> InspectionPlan:
    """Build the mutually organized product plan for one shift.

    The plan is fully deterministic and never reads or writes any previous
    shift's camera/view state: each call builds a fresh partition.
    """
    shift = sheet.shift(shift_id)
    shift_range = shift.time_range
    candidates = [s for s in sheet.sources if shift_id in s.shift_ids]
    if not candidates:
        raise HandoverError(f"Shift {shift_id!r} has no commissioned sources")

    # --- time segments from every half-open interval boundary --------------
    boundary_times = {shift_range.begin, shift_range.end}
    for source in candidates:
        ranges = source.time_ranges or (shift_range,)
        for time_range in ranges:
            if time_range.begin is not None:
                boundary_times.add(max(shift_range.begin, min(shift_range.end, time_range.begin)))
            if time_range.end is not None:
                boundary_times.add(max(shift_range.begin, min(shift_range.end, time_range.end)))
    cuts = sorted(boundary_times)
    segments: list[TimeSegment] = []
    for index, (begin, end) in enumerate(zip(cuts, cuts[1:])):
        if end <= begin:
            continue
        segments.append(
            TimeSegment(
                id=f"{shift.id}-SEG-{index:02d}",
                index=index,
                begin=begin,
                end=end,
            )
        )
    if not segments:
        raise HandoverError(f"Shift {shift_id!r} produced no valid time segments")

    overview = sheet.overview_source(shift_id)

    tiles: list[PlannedTile] = []
    landmarks: list[PlannedLandmark] = []

    for segment in segments:
        midpoint = segment.begin + (segment.end - segment.begin) / 2.0

        # --- sources active in this segment (half-open membership) --------
        active: list[SourceLayer] = []
        for source in candidates:
            ranges = source.time_ranges or (shift_range,)
            if any(time_range.contains(midpoint) for time_range in ranges):
                active.append(source)
        active_ids = {source.id for source in active}

        # A revision with supersede= suspends the prior authorization while
        # the revision window is in force (rollback = window ends).
        suspended: set[str] = set()
        for source in active:
            for target_id in source.supersedes:
                if target_id in active_ids:
                    suspended.add(target_id)
        effective = [source for source in active if source.id not in suspended]
        segment.label = _segment_label(segment.index, active, suspended)

        # --- priority rectangle carving into disjoint owner tiles ----------
        # Highest priority claims first; each claim is the intersection with
        # the still-unclaimed remainder, and the remainder is split with
        # half-open rectangle differences.
        partition: list[tuple[Optional[SourceLayer], Rect]] = []
        remaining: list[Rect] = [sheet.district]
        for source in sorted(effective, key=lambda item: item.priority, reverse=True):
            next_remaining: list[Rect] = []
            for rect in remaining:
                overlap = rect.intersection(source.box)
                if overlap is not None:
                    partition.append((source, overlap))
                    next_remaining.extend(rect.difference_parts(source.box))
                else:
                    next_remaining.append(rect)
            remaining = next_remaining
        for rect in remaining:
            partition.append((None, rect))

        segment_owner_tiles: list[tuple[PlannedTile, Optional[SourceLayer], Rect]] = []
        tile_index = 0
        for owner_source, box in partition:
            tile_id = f"PL-{shift.id}-S{segment.index:02d}-T{tile_index:02d}"
            tile_index += 1
            if owner_source is None:
                tile = PlannedTile(
                    id=tile_id,
                    shift_id=shift.id,
                    segment_id=segment.id,
                    segment_begin=segment.begin.isoformat(),
                    segment_end=segment.end.isoformat(),
                    source_id="UNAUTHORIZED-GAP",
                    source_name="无授权源覆盖的缺口",
                    image_href="",
                    priority=-1,
                    box=box,
                    lod_min=0,
                    lod_max=-1,
                    kind="owner",
                    role="gap",
                    derivation="交接单中没有任何授权矩形覆盖该范围；保留为空并在回读中标记",
                )
            else:
                derivation = (
                    f"授权源 {owner_source.id}（优先级 {owner_source.priority}）的矩形 "
                    f"{owner_source.box.compact()} 经更高优先级/修订框按半开规则差集切割后，"
                    f"在本时段的实际可见范围 {box.compact()}"
                )
                tile = PlannedTile(
                    id=tile_id,
                    shift_id=shift.id,
                    segment_id=segment.id,
                    segment_begin=segment.begin.isoformat(),
                    segment_end=segment.end.isoformat(),
                    source_id=owner_source.id,
                    source_name=owner_source.name,
                    image_href=owner_source.image,
                    priority=owner_source.priority,
                    box=box,
                    lod_min=owner_source.min_lod_pixels,
                    lod_max=owner_source.max_lod_pixels,
                    kind="owner",
                    role=owner_source.role,
                    derivation=derivation,
                )
            tiles.append(tile)
            segment_owner_tiles.append((tile, owner_source, box))

            # Complementary overview fallback band for pixel-threshold layers.
            if (
                owner_source is not None
                and owner_source.min_lod_pixels > 0
                and overview is not None
            ):
                band_max = owner_source.min_lod_pixels - 1
                fallback = PlannedTile(
                    id=f"{tile.id}-FB",
                    shift_id=shift.id,
                    segment_id=segment.id,
                    segment_begin=segment.begin.isoformat(),
                    segment_end=segment.end.isoformat(),
                    source_id=overview.id,
                    source_name=overview.name,
                    image_href=overview.image,
                    priority=overview.priority,
                    box=box,
                    lod_min=0,
                    lod_max=band_max,
                    kind="lod_fallback",
                    role="overview_fallback",
                    derivation=(
                        f"上层示意源 {overview.id} 为高图层 {owner_source.id} 的同一范围 "
                        f"{box.compact()} 提供阈值下填补带：Lod [0,{band_max}] 与高层 "
                        f"minLodPixels={owner_source.min_lod_pixels} 以整数像素 guard 拼成"
                        "不重叠切换；像素未达阈值时只见上层，达到后切到高层实幅"
                    ),
                )
                tiles.append(fallback)
                segment_owner_tiles.append((fallback, overview, box))

        # --- landmarks: one assignment per business id per segment --------
        for landmark_index, landmark in enumerate(sheet.landmarks):
            match = None
            for tile, owner_source, box in segment_owner_tiles:
                # Only owner tiles own locations; fallback twins share boxes
                # and are presentation bands, not spatial owners.
                if tile.kind != "owner":
                    continue
                if box.contains(landmark.lon, landmark.lat):
                    match = (tile, owner_source)
                    break
            landmark_id = f"PLM-{shift.id}-S{segment.index:02d}-L{landmark_index:02d}"
            if match is None:
                owner_tile = None
                owner_source = None
                source_id = "UNASSIGNED"
                source_name = "未安排"
                owner_tile_id = ""
                arrangement = (
                    f"业务地标 {landmark.id} 不在本班任何成品矩形内；未输出 Placemark"
                )
            else:
                owner_tile, owner_source = match
                source_id = owner_source.id if owner_source is not None else "UNAUTHORIZED-GAP"
                source_name = owner_source.name if owner_source is not None else "无授权源覆盖的缺口"
                owner_tile_id = owner_tile.id
                appeared = ",".join(landmark.source_ids) or "（未登记源图）"
                arrangement = (
                    f"业务地标 {landmark.id} 原见于授权源图 [{appeared}]；"
                    f"按 {segment.id} 时段的实际可见范围唯一安排到 {source_id} 的成品图层 "
                    f"{owner_tile_id}（坐标 {landmark.lon:.5f},{landmark.lat:.5f}，"
                    "半开边界归属按交接单）；同一时刻同一业务地标只输出一个 Placemark"
                )
            landmarks.append(
                PlannedLandmark(
                    id=landmark_id,
                    business_id=landmark.id,
                    name=landmark.name,
                    lon=landmark.lon,
                    lat=landmark.lat,
                    shift_id=shift.id,
                    segment_id=segment.id,
                    begin=segment.begin.isoformat(),
                    end=segment.end.isoformat(),
                    source_id=source_id,
                    source_name=source_name,
                    owner_tile_id=owner_tile_id,
                    arrangement=arrangement,
                )
            )

    return InspectionPlan(
        sheet_name=sheet.name,
        shift=shift,
        segments=segments,
        tiles=tiles,
        landmarks=landmarks,
    )


def plan_all_shifts(sheet: HandoverSheet) -> dict[str, InspectionPlan]:
    """Plan every shift independently (no state carried between shifts)."""
    return {shift.id: plan_shift(sheet, shift.id) for shift in sheet.shifts}


# ---------------------------------------------------------------------------
# KML writing with the existing simplekml Region / Lod / TimeSpan elements
# ---------------------------------------------------------------------------

_KIND_LABEL = {
    "owner-overview": "示意底图实幅",
    "owner-detail": "现场高层实幅",
    "owner-revision": "修订高层实幅",
    "owner-gap": "授权缺口",
    "lod_fallback": "上层阈值填补带",
}


def _tile_display_name(tile: PlannedTile) -> str:
    if tile.kind == "lod_fallback":
        kind_label = f"上层填补带 Lod[0,{tile.lod_max}]"
    elif tile.kind == "owner":
        kind_label = _KIND_LABEL.get(f"owner-{tile.role}", "成品图层")
    else:
        kind_label = tile.kind
    return f"[{tile.segment_id}] {tile.source_name}｜{kind_label} {tile.box.compact()}"


def _tile_description(tile: PlannedTile) -> str:
    return (
        f"成品图层 {tile.id}；实际来自授权源图 {tile.source_id}《{tile.source_name}》"
        f"（image: {tile.image_href or '—'}，优先级 {tile.priority}）。"
        f"成品有效范围（半开）{tile.box.compact()}；"
        f"Region/Lod 像素可见范围 min={tile.lod_min}, max={tile.lod_max}"
        f"（max<0 为不限）；时段 {tile.segment_begin} / {tile.segment_end}（半开 [begin,end)）。"
        f"组织说明：{tile.derivation}"
    )


def _add_provenance(data_holder, pairs: list[tuple[str, str]]) -> None:
    extended = data_holder.extendeddata
    for name, value in pairs:
        extended.newdata(name, str(value))


def build_kml(plan: InspectionPlan, sheet: Optional[HandoverSheet] = None) -> Kml:
    """Compile a plan into a fresh :class:`simplekml.Kml` document.

    A new ``Kml`` is created on every call; no camera/LookAt or prior view
    state is copied, so exporting a new shift never migrates the previous
    shift's view.
    """
    kml = Kml()
    document = kml.document
    document.name = f"{plan.sheet_name}｜{plan.shift.name} · 可切换巡检图层"
    document.description = (
        "本 KML 由 simplekml.inspection.export_shift 按交接单生成："
        "图层按班次半开时段、授权矩形半开范围、Region/Lod 像素阈值与源优先级"
        "切割为互不重叠的可切换成品；每个 GroundOverlay 的 ExtendedData 记录其"
        "实际来源授权源图；业务地标同源去重，同一时刻同一设备仅一处。"
    )
    document.open = 1
    rig = sheet.rig if sheet is not None else ProjectionRig()
    _add_provenance(
        document,
        [
            (DOC_ENTRY, "simplekml.inspection.export_shift"),
            (DATA_SHIFT_ID, plan.shift.id),
            (DOC_RULES, "area=[west,east)x[south,north]; time=[begin,end)"),
            (DOC_RIG_NAME, rig.name),
            (DOC_RIG_LAT, rig.meters_per_degree_lat),
            (DOC_RIG_LON, rig.meters_per_degree_lon),
            ("tileCount", len(plan.tiles)),
            ("landmarkCount", len(plan.landmarks)),
        ],
    )

    layers_folder = kml.newfolder(name="一、可切换地图图层（Region + Lod + TimeSpan）")
    layers_folder.open = 1
    for tile in plan.tiles:
        overlay = layers_folder.newgroundoverlay(name=_tile_display_name(tile))
        overlay.description = _tile_description(tile)
        if tile.image_href:
            overlay.icon.href = tile.image_href
        overlay.latlonbox.west = tile.box.west
        overlay.latlonbox.east = tile.box.east
        overlay.latlonbox.south = tile.box.south
        overlay.latlonbox.north = tile.box.north
        overlay.region = Region(
            latlonaltbox=LatLonAltBox(
                west=tile.box.west,
                east=tile.box.east,
                south=tile.box.south,
                north=tile.box.north,
            ),
            lod=Lod(minlodpixels=tile.lod_min, maxlodpixels=tile.lod_max),
        )
        overlay.timespan = TimeSpan(begin=tile.segment_begin, end=tile.segment_end)
        _add_provenance(
            overlay,
            [
                (DATA_LAYER_ID, tile.id),
                (DATA_SHIFT_ID, tile.shift_id),
                (DATA_SEGMENT_ID, tile.segment_id),
                (DATA_SOURCE_ID, tile.source_id),
                (DATA_SOURCE_NAME, tile.source_name),
                (DATA_SOURCE_IMAGE, tile.image_href),
                (DATA_SOURCE_PRIORITY, tile.priority),
                (DATA_PRODUCT_KIND, tile.kind),
                (DATA_ROLE, tile.role),
                (DATA_BOX_WEST, tile.box.west),
                (DATA_BOX_EAST, tile.box.east),
                (DATA_BOX_SOUTH, tile.box.south),
                (DATA_BOX_NORTH, tile.box.north),
                (DATA_LOD_MIN, tile.lod_min),
                (DATA_LOD_MAX, tile.lod_max),
                (DATA_DERIVATION, tile.derivation),
            ],
        )

    landmarks_folder = kml.newfolder(name="二、业务地标（同源去重 · 按实际可见范围安排）")
    landmarks_folder.open = 1
    epsilon = 1e-5
    for mark in plan.landmarks:
        point = landmarks_folder.newpoint(name=f"{mark.name} [{mark.business_id}]")
        point.coords = [(mark.lon, mark.lat)]
        point.timespan = TimeSpan(begin=mark.begin, end=mark.end)
        point.region = Region(
            latlonaltbox=LatLonAltBox(
                west=mark.lon - epsilon,
                east=mark.lon + epsilon,
                south=mark.lat - epsilon,
                north=mark.lat + epsilon,
            ),
            lod=Lod(minlodpixels=0, maxlodpixels=-1),
        )
        _add_provenance(
            point,
            [
                (DATA_LAYER_ID, mark.id),
                (DATA_BUSINESS_ID, mark.business_id),
                (DATA_SHIFT_ID, mark.shift_id),
                (DATA_SEGMENT_ID, mark.segment_id),
                (DATA_SOURCE_ID, mark.source_id),
                (DATA_SOURCE_NAME, mark.source_name),
                (DATA_OWNER_LAYER, mark.owner_tile_id),
                (DATA_DEDUP, mark.arrangement),
            ],
        )

    return kml


@dataclass
class ExportResult:
    kml_path: Path
    plan: InspectionPlan
    manifest_path: Optional[Path]


def export_shift(
    sheet: HandoverSheet,
    shift_id: str,
    out_path: str | Path,
    *,
    write_manifest: bool = True,
) -> ExportResult:
    """Export one shift's organized, switchable KML (the main entry point).

    The ordinary single-layer path ``simplekml.Kml(...).save(...)`` is
    untouched; this entry is only needed for multi-source overlapping shifts.
    """
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    plan = plan_shift(sheet, shift_id)
    kml = build_kml(plan, sheet)
    kml.save(str(out))
    manifest_path = None
    if write_manifest:
        manifest_path = out.with_name(out.stem + ".manifest.json")
        manifest_path.write_text(
            json.dumps(plan.manifest_dict(sheet), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return ExportResult(kml_path=out, plan=plan, manifest_path=manifest_path)


#: Descriptive alias for the main inspection KML export entry point.
export_inspection_map = export_shift


def export_all_shifts(
    sheet: HandoverSheet,
    out_dir: str | Path,
    *,
    prefix: str = "inspection",
    write_manifest: bool = True,
) -> list[ExportResult]:
    """Export one independent KML per shift into ``out_dir``."""
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    results = []
    for shift in sheet.shifts:
        results.append(
            export_shift(
                sheet,
                shift.id,
                directory / f"{prefix}_{shift.id}.kml",
                write_manifest=write_manifest,
            )
        )
    return results


# ---------------------------------------------------------------------------
# Readback: parse the written KML and evaluate viewports / instants
# ---------------------------------------------------------------------------

def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _direct_child(element: ET.Element, name: str) -> Optional[ET.Element]:
    for child in element:
        if _local_name(child.tag) == name:
            return child
    return None


def _direct_children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local_name(child.tag) == name]


def _child_text(element: Optional[ET.Element], name: str, default: Optional[str] = None) -> Optional[str]:
    if element is None:
        return default
    child = _direct_child(element, name)
    if child is None or child.text is None:
        return default
    text = child.text.strip()
    return text if text else default


def _parse_extended_data(feature: ET.Element) -> dict[str, str]:
    extended = _direct_child(feature, "ExtendedData")
    data: dict[str, str] = {}
    if extended is None:
        return data
    for item in extended:
        if _local_name(item.tag) != "Data":
            continue
        name = item.attrib.get("name")
        if name is None:
            continue
        value_element = _direct_child(item, "value")
        if value_element is not None and value_element.text is not None:
            value = value_element.text.strip()
        elif item.text is not None:
            value = item.text.strip()
        else:
            value = ""
        data[name] = value
    return data


def _parse_time_span(feature: ET.Element) -> tuple[Optional[datetime], Optional[datetime]]:
    span = _direct_child(feature, "TimeSpan")
    if span is None:
        return None, None
    begin_text = _child_text(span, "begin")
    end_text = _child_text(span, "end")
    return parse_iso(begin_text), parse_iso(end_text)


def _parse_region(feature: ET.Element) -> Optional[tuple[Rect, int, int]]:
    region = _direct_child(feature, "Region")
    if region is None:
        return None
    box_element = _direct_child(region, "LatLonAltBox")
    if box_element is None:
        box_element = _direct_child(region, "LatLonBox")
    if box_element is None:
        return None
    box = Rect(
        west=float(_child_text(box_element, "west", "0")),
        east=float(_child_text(box_element, "east", "0")),
        south=float(_child_text(box_element, "south", "0")),
        north=float(_child_text(box_element, "north", "0")),
    )
    lod_element = _direct_child(region, "Lod")
    min_pixels = int(float(_child_text(lod_element, "minLodPixels", "0") or 0))
    max_text = _child_text(lod_element, "maxLodPixels", "-1")
    max_pixels = int(float(max_text if max_text is not None else "-1"))
    return box, min_pixels, max_pixels


@dataclass
class ReadbackLayer:
    name: str
    layer_id: str
    href: str
    box: Rect
    lod_min: int
    lod_max: int
    begin: Optional[datetime]
    end: Optional[datetime]
    ext: dict[str, str]


@dataclass
class ReadbackLandmark:
    name: str
    business_id: str
    lon: float
    lat: float
    box: Rect
    lod_min: int
    lod_max: int
    begin: Optional[datetime]
    end: Optional[datetime]
    ext: dict[str, str]


@dataclass
class KmlReadback:
    path: Optional[Path]
    doc_name: str
    doc_ext: dict[str, str]
    layers: list[ReadbackLayer]
    landmarks: list[ReadbackLandmark]

    def rig(self) -> ProjectionRig:
        try:
            lat = float(self.doc_ext.get(DOC_RIG_LAT, ProjectionRig.meters_per_degree_lat))
            lon = float(self.doc_ext.get(DOC_RIG_LON, ProjectionRig.meters_per_degree_lon))
            return ProjectionRig(
                name=self.doc_ext.get(DOC_RIG_NAME, ProjectionRig.name),
                meters_per_degree_lat=lat,
                meters_per_degree_lon=lon,
            )
        except ValueError:
            return ProjectionRig()


def read_kml(source: str | Path) -> KmlReadback:
    """Parse a written KML file into the readback model."""
    path = Path(source)
    tree = ET.parse(path)
    return _readback_from_root(tree.getroot(), path)


def read_kml_text(text: str) -> KmlReadback:
    """Parse KML text into the readback model."""
    return _readback_from_root(ET.fromstring(text), None)


def _readback_from_root(root: ET.Element, path: Optional[Path]) -> KmlReadback:
    document = None
    for element in root.iter():
        if _local_name(element.tag) == "Document":
            document = element
            break
    if document is None:
        raise HandoverError("KML contains no Document element")
    doc_name = _child_text(document, "name", "") or ""
    doc_ext = _parse_extended_data(document)

    layers: list[ReadbackLayer] = []
    for overlay in root.iter():
        if _local_name(overlay.tag) != "GroundOverlay":
            continue
        region = _parse_region(overlay)
        icon = _direct_child(overlay, "Icon")
        href = ""
        if icon is not None:
            href = _child_text(icon, "href", "") or ""
        box_element = _direct_child(overlay, "LatLonBox")
        if region is not None:
            box, lod_min, lod_max = region
        elif box_element is not None:
            box = Rect(
                west=float(_child_text(box_element, "west", "0")),
                east=float(_child_text(box_element, "east", "0")),
                south=float(_child_text(box_element, "south", "0")),
                north=float(_child_text(box_element, "north", "0")),
            )
            lod_min, lod_max = 0, -1
        else:
            continue
        begin, end = _parse_time_span(overlay)
        ext = _parse_extended_data(overlay)
        layers.append(
            ReadbackLayer(
                name=_child_text(overlay, "name", "") or "",
                layer_id=ext.get(DATA_LAYER_ID, ""),
                href=href,
                box=box,
                lod_min=lod_min,
                lod_max=lod_max,
                begin=begin,
                end=end,
                ext=ext,
            )
        )

    landmarks: list[ReadbackLandmark] = []
    for placemark in root.iter():
        if _local_name(placemark.tag) != "Placemark":
            continue
        point = _direct_child(placemark, "Point")
        if point is None:
            continue
        coordinates = _child_text(point, "coordinates")
        if not coordinates:
            continue
        first = coordinates.split()[0]
        parts = first.split(",")
        lon, lat = float(parts[0]), float(parts[1])
        region = _parse_region(placemark)
        if region is not None:
            box, lod_min, lod_max = region
        else:
            box = Rect(lon - 1e-5, lon + 1e-5, lat - 1e-5, lat + 1e-5)
            lod_min, lod_max = 0, -1
        begin, end = _parse_time_span(placemark)
        ext = _parse_extended_data(placemark)
        landmarks.append(
            ReadbackLandmark(
                name=_child_text(placemark, "name", "") or "",
                business_id=ext.get(DATA_BUSINESS_ID, f"UNNAMED-{len(landmarks)}"),
                lon=lon,
                lat=lat,
                box=box,
                lod_min=lod_min,
                lod_max=lod_max,
                begin=begin,
                end=end,
                ext=ext,
            )
        )

    return KmlReadback(
        path=path,
        doc_name=doc_name,
        doc_ext=doc_ext,
        layers=layers,
        landmarks=landmarks,
    )


# ---------------------------------------------------------------------------
# Local evaluation of viewports and instants
# ---------------------------------------------------------------------------

@dataclass
class FeatureVisibility:
    time_ok: bool
    lod_width_px: float
    lod_height_px: float
    lod_metric_px: int
    lod_ok: bool
    on_screen: bool
    active: bool


@dataclass
class WinnerResult:
    lon: float
    lat: float
    winner: Optional[ReadbackLayer]
    covering: list[ReadbackLayer]
    reason: str


@dataclass
class ReadbackState:
    readback: KmlReadback
    viewport: Viewport
    instant: datetime
    rig: ProjectionRig
    layer_visibility: dict[str, FeatureVisibility]
    visible_layers: list[ReadbackLayer]
    time_active_landmarks: list[ReadbackLandmark]
    visible_landmarks: list[ReadbackLandmark]

    def visibility_of(self, layer: ReadbackLayer) -> FeatureVisibility:
        key = layer.layer_id or f"idx-{id(layer)}"
        return self.layer_visibility[key]

    def winner_at(self, lon: float, lat: float) -> WinnerResult:
        covering = [
            layer
            for layer in self.visible_layers
            if layer.box.contains(lon, lat)
        ]
        if not covering:
            return WinnerResult(lon, lat, None, [], "当前视口/时段没有 Lod 可见且覆盖该点的成品图层")
        # By construction the LOD bands are disjoint, so there is one winner.
        # Tie-break defensively by priority then owner kind.
        def rank(layer: ReadbackLayer) -> tuple[int, int]:
            priority = int(layer.ext.get(DATA_SOURCE_PRIORITY, "0") or 0)
            kind_rank = 1 if layer.ext.get(DATA_PRODUCT_KIND) == "owner" else 0
            return priority, kind_rank

        winner = sorted(covering, key=rank, reverse=True)[0]
        if len(covering) == 1:
            reason = "唯一 Lod/时段可见覆盖图层"
        else:
            reason = "多个可见覆盖图层，按源优先级与 owner 角色裁决"
        return WinnerResult(lon, lat, winner, covering, reason)

    def duplicate_business_ids(self) -> dict[str, list[ReadbackLandmark]]:
        groups: dict[str, list[ReadbackLandmark]] = {}
        for mark in self.time_active_landmarks:
            groups.setdefault(mark.business_id, []).append(mark)
        return {bid: marks for bid, marks in groups.items() if len(marks) > 1}


def _feature_visibility(
    box: Rect,
    lod_min: int,
    lod_max: int,
    begin: Optional[datetime],
    end: Optional[datetime],
    viewport: Viewport,
    instant: datetime,
    rig: ProjectionRig,
) -> FeatureVisibility:
    time_ok = True if begin is None else TimeRange(begin, end).contains(instant)
    width_px, height_px, metric = projected_pixels(box, viewport, rig)
    lod_ok = lod_contains(metric, lod_min, lod_max)
    view_rect = viewport_ground_rect(viewport, rig)
    on_screen = box.overlaps_closed(view_rect)
    return FeatureVisibility(
        time_ok=time_ok,
        lod_width_px=width_px,
        lod_height_px=height_px,
        lod_metric_px=metric,
        lod_ok=lod_ok,
        on_screen=on_screen,
        active=time_ok and lod_ok and on_screen,
    )


def time_active_landmarks(readback: KmlReadback, instant: datetime) -> list[ReadbackLandmark]:
    """Landmark Placemarks whose half-open TimeSpan contains ``instant``."""
    return [
        mark
        for mark in readback.landmarks
        if mark.begin is None or TimeRange(mark.begin, mark.end).contains(instant)
    ]


def evaluate(
    readback: KmlReadback,
    viewport: Viewport,
    instant: datetime,
    rig: Optional[ProjectionRig] = None,
) -> ReadbackState:
    """Evaluate the written KML for one fixed viewport and time instant."""
    effective_rig = rig or readback.rig()
    visibility: dict[str, FeatureVisibility] = {}
    visible_layers: list[ReadbackLayer] = []
    for index, layer in enumerate(readback.layers):
        vis = _feature_visibility(
            layer.box,
            layer.lod_min,
            layer.lod_max,
            layer.begin,
            layer.end,
            viewport,
            instant,
            effective_rig,
        )
        key = layer.layer_id or f"idx-{index}"
        visibility[key] = vis
        if vis.active:
            visible_layers.append(layer)

    active_marks = time_active_landmarks(readback, instant)
    visible_marks: list[ReadbackLandmark] = []
    for mark in active_marks:
        vis = _feature_visibility(
            mark.box,
            mark.lod_min,
            mark.lod_max,
            mark.begin,
            mark.end,
            viewport,
            instant,
            effective_rig,
        )
        if vis.active:
            visible_marks.append(mark)

    return ReadbackState(
        readback=readback,
        viewport=viewport,
        instant=instant,
        rig=effective_rig,
        layer_visibility=visibility,
        visible_layers=visible_layers,
        time_active_landmarks=active_marks,
        visible_landmarks=visible_marks,
    )


def layer_by_id(readback: KmlReadback, layer_id: str) -> Optional[ReadbackLayer]:
    for layer in readback.layers:
        if layer.layer_id == layer_id:
            return layer
    return None
