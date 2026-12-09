"""Event-level scanner for SCC (CEA-608) files.

The stock :class:`pycaption.scc.reader.SCCReader` turns an SCC file into
timed :class:`~pycaption.base.Caption` cues.  Review-window assembly needs
something finer: the exact ordered stream of control events (mode switches,
PAC positioning, style changes, EOC commits, CR rolls and EDM clears) with
frame-accurate local times and source coordinates.  This module provides
that stream while reusing pycaption's proven code tables and timebase
translation.

The scanner is deliberately side-effect free: :func:`scan_scc` only decodes;
the screen-state replay lives in :mod:`pycaption.review.replay`.
"""

from __future__ import annotations

import re

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pycaption.scc.constants import (
    CHARACTERS,
    COMMAND_LABELS,
    EXTENDED_CHARS,
    ITALICS_COMMANDS,
    MID_ROW_CODES,
    PAC_BYTES_TO_POSITIONING_MAP,
    PAC_TAB_OFFSET_COMMANDS,
    SPECIAL_CHARS,
    UNDERLINE_COMMANDS,
)
from pycaption.scc.constants import (
    COMMANDS as COMMANDS_MAP,
)
from pycaption.scc.reader import _SccTimeTranslator

from .model import Style


HEADER = "Scenarist_SCC V1.0"

COMMANDS_SET = set(COMMANDS_MAP)

_TIMECODE_PREFIX_RE = re.compile(r"^(\d{2}:\d{2}:\d{2}[:;]\d{1,2})(?:\s+(.*))?$")
_WORD_RE = re.compile(r"^[0-9a-fA-F]{4}$")

# Lifecycle command words (canonical Scenarist parity form).  Parity-neutral
# low-byte signatures are matched separately in :func:`classify_word`.
CMD_RCL = "9420"
CMD_RDC = "9429"
CMD_RU = {"9425": 2, "9426": 3, "94a7": 4}
CMD_EDM = "942c"
CMD_ENM = "94ae"
CMD_EOC = "942f"
CMD_CR = "94ad"
CMD_BS = "94a1"
CMD_DER = "94a4"

LIFECYCLE_LOW_BYTES = {
    "20": ("mode_pop", "rcl"),
    "29": ("mode_paint", "rdc"),
    "2c": ("clear_displayed", "edm"),
    "ae": ("erase_non_displayed", "enm"),
    "2f": ("end_caption", "eoc"),
    "ad": ("carriage_return", "cr"),
    "a1": ("backspace", "bs"),
    "a4": ("delete_end_row", "der"),
}
RU_LOW_BYTES = {"25": 2, "26": 3, "a7": 4}


@dataclass
class SccEvent:
    """One decoded 4-hex SCC word (or a skipped duplicate copy)."""

    index: int
    line_no: int
    word_index: int
    timecode: str | None
    time_us: int
    word: str
    kind: str
    semantic: str
    duplicate: bool = False
    text: str | None = None
    row: int | None = None
    column: int | None = None
    tab_delta: int | None = None
    roll_depth: int | None = None
    style: Style | None = None
    label: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "line_no": self.line_no,
            "word_index": self.word_index,
            "timecode": self.timecode,
            "time_us": self.time_us,
            "word": self.word,
            "kind": self.kind,
            "semantic": self.semantic,
            "duplicate": self.duplicate,
            "text": self.text,
            "row": self.row,
            "column": self.column,
            "tab_delta": self.tab_delta,
            "roll_depth": self.roll_depth,
            "style": self.style.to_dict() if self.style else None,
            "label": self.label,
        }


@dataclass
class SccStream:
    """Decoded event stream of one SCC reel."""

    source: str
    events: list[SccEvent]
    header_present: bool = True
    line_count: int = 0

    def events_of(self, semantic: str) -> list[SccEvent]:
        return [event for event in self.events if event.semantic == semantic]

    def clears(self) -> list[SccEvent]:
        return self.events_of("clear_displayed")

    def first_time_us(self) -> int | None:
        for event in self.events:
            if not event.duplicate:
                return event.time_us
        return None

    def last_time_us(self) -> int | None:
        for event in reversed(self.events):
            if not event.duplicate:
                return event.time_us
        return None


def _parse_pac(word: str) -> tuple[int, int] | None:
    try:
        return PAC_BYTES_TO_POSITIONING_MAP[word[:2]][word[2:]]
    except KeyError:
        return None


def _style_from_label(label: str | None) -> Style:
    if not label:
        return Style()
    lowered = label.lower()
    color = None
    for candidate in (
        "white",
        "green",
        "blue",
        "cyan",
        "red",
        "yellow",
        "magenta",
        "black",
    ):
        if candidate in lowered:
            color = candidate
            break
    return Style(
        italic="italic" in lowered,
        underline="underlined" in lowered or "underline" in lowered,
        color=color,
    )


def _is_doubled_type(word: str) -> bool:
    """Mirror SCC's error-correction doubling eligibility used by the reader."""
    if word == "94a1":
        return False
    if word in COMMAND_LABELS or word in COMMANDS_SET or _parse_pac(word) is not None:
        return True
    if word in SPECIAL_CHARS:
        return True
    return False


def scan_scc_content(content: str, source: str = "<scc>") -> SccStream:  # noqa: C901
    """Decode SCC text into an :class:`SccStream`."""
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig", errors="replace")
    else:
        content = content.lstrip("﻿")

    lines = content.splitlines()
    header_present = bool(lines and lines[0].strip() == HEADER)

    translator = _SccTimeTranslator()
    events: list[SccEvent] = []
    global_index = 0
    last_control_word: str | None = None
    double_starter = False

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue

        match = _TIMECODE_PREFIX_RE.match(raw_line.strip())
        if match:
            timecode = match.group(1)
            words_part = match.group(2) or ""
            translator.start_at(timecode)
        else:
            timecode = None
            words_part = raw_line

        words = [
            hex_word.strip().lower()
            for hex_word in words_part.split()
            if hex_word.strip()
        ]
        word_index_in_line = -1

        for hex_word in words:
            if not _WORD_RE.match(hex_word):
                # SCC only carries 4-hex codewords; skip anything else.
                continue
            word_index_in_line += 1
            # Match SCCReader's timebase convention: the timestamp observed by
            # a command is the time with the frames of *previous* words on the
            # line counted; this word's frame is advanced after decoding.
            event_time = int(translator.get_time())
            translator._frames += 1

            duplicate = False
            if _is_doubled_type(hex_word) and hex_word == last_control_word:
                duplicate = True
            elif (
                _parse_pac(hex_word) is not None
                and last_control_word
                and hex_word in last_control_word
            ):
                duplicate = True

            event = _classify_word(
                hex_word=hex_word,
                index=global_index,
                line_no=line_no,
                word_index=word_index_in_line,
                timecode=timecode,
                time_us=event_time,
                duplicate=duplicate,
            )
            events.append(event)
            global_index += 1

            # Update the doubling tracker the way the reader does, but only
            # for words that participate in doubling.
            if not duplicate:
                if hex_word in ("9425", "9426", "94a7", "9429", "9420"):
                    double_starter = hex_word == last_control_word or double_starter
                if _is_doubled_type(hex_word):
                    last_control_word = hex_word
                elif hex_word in PAC_TAB_OFFSET_COMMANDS:
                    # A tab follows a PAC; keep the PAC on record is handled
                    # by leaving last_control_word untouched in the reader.
                    pass
                else:
                    last_control_word = hex_word
            else:
                if hex_word in ("9425", "9426", "94a7", "9429", "9420"):
                    double_starter = True
                if (
                    _parse_pac(hex_word) is None
                    and hex_word not in PAC_TAB_OFFSET_COMMANDS
                ):
                    last_control_word = ""

    return SccStream(
        source=source,
        events=events,
        header_present=header_present,
        line_count=len(lines),
    )


def scan_scc_file(path: str | Path) -> SccStream:
    """Read and scan an SCC file from disk."""
    path = Path(path)
    return scan_scc_content(path.read_text(encoding="utf-8-sig"), source=str(path))


def _classify_word(  # noqa: C901
    hex_word: str,
    index: int,
    line_no: int,
    word_index: int,
    timecode: str | None,
    time_us: int,
    duplicate: bool,
) -> SccEvent:
    label = COMMAND_LABELS.get(hex_word)
    pac_position = _parse_pac(hex_word)

    base = dict(
        index=index,
        line_no=line_no,
        word_index=word_index,
        timecode=timecode,
        time_us=time_us,
        word=hex_word,
        duplicate=duplicate,
        label=label,
    )

    # 1. Canonical lifecycle commands.
    if hex_word == CMD_RCL:
        return SccEvent(kind="command", semantic="mode_pop", **base)
    if hex_word == CMD_RDC:
        return SccEvent(kind="command", semantic="mode_paint", **base)
    if hex_word in CMD_RU:
        return SccEvent(
            kind="command", semantic="mode_roll", roll_depth=CMD_RU[hex_word], **base
        )
    if hex_word == CMD_EDM:
        return SccEvent(kind="command", semantic="clear_displayed", **base)
    if hex_word == CMD_ENM:
        return SccEvent(kind="command", semantic="erase_non_displayed", **base)
    if hex_word == CMD_EOC:
        return SccEvent(kind="command", semantic="end_caption", **base)
    if hex_word == CMD_CR:
        return SccEvent(kind="command", semantic="carriage_return", **base)
    if hex_word == CMD_BS:
        return SccEvent(kind="command", semantic="backspace", **base)
    if hex_word == CMD_DER:
        return SccEvent(kind="command", semantic="delete_end_row", **base)

    # Parity-tolerant lifecycle matching (e.g. 142d for CR on some encoders).
    low = hex_word[2:]
    high = hex_word[:2]
    if low in RU_LOW_BYTES and high in {"14", "1c", "94", "9c"}:
        return SccEvent(
            kind="command", semantic="mode_roll", roll_depth=RU_LOW_BYTES[low], **base
        )
    if low in LIFECYCLE_LOW_BYTES and high in {"14", "1c", "94", "9c"}:
        semantic, _name = LIFECYCLE_LOW_BYTES[low]
        return SccEvent(kind="command", semantic=semantic, **base)

    # 2. PAC positioning (with style decoded from the canonical label).
    if pac_position is not None:
        row, column = pac_position
        return SccEvent(
            kind="pac",
            semantic="pac",
            row=row,
            column=column,
            style=_style_from_label(label),
            **base,
        )

    # 3. Tab offsets.
    if hex_word in PAC_TAB_OFFSET_COMMANDS:
        return SccEvent(
            kind="tab",
            semantic="tab_offset",
            tab_delta=PAC_TAB_OFFSET_COMMANDS[hex_word],
            style=Style(),
            **base,
        )

    # 4. Mid-row style / attribute codes (PAC codes were handled above).
    if (
        hex_word in ITALICS_COMMANDS
        or hex_word in UNDERLINE_COMMANDS
        or hex_word in MID_ROW_CODES
    ):
        style = _style_from_label(label)
        label_lower = (label or "").lower()
        if "row" not in label_lower:
            # Terse mid-row labels such as "Italics" / "White Underline".
            if hex_word == "912f":
                style = Style(italic=True, underline=True)
            elif "italic" in label_lower:
                style = Style(
                    italic=True,
                    underline=style.underline,
                    color=style.color,
                )
            elif "underline" in label_lower:
                style = Style(
                    italic=style.italic,
                    underline=True,
                    color=style.color,
                )
            elif label_lower.startswith("white plain") or label == "White Plain":
                style = Style(color="white")
        return SccEvent(kind="style", semantic="style", style=style, **base)

    # 5. Special characters (e.g. music note, non-breaking space).
    if hex_word in SPECIAL_CHARS:
        return SccEvent(
            kind="special",
            semantic="text",
            text=SPECIAL_CHARS[hex_word],
            style=Style(),
            **base,
        )

    # 6. Extended characters (each carries an automatic backspace).
    if hex_word in EXTENDED_CHARS:
        return SccEvent(
            kind="extended",
            semantic="extended_text",
            text=EXTENDED_CHARS[hex_word],
            style=Style(),
            **base,
        )

    # 7. Two printable characters packed in one word.
    char1 = CHARACTERS.get(hex_word[:2])
    char2 = CHARACTERS.get(hex_word[2:])
    if char1 is not None and char2 is not None:
        return SccEvent(
            kind="text",
            semantic="text",
            text=f"{char1}{char2}",
            style=Style(),
            **base,
        )

    return SccEvent(kind="unknown", semantic="unknown", **base)
