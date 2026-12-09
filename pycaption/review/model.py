"""Data model for SCC review windows (审阅窗口 / 审阅本).

The model is intentionally format-agnostic on the wire: every time is an
integer number of microseconds on the program timebase, every visual line
carries its CEA-608 screen coordinates and style runs, and every piece of
text carries the track/reel/file/SCC-line it came from.

The same :class:`ReviewWindow` that the engine produces can be serialized to
JSON and read back with :func:`read_review_window`, so a saved window is a
reopenable artifact rather than a one-off report.
"""

from __future__ import annotations

import json

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .timeutils import format_clock, format_timecode, parse_time


SCHEMA_VERSION = "pycaption.review-window/1"

# Segment verdicts -----------------------------------------------------------------

CONTENT = "content"
"""Authoritative track has visible captions for the atom."""

ACTIVE_CLEAR = "active_clear"
"""Authoritative track explicitly erased the displayed memory (EDM) and the
clear is still inside its proven coverage with no later display event."""

MISSING_MATERIAL = "missing_material"
"""No confirmed coverage / unconfirmed receipt for the atom; the review book
cannot establish what was actually on screen."""

NO_COVERAGE = "no_coverage"
"""Alias-ish reason code used inside ``missing_material`` details."""

VERDICTS = (CONTENT, ACTIVE_CLEAR, MISSING_MATERIAL)

ROLE_REVIEW = "review"
ROLE_ORIGINAL = "original"


# Small value objects --------------------------------------------------------------


@dataclass(frozen=True)
class TimeRange:
    """Closed-open interval ``[start_us, end_us)``."""

    start_us: int
    end_us: int

    def __post_init__(self) -> None:
        if self.end_us < self.start_us:
            raise ValueError(
                f"Invalid time range: start={self.start_us} end={self.end_us}"
            )

    @property
    def duration_us(self) -> int:
        return self.end_us - self.start_us

    def contains(self, t_us: int) -> bool:
        return self.start_us <= t_us < self.end_us

    def overlaps(self, other: TimeRange) -> bool:
        return self.start_us < other.end_us and other.start_us < self.end_us

    def intersection(self, other: TimeRange) -> TimeRange | None:
        start = max(self.start_us, other.start_us)
        end = min(self.end_us, other.end_us)
        if start >= end:
            return None
        return TimeRange(start, end)

    def clamp(self, other: TimeRange) -> TimeRange | None:
        return self.intersection(other)

    def to_dict(self) -> dict[str, int]:
        return {"start_us": self.start_us, "end_us": self.end_us}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | TimeRange) -> TimeRange:
        if isinstance(data, TimeRange):
            return data
        if "start_us" in data or "end_us" in data:
            return cls(int(data["start_us"]), int(data["end_us"]))
        return cls(parse_time(data["start"]), parse_time(data["end"]))

    def label(self) -> str:
        return f"{format_clock(self.start_us)}–{format_clock(self.end_us)}"


@dataclass(frozen=True)
class CoverageInterval:
    """A *proven* coverage interval of one track, in program time.

    ``confirmed=False`` marks a fragment whose delivery/receipt was not
    confirmed (没有确认收齐); parsed SCC events inside it are kept as
    candidates but never become authoritative review content.
    """

    start_us: int
    end_us: int
    confirmed: bool = True
    receipt: str = "confirmed"
    note: str | None = None

    @property
    def range(self) -> TimeRange:
        return TimeRange(self.start_us, self.end_us)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_us": self.start_us,
            "end_us": self.end_us,
            "confirmed": self.confirmed,
            "receipt": self.receipt,
            **({"note": self.note} if self.note else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageInterval:
        rng = TimeRange.from_dict(data)
        return cls(
            start_us=rng.start_us,
            end_us=rng.end_us,
            confirmed=bool(data.get("confirmed", True)),
            receipt=str(data.get("receipt", "confirmed")),
            note=data.get("note"),
        )


@dataclass(frozen=True)
class SourceRef:
    """Pointer back to the exact original-track material a line came from."""

    track_id: str
    reel_id: str | None = None
    path: str | None = None
    scc_line: int | None = None
    scc_lines: tuple[int, ...] = field(default_factory=tuple)
    timecode: str | None = None
    event_index: int | None = None
    local_time_us: int | None = None
    offset_us: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "reel_id": self.reel_id,
            "path": self.path,
            "scc_line": self.scc_line,
            "scc_lines": list(self.scc_lines),
            "timecode": self.timecode,
            "event_index": self.event_index,
            "local_time_us": self.local_time_us,
            "offset_us": self.offset_us,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceRef:
        return cls(
            track_id=data["track_id"],
            reel_id=data.get("reel_id"),
            path=data.get("path"),
            scc_line=data.get("scc_line"),
            scc_lines=tuple(data.get("scc_lines", ())),
            timecode=data.get("timecode"),
            event_index=data.get("event_index"),
            local_time_us=data.get("local_time_us"),
            offset_us=int(data.get("offset_us", 0)),
        )

    def short(self) -> str:
        parts = [self.track_id]
        if self.reel_id:
            parts.append(self.reel_id)
        if self.scc_line is not None:
            parts.append(f"L{self.scc_line}")
        if self.timecode:
            parts.append(self.timecode)
        return " · ".join(parts)


@dataclass(frozen=True)
class Style:
    """Visual style of a text run, as decoded from PAC / mid-row codes."""

    italic: bool = False
    underline: bool = False
    bold: bool = False
    color: str | None = None

    def is_plain(self) -> bool:
        return not (self.italic or self.underline or self.bold or self.color)

    def css(self) -> dict[str, str]:
        css: dict[str, str] = {}
        if self.italic:
            css["font-style"] = "italic"
        if self.underline:
            css["text-decoration"] = "underline"
        if self.bold:
            css["font-weight"] = "700"
        if self.color:
            css["color"] = _COLOR_CSS.get(self.color.lower(), self.color)
        return css

    def key(self) -> tuple:
        return (self.italic, self.underline, self.bold, self.color)

    def to_dict(self) -> dict[str, Any]:
        return {
            "italic": self.italic,
            "underline": self.underline,
            "bold": self.bold,
            **({"color": self.color} if self.color else {}),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Style:
        return cls(
            italic=bool(data.get("italic", False)),
            underline=bool(data.get("underline", False)),
            bold=bool(data.get("bold", False)),
            color=data.get("color"),
        )


_COLOR_CSS = {
    "white": "#f5f5f5",
    "green": "#39d353",
    "blue": "#58a6ff",
    "cyan": "#39c5cf",
    "red": "#ff6b6b",
    "yellow": "#f2cc60",
    "magenta": "#e377c2",
    "black": "#111111",
}


@dataclass(frozen=True)
class TextRun:
    text: str
    style: Style = field(default_factory=Style)

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "style": self.style.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TextRun:
        return cls(text=data["text"], style=Style.from_dict(data.get("style", {})))


@dataclass
class ReviewLine:
    """One visible screen row: actual text, CEA-608 position, style, origin."""

    row: int
    column: int
    text: str
    runs: list[TextRun] = field(default_factory=list)
    mode: str = "pop_on"
    source: SourceRef | None = None
    confirmation: str = "confirmed"  # confirmed | unconfirmed

    def plain_text(self) -> str:
        return self.text

    def trimmed_text(self) -> str:
        return self.text.strip(" \xa0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "column": self.column,
            "text": self.text,
            "runs": [run.to_dict() for run in self.runs],
            "mode": self.mode,
            "source": self.source.to_dict() if self.source else None,
            "confirmation": self.confirmation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewLine:
        return cls(
            row=int(data["row"]),
            column=int(data["column"]),
            text=data["text"],
            runs=[TextRun.from_dict(run) for run in data.get("runs", [])],
            mode=data.get("mode", "pop_on"),
            source=SourceRef.from_dict(data["source"]) if data.get("source") else None,
            confirmation=data.get("confirmation", "confirmed"),
        )


@dataclass
class ClearAudit:
    """Re-checkable record of one explicit screen clear (EDM).

    The clear is only valid while its time lies inside the track's proven
    coverage and no later display event has repopulated the screen.
    """

    track_id: str
    source: SourceRef
    clear_us: int
    valid_from_us: int
    valid_until_us: int | None
    next_display_us: int | None
    coverage_end_us: int | None
    coverage_confirmed: bool
    recheck: str = (
        "valid"  # valid | bounded_by_coverage | followed_by_display | outside_coverage
    )

    @property
    def validity_range(self) -> TimeRange | None:
        if self.valid_until_us is None or self.valid_until_us <= self.valid_from_us:
            return None
        return TimeRange(self.valid_from_us, self.valid_until_us)

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "source": self.source.to_dict(),
            "clear_us": self.clear_us,
            "clear_timecode": format_timecode(self.clear_us),
            "valid_from_us": self.valid_from_us,
            "valid_until_us": self.valid_until_us,
            "next_display_us": self.next_display_us,
            "coverage_end_us": self.coverage_end_us,
            "coverage_confirmed": self.coverage_confirmed,
            "recheck": self.recheck,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClearAudit:
        return cls(
            track_id=data["track_id"],
            source=SourceRef.from_dict(data["source"]),
            clear_us=int(data["clear_us"]),
            valid_from_us=int(data["valid_from_us"]),
            valid_until_us=data.get("valid_until_us"),
            next_display_us=data.get("next_display_us"),
            coverage_end_us=data.get("coverage_end_us"),
            coverage_confirmed=bool(data.get("coverage_confirmed", True)),
            recheck=data.get("recheck", "valid"),
        )


@dataclass
class TrackState:
    """Per-track reconstructed state for one segment atom (audit trail)."""

    track_id: str
    priority: int
    role: str
    coverage_status: str  # confirmed | unconfirmed | absent
    screen_state: str  # content | cleared | empty
    lines: list[ReviewLine] = field(default_factory=list)
    clear: ClearAudit | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "priority": self.priority,
            "role": self.role,
            "coverage_status": self.coverage_status,
            "screen_state": self.screen_state,
            "lines": [line.to_dict() for line in self.lines],
            "clear": self.clear.to_dict() if self.clear else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackState:
        return cls(
            track_id=data["track_id"],
            priority=int(data.get("priority", 0)),
            role=data.get("role", ROLE_REVIEW),
            coverage_status=data.get("coverage_status", "absent"),
            screen_state=data.get("screen_state", "empty"),
            lines=[ReviewLine.from_dict(line) for line in data.get("lines", [])],
            clear=ClearAudit.from_dict(data["clear"]) if data.get("clear") else None,
        )


@dataclass
class WindowSegment:
    """One atomic interval of a review window with its verdict and evidence."""

    start_us: int
    end_us: int
    verdict: str
    authoritative_track_id: str | None = None
    lines: list[ReviewLine] = field(default_factory=list)
    clear: ClearAudit | None = None
    reason: str = ""
    track_states: list[TrackState] = field(default_factory=list)
    segment_id: str | None = None

    @property
    def range(self) -> TimeRange:
        return TimeRange(self.start_us, self.end_us)

    def authoritative_lines(self) -> list[ReviewLine]:
        return self.lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "start_us": self.start_us,
            "end_us": self.end_us,
            "start_tc": format_timecode(self.start_us),
            "end_tc": format_timecode(self.end_us),
            "verdict": self.verdict,
            "authoritative_track_id": self.authoritative_track_id,
            "reason": self.reason,
            "lines": [line.to_dict() for line in self.lines],
            "clear": self.clear.to_dict() if self.clear else None,
            "track_states": [state.to_dict() for state in self.track_states],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WindowSegment:
        return cls(
            start_us=int(data["start_us"]),
            end_us=int(data["end_us"]),
            verdict=data["verdict"],
            authoritative_track_id=data.get("authoritative_track_id"),
            lines=[ReviewLine.from_dict(line) for line in data.get("lines", [])],
            clear=ClearAudit.from_dict(data["clear"]) if data.get("clear") else None,
            reason=data.get("reason", ""),
            track_states=[
                TrackState.from_dict(s) for s in data.get("track_states", [])
            ],
            segment_id=data.get("segment_id"),
        )


@dataclass
class ReviewClip:
    """A readable-back actual cut clip: one authoritative content span."""

    clip_id: str
    track_id: str
    start_us: int
    end_us: int
    lines: list[ReviewLine]
    version: str = SCHEMA_VERSION

    def text(self) -> str:
        return "\n".join(line.trimmed_text() for line in self.lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "track_id": self.track_id,
            "start_us": self.start_us,
            "end_us": self.end_us,
            "start_tc": format_timecode(self.start_us),
            "end_tc": format_timecode(self.end_us),
            "text": self.text(),
            "lines": [line.to_dict() for line in self.lines],
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewClip:
        return cls(
            clip_id=data["clip_id"],
            track_id=data["track_id"],
            start_us=int(data["start_us"]),
            end_us=int(data["end_us"]),
            lines=[ReviewLine.from_dict(line) for line in data.get("lines", [])],
            version=data.get("version", SCHEMA_VERSION),
        )


@dataclass
class TextOccurrence:
    """A text match located on a concrete track and screen region.

    Two tracks carrying identical text in different screen regions produce
    two distinct occurrences; text alone never identifies the source.
    """

    text: str
    track_id: str
    reel_id: str | None
    row: int
    column: int
    start_us: int
    end_us: int
    source: SourceRef
    style: Style = field(default_factory=Style)
    confirmation: str = "confirmed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "track_id": self.track_id,
            "reel_id": self.reel_id,
            "row": self.row,
            "column": self.column,
            "start_us": self.start_us,
            "end_us": self.end_us,
            "source": self.source.to_dict(),
            "style": self.style.to_dict(),
            "confirmation": self.confirmation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TextOccurrence:
        return cls(
            text=data["text"],
            track_id=data["track_id"],
            reel_id=data.get("reel_id"),
            row=int(data["row"]),
            column=int(data["column"]),
            start_us=int(data["start_us"]),
            end_us=int(data["end_us"]),
            source=SourceRef.from_dict(data["source"]),
            style=Style.from_dict(data.get("style", {})),
            confirmation=data.get("confirmation", "confirmed"),
        )


@dataclass
class ReviewWindow:
    """The reopenable review result for one requested window."""

    manifest_id: str
    start_us: int
    end_us: int
    segments: list[WindowSegment] = field(default_factory=list)
    clips: list[ReviewClip] = field(default_factory=list)
    clear_audits: list[ClearAudit] = field(default_factory=list)
    occurrences: list[TextOccurrence] = field(default_factory=list)
    read_paths: list[str] = field(default_factory=list)
    offset_revision: dict[str, int] = field(default_factory=dict)
    title: str | None = None
    generated_at: str | None = None
    schema_version: str = SCHEMA_VERSION
    notes: list[str] = field(default_factory=list)

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema_version,
            "manifest_id": self.manifest_id,
            "title": self.title,
            "generated_at": self.generated_at,
            "window": {
                "start_us": self.start_us,
                "end_us": self.end_us,
                "start_tc": format_timecode(self.start_us),
                "end_tc": format_timecode(self.end_us),
            },
            "offset_revision": self.offset_revision,
            "read_paths": self.read_paths,
            "notes": self.notes,
            "segments": [segment.to_dict() for segment in self.segments],
            "clips": [clip.to_dict() for clip in self.clips],
            "clear_audits": [audit.to_dict() for audit in self.clear_audits],
            "occurrences": [occ.to_dict() for occ in self.occurrences],
        }

    def to_json(self, indent: int = 2, ensure_ascii: bool = False) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=ensure_ascii)

    def save_json(self, path: str | Path) -> Path:
        path = Path(path)
        path.write_text(self.to_json(), encoding="utf-8")
        return path

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewWindow:
        window = data.get("window", data)
        return cls(
            manifest_id=data.get("manifest_id", ""),
            start_us=int(window["start_us"]),
            end_us=int(window["end_us"]),
            segments=[WindowSegment.from_dict(s) for s in data.get("segments", [])],
            clips=[ReviewClip.from_dict(c) for c in data.get("clips", [])],
            clear_audits=[
                ClearAudit.from_dict(c) for c in data.get("clear_audits", [])
            ],
            occurrences=[
                TextOccurrence.from_dict(o) for o in data.get("occurrences", [])
            ],
            read_paths=list(data.get("read_paths", [])),
            offset_revision={
                k: int(v) for k, v in data.get("offset_revision", {}).items()
            },
            title=data.get("title"),
            generated_at=data.get("generated_at"),
            schema_version=data.get("schema", SCHEMA_VERSION),
            notes=list(data.get("notes", [])),
        )

    @classmethod
    def load_json(cls, path: str | Path) -> ReviewWindow:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    # -- convenience views ---------------------------------------------------

    def verdict_counts(self) -> dict[str, int]:
        counts = {CONTENT: 0, ACTIVE_CLEAR: 0, MISSING_MATERIAL: 0}
        for segment in self.segments:
            counts[segment.verdict] = counts.get(segment.verdict, 0) + 1
        return counts

    def authoritative_lines(self) -> list[ReviewLine]:
        lines: list[ReviewLine] = []
        for segment in self.segments:
            if segment.verdict == CONTENT:
                lines.extend(segment.lines)
        return lines

    def iter_clip_texts(self) -> Iterable[tuple[ReviewClip, str]]:
        for clip in self.clips:
            yield clip, clip.text()


def read_review_window(path: str | Path) -> ReviewWindow:
    """Read back a saved ``review-window.json`` into the full model."""
    return ReviewWindow.load_json(path)
