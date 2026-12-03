"""Shared helpers for the payload-gear ticket deliverables.

Two real read ends are used throughout (both with ``allow_no_value=True``):

* ``loose``  -- ``configparser.ConfigParser(empty_lines_in_values=True)``
* ``strict`` -- ``configparser.ConfigParser(empty_lines_in_values=False``

Edits are applied through ConfigUpdater so that every line that is not
explicitly approved keeps its original bytes and line number.
"""

from __future__ import annotations

import configparser
import difflib
from collections.abc import Callable
from pathlib import Path

from configupdater import ConfigUpdater
from configupdater.block import Block
from configupdater.option import Option

HERE = Path(__file__).parent


def loose_reader() -> configparser.ConfigParser:
    return configparser.ConfigParser(allow_no_value=True, empty_lines_in_values=True)


def strict_reader() -> configparser.ConfigParser:
    return configparser.ConfigParser(allow_no_value=True, empty_lines_in_values=False)


ENDS: dict[str, Callable[[], configparser.ConfigParser]] = {
    "loose": loose_reader,
    "strict": strict_reader,
}


def read_all(end: str, text: str) -> dict[str, dict[str, str | None]]:
    """Read ``text`` with one real end, returning section -> key -> value."""
    parser = ENDS[end]()
    parser.read_string(text)
    return {
        section: {key: parser[section][key] for key in parser[section]}
        for section in parser.sections()
    }


def format_readback(end: str, text: str) -> str:
    flag = end == "loose"
    head = f"end={end} (allow_no_value=True, empty_lines_in_values={flag})"
    lines = [head]
    data = read_all(end, text)
    for section, options in data.items():
        for key, value in options.items():
            lines.append(f"  [{section}] {key} = {value!r}")
    return "\n".join(lines)


def _iter_blocks(container) -> list[Block]:
    blocks: list[Block] = []
    for block in container._structure:
        blocks.append(block)
        if hasattr(block, "_structure"):
            blocks.extend(_iter_blocks(block))
    return blocks


def apply_line_edits(
    original: str, edits: dict[int, str], source: str = "<string>"
) -> str:
    """Apply approved single-line edits through ConfigUpdater.

    ``edits`` maps 1-based physical line numbers to the new line content
    (without trailing newline).  Every other line keeps its original bytes.
    The document is parsed and re-serialized by ConfigUpdater; the function
    asserts that the line count is unchanged and only the approved lines
    differ, and validates the result with the stdlib parser.
    """
    updater = ConfigUpdater(allow_no_value=True)
    updater.read_string(original, source=source)
    assert str(updater) == original, "ConfigUpdater round-trip must be lossless"

    # map physical line numbers to (block, index inside block._lines)
    line_map: dict[int, tuple[Block, int]] = {}
    lineno = 1
    for block in _iter_blocks(updater):
        for idx, raw in enumerate(block.lines):
            line_map[lineno] = (block, idx)
            lineno += 1

    touched: list[Block] = []
    for number, new_content in edits.items():
        block, idx = line_map[number]
        old_raw = block.lines[idx]
        assert old_raw.endswith("\n"), f"line {number} is not newline-terminated"
        block.lines[idx] = new_content + "\n"
        if not any(block is other for other in touched):
            touched.append(block)

    # keep each touched option's cached value consistent with its new lines
    for block in touched:
        if isinstance(block, Option):
            first = block.lines[0].rstrip("\n")
            if "=" in first:
                first_value = first.partition("=")[2].strip()
            else:
                first_value = None
            block._values = [first_value] + [
                raw.strip() for raw in block.lines[1:]
            ]
            block._value_is_none = first_value is None
            block._multiline_value_joined = False

    result = str(updater)
    updater.validate_format()  # re-parses with stdlib ConfigParser

    old_lines = original.splitlines(keepends=True)
    new_lines = result.splitlines(keepends=True)
    assert len(old_lines) == len(new_lines), "line count must not change"
    changed = {
        i + 1 for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b
    }
    assert changed == set(edits), (
        f"changed lines {sorted(changed)} != approved {sorted(edits)}"
    )
    return result


def unified_diff(original: str, updated: str, name: str) -> str:
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
        )
    )


def numbered(text: str) -> str:
    return "\n".join(
        f"{i:>3} | {line}" for i, line in enumerate(text.splitlines(), start=1)
    )
