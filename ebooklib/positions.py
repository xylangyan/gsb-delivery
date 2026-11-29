# This file is part of EbookLib.
# Copyright (c) 2013 Aleksandar Erkalovic <aerkalov@gmail.com>
#
# EbookLib is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# EbookLib is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with EbookLib.  If not, see <http://www.gnu.org/licenses/>.

"""Device-aware spine resolution, media overlays and reading positions.

An EPUB spine can name manifest items a particular device cannot render. The OPF
``fallback`` attribute then points at another manifest item (which can itself declare a
fallback), and the first item in that chain that the device can use is selected. For
read-along terminals the selected item also needs a media overlay (SMIL) whose text
fragments and audio files exist in the package.

The main entry points are :meth:`ebooklib.book.EpubBook.get_pages_for_device`, which
returns one :class:`ResolvedPage` per spine position, and
:meth:`ebooklib.book.EpubBook.resolve_position`, which moves a saved reading position to
another device.

Reading positions use the manifest ID as their identity. :meth:`ResolvedPage.translate_position`
translates a position from one rendering of a page (for example the MP3 read-along
edition) to another (the Ogg edition) by matching the narration interval and the offset
inside it, so a reader who switches devices continues at the same sentence. Recording
gaps between clips are not played and do not consume narrated-text offsets.
"""

from __future__ import annotations

import posixpath as zip_path
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from lxml import etree

from ebooklib.items import EpubHtml

if TYPE_CHECKING:
    from ebooklib.book import EpubBook
    from ebooklib.items import EpubItem


_CLOCK_RE = re.compile(r"^(?:(\d+):)?(?:(\d+):)?(\d+(?:\.\d+)?)$")


def _local_name(node: etree._Element) -> str:
    return etree.QName(node).localname


def parse_clock(value: str | None) -> float | None:
    """Parse an SMIL clock value (``12``, ``12.5``, ``0:12``, ``0:00:12.5``) into seconds.

    SMIL clock values are either a real number of seconds or a clock value with two or
    three colon-separated parts. Returns ``None`` for a missing or invalid value.
    """
    if value is None:
        return None
    match = _CLOCK_RE.match(value.strip())
    if match is None:
        return None
    first, second, last = match.groups()
    if first is not None:
        return int(first) * 3600 + int(second or 0) * 60 + float(last)
    if second is not None:
        return int(second) * 60 + float(last)
    return float(last)


def format_clock(seconds: float) -> str:
    """Format seconds as an SMIL clock value (``HH:MM:SS.mmm``)."""
    milliseconds = round(seconds * 1000)
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    whole_seconds, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}.{milliseconds:03d}"


@dataclass(frozen=True)
class Device:
    """Capabilities of a playback device.

    :param media_types: media types the device can render or play, such as
        ``"application/xhtml+xml"``, ``"image/svg+xml"`` or ``"audio/mpeg"``.
    :param linear_only: skip spine entries declared ``linear="no"`` instead of using them.
    :param read_along: require a media overlay (SMIL), its text anchors and its audio
        files for every selected page.
    """

    media_types: frozenset[str]
    linear_only: bool = False
    read_along: bool = False

    @classmethod
    def from_media_types(
        cls,
        media_types: Iterable[str],
        *,
        linear_only: bool = False,
        read_along: bool = False,
    ) -> Device:
        return cls(frozenset(media_types), linear_only=linear_only, read_along=read_along)

    @classmethod
    def coerce(cls, value: Device | Iterable[str] | dict[str, Any] | str) -> Device:
        """Accept a :class:`Device`, a mapping of capabilities, or supported media types."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls.from_media_types([value])
        if isinstance(value, dict):
            return cls.from_media_types(
                value.get("media_types", value.get("formats", ())),
                linear_only=bool(value.get("linear_only", False)),
                read_along=bool(value.get("read_along", False)),
            )
        return cls.from_media_types(value)

    def supports(self, media_type: str) -> bool:
        return media_type in self.media_types

    def with_media_types(self, media_types: Iterable[str]) -> Device:
        """Return the same device with a different set of supported media types."""
        return Device(frozenset(media_types), linear_only=self.linear_only, read_along=self.read_along)


@dataclass(frozen=True)
class Narration:
    """One narrated interval from a SMIL overlay.

    ``text`` is the body anchor (for example ``lesson.xhtml#warn``), ``fragment`` its
    fragment (``warn``) and ``audio`` the audio file name. ``clips`` are the audio
    intervals played for this text. A narration can use several clips (for example a
    recording split around an omitted passage); they are played in order and the gaps
    between them are not part of the narration.

    ``text_begin`` and ``text_end`` are offsets in the narrated text, measured without
    gaps so the same prompt occupies the same offset range in every edition.
    """

    index: int
    text: str
    fragment: str | None
    audio: str
    clips: tuple[tuple[float, float], ...]
    text_begin: float
    text_end: float

    @property
    def begin(self) -> float:
        return self.clips[0][0] if self.clips else 0.0

    @property
    def end(self) -> float:
        return self.clips[-1][1] if self.clips else 0.0

    @property
    def duration(self) -> float:
        return sum(max(0.0, clip_end - clip_begin) for clip_begin, clip_end in self.clips)

    def audio_at(self, text_offset: float) -> float | None:
        """Return the audio time for an offset inside this narration's text.

        A text offset exactly on the boundary between two clips maps to the start of the
        following clip, because each clip interval is half-open.
        """
        if text_offset < self.text_begin or text_offset > self.text_end:
            return None

        local = max(0.0, min(text_offset - self.text_begin, self.duration))
        elapsed = 0.0
        for clip_begin, clip_end in self.clips:
            clip_duration = max(0.0, clip_end - clip_begin)
            if local < elapsed + clip_duration:
                return clip_begin + (local - elapsed)
            elapsed += clip_duration

        return self.clips[-1][1] if self.clips else None

    def text_at(self, audio_time: float) -> float | None:
        """Return the offset inside this narration's text for an audio time.

        Audio inside an omitted gap maps to the offset where the next clip starts.
        """
        if audio_time < self.begin or audio_time > self.end:
            return None

        elapsed = 0.0
        for clip_begin, clip_end in self.clips:
            clip_duration = max(0.0, clip_end - clip_begin)
            if audio_time < clip_end:
                if audio_time < clip_begin:
                    return self.text_begin + elapsed
                return self.text_begin + elapsed + (audio_time - clip_begin)
            elapsed += clip_duration

        if audio_time == self.end:
            return self.text_end

        for clip_begin, _clip_end in self.clips:
            if audio_time < clip_begin:
                return self.text_begin + elapsed
        return self.text_end


@dataclass(frozen=True)
class NarrationTrack:
    """A media overlay parsed from a SMIL document.

    ``narrations`` follow reading order. Each narration counts as one narrated interval
    whether it references one audio clip or several sequential clips. The ``text_*``
    offsets continue across narrations, so the same highlighted sentence has the same
    offset in every edition even when the recordings leave gaps.
    """

    item_id: str | None
    file_name: str
    narrations: tuple[Narration, ...]
    text: str | None = None
    audio: tuple[str, ...] = ()

    @classmethod
    def from_smil(
        cls,
        content: str | bytes,
        *,
        item_id: str | None = None,
        file_name: str = "",
    ) -> NarrationTrack:
        root = etree.fromstring(content.encode("utf-8") if isinstance(content, str) else content)
        elements = [node for node in root.iter() if isinstance(node.tag, str)]
        text_by_id = {node.get("id"): node for node in elements if node.get("id") is not None}

        narrations: list[Narration] = []
        audio_files: list[str] = []
        text_offset = 0.0

        body = next((node for node in elements if _local_name(node) == "body"), root)
        pars = [node for node in body.iter() if isinstance(node.tag, str) and _local_name(node) == "par"]
        for par in pars:
            text_nodes = [node for node in par if isinstance(node.tag, str) and _local_name(node) == "text"]
            audio_nodes = [node for node in par if isinstance(node.tag, str) and _local_name(node) == "audio"]
            if not text_nodes or not audio_nodes:
                continue

            # A ``text`` may use ``src``; some producers point at a ``text`` element by id.
            text_node = text_nodes[0]
            text_src = text_node.get("src")
            if not text_src:
                target = text_node.get("ref")
                if target:
                    referenced = text_by_id.get(target)
                    text_src = referenced.get("src") if referenced is not None else None
            if not text_src:
                continue

            path, _, fragment = text_src.partition("#")

            clips: list[tuple[float, float]] = []
            for audio_node in audio_nodes:
                begin = parse_clock(audio_node.get("clipBegin")) or 0.0
                end = parse_clock(audio_node.get("clipEnd"))
                if end is None:
                    end = begin
                clips.append((begin, max(begin, end)))

                source = audio_node.get("src")
                if source and source not in audio_files:
                    audio_files.append(source)

            if not clips:
                continue

            duration = sum(clip_end - clip_begin for clip_begin, clip_end in clips)
            narrations.append(
                Narration(
                    index=len(narrations),
                    text=text_src,
                    fragment=fragment or None,
                    audio=audio_nodes[0].get("src") or "",
                    clips=tuple(clips),
                    text_begin=text_offset,
                    text_end=text_offset + duration,
                )
            )
            text_offset += duration

        return cls(
            item_id=item_id,
            file_name=file_name,
            narrations=tuple(narrations),
            text=path if path else None,
            audio=tuple(audio_files),
        )

    @property
    def duration(self) -> float:
        """Total narrated duration, excluding gaps between recordings."""
        return sum(narration.duration for narration in self.narrations)

    @property
    def total_duration(self) -> float:
        """Alias for :attr:`duration` used by read-along callers."""
        return self.duration

    @property
    def source(self) -> str | None:
        """The content document the overlay describes."""
        return self.text

    def fragments(self) -> tuple[str | None, ...]:
        return tuple(narration.fragment for narration in self.narrations)

    def narration_for_fragment(self, fragment: str, occurrence: int = 0) -> Narration | None:
        """Return the ``occurrence``-th narration (0-based) for a body fragment.

        A leading ``#`` in ``fragment`` is accepted, so ``narration_for_fragment("#warn", 1)``
        and ``narration_for_fragment("warn", 1)`` are equivalent.
        """
        wanted = fragment[1:] if fragment.startswith("#") else fragment
        seen = 0
        for narration in self.narrations:
            if narration.fragment != wanted:
                continue
            if seen == occurrence:
                return narration
            seen += 1
        return None

    def narrations_for_fragment(self, fragment: str) -> tuple[Narration, ...]:
        """Return every narration for a body fragment, in reading order."""
        wanted = fragment[1:] if fragment.startswith("#") else fragment
        return tuple(narration for narration in self.narrations if narration.fragment == wanted)

    def locate_text(self, offset: float) -> Narration | None:
        """Return the narration containing a text offset, clamped to the track."""
        if not self.narrations:
            return None
        for narration in self.narrations:
            if narration.text_begin <= offset < narration.text_end:
                return narration
        return self.narrations[-1] if offset >= self.narrations[-1].text_end else self.narrations[0]

    def locate_audio(self, audio_time: float, audio: str | None = None) -> Narration | None:
        """Return the narration containing an audio time on a given audio file."""
        candidates = [narration for narration in self.narrations if audio is None or narration.audio == audio]
        if not candidates:
            return None
        for narration in candidates:
            if narration.begin <= audio_time <= narration.end:
                return narration
        return candidates[0] if audio_time < candidates[0].begin else candidates[-1]


@dataclass(frozen=True)
class MediaOverlay:
    """A resolved media overlay for a rendered page.

    ``track`` is the parsed SMIL document. ``content_id`` and ``content_name`` identify
    the content document the overlay describes; ``audio`` lists the files it plays.
    ``valid`` is false when the SMIL, a text anchor or an audio file cannot be found (or
    the device cannot play it); ``problem`` then says which one.
    """

    smil_id: str
    track: NarrationTrack
    smil: EpubItem | None
    content_id: str | None
    content_name: str | None
    text_anchors: tuple[str, ...]
    audio: tuple[str, ...]
    valid: bool
    problem: str | None = None

    @property
    def duration(self) -> float:
        return self.track.duration

    @property
    def smil_name(self) -> str | None:
        return self.smil.file_name if self.smil is not None else None


@dataclass(frozen=True)
class ResolvedPage:
    """One spine position resolved for a device.

    :ivar spine_position: 0-based position in the original spine, preserved even when
        earlier spine items are skipped or unresolved.
    :ivar spine_id: manifest ID named by the spine entry.
    :ivar id: manifest ID of the selected item. For an unresolved entry it is the ID
        where resolution stopped (possibly an ID that is not in the manifest).
    :ivar item: selected manifest item, or ``None`` if resolution failed.
    :ivar linear: ``linear`` attribute of the spine entry.
    :ivar media_overlay: resolved overlay for read-along devices.
    :ivar error: why the page could not be resolved, or ``None`` on success.
    :ivar missing_items: manifest items skipped because their files are not in the
        package. On a successful fallback they explain why another item was selected.
    :ivar warnings: human-readable notes about the selection.
    :ivar fallback_chain: manifest IDs visited from ``spine_id`` to the selected item
        (or to the point where resolution failed).
    """

    spine_position: int
    spine_id: str | None
    id: str | None
    item: EpubItem | None
    linear: str = "yes"
    media_overlay: MediaOverlay | None = None
    error: str | None = None
    missing_items: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    fallback_chain: tuple[str, ...] = ()

    @property
    def selected(self) -> bool:
        return self.item is not None

    @property
    def missing(self) -> bool:
        return bool(self.item is not None and getattr(self.item, "missing", False))

    @property
    def narration(self) -> NarrationTrack | None:
        return self.media_overlay.track if self.media_overlay is not None else None

    @property
    def overlay(self) -> MediaOverlay | None:
        """Alias for :attr:`media_overlay` used by read-along callers."""
        return self.media_overlay

    @property
    def manifest_id(self) -> str | None:
        """The manifest ID that was actually selected."""
        return self.id

    @property
    def selected_item(self) -> EpubItem | None:
        """Alias for :attr:`item`, the manifest item that was actually selected."""
        return self.item

    @property
    def text(self) -> bytes | str:
        """Alias for :attr:`body_content`, the selected edition's text."""
        return self.body_content

    @property
    def content(self) -> bytes | str:
        """Full content of the selected item, rendered through its own document."""
        if self.item is None:
            return b""
        return self.item.get_content()

    @property
    def body_content(self) -> bytes | str:
        """Body of the selected document, without the generated page template.

        For a non-document item (such as an SVG page) this is the item content.
        """
        if self.item is None:
            return ""
        if isinstance(self.item, EpubHtml):
            return self.item.get_body_content()
        return self.item.get_content()

    def narration_position(self, fragment: str, occurrence: int, audio_time: float) -> Position:
        """Build a reading position inside the selected edition."""
        track = self.narration
        if track is None:
            raise ValueError("Page has no media overlay")
        narration = track.narration_for_fragment(fragment, occurrence)
        if narration is None:
            raise ValueError(f"No narration for #{fragment} occurrence {occurrence}")
        if not narration.begin <= audio_time <= narration.end:
            raise ValueError(f"Audio time {audio_time} is outside the narration for #{fragment}")
        offset = narration.text_at(audio_time)
        assert offset is not None
        return Position(
            spine_position=self.spine_position,
            page_id=self.id,
            fragment=fragment,
            occurrence=occurrence,
            text_offset=offset,
            audio_time=audio_time,
        )

    def translate_position(self, position: Position) -> Position:
        """Translate a position into this page's edition using narrated-text offsets."""
        track = self.narration
        if track is None:
            raise ValueError("Page has no media overlay")

        narration: Narration | None
        if position.occurrence is not None and position.fragment is not None:
            narration = track.narration_for_fragment(position.fragment, position.occurrence)
        else:
            narration = track.locate_text(position.text_offset)
        if narration is None:
            raise ValueError("Media overlay has no narrations")

        offset = max(narration.text_begin, min(position.text_offset, narration.text_end))
        audio_time = narration.audio_at(offset)
        occurrence = track.fragments()[: narration.index].count(narration.fragment)
        return Position(
            spine_position=self.spine_position,
            page_id=self.id,
            fragment=narration.fragment,
            occurrence=occurrence,
            text_offset=offset,
            audio_time=audio_time,
        )

    def audio_position(self, position: Position) -> float:
        translated = self.translate_position(position)
        if translated.audio_time is None:
            raise ValueError("Position has no audio time in this edition")
        return translated.audio_time


@dataclass(frozen=True)
class Position:
    """A reading position returned by a terminal.

    ``page_id`` is the manifest ID that was actually used, so switching to a device that
    renders the same page through a different manifest item can translate the position.
    ``text_offset`` is the offset in the page's narrated text with recording gaps removed;
    ``audio_time``, when set, is the time on the edition's own audio file.
    """

    spine_position: int
    page_id: str | None
    fragment: str | None = None
    occurrence: int | None = None
    text_offset: float = 0.0
    audio_time: float | None = None

    @property
    def manifest_id(self) -> str | None:
        """Alias for :attr:`page_id`."""
        return self.page_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "spine_position": self.spine_position,
            "page_id": self.page_id,
            "fragment": self.fragment,
            "occurrence": self.occurrence,
            "text_offset": self.text_offset,
            "audio_time": self.audio_time,
        }


@dataclass
class BookPositions:
    """Reading positions for a loaded book, stored per spine position.

    Progress on one page never changes another page. Serialise with :meth:`to_dict` and
    restore on another machine with :meth:`from_dict`.
    """

    book: EpubBook
    positions: dict[int, Position] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.book.positions = self

    def save(self, position: Position) -> None:
        self.positions[position.spine_position] = position

    def load(self, spine_position: int) -> Position | None:
        return self.positions.get(spine_position)

    def to_dict(self) -> dict[str, Any]:
        return {str(key): value.as_dict() for key, value in sorted(self.positions.items())}

    @classmethod
    def from_dict(cls, book: EpubBook, data: dict[str, Any]) -> BookPositions:
        positions = {int(key): Position(**value) for key, value in data.items() if isinstance(value, dict)}
        restored = cls(book=book, positions=positions)
        book.positions = restored
        return restored


def resolve_page(book: EpubBook, spine_position: int, device: Device) -> ResolvedPage:
    """Resolve one spine position for ``device``.

    :param book: loaded book whose spine contains ``(idref, linear)`` tuples.
    :param spine_position: 0-based position in ``book.spine``.
    :param device: capabilities of the target device.
    :raises IndexError: if ``spine_position`` is outside the spine.
    """
    return _resolve_page(book, spine_position, device)


def resolve_pages(book: EpubBook, device: Device) -> list[ResolvedPage]:
    """Resolve every spine position for ``device``.

    Positions that cannot be resolved are still returned, with ``item`` unset and
    ``error`` explaining why, so callers can keep page numbering aligned with the spine.
    """
    return [resolve_page(book, position, device) for position in range(len(book.spine))]


def _spine_entry(book: EpubBook, spine_position: int) -> tuple[str | None, str]:
    entry = book.spine[spine_position]
    if isinstance(entry, tuple | list):
        spine_id = entry[0] if entry else None
        linear = entry[1] if len(entry) > 1 else "yes"
        return spine_id, "no" if linear == "no" else "yes"
    if isinstance(entry, str):
        return entry, "yes"
    # Programmatically built spine entries can be item objects.
    return getattr(entry, "id", None), "no" if getattr(entry, "is_linear", True) is False else "yes"


def _resolve_page(book: EpubBook, spine_position: int, device: Device) -> ResolvedPage:
    spine_id, linear = _spine_entry(book, spine_position)
    if device.linear_only and linear == "no":
        return ResolvedPage(
            spine_position=spine_position,
            spine_id=spine_id,
            id=spine_id,
            item=None,
            linear=linear,
            fallback_chain=(spine_id,) if spine_id is not None else (),
            error=f"Spine item {spine_id!r} is not linear",
        )

    item = book.get_item_with_id(spine_id) if spine_id is not None else None
    if item is None:
        return ResolvedPage(
            spine_position=spine_position,
            spine_id=spine_id,
            id=spine_id,
            item=None,
            linear=linear,
            fallback_chain=(spine_id,) if spine_id is not None else (),
            error=f"Manifest item {spine_id!r} not found",
        )

    seen: set[str | None] = set()
    current: EpubItem | None = item
    visited: list[str] = []
    missing_items: list[str] = []
    warnings: list[str] = []
    problems: list[str] = []

    while current is not None:
        if current.id in seen:
            detail = f": {'; '.join(problems)}" if problems else ""
            return ResolvedPage(
                spine_position=spine_position,
                spine_id=spine_id,
                id=current.id,
                item=None,
                linear=linear,
                missing_items=tuple(missing_items),
                warnings=tuple(warnings),
                fallback_chain=tuple(visited + [current.id or ""]),
                error=f"Fallback chain for {spine_id!r} loops at {current.id!r}{detail}",
            )
        seen.add(current.id)
        visited.append(current.id or "")

        if getattr(current, "missing", False):
            missing_items.append(current.id or "")
            warnings.append(f"Manifest item {current.id!r} is missing from the package")

        usable, problem, overlay = _is_usable(book, current, device)
        if usable:
            return ResolvedPage(
                spine_position=spine_position,
                spine_id=spine_id,
                id=current.id,
                item=current,
                linear=linear,
                media_overlay=overlay,
                missing_items=tuple(missing_items),
                warnings=tuple(warnings),
                fallback_chain=tuple(visited),
            )

        if problem is not None:
            problems.append(problem)

        if current.fallback is None:
            return ResolvedPage(
                spine_position=spine_position,
                spine_id=spine_id,
                id=current.id,
                item=None,
                linear=linear,
                missing_items=tuple(missing_items),
                warnings=tuple(warnings),
                fallback_chain=tuple(visited),
                error=problem,
            )

        following = book.get_item_with_id(current.fallback)
        if following is None:
            return ResolvedPage(
                spine_position=spine_position,
                spine_id=spine_id,
                id=current.fallback,
                item=None,
                linear=linear,
                missing_items=tuple(missing_items),
                warnings=tuple(warnings),
                fallback_chain=tuple(visited + [current.fallback]),
                error=f"Manifest item {current.fallback!r} named by fallback of {current.id!r} not found",
            )
        current = following

    return ResolvedPage(
        spine_position=spine_position,
        spine_id=spine_id,
        id=None,
        item=None,
        linear=linear,
        missing_items=tuple(missing_items),
        warnings=tuple(warnings),
        fallback_chain=tuple(visited),
        error="No usable manifest item",
    )


def _is_usable(book: EpubBook, item: EpubItem, device: Device) -> tuple[bool, str | None, MediaOverlay | None]:
    if getattr(item, "missing", False):
        return False, f"Manifest item {item.id!r} is missing from the package", None
    if not device.supports(item.media_type):
        return False, f"Device does not support media type {item.media_type!r} of {item.id!r}", None

    # Expose the overlay even to callers that did not request read-along, so the
    # narration of a selected edition can be inspected without changing selection.
    overlay = _media_overlay(book, item, device) if getattr(item, "media_overlay", None) else None
    if device.read_along:
        if overlay is None:
            return False, f"Manifest item {item.id!r} has no media overlay", None
        if not overlay.valid:
            return False, overlay.problem, overlay
    return True, None, overlay


def _media_overlay(book: EpubBook, item: EpubItem, device: Device) -> MediaOverlay | None:
    smil_id = getattr(item, "media_overlay", None)
    if smil_id is None:
        return None

    smil = book.get_item_with_id(smil_id)
    if smil is None:
        return MediaOverlay(
            smil_id=smil_id,
            track=NarrationTrack(item_id=smil_id, file_name="", narrations=()),
            smil=None,
            content_id=item.id,
            content_name=item.get_name(),
            text_anchors=(),
            audio=(),
            valid=False,
            problem=f"Media overlay {smil_id!r} not found",
        )

    if not smil.content:
        return MediaOverlay(
            smil_id=smil_id,
            track=NarrationTrack(item_id=smil_id, file_name=smil.file_name, narrations=()),
            smil=smil,
            content_id=item.id,
            content_name=item.get_name(),
            text_anchors=(),
            audio=(),
            valid=False,
            problem=f"Media overlay file {smil.file_name!r} is missing from the package",
        )

    try:
        track = NarrationTrack.from_smil(smil.content, item_id=smil_id, file_name=smil.file_name)
    except etree.XMLSyntaxError:
        return MediaOverlay(
            smil_id=smil_id,
            track=NarrationTrack(item_id=smil_id, file_name=smil.file_name, narrations=()),
            smil=smil,
            content_id=item.id,
            content_name=item.get_name(),
            text_anchors=(),
            audio=(),
            valid=False,
            problem=f"Media overlay {smil_id!r} is not valid SMIL",
        )

    text_anchors = tuple(narration.text for narration in track.narrations)
    audio = track.audio
    smil_dir = zip_path.dirname(smil.file_name)

    text_source = track.text or item.get_name()
    text_item = _find_href(book, text_source, base=smil_dir)
    if text_item is None or getattr(text_item, "missing", False):
        return MediaOverlay(
            smil_id=smil_id,
            track=track,
            smil=smil,
            content_id=item.id,
            content_name=text_source,
            text_anchors=text_anchors,
            audio=audio,
            valid=False,
            problem=f"Text anchor {text_source!r} of media overlay {smil_id!r} not found",
        )

    if not _text_target_exists(text_item, track.fragments()):
        return MediaOverlay(
            smil_id=smil_id,
            track=track,
            smil=smil,
            content_id=item.id,
            content_name=text_item.get_name(),
            text_anchors=text_anchors,
            audio=audio,
            valid=False,
            problem=f"Text anchor {text_source!r} of media overlay {smil_id!r} not found",
        )

    for source in audio:
        audio_item = _find_href(book, source, base=smil_dir)
        if audio_item is None or getattr(audio_item, "missing", False):
            return MediaOverlay(
                smil_id=smil_id,
                track=track,
                smil=smil,
                content_id=item.id,
                content_name=text_item.get_name(),
                text_anchors=text_anchors,
                audio=audio,
                valid=False,
                problem=f"Audio file {source!r} of media overlay {smil_id!r} not found",
            )
        if not device.supports(audio_item.media_type):
            return MediaOverlay(
                smil_id=smil_id,
                track=track,
                smil=smil,
                content_id=item.id,
                content_name=text_item.get_name(),
                text_anchors=text_anchors,
                audio=audio,
                valid=False,
                problem=(
                    f"Device does not support media type {audio_item.media_type!r} "
                    f"of audio file {source!r} in media overlay {smil_id!r}"
                ),
            )

    return MediaOverlay(
        smil_id=smil_id,
        track=track,
        smil=smil,
        content_id=item.id,
        content_name=text_item.get_name(),
        text_anchors=text_anchors,
        audio=audio,
        valid=True,
    )


def _find_href(book: EpubBook, href: str, base: str = "") -> EpubItem | None:
    """Find a manifest item by href, resolving relative to ``base`` when needed."""
    path = href.partition("#")[0]
    candidates = [path]
    if base:
        candidates.append(zip_path.normpath(zip_path.join(base, path)))

    for candidate in candidates:
        found = book.get_item_with_href(candidate)
        if found is not None:
            return found
    return None


def _text_target_exists(item: EpubItem, fragments: Sequence[str | None]) -> bool:
    wanted = {fragment for fragment in fragments if fragment}
    if not wanted:
        return True
    return all(_has_fragment(item.content, fragment) for fragment in wanted)


def _has_fragment(content: str | bytes, fragment: str) -> bool:
    if not content:
        return False
    try:
        root = etree.fromstring(content.encode("utf-8") if isinstance(content, str) else content)
    except etree.XMLSyntaxError:
        # Broken XHTML is common in the wild; fall back to an attribute scan.
        text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
        pattern = re.compile(r"""\bid\s*=\s*["']""" + re.escape(fragment) + r"""["']""")
        return pattern.search(text) is not None

    return any(isinstance(node.tag, str) and node.get("id") == fragment for node in root.iter())


def iter_narrations(track: NarrationTrack) -> Iterator[Narration]:
    return iter(track.narrations)


def fallback_chain(book: EpubBook, item_id: str | None) -> list[str | None]:
    """Return the OPF fallback IDs starting at ``item_id``, stopping at a repeat.

    A missing manifest item is included as the last entry, so callers can see exactly
    which ID fell off the manifest. If the chain returns to an ID already in the list,
    that repeated ID is included once more to show where the loop closes.
    """
    chain: list[str | None] = []
    seen: set[str | None] = set()
    current = item_id

    while current is not None:
        chain.append(current)
        if current in seen:
            break
        seen.add(current)
        item = book.get_item_with_id(current)
        if item is None:
            break
        current = item.fallback

    return chain


def describe_page(page: ResolvedPage) -> dict[str, Any]:
    """Return a JSON-serialisable summary of a resolved page."""
    overlay = page.media_overlay
    return {
        "spine_position": page.spine_position,
        "spine_id": page.spine_id,
        "id": page.id,
        "linear": page.linear,
        "selected": page.selected,
        "missing": page.missing,
        "missing_items": list(page.missing_items),
        "warnings": list(page.warnings),
        "error": page.error,
        "media_overlay": None
        if overlay is None
        else {
            "smil_id": overlay.smil_id,
            "smil_name": overlay.smil_name,
            "content_id": overlay.content_id,
            "content_name": overlay.content_name,
            "text_anchors": list(overlay.text_anchors),
            "audio": list(overlay.audio),
            "valid": overlay.valid,
            "problem": overlay.problem,
        },
    }


def resolve_position(
    book: EpubBook,
    device: Device,
    position: Position,
    *,
    spine_position: int | None = None,
) -> tuple[ResolvedPage, Position]:
    """Re-resolve a saved position on ``device``.

    The page is selected from the original spine position, not from ``position.page_id``,
    so a position saved by one edition of the same page is rendered with the edition this
    device supports. On a read-along device the position is translated into that edition;
    on a visual device the narrated-text position is preserved unchanged.

    :param spine_position: overrides the position's spine position (for example when the
        terminal reports the page explicitly).
    """
    target_position = spine_position if spine_position is not None else position.spine_position
    target = resolve_page(book, target_position, device)
    if not target.selected:
        raise ValueError(target.error or "Page can not be resolved for this device")

    if target.media_overlay is None or not device.read_along:
        return target, Position(
            spine_position=target_position,
            page_id=target.id,
            fragment=position.fragment,
            occurrence=position.occurrence,
            text_offset=position.text_offset,
            audio_time=None,
        )

    return target, target.translate_position(position)


def save_position(
    positions: BookPositions,
    page: ResolvedPage,
    fragment: str,
    occurrence: int,
    audio_time: float,
) -> Position:
    """Create and store a reading position on ``page``."""
    position = page.narration_position(fragment, occurrence, audio_time)
    positions.save(position)
    return position
