"""Merge claimed check items into a rereadable Markdown manuscript.

The original item source is the structural record.  Re-rendering from tokens
would normalize away exactly the distinctions this feature must preserve
(marker gaps, blank lines between paragraphs, and nested-list indentation).
The merger therefore reuses each item's verified source slice and substitutes
only the reference-label brackets that the permission table allows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .model import CatalogSegment, CheckItem, ItemRecord, ItemRef, LinkRecord, NoCompliantManuscript, ResolvedLink


@dataclass(frozen=True)
class MergedManuscript:
    markdown: str
    segments: Tuple[CatalogSegment, ...]
    items: Tuple[ItemRecord, ...]
    references: Tuple[str, ...]


def merge_items(
    items: Sequence[CheckItem],
    links: Sequence[ResolvedLink],
    *,
    source_texts: Optional[Dict[int, str]] = None,
    prefer_contiguous: bool = True,
) -> MergedManuscript:
    """Render the items in receipt order and keep their original structures."""
    resolved_by_item: Dict[ItemRef, List[ResolvedLink]] = {}
    for link in links:
        resolved_by_item.setdefault(link.item, []).append(link)

    records: List[ItemRecord] = []
    for order, item in enumerate(items):
        item_links = sorted(resolved_by_item.get(item.ref, []), key=lambda link: link.occurrence.index)
        records.append(
            ItemRecord(
                order=order,
                item=item,
                links=tuple(LinkRecord(link) for link in item_links),
                selected_tight=item.tight,
            )
        )

    segments = _build_segments(records, source_texts or {}, prefer_contiguous)
    markdown = _assemble(segments, len(records))
    references = _reference_lines(records)
    return MergedManuscript(
        markdown=markdown,
        segments=tuple(segments),
        items=tuple(records),
        references=tuple(references),
    )


def _build_segments(
    records: Sequence[ItemRecord],
    source_texts: Dict[int, str],
    prefer_contiguous: bool,
) -> List[CatalogSegment]:
    segments: List[CatalogSegment] = []
    current: List[ItemRecord] = []

    def flush() -> None:
        nonlocal current
        if current:
            rendered = _render_run(current, source_texts)
            segments.append(
                CatalogSegment(
                    index=len(segments),
                    items=tuple(current),
                    markdown=rendered,
                    ordered=True,
                    start=current[0].number,
                    tight=current[0].item.tight,
                    marker=_marker_delimiter(current[0].item.marker),
                )
            )
            current = []

    for record in records:
        if current and prefer_contiguous and _can_join(current[-1], record):
            current.append(record)
            continue
        flush()
        current = [record]
    flush()
    return segments


def _can_join(previous: ItemRecord, following: ItemRecord) -> bool:
    if previous.ref.manual != following.ref.manual or previous.ref.edition != following.ref.edition:
        return False
    if previous.item.tight != following.item.tight:
        return False
    if previous.item.marker[-1] != following.item.marker[-1]:
        return False
    if previous.number is None or following.number is None:
        return True
    return following.number == previous.number + 1


def _render_run(records: Sequence[ItemRecord], source_texts: Dict[int, str]) -> str:
    pieces: List[str] = []
    for record in records:
        text = source_texts.get(record.order)
        if text is None:
            text = _source_text(record)
        if not text.endswith("\n"):
            text += "\n"
        pieces.append(_substitute_links(text, record))
    return "".join(pieces)


def _source_text(record: ItemRecord) -> str:
    # Source text is supplied by the catalog builder.  A missing slice is a
    # programming error, not a reason to fabricate structure.
    raise NoCompliantManuscript(
        message="missing original source for {} edition {} item {}".format(
            record.ref.manual, record.ref.edition, record.number
        )
    )


def _substitute_links(text: str, record: ItemRecord) -> str:
    """Apply granted aliases to the original reference syntax only."""
    result = text
    for link in sorted(record.links, key=lambda entry: entry.link.occurrence.offset, reverse=True):
        occurrence = link.link.occurrence
        selected = link.link.selected_label
        if occurrence.original_label == selected:
            continue
        local = occurrence.offset
        if local < 0 or local >= len(result):
            raise NoCompliantManuscript(
                message="reference link for item {} is outside its original source".format(record.number)
            )
        result = _replace_label(result, local, selected)
    return result


def _replace_label(text: str, start: int, selected: str) -> str:
    close = _matching_close(text, start)
    if close is None:
        return text
    if close + 1 < len(text) and text[close + 1] == "[":
        label_close = _matching_close(text, close + 1)
        if label_close is not None:
            return text[: close + 2] + selected + text[label_close:]
    return text[: close + 1] + "[" + selected + "]" + text[close + 1 :]


def _matching_close(text: str, open_pos: int) -> Optional[int]:
    depth = 0
    index = open_pos
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _reference_lines(records: Sequence[ItemRecord]) -> List[str]:
    definitions: Dict[str, str] = {}
    order: List[str] = []
    for record in records:
        for link in record.links:
            key = link.link.selected_key
            definition = "[{}]: {}".format(link.link.selected_label, link.link.target_url)
            if link.link.title:
                definition += ' "{}"'.format(link.link.title.replace("\\", "\\\\").replace('"', '\\"'))
            previous = definitions.get(key)
            if previous is None:
                definitions[key] = definition
                order.append(key)
            elif previous != definition:
                raise NoCompliantManuscript(
                    message="selected reference name {!r} would define two different links".format(
                        link.link.selected_label
                    )
                )
    return [definitions[key] for key in order]


def _assemble(segments: Sequence[CatalogSegment], item_count: int = 0) -> str:
    # A blank line alone does not separate two ordered runs: CommonMark joins
    # them as one list and makes the whole run loose.  Parenthesized notes are
    # harmless prose and force the next segment to start a fresh list block.
    body_parts: List[str] = []
    for index, segment in enumerate(segments):
        if index:
            body_parts.append("<!-- handover-segment -->")
        body_parts.append(segment.markdown.rstrip("\n"))
    body = "\n\n".join(body_parts)
    refs = _all_reference_lines(segments)
    if refs:
        body += "\n\n" + "\n".join(refs)
    return body.rstrip("\n") + "\n"


def _all_reference_lines(segments: Sequence[CatalogSegment]) -> List[str]:
    records = [record for segment in segments for record in segment.items]
    return _reference_lines(records)


def _marker_delimiter(marker: str) -> str:
    return marker[-1] if marker and marker[-1] in ".)" else "."
