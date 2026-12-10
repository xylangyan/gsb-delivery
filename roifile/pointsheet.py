# roifile/pointsheet.py

"""Publish point annotations to integer and subpixel ROI viewers.

A point annotation volume is a ZIP archive of original-format ImageJ ROI
files. Two generations of viewers open the same volume:

- an older viewer that reads only integer pixel coordinates, and
- a newer viewer that reads the original subpixel coordinates.

An approval slip (:class:`PublishOrder`) fixes the output filename, the
integer coordinate range accepted by the older viewer, which adjacent
points may be split into separate members, the member names that may be
used, and the maximum number of members a single attempt may produce.

:func:`publish_pointsheet` writes the smallest number of members that both
viewers can open, preserving every other entry of an existing volume byte
for byte. If no legal volume can be written, the target is left untouched
and :class:`PublishError` reports the affected points, their coordinate
signatures, and the setting or file conflicts that blocked publication.

"""

from __future__ import annotations

import contextlib
import os
import tempfile
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy

from .roifile import (
    ROI_OPTIONS,
    ROI_SUBTYPE,
    ROI_TYPE,
    ImagejRoi,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = [
    "PointView",
    "PublishError",
    "PublishOrder",
    "PublishReport",
    "publish_pointsheet",
    "verify_pointsheet",
]


def _stem(name: str) -> str:
    """Return member name without its ROI suffix."""
    return name[:-4] if name[-4:].lower() == ".roi" else name


def _finite(value: float) -> bool:
    return bool(numpy.isfinite(value))


_FLOAT32_SAFE = numpy.float32(numpy.finfo(numpy.float32).max)


def _representable(value: float) -> bool:
    """Return True if the subpixel value survives float32 encoding."""
    return _finite(value) and abs(value) <= _FLOAT32_SAFE


@dataclass(frozen=True)
class PublishOrder:
    """Approval slip for publishing a point annotation volume.

    Parameters:
        filename:
            Approved output volume filename; must end in ``.zip``.
        min_int_coord and max_int_coord:
            Integer pixel coordinate range the older viewer accepts.
        min_position and max_position:
            Legal stack position range (1-based).
        member_names:
            Authorized member name pool, in order of preference. Names may
            include or omit the ``.roi`` suffix.
        allowed_splits:
            Adjacent point key pairs that may be placed in separate members.
            Keys are as reported by :class:`PointView`.
        max_members:
            Maximum number of members one attempt may produce.
        reserved_names:
            Additional member names that may not be used, for example names
            already taken elsewhere in the volume.

    """

    filename: str
    min_int_coord: int = -5000
    max_int_coord: int = 60535
    min_position: int = 1
    max_position: int = 2**31 - 1
    member_names: tuple[str, ...] = ()
    allowed_splits: tuple[tuple[str, str], ...] = ()
    max_members: int = 1
    reserved_names: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not str(self.filename).lower().endswith(".zip"):
            msg = f"approved volume must be a ZIP file: {self.filename!r}"
            raise ValueError(msg)
        if self.min_int_coord > self.max_int_coord:
            msg = f"{self.min_int_coord=} > {self.max_int_coord=}"
            raise ValueError(msg)
        if self.min_position > self.max_position:
            msg = f"{self.min_position=} > {self.max_position=}"
            raise ValueError(msg)
        if self.max_members < 1:
            msg = f"{self.max_members=} must be at least 1"
            raise ValueError(msg)

    def split_allowed(self, key1: str, key2: str) -> bool:
        """Return True if the two adjacent points may be split."""
        pair = frozenset((key1, key2))
        return any(frozenset(item) == pair for item in self.allowed_splits)

    @property
    def reserved_stems(self) -> frozenset[str]:
        """Return reserved member names without ROI suffixes."""
        return frozenset(_stem(name) for name in self.reserved_names)


@dataclass(frozen=True)
class PointView:
    """Verifiable coordinates of one published point."""

    key: str
    x: float
    y: float
    integer: tuple[int, int]
    position: int
    group: int
    member: str | None = None

    @property
    def signature(self) -> str:
        """Return a distinguishable coordinate signature."""
        return (
            f"{self.key} x={self.x:g} y={self.y:g} "
            f"pixel=({self.integer[0]},{self.integer[1]}) "
            f"position={self.position} group={self.group}"
        )

    def as_dict(self) -> dict[str, Any]:
        """Return point as dictionary."""
        return {
            "key": self.key,
            "x": self.x,
            "y": self.y,
            "integer": self.integer,
            "position": self.position,
            "group": self.group,
            "member": self.member,
        }


class PublishError(ValueError):
    """Raised when no legal annotation volume can be published.

    The target volume is not modified. The exception carries the points
    that are truly affected, their coordinate signatures, and the setting
    or file conflicts that prevented publication.

    """

    def __init__(
        self,
        reason: str,
        *,
        points: Iterable[PointView] = (),
        conflicts: Iterable[str] = (),
        filename: str | None = None,
    ) -> None:
        self.reason = reason
        self.points = list(points)
        self.conflicts = list(conflicts)
        self.filename = filename
        detail = [reason]
        if self.points:
            detail.append(
                "affected points: "
                + "; ".join(point.signature for point in self.points)
            )
        if self.conflicts:
            detail.append("conflicts: " + "; ".join(self.conflicts))
        super().__init__("\n".join(detail))


@dataclass
class PublishReport:
    """Result of a successful publication."""

    filename: str
    members: list[str] = field(default_factory=list)
    points: list[PointView] = field(default_factory=list)
    preserved: list[str] = field(default_factory=list)
    created: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Return report as dictionary."""
        return {
            "filename": self.filename,
            "members": list(self.members),
            "points": [point.as_dict() for point in self.points],
            "preserved": list(self.preserved),
            "created": self.created,
        }


@dataclass
class _Point:
    key: str
    x: float
    y: float
    integer: tuple[int, int]
    source: ImagejRoi
    counter: int | None
    counter_position: int | None
    name: str
    original_position: int
    group: int
    settings: tuple[Any, ...]


def _flatten(
    roi: ImagejRoi,
) -> tuple[list[tuple[float, float]], list[tuple[int, int]]]:
    """Return absolute subpixel and integer coordinates of a point ROI."""
    if roi.subpixel_coordinates is not None:
        subpixel = numpy.asarray(roi.subpixel_coordinates, dtype=numpy.float64).reshape(
            (-1, 2)
        )
        integers = numpy.floor(subpixel + 0.5).astype(numpy.int64)
    elif roi.integer_coordinates is not None:
        relatives = numpy.asarray(roi.integer_coordinates, dtype=numpy.int64).reshape(
            (-1, 2)
        )
        integers = relatives + [int(roi.left), int(roi.top)]
        subpixel = numpy.array(integers, dtype=numpy.float64)
    else:
        return [], []
    coordinates = [(float(x), float(y)) for x, y in subpixel]
    pixels = [(int(x), int(y)) for x, y in integers]
    return coordinates, pixels


def _settings(roi: ImagejRoi, group: int) -> tuple[Any, ...]:
    """Return shared settings that allow points to share one member."""
    return (
        int(roi.options),
        int(roi.version),
        int(roi.subtype),
        int(roi.roitype),
        int(roi.stroke_width),
        int(roi.arrow_style_or_aspect_ratio),
        int(roi.arrow_head_size),
        bytes(roi.stroke_color),
        bytes(roi.fill_color),
        bytes(roi.overlay_label_color),
        int(roi.overlay_font_size),
        int(roi.c_position),
        int(roi.z_position),
        int(roi.t_position),
        int(group),
        roi.props,
    )


def _collect(
    rois: Iterable[ImagejRoi],
    order: PublishOrder,
    position: int,
    group: int | None,
    references: Mapping[str, tuple[int, int]] | None,
) -> tuple[list[_Point], list[PointView], list[str]]:
    """Return valid points, invalid points, and structural conflicts."""
    points: list[_Point] = []
    invalid: list[PointView] = []
    conflicts: list[str] = []
    for roi in rois:
        if not isinstance(roi, ImagejRoi):
            msg = f"not an ImagejRoi instance: {roi!r}"
            raise TypeError(msg)
        if roi.roitype != ROI_TYPE.POINT:
            conflicts.append(f"ROI {roi.name!r} is not a POINT ROI ({roi.roitype!r})")
            continue
        coordinates, pixels = _flatten(roi)
        if not coordinates:
            conflicts.append(f"ROI {roi.name!r} has no point coordinates")
            continue
        n = len(coordinates)
        counters = roi.counters
        counter_positions = roi.counter_positions
        if counters is not None and len(counters) != n:
            counters = None
        if counter_positions is not None and len(counter_positions) != n:
            counter_positions = None
        if counter_positions is not None and counters is None:
            counters = numpy.zeros(n, dtype=numpy.uint8)
        effective_group = int(roi.group if group is None else group)
        settings = _settings(roi, effective_group)
        for index, ((x, y), (ix, iy)) in enumerate(
            zip(coordinates, pixels, strict=True)
        ):
            key = (
                f"{roi.name}:{index}"
                if roi.name and n > 1
                else (roi.name or f"point:{index}")
            )
            reference = None if references is None else references.get(key)
            if reference is not None:
                ix, iy = int(reference[0]), int(reference[1])
            point = _Point(
                key=key,
                x=x,
                y=y,
                integer=(ix, iy),
                source=roi,
                counter=(int(counters[index]) if counters is not None else None),
                counter_position=(
                    int(counter_positions[index])
                    if counter_positions is not None
                    else None
                ),
                name=roi.name,
                original_position=int(roi.position),
                group=effective_group,
                settings=settings,
            )
            view = PointView(
                key=key,
                x=x,
                y=y,
                integer=(ix, iy),
                position=position,
                group=effective_group,
            )
            if not (_representable(x) and _representable(y)):
                invalid.append(view)
            elif not (
                order.min_int_coord <= ix <= order.max_int_coord
                and order.min_int_coord <= iy <= order.max_int_coord
            ):
                invalid.append(view)
            else:
                points.append(point)
    return points, invalid, conflicts


def _compatible(previous: _Point, current: _Point) -> bool:
    """Return True if two adjacent points may share a member."""
    return previous.settings == current.settings and not (
        previous.name and current.name and previous.name != current.name
    )


def _build_roi(
    members: list[_Point],
    name: str,
    position: int,
    group: int,
) -> ImagejRoi:
    """Return a combined POINT ROI from compatible points."""
    source = members[0].source
    xs = [point.integer[0] for point in members]
    ys = [point.integer[1] for point in members]
    left = min(xs)
    top = min(ys)

    roi = ImagejRoi()
    roi.byteorder = source.byteorder
    roi.version = max(int(source.version), 229)
    roi.roitype = ROI_TYPE.POINT
    roi.subtype = ROI_SUBTYPE.UNDEFINED
    roi.options = source.options | ROI_OPTIONS.SUB_PIXEL_RESOLUTION
    roi.name = name
    roi.props = source.props
    roi.left = left
    roi.top = top
    roi.right = max(xs) + 1
    roi.bottom = max(ys) + 1
    roi.n_coordinates = len(members)
    roi.stroke_width = int(source.stroke_width)
    roi.stroke_color = source.stroke_color
    roi.fill_color = source.fill_color
    roi.overlay_label_color = source.overlay_label_color
    roi.overlay_font_size = int(source.overlay_font_size)
    roi.arrow_style_or_aspect_ratio = int(source.arrow_style_or_aspect_ratio)
    roi.arrow_head_size = int(source.arrow_head_size)
    roi.position = position
    roi.group = group
    roi.c_position = int(source.c_position)
    roi.z_position = int(source.z_position)
    roi.t_position = int(source.t_position)

    roi.subpixel_coordinates = numpy.array(
        [[point.x, point.y] for point in members], dtype=numpy.float32
    )
    roi.integer_coordinates = numpy.array(
        [[point.integer[0] - left, point.integer[1] - top] for point in members],
        dtype=numpy.int32,
    )
    if all(point.counter is not None for point in members):
        roi.counters = numpy.array(
            [point.counter for point in members], dtype=numpy.uint8
        )
        if all(point.counter_position is not None for point in members):
            roi.counter_positions = numpy.array(
                [point.counter_position for point in members],
                dtype=numpy.uint32,
            )
    originals = sorted(
        {
            point.original_position
            for point in members
            if point.original_position and point.original_position != position
        }
    )
    if originals:
        line = "original_position: " + ",".join(map(str, originals)) + "\n"
        if "original_position:" not in roi.props:
            roi.props = roi.props + line if roi.props else line
    return roi


def _existing_entries(
    filename: str,
) -> tuple[list[tuple[str, bytes]], list[str]]:
    """Return existing ZIP entries and existing ROI member names."""
    if not os.path.exists(filename):
        return [], []
    entries: list[tuple[str, bytes]] = []
    names: list[str] = []
    with zipfile.ZipFile(filename) as zf:
        for info in zf.infolist():
            entries.append((info.filename, zf.read(info)))
            if info.filename[-4:].lower() == ".roi":
                names.append(info.filename)
    return entries, names


def _atomic_write(filename: str, entries: list[tuple[str, bytes]]) -> None:
    """Write ZIP entries atomically, replacing the target only on success."""
    directory = os.path.dirname(os.path.abspath(filename))
    os.makedirs(directory, exist_ok=True)
    handle, tmpname = tempfile.mkstemp(
        prefix=".roifile-", suffix=".zip.tmp", dir=directory
    )
    os.close(handle)
    try:
        with zipfile.ZipFile(tmpname, "w") as zf:
            for name, data in entries:
                zf.writestr(name, data)
        os.replace(tmpname, filename)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmpname)
        raise


def _allocate_names(
    groups: list[list[_Point]],
    pool: list[str],
    unavailable: set[str],
) -> list[str] | None:
    """Return one authorized, unused member name per group."""
    names: list[str] = []
    used: set[str] = set()
    for members in groups:
        candidates = [_stem(name) for name in pool]
        candidates += sorted({_stem(point.name) for point in members if point.name})
        chosen = None
        for candidate in candidates:
            if candidate and candidate not in used and candidate not in unavailable:
                chosen = candidate
                break
        if chosen is None:
            return None
        used.add(chosen)
        names.append(chosen)
    return names


def publish_pointsheet(
    rois: Iterable[ImagejRoi],
    order: PublishOrder,
    *,
    position: int,
    group: int | None = None,
    references: Mapping[str, tuple[int, int]] | None = None,
) -> PublishReport:
    """Publish point ROIs as one or more original-format volume members.

    Points are combined into as few members as the approval slip allows.
    Each member carries integer pixel coordinates for the older viewer,
    the original subpixel coordinates for the newer viewer, the new stack
    position, and per-point counters. Other entries of an existing volume
    are preserved byte for byte.

    Parameters:
        rois:
            Point ROI instances to publish. Each coordinate pair is one
            point; points from several ROI instances are appended in order.
        order:
            Approval slip fixing filename, coordinate range, allowed
            splits, member names, and member limit.
        position:
            New stack position (1-based).
        group:
            Group number applied to all members. Defaults to the source
            group of each ROI.
        references:
            Optional mapping of point key to the legal integer pixel
            position supplied by the work order. That position is stored
            for the integer viewer while the exact subpixel coordinate
            remains available to the newer viewer. References outside the
            approved integer range are rejected.

    Returns:
        Report listing written members and verifiable point coordinates.

    Raises:
        PublishError: No legal volume can be published; target is unchanged.

    """
    filename = os.fspath(order.filename)
    if not order.min_position <= position <= order.max_position:
        raise PublishError(
            f"stack position {position} outside legal range "
            f"{order.min_position}..{order.max_position}",
            filename=filename,
        )

    points, invalid, conflicts = _collect(rois, order, position, group, references)
    if conflicts:
        raise PublishError(
            "annotations cannot be represented",
            points=invalid,
            conflicts=conflicts,
            filename=filename,
        )
    if invalid:
        raise PublishError(
            "points outside the approved integer coordinate range",
            points=invalid,
            filename=filename,
        )
    if not points:
        raise PublishError("no points to publish", filename=filename)

    groups: list[list[_Point]] = [[points[0]]]
    for previous, current in zip(points, points[1:]):
        if _compatible(previous, current):
            groups[-1].append(current)
            continue
        if not order.split_allowed(previous.key, current.key):
            raise PublishError(
                "adjacent points require an unauthorized split",
                points=[
                    PointView(
                        key=point.key,
                        x=point.x,
                        y=point.y,
                        integer=point.integer,
                        position=position,
                        group=point.group,
                    )
                    for point in (previous, current)
                ],
                conflicts=[
                    f"no split authorization for {previous.key!r} and {current.key!r}"
                ],
                filename=filename,
            )
        groups.append([current])

    if len(groups) > order.max_members:
        raise PublishError(
            f"requires {len(groups)} members; at most {order.max_members} allowed",
            points=[
                PointView(
                    key=point.key,
                    x=point.x,
                    y=point.y,
                    integer=point.integer,
                    position=position,
                    group=point.group,
                )
                for point in points
            ],
            filename=filename,
        )

    existing, existing_names = _existing_entries(filename)
    unavailable = set(order.reserved_stems) | {_stem(name) for name in existing_names}
    names = _allocate_names(groups, list(order.member_names), unavailable)
    if names is None:
        raise PublishError(
            "no authorized member name is available",
            points=[
                PointView(
                    key=point.key,
                    x=point.x,
                    y=point.y,
                    integer=point.integer,
                    position=position,
                    group=point.group,
                )
                for point in points
            ],
            conflicts=["unavailable member names: " + ", ".join(sorted(unavailable))],
            filename=filename,
        )

    members = [
        (
            f"{name}.roi",
            _build_roi(point_group, name, position, point_group[0].group),
        )
        for name, point_group in zip(names, groups, strict=True)
    ]
    encoded = [(name, roi.tobytes()) for name, roi in members]
    for name, data in encoded:
        ImagejRoi.frombytes(data)

    new_names = [name for name, _ in encoded]
    _atomic_write(filename, existing + encoded)

    views = [
        PointView(
            key=point.key,
            x=point.x,
            y=point.y,
            integer=point.integer,
            position=position,
            group=point.group,
            member=member_name,
        )
        for points_of_member, (member_name, _) in zip(groups, members, strict=True)
        for point in points_of_member
    ]
    return PublishReport(
        filename=filename,
        members=new_names,
        points=views,
        preserved=[name for name, _ in existing],
        created=not existing,
    )


def verify_pointsheet(
    filename: str | os.PathLike[Any],
) -> list[PointView]:
    """Return verifiable per-point coordinates from a published volume.

    Integer and subpixel coordinates are reported so the integer viewer
    and the subpixel viewer can be checked separately.

    Parameters:
        filename:
            Published ZIP volume.

    Returns:
        List of point views in member order.

    """
    path = os.fspath(filename)
    result: list[PointView] = []
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.filename[-4:].lower() != ".roi":
                continue
            roi = ImagejRoi.frombytes(zf.read(info))
            if roi.roitype != ROI_TYPE.POINT:
                continue
            if roi.integer_coordinates is not None:
                absolute = numpy.asarray(
                    roi.integer_coordinates, dtype=numpy.int64
                ).reshape((-1, 2)) + [roi.left, roi.top]
            elif roi.subpixel_coordinates is not None:
                absolute = numpy.floor(
                    numpy.asarray(roi.subpixel_coordinates, numpy.float64) + 0.5
                ).astype(numpy.int64)
            else:
                continue
            if roi.subpixel_coordinates is not None:
                subpixel = numpy.asarray(
                    roi.subpixel_coordinates, dtype=numpy.float64
                ).reshape((-1, 2))
            else:
                subpixel = numpy.array(absolute, dtype=numpy.float64)
            n = len(absolute)
            for index, ((x, y), (ix, iy)) in enumerate(
                zip(subpixel, absolute, strict=True)
            ):
                result.append(
                    PointView(
                        key=(
                            f"{roi.name}:{index}"
                            if roi.name and n > 1
                            else (roi.name or f"{info.filename}:{index}")
                        ),
                        x=float(x),
                        y=float(y),
                        integer=(int(ix), int(iy)),
                        position=int(roi.position),
                        group=int(roi.group),
                        member=info.filename,
                    )
                )
    return result
