"""Review-window assembly engine (审阅本).

The engine takes an :class:`~pycaption.review.manifest.Manifest` (the inbound
delivery list with proven coverage, reels and offsets) and answers a window
request ``[start_us, end_us]`` in program time:

1. select only the reels whose proven coverage intersects the request -- a
   very narrow intersection never opens later unrelated reels;
2. replay each selected SCC reel to reconstruct the exact visible screen at
   every boundary (including the line genuinely visible at a mid-roll
   start);
3. partition the request at every coverage edge and display-state change,
   apply per-track offsets only when mapping those boundaries;
4. resolve each atom by track priority and proven coverage, producing one of
   ``content`` / ``active_clear`` / ``missing_material`` results with full
   provenance and a re-checkable clear validity;
5. coalesce the atoms into readable segments and read-back clips.

Window tiling and stitching are deterministic: windows that partition one
segment stitch back to the same full-segment result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .manifest import Manifest, TrackSpec
from .model import (
    ACTIVE_CLEAR,
    CONTENT,
    MISSING_MATERIAL,
    ClearAudit,
    ReviewClip,
    ReviewLine,
    ReviewWindow,
    SourceRef,
    Style,
    TextOccurrence,
    TimeRange,
    TrackState,
    WindowSegment,
)
from .replay import TrackReplay
from .scc_scan import scan_scc_content
from .timeutils import parse_time


class FileSource(Protocol):
    def read_text(self, path: str) -> str: ...


class LocalFileSource:
    """Reads manifest-relative paths from a base directory and records opens."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self.base_dir = Path(base_dir).resolve() if base_dir else None
        self.opened_paths: list[str] = []

    def resolve(self, path: str | Path) -> Path:
        candidate = Path(path)
        if candidate.is_absolute() or self.base_dir is None:
            return candidate
        return self.base_dir / candidate

    def read_text(self, path: str) -> str:
        resolved = self.resolve(path)
        self.opened_paths.append(str(resolved))
        return resolved.read_text(encoding="utf-8-sig")


def _coerce_time(value: int | str | None, default: int | None = None) -> int:
    if value is None:
        if default is None:
            raise ValueError("A time is required")
        return default
    if isinstance(value, int):
        return value
    return parse_time(value)


def _line_signature(line: ReviewLine) -> tuple:
    return (
        line.row,
        line.column,
        line.text,
        tuple(run.style.key() for run in line.runs),
    )


def _lines_signature(lines: list[ReviewLine]) -> tuple:
    return tuple(_line_signature(line) for line in lines)


@dataclass
class _AtomEvaluation:
    start_us: int
    end_us: int
    segment: WindowSegment


class ReviewBook:
    """Loads manifest tracks/reels on demand and builds review windows."""

    def __init__(
        self,
        manifest: Manifest,
        file_source: FileSource | None = None,
        include_original: bool = False,
    ) -> None:
        self.manifest = manifest
        self.file_source = file_source or LocalFileSource(manifest.base_dir)
        self.include_original = include_original
        self._replay_cache: dict[tuple[str, str], TrackReplay] = {}
        self._engine_read_paths: list[str] = []

    # -- loading -------------------------------------------------------------

    @classmethod
    def load(
        cls,
        manifest_path: str | Path,
        include_original: bool = False,
        file_source: FileSource | None = None,
    ) -> ReviewBook:
        manifest = Manifest.load(manifest_path)
        source = file_source or LocalFileSource(Path(manifest_path).parent)
        return cls(manifest, file_source=source, include_original=include_original)

    @property
    def read_paths(self) -> list[str]:
        paths = list(getattr(self.file_source, "opened_paths", []))
        for path in self._engine_read_paths:
            if path not in paths:
                paths.append(path)
        return paths

    def effective_offset(
        self, track: TrackSpec, reel=None, overrides: dict[str, int] | None = None
    ) -> int:
        if overrides and track.track_id in overrides:
            return int(overrides[track.track_id])
        return track.offset_for(reel)

    def _replay(self, track: TrackSpec, reel) -> TrackReplay:
        key = (track.track_id, reel.reel_id)
        cached = self._replay_cache.get(key)
        if cached is not None:
            return cached
        content = self.file_source.read_text(reel.path)
        resolved = str(
            getattr(self.file_source, "resolve", lambda p: Path(p))(reel.path)
        )
        if resolved not in self._engine_read_paths:
            self._engine_read_paths.append(resolved)
        stream = scan_scc_content(content, source=reel.path)
        replay = TrackReplay(
            stream,
            track_id=track.track_id,
            reel_id=reel.reel_id,
            path=reel.path,
            offset_us=0,
        )
        self._replay_cache[key] = replay
        return replay

    # -- public query API ----------------------------------------------------

    def build_window(  # noqa: C901
        self,
        start_us: int | str | None = None,
        end_us: int | str | None = None,
        offset_overrides: dict[str, int] | None = None,
        title: str | None = None,
        include_occurrences: bool = True,
    ) -> ReviewWindow:
        full = self.manifest.full_range()
        start = _coerce_time(start_us, full.start_us if full else 0)
        end = _coerce_time(end_us, full.end_us if full else start + 1_000_000)
        if end <= start:
            raise ValueError(f"Window end must be after start: [{start}, {end})")
        window_range = TimeRange(start, end)

        tracks = self.manifest.review_tracks(include_original=self.include_original)

        # Select and scan only reels intersecting the request.
        loaded: dict[str, list[tuple[TrackSpec, Any, TrackReplay, int]]] = {}
        bounds = {start, end}
        offset_revision: dict[str, int] = {}

        for track in tracks:
            eff_track_offset = self.effective_offset(track, None, offset_overrides)
            offset_revision[track.track_id] = eff_track_offset
            track_entries = []
            for reel in track.reels_intersecting(window_range):
                eff_offset = self.effective_offset(track, reel, offset_overrides)
                offset_revision[track.track_id] = eff_offset
                replay = self._replay(track, reel)
                track_entries.append((track, reel, replay, eff_offset))
                for span_start_local in replay.change_times_local():
                    boundary = span_start_local + eff_offset
                    if start < boundary < end:
                        bounds.add(boundary)
                for raw_clear in replay.clears:
                    boundary = raw_clear.time_us + eff_offset
                    if start < boundary < end:
                        bounds.add(boundary)
            loaded[track.track_id] = track_entries

            for interval in track.coverage:
                if interval.range.overlaps(window_range):
                    if start < interval.start_us < end:
                        bounds.add(interval.start_us)
                    if start < interval.end_us < end:
                        bounds.add(interval.end_us)

        ordered_bounds = sorted(bounds)
        atoms: list[tuple[int, int]] = [
            (left, right)
            for left, right in zip(ordered_bounds, ordered_bounds[1:])
            if right > left
        ]

        segments: list[WindowSegment] = []
        for atom_start, atom_end in atoms:
            segments.append(
                self._classify_atom(
                    atom_start=atom_start,
                    atom_end=atom_end,
                    tracks=tracks,
                    loaded=loaded,
                    window_range=window_range,
                )
            )

        coalesced = coalesce_segments(segments)
        clips = self._build_clips(coalesced)
        clear_audits = self._collect_clear_audits(coalesced)
        occurrences = (
            self.collect_occurrences(start, end) if include_occurrences else []
        )

        return ReviewWindow(
            manifest_id=self.manifest.manifest_id,
            start_us=start,
            end_us=end,
            segments=coalesced,
            clips=clips,
            clear_audits=clear_audits,
            occurrences=occurrences,
            read_paths=self.read_paths,
            offset_revision=offset_revision,
            title=title or self.manifest.title,
            generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def build_segment(
        self,
        start_us: int | str,
        end_us: int | str,
        tile_us: int | None = None,
        offset_overrides: dict[str, int] | None = None,
    ) -> ReviewWindow:
        """Build a full segment as tiles and stitch them into one version.

        With ``tile_us`` the segment is partitioned into fixed windows; the
        stitched result is canonically equal to one direct full build.
        """
        start = _coerce_time(start_us)
        end = _coerce_time(end_us)
        if not tile_us or tile_us <= 0:
            return self.build_window(start, end, offset_overrides=offset_overrides)
        windows: list[ReviewWindow] = []
        cursor = start
        tile = int(tile_us)
        while cursor < end:
            tile_end = min(cursor + tile, end)
            windows.append(
                self.build_window(cursor, tile_end, offset_overrides=offset_overrides)
            )
            cursor = tile_end
        return stitch_windows(windows)

    def find_text(
        self,
        text: str,
        start_us: int | str | None = None,
        end_us: int | str | None = None,
        match: str = "contains",
    ) -> list[TextOccurrence]:
        """Locate text on concrete tracks/regions.

        Identical text on two tracks (or two regions) yields separate
        :class:`TextOccurrence` values carrying the actual source track.
        """
        full = self.manifest.full_range()
        start = _coerce_time(start_us, full.start_us if full else 0)
        end = _coerce_time(end_us, full.end_us if full else start + 1_000_000)
        window_range = TimeRange(start, end)
        needle = text.strip()
        results: list[TextOccurrence] = []

        for track in self.manifest.review_tracks(
            include_original=self.include_original
        ):
            for reel in track.all_reels():
                if reel.coverage is not None and not reel.coverage.overlaps(
                    window_range
                ):
                    continue
                replay = self._replay(track, reel)
                eff_offset = self.effective_offset(track, reel)
                for span in replay.spans:
                    if span.screen_state != "content" or not span.lines:
                        continue
                    span_start_p = span.start_us + eff_offset
                    span_end_p = (
                        None if span.end_us is None else span.end_us + eff_offset
                    )
                    clip_start = max(span_start_p, start)
                    clip_end = min(span_end_p or end, end)
                    if clip_end <= clip_start:
                        continue
                    for line in span.lines:
                        haystack = line.trimmed_text()
                        hit = (
                            haystack == needle
                            if match == "exact"
                            else needle in haystack
                        )
                        if not hit:
                            continue
                        source = self._stamp_source(
                            line.source, track, reel, eff_offset
                        )
                        results.append(
                            TextOccurrence(
                                text=line.text,
                                track_id=track.track_id,
                                reel_id=reel.reel_id,
                                row=line.row,
                                column=line.column,
                                start_us=clip_start,
                                end_us=clip_end,
                                source=source,
                                style=line.runs[0].style if line.runs else Style(),
                                confirmation=line.confirmation,
                            )
                        )
        results.sort(key=lambda occ: (occ.start_us, occ.track_id, occ.row, occ.column))
        return results

    def collect_occurrences(self, start_us: int, end_us: int) -> list[TextOccurrence]:
        """All distinct line occurrences visible in ``[start, end)``."""
        window_range = TimeRange(start_us, end_us)
        seen: set[tuple] = set()
        occurrences: list[TextOccurrence] = []
        for track in self.manifest.review_tracks(
            include_original=self.include_original
        ):
            for reel in track.reels_intersecting(window_range):
                replay = self._replay(track, reel)
                eff_offset = self.effective_offset(track, reel)
                for span in replay.spans:
                    if span.screen_state != "content" or not span.lines:
                        continue
                    span_start_p = span.start_us + eff_offset
                    span_end_p = (
                        None if span.end_us is None else span.end_us + eff_offset
                    )
                    clip_start = max(span_start_p, start_us)
                    clip_end = min(span_end_p or end_us, end_us)
                    if clip_end <= clip_start:
                        continue
                    for line in span.lines:
                        if not line.trimmed_text():
                            continue
                        key = (
                            track.track_id,
                            reel.reel_id,
                            line.row,
                            line.column,
                            line.text,
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        occurrences.append(
                            TextOccurrence(
                                text=line.text,
                                track_id=track.track_id,
                                reel_id=reel.reel_id,
                                row=line.row,
                                column=line.column,
                                start_us=clip_start,
                                end_us=clip_end,
                                source=self._stamp_source(
                                    line.source, track, reel, eff_offset
                                ),
                                style=line.runs[0].style if line.runs else Style(),
                                confirmation=line.confirmation,
                            )
                        )
        occurrences.sort(key=lambda occ: (occ.start_us, occ.track_id, occ.row))
        return occurrences

    # -- classification ------------------------------------------------------

    def _classify_atom(  # noqa: C901
        self,
        atom_start: int,
        atom_end: int,
        tracks: list[TrackSpec],
        loaded: dict[str, list[tuple[TrackSpec, Any, TrackReplay, int]]],
        window_range: TimeRange,
    ) -> WindowSegment:
        mid = (atom_start + atom_end) // 2
        track_states: list[TrackState] = []
        evaluated: list[
            tuple[TrackSpec, TrackState, ClearAudit | None, list[ReviewLine]]
        ] = []

        for track in tracks:
            status = track.coverage_status_at(mid)
            entries = loaded.get(track.track_id, [])
            state_lines: list[ReviewLine] = []
            snapshot_state = "empty"
            active_clear: ClearAudit | None = None

            if status != "absent":
                covering = [
                    entry
                    for entry in entries
                    if entry[1].coverage is None or entry[1].coverage.contains(mid)
                ] or entries
                for _track, reel, replay, eff_offset in covering:
                    snapshot = replay.state_at_local(atom_start - eff_offset)
                    snapshot_state = snapshot.screen_state
                    for line in snapshot.lines:
                        cloned = _clone_line(line)
                        cloned.confirmation = (
                            "confirmed" if status == "confirmed" else "unconfirmed"
                        )
                        cloned.source = self._stamp_source(
                            line.source, track, reel, eff_offset
                        )
                        state_lines.append(cloned)
                    if snapshot.screen_state == "cleared":
                        active_clear = self._build_clear_audit(
                            track, reel, replay, eff_offset, atom_start, status
                        )

            track_state = TrackState(
                track_id=track.track_id,
                priority=track.priority,
                role=track.role,
                coverage_status=status,
                screen_state=snapshot_state if status != "absent" else "empty",
                lines=state_lines,
                clear=active_clear,
            )
            track_states.append(track_state)
            if status != "absent":
                evaluated.append((track, track_state, active_clear, state_lines))

        if not evaluated:
            return WindowSegment(
                start_us=atom_start,
                end_us=atom_end,
                verdict=MISSING_MATERIAL,
                authoritative_track_id=None,
                reason=(
                    "no_coverage: no manifest track proves coverage for this interval"
                ),
                track_states=track_states,
            )

        authoritative = max(
            evaluated, key=lambda item: (item[0].priority, item[0].track_id)
        )
        track, track_state, clear_audit, lines = authoritative

        if track.coverage_status_at(mid) == "unconfirmed":
            return WindowSegment(
                start_us=atom_start,
                end_us=atom_end,
                verdict=MISSING_MATERIAL,
                authoritative_track_id=track.track_id,
                reason=(
                    "receipt_unconfirmed: the authoritative track's fragment was "
                    "not confirmed collected (没有确认收齐)"
                ),
                track_states=track_states,
            )

        if track_state.screen_state == "cleared" and clear_audit is not None:
            return WindowSegment(
                start_us=atom_start,
                end_us=atom_end,
                verdict=ACTIVE_CLEAR,
                authoritative_track_id=track.track_id,
                clear=clear_audit,
                reason=self._clear_reason(clear_audit),
                track_states=track_states,
            )

        if lines:
            return WindowSegment(
                start_us=atom_start,
                end_us=atom_end,
                verdict=CONTENT,
                authoritative_track_id=track.track_id,
                lines=lines,
                reason="",
                track_states=track_states,
            )

        return WindowSegment(
            start_us=atom_start,
            end_us=atom_end,
            verdict=CONTENT,
            authoritative_track_id=track.track_id,
            lines=[],
            reason="covered_but_no_visible_caption",
            track_states=track_states,
        )

    def _build_clear_audit(
        self,
        track: TrackSpec,
        reel,
        replay: TrackReplay,
        eff_offset: int,
        atom_start_program: int,
        coverage_status: str,
    ) -> ClearAudit | None:
        atom_start_local = atom_start_program - eff_offset
        active_clear = None
        for raw_clear in replay.clears:
            if raw_clear.time_us <= atom_start_local:
                active_clear = raw_clear
            else:
                break
        if active_clear is None:
            return None

        clear_program = active_clear.time_us + eff_offset
        next_display_local = replay.next_display_after_clear(active_clear.time_us)
        next_display_program = (
            None if next_display_local is None else next_display_local + eff_offset
        )

        covering = [
            interval
            for interval in track.coverage
            if interval.range.contains(clear_program)
        ]
        coverage_end = covering[0].end_us if covering else None
        coverage_confirmed = bool(covering and covering[0].confirmed)

        validity_end = (
            min(
                value
                for value in (next_display_program, coverage_end)
                if value is not None
            )
            if (next_display_program is not None or coverage_end is not None)
            else None
        )

        if not covering or not coverage_confirmed:
            recheck = "outside_coverage" if not covering else "unconfirmed_coverage"
        elif next_display_program is not None and (
            coverage_end is None or next_display_program < coverage_end
        ):
            recheck = "followed_by_display"
        elif coverage_end is not None and (
            next_display_program is None or coverage_end <= next_display_program
        ):
            recheck = "bounded_by_coverage"
        else:
            recheck = "valid"

        source = self._stamp_source(active_clear.source, track, reel, eff_offset)
        return ClearAudit(
            track_id=track.track_id,
            source=source,
            clear_us=clear_program,
            valid_from_us=clear_program,
            valid_until_us=validity_end,
            next_display_us=next_display_program,
            coverage_end_us=coverage_end,
            coverage_confirmed=coverage_confirmed,
            recheck=recheck,
        )

    @staticmethod
    def _clear_reason(audit: ClearAudit) -> str:
        labels = {
            "valid": "explicit EDM clear, still valid within proven coverage",
            "bounded_by_coverage": (
                "explicit EDM clear; validity ends at the track's proven coverage end"
            ),
            "followed_by_display": (
                "explicit EDM clear; a later display event repopulates the screen"
            ),
            "outside_coverage": (
                "EDM clear lies outside the manifest's proven coverage"
            ),
            "unconfirmed_coverage": (
                "EDM clear lies in an unconfirmed coverage fragment"
            ),
        }
        return labels.get(audit.recheck, "explicit EDM clear")

    @staticmethod
    def _stamp_source(
        source: SourceRef | None,
        track: TrackSpec,
        reel,
        eff_offset: int,
    ) -> SourceRef:
        if source is None:
            return SourceRef(
                track_id=track.track_id,
                reel_id=getattr(reel, "reel_id", None),
                path=getattr(reel, "path", None),
                offset_us=eff_offset,
            )
        return SourceRef(
            track_id=track.track_id,
            reel_id=source.reel_id or getattr(reel, "reel_id", None),
            path=source.path or getattr(reel, "path", None),
            scc_line=source.scc_line,
            scc_lines=source.scc_lines,
            timecode=source.timecode,
            event_index=source.event_index,
            local_time_us=source.local_time_us,
            offset_us=eff_offset,
        )

    def _build_clips(self, segments: list[WindowSegment]) -> list[ReviewClip]:
        clips: list[ReviewClip] = []
        clip_index = 0
        for segment in segments:
            if segment.verdict != CONTENT or not segment.lines:
                continue
            clip_index += 1
            clips.append(
                ReviewClip(
                    clip_id=f"clip-{clip_index:03d}",
                    track_id=segment.authoritative_track_id or "unknown",
                    start_us=segment.start_us,
                    end_us=segment.end_us,
                    lines=[_clone_line(line) for line in segment.lines],
                )
            )
        return clips

    def _collect_clear_audits(self, segments: list[WindowSegment]) -> list[ClearAudit]:
        audits: list[ClearAudit] = []
        seen: set[tuple] = set()
        for segment in segments:
            if segment.clear is None:
                continue
            key = (
                segment.clear.track_id,
                segment.clear.clear_us,
                segment.clear.source.event_index,
            )
            if key in seen:
                continue
            seen.add(key)
            audits.append(segment.clear)
        for segment in segments:
            for state in segment.track_states:
                if state.clear is not None:
                    key = (
                        state.clear.track_id,
                        state.clear.clear_us,
                        state.clear.source.event_index,
                    )
                    if key not in seen:
                        seen.add(key)
                        audits.append(state.clear)
        audits.sort(key=lambda audit: audit.clear_us)
        return audits


# Coalescing and stitching -----------------------------------------------------------


def _clear_fingerprint(clear: ClearAudit | None) -> tuple:
    if clear is None:
        return ()
    return (
        clear.track_id,
        clear.clear_us,
        clear.valid_until_us,
        clear.next_display_us,
        clear.recheck,
        clear.source.event_index,
    )


def _track_state_fingerprint(state: TrackState) -> tuple:
    return (
        state.track_id,
        state.priority,
        state.role,
        state.coverage_status,
        state.screen_state,
        _lines_signature(state.lines),
        _clear_fingerprint(state.clear),
    )


def _segment_group_key(segment: WindowSegment) -> tuple:
    # The full evidence fingerprint: adjacent atoms merge only when the
    # verdict, authoritative lines AND every track's reconstructed state are
    # unchanged.  This keeps offset-driven intersection boundaries and
    # mid-roll state steps visible in the coalesced window.
    return (
        segment.verdict,
        segment.authoritative_track_id,
        segment.reason,
        _lines_signature(segment.lines),
        _clear_fingerprint(segment.clear),
        tuple(_track_state_fingerprint(state) for state in segment.track_states),
    )


def coalesce_segments(segments: list[WindowSegment]) -> list[WindowSegment]:
    """Merge adjacent atoms with identical classification and visible state."""
    coalesced: list[WindowSegment] = []
    for segment in segments:
        if coalesced and coalesced[-1].end_us == segment.start_us:
            previous = coalesced[-1]
            if _segment_group_key(previous) == _segment_group_key(segment):
                previous.end_us = segment.end_us
                # Keep the first segment's evidence (state at group start,
                # which is the exact window-start snapshot when applicable).
                continue
        segment.segment_id = f"seg-{len(coalesced) + 1:03d}"
        coalesced.append(segment)
    for index, segment in enumerate(coalesced, start=1):
        segment.segment_id = f"seg-{index:03d}"
    return coalesced


def stitch_windows(windows: list[ReviewWindow]) -> ReviewWindow:
    """Concatenate tiled windows into one full-segment review window.

    Adjacent tiles are re-coalesced so the stitched partition matches a
    single direct build over the same full range.
    """
    if not windows:
        raise ValueError("Cannot stitch an empty list of windows")
    ordered = sorted(windows, key=lambda window: (window.start_us, window.end_us))
    start = ordered[0].start_us
    end = ordered[-1].end_us
    segments = coalesce_segments(
        [segment for window in ordered for segment in window.segments]
    )
    book_like_clips = _clips_from_segments(segments)
    audits: list[ClearAudit] = []
    seen_audits: set[tuple] = set()
    occurrences: list[TextOccurrence] = []
    seen_occ: set[tuple] = set()
    read_paths: list[str] = []
    offset_revision: dict[str, int] = {}
    for window in ordered:
        for audit in window.clear_audits:
            key = (audit.track_id, audit.clear_us, audit.source.event_index)
            if key not in seen_audits:
                seen_audits.add(key)
                audits.append(audit)
        for occurrence in window.occurrences:
            key = (
                occurrence.track_id,
                occurrence.reel_id,
                occurrence.row,
                occurrence.column,
                occurrence.text,
            )
            if key not in seen_occ:
                seen_occ.add(key)
                occurrences.append(occurrence)
        for path in window.read_paths:
            if path not in read_paths:
                read_paths.append(path)
        offset_revision.update(window.offset_revision)

    return ReviewWindow(
        manifest_id=ordered[0].manifest_id,
        start_us=start,
        end_us=end,
        segments=segments,
        clips=book_like_clips,
        clear_audits=sorted(audits, key=lambda audit: audit.clear_us),
        occurrences=sorted(
            occurrences, key=lambda occ: (occ.start_us, occ.track_id, occ.row)
        ),
        read_paths=read_paths,
        offset_revision=offset_revision,
        title=ordered[0].title,
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        notes=[f"stitched from {len(ordered)} windows"],
    )


def _clips_from_segments(segments: list[WindowSegment]) -> list[ReviewClip]:
    clips: list[ReviewClip] = []
    for index, segment in enumerate(segments, start=1):
        if segment.verdict != CONTENT or not segment.lines:
            continue
        clips.append(
            ReviewClip(
                clip_id=f"clip-{len(clips) + 1:03d}",
                track_id=segment.authoritative_track_id or "unknown",
                start_us=segment.start_us,
                end_us=segment.end_us,
                lines=[_clone_line(line) for line in segment.lines],
            )
        )
    return clips


def _clone_line(line: ReviewLine) -> ReviewLine:
    from .model import TextRun

    return ReviewLine(
        row=line.row,
        column=line.column,
        text=line.text,
        runs=[TextRun(text=run.text, style=run.style) for run in line.runs],
        mode=line.mode,
        source=line.source,
        confirmation=line.confirmation,
    )


# -- Module-level convenience API ----------------------------------------------------


def build_review_window(
    manifest: str | Path | Manifest | ReviewBook,
    start_us: int | str | None = None,
    end_us: int | str | None = None,
    output_dir: str | Path | None = None,
    offset_overrides: dict[str, int] | None = None,
    include_original: bool = False,
) -> ReviewWindow:
    """Build a review window from a manifest path/object or an existing book.

    When ``output_dir`` is given the JSON + reopenable HTML artifacts are
    written there via :mod:`pycaption.review.artifacts`.
    """
    from .artifacts import write_window_artifacts

    if isinstance(manifest, ReviewBook):
        book = manifest
    elif isinstance(manifest, Manifest):
        book = ReviewBook(manifest, include_original=include_original)
    else:
        book = ReviewBook.load(manifest, include_original=include_original)
    window = book.build_window(start_us, end_us, offset_overrides=offset_overrides)
    if output_dir is not None:
        write_window_artifacts(window, output_dir)
    return window
