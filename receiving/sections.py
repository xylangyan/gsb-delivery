"""Segment incoming ticket text into the parent stream and check subgroups.

A check subgroup is an embedded block delimited by markers such as::

    【检查子组】
    ...
    【/检查子组】

The marker lines themselves carry no TTP variables and are only used by this
orchestration layer; every code/bin value is still joined by TTP templates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SUBGROUP_START_RE = re.compile(r"^\s*[【\[]\s*检查子组\s*[】\]]\s*(?P<meta>.*?)\s*$")
SUBGROUP_END_RE = re.compile(r"^\s*[【\[]\s*/\s*检查子组\s*[】\]]\s*$")

PARENT_ROW_RE = re.compile(
    r"^\s*(?P<kind>普通明细|补充明细)\s+(?P<code>\S+)\s*/\s*(?P<bin>\S+)\s*$",
    re.MULTILINE,
)
CHECK_ROW_RE = re.compile(
    r"^\s*检查明细\s+(?P<code>\S+)\s*/\s*(?P<bin>\S+)\s*$",
    re.MULTILINE,
)


@dataclass
class CheckBlock:
    text: str
    ordinal: int
    after_parent_entries: int
    meta: str = ""


@dataclass
class SplitDocument:
    parent_text: str
    blocks: list[CheckBlock]


def _is_subgroup_start(line: str) -> bool:
    return bool(SUBGROUP_START_RE.match(line))


def _is_subgroup_end(line: str) -> bool:
    return bool(SUBGROUP_END_RE.match(line))


def split_subgroups(text: str) -> SplitDocument:
    """Remove embedded subgroup blocks and return the ordered parent stream.

    ``after_parent_entries`` records how many parent detail rows preceded each
    block, preserving the physical insertion point (first entry versus the
    later two entries in the stated scenario).
    """
    lines = text.splitlines()
    parent_lines: list[str] = []
    blocks: list[CheckBlock] = []
    current_block: list[str] | None = None
    block_meta = ""
    parent_entry_count = 0
    ordinal = 0

    for line in lines:
        if current_block is None and _is_subgroup_start(line):
            match = SUBGROUP_START_RE.match(line)
            block_meta = (match.group("meta") if match else "").strip()
            current_block = [line]
            continue
        if current_block is not None:
            current_block.append(line)
            if _is_subgroup_end(line):
                blocks.append(
                    CheckBlock(
                        text="\n".join(current_block) + "\n",
                        ordinal=ordinal,
                        after_parent_entries=parent_entry_count,
                        meta=block_meta,
                    )
                )
                ordinal += 1
                current_block = None
                block_meta = ""
            continue
        if PARENT_ROW_RE.match(line):
            parent_entry_count += 1
        parent_lines.append(line)

    if current_block is not None:
        # Unclosed block: keep its text as a block so the caller can decide
        # rather than silently dropping the subgroup.
        blocks.append(
            CheckBlock(
                text="\n".join(current_block) + "\n",
                ordinal=ordinal,
                after_parent_entries=parent_entry_count,
                meta=block_meta,
            )
        )

    parent_text = "\n".join(parent_lines).strip() + "\n"
    return SplitDocument(parent_text=parent_text, blocks=blocks)


def extract_parent_rows(parent_text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for match in PARENT_ROW_RE.finditer(parent_text):
        kind = "normal" if match.group("kind") == "普通明细" else "supplement"
        rows.append(
            {
                "kind": kind,
                "code": match.group("code"),
                "bins": match.group("bin"),
                "raw": match.group(0).strip(),
            }
        )
    return rows


def extract_check_rows(block_text: str) -> list[tuple[str, str]]:
    return [
        (match.group("code"), match.group("bin"))
        for match in CHECK_ROW_RE.finditer(block_text)
    ]
