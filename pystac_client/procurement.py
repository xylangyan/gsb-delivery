"""Offline procurement planning for river-survey imagery.

This module implements the "continuation" workflow described by the river
survey team.  Search results are represented by a :class:`PurchaseTable`
(candidates for every survey segment) and an optional :class:`Handover` (the
segments already signed for in the field plus the warehouse receipts for the
objects that have already been delivered).

The planner is completely offline.  It does not change, or depend on, the
online search behaviour of :mod:`pystac_client`.

Key rules implemented here:

* A segment has at most one selected scene.
* For an unsigned item only the highest revision that was received is
  eligible.  Lower ("late") revisions and download URLs that merely changed
  their signature are ignored.
* Two adjacent scenes connect only when both expose the same verified control
  band at the shared seam and their observation times differ by no more than
  the configured limit.
* Receipts are keyed by supplier object id and object version and contain
  half-open byte intervals.  Overlapping bytes of the same version are only
  purchased once.
* Segments that were already signed for keep the revision and seam evidence
  that was recorded in the handover sheet.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeAlias

from dateutil.parser import isoparse

Interval: TypeAlias = tuple[int, int]
Version: TypeAlias = int | str

REVISION_PROPERTIES = (
    "revision",
    "procurement:revision",
    "stac_procurement:revision",
    "item_revision",
)

MISSING_EVIDENCE = "missing_same_version_evidence"
CONTROL_BAND_MISMATCH = "control_band_mismatch"
TIME_DIFFERENCE = "time_difference_exceeded"
MISSING_TIME = "missing_observation_time"
NO_CANDIDATE = "no_candidate"

_CONNECTION_FAILURE_DESCRIPTIONS = {
    MISSING_EVIDENCE: (
        "the verified control band for the required object version is missing"
    ),
    CONTROL_BAND_MISMATCH: "the adjacent control bands are different",
    TIME_DIFFERENCE: "the observation times differ by more than the allowed limit",
    MISSING_TIME: "an observation time is missing",
    NO_CANDIDATE: "no eligible candidate exists",
}


class ProcurementError(Exception):
    """Raised when a purchase table or handover sheet is malformed."""


# ---------------------------------------------------------------------------
# Small parsing helpers
# ---------------------------------------------------------------------------


def _first(mapping: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ProcurementError(f"{name} must be an integer, not a boolean")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ProcurementError(f"{name} must be an integer, got {value!r}") from exc


def _as_version(value: Any) -> Version:
    if isinstance(value, bool):
        raise ProcurementError("object version must be a string or integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    raise ProcurementError(f"object version must be a string or integer, got {value!r}")


def _parse_range(value: Any, name: str = "byte range") -> Interval:
    if isinstance(value, Mapping):
        nested = _first(value, "range", "byte_range", "bytes", "interval")
        if nested is not None:
            value = nested
        else:
            start = _first(value, "start", "byte_start", "begin", "from")
            end = _first(value, "end", "byte_end", "stop", "to")
            if start is None or end is None:
                raise ProcurementError(f"{name} requires start and end")
            value = (start, end)
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in "[(" and text[-1:] in ")]":
            text = text[1:-1]
        for separator in ("..", ":", "-", ","):
            if separator in text:
                start_text, end_text = text.split(separator, 1)
                start = _as_int(start_text.strip(), f"{name} start")
                end = _as_int(end_text.strip(), f"{name} end")
                break
        else:
            raise ProcurementError(f"cannot parse {name} from {value!r}")
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if len(value) != 2:
            raise ProcurementError(f"{name} must contain exactly two integers")
        start = _as_int(value[0], f"{name} start")
        end = _as_int(value[1], f"{name} end")
    else:
        raise ProcurementError(f"cannot parse {name} from {value!r}")
    if start < 0:
        raise ProcurementError(f"{name} start must be non-negative")
    if end < start:
        raise ProcurementError(f"{name} end must not be before its start")
    return start, end


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        result = datetime.fromtimestamp(value, tz=timezone.utc)
    elif isinstance(value, str):
        if not value:
            return None
        try:
            result = isoparse(value)
        except (ValueError, TypeError) as exc:
            raise ProcurementError(f"invalid observation time {value!r}") from exc
    else:
        raise ProcurementError(f"invalid observation time {value!r}")
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _parse_duration(value: Any, name: str = "time limit") -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ProcurementError(f"{name} must be a duration")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ProcurementError(f"{name} must be a duration")
    text = value.strip().lower()
    if text in {"inf", "infinity", "unbounded", "none"}:
        return None
    if text.startswith("p"):
        return _parse_iso_duration(text, name)
    units = {
        "ms": 0.001,
        "s": 1.0,
        "sec": 1.0,
        "secs": 1.0,
        "second": 1.0,
        "seconds": 1.0,
        "m": 60.0,
        "min": 60.0,
        "mins": 60.0,
        "minute": 60.0,
        "minutes": 60.0,
        "h": 3600.0,
        "hr": 3600.0,
        "hrs": 3600.0,
        "hour": 3600.0,
        "hours": 3600.0,
        "d": 86400.0,
        "day": 86400.0,
        "days": 86400.0,
    }
    for unit in sorted(units, key=len, reverse=True):
        if text.endswith(unit):
            number = text[: -len(unit)].strip()
            try:
                return float(number) * units[unit]
            except ValueError as exc:
                raise ProcurementError(f"cannot parse {name} from {value!r}") from exc
    try:
        return float(text)
    except ValueError as exc:
        raise ProcurementError(f"cannot parse {name} from {value!r}") from exc


def _parse_iso_duration(text: str, name: str) -> float:
    """Parse the subset of ISO 8601 durations used for observation gaps."""
    match = re.fullmatch(
        r"p(?:(?P<days>\d+(?:\.\d+)?)d)?"
        r"(?:t(?:(?P<hours>\d+(?:\.\d+)?)h)?"
        r"(?:(?P<minutes>\d+(?:\.\d+)?)m)?"
        r"(?:(?P<seconds>\d+(?:\.\d+)?)s)?)?",
        text,
    )
    if not match:
        raise ProcurementError(f"cannot parse {name} from {text!r}")
    parts = {key: float(value) for key, value in match.groupdict().items() if value}
    return (
        parts.get("days", 0.0) * 86400
        + parts.get("hours", 0.0) * 3600
        + parts.get("minutes", 0.0) * 60
        + parts.get("seconds", 0.0)
    )


def _merge_intervals(intervals: Iterable[Interval]) -> tuple[Interval, ...]:
    """Merge half-open intervals, including adjacent ones."""
    ordered = sorted(intervals)
    merged: list[Interval] = []
    for start, end in ordered:
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _interval_length(intervals: Iterable[Interval]) -> int:
    return sum(end - start for start, end in _merge_intervals(intervals))


def _intersections(intervals: Iterable[Interval], other: Iterable[Interval]) -> tuple[
    Interval, ...
]:
    left = _merge_intervals(intervals)
    right = _merge_intervals(other)
    result: list[Interval] = []
    i = j = 0
    while i < len(left) and j < len(right):
        start = max(left[i][0], right[j][0])
        end = min(left[i][1], right[j][1])
        if start < end:
            result.append((start, end))
        if left[i][1] <= right[j][1]:
            i += 1
        else:
            j += 1
    return tuple(result)


def _difference(
    intervals: Iterable[Interval], subtract: Iterable[Interval]
) -> tuple[Interval, ...]:
    remaining = list(_merge_intervals(intervals))
    for sub_start, sub_end in _merge_intervals(subtract):
        next_remaining: list[Interval] = []
        for start, end in remaining:
            if sub_end <= start or sub_start >= end:
                next_remaining.append((start, end))
                continue
            if start < sub_start:
                next_remaining.append((start, sub_start))
            if sub_end < end:
                next_remaining.append((sub_end, end))
        remaining = next_remaining
    return tuple(remaining)


def _item_revision(item: Mapping[str, Any]) -> int | None:
    properties = item.get("properties")
    sources = [item]
    if isinstance(properties, Mapping):
        sources.insert(0, properties)
    for source in sources:
        for name in REVISION_PROPERTIES:
            if name in source and source[name] is not None:
                return _as_int(source[name], f"item revision {name!r}")
    return None


def _item_datetime(item: Mapping[str, Any]) -> datetime | None:
    properties = item.get("properties")
    candidate: Any = None
    if isinstance(properties, Mapping):
        candidate = _first(properties, "datetime", "start_datetime", "end_datetime")
    if candidate is None:
        candidate = _first(item, "datetime", "observation_time", "observed_at")
    return _parse_datetime(candidate)


# ---------------------------------------------------------------------------
# Purchase table model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetRequirement:
    """A byte interval of one supplier object version."""

    asset_key: str
    object_id: str
    version: Version
    start: int
    end: int

    @property
    def key(self) -> tuple[str, Version]:
        return self.object_id, self.version

    @property
    def interval(self) -> Interval:
        return self.start, self.end

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_key": self.asset_key,
            "object_id": self.object_id,
            "version": self.version,
            "range": [self.start, self.end],
        }


@dataclass(frozen=True)
class Candidate:
    """One scene revision that can be used for one survey segment."""

    segment: int
    collection: str | None
    item_id: str
    revision: int
    datetime: datetime | None = None
    assets: tuple[AssetRequirement, ...] = ()
    left_control_band: str | None = None
    right_control_band: str | None = None
    left_evidence_verified: bool = True
    right_evidence_verified: bool = True
    left_evidence_version: Version | None = None
    right_evidence_version: Version | None = None

    @property
    def key(self) -> tuple[str | None, str, int]:
        return self.collection, self.item_id, self.revision

    @property
    def label(self) -> str:
        collection = f"{self.collection}/" if self.collection else ""
        return f"{collection}{self.item_id}@{self.revision}"

    def asset_groups(self) -> dict[tuple[str, Version], tuple[Interval, ...]]:
        groups: dict[tuple[str, Version], list[Interval]] = defaultdict(list)
        for asset in self.assets:
            groups[asset.key].append(asset.interval)
        return {key: _merge_intervals(value) for key, value in groups.items()}

    def object_versions(self) -> dict[str, set[Version]]:
        versions: dict[str, set[Version]] = defaultdict(set)
        for asset in self.assets:
            versions[asset.object_id].add(asset.version)
        return dict(versions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment": self.segment,
            "collection": self.collection,
            "item_id": self.item_id,
            "revision": self.revision,
            "datetime": self.datetime.isoformat() if self.datetime else None,
            "assets": [asset.to_dict() for asset in self.assets],
            "left_control_band": self.left_control_band,
            "right_control_band": self.right_control_band,
            "left_evidence_verified": self.left_evidence_verified,
            "right_evidence_verified": self.right_evidence_verified,
            "left_evidence_version": self.left_evidence_version,
            "right_evidence_version": self.right_evidence_version,
        }


@dataclass
class PurchaseTable:
    """Candidates for every segment of one river purchase order."""

    segments: list[str] = field(default_factory=list)
    candidates: dict[int, list[Candidate]] = field(default_factory=dict)
    max_time_difference: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.segments:
            highest = max(self.candidates, default=-1)
            self.segments = [str(index) for index in range(highest + 1)]
        for index in self.candidates:
            if index < 0 or index >= len(self.segments):
                raise ProcurementError(
                    f"segment index {index} is outside the declared segment list"
                )

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    def candidates_for(self, segment: int) -> list[Candidate]:
        return self.candidates.get(segment, [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "segments": list(self.segments),
            "max_time_difference": self.max_time_difference,
            "candidates": [
                candidate.to_dict()
                for index in range(len(self.segments))
                for candidate in self.candidates.get(index, [])
            ],
            "items": deepcopy(self.items),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | Sequence[Any]) -> PurchaseTable:
        if isinstance(data, Mapping):
            items = data.get("items") or []
            raw_rows = _first(
                data,
                "candidates",
                "purchase_table",
                "purchase_order",
                "rows",
                "lots",
            )
            if raw_rows is None:
                nested_segments = _first(
                    data, "segments", "survey_segments", "segment_order"
                )
                expanded = _expand_nested_segments(nested_segments)
                if expanded is not None:
                    raw_segments, raw_rows = expanded
                else:
                    raw_rows = None
                    raw_segments = nested_segments
            else:
                raw_segments = _first(
                    data, "segments", "survey_segments", "segment_order"
                )
            if raw_rows is None:
                raise ProcurementError("purchase table has no candidates")
            max_time_difference = _parse_duration(
                _first(
                    data,
                    "max_time_difference",
                    "max_observation_time_difference",
                    "max_time_difference_seconds",
                    "max_observation_gap_seconds",
                    "time_limit",
                    "time_limit_seconds",
                )
            )
            if not isinstance(items, list):
                items = []
        else:
            raw_rows = data
            raw_segments = None
            max_time_difference = None
            items = []

        if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
            raise ProcurementError("purchase table candidates must be a list")

        item_index: dict[tuple[str | None, str], Mapping[str, Any]] = {}
        for item in items:
            if not isinstance(item, Mapping):
                continue
            item_id = _first(item, "id", "item_id")
            collection = _first(item, "collection", "collection_id")
            if item_id is not None:
                item_index[(collection, str(item_id))] = item

        rows = [row for row in raw_rows if isinstance(row, Mapping)]
        if not rows:
            raise ProcurementError("purchase table contains no usable candidates")

        segment_order = _segment_order(raw_segments, rows)
        segment_lookup = {
            str(value): index for index, value in enumerate(segment_order)
        }

        # Keep every revision in the table.  Signed segments may still refer to
        # an older revision, while unsigned segments are filtered to the
        # highest received revision during planning.  Rows that only differ by
        # a re-signed download URL collapse into the same candidate.
        grouped: dict[tuple[int, str | None, str, int], _CandidateBuilder] = {}
        for raw in rows:
            candidate = _parse_candidate_row(
                raw, segment_lookup, segment_order, item_index
            )
            group_key = (
                candidate.segment,
                candidate.collection,
                candidate.item_id,
                candidate.revision,
            )
            builder = grouped.setdefault(group_key, _CandidateBuilder(candidate))
            builder.merge(raw)

        candidates: dict[int, list[Candidate]] = defaultdict(list)
        for builder in grouped.values():
            candidate = builder.build()
            candidates[candidate.segment].append(candidate)

        table = cls(
            segments=segment_order,
            candidates=dict(candidates),
            max_time_difference=max_time_difference,
            metadata={
                key: value
                for key, value in (data.items() if isinstance(data, Mapping) else [])
                if key
                not in {
                    "candidates",
                    "purchase_table",
                    "purchase_order",
                    "rows",
                    "lots",
                    "items",
                    "segments",
                    "survey_segments",
                    "segment_order",
                }
            },
            items=[dict(item) for item in items if isinstance(item, Mapping)],
        )
        for index in candidates:
            candidates[index].sort(
                key=lambda c: (c.revision, c.collection or "", c.item_id)
            )
        return table

    @classmethod
    def from_json(cls, source: str | Path | Mapping[str, Any]) -> PurchaseTable:
        if isinstance(source, Mapping):
            return cls.from_dict(source)
        with open(source) as stream:
            return cls.from_dict(json.load(stream))


def _expand_nested_segments(
    segments: Any,
) -> tuple[list[str], list[dict[str, Any]]] | None:
    """Flatten ``segments: [{id, candidates: [...]}, ...]`` style tables."""
    if not isinstance(segments, Sequence) or isinstance(segments, (str, bytes)):
        return None
    if not segments or not all(isinstance(segment, Mapping) for segment in segments):
        return None

    order: list[str] = []
    rows: list[dict[str, Any]] = []
    for index, segment in enumerate(segments):
        segment_id = _first(segment, "id", "segment", "segment_id", "name")
        if segment_id is None:
            segment_id = str(index)
        segment_id = str(segment_id)
        order.append(segment_id)
        raw_candidates = _first(
            segment, "candidates", "items", "scenes", "candidate_scenes"
        )
        if raw_candidates is None:
            raw_candidates = []
        if not isinstance(raw_candidates, Sequence) or isinstance(
            raw_candidates, (str, bytes)
        ):
            raise ProcurementError(
                f"segment {segment_id!r} candidates must be a list"
            )
        segment_seams = _first(
            segment, "seam_bands", "control_bands", "seams"
        )
        for candidate in raw_candidates:
            if not isinstance(candidate, Mapping):
                continue
            row = dict(candidate)
            row.setdefault("segment", segment_id)
            if segment_seams is not None and not any(
                name in row
                for name in (
                    "left_control_band",
                    "right_control_band",
                    "seam_bands",
                    "control_bands",
                )
            ):
                row["seam_bands"] = segment_seams
            rows.append(row)
    if not order:
        return None
    return order, rows


class _CandidateBuilder:
    def __init__(self, candidate: Candidate):
        self.segment = candidate.segment
        self.collection = candidate.collection
        self.item_id = candidate.item_id
        self.revision = candidate.revision
        self.datetime = candidate.datetime
        self.assets: dict[tuple[str, str, Version, int, int], AssetRequirement] = {}
        self.left_bands: set[str] = set()
        self.right_bands: set[str] = set()
        self.left_verified = True
        self.right_verified = True
        self.left_evidence_versions: set[Version] = set()
        self.right_evidence_versions: set[Version] = set()

    def merge(self, raw: Mapping[str, Any]) -> None:
        if self.datetime is None:
            self.datetime = _parse_datetime(
                _first(
                    raw,
                    "datetime",
                    "observation_time",
                    "observed_at",
                    "acquired",
                    "acquisition_time",
                )
            )
        left, right = _parse_seam_bands(raw)
        if left is not None:
            self.left_bands.add(left[0])
            self.left_verified = self.left_verified and left[1]
            if left[2] is not None:
                self.left_evidence_versions.add(left[2])
        if right is not None:
            self.right_bands.add(right[0])
            self.right_verified = self.right_verified and right[1]
            if right[2] is not None:
                self.right_evidence_versions.add(right[2])
        for asset in _parse_assets(raw):
            self.assets[
                (
                    asset.asset_key,
                    asset.object_id,
                    asset.version,
                    asset.start,
                    asset.end,
                )
            ] = asset

    def build(self) -> Candidate:
        left = next(iter(self.left_bands)) if len(self.left_bands) == 1 else None
        right = next(iter(self.right_bands)) if len(self.right_bands) == 1 else None
        return Candidate(
            segment=self.segment,
            collection=self.collection,
            item_id=self.item_id,
            revision=self.revision,
            datetime=self.datetime,
            assets=tuple(
                sorted(
                    self.assets.values(),
                    key=lambda a: (
                        a.asset_key,
                        a.object_id,
                        str(a.version),
                        a.start,
                        a.end,
                    ),
                )
            ),
            left_control_band=left,
            right_control_band=right,
            left_evidence_verified=self.left_verified if left is not None else False,
            right_evidence_verified=self.right_verified if right is not None else False,
            left_evidence_version=(
                next(iter(self.left_evidence_versions))
                if len(self.left_evidence_versions) == 1
                else None
            ),
            right_evidence_version=(
                next(iter(self.right_evidence_versions))
                if len(self.right_evidence_versions) == 1
                else None
            ),
        )


def _evidence_matches_assets(
    band_version: Version | None, candidate: Candidate
) -> bool:
    """Check that tagged seam evidence belongs to a needed object version.

    A seam band listed on a candidate row is, by definition, the band verified
    for that row's asset versions.  Rows that need to say "the asset was
    corrected, but the matching seam evidence has not arrived yet" omit the
    band or mark it unverified.  An explicit evidence version tag is still
    checked so a stale row cannot smuggle an old version's evidence in.
    """
    if band_version is None:
        return True
    return band_version in {asset.version for asset in candidate.assets}


def _segment_order(
    raw_segments: Any, rows: Sequence[Mapping[str, Any]]
) -> list[str]:
    if isinstance(raw_segments, int):
        if raw_segments < 0:
            raise ProcurementError("segment count must be non-negative")
        return [str(index) for index in range(raw_segments)]
    if isinstance(raw_segments, Sequence) and not isinstance(
        raw_segments, (str, bytes)
    ):
        return [str(value) for value in raw_segments]

    numeric: set[int] = set()
    named: list[str] = []
    for row in rows:
        segment = _first(
            row, "segment", "segment_index", "segment_id", "survey_segment"
        )
        if segment is None:
            continue
        if isinstance(segment, int) and not isinstance(segment, bool):
            numeric.add(segment)
        else:
            text = str(segment)
            if text.isdigit():
                numeric.add(int(text))
            elif text not in named:
                named.append(text)
    highest = max(numeric, default=-1)
    order = [str(index) for index in range(highest + 1)]
    order.extend(value for value in named if value not in order)
    return order


def _normalise_segment(
    value: Any, segment_lookup: Mapping[str, int], segment_order: Sequence[str]
) -> int:
    if value is None:
        raise ProcurementError("candidate row is missing its survey segment")
    if isinstance(value, bool):
        raise ProcurementError("segment must be an index or identifier")
    if isinstance(value, int):
        if not segment_order or 0 <= value < len(segment_order):
            return value
        raise ProcurementError(f"segment index {value} is out of range")
    text = str(value)
    if text in segment_lookup:
        return segment_lookup[text]
    if text.isdigit():
        index = int(text)
        if not segment_order or 0 <= index < len(segment_order):
            return index
    raise ProcurementError(f"unknown survey segment {value!r}")


def _parse_assets(raw: Mapping[str, Any]) -> list[AssetRequirement]:
    nested = _first(raw, "assets", "requirements", "asset_requirements")
    rows: list[Mapping[str, Any]]
    if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
        rows = [entry for entry in nested if isinstance(entry, Mapping)]
    elif isinstance(nested, Mapping):
        if any(
            name in nested
            for name in (
                "object_id",
                "supplier_object_id",
                "supplier_object_number",
                "range",
                "byte_range",
                "ranges",
                "byte_ranges",
            )
        ):
            # ``assets`` may itself be one requirement mapping.
            rows = [nested]
        else:
            # Or it may be keyed by asset name.
            rows = [
                dict(entry, asset_key=entry.get("asset_key", key))
                for key, entry in nested.items()
                if isinstance(entry, Mapping)
            ]
    else:
        rows = [raw]

    if not rows:
        raise ProcurementError("candidate row has no usable asset requirement")

    parsed: list[AssetRequirement] = []
    for row in rows:
        object_id = _first(
            row,
            "object_id",
            "supplier_object_id",
            "supplier_object_number",
            "supplier_object",
            "object_number",
            "object",
        )
        if object_id is None:
            object_id = _first(raw, "supplier_object_id", "object_id")
        if object_id is None:
            raise ProcurementError("candidate row is missing its supplier object id")
        version = _first(
            row,
            "version",
            "object_version",
            "objectVersion",
            "supplier_object_version",
        )
        if version is None:
            version = _first(raw, "object_version", "version")
        if version is None:
            raise ProcurementError("candidate row is missing its object version")

        range_values = _first(
            row,
            "ranges",
            "byte_ranges",
            "required_ranges",
            "required_byte_ranges",
        )
        if range_values is None and isinstance(
            row.get("range"), Sequence
        ) and not isinstance(row.get("range"), (str, bytes)):
            candidate_range = row["range"]
            # ``[start, end]`` is one interval; ``[[a, b], [c, d]]`` is many.
            if candidate_range and isinstance(candidate_range[0], (int, str)):
                range_values = [candidate_range]
        if range_values is None:
            range_value = _first(
                row,
                "range",
                "byte_range",
                "bytes",
                "required_bytes",
                "required_range",
                "interval",
            )
            if range_value is None:
                start_value = _first(row, "start", "byte_start", "begin")
                end_value = _first(row, "end", "byte_end", "stop")
                if start_value is not None and end_value is not None:
                    range_value = (start_value, end_value)
            if range_value is None:
                raise ProcurementError(
                    "candidate row is missing its required byte range"
                )
            range_values = [range_value]

        if not isinstance(range_values, Sequence) or isinstance(
            range_values, (str, bytes)
        ):
            range_values = [range_values]
        asset_key = _first(row, "asset_key", "asset", "assetKey", "key", default="")
        for range_value in range_values:
            start, end = _parse_range(range_value)
            parsed.append(
                AssetRequirement(
                    asset_key=str(asset_key) if asset_key is not None else "",
                    object_id=str(object_id),
                    version=_as_version(version),
                    start=start,
                    end=end,
                )
            )
    return parsed


def _parse_band_value(value: Any) -> tuple[str, bool, Version | None] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        band = _first(value, "control_band", "band", "id", "value")
        if band is None:
            return None
        verified = bool(
            _first(value, "verified", "is_verified", "evidence_verified", default=True)
        )
        version = _first(
            value, "version", "object_version", "evidence_version", "asset_version"
        )
        parsed_version = _as_version(version) if version is not None else None
        return str(band), verified, parsed_version
    if isinstance(value, bool):
        return None
    return str(value), True, None


def _parse_seam_bands(
    raw: Mapping[str, Any],
) -> tuple[
    tuple[str, bool, Version | None] | None,
    tuple[str, bool, Version | None] | None,
]:
    left = _parse_band_value(
        _first(
            raw,
            "left_control_band",
            "control_band_left",
            "left_seam_band",
            "seam_left",
            "left_band",
            "left_seam_control_band",
        )
    )
    right = _parse_band_value(
        _first(
            raw,
            "right_control_band",
            "control_band_right",
            "right_seam_band",
            "seam_right",
            "right_band",
            "right_seam_control_band",
        )
    )

    if left is None or right is None:
        container = _first(raw, "seam_bands", "control_bands", "seams")
        if isinstance(container, Mapping):
            left = left or _parse_band_value(
                _first(container, "left", "start", "before", "in")
            )
            right = right or _parse_band_value(
                _first(container, "right", "end", "after", "out")
            )
        elif isinstance(container, Sequence) and not isinstance(
            container, (str, bytes)
        ):
            values = list(container)
            if left is None and len(values) >= 1:
                left = _parse_band_value(values[0])
            if right is None and len(values) >= 2:
                right = _parse_band_value(values[1])

    if left is None or right is None:
        single = _parse_band_value(_first(raw, "control_band", "seam_control_band"))
        if single is not None:
            left = left or single
            right = right or single

    if left is None or right is None:
        left_verified = _first(raw, "left_verified", "left_seam_verified")
        right_verified = _first(raw, "right_verified", "right_seam_verified")
        if left is not None and left_verified is False:
            left = (left[0], False, left[2])
        if right is not None and right_verified is False:
            right = (right[0], False, right[2])

    return left, right


def _parse_candidate_row(
    raw: Mapping[str, Any],
    segment_lookup: Mapping[str, int],
    segment_order: Sequence[str],
    item_index: Mapping[tuple[str | None, str], Mapping[str, Any]],
) -> Candidate:
    segment = _normalise_segment(
        _first(raw, "segment", "segment_index", "segment_id", "survey_segment"),
        segment_lookup,
        segment_order,
    )
    collection = _first(raw, "collection", "collection_id")
    item_id = _first(raw, "item_id", "item", "itemId")
    if item_id is None and isinstance(raw.get("id"), str):
        item_id = raw["id"]
    if item_id is None:
        raise ProcurementError("candidate row is missing its Item id")
    item_id = str(item_id)
    if collection is not None:
        collection = str(collection)

    item = item_index.get((collection, item_id))
    revision = _first(raw, "revision", "item_revision", "rev")
    if revision is None and isinstance(raw.get("properties"), Mapping):
        revision = _item_revision(raw)
    if revision is None and item is not None:
        revision = _item_revision(item)
    if revision is None:
        revision = 0

    datetime_value = _first(
        raw,
        "datetime",
        "observation_time",
        "observed_at",
        "acquired",
        "acquisition_time",
    )
    if datetime_value is None and isinstance(raw.get("properties"), Mapping):
        datetime_value = _item_datetime(raw)
    if datetime_value is None and item is not None:
        datetime_value = _item_datetime(item)

    return Candidate(
        segment=segment,
        collection=collection,
        item_id=item_id,
        revision=_as_int(revision, "item revision"),
        datetime=_parse_datetime(datetime_value),
    )


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


class Receipts:
    """Warehouse receipts grouped by supplier object id and object version."""

    def __init__(
        self,
        ranges: Mapping[tuple[str, Version], Iterable[Interval]] | None = None,
    ) -> None:
        self._ranges: dict[tuple[str, Version], tuple[Interval, ...]] = {}
        if ranges:
            for key, intervals in ranges.items():
                merged = _merge_intervals(intervals)
                if merged:
                    self._ranges[key] = merged

    def copy(self) -> Receipts:
        return Receipts(deepcopy(self._ranges))

    def add(self, object_id: str, version: Version, start: int, end: int) -> None:
        if end < start:
            raise ProcurementError("receipt end must not be before its start")
        if end == start:
            return
        key = (object_id, version)
        self._ranges[key] = _merge_intervals(
            (*self._ranges.get(key, ()), (start, end))
        )

    def intervals(self, object_id: str, version: Version) -> tuple[Interval, ...]:
        return self._ranges.get((object_id, version), ())

    def merged(self) -> dict[tuple[str, Version], tuple[Interval, ...]]:
        return dict(self._ranges)

    def covered_length(
        self, object_id: str, version: Version, start: int, end: int
    ) -> int:
        return _interval_length(
            _intersections(self.intervals(object_id, version), [(start, end)])
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipts": [
                {
                    "object_id": object_id,
                    "version": version,
                    "range": [start, end],
                }
                for (object_id, version), intervals in sorted(
                    self._ranges.items(), key=lambda item: (item[0][0], str(item[0][1]))
                )
                for start, end in intervals
            ]
        }

    @classmethod
    def from_dict(cls, data: Any) -> Receipts:
        if data is None:
            return cls()
        if isinstance(data, Mapping):
            rows = _first(data, "receipts", "ranges", "warehouse_receipts", "inventory")
            if rows is None and "segments" in data:
                rows = []
        else:
            rows = data
        if isinstance(rows, Mapping):
            rows = [rows]
        receipts = cls()
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            raise ProcurementError("receipts must be a list")
        for raw in rows:
            if not isinstance(raw, Mapping):
                continue
            object_id = _first(
                raw,
                "object_id",
                "supplier_object_id",
                "supplier_object_number",
                "object_number",
                "object",
            )
            if object_id is None:
                raise ProcurementError("receipt is missing its supplier object id")
            version = _first(raw, "version", "object_version", "objectVersion")
            if version is None:
                raise ProcurementError("receipt is missing its object version")
            range_value = _first(raw, "range", "byte_range", "bytes", "interval")
            if range_value is None:
                start = _first(raw, "start", "byte_start", "begin")
                end = _first(raw, "end", "byte_end", "stop")
                if start is None or end is None:
                    raise ProcurementError("receipt is missing its byte range")
                range_value = (start, end)
            start, end = _parse_range(range_value)
            receipts.add(str(object_id), _as_version(version), start, end)
        return receipts

    @classmethod
    def from_json(cls, source: str | Path | Any) -> Receipts:
        if isinstance(source, (str, Path)):
            with open(source) as stream:
                return cls.from_dict(json.load(stream))
        return cls.from_dict(source)


# ---------------------------------------------------------------------------
# Handover sheet
# ---------------------------------------------------------------------------


@dataclass
class Handover:
    """Signed segments and receipts carried over from an earlier handover.

    ``items`` optionally carries the search-result Item snapshots (each with
    its integer revision) that the signed segments refer to.  It makes a
    handover sheet self-contained when it is carried to another machine.
    """

    signed: dict[int, Candidate] = field(default_factory=dict)
    receipts: Receipts = field(default_factory=Receipts)
    metadata: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signed_segments": [
                _signed_candidate_to_dict(candidate)
                for _, candidate in sorted(self.signed.items())
            ],
            "receipts": self.receipts.to_dict()["receipts"],
            "items": deepcopy(self.items),
            "metadata": dict(self.metadata),
        }

    def copy(self) -> Handover:
        return Handover(
            signed=dict(self.signed),
            receipts=self.receipts.copy(),
            metadata=deepcopy(self.metadata),
            items=deepcopy(self.items),
        )

    def items_by_key(self) -> dict[tuple[str | None, str], Mapping[str, Any]]:
        index: dict[tuple[str | None, str], Mapping[str, Any]] = {}
        for item in self.items:
            item_id = _first(item, "id", "item_id")
            collection = _first(item, "collection", "collection_id")
            if item_id is not None:
                index[(collection, str(item_id))] = item
        return index

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any] | None,
        *,
        segment_lookup: Mapping[str, int] | None = None,
        item_index: Mapping[tuple[str | None, str], Mapping[str, Any]] | None = None,
    ) -> Handover:
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise ProcurementError("handover sheet must be a JSON object")
        embedded_items = data.get("items")
        if not isinstance(embedded_items, list):
            embedded_items = []
        embedded_items = [
            dict(item) for item in embedded_items if isinstance(item, Mapping)
        ]
        effective_items = dict(item_index or {})
        for item in embedded_items:
            item_id = _first(item, "id", "item_id")
            collection = _first(item, "collection", "collection_id")
            if item_id is not None:
                effective_items[(collection, str(item_id))] = item

        raw_signed = _first(data, "signed_segments", "signed", "signed_lots")
        if raw_signed is None:
            raw_segments = data.get("segments")
            if isinstance(raw_segments, Sequence) and not isinstance(
                raw_segments, (str, bytes)
            ):
                raw_signed = [
                    entry
                    for entry in raw_segments
                    if not isinstance(entry, Mapping) or entry.get("signed", True)
                ]
        if raw_signed is None:
            raw_signed = []
        if not isinstance(raw_signed, Sequence) or isinstance(
            raw_signed, (str, bytes)
        ):
            raise ProcurementError("signed segments must be a list")

        mapping = dict(segment_lookup or {})
        if not mapping:
            derived = _segment_order(
                None, [raw for raw in raw_signed if isinstance(raw, Mapping)]
            )
            mapping = {value: index for index, value in enumerate(derived)}

        signed: dict[int, Candidate] = {}
        for index, raw in enumerate(raw_signed):
            if not isinstance(raw, Mapping):
                continue
            candidate = _parse_signed_candidate(
                raw,
                index=index,
                segment_lookup=mapping,
                item_index=effective_items,
            )
            signed[candidate.segment] = candidate

        receipts = Receipts.from_dict(data.get("receipts"))
        return cls(
            signed=signed,
            receipts=receipts,
            items=embedded_items,
            metadata={
                key: value
                for key, value in data.items()
                if key
                not in {
                    "segments",
                    "signed_segments",
                    "signed",
                    "signed_lots",
                    "receipts",
                    "items",
                }
            },
        )

    @classmethod
    def from_json(
        cls,
        source: str | Path | Mapping[str, Any] | None,
        *,
        segment_lookup: Mapping[str, int] | None = None,
        item_index: Mapping[tuple[str | None, str], Mapping[str, Any]] | None = None,
    ) -> Handover:
        if source is None:
            return cls()
        if isinstance(source, Mapping):
            data: Any = source
        else:
            with open(source) as stream:
                data = json.load(stream)
        return cls.from_dict(data, segment_lookup=segment_lookup, item_index=item_index)


def _signed_candidate_to_dict(candidate: Candidate) -> dict[str, Any]:
    data = candidate.to_dict()
    data["signed"] = True
    data["selected"] = deepcopy(data)
    return data


def _parse_signed_candidate(
    raw: Mapping[str, Any],
    *,
    index: int,
    segment_lookup: Mapping[str, int],
    item_index: Mapping[tuple[str | None, str], Mapping[str, Any]],
) -> Candidate:
    selected = _first(raw, "selected", "candidate", "selection", default=raw)
    if not isinstance(selected, Mapping):
        selected = raw
    merged = dict(selected)
    for key, value in raw.items():
        merged.setdefault(key, value)
    if "assets" not in merged and "asset" in merged:
        merged["assets"] = merged["asset"]

    segment_value = _first(
        merged, "segment", "segment_index", "segment_id", "survey_segment"
    )
    if segment_value is None:
        segment_value = index
    segment = _normalise_segment(segment_value, segment_lookup, list(segment_lookup))

    collection = _first(merged, "collection", "collection_id")
    item_id = _first(merged, "item_id", "item", "itemId", "id")
    if item_id is None:
        raise ProcurementError("signed segment is missing its Item id")
    item_id = str(item_id)
    if collection is not None:
        collection = str(collection)

    revision = _first(merged, "revision", "item_revision", "rev")
    if revision is None:
        item = item_index.get((collection, item_id))
        if item is not None:
            revision = _item_revision(item)
    if revision is None:
        raise ProcurementError("signed segment is missing its Item revision")

    datetime_value = _first(
        merged,
        "datetime",
        "observation_time",
        "observed_at",
        "acquired",
        "acquisition_time",
    )
    if datetime_value is None:
        item = item_index.get((collection, item_id))
        if item is not None:
            datetime_value = _item_datetime(item)

    left, right = _parse_seam_bands(merged)
    assets = _parse_assets(merged) if _has_asset_fields(merged) else []
    return Candidate(
        segment=segment,
        collection=collection,
        item_id=item_id,
        revision=_as_int(revision, "item revision"),
        datetime=_parse_datetime(datetime_value),
        assets=tuple(assets),
        left_control_band=left[0] if left else None,
        right_control_band=right[0] if right else None,
        left_evidence_verified=left[1] if left else False,
        right_evidence_verified=right[1] if right else False,
        left_evidence_version=left[2] if left else None,
        right_evidence_version=right[2] if right else None,
    )


def _has_asset_fields(raw: Mapping[str, Any]) -> bool:
    return any(
        name in raw
        for name in (
            "assets",
            "requirements",
            "asset_requirements",
            "object_id",
            "supplier_object_id",
            "supplier_object_number",
        )
    )


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass
class PlannedSegment:
    index: int
    segment_id: str
    signed: bool
    candidate: Candidate
    connected_from: dict[str, Any] | None
    receipt_ranges: list[dict[str, Any]]
    covered_ranges: list[dict[str, Any]]
    new_purchase_ranges: list[dict[str, Any]]
    new_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "segment": self.segment_id,
            "signed": self.signed,
            "selected": {
                "collection": self.candidate.collection,
                "item_id": self.candidate.item_id,
                "revision": self.candidate.revision,
                "datetime": (
                    self.candidate.datetime.isoformat()
                    if self.candidate.datetime
                    else None
                ),
                "assets": [asset.to_dict() for asset in self.candidate.assets],
                "left_control_band": self.candidate.left_control_band,
                "right_control_band": self.candidate.right_control_band,
            },
            "connected_from": self.connected_from,
            "receipt_ranges": self.receipt_ranges,
            "covered_ranges": self.covered_ranges,
            "new_purchase_ranges": self.new_purchase_ranges,
            "new_bytes": self.new_bytes,
        }


@dataclass
class PurchasePlan:
    total_bytes: int
    segments: list[PlannedSegment]
    receipts: Receipts
    purchases: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.diagnostics is None and len(self.segments) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "total_bytes": self.total_bytes,
            "segments": [segment.to_dict() for segment in self.segments],
            "purchases": self.purchases,
            "receipts": self.receipts.to_dict()["receipts"],
            "diagnostics": self.diagnostics,
        }

    def to_handover(self, *, signed: bool = False) -> dict[str, Any]:
        """Return a handover-shaped document for this plan.

        The document is self-contained: it lists each selected Item's
        collection, id and revision together with its seam evidence and byte
        requirements, plus the receipts in force at the end of this planning
        run.  It can therefore be copied to another machine and passed back to
        :func:`plan_procurement` without the original purchase table's Item
        snapshots.
        """
        receipts = self.receipts.copy()
        for segment in self.segments:
            if signed or segment.signed:
                for asset in segment.candidate.assets:
                    receipts.add(
                        asset.object_id, asset.version, asset.start, asset.end
                    )

        return {
            "segments": [
                {
                    **segment.to_dict()["selected"],
                    "segment": segment.segment_id,
                    "signed": signed or segment.signed,
                }
                for segment in self.segments
            ],
            "receipts": receipts.to_dict()["receipts"],
            "plan": self.to_dict(),
        }


def _connection_failure(
    previous: Candidate, following: Candidate, max_time_difference: float | None
) -> str | None:
    if (
        previous.right_control_band is None
        or not previous.right_evidence_verified
        or following.left_control_band is None
        or not following.left_evidence_verified
    ):
        return MISSING_EVIDENCE
    # Seam evidence is useful only for the object version that will actually
    # be delivered.  A newly revised asset must wait for the matching
    # evidence before it can be connected.
    if not _evidence_matches_assets(
        previous.right_evidence_version, previous
    ) or not _evidence_matches_assets(following.left_evidence_version, following):
        return MISSING_EVIDENCE
    if previous.right_control_band != following.left_control_band:
        return CONTROL_BAND_MISMATCH
    if previous.datetime is None or following.datetime is None:
        return MISSING_TIME
    difference = abs((following.datetime - previous.datetime).total_seconds())
    if max_time_difference is not None and difference > max_time_difference:
        return TIME_DIFFERENCE
    return None


def _connection_details(
    previous: Candidate, following: Candidate, max_time_difference: float | None
) -> dict[str, Any]:
    difference: float | None = None
    if previous.datetime is not None and following.datetime is not None:
        difference = abs(
            (following.datetime - previous.datetime).total_seconds()
        )
    return {
        "from": {
            "collection": previous.collection,
            "item_id": previous.item_id,
            "revision": previous.revision,
        },
        "control_band": following.left_control_band,
        "verified": (
            previous.right_evidence_verified and following.left_evidence_verified
        ),
        "evidence_versions": {
            "from": previous.right_evidence_version,
            "to": following.left_evidence_version,
        },
        "observation_time_difference_seconds": difference,
        "max_time_difference_seconds": max_time_difference,
    }


def _incremental_cost(
    candidate: Candidate, history: Sequence[Candidate], receipts: Receipts
) -> int:
    cost = 0
    for key, candidate_ranges in candidate.asset_groups().items():
        object_id, version = key
        existing: list[Interval] = list(receipts.intervals(object_id, version))
        for previous in history:
            existing.extend(previous.asset_groups().get(key, ()))
        existing_merged = _merge_intervals(existing)
        combined = _merge_intervals((*existing_merged, *candidate_ranges))
        cost += _interval_length(combined) - _interval_length(existing_merged)
    return cost


def _state_key(history: Sequence[Candidate]) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        (
            candidate.segment,
            candidate.collection,
            candidate.item_id,
            candidate.revision,
            tuple(
                (asset.object_id, asset.version, asset.start, asset.end)
                for asset in candidate.assets
            ),
        )
        for candidate in history
    )


def _history_depth(table: PurchaseTable) -> int:
    """Return how many previous segments can affect a future incremental cost.

    A supplier object version appears only within a span of at most four
    consecutive segments, so a candidate can share bytes with at most the
    three preceding segments.  Keeping that many previous selections prices
    every shared byte exactly while bounding the dynamic-programming state.
    """
    appearances: dict[tuple[str, Version], set[int]] = defaultdict(set)
    for index in range(table.segment_count):
        for candidate in table.candidates_for(index):
            for asset in candidate.assets:
                appearances[asset.key].add(index)

    widest = 1
    for indexes in appearances.values():
        if indexes:
            widest = max(widest, max(indexes) - min(indexes))
    return max(1, min(widest, 3))


@dataclass
class _SearchState:
    cost: int
    history: tuple[Candidate, ...]
    path: tuple[Candidate, ...]


def _eligible_candidates(
    table: PurchaseTable,
) -> tuple[dict[int, list[Candidate]], dict[str, Any]]:
    eligible: dict[int, list[Candidate]] = {}
    excluded: list[dict[str, Any]] = []

    # Revisions are a property of the catalog item, so the newest received
    # revision supersedes older rows even when an older row is offered for a
    # different segment.
    global_revisions: dict[tuple[str | None, str], int] = {}
    for index in range(table.segment_count):
        for candidate in table.candidates_for(index):
            item_key = candidate.collection, candidate.item_id
            global_revisions[item_key] = max(
                global_revisions.get(item_key, candidate.revision), candidate.revision
            )

    for index in range(table.segment_count):
        options = list(table.candidates_for(index))
        current: list[Candidate] = []
        for candidate in options:
            item_key = candidate.collection, candidate.item_id
            if candidate.revision < global_revisions[item_key]:
                excluded.append(
                    {
                        "segment": index,
                        "collection": candidate.collection,
                        "item_id": candidate.item_id,
                        "revision": candidate.revision,
                        "reason": "superseded_revision",
                    }
                )
                continue
            if not candidate.assets:
                excluded.append(
                    {
                        "segment": index,
                        "collection": candidate.collection,
                        "item_id": candidate.item_id,
                        "revision": candidate.revision,
                        "reason": "no_asset_requirement",
                    }
                )
                continue
            current.append(candidate)
        current.sort(key=lambda c: (c.revision, c.collection or "", c.item_id))
        eligible[index] = current
    return eligible, {"excluded_candidates": excluded}


def _diagnose_failure(
    table: PurchaseTable,
    eligible: Mapping[int, list[Candidate]],
    signed: Mapping[int, Candidate],
    max_time_difference: float | None,
) -> dict[str, Any]:
    reachable: list[Candidate] = []
    first_failure: dict[str, Any] | None = None

    for index in range(table.segment_count):
        options = [signed[index]] if index in signed else list(eligible.get(index, ()))
        if not options:
            first_failure = {
                "seam": max(index - 1, 0),
                "segment": index,
                "reason": NO_CANDIDATE,
                "message": (
                    f"segment {table.segments[index]!r} has no eligible candidate"
                ),
            }
            break
        if index == 0:
            reachable = list(options)
            continue

        next_reachable: list[Candidate] = []
        reasons: dict[str, int] = defaultdict(int)
        examples: dict[str, dict[str, Any]] = {}
        for previous in reachable:
            for option in options:
                reason = _connection_failure(previous, option, max_time_difference)
                if reason is None:
                    next_reachable.append(option)
                else:
                    reasons[reason] += 1
                    examples.setdefault(
                        reason,
                        {
                            "from": previous.label,
                            "to": option.label,
                            "control_band_from": previous.right_control_band,
                            "control_band_to": option.left_control_band,
                            "observation_time_difference_seconds": (
                                abs(
                                    (
                                        option.datetime - previous.datetime
                                    ).total_seconds()
                                )
                                if previous.datetime and option.datetime
                                else None
                            ),
                        },
                    )
        if not next_reachable:
            primary = (
                max(reasons, key=lambda key: reasons[key])
                if reasons
                else NO_CANDIDATE
            )
            first_failure = {
                "seam": index - 1,
                "segment": index,
                "between": [table.segments[index - 1], table.segments[index]],
                "reason": primary,
                "reason_counts": dict(reasons),
                "reason_descriptions": {
                    reason: _CONNECTION_FAILURE_DESCRIPTIONS[reason]
                    for reason in reasons
                },
                "examples": examples,
                "message": (
                    f"no reachable candidate across the seam between "
                    f"{table.segments[index - 1]!r} and {table.segments[index]!r}: "
                    f"{primary} ({_CONNECTION_FAILURE_DESCRIPTIONS[primary]})"
                ),
            }
            break
        # A state only needs to be retained once for reachability purposes.
        reachable = list(
            {candidate.key: candidate for candidate in next_reachable}.values()
        )

    return {
        "failure": first_failure
        or {
            "seam": None,
            "segment": None,
            "reason": "no_complete_plan",
            "message": "no complete plan could be assembled",
        }
    }


def plan_procurement(
    table: PurchaseTable | Mapping[str, Any] | str | Path,
    handover: Handover | Mapping[str, Any] | str | Path | None = None,
    *,
    receipts: Receipts | Mapping[str, Any] | str | Path | None = None,
    signed_segments: Sequence[Mapping[str, Any]] | None = None,
    max_time_difference: float | str | None = None,
) -> PurchasePlan:
    """Plan the minimum additional bytes needed to complete a river order.

    Args:
        table: A :class:`PurchaseTable`, a mapping, or a path to a JSON file.
        handover: A :class:`Handover`, a mapping, or a path to a JSON file.
        receipts: Additional warehouse receipts, merged with those in the
            handover sheet.
        signed_segments: Additional signed segment records.  These are merged
            with the signed segments from ``handover``.
        max_time_difference: Override the table's observation-time limit.  A
            number is interpreted as seconds; strings such as ``"2h"`` are
            accepted.

    Returns:
        A :class:`PurchasePlan`.  When no complete plan exists, ``ok`` is
        ``False`` and ``diagnostics`` identifies the first seam that could not
        be crossed and why.
    """

    if not isinstance(table, PurchaseTable):
        table = PurchaseTable.from_json(table)

    segment_lookup = {value: index for index, value in enumerate(table.segments)}
    item_index: dict[tuple[str | None, str], Mapping[str, Any]] = {}
    for item in table.items:
        item_id = _first(item, "id", "item_id")
        collection = _first(item, "collection", "collection_id")
        if item_id is not None:
            item_index[(collection, str(item_id))] = item

    if isinstance(handover, Handover):
        handover_obj = handover.copy()
    else:
        handover_obj = Handover.from_json(
            handover, segment_lookup=segment_lookup, item_index=item_index
        )
    for key, item in handover_obj.items_by_key().items():
        item_index.setdefault(key, item)

    if receipts is not None:
        extra_receipts = (
            receipts if isinstance(receipts, Receipts) else Receipts.from_json(receipts)
        )
        for (object_id, version), intervals in extra_receipts.merged().items():
            for start, end in intervals:
                handover_obj.receipts.add(object_id, version, start, end)

    if signed_segments:
        for index, raw in enumerate(signed_segments):
            candidate = _parse_signed_candidate(
                raw,
                index=index,
                segment_lookup=segment_lookup,
                item_index=item_index,
            )
            handover_obj.signed[candidate.segment] = candidate

    if max_time_difference is None:
        limit = table.max_time_difference
    else:
        limit = _parse_duration(max_time_difference)
    receipts_obj = handover_obj.receipts

    # Fill in a signed candidate's asset/band snapshot from the table when the
    # handover only references the original item.  This keeps old handovers
    # usable while never replacing the recorded revision with a newer one.
    for segment, signed_candidate in list(handover_obj.signed.items()):
        if signed_candidate.assets and (
            signed_candidate.left_control_band is not None
            or signed_candidate.right_control_band is not None
        ):
            continue
        replacement = _find_candidate_snapshot(table, signed_candidate)
        if replacement is not None:
            handover_obj.signed[segment] = _merge_signed_snapshot(
                signed_candidate, replacement
            )

    # Bytes of the signed scenes are already part of the delivered handover
    # even when an old receipt sheet did not itemise them separately.
    for signed_candidate in handover_obj.signed.values():
        for asset in signed_candidate.assets:
            receipts_obj.add(
                asset.object_id, asset.version, asset.start, asset.end
            )

    eligible, eligibility_metadata = _eligible_candidates(table)
    signed = handover_obj.signed
    depth = _history_depth(table)

    states: dict[tuple[tuple[Any, ...], ...], _SearchState] = {
        (): _SearchState(cost=0, history=(), path=())
    }

    failure: dict[str, Any] | None = None
    for index in range(table.segment_count):
        options = [signed[index]] if index in signed else list(eligible.get(index, ()))
        if not options:
            failure = {
                "seam": max(index - 1, 0),
                "segment": index,
                "reason": NO_CANDIDATE,
                "message": (
                    f"segment {table.segments[index]!r} has no eligible candidate"
                ),
            }
            break

        next_states: dict[tuple[tuple[Any, ...], ...], _SearchState] = {}
        for state in states.values():
            previous = state.history[-1] if state.history else None
            for candidate in options:
                if previous is not None:
                    reason = _connection_failure(previous, candidate, limit)
                    if reason is not None:
                        continue
                cost = state.cost
                if index not in signed:
                    cost += _incremental_cost(
                        candidate, state.history, receipts_obj
                    )
                new_history = (*state.history, candidate)[-depth:]
                key = _state_key(new_history)
                existing = next_states.get(key)
                if existing is None or cost < existing.cost:
                    next_states[key] = _SearchState(
                        cost=cost,
                        history=new_history,
                        path=(*state.path, candidate),
                    )
        if not next_states:
            diagnostics = _diagnose_failure(
                table, eligible, signed, limit
            )
            failure = diagnostics["failure"]
            break
        states = next_states

    if failure is not None or not states:
        diagnostics = _diagnose_failure(table, eligible, signed, limit)
        if failure is not None:
            diagnostics["failure"] = failure
        diagnostics.update(eligibility_metadata)
        return PurchasePlan(
            total_bytes=0,
            segments=[],
            receipts=receipts_obj,
            diagnostics=diagnostics,
        )

    best = min(
        states.values(),
        key=lambda state: (
            state.cost,
            tuple(candidate.label for candidate in state.path),
        ),
    )

    planned = _replay_plan(
        table=table,
        path=best.path,
        signed=signed,
        receipts=receipts_obj,
        limit=limit,
    )
    return planned


def _find_candidate_snapshot(
    table: PurchaseTable, signed: Candidate
) -> Candidate | None:
    for index in range(table.segment_count):
        for candidate in table.candidates_for(index):
            if (
                candidate.item_id == signed.item_id
                and candidate.revision == signed.revision
                and candidate.segment == signed.segment
                and (
                    signed.collection is None
                    or candidate.collection == signed.collection
                )
            ):
                return candidate
    return None


def _merge_signed_snapshot(signed: Candidate, snapshot: Candidate) -> Candidate:
    return Candidate(
        segment=signed.segment,
        collection=signed.collection,
        item_id=signed.item_id,
        revision=signed.revision,
        datetime=signed.datetime or snapshot.datetime,
        assets=signed.assets or snapshot.assets,
        left_control_band=signed.left_control_band or snapshot.left_control_band,
        right_control_band=signed.right_control_band or snapshot.right_control_band,
        left_evidence_verified=(
            signed.left_evidence_verified
            if signed.left_control_band is not None
            else snapshot.left_evidence_verified
        ),
        right_evidence_verified=(
            signed.right_evidence_verified
            if signed.right_control_band is not None
            else snapshot.right_evidence_verified
        ),
        left_evidence_version=(
            signed.left_evidence_version
            if signed.left_control_band is not None
            else snapshot.left_evidence_version
        ),
        right_evidence_version=(
            signed.right_evidence_version
            if signed.right_control_band is not None
            else snapshot.right_evidence_version
        ),
    )


def _replay_plan(
    *,
    table: PurchaseTable,
    path: Sequence[Candidate],
    signed: Mapping[int, Candidate],
    receipts: Receipts,
    limit: float | None,
) -> PurchasePlan:
    coverage: dict[tuple[str, Version], list[Interval]] = {
        key: list(intervals) for key, intervals in receipts.merged().items()
    }
    segments: list[PlannedSegment] = []
    purchases: dict[tuple[str, Version], list[Interval]] = defaultdict(list)
    total = 0

    for index, candidate in enumerate(path):
        is_signed = index in signed
        receipt_ranges: list[dict[str, Any]] = []
        covered_ranges: list[dict[str, Any]] = []
        new_ranges: list[dict[str, Any]] = []
        segment_bytes = 0

        for asset in candidate.assets:
            key = asset.key
            receipt_hit = _intersections(
                receipts.intervals(asset.object_id, asset.version),
                [(asset.start, asset.end)],
            )
            for start, end in receipt_hit:
                receipt_ranges.append(
                    {
                        "asset_key": asset.asset_key,
                        "object_id": asset.object_id,
                        "version": asset.version,
                        "range": [start, end],
                    }
                )
            covered_hit = _intersections(
                _merge_intervals(coverage.get(key, ())), [(asset.start, asset.end)]
            )
            for start, end in covered_hit:
                covered_ranges.append(
                    {
                        "asset_key": asset.asset_key,
                        "object_id": asset.object_id,
                        "version": asset.version,
                        "range": [start, end],
                    }
                )

        if is_signed:
            for asset in candidate.assets:
                coverage.setdefault(asset.key, []).append(asset.interval)
        else:
            grouped = candidate.asset_groups()
            for key, ranges in grouped.items():
                object_id, version = key
                existing = _merge_intervals(coverage.get(key, ()))
                missing = _difference(ranges, existing)
                for start, end in missing:
                    purchases[key].append((start, end))
                    new_ranges.append(
                        {
                            "asset_key": next(
                                (
                                    asset.asset_key
                                    for asset in candidate.assets
                                    if asset.key == key
                                ),
                                "",
                            ),
                            "object_id": object_id,
                            "version": version,
                            "range": [start, end],
                        }
                    )
                    segment_bytes += end - start
                coverage.setdefault(key, []).extend(ranges)
            total += segment_bytes

        connected_from = None
        if index > 0:
            previous = path[index - 1]
            connected_from = _connection_details(previous, candidate, limit)
        segments.append(
            PlannedSegment(
                index=index,
                segment_id=table.segments[index],
                signed=is_signed,
                candidate=candidate,
                connected_from=connected_from,
                receipt_ranges=receipt_ranges,
                covered_ranges=covered_ranges,
                new_purchase_ranges=new_ranges,
                new_bytes=segment_bytes,
            )
        )

    purchase_list = [
        {
            "object_id": object_id,
            "version": version,
            "ranges": [[start, end] for start, end in _merge_intervals(intervals)],
            "bytes": _interval_length(intervals),
        }
        for (object_id, version), intervals in sorted(
            purchases.items(), key=lambda item: (item[0][0], str(item[0][1]))
        )
    ]

    return PurchasePlan(
        total_bytes=total,
        segments=segments,
        receipts=receipts,
        purchases=purchase_list,
    )


# Friendly aliases used by callers that describe the workflow differently.
continue_procurement = plan_procurement
plan_purchase = plan_procurement
continue_purchase = plan_procurement


class ProcurementPlanner:
    """Convenience wrapper around :func:`plan_procurement`."""

    def __init__(
        self,
        table: PurchaseTable | Mapping[str, Any] | str | Path,
        *,
        max_time_difference: float | str | None = None,
    ) -> None:
        if isinstance(table, PurchaseTable):
            self.table = table
        else:
            self.table = PurchaseTable.from_json(table)
        self.max_time_difference = max_time_difference

    def plan(
        self,
        handover: Handover | Mapping[str, Any] | str | Path | None = None,
        *,
        receipts: Receipts | Mapping[str, Any] | str | Path | None = None,
        signed_segments: Sequence[Mapping[str, Any]] | None = None,
    ) -> PurchasePlan:
        return plan_procurement(
            self.table,
            handover,
            receipts=receipts,
            signed_segments=signed_segments,
            max_time_difference=self.max_time_difference,
        )

    def continue_order(
        self,
        handover: Handover | Mapping[str, Any] | str | Path,
        *,
        receipts: Receipts | Mapping[str, Any] | str | Path | None = None,
    ) -> PurchasePlan:
        return self.plan(handover, receipts=receipts)


__all__ = [
    "AssetRequirement",
    "Candidate",
    "Handover",
    "ProcurementError",
    "ProcurementPlanner",
    "PurchasePlan",
    "PurchaseTable",
    "Receipts",
    "continue_procurement",
    "continue_purchase",
    "plan_procurement",
    "plan_purchase",
]
