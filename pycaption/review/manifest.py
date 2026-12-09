"""Inbound delivery manifest (来件清单) for SCC review tracks.

The manifest is the authoritative index of what arrived:

* each track's role and priority (high-priority review track wins overlaps);
* each track's *true proven coverage intervals* (真实覆盖区间), with a
  ``confirmed`` flag for fragments whose receipt was not completed;
* the reels/volumes (卷) that hold the SCC bytes and their own coverage, so
  a narrow intersection only opens the reels that actually overlap;
* the track's time offset inside the program (节目时间偏移), applied as
  ``program_us = scc_local_us + offset_us``.

The SCC files themselves supply the subtitle events, text, positions and
styles; the manifest never invents caption content.
"""

from __future__ import annotations

import json

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model import (
    ROLE_REVIEW,
    CoverageInterval,
    TimeRange,
)
from .timeutils import parse_time


def _as_us(value: Any, field_name: str) -> int:
    if value is None:
        raise ValueError(f"Missing time field {field_name}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value * 1_000_000))
    return parse_time(value)


@dataclass
class ReelSpec:
    """One SCC reel/volume file belonging to a track."""

    reel_id: str
    path: str
    coverage: TimeRange | None = None
    confirmed: bool = True
    offset_us: int | None = None
    local_range: TimeRange | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int) -> ReelSpec:
        reel_id = str(data.get("reel_id") or data.get("id") or f"reel-{index + 1}")
        path = data.get("path") or data.get("file") or data.get("source")
        if not path:
            raise ValueError(f"Reel {reel_id!r} has no path")
        coverage = None
        if "coverage_us" in data and data["coverage_us"]:
            start, end = data["coverage_us"]
            coverage = TimeRange(
                _as_us(start, "coverage_us[0]"), _as_us(end, "coverage_us[1]")
            )
        elif data.get("coverage"):
            coverage = TimeRange.from_dict(data["coverage"])
        local_range = None
        if "local_range_us" in data and data["local_range_us"]:
            start, end = data["local_range_us"]
            local_range = TimeRange(
                _as_us(start, "local_range_us[0]"), _as_us(end, "local_range_us[1]")
            )
        offset = data.get("offset_us")
        return cls(
            reel_id=reel_id,
            path=str(path),
            coverage=coverage,
            confirmed=bool(data.get("confirmed", True)),
            offset_us=None if offset is None else int(_as_us(offset, "offset_us")),
            local_range=local_range,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reel_id": self.reel_id,
            "path": self.path,
            **(
                {"coverage_us": [self.coverage.start_us, self.coverage.end_us]}
                if self.coverage
                else {}
            ),
            "confirmed": self.confirmed,
            **({"offset_us": self.offset_us} if self.offset_us is not None else {}),
        }


@dataclass
class TrackSpec:
    """One SCC review (or original-broadcast) track in the manifest."""

    track_id: str
    label: str = ""
    role: str = ROLE_REVIEW
    priority: int = 0
    offset_us: int = 0
    coverage: list[CoverageInterval] = field(default_factory=list)
    reels: list[ReelSpec] = field(default_factory=list)
    scc_path: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.label:
            self.label = self.track_id

    @property
    def coverage_union(self) -> TimeRange | None:
        intervals = [item.range for item in self.coverage]
        if not intervals:
            return None
        return TimeRange(
            min(item.start_us for item in intervals),
            max(item.end_us for item in intervals),
        )

    def coverage_status_at(self, t_us: int) -> str:
        """``confirmed`` / ``unconfirmed`` / ``absent`` for program time."""
        status = "absent"
        for interval in self.coverage:
            if interval.range.contains(t_us):
                if interval.confirmed:
                    return "confirmed"
                status = "unconfirmed"
        return status

    def coverage_intersecting(self, window: TimeRange) -> list[CoverageInterval]:
        return [item for item in self.coverage if item.range.overlaps(window)]

    def reels_intersecting(self, window: TimeRange) -> list[ReelSpec]:
        """Reels whose own proven coverage intersects ``window``.

        Reels without a declared coverage are always considered (the
        manifest did not narrow them); a track with a single ``scc_path``
        is materialized as one implicit reel.
        """
        result: list[ReelSpec] = []
        for reel in self.all_reels():
            if reel.coverage is None or reel.coverage.overlaps(window):
                result.append(reel)
        return result

    def all_reels(self) -> list[ReelSpec]:
        if self.reels:
            return list(self.reels)
        if self.scc_path:
            coverage = self.coverage_union
            return [
                ReelSpec(
                    reel_id=f"{self.track_id}-reel-1",
                    path=self.scc_path,
                    coverage=coverage,
                    confirmed=all(item.confirmed for item in self.coverage)
                    if self.coverage
                    else True,
                )
            ]
        return []

    def offset_for(self, reel: ReelSpec | None = None) -> int:
        if reel is not None and reel.offset_us is not None:
            return reel.offset_us
        return self.offset_us

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int) -> TrackSpec:
        track_id = str(data.get("track_id") or data.get("id") or f"track-{index + 1}")
        coverage: list[CoverageInterval] = []
        for raw in data.get("coverage", []) or []:
            if isinstance(raw, CoverageInterval):
                coverage.append(raw)
            else:
                coverage.append(CoverageInterval.from_dict(raw))

        reels = [
            ReelSpec.from_dict(raw, reel_index)
            for reel_index, raw in enumerate(data.get("reels", []) or [])
        ]
        scc_path = data.get("scc_path") or data.get("path")
        offset = data.get("offset_us", data.get("time_offset_us", 0))
        return cls(
            track_id=track_id,
            label=str(data.get("label") or data.get("name") or track_id),
            role=str(data.get("role", ROLE_REVIEW)),
            priority=int(data.get("priority", 0)),
            offset_us=int(_as_us(offset, "offset_us")) if offset else 0,
            coverage=coverage,
            reels=reels,
            scc_path=str(scc_path) if scc_path else None,
            metadata={
                key: value
                for key, value in data.items()
                if key
                not in {
                    "track_id",
                    "id",
                    "label",
                    "name",
                    "role",
                    "priority",
                    "offset_us",
                    "time_offset_us",
                    "coverage",
                    "reels",
                    "scc_path",
                    "path",
                }
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "label": self.label,
            "role": self.role,
            "priority": self.priority,
            "offset_us": self.offset_us,
            "coverage": [item.to_dict() for item in self.coverage],
            "reels": [reel.to_dict() for reel in self.reels],
            **({"scc_path": self.scc_path} if self.scc_path else {}),
            **self.metadata,
        }


@dataclass
class Manifest:
    """The full inbound delivery list."""

    manifest_id: str
    tracks: list[TrackSpec] = field(default_factory=list)
    program_id: str | None = None
    title: str | None = None
    schema_version: str = "pycaption.review-manifest/1"
    base_dir: Path | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def track(self, track_id: str) -> TrackSpec:
        for track in self.tracks:
            if track.track_id == track_id:
                return track
        raise KeyError(f"Unknown track_id: {track_id!r}")

    def review_tracks(self, include_original: bool = False) -> list[TrackSpec]:
        tracks = [
            track
            for track in self.tracks
            if include_original or track.role != "original"
        ]
        return sorted(tracks, key=lambda item: (-item.priority, item.track_id))

    def full_range(self) -> TimeRange | None:
        ranges = [
            track.coverage_union
            for track in self.tracks
            if track.coverage_union is not None
        ]
        if not ranges:
            return None
        return TimeRange(
            min(item.start_us for item in ranges),
            max(item.end_us for item in ranges),
        )

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], base_dir: str | Path | None = None
    ) -> Manifest:
        tracks_data = data.get("tracks")
        if not isinstance(tracks_data, list) or not tracks_data:
            raise ValueError("Manifest must contain a non-empty 'tracks' list")
        manifest_id = str(
            data.get("manifest_id")
            or data.get("id")
            or data.get("question_id")
            or "review-manifest"
        )
        manifest = cls(
            manifest_id=manifest_id,
            tracks=[
                TrackSpec.from_dict(raw, index) for index, raw in enumerate(tracks_data)
            ],
            program_id=data.get("program_id") or (data.get("program") or {}).get("id"),
            title=data.get("title") or (data.get("program") or {}).get("title"),
            schema_version=str(data.get("schema", "pycaption.review-manifest/1")),
            base_dir=Path(base_dir) if base_dir else None,
            metadata={
                key: value
                for key, value in data.items()
                if key
                not in {
                    "manifest_id",
                    "id",
                    "question_id",
                    "tracks",
                    "program_id",
                    "program",
                    "title",
                    "schema",
                }
            },
        )
        return manifest

    @classmethod
    def load(cls, path: str | Path) -> Manifest:
        path = Path(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(data, base_dir=path.parent)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema_version,
            "manifest_id": self.manifest_id,
            "program_id": self.program_id,
            "title": self.title,
            "tracks": [track.to_dict() for track in self.tracks],
            **self.metadata,
        }

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return path


# Interval algebra helpers ---------------------------------------------------------


def subtract_range(base: TimeRange, holes: list[TimeRange]) -> list[TimeRange]:
    """Return the parts of ``base`` not covered by any ``hole``."""
    pieces = [base]
    for hole in sorted(holes, key=lambda item: item.start_us):
        next_pieces: list[TimeRange] = []
        for piece in pieces:
            overlap = piece.intersection(hole)
            if overlap is None:
                next_pieces.append(piece)
                continue
            if piece.start_us < overlap.start_us:
                next_pieces.append(TimeRange(piece.start_us, overlap.start_us))
            if overlap.end_us < piece.end_us:
                next_pieces.append(TimeRange(overlap.end_us, piece.end_us))
        pieces = next_pieces
    return [piece for piece in pieces if piece.duration_us > 0]


def merge_ranges(ranges: Iterable[TimeRange]) -> list[TimeRange]:
    """Merge overlapping/adjacent ranges into sorted disjoint ranges."""
    ordered = sorted(ranges, key=lambda item: (item.start_us, item.end_us))
    merged: list[TimeRange] = []
    for item in ordered:
        if not merged or item.start_us > merged[-1].end_us:
            merged.append(TimeRange(item.start_us, item.end_us))
        else:
            merged[-1] = TimeRange(
                merged[-1].start_us, max(merged[-1].end_us, item.end_us)
            )
    return merged
