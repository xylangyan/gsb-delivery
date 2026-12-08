"""Streaming audit of device-coordinate motion in rectangular zones.

Records can change work offsets (``G92``/``G10``), units (``G20``/``G21``)
and absolute/relative positioning (``G90``/``G91``) between shifts.  The
auditor keeps the small amount of modal state needed to resolve every XY move
into device millimetres, then reports what genuinely entered, grazed or
crossed an inspection rectangle.

All readers are incremental.  Retained segment provenance is bounded, so
multi-million-line archives run in memory that does not grow with the archive.
:class:`AuditCheckpoint` is plain JSON; resuming it skips earlier volumes and
lines instead of re-reading them.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Sequence, TextIO

from . import GCODE_LINE_PATTERN, GcodeLine, parse_parameters

Point = tuple[float, float]

MM_PER_UNIT = {"mm": 1.0, "in": 25.4}
_EPS = 1e-12
_DIGITS = 9
_REVERSE_COSINE = -0.999999


def _clean(value: float) -> float:
    value = float(round(value, _DIGITS))
    return 0.0 if value == 0.0 else value


class Zone:
    """Axis-aligned rectangular inspection zone in device millimetres."""

    __slots__ = ("x_min", "x_max", "y_min", "y_max")

    def __init__(self, x_min: float, x_max: float, y_min: float, y_max: float):
        if x_min > x_max:
            x_min, x_max = x_max, x_min
        if y_min > y_max:
            y_min, y_max = y_max, y_min
        self.x_min = float(x_min)
        self.x_max = float(x_max)
        self.y_min = float(y_min)
        self.y_max = float(y_max)

    @classmethod
    def from_bounds(cls, bounds: Sequence[float]) -> "Zone":
        if len(bounds) != 4:
            raise ValueError("zone bounds must be (x_min, x_max, y_min, y_max)")
        return cls(*bounds)

    @classmethod
    def from_any(cls, value: "Zone | Sequence[float]") -> "Zone":
        return value if isinstance(value, Zone) else cls.from_bounds(value)

    def contains(self, point: Point) -> bool:
        x, y = point
        return self.x_min <= x <= self.x_max and self.y_min <= y <= self.y_max

    def strictly_contains(self, point: Point) -> bool:
        x, y = point
        return self.x_min < x < self.x_max and self.y_min < y < self.y_max

    def boundary_touches(self, point: Point) -> bool:
        return self.contains(point) and not self.strictly_contains(point)

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.x_min, self.x_max, self.y_min, self.y_max)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Zone) and self.as_tuple() == other.as_tuple()

    def __repr__(self) -> str:
        return (
            f"Zone(x_min={self.x_min}, x_max={self.x_max}, "
            f"y_min={self.y_min}, y_max={self.y_max})"
        )


class MotionState:
    """Modal state and accumulated counters.

    ``position`` is the displayed work coordinate in the active unit.
    Device millimetres are ``(position + offset) * scale``; the offset is the
    machine-minus-work difference, stored in active units.
    """

    __slots__ = (
        "unit",
        "absolute",
        "position",
        "offset_x",
        "offset_y",
        "machine_next",
        "first_point",
        "travel_total",
        "travel_in",
        "travel_out",
        "x_travel",
        "x_travel_in",
        "x_travel_out",
        "x_positive",
        "x_negative",
        "entries",
        "exits",
        "boundary_hits",
        "grazes",
        "reversals",
        "x_reversals",
        "y_reversals",
        "moves",
        "last_feed",
        "last_direction",
        "last_x_direction",
        "last_y_direction",
        "started",
    )

    def __init__(self) -> None:
        self.unit = "mm"
        self.absolute = True
        self.position: Point = (0.0, 0.0)
        self.offset_x = 0.0
        self.offset_y = 0.0
        self.machine_next = False
        self.first_point: Point | None = None
        self.travel_total = 0.0
        self.travel_in = 0.0
        self.travel_out = 0.0
        self.x_travel = 0.0
        self.x_travel_in = 0.0
        self.x_travel_out = 0.0
        self.x_positive = 0.0
        self.x_negative = 0.0
        self.entries = 0
        self.exits = 0
        self.boundary_hits = 0
        self.grazes = 0
        self.reversals = 0
        self.x_reversals = 0
        self.y_reversals = 0
        self.moves = 0
        self.last_feed: float | None = None
        self.last_direction: Point | None = None
        self.last_x_direction = 0
        self.last_y_direction = 0
        self.started = False

    @property
    def scale(self) -> float:
        return MM_PER_UNIT[self.unit]

    def device_of(self, logical: Point) -> Point:
        scale = MM_PER_UNIT[self.unit]
        return (
            _clean((logical[0] + self.offset_x) * scale),
            _clean((logical[1] + self.offset_y) * scale),
        )

    def current_device(self) -> Point:
        return self.device_of(self.position)


@dataclass
class StateSnapshot:
    unit: str = "mm"
    absolute: bool = True
    position: Point = (0.0, 0.0)
    offset_x: float = 0.0
    offset_y: float = 0.0
    machine_next: bool = False
    first_point: Point | None = None
    travel_total: float = 0.0
    travel_in: float = 0.0
    travel_out: float = 0.0
    x_travel: float = 0.0
    x_travel_in: float = 0.0
    x_travel_out: float = 0.0
    x_positive: float = 0.0
    x_negative: float = 0.0
    entries: int = 0
    exits: int = 0
    boundary_hits: int = 0
    grazes: int = 0
    reversals: int = 0
    x_reversals: int = 0
    y_reversals: int = 0
    moves: int = 0
    last_feed: float | None = None
    last_direction: Point | None = None
    last_x_direction: int = 0
    last_y_direction: int = 0
    started: bool = False

    @classmethod
    def from_motion(cls, motion: MotionState) -> "StateSnapshot":
        names = cls.__dataclass_fields__.keys()
        return cls(**{name: getattr(motion, name) for name in names})

    def apply(self, motion: MotionState) -> None:
        for name in self.__dataclass_fields__:
            setattr(motion, name, getattr(self, name))

    def to_dict(self) -> dict:
        payload = {}
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, tuple):
                value = list(value)
            payload[name] = value
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "StateSnapshot":
        values = {}
        for name, attribute in cls.__dataclass_fields__.items():
            if name not in data:
                continue
            value = data[name]
            if name in ("position", "first_point", "last_direction") and value is not None:
                value = tuple(value)
            values[name] = value
        return cls(**values)


@dataclass
class AuditedSegment:
    """One XY motion segment and the original command that produced it."""

    start: Point
    end: Point
    distance: float
    inside_distance: float
    outside_distance: float
    x_distance: float
    x_inside_distance: float
    x_outside_distance: float
    entered: bool = False
    exited: bool = False
    boundary_touched: bool = False
    grazed: bool = False
    reversed: bool = False
    x_reversed: bool = False
    y_reversed: bool = False
    line: int | None = None
    command: str | None = None
    command_line: str | None = None
    byte_offset: int | None = None

    def notable(self) -> bool:
        return (
            self.entered
            or self.exited
            or self.boundary_touched
            or self.reversed
            or self.x_reversed
            or self.y_reversed
        )

    def to_dict(self) -> dict:
        payload = {}
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, tuple):
                value = list(value)
            payload[name] = value
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "AuditedSegment":
        values = {}
        for name, attribute in cls.__dataclass_fields__.items():
            if name not in data:
                continue
            value = data[name]
            if name in ("start", "end") and value is not None:
                value = tuple(value)
            values[name] = value
        return cls(**values)


@dataclass
class ZoneAudit:
    """Report for one record (or concatenated records) against one zone."""

    zone: Zone
    start: Point | None
    end: Point | None
    travel_total: float
    travel_in: float
    travel_out: float
    x_travel: float
    x_travel_in: float
    x_travel_out: float
    x_positive: float
    x_negative: float
    entries: int
    exits: int
    boundary_hits: int
    grazes: int
    reversals: int
    x_reversals: int
    y_reversals: int
    moves: int
    segments: list[AuditedSegment]
    segments_dropped: int = 0
    truncated: bool = False
    incomplete_reason: str | None = None
    complete_through_line: int | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def inside_distance(self) -> float:
        return self.travel_in

    @property
    def outside_distance(self) -> float:
        return self.travel_out

    @property
    def entry_segments(self) -> list[AuditedSegment]:
        return [segment for segment in self.segments if segment.entered]

    @property
    def exit_segments(self) -> list[AuditedSegment]:
        return [segment for segment in self.segments if segment.exited]

    def to_dict(self) -> dict:
        return {
            "zone": {
                "x_min": self.zone.x_min,
                "x_max": self.zone.x_max,
                "y_min": self.zone.y_min,
                "y_max": self.zone.y_max,
            },
            "start": list(self.start) if self.start is not None else None,
            "end": list(self.end) if self.end is not None else None,
            "travel_total": self.travel_total,
            "travel_in": self.travel_in,
            "travel_out": self.travel_out,
            "x_travel": self.x_travel,
            "x_travel_in": self.x_travel_in,
            "x_travel_out": self.x_travel_out,
            "x_positive": self.x_positive,
            "x_negative": self.x_negative,
            "entries": self.entries,
            "exits": self.exits,
            "boundary_hits": self.boundary_hits,
            "grazes": self.grazes,
            "reversals": self.reversals,
            "x_reversals": self.x_reversals,
            "y_reversals": self.y_reversals,
            "moves": self.moves,
            "segments_dropped": self.segments_dropped,
            "truncated": self.truncated,
            "incomplete_reason": self.incomplete_reason,
            "complete_through_line": self.complete_through_line,
            "warnings": list(self.warnings),
            "segments": [segment.to_dict() for segment in self.segments],
        }

    def to_json(self, **kwargs) -> str:
        return json.dumps(self.to_dict(), **kwargs)


@dataclass
class AuditCheckpoint:
    """Resume state; refers only to counters, modal state and retained events.

    ``next_volume`` and ``next_line`` identify the first unaudited physical
    line.  ``next_offset`` is its byte offset in that volume when known.
    """

    zone: Zone
    state: StateSnapshot
    segments: list[AuditedSegment] = field(default_factory=list)
    latest: AuditedSegment | None = None
    segments_dropped: int = 0
    warnings: list[str] = field(default_factory=list)
    next_volume: int = 0
    next_line: int = 0
    next_offset: int | None = None
    complete_through_line: int | None = None
    truncated: bool = False
    incomplete_reason: str | None = None

    def to_dict(self) -> dict:
        return {
            "zone": {
                "x_min": self.zone.x_min,
                "x_max": self.zone.x_max,
                "y_min": self.zone.y_min,
                "y_max": self.zone.y_max,
            },
            "state": self.state.to_dict(),
            "segments": [segment.to_dict() for segment in self.segments],
            "latest": self.latest.to_dict() if self.latest is not None else None,
            "segments_dropped": self.segments_dropped,
            "warnings": list(self.warnings),
            "next_volume": self.next_volume,
            "next_line": self.next_line,
            "next_offset": self.next_offset,
            "complete_through_line": self.complete_through_line,
            "truncated": self.truncated,
            "incomplete_reason": self.incomplete_reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AuditCheckpoint":
        zone = data["zone"]
        return cls(
            zone=Zone(zone["x_min"], zone["x_max"], zone["y_min"], zone["y_max"]),
            state=StateSnapshot.from_dict(data["state"]),
            segments=[AuditedSegment.from_dict(item) for item in data.get("segments", [])],
            latest=AuditedSegment.from_dict(data["latest"]) if data.get("latest") is not None else None,
            segments_dropped=int(data.get("segments_dropped", 0)),
            warnings=list(data.get("warnings", [])),
            next_volume=int(data.get("next_volume", 0)),
            next_line=int(data.get("next_line", 0)),
            next_offset=data.get("next_offset"),
            complete_through_line=data.get("complete_through_line"),
            truncated=bool(data.get("truncated", False)),
            incomplete_reason=data.get("incomplete_reason"),
        )

    def save(self, path: str | os.PathLike[str]) -> None:
        write_json_atomic(path, self.to_dict())

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "AuditCheckpoint":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def write_json_atomic(path: str | os.PathLike[str], payload: dict) -> None:
    """Write JSON beside the target, then replace it atomically."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


class IncompleteEvidence(Exception):
    """A line could not be interpreted; the confirmed prefix is kept."""


def _parse_subcode(physical: str, kind: str, value: int) -> int | None:
    if kind != "G":
        return None
    for match in GCODE_LINE_PATTERN.finditer(physical):
        groups = match.groups()
        if groups[0] and groups[0].upper() == "G" and groups[1] == str(value):
            following = physical[match.end() : match.end() + 2]
            if following.startswith("."):
                digits = ""
                for character in following[1:]:
                    if not character.isdigit():
                        break
                    digits += character
                if digits:
                    return int(digits)
    return None


_FAST_PARAM = re.compile(r"([A-Za-z])([-+]?\d*\.?\d+)")


def _fast_parameters(text: str) -> dict:
    """Parse the common ``X1.2 Y3`` parameter form without regex searches."""
    params = {}
    if not text:
        return params
    for letter, raw in _FAST_PARAM.findall(text):
        key = letter.upper()
        params[key] = float(raw) if ("." in raw or "e" in raw.lower()) else int(raw)
    for flag in _FAST_FLAG.findall(text):
        key = flag.upper()
        if key not in params:
            params[key] = True
    return params


_FAST_FLAG = re.compile(r"(?:(?<=^)|(?<=[ \t]))([A-Za-z])(?=\s|$)")


_FAST_LINE = re.compile(
    r"^[ \t]*([GM])(\d+)((?![.\d])(?:[ \t]*(?!G|M)\w(?:[-+]?\d*\.?\d*))*)[ \t]*(?:;[^()]*)?$"
)


class _Engine:
    def __init__(
        self,
        zone: Zone,
        *,
        max_segments: int = 4096,
        checkpoint: AuditCheckpoint | None = None,
    ):
        self.zone = zone
        self.motion = MotionState()
        self.segments: deque[AuditedSegment] = deque()
        self.latest: AuditedSegment | None = None
        self.segments_dropped = 0
        self.max_segments = max(16, int(max_segments))
        self.warnings: list[str] = []
        self.complete_through_line: int | None = None
        self.incomplete_reason: str | None = None
        self.truncated = False
        self.halted = False
        if checkpoint is not None:
            if checkpoint.zone != zone:
                raise ValueError("checkpoint zone does not match the requested zone")
            checkpoint.state.apply(self.motion)
            self.segments.extend(checkpoint.segments)
            if checkpoint.latest is not None:
                self.latest = checkpoint.latest
            self.segments_dropped = checkpoint.segments_dropped
            self.warnings = list(checkpoint.warnings)
            self.complete_through_line = checkpoint.complete_through_line
            self.truncated = checkpoint.truncated
            self.incomplete_reason = checkpoint.incomplete_reason

    # ---- accounting --------------------------------------------------
    def _retain(self, segment: AuditedSegment) -> None:
        if segment.notable():
            if len(self.segments) >= self.max_segments:
                self.segments.popleft()
                self.segments_dropped += 1
            self.segments.append(segment)
        else:
            if self.latest is not None:
                self.segments_dropped += 1
            self.latest = segment

    def retained(self) -> list[AuditedSegment]:
        result = list(self.segments)
        if self.latest is not None:
            result.append(self.latest)
        return result

    def _record(
        self,
        start: Point,
        end: Point,
        line: GcodeLine,
        physical: str | None,
        byte_offset: int | None,
    ) -> None:
        motion = self.motion
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        length = math.hypot(dx, dy)
        if length <= 0.0:
            return

        reversed_ = False
        previous = motion.last_direction
        if previous is not None:
            ox, oy = previous
            previous_length = math.hypot(ox, oy)
            if previous_length > 0.0:
                reversed_ = (dx * ox + dy * oy) <= _REVERSE_COSINE * length * previous_length
        motion.last_direction = (dx, dy)
        if reversed_:
            motion.reversals += 1

        x_reversed = y_reversed = False
        x_sign = (dx > 0) - (dx < 0)
        y_sign = (dy > 0) - (dy < 0)
        if x_sign and motion.last_x_direction and x_sign != motion.last_x_direction:
            x_reversed = True
            motion.x_reversals += 1
        if y_sign and motion.last_y_direction and y_sign != motion.last_y_direction:
            y_reversed = True
            motion.y_reversals += 1
        if x_sign:
            motion.last_x_direction = x_sign
        if y_sign:
            motion.last_y_direction = y_sign

        zone = self.zone
        x0, y0 = start
        x1, y1 = end
        t0 = 0.0
        t1 = 1.0
        inside = 0.0
        x_inside = 0.0
        grazed = False
        touched = False
        for p, q in (
            (-dx, x0 - zone.x_min),
            (dx, zone.x_max - x0),
            (-dy, y0 - zone.y_min),
            (dy, zone.y_max - y0),
        ):
            if abs(p) < _EPS:
                if q < 0:
                    break
                continue
            ratio = q / p
            if p < 0:
                if ratio > t1:
                    t0 = 2.0
                    break
                if ratio > t0:
                    t0 = ratio
            else:
                if ratio < t0:
                    t0 = 2.0
                    break
                if ratio < t1:
                    t1 = ratio

        if t0 <= t1:
            fraction = t1 - t0
            if fraction > _EPS:
                tm = (t0 + t1) / 2.0
                if zone.strictly_contains(
                    (x0 + dx * tm, y0 + dy * tm)
                ):
                    inside = length * fraction
                    x_inside = abs(dx) * fraction
                    touched = t0 > _EPS or t1 < 1.0 - _EPS
                else:
                    grazed = True
            elif fraction >= 0.0:
                grazed = True
            else:
                grazed = True
            if grazed:
                motion.grazes += 1
            touched = touched or grazed
        else:
            grazed = False

        x_inside = abs(dx) * (t1 - t0) if inside else 0.0

        entered = bool(
            inside
            and not zone.strictly_contains(start)
        )
        exited = bool(
            inside
            and not zone.strictly_contains(end)
        )
        if entered:
            motion.entries += 1
        if exited:
            motion.exits += 1
        if touched:
            motion.boundary_hits += 1

        outside = length - inside
        x_distance = abs(dx)
        x_outside = x_distance - x_inside

        motion.travel_total += length
        motion.travel_in += inside
        motion.travel_out += outside
        motion.x_travel += x_distance
        motion.x_travel_in += x_inside
        motion.x_travel_out += x_outside
        if dx > 0:
            motion.x_positive += dx
        elif dx < 0:
            motion.x_negative -= dx
        motion.moves += 1
        if not motion.started:
            motion.first_point = start
            motion.started = True

        if not (entered or exited or touched or reversed_ or x_reversed or y_reversed):
            if self.latest is not None:
                self.segments_dropped += 1
            self.latest = AuditedSegment(
                start=start,
                end=end,
                distance=length,
                inside_distance=inside,
                outside_distance=outside,
                x_distance=x_distance,
                x_inside_distance=x_inside,
                x_outside_distance=x_outside,
                line=line.line_index,
                command=line.command_str,
                command_line=physical.rstrip("\r\n") if physical is not None else None,
                byte_offset=byte_offset,
            )
            return

        self._retain(
            AuditedSegment(
                start=start,
                end=end,
                distance=_clean(length),
                inside_distance=_clean(inside),
                outside_distance=_clean(outside),
                x_distance=_clean(x_distance),
                x_inside_distance=_clean(x_inside),
                x_outside_distance=_clean(x_outside),
                entered=entered,
                exited=exited,
                boundary_touched=touched,
                grazed=grazed,
                reversed=reversed_,
                x_reversed=x_reversed,
                y_reversed=y_reversed,
                line=line.line_index,
                command=line.command_str,
                command_line=physical.rstrip("\r\n") if physical is not None else None,
                byte_offset=byte_offset,
            )
        )

    # ---- physical line ------------------------------------------------
    def feed(self, physical: str, line_index: int, byte_offset: int | None = None) -> None:
        if self.halted:
            return
        try:
            fast = _FAST_LINE.match(physical.rstrip("\r\n"))
            if fast is not None:
                kind = fast.group(1).upper()
                code = int(fast.group(2))
                params = _fast_parameters(fast.group(3) or "")
                if kind == "G":
                    if code == 53:
                        # G53 only modifies the next motion command.
                        self.motion.machine_next = True
                    elif code in (0, 1):
                        line = GcodeLine(
                            command=(kind, code),
                            params=params,
                            comment="",
                            line_index=line_index,
                        )
                        self._move_params(code, params, line, physical, byte_offset)
                    else:
                        self.command(
                            GcodeLine(
                                command=(kind, code),
                                params=params,
                                comment="",
                                line_index=line_index,
                            ),
                            physical,
                            byte_offset,
                        )
                else:
                    # M-commands do not affect XY motion.
                    pass
                self.complete_through_line = line_index
                self.incomplete_reason = None
                return

            matches = [m for m in GCODE_LINE_PATTERN.finditer(physical) if m.groups()[0]]
            if not matches:
                if not _strip_comments(physical):
                    self.complete_through_line = line_index
                    self.incomplete_reason = None
                    return
                raise IncompleteEvidence(f"line {line_index}: unrecognised executable text")
            parsed = []
            for position, match in enumerate(matches):
                groups = match.groups()
                command = (groups[0].upper(), int(groups[1]))
                params = parse_parameters(groups[2] or "")
                comment = ""
                if position == len(matches) - 1:
                    comment = (groups[-2] or "").strip()
                parsed.append(
                    GcodeLine(
                        command=command,
                        params=params,
                        comment=comment,
                        line_index=line_index,
                    )
                )
            # Parse the whole line first so malformed input cannot leave a
            # partially applied multi-command line behind.
            for line in parsed:
                self.command(line, physical, byte_offset)
            self.complete_through_line = line_index
            self.incomplete_reason = None
        except IncompleteEvidence:
            self.halted = True
            raise
        except (ValueError, TypeError, OverflowError) as exc:
            self.halted = True
            self.incomplete_reason = f"line {line_index}: {exc}"
            raise IncompleteEvidence(self.incomplete_reason) from exc

    def command(self, line: GcodeLine, physical: str, byte_offset: int | None) -> None:
        kind, value = line.command
        motion = self.motion

        if kind == "M":
            # M82/M83 select the extruder mode only; they do not change XY.
            return
        if kind != "G":
            return

        if value == 20:
            self._switch_unit("in")
        elif value == 21:
            self._switch_unit("mm")
        elif value == 90:
            motion.absolute = True
        elif value == 91:
            motion.absolute = False
        elif value == 92:
            subcode = _parse_subcode(physical, kind, value)
            if subcode in (1, 2, 3):
                self._clear_offsets()
            else:
                self._set_offset(line)
        elif value == 10:
            self._set_work_offset(line)
        elif value == 53:
            motion.machine_next = True
        elif value == 28:
            self._home(line, physical, byte_offset)
        elif value in (0, 1, 2, 3):
            self._move(line, physical, byte_offset)
        elif value == 4:
            pass

    def _switch_unit(self, unit: str) -> None:
        motion = self.motion
        if motion.unit == unit:
            return
        factor = motion.scale / MM_PER_UNIT[unit]
        motion.unit = unit
        motion.position = (_clean(motion.position[0] * factor), _clean(motion.position[1] * factor))
        motion.offset_x = _clean(motion.offset_x * factor)
        motion.offset_y = _clean(motion.offset_y * factor)

    def _set_offset(self, line: GcodeLine) -> None:
        # G92 is a pure coordinate redefinition: the device point does not move.
        motion = self.motion
        device = motion.current_device()
        scale = motion.scale
        position = list(motion.position)
        x = line.params.get("X")
        if isinstance(x, (int, float)):
            motion.offset_x = _clean(device[0] / scale - float(x))
            position[0] = float(x)
        y = line.params.get("Y")
        if isinstance(y, (int, float)):
            motion.offset_y = _clean(device[1] / scale - float(y))
            position[1] = float(y)
        motion.position = (_clean(position[0]), _clean(position[1]))
        # A coordinate redefinition is not travel; keep the last physical
        # direction because the next real move continues the same path.

    def _set_work_offset(self, line: GcodeLine) -> None:
        level = line.params.get("L")
        if level == 2:
            # G10 L2 sets the stored offset directly; the device point does
            # not move, but the displayed position follows the new offset.
            motion = self.motion
            device = motion.current_device()
            x = line.params.get("X")
            if isinstance(x, (int, float)):
                motion.offset_x = float(x)
            y = line.params.get("Y")
            if isinstance(y, (int, float)):
                motion.offset_y = float(y)
            motion.position = (
                _clean(device[0] / motion.scale - motion.offset_x),
                _clean(device[1] / motion.scale - motion.offset_y),
            )
            return
        if level not in (None, 20):
            return
        self._set_offset(line)

    def _clear_offsets(self) -> None:
        motion = self.motion
        device = motion.current_device()
        motion.offset_x = 0.0
        motion.offset_y = 0.0
        motion.position = (device[0] / motion.scale, device[1] / motion.scale)

    def _move(
        self,
        line: GcodeLine,
        physical: str,
        byte_offset: int | None,
    ) -> None:
        self._move_params(line.command[1], line.params, line, physical, byte_offset)

    def _move_params(
        self,
        code: int,
        params: dict,
        line: GcodeLine,
        physical: str,
        byte_offset: int | None,
        *,
        feed_updated: bool = False,
    ) -> None:
        motion = self.motion
        if not feed_updated:
            feed = params.get("F")
            if isinstance(feed, (int, float)):
                motion.last_feed = float(feed)

        scale = MM_PER_UNIT[motion.unit]
        start_device = (
            (motion.position[0] + motion.offset_x) * scale,
            (motion.position[1] + motion.offset_y) * scale,
        )
        x, y = motion.position
        machine = motion.machine_next
        motion.machine_next = False

        changed = False
        raw = params.get("X")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            value = float(raw)
            if machine:
                x = _clean(value - motion.offset_x)
            elif motion.absolute:
                x = value
            else:
                x = x + value
            changed = True

        raw = params.get("Y")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            value = float(raw)
            if machine:
                y = _clean(value - motion.offset_y)
            elif motion.absolute:
                y = value
            else:
                y = y + value
            changed = True

        if not changed:
            return

        if not motion.absolute and not machine:
            end_logical = (_clean(x), _clean(y))
        else:
            end_logical = (x, y)

        if end_logical == motion.position:
            return

        if code in (2, 3):
            self._arc(line, start_device, end_logical, physical, byte_offset)
            return

        motion.position = end_logical
        end_device = (
            (end_logical[0] + motion.offset_x) * scale,
            (end_logical[1] + motion.offset_y) * scale,
        )
        if end_device != start_device:
            self._record(start_device, end_device, line, physical, byte_offset)

    def _arc(
        self,
        line: GcodeLine,
        start_device: Point,
        end_logical: Point,
        physical: str,
        byte_offset: int | None,
    ) -> None:
        motion = self.motion
        scale = motion.scale
        start = (start_device[0] / scale, start_device[1] / scale)
        end = end_logical
        i = line.params.get("I")
        j = line.params.get("J")
        radius = line.params.get("R")
        clockwise = line.command[1] == 2

        # Work in device millimetres so arcs stay geometrically correct.
        start_mm = start_device
        end_mm = motion.device_of(end)
        if isinstance(i, (int, float)) and isinstance(j, (int, float)):
            center = (start_mm[0] + float(i) * scale, start_mm[1] + float(j) * scale)
        elif isinstance(radius, (int, float)) and float(radius) != 0.0:
            center = self._center_from_radius(start_mm, end_mm, float(radius) * scale, clockwise)
        else:
            self._warn(f"line {line.line_index}: arc without I/J/R treated as a chord")
            motion.position = end
            if end_mm != start_mm:
                self._record(start_mm, end_mm, line, physical, byte_offset)
            return

        start_angle = math.atan2(start_mm[1] - center[1], start_mm[0] - center[0])
        end_angle = math.atan2(end_mm[1] - center[1], end_mm[0] - center[0])
        if clockwise:
            sweep = start_angle - end_angle
            while sweep <= 0:
                sweep += 2 * math.pi
            sweep = -sweep
        else:
            sweep = end_angle - start_angle
            while sweep <= 0:
                sweep += 2 * math.pi
        radius_value = math.hypot(start_mm[0] - center[0], start_mm[1] - center[1])
        end_radius = math.hypot(end_mm[0] - center[0], end_mm[1] - center[1])
        if abs(end_radius - radius_value) > 0.01:
            raise IncompleteEvidence(
                f"line {line.line_index}: arc endpoint is not on the commanded radius"
            )

        steps = max(8, int(abs(sweep) / math.radians(1.0)) + 1)
        previous = start_mm
        previous_logical = start
        for step in range(1, steps + 1):
            angle = start_angle + sweep * (step / steps)
            point = (
                center[0] + radius_value * math.cos(angle),
                center[1] + radius_value * math.sin(angle),
            )
            if step == steps:
                point = end_mm
                logical_point = end
            else:
                logical_point = (
                    _clean(point[0] / scale - motion.offset_x),
                    _clean(point[1] / scale - motion.offset_y),
                )
            self._record(previous, point, line, physical, byte_offset)
            previous = point
            previous_logical = logical_point
        motion.position = end

    @staticmethod
    def _center_from_radius(start: Point, end: Point, radius: float, clockwise: bool) -> Point:
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        distance = math.hypot(dx, dy)
        if distance == 0 or distance > 2 * abs(radius) + _EPS:
            raise IncompleteEvidence("arc radius does not span the chord")
        half = distance / 2.0
        height = math.sqrt(max(0.0, radius * radius - half * half))
        mx = (start[0] + end[0]) / 2.0
        my = (start[1] + end[1]) / 2.0
        sign = 1.0 if clockwise else -1.0
        if radius < 0:
            sign = -sign
        return (
            mx + sign * height * dy / distance,
            my - sign * height * dx / distance,
        )

    def _home(self, line: GcodeLine, physical: str, byte_offset: int | None) -> None:
        axes = [axis for axis in ("X", "Y") if axis in line.params]
        if not axes:
            return
        motion = self.motion
        start_device = motion.current_device()
        logical = list(motion.position)
        for index, axis in enumerate(("X", "Y")):
            if axis in axes:
                logical[index] = _clean(-(motion.offset_x if index == 0 else motion.offset_y))
        motion.position = (_clean(logical[0]), _clean(logical[1]))
        end_device = motion.current_device()
        if end_device != start_device:
            self._record(start_device, end_device, line, physical, byte_offset)

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    # ---- results ------------------------------------------------------
    def result(self) -> ZoneAudit:
        motion = self.motion
        return ZoneAudit(
            zone=self.zone,
            start=motion.first_point,
            end=motion.current_device() if motion.moves else None,
            travel_total=_clean(motion.travel_total),
            travel_in=_clean(motion.travel_in),
            travel_out=_clean(motion.travel_out),
            x_travel=_clean(motion.x_travel),
            x_travel_in=_clean(motion.x_travel_in),
            x_travel_out=_clean(motion.x_travel_out),
            x_positive=_clean(motion.x_positive),
            x_negative=_clean(motion.x_negative),
            entries=motion.entries,
            exits=motion.exits,
            boundary_hits=motion.boundary_hits,
            grazes=motion.grazes,
            reversals=motion.reversals,
            x_reversals=motion.x_reversals,
            y_reversals=motion.y_reversals,
            moves=motion.moves,
            segments=self.retained(),
            segments_dropped=self.segments_dropped,
            truncated=self.truncated,
            incomplete_reason=self.incomplete_reason,
            complete_through_line=self.complete_through_line,
            warnings=list(self.warnings),
        )

    def checkpoint(
        self,
        next_volume: int,
        next_line: int,
        next_offset: int | None = None,
        *,
        truncated: bool = False,
        reason: str | None = None,
    ) -> AuditCheckpoint:
        return AuditCheckpoint(
            zone=self.zone,
            state=StateSnapshot.from_motion(self.motion),
            segments=list(self.segments),
            latest=self.latest,
            segments_dropped=self.segments_dropped,
            warnings=list(self.warnings),
            next_volume=next_volume,
            next_line=next_line,
            next_offset=next_offset,
            complete_through_line=self.complete_through_line,
            truncated=truncated,
            incomplete_reason=reason,
        )


@dataclass
class _FileLine:
    text: str
    index: int
    start: int
    end: int
    terminated: bool


def _iter_file_lines(
    path: str | os.PathLike[str],
    *,
    start_offset: int | None = None,
    start_line: int = 0,
) -> Iterator[_FileLine]:
    with open(os.fspath(path), "rb") as handle:
        if start_offset is not None:
            handle.seek(start_offset)
        else:
            # No byte offset: discard the confirmed prefix by line count so
            # the reported indices stay absolute.
            for _ in range(max(0, start_line)):
                if not handle.readline():
                    break
        offset = handle.tell()
        index = start_line
        while True:
            raw = handle.readline()
            if not raw:
                break
            yield _FileLine(
                text=raw.decode("utf-8", errors="replace"),
                index=index,
                start=offset,
                end=offset + len(raw),
                terminated=raw.endswith((b"\n", b"\r")),
            )
            offset += len(raw)
            index += 1


def _strip_comments(physical: str) -> str:
    """Remove semicolon and parenthesised comments, leaving executable text."""
    code = physical.split(";", 1)[0]
    depth = 0
    kept: list[str] = []
    for character in code:
        if character == "(":
            depth += 1
            continue
        if character == ")":
            if depth:
                depth -= 1
            continue
        if depth == 0:
            kept.append(character)
    return "".join(kept).strip()


def _has_incomplete_tail(text: str) -> bool:
    """True when an unterminated line still carries executable content."""
    return bool(_strip_comments(text))



def audit_gcode(
    source: str | os.PathLike[str] | TextIO | Iterable[str],
    zone: Zone | Sequence[float],
    *,
    checkpoint: AuditCheckpoint | None = None,
    max_segments: int = 4096,
    strict_tail: bool = False,
) -> ZoneAudit:
    """Audit one G-code record against ``zone`` and return the report.

    With ``checkpoint`` the reader starts at the next unaudited physical line
    (using its byte offset when available) and combines the checkpoint's
    retained state, so the result equals an independent full read.

    A malformed line or an optional ``strict_tail`` unterminated last line
    marks the report truncated while preserving every confirmed earlier
    interval.
    """
    zone = Zone.from_any(zone)
    engine = _Engine(zone, max_segments=max_segments, checkpoint=checkpoint)
    if checkpoint is not None and checkpoint.next_volume > 0:
        # The checkpoint already covers this single source, so there is no
        # unaudited input left to read.
        return engine.result()
    start_line = checkpoint.next_line if checkpoint is not None else 0
    start_offset = checkpoint.next_offset if checkpoint is not None else None
    is_path = isinstance(source, os.PathLike) or (
        isinstance(source, str) and "\n" not in source and "\r" not in source and os.path.exists(source)
    )
    truncated = False
    reason: str | None = None

    if is_path:
        lines: Iterable[_FileLine] = _iter_file_lines(
            source,
            start_offset=start_offset,
            start_line=start_line,
        )
        previous: _FileLine | None = None
        try:
            for physical in lines:
                if previous is not None:
                    engine.feed(previous.text, previous.index, previous.start)
                previous = physical
        except IncompleteEvidence as exc:
            truncated = True
            reason = str(exc)
            previous = None
        if previous is not None:
            if strict_tail and not previous.terminated and _has_incomplete_tail(previous.text):
                truncated = True
                reason = f"line {previous.index}: final physical line has no line terminator"
            else:
                try:
                    engine.feed(previous.text, previous.index, previous.start)
                except IncompleteEvidence as exc:
                    truncated = True
                    reason = str(exc)
    else:
        iterator = iter(source.splitlines(keepends=True) if isinstance(source, str) else source)
        if checkpoint is not None:
            for _ in range(start_line):
                next(iterator, None)
        previous_text: str | None = None
        previous_index = start_line - 1
        try:
            for offset, text in enumerate(iterator):
                index = start_line + offset
                if previous_text is not None:
                    engine.feed(previous_text, previous_index, None)
                previous_text = text
                previous_index = index
        except IncompleteEvidence as exc:
            truncated = True
            reason = str(exc)
            previous_text = None
        if previous_text is not None:
            if strict_tail and _has_incomplete_tail(previous_text):
                truncated = True
                reason = f"line {previous_index}: incomplete final line"
            else:
                try:
                    engine.feed(previous_text, previous_index, None)
                except IncompleteEvidence as exc:
                    truncated = True
                    reason = str(exc)

    engine.truncated = truncated
    engine.incomplete_reason = reason
    return engine.result()


def _read_volume(
    volumes: Sequence[str | os.PathLike[str]],
    start_volume: int,
    start_line: int,
    start_offset: int | None,
    commit_every: int,
    engine: _Engine,
    persist: Callable[[int, int, int | None, bool, str | None], None],
    strict_tail: bool,
) -> tuple[bool, str | None, int, int, int | None]:
    """Read the volumes and return (truncated, reason, volume, line, offset)."""
    truncated = False
    reason: str | None = None
    next_volume = start_volume
    next_line = start_line
    next_offset = start_offset

    for vi in range(start_volume, len(volumes)):
        use_offset = start_offset if vi == start_volume else None
        base_line = start_line if vi == start_volume else 0
        physical_lines = _iter_file_lines(volumes[vi], start_offset=use_offset, start_line=base_line)
        previous: _FileLine | None = None
        try:
            for physical in physical_lines:
                if previous is not None:
                    engine.feed(previous.text, previous.index, previous.start)
                    if commit_every and (previous.index + 1) % commit_every == 0:
                        persist(vi, previous.index + 1, previous.end, False, None)
                previous = physical
        except IncompleteEvidence as exc:
            truncated = True
            reason = str(exc)
            if previous is not None:
                next_volume = vi
                next_line = previous.index
                next_offset = previous.start
            else:
                next_volume = vi
                next_line = base_line
                next_offset = use_offset
            persist(next_volume, next_line, next_offset, True, reason)
            return truncated, reason, next_volume, next_line, next_offset

        if previous is None:
            if vi == len(volumes) - 1:
                # Stay at the tail of the final volume so bytes appended later
                # are the only thing a resume reads from it.
                next_volume = vi
                next_line = base_line
                next_offset = use_offset or 0
            else:
                next_volume = vi + 1
                next_line = 0
                next_offset = 0
            persist(next_volume, next_line, next_offset, False, None)
            continue

        if strict_tail and vi == len(volumes) - 1 and not previous.terminated and _has_incomplete_tail(previous.text):
            truncated = True
            reason = f"line {previous.index}: final physical line has no line terminator"
            next_volume = vi
            next_line = previous.index
            next_offset = previous.start
            persist(next_volume, next_line, next_offset, True, reason)
            return truncated, reason, next_volume, next_line, next_offset

        try:
            engine.feed(previous.text, previous.index, previous.start)
        except IncompleteEvidence as exc:
            truncated = True
            reason = str(exc)
            next_volume = vi
            next_line = previous.index
            next_offset = previous.start
            persist(next_volume, next_line, next_offset, True, reason)
            return truncated, reason, next_volume, next_line, next_offset

        if commit_every and (previous.index + 1) % commit_every == 0:
            persist(vi, previous.index + 1, previous.end, False, None)

        next_volume = vi
        next_line = previous.index + 1
        next_offset = previous.end
        persist(next_volume, next_line, next_offset, False, None)

    return truncated, reason, next_volume, next_line, next_offset


def audit_volumes(
    volumes: Sequence[str | os.PathLike[str]],
    zone: Zone | Sequence[float],
    *,
    checkpoint: AuditCheckpoint | None = None,
    max_segments: int = 4096,
    commit_every: int = 65536,
    checkpoint_path: str | os.PathLike[str] | None = None,
    on_checkpoint: Callable[[AuditCheckpoint], None] | None = None,
    strict_tail: bool = False,
) -> tuple[ZoneAudit, AuditCheckpoint]:
    """Audit concatenated volumes, resuming without re-reading old input.

    A checkpoint is emitted at every volume boundary, every ``commit_every``
    lines and at completion.  When ``checkpoint_path`` is supplied each emitted
    checkpoint is written atomically.
    """
    zone = Zone.from_any(zone)
    engine = _Engine(zone, max_segments=max_segments, checkpoint=checkpoint)
    start_volume = checkpoint.next_volume if checkpoint is not None else 0
    start_line = checkpoint.next_line if checkpoint is not None else 0
    start_offset = checkpoint.next_offset if checkpoint is not None else None

    def persist(
        volume: int,
        line: int,
        offset: int | None,
        truncated: bool,
        reason: str | None,
    ) -> None:
        saved = engine.checkpoint(volume, line, offset, truncated=truncated, reason=reason)
        if checkpoint_path is not None:
            saved.save(checkpoint_path)
        if on_checkpoint is not None:
            on_checkpoint(saved)

    truncated, reason, next_volume, next_line, next_offset = _read_volume(
        volumes,
        start_volume,
        start_line,
        start_offset,
        commit_every,
        engine,
        persist,
        strict_tail,
    )

    engine.truncated = truncated
    engine.incomplete_reason = reason
    final = engine.checkpoint(next_volume, next_line, next_offset, truncated=truncated, reason=reason)
    if checkpoint_path is not None:
        final.save(checkpoint_path)
    if on_checkpoint is not None:
        on_checkpoint(final)
    return engine.result(), final


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gcode-audit",
        description="Audit device-coordinate travel through a rectangular inspection zone.",
    )
    parser.add_argument(
        "--zone",
        nargs=4,
        type=float,
        metavar=("XMIN", "XMAX", "YMIN", "YMAX"),
        required=True,
        help="inspection rectangle in device millimetres",
    )
    parser.add_argument("volumes", nargs="+", help="offline G-code volume(s), concatenated in order")
    parser.add_argument("--checkpoint-in", help="resume from a saved checkpoint JSON")
    parser.add_argument("--checkpoint-out", help="persist the latest checkpoint here")
    parser.add_argument("--commit-every", type=int, default=65536)
    parser.add_argument("--max-segments", type=int, default=4096)
    parser.add_argument(
        "--strict-tail",
        action="store_true",
        help="treat a final line without a terminator as incomplete evidence",
    )
    args = parser.parse_args(argv)
    checkpoint = AuditCheckpoint.load(args.checkpoint_in) if args.checkpoint_in else None
    result, _ = audit_volumes(
        args.volumes,
        Zone.from_bounds(args.zone),
        checkpoint=checkpoint,
        max_segments=args.max_segments,
        commit_every=args.commit_every,
        checkpoint_path=args.checkpoint_out,
        strict_tail=args.strict_tail,
    )
    json.dump(result.to_dict(), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
