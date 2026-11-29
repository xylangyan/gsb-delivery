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

"""Preview which review line numbers carry over between two versions of a book.

When a new edition of a book is ingested, every occurrence in its table of
contents may continue the review line number of an occurrence in the previous
edition. Editors mark the section code on the target anchor of each XHTML
document with a ``data-lesson`` attribute.

An old line may continue into a new entry only when both sides resolve to a
section, both carry the same ``data-lesson`` code, and either the full table
of contents title paths are identical or the resolved document and anchor are
identical. Each old line continues into at most one new entry and each new
entry takes over at most one old line, and the whole table of contents keeps
as many continuations as possible at the same time. Only old lines whose
destination is the same in every arrangement with that maximal number of
continuations are inherited automatically; the remaining lines are left for
editor confirmation together with the new entries they could still reach.
"""

from typing import Any
from urllib.parse import unquote

from ebooklib.book import EpubBook
from ebooklib.items import EpubHtml, EpubItem
from ebooklib.toc import Link, Section
from ebooklib.utils import parse_html_string

# Reasons why a table of contents entry cannot be located.
MISSING_DOCUMENT = "missing-document"
MISSING_ANCHOR = "missing-anchor"

# Continuation states for an old review line.
INHERIT = "inherit"
CONFIRM = "confirm"


class TocRecord:
    """One flattened occurrence in a table of contents.

    ``path`` is the full title path of the occurrence, including its own
    title. ``item`` and ``anchor`` describe the resolved target, ``code`` is
    the ``data-lesson`` value found on the target anchor. ``reason`` is
    ``None`` when the entry resolves to a document and anchor, otherwise one
    of ``MISSING_DOCUMENT`` or ``MISSING_ANCHOR``.
    """

    def __init__(
        self,
        title: str,
        path: tuple[str, ...],
        href: str,
        item: EpubItem | None,
        anchor: str | None,
        code: str | None,
        reason: str | None,
    ) -> None:
        self.title = title
        self.path = path
        self.href = href
        self.item = item
        self.anchor = anchor
        self.code = code
        self.reason = reason

    @property
    def located(self) -> bool:
        """Whether the entry resolves to a document and anchor."""
        return self.reason is None

    def __repr__(self) -> str:
        return f"<TocRecord:{'/'.join(self.path)}:{self.href}>"


class BodySummary:
    """Reading-order facts about a book's spine.

    ``documents`` lists the content documents referenced from the spine in
    order of first appearance, ``spine_positions`` counts all spine positions
    and ``linear_positions`` counts the positions that take part in the main
    reading order.
    """

    def __init__(self, documents: list[str], spine_positions: int, linear_positions: int) -> None:
        self.documents = documents
        self.spine_positions = spine_positions
        self.linear_positions = linear_positions

    def __repr__(self) -> str:
        return f"<BodySummary:{len(self.documents)} documents:{self.spine_positions} positions>"


class LinePreview:
    """Continuation preview for one old review line.

    ``status`` is ``INHERIT`` when the line continues into ``target`` in
    every maximal arrangement, otherwise ``CONFIRM`` and ``candidates``
    lists the new entries the line may still reach in those arrangements.
    """

    def __init__(
        self,
        line: Any,
        record: TocRecord,
        status: str,
        target: TocRecord | None,
        candidates: tuple[TocRecord, ...],
    ) -> None:
        self.line = line
        self.record = record
        self.status = status
        self.target = target
        self.candidates = candidates

    def __repr__(self) -> str:
        return f"<LinePreview:{self.line}:{self.status}>"


class ReviewPreview:
    """Result of :func:`preview_review_lines`.

    ``records`` holds the flattened table of contents of the new book,
    including entries whose target cannot be located. ``lines`` holds one
    :class:`LinePreview` per old review line. ``body`` summarizes the spine
    of the new book.
    """

    def __init__(self, records: list[TocRecord], lines: list[LinePreview], body: BodySummary) -> None:
        self.records = records
        self.lines = lines
        self.body = body

    def __repr__(self) -> str:
        inherited = sum(1 for line in self.lines if line.status == INHERIT)
        return f"<ReviewPreview:{inherited}/{len(self.lines)} lines inherited>"


def _iter_toc(entries: Any, path: tuple[str, ...]):
    for entry in entries:
        if isinstance(entry, tuple):
            section, children = entry
            sub_path = path + (section.title,)
            if getattr(section, "href", ""):
                yield sub_path, section.href
            yield from _iter_toc(children, sub_path)
        elif isinstance(entry, Section):
            if entry.href:
                yield path + (entry.title,), entry.href
        elif isinstance(entry, Link):
            yield path + (entry.title,), entry.href
        elif isinstance(entry, EpubHtml):
            yield path + (entry.title,), entry.get_name()


class _AnchorIndex:
    """Resolves ``document#anchor`` targets against the items of one book."""

    def __init__(self, book: EpubBook) -> None:
        self.book = book
        self._trees: dict[str, Any] = {}

    def _tree(self, item: EpubItem):
        key = item.get_id() or item.get_name()
        if key not in self._trees:
            self._trees[key] = parse_html_string(item.content)
        return self._trees[key]

    def find_item(self, file_name: str) -> EpubItem | None:
        item = self.book.get_item_with_href(file_name)
        if item is None:
            item = self.book.get_item_with_href(unquote(file_name))
        return item

    def find_code(self, item: EpubItem, anchor: str | None) -> tuple[bool, str | None]:
        tree = self._tree(item)
        if not anchor:
            return True, tree.get("data-lesson")
        for element in tree.iter():
            if element.get("id") == anchor or element.get("id") == unquote(anchor):
                return True, element.get("data-lesson")
        return False, None


def flatten_toc(book: EpubBook) -> list[TocRecord]:
    """Flattens a book's table of contents into located records.

    Every occurrence keeps its full title path. Entries whose target document
    or anchor cannot be found are kept as well, with ``reason`` set.
    """
    index = _AnchorIndex(book)
    records = []

    for path, href in _iter_toc(book.toc, ()):
        file_name, _, anchor = href.partition("#")
        item = index.find_item(file_name) if file_name else None

        if item is None:
            records.append(TocRecord(path[-1], path, href, None, anchor or None, None, MISSING_DOCUMENT))
            continue

        found, code = index.find_code(item, anchor or None)
        if not found:
            records.append(TocRecord(path[-1], path, href, item, anchor, None, MISSING_ANCHOR))
        else:
            records.append(TocRecord(path[-1], path, href, item, anchor or None, code, None))

    return records


def summarize_body(book: EpubBook) -> BodySummary:
    """Summarizes the spine of a book into reading-order facts."""
    documents = []
    seen = set()
    linear_positions = 0

    for entry in book.spine:
        if isinstance(entry, tuple):
            idref, linear = entry
        else:
            idref, linear = entry, "yes"

        if isinstance(idref, EpubItem):
            item = idref
            if not item.is_linear:
                linear = "no"
        else:
            item = book.get_item_with_id(idref)

        if linear != "no":
            linear_positions += 1

        if isinstance(item, EpubHtml) and item.get_name() not in seen:
            seen.add(item.get_name())
            documents.append(item.get_name())

    return BodySummary(documents, len(book.spine), linear_positions)


def _matching_size(adjacency: list[tuple[int, ...]], skip_left: int = -1, skip_right: int = -1) -> int:
    match_right: dict[int, int] = {}

    def augment(left: int, seen: set[int]) -> bool:
        for right in adjacency[left]:
            if right == skip_right or right in seen:
                continue
            seen.add(right)
            if right not in match_right or augment(match_right[right], seen):
                match_right[right] = left
                return True
        return False

    size = 0
    for left in range(len(adjacency)):
        if left != skip_left and augment(left, set()):
            size += 1
    return size


def _continuations(old_records: list[TocRecord], new_records: list[TocRecord]) -> list[set[int]]:
    """For every old record, the new records it continues into in some maximal arrangement."""
    adjacency = []
    for old in old_records:
        edges = []
        if old.located and old.code is not None:
            for position, new in enumerate(new_records):
                if not new.located or new.code != old.code:
                    continue
                same_path = new.path == old.path
                same_target = (
                    new.item is not None
                    and old.item is not None
                    and new.item.get_name() == old.item.get_name()
                    and new.anchor == old.anchor
                )
                if same_path or same_target:
                    edges.append(position)
        adjacency.append(tuple(edges))

    best = _matching_size(adjacency)
    continuations = []
    for left, edges in enumerate(adjacency):
        allowed = set()
        for right in edges:
            if _matching_size(adjacency, skip_left=left, skip_right=right) + 1 == best:
                allowed.add(right)
        continuations.append(allowed)
    return continuations


def preview_review_lines(old_book: EpubBook, new_book: EpubBook, old_lines: Any = None) -> ReviewPreview:
    """Previews how review line numbers continue from an old to a new edition.

    :Args:
      - old_book: the previous edition, whose flattened table of contents
        occurrences carry the review line numbers
      - new_book: the new edition being ingested
      - old_lines: review line numbers aligned with ``flatten_toc(old_book)``;
        defaults to 1-based positions (optional)

    :Returns:
      A :class:`ReviewPreview` with the flattened new table of contents, one
      :class:`LinePreview` per old line and a summary of the new book's spine.
    """
    old_records = flatten_toc(old_book)
    new_records = flatten_toc(new_book)

    if old_lines is None:
        old_lines = list(range(1, len(old_records) + 1))
    old_lines = list(old_lines)
    if len(old_lines) != len(old_records):
        raise ValueError("old_lines must align with the flattened old table of contents")

    continuations = _continuations(old_records, new_records)

    lines = []
    for line, record, allowed in zip(old_lines, old_records, continuations, strict=True):
        candidates = tuple(new_records[position] for position in sorted(allowed))
        if len(candidates) == 1:
            lines.append(LinePreview(line, record, INHERIT, candidates[0], candidates))
        else:
            lines.append(LinePreview(line, record, CONFIRM, None, candidates))

    return ReviewPreview(new_records, lines, summarize_body(new_book))
