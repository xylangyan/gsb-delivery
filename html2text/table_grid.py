"""Grid-faithful HTML table model with small-window queries.

This module is the root-cause fix for merged tables converted by
:mod:`html2text`.  A table is placed on a logical grid where every
``<td>``/``<th>`` owns its origin coordinate and the whole rectangle of its
``colspan``/``rowspan``.  Downstream consumers can:

* render column-stable Markdown (every logical column keeps its slot, and
  literal ``|`` characters inside cell bodies are escaped);
* export JSON data that points each cell back at its original HTML position;
* reorganize a small :class:`TableWindow` (a few rows/columns) of an
  already parsed page in O(window area) instead of rebuilding the whole
  table;
* query a single coordinate with :meth:`TableGrid.point`.

Coordinate slots have three kinds:

``origin``
    A real ``<td>``/``<th>`` owns the coordinate.  Its rendered body is
    stored once on the cell record; ``empty`` marks a real but blank cell
    (``<td></td>``).
``covered``
    The coordinate lies inside a span of another cell; ``owner`` names the
    origin coordinate whose body is the source.
``missing``
    No cell element and no span covers the coordinate.  This is a genuinely
    absent grid slot and is therefore distinguishable from a blank real
    cell.
"""

from __future__ import annotations

import re
import unicodedata
from array import array
from html.parser import HTMLParser
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

__all__ = [
    "ORIGIN",
    "COVERED",
    "MISSING",
    "REFERENCE",
    "EMPTY",
    "REPEAT",
    "CellSource",
    "Cell",
    "Slot",
    "TableGrid",
    "TableWindow",
    "TablePage",
    "parse_tables",
    "parse_markdown_tables",
    "read_markdown_grid",
    "markdown_from_html",
]

ORIGIN = "origin"
COVERED = "covered"
MISSING = "missing"

# Covered-slot rendering styles.
REFERENCE = "reference"
EMPTY = "empty"
REPEAT = "repeat"

DEFAULT_MARKER_TEMPLATE = "↩R{origin_row_1}C{origin_col_1}"

# Defensive ceiling for a single span so pathological attributes cannot
# request a gigabyte grid.  Legitimate tables stay far below this.
MAX_SPAN = 100_000

CellConverter = Callable[[str], str]


class CellSource(NamedTuple):
    """Original HTML location of a cell's start tag."""

    table_index: int
    row: int
    column: int
    tr_index: int
    cell_index: int
    tag: str
    line: int
    column_offset: int
    offset: int


class _CellSpec:
    __slots__ = (
        "tag",
        "tr_index",
        "cell_index",
        "line",
        "column_offset",
        "offset",
        "colspan",
        "rowspan",
        "inner_start",
        "inner_end",
        "text",
    )

    def __init__(
        self,
        tag: str,
        tr_index: int,
        cell_index: int,
        line: int,
        column_offset: int,
        offset: int,
        colspan: int,
        rowspan: int,
        inner_start: int,
    ) -> None:
        self.tag = tag
        self.tr_index = tr_index
        self.cell_index = cell_index
        self.line = line
        self.column_offset = column_offset
        self.offset = offset
        self.colspan = colspan
        self.rowspan = rowspan
        self.inner_start = inner_start
        self.inner_end: Optional[int] = None
        self.text: Optional[str] = None


class _RowSpec:
    __slots__ = ("tr_index", "cells")

    def __init__(self, tr_index: int) -> None:
        self.tr_index = tr_index
        self.cells: List[_CellSpec] = []


class _TableBuilder:
    __slots__ = (
        "table_index",
        "parent_index",
        "source_start",
        "source_end",
        "rows",
        "row",
        "cell",
        "tr_count",
        "cell_index_in_row",
        "caption_start",
        "caption_end",
    )

    def __init__(
        self,
        table_index: int,
        parent_index: Optional[int],
        source_start: int,
    ) -> None:
        self.table_index = table_index
        self.parent_index = parent_index
        self.source_start = source_start
        self.source_end: int = -1
        self.rows: List[_RowSpec] = []
        self.row: Optional[_RowSpec] = None
        self.cell: Optional[_CellSpec] = None
        self.tr_count = 0
        self.cell_index_in_row = 0
        self.caption_start: Optional[int] = None
        self.caption_end: Optional[int] = None


def _span_value(value: Optional[str], default: int = 1) -> int:
    if value is None:
        return default
    digits = ""
    for char in str(value).strip():
        if char.isdigit():
            digits += char
        elif digits:
            break
    if not digits:
        return default
    number = int(digits)
    if number < 1:
        return default
    return min(number, MAX_SPAN)


def _tag_end_offset(source: str, start: int) -> int:
    """Return the offset just past the ``>`` closing the tag at ``start``."""
    quote: Optional[str] = None
    index = start
    length = len(source)
    while index < length:
        char = source[index]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == ">":
            return index + 1
        index += 1
    return length


def _default_cell_converter() -> CellConverter:
    # A reused converter keeps the scale path fast; each cell fragment is a
    # complete table-cell inner HTML and handle() resets per document.
    from . import HTML2Text

    converter = HTML2Text(bodywidth=0)
    converter.table_grid = False
    converter.pad_tables = False
    converter.wrap_tables = False
    return converter.handle


class _TableExtractor(HTMLParser):
    """Structural extraction of every ``<table>`` in one HTML document."""

    def __init__(self, source: str, cell_converter: CellConverter) -> None:
        super().__init__(convert_charrefs=False)
        self.source = source
        self.cell_converter = cell_converter
        self.grids: List[TableGrid] = []
        self.stack: List[_TableBuilder] = []
        self.table_seq = 0
        self.line_starts = self._index_line_starts(source)

    @staticmethod
    def _index_line_starts(source: str) -> List[int]:
        starts = [0]
        for index, char in enumerate(source):
            if char == "\n":
                starts.append(index + 1)
        return starts

    def _absolute_offset(self, position: Tuple[int, int]) -> int:
        line, column = position
        base = self.line_starts[line - 1] if 0 < line <= len(self.line_starts) else 0
        return base + column

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        offset = self._absolute_offset(self.getpos())
        if tag == "table":
            parent = self.stack[-1].table_index if self.stack else None
            builder = _TableBuilder(self.table_seq, parent, offset)
            self.table_seq += 1
            self.stack.append(builder)
            return

        if not self.stack:
            return
        builder = self.stack[-1]

        if tag == "caption":
            builder.caption_start = _tag_end_offset(self.source, offset)
            return

        if tag == "tr":
            if builder.cell is not None:
                self._close_cell(builder, offset)
            if builder.row is not None:
                builder.rows.append(builder.row)
            builder.row = _RowSpec(builder.tr_count)
            builder.tr_count += 1
            builder.cell_index_in_row = 0
            return

        if tag in ("td", "th"):
            if builder.row is None:
                builder.row = _RowSpec(builder.tr_count)
                builder.tr_count += 1
                builder.cell_index_in_row = 0
            if builder.cell is not None:
                # Implicit close of a cell that omitted its end tag.
                self._close_cell(builder, offset)
            attributes = dict(attrs)
            spec = _CellSpec(
                tag=tag,
                tr_index=builder.row.tr_index,
                cell_index=builder.cell_index_in_row,
                line=self.getpos()[0],
                column_offset=self.getpos()[1],
                offset=offset,
                colspan=_span_value(attributes.get("colspan")),
                rowspan=_span_value(attributes.get("rowspan")),
                inner_start=_tag_end_offset(self.source, offset),
            )
            builder.cell = spec
            builder.row.cells.append(spec)
            builder.cell_index_in_row += 1

    def handle_endtag(self, tag: str) -> None:
        offset = self._absolute_offset(self.getpos())
        if tag == "table" and self.stack:
            builder = self.stack.pop()
            if builder.cell is not None:
                self._close_cell(builder, offset)
            if builder.row is not None:
                builder.rows.append(builder.row)
                builder.row = None
            builder.source_end = _tag_end_offset(self.source, offset)
            self.grids.append(
                TableGrid._from_builder(builder, self.source, self.cell_converter)
            )
            return

        if not self.stack:
            return
        builder = self.stack[-1]
        if tag == "caption":
            builder.caption_end = offset
            return
        if tag == "tr":
            if builder.cell is not None:
                self._close_cell(builder, offset)
            if builder.row is not None:
                builder.rows.append(builder.row)
                builder.row = None
        elif tag in ("td", "th") and builder.cell is not None:
            self._close_cell(builder, offset)

    def _close_cell(self, builder: _TableBuilder, end_offset: int) -> None:
        spec = builder.cell
        if spec is not None and spec.inner_end is None:
            spec.inner_end = end_offset
        builder.cell = None


def parse_tables(
    html: str, cell_converter: Optional[CellConverter] = None
) -> List[TableGrid]:
    """Parse every table group in ``html`` into :class:`TableGrid` objects."""
    converter = cell_converter or _default_cell_converter()
    extractor = _TableExtractor(html, converter)
    extractor.feed(html)
    extractor.feed("")
    # HTMLParser does not synthesize end tags for elements left open at EOF;
    # finalize any remaining table builders so malformed real-world tables
    # are still placed on the grid instead of falling back silently.
    end_offset = len(html)
    while extractor.stack:
        builder = extractor.stack.pop()
        if builder.cell is not None:
            extractor._close_cell(builder, end_offset)
        if builder.row is not None:
            builder.rows.append(builder.row)
            builder.row = None
        builder.source_end = end_offset
        extractor.grids.append(TableGrid._from_builder(builder, html, converter))
    return sorted(extractor.grids, key=lambda grid: grid.table_index)


def normalize_cell_text(markdown: str) -> str:
    """Flatten converted cell Markdown to one table line with escaped pipes."""
    text = markdown.strip().replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]*\n[ \t]*", "<br>", text)
    text = re.sub(r" {2,}", " ", text)
    return escape_table_pipes(text)


def escape_table_pipes(text: str) -> str:
    return re.sub(r"(?<!\\)\|", r"\\|", text)


def visual_length(text: str) -> int:
    """Display width of a cell line.

    ``<br>`` is a Markdown line break and contributes no width; East Asian
    wide/fullwidth characters count as two columns so padded Chinese tables
    stay aligned.
    """
    plain = text.replace("<br>", "")
    width = 0
    for char in plain:
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


class Slot:
    """One coordinate of a :class:`TableGrid` or :class:`TableWindow`."""

    __slots__ = ("grid", "row", "col", "kind", "cell_id", "owner_row", "owner_col")

    def __init__(
        self,
        grid: "TableGrid",
        row: int,
        col: int,
        kind: str,
        cell_id: int,
        owner_row: Optional[int],
        owner_col: Optional[int],
    ) -> None:
        self.grid = grid
        self.row = row
        self.col = col
        self.kind = kind
        self.cell_id = cell_id
        self.owner_row = owner_row
        self.owner_col = owner_col

    @property
    def state(self) -> str:
        """Vocabulary alias: ``empty`` for a real blank origin cell."""
        if self.kind == ORIGIN and self.empty:
            return "empty"
        return self.kind

    @property
    def empty(self) -> bool:
        return self.kind == ORIGIN and self.grid.cell_text(self.cell_id).strip() == ""

    @property
    def text(self) -> Optional[str]:
        if self.kind == MISSING:
            return None
        return self.grid.cell_text(self.cell_id)

    @property
    def display_text(self) -> str:
        if self.kind == MISSING:
            return ""
        return self.grid.cell_line(self.cell_id)

    def owner(self) -> Optional[Tuple[int, int]]:
        if self.owner_row is None or self.owner_col is None:
            return None
        return self.owner_row, self.owner_col

    def owner_cell(self) -> Optional["Cell"]:
        if self.cell_id < 0:
            return None
        return Cell(self.grid, self.cell_id)

    def source(self) -> Optional[CellSource]:
        if self.kind == MISSING or self.cell_id < 0:
            return None
        return self.grid.cell_source(self.cell_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "row": self.row,
            "col": self.col,
            "kind": self.kind,
            "state": self.state,
            "empty": self.empty if self.kind == ORIGIN else False,
            "cell_id": self.cell_id if self.cell_id >= 0 else None,
            "owner_row": self.owner_row,
            "owner_col": self.owner_col,
        }

    def __repr__(self) -> str:
        return (
            "Slot(row={}, col={}, kind={}".format(self.row, self.col, self.kind)
            + (
                ", owner=({},{})".format(self.owner_row, self.owner_col)
                if self.kind == COVERED
                else ""
            )
            + ")"
        )


class Cell:
    """A real HTML cell (origin of one span rectangle)."""

    __slots__ = ("grid", "cell_id")

    def __init__(self, grid: "TableGrid", cell_id: int) -> None:
        self.grid = grid
        self.cell_id = cell_id

    @property
    def id(self) -> int:
        return self.cell_id

    @property
    def text(self) -> str:
        return self.grid.cell_text(self.cell_id)

    @property
    def line_text(self) -> str:
        return self.grid.cell_line(self.cell_id)

    @property
    def row(self) -> int:
        return self.grid._origin_row[self.cell_id]

    @property
    def col(self) -> int:
        return self.grid._origin_col[self.cell_id]

    @property
    def rowspan(self) -> int:
        return self.grid._rowspan[self.cell_id]

    @property
    def colspan(self) -> int:
        return self.grid._colspan[self.cell_id]

    @property
    def tag(self) -> str:
        return "th" if self.grid._tag_th[self.cell_id] else "td"

    @property
    def tr_index(self) -> int:
        return self.grid._tr_index[self.cell_id]

    @property
    def cell_index(self) -> int:
        return self.grid._cell_index[self.cell_id]

    @property
    def is_header(self) -> bool:
        return bool(self.grid._tag_th[self.cell_id])

    @property
    def is_empty(self) -> bool:
        return self.text.strip() == ""

    @property
    def rect(self) -> Tuple[int, int, int, int]:
        return (
            self.row,
            self.col,
            self.row + self.rowspan,
            self.col + self.colspan,
        )

    def source(self) -> CellSource:
        return self.grid.cell_source(self.cell_id)

    def to_dict(self) -> Dict[str, Any]:
        source = self.source()
        return {
            "id": self.cell_id,
            "row": self.row,
            "col": self.col,
            "rowspan": self.rowspan,
            "colspan": self.colspan,
            "tag": self.tag,
            "header": self.is_header,
            "empty": self.is_empty,
            "text": self.text,
            "source": source._asdict(),
        }

    def __repr__(self) -> str:
        return "Cell(id={}, at=({},{}) {}x{})".format(
            self.cell_id, self.row, self.col, self.rowspan, self.colspan
        )


class TableGrid:
    """A single ``<table>`` group placed on its logical grid."""

    def __init__(self) -> None:
        self.table_index = 0
        self.parent_index: Optional[int] = None
        self.source_start = 0
        self.source_end = 0
        self.caption = ""
        self.nrows = 0
        self.ncols = 0
        self._owners = array("i")
        self._texts: List[str] = []
        self._origin_row = array("i")
        self._origin_col = array("i")
        self._rowspan = array("i")
        self._colspan = array("i")
        self._tr_index = array("i")
        self._cell_index = array("i")
        self._line = array("i")
        self._column_offset = array("i")
        self._offset = array("i")
        self._tag_th = bytearray()
        self._line_cache: Dict[int, str] = {}

    @classmethod
    def from_html(
        cls, html: str, cell_converter: Optional[CellConverter] = None
    ) -> "TableGrid":
        """Parse one table fragment (or the first table of a document)."""
        grids = parse_tables(html, cell_converter)
        if not grids:
            return cls()
        return grids[0]

    @classmethod
    def _from_builder(
        cls,
        builder: _TableBuilder,
        source: str,
        cell_converter: CellConverter,
    ) -> "TableGrid":
        grid = cls()
        grid.table_index = builder.table_index
        grid.parent_index = builder.parent_index
        grid.source_start = builder.source_start
        grid.source_end = builder.source_end
        if builder.caption_start is not None and builder.caption_end is not None:
            caption_html = source[builder.caption_start : builder.caption_end]
            grid.caption = normalize_cell_text(cell_converter(caption_html))

        row_owners: List[Any] = []
        active: Dict[int, List[Any]] = {}

        for row_index, row in enumerate(builder.rows):
            owners = array("i")

            def ensure_length(length: int) -> None:
                while len(owners) < length:
                    owners.append(-1)

            # Columns whose spans from earlier rows cover this row.
            vertical = {
                column: entry[0] for column, entry in active.items() if entry[1] > 0
            }
            cursor = 0

            for spec in row.cells:
                while cursor in vertical:
                    ensure_length(cursor + 1)
                    owners[cursor] = vertical[cursor]
                    cursor += 1

                colspan = spec.colspan
                rowspan = spec.rowspan
                ensure_length(cursor + colspan)

                cell_id = len(grid._texts)
                if spec.text is None:
                    inner_end = spec.inner_end or spec.inner_start
                    inner = source[spec.inner_start : inner_end]
                    spec.text = cell_converter(inner)
                grid._texts.append(spec.text)
                grid._origin_row.append(row_index)
                grid._origin_col.append(cursor)
                grid._rowspan.append(rowspan)
                grid._colspan.append(colspan)
                grid._tr_index.append(spec.tr_index)
                grid._cell_index.append(spec.cell_index)
                grid._line.append(spec.line)
                grid._column_offset.append(spec.column_offset)
                grid._offset.append(spec.offset)
                is_th = spec.tag == "th"
                grid._tag_th.append(1 if is_th else 0)

                for offset in range(colspan):
                    owners[cursor + offset] = cell_id

                if rowspan > 1:
                    for offset in range(colspan):
                        active[cursor + offset] = [cell_id, rowspan - 1]

                cursor += colspan

            for column, owner_id in vertical.items():
                ensure_length(column + 1)
                if owners[column] == -1:
                    owners[column] = owner_id

            # Consume one future row from the spans that covered THIS row.
            # Spans newly registered above start counting on later rows.
            for column in vertical:
                entry = active.get(column)
                if entry is None:
                    continue
                entry[1] -= 1
                if entry[1] <= 0:
                    del active[column]

            row_owners.append(owners)

        grid.nrows = len(row_owners)
        grid.ncols = max((len(owners) for owners in row_owners), default=0)
        for owners in row_owners:
            while len(owners) < grid.ncols:
                owners.append(-1)
        grid._owners = array("i")
        for owners in row_owners:
            grid._owners.extend(owners)

        return grid

    def cell_text(self, cell_id: int) -> str:
        return self._texts[cell_id]

    def cell_line(self, cell_id: int) -> str:
        line = self._line_cache.get(cell_id)
        if line is None:
            line = normalize_cell_text(self._texts[cell_id])
            self._line_cache[cell_id] = line
        return line

    def cell_source(self, cell_id: int) -> CellSource:
        return CellSource(
            table_index=self.table_index,
            row=self._origin_row[cell_id],
            column=self._origin_col[cell_id],
            tr_index=self._tr_index[cell_id],
            cell_index=self._cell_index[cell_id],
            tag="th" if self._tag_th[cell_id] else "td",
            line=self._line[cell_id],
            column_offset=self._column_offset[cell_id],
            offset=self._offset[cell_id],
        )

    def cell(self, cell_id: int) -> Cell:
        return Cell(self, cell_id)

    def point(self, row: int, col: int) -> Slot:
        """Return the slot at logical coordinate ``(row, col)``."""
        if not (0 <= row < self.nrows and 0 <= col < self.ncols):
            raise IndexError(
                "grid coordinate ({}, {}) out of range {}x{}".format(
                    row, col, self.nrows, self.ncols
                )
            )
        return self._slot(row, col)

    def at(self, row: int, col: int) -> Slot:
        return self.point(row, col)

    def _slot(self, row: int, col: int) -> Slot:
        cell_id = self._owners[row * self.ncols + col]
        if cell_id < 0:
            return Slot(self, row, col, MISSING, -1, None, None)
        owner_row = self._origin_row[cell_id]
        owner_col = self._origin_col[cell_id]
        kind = ORIGIN if owner_row == row and owner_col == col else COVERED
        return Slot(self, row, col, kind, cell_id, owner_row, owner_col)

    def window(
        self,
        row_start: int = 0,
        col_start: int = 0,
        row_end: Optional[int] = None,
        col_end: Optional[int] = None,
        *,
        height: Optional[int] = None,
        width: Optional[int] = None,
    ) -> TableWindow:
        """Reorganize a small rectangle of this already parsed grid.

        Bounds are clamped to the grid.  ``row_end``/``col_end`` are
        inclusive; alternatively pass ``height``/``width`` with the start.
        """
        if self.nrows == 0 or self.ncols == 0:
            return TableWindow(self, 0, 0, -1, -1)
        if row_end is None:
            row_end = row_start + height - 1 if height is not None else self.nrows - 1
        if col_end is None:
            col_end = col_start + width - 1 if width is not None else self.ncols - 1
        row_start = max(0, min(row_start, self.nrows - 1))
        col_start = max(0, min(col_start, self.ncols - 1))
        row_end = max(row_start, min(row_end, self.nrows - 1))
        col_end = max(col_start, min(col_end, self.ncols - 1))
        return TableWindow(self, row_start, col_start, row_end, col_end)

    def coordinates(self) -> Iterable[Tuple[int, int]]:
        for row in range(self.nrows):
            for col in range(self.ncols):
                yield row, col

    def render_markdown(
        self,
        *,
        pad: bool = False,
        covered_style: str = REFERENCE,
        marker_template: str = DEFAULT_MARKER_TEMPLATE,
        missing_marker: str = "",
        header: bool = True,
    ) -> str:
        """Render the whole grid as column-stable Markdown."""
        if self.nrows == 0 or self.ncols == 0:
            return self.caption
        table = _render_selection(
            self,
            range(self.nrows),
            range(self.ncols),
            pad=pad,
            covered_style=covered_style,
            marker_template=marker_template,
            missing_marker=missing_marker,
            header=header,
        )
        if self.caption:
            return self.caption + "\n\n" + table
        return table

    def to_markdown(self, **kwargs: Any) -> str:
        return self.render_markdown(**kwargs)

    def to_dict(self) -> Dict[str, Any]:
        cells = [self.cell(cell_id).to_dict() for cell_id in range(len(self._texts))]
        grid = [
            [self._slot(row, col).to_dict() for col in range(self.ncols)]
            for row in range(self.nrows)
        ]
        return {
            "table_index": self.table_index,
            "parent_table_index": self.parent_index,
            "source_start": self.source_start,
            "source_end": self.source_end,
            "caption": self.caption,
            "nrows": self.nrows,
            "ncols": self.ncols,
            "cells": cells,
            "grid": grid,
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        import json

        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def __len__(self) -> int:
        return self.nrows * self.ncols

    def __repr__(self) -> str:
        return "TableGrid(table={}, rows={}, cols={}, cells={})".format(
            self.table_index, self.nrows, self.ncols, len(self._texts)
        )


class TableWindow:
    """A dense rectangular slice of a :class:`TableGrid`.

    Every coordinate in the rectangle has a :class:`Slot`, so covered and
    missing positions stay distinguishable.  ``sources`` lists each
    same-source origin body exactly once, including origins anchored outside
    the window whose spans reach into it.
    """

    __slots__ = (
        "grid",
        "row_start",
        "col_start",
        "row_end",
        "col_end",
        "slots",
        "source_ids",
    )

    def __init__(
        self,
        grid: TableGrid,
        row_start: int,
        col_start: int,
        row_end: int,
        col_end: int,
    ) -> None:
        self.grid = grid
        self.row_start = row_start
        self.col_start = col_start
        self.row_end = row_end
        self.col_end = col_end
        self.slots: List[List[Slot]] = []
        seen = set()
        source_ids: List[int] = []
        for row in range(row_start, row_end + 1):
            slot_row: List[Slot] = []
            for col in range(col_start, col_end + 1):
                slot = grid._slot(row, col)
                slot_row.append(slot)
                if slot.cell_id >= 0 and slot.cell_id not in seen:
                    seen.add(slot.cell_id)
                    source_ids.append(slot.cell_id)
            self.slots.append(slot_row)
        self.source_ids = source_ids

    @property
    def nrows(self) -> int:
        return len(self.slots)

    @property
    def ncols(self) -> int:
        return len(self.slots[0]) if self.slots else 0

    @property
    def rows(self) -> range:
        return range(self.row_start, self.row_end + 1)

    @property
    def cols(self) -> range:
        return range(self.col_start, self.col_end + 1)

    def sources(self) -> List[Cell]:
        """Origin cells whose body appears in this window, once each."""
        return [self.grid.cell(cell_id) for cell_id in self.source_ids]

    def source_dicts(self) -> List[Dict[str, Any]]:
        return [self.grid.cell(cell_id).to_dict() for cell_id in self.source_ids]

    def markdown(
        self,
        *,
        pad: bool = False,
        covered_style: str = REFERENCE,
        marker_template: str = DEFAULT_MARKER_TEMPLATE,
        missing_marker: str = "",
        header: bool = True,
    ) -> str:
        if not self.slots:
            return ""
        return _render_selection(
            self.grid,
            self.rows,
            self.cols,
            pad=pad,
            covered_style=covered_style,
            marker_template=marker_template,
            missing_marker=missing_marker,
            header=header,
            window=self,
        )

    def handover_markdown(
        self,
        *,
        pad: bool = False,
        covered_style: str = REFERENCE,
        marker_template: str = DEFAULT_MARKER_TEMPLATE,
        missing_marker: str = "",
    ) -> str:
        """Window table plus a single source note for external origins."""
        table = self.markdown(
            pad=pad,
            covered_style=covered_style,
            marker_template=marker_template,
            missing_marker=missing_marker,
        )
        external = [
            cell
            for cell in self.sources()
            if not (
                self.row_start <= cell.row <= self.row_end
                and self.col_start <= cell.col <= self.col_end
            )
        ]
        if not external:
            return table
        notes = ["", "来源格（正文仅出现一次）："]
        for cell in external:
            source = cell.source()
            notes.append(
                "- R{}C{} [{}@HTML-L{}] {}".format(
                    cell.row + 1,
                    cell.col + 1,
                    cell.tag,
                    source.line,
                    cell.line_text,
                )
            )
        return table + "\n" + "\n".join(notes)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "table_index": self.grid.table_index,
            "window": {
                "row_start": self.row_start,
                "col_start": self.col_start,
                "row_end": self.row_end,
                "col_end": self.col_end,
            },
            "nrows": self.nrows,
            "ncols": self.ncols,
            "slots": [[slot.to_dict() for slot in slot_row] for slot_row in self.slots],
            "sources": self.source_dicts(),
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        import json

        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def __repr__(self) -> str:
        return "TableWindow(table={}, rows={}..{}, cols={}..{})".format(
            self.grid.table_index,
            self.row_start,
            self.row_end,
            self.col_start,
            self.col_end,
        )


class TablePage:
    """All table groups found in one HTML document (an existing web page)."""

    def __init__(self, html: str, tables: Sequence[TableGrid]) -> None:
        self.html = html
        self.tables: List[TableGrid] = list(tables)

    @classmethod
    def from_html(
        cls, html: str, cell_converter: Optional[CellConverter] = None
    ) -> "TablePage":
        return cls(html, parse_tables(html, cell_converter))

    @property
    def top_level_tables(self) -> List[TableGrid]:
        return [grid for grid in self.tables if grid.parent_index is None]

    def window(
        self,
        table: int = 0,
        row_start: int = 0,
        col_start: int = 0,
        row_end: Optional[int] = None,
        col_end: Optional[int] = None,
        **kwargs: Any,
    ) -> TableWindow:
        return self.tables[table].window(
            row_start, col_start, row_end, col_end, **kwargs
        )

    def point(self, table: int, row: int, col: int) -> Slot:
        return self.tables[table].point(row, col)

    def markdown(
        self,
        *,
        pad: bool = False,
        covered_style: str = REFERENCE,
        top_level_only: bool = True,
        **kwargs: Any,
    ) -> str:
        grids = self.top_level_tables if top_level_only else self.tables
        return "\n\n".join(
            grid.render_markdown(pad=pad, covered_style=covered_style, **kwargs)
            for grid in grids
            if grid.nrows and grid.ncols
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "table_count": len(self.tables),
            "tables": [grid.to_dict() for grid in self.tables],
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        import json

        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def __repr__(self) -> str:
        return "TablePage(tables={})".format(len(self.tables))


def _marker_text(template: str, slot: Slot, grid: TableGrid) -> str:
    owner_row = slot.owner_row if slot.owner_row is not None else slot.row
    owner_col = slot.owner_col if slot.owner_col is not None else slot.col
    return template.format(
        row=slot.row,
        col=slot.col,
        origin_row=owner_row,
        origin_col=owner_col,
        origin_row_1=owner_row + 1,
        origin_col_1=owner_col + 1,
    )


def _slot_display(
    grid: TableGrid,
    slot: Slot,
    covered_style: str,
    marker_template: str,
    missing_marker: str,
) -> str:
    if slot.kind == MISSING:
        return missing_marker
    if slot.kind == ORIGIN:
        return grid.cell_line(slot.cell_id)
    if covered_style == EMPTY:
        return ""
    if covered_style == REPEAT:
        return grid.cell_line(slot.cell_id)
    return _marker_text(marker_template, slot, grid)


def _render_selection(
    grid: TableGrid,
    rows: Sequence[int],
    cols: Sequence[int],
    *,
    pad: bool,
    covered_style: str,
    marker_template: str,
    missing_marker: str,
    header: bool,
    window: Optional[TableWindow] = None,
) -> str:
    row_list = list(rows)
    col_list = list(cols)
    if not row_list or not col_list:
        return ""

    matrix: List[List[str]] = []
    for row_index, row in enumerate(row_list):
        rendered_row: List[str] = []
        for col_index, col in enumerate(col_list):
            if window is not None:
                slot = window.slots[row_index][col_index]
            else:
                slot = grid._slot(row, col)
            rendered_row.append(
                _slot_display(
                    grid, slot, covered_style, marker_template, missing_marker
                )
            )
        matrix.append(rendered_row)

    col_count = len(col_list)
    if pad:
        widths = [
            max(
                visual_length(matrix[row_index][col_index])
                for row_index in range(len(matrix))
            )
            for col_index in range(col_count)
        ]
        lines: List[str] = []
        for row_index, cells in enumerate(matrix):
            padded = []
            for col_index, text in enumerate(cells):
                width = widths[col_index]
                padding = max(0, width - visual_length(text))
                padded.append(text + " " * padding)
            lines.append("| " + " | ".join(padded) + " |")
            if header and row_index == 0:
                separator = "|".join(
                    "-" * (widths[col_index] + 2) for col_index in range(col_count)
                )
                lines.append("|" + separator + "|")
        return "\n".join(lines)

    lines = []
    for row_index, cells in enumerate(matrix):
        lines.append("| " + " | ".join(cells) + " |")
        if header and row_index == 0:
            lines.append("|" + "|".join(["---"] * col_count) + "|")
    return "\n".join(lines)


def _split_markdown_row(line: str) -> List[str]:
    stripped = line.strip()
    if stripped.startswith("|") and not stripped.startswith("\\|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    cells: List[str] = []
    current: List[str] = []
    escaped = False
    for char in stripped:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        elif char == "|":
            cells.append("".join(current))
            current = []
        else:
            current.append(char)
    cells.append("".join(current))
    return [cell.replace("\\|", "|").strip() for cell in cells]


def _is_separator_row(cells: Sequence[str]) -> bool:
    if not cells:
        return False
    return all(bool(re.fullmatch(r":?-{2,}:?", cell.strip())) for cell in cells)


def parse_markdown_tables(markdown: str) -> List[List[List[str]]]:
    """Parse every pipe table in Markdown into rows of unescaped cells.

    This is the column re-reading checker: every returned row of a table has
    the same number of columns.  Separator rows (``|---|``) are omitted.
    """
    tables: List[List[List[str]]] = []
    current: List[List[str]] = []
    for line in markdown.split("\n"):
        if "|" not in line:
            if current:
                tables.append(current)
                current = []
            continue
        cells = _split_markdown_row(line)
        if _is_separator_row(cells):
            continue
        current.append(cells)
    if current:
        tables.append(current)
    return tables


def read_markdown_grid(markdown: str, table_index: int = 0) -> List[List[str]]:
    """Return one Markdown table as a column-stable list of rows."""
    tables = parse_markdown_tables(markdown)
    if not tables:
        return []
    return tables[table_index]


def markdown_from_html(
    html: str,
    *,
    pad: bool = False,
    covered_style: str = REFERENCE,
    cell_converter: Optional[CellConverter] = None,
) -> str:
    """Convert all top-level table groups of ``html`` to grid Markdown."""
    page = TablePage.from_html(html, cell_converter=cell_converter)
    return page.markdown(pad=pad, covered_style=covered_style)
