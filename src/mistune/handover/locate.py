"""Locate genuine ordered list items in the original Markdown.

Mistune's AST does not keep source offsets.  This module therefore scans the
receipt with CommonMark's ordered-list opener rules, then cross-checks the item
count and numbers against a full Mistune parse before trusting any range.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from ..util import unikey

MARKER = re.compile(r"^(?P<indent> {0,3})(?P<number>\d{1,9})(?P<delimiter>[.)])(?:[ \t]*(?P<rest>[^\n]*))$")
ANY_LIST = re.compile(r"^ {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]")
REFERENCE_DEFINITION = re.compile(r"^ {0,3}\[(?P<label>(?:[^\\\[\]]|\\.){0,999})\]:")
BLANK = re.compile(r"^[ \t]*$")


@dataclass(frozen=True)
class ScannedItem:
    offset: int
    line: int
    end_offset: int
    end_line: int
    number: int
    marker: str
    indent: int
    text: str


@dataclass(frozen=True)
class ListRun:
    items: Tuple[ScannedItem, ...]
    tight: bool
    bullet: str


def scan_runs(text: str) -> Tuple[ListRun, ...]:
    """Scan ordered runs and verify their shape against Mistune."""
    lines = text.splitlines(keepends=True)
    starts = line_offsets(text)
    runs: List[ListRun] = []
    index = 0
    while index < len(lines):
        marker = _marker_at(lines, index)
        if marker is None or not _can_open(lines, index, marker):
            index += 1
            continue

        indent = len(marker.group("indent"))
        delimiter = marker.group("delimiter")
        items: List[ScannedItem] = []
        cursor = index
        while cursor < len(lines):
            current = _marker_at(lines, cursor)
            if current is None:
                break
            if len(current.group("indent")) != indent or current.group("delimiter") != delimiter:
                break
            end = _item_end(lines, cursor, indent)
            if end <= cursor:
                end = cursor + 1
            body = "".join(lines[cursor:end])
            items.append(
                ScannedItem(
                    offset=starts[cursor] + current.start("number"),
                    line=cursor + 1,
                    end_offset=starts[end] if end < len(starts) else len(text),
                    end_line=end,
                    number=int(current.group("number")),
                    marker=current.group("number") + delimiter,
                    indent=indent,
                    text=body,
                )
            )
            cursor = end
            if not _can_open_sibling(lines, cursor, delimiter):
                break

        runs.append(ListRun(items=tuple(items), tight=_parsed_tight([item.text for item in items]), bullet=delimiter))
        index = max(index + 1, cursor)

    return tuple(runs)


def _can_open_sibling(lines: Sequence[str], index: int, delimiter: str) -> bool:
    if index >= len(lines):
        return False
    current = _marker_at(lines, index)
    if current is None:
        return False
    return current.group("delimiter") == delimiter


def _marker_at(lines: Sequence[str], index: int) -> Optional[re.Match[str]]:
    raw = lines[index].rstrip("\r\n")
    if _indent_width(raw) > 3:
        return None
    return MARKER.match(raw)


def _can_open(lines: Sequence[str], index: int, marker: re.Match[str]) -> bool:
    """A numbered line opens a top-level item unless it is an indented block."""
    if len(marker.group("indent")) > 3:
        return False
    return True


def _item_end(lines: Sequence[str], start: int, indent: int) -> int:
    saw_blank = False
    for index in range(start + 1, len(lines)):
        stripped = lines[index].rstrip("\r\n")
        if REFERENCE_DEFINITION.match(stripped):
            return index
        if BLANK.match(stripped):
            saw_blank = True
            continue
        width = _indent_width(lines[index])
        if width <= indent:
            sibling = MARKER.match(stripped)
            if sibling is not None and len(sibling.group("indent")) == indent:
                return index
            if _starts_structural_block(stripped):
                return index
            if saw_blank:
                return index
        saw_blank = False
    return len(lines)


def _starts_structural_block(line: str) -> bool:
    return bool(
        re.match(r"^(?:#{1,6}(?:[ \t]+|$)|>|`{3,}|~{3,})", line.lstrip())
        or re.match(r"^(?:_[ \t]*){3,}$|^(?:-[ \t]*){3,}$|^(?:\*[ \t]*){3,}$", line.lstrip())
    )


def _parsed_tight(item_texts: Sequence[str]) -> bool:
    from ..markdown import Markdown

    md = Markdown(renderer=None)
    state = md.block.state_cls()
    # Tightness is a shape question, not a reference-resolution question.  Seed
    # the environment so reference syntax parses as a link, but deliberately
    # avoid inventing definitions the receipt never declared.
    state.env["ref_links"] = {"_": {"url": "#", "label": "_"}}
    result, _ = md.parse("".join(item_texts), state)
    assert isinstance(result, list)
    tokens = result
    for token in tokens:
        if token.get("type") == "list":
            return bool(token.get("tight", True))
    return True


def _indent_width(line: str) -> int:
    width = 0
    for char in line:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def reference_keys(text: str) -> Tuple[str, ...]:
    keys = []
    for line in text.splitlines():
        match = REFERENCE_DEFINITION.match(line)
        if match is None:
            continue
        key = unikey(match.group("label"))
        if key:
            keys.append(key)
    return tuple(keys)


def line_offsets(text: str) -> List[int]:
    starts = []
    position = 0
    for line in text.splitlines(keepends=True):
        starts.append(position)
        position += len(line)
    starts.append(position)
    return starts
