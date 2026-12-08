"""Merged-cell-aware, windowed XLSX reads with bounded memory.

The handover workbooks this module targets put a header (or any value) in the
top-left anchor of a merged range that can span hundreds of thousands of rows
and over a hundred columns.  In OOXML only the anchor cell stores a value; every
other coordinate covered by the merge is absent from ``sheetData`` (or empty).
A small query window placed tens of thousands of rows away from the anchor
therefore looks empty to a reader that only inspects the physical cells inside
the window.

This module resolves display semantics directly from the worksheet XML:

* merge declarations are collected once as compact rectangles and indexed with
  interval/binary-search lookups -- a 200000 x 100 merge is one tuple, never
  20 million ``(row, col)`` map entries;
* a window query streams only the XML prefix up to the window's bottom row and
  retains just the window cells plus the few anchor values it needs;
* every returned :class:`WindowCell` carries three coordinated facts: the
  physical coordinate of the queried cell (``address``), the value Excel would
  display there (``value``, anchor-propagated), and the physical source cell a
  correction must write to (``anchor_address`` / ``correction_target``).

The read path is strictly read-only: the workbook is never modified and the zip
is opened for reading only, so the source file keeps opening natively.

No module in this package imports :mod:`openpyxl` at import time; the window
path only uses the standard library.
"""

from __future__ import annotations

import bisect
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator
from xml.etree import ElementTree as ET

from .errors import CorruptFileError, SourceError

__all__ = [
    "STATUS_OK",
    "STATUS_OVERLAP",
    "STATUS_ANCHOR_MISSING",
    "STATUS_STRAY_VALUE",
    "STATUS_CELL_ERROR",
    "WindowCell",
    "WindowQuery",
    "MergeRegion",
    "MergeIndex",
    "HiddenIntervalIndex",
    "WindowReader",
    "read_cell",
    "read_window",
    "read_grid",
    "query_window",
    "list_sheet_names",
    "parse_ref",
    "parse_range",
    "format_ref",
    "col_to_index",
    "col_letters",
]

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_RE = re.compile(rf"^{re.escape(_NS)}(.+)$")

# A declared member larger than this is treated as a zip-bomb style refusal.
_MAX_MEMBER_SIZE = 4 * 1024**3

_REF_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")
_RANGE_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)\s*:\s*\$?([A-Za-z]{1,3})\$?(\d+)$")

# Built-in number format ids that render as dates/times in every Excel locale.
_DATE_FMT_IDS = frozenset(
    {14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36,
     45, 46, 47, 50, 51, 52, 53, 54, 55, 56, 57, 58}
)

# Status vocabulary for WindowCell.status / WindowQuery.status.  Stable values
# are part of the public contract: callers (and the acceptance harness) compare
# on these strings across cold and warm reads.
STATUS_OK = "ok"
STATUS_OVERLAP = "merge_overlap"
STATUS_ANCHOR_MISSING = "anchor_value_missing"
STATUS_STRAY_VALUE = "stray_covered_value"
STATUS_CELL_ERROR = "cell_error"

_EPOCH_1900 = datetime(1899, 12, 30)
_EPOCH_1904 = datetime(1904, 1, 1)


# ---------------------------------------------------------------------------
# Coordinate helpers (all internal coordinates are 0-based row, column)
# ---------------------------------------------------------------------------

def col_to_index(letters: str) -> int:
    """Convert ``A``/``CV`` column letters to a 0-based column index."""
    n = 0
    for ch in letters.upper():
        if not ("A" <= ch <= "Z"):
            raise CorruptFileError(f"bad column letters {letters!r}")
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def col_letters(index: int) -> str:
    """Convert a 0-based column index to Excel column letters."""
    if index < 0:
        raise CorruptFileError(f"negative column index {index}")
    letters = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def parse_ref(ref: str) -> tuple[int, int]:
    """Parse ``"K100001"`` into ``(row=100000, col=10)`` (0-based)."""
    if not isinstance(ref, str):
        raise CorruptFileError(f"cell reference must be a string, got {ref!r}")
    m = _REF_RE.match(ref.strip())
    if not m:
        raise CorruptFileError(f"bad cell reference {ref!r}")
    return int(m.group(2)) - 1, col_to_index(m.group(1))


def format_ref(row: int, col: int) -> str:
    """Format 0-based coordinates as an A1 reference."""
    return f"{col_letters(col)}{row + 1}"


def parse_range(ref: str) -> tuple[int, int, int, int]:
    """Parse ``"A1:CV200000"`` (or a single ref) into inclusive 0-based rect."""
    if not isinstance(ref, str) or not ref.strip():
        raise CorruptFileError(f"bad range reference {ref!r}")
    text = ref.strip()
    m = _RANGE_RE.match(text)
    if m:
        r1 = int(m.group(2)) - 1
        c1 = col_to_index(m.group(1))
        r2 = int(m.group(4)) - 1
        c2 = col_to_index(m.group(3))
    else:
        r, c = parse_ref(text)
        r1 = r2 = r
        c1 = c2 = c
    return _normalize_rect(r1, c1, r2, c2)


def _normalize_rect(r1: int, c1: int, r2: int, c2: int) -> tuple[int, int, int, int]:
    if min(r1, c1, r2, c2) < 0:
        raise CorruptFileError(f"range coordinates must be non-negative: {(r1, c1, r2, c2)!r}")
    if r2 < r1:
        r1, r2 = r2, r1
    if c2 < c1:
        c1, c2 = c2, c1
    return r1, c1, r2, c2


def coerce_rect(
    range_ref: str | tuple[int, int, int, int] | None = None,
    *,
    row: int | None = None,
    col: int | None = None,
    end_row: int | None = None,
    end_col: int | None = None,
) -> tuple[int, int, int, int]:
    """Accept an A1 range, a 4-tuple of 0-based bounds, or keyword bounds."""
    if range_ref is not None:
        if isinstance(range_ref, str):
            return parse_range(range_ref)
        if isinstance(range_ref, (tuple, list)) and len(range_ref) == 4:
            return _normalize_rect(*(int(v) for v in range_ref))
        raise CorruptFileError(f"range must be an A1 string or a 4-tuple, got {range_ref!r}")
    if row is None or col is None:
        raise CorruptFileError("a window needs a range reference or both row and col")
    r2 = row if end_row is None else end_row
    c2 = col if end_col is None else end_col
    return _normalize_rect(int(row), int(col), int(r2), int(c2))


# ---------------------------------------------------------------------------
# Compact structural indexes
# ---------------------------------------------------------------------------

@dataclass(frozen=True, order=True)
class MergeRegion:
    """One merged rectangle; coordinates are inclusive and 0-based."""

    r1: int
    c1: int
    r2: int
    c2: int

    @property
    def ref(self) -> str:
        return f"{format_ref(self.r1, self.c1)}:{format_ref(self.r2, self.c2)}"

    @property
    def anchor(self) -> tuple[int, int]:
        return self.r1, self.c1

    @property
    def height(self) -> int:
        return self.r2 - self.r1 + 1

    @property
    def width(self) -> int:
        return self.c2 - self.c1 + 1

    @property
    def area(self) -> int:
        return self.height * self.width

    def contains(self, row: int, col: int) -> bool:
        return self.r1 <= row <= self.r2 and self.c1 <= col <= self.c2

    def intersects(self, rect: tuple[int, int, int, int]) -> bool:
        r1, c1, r2, c2 = rect
        return not (self.r2 < r1 or self.r1 > r2 or self.c2 < c1 or self.c1 > c2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "anchor": format_ref(self.r1, self.c1),
            "rows": [self.r1 + 1, self.r2 + 1],
            "cols": [self.c1 + 1, self.c2 + 1],
            "height": self.height,
            "width": self.width,
        }


class MergeIndex:
    """Point/rectangle lookup over merge rectangles without expanding them.

    Lookup is O(M) in the number of declared merges for a window (the window
    first narrows to intersecting ranges) and O(log M + candidates) for a point
    via the sorted start-row index.  Output order is deterministic: ranges are
    ordered by their top-left corner.
    """

    def __init__(self, ranges: Iterable[tuple[int, int, int, int] | MergeRegion] = ()) -> None:
        regions: list[MergeRegion] = []
        for item in ranges:
            if isinstance(item, MergeRegion):
                regions.append(item)
            else:
                r1, c1, r2, c2 = _normalize_rect(*item)
                regions.append(MergeRegion(r1, c1, r2, c2))
        self._regions: tuple[MergeRegion, ...] = tuple(
            sorted(regions, key=lambda m: (m.r1, m.c1, m.r2, m.c2))
        )
        self._start_rows: list[int] = [m.r1 for m in self._regions]

    @property
    def regions(self) -> tuple[MergeRegion, ...]:
        return self._regions

    def __len__(self) -> int:
        return len(self._regions)

    def is_anchor(self, row: int, col: int) -> bool:
        return any(m.r1 == row and m.c1 == col for m in self._regions)

    def covering(self, row: int, col: int) -> list[MergeRegion]:
        """All merges containing a point, in deterministic canonical order."""
        k = bisect.bisect_right(self._start_rows, row)
        out: list[MergeRegion] = []
        for i in range(k):
            m = self._regions[i]
            if m.r2 >= row and m.c1 <= col <= m.c2:
                out.append(m)
        return out

    def intersecting(self, rect: tuple[int, int, int, int]) -> list[MergeRegion]:
        return [m for m in self._regions if m.intersects(rect)]

    def overlap_pairs(self) -> list[tuple[MergeRegion, MergeRegion]]:
        """Return every pair of declared merges whose rectangles overlap."""
        pairs: list[tuple[MergeRegion, MergeRegion]] = []
        rs = self._regions
        for i, a in enumerate(rs):
            for b in rs[i + 1 :]:
                if b.r1 > a.r2:
                    break  # sorted by r1; later ranges start below a's bottom
                if a.intersects((b.r1, b.c1, b.r2, b.c2)):
                    pairs.append((a, b))
        return pairs


class HiddenIntervalIndex:
    """Compact sorted inclusive intervals for hidden rows or columns."""

    def __init__(self, values: Iterable[int] = ()) -> None:
        intervals: list[list[int]] = []
        for v in sorted(set(values)):
            if intervals and v == intervals[-1][1] + 1:
                intervals[-1][1] = v
            else:
                intervals.append([v, v])
        self._intervals: tuple[tuple[int, int], ...] = tuple((lo, hi) for lo, hi in intervals)
        self._starts = [lo for lo, _ in self._intervals]

    @property
    def intervals(self) -> tuple[tuple[int, int], ...]:
        return self._intervals

    def is_hidden(self, index: int) -> bool:
        k = bisect.bisect_right(self._starts, index) - 1
        return k >= 0 and self._intervals[k][0] <= index <= self._intervals[k][1]


@dataclass(frozen=True)
class _DecodedCell:
    value: Any
    raw: str | None
    style: int | None = None
    is_error: bool = False


@dataclass
class SheetWindowInfo:
    name: str
    index: int
    state: str
    target: str | None
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    hidden_rows: HiddenIntervalIndex = field(default_factory=HiddenIntervalIndex)
    hidden_cols: HiddenIntervalIndex = field(default_factory=HiddenIntervalIndex)
    dimension: tuple[int, int] | None = None
    max_row: int | None = None
    max_col: int | None = None
    scanned: bool = False

    def merge_index(self) -> MergeIndex:
        return MergeIndex(self.merges)


# ---------------------------------------------------------------------------
# Public cell/query records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WindowCell:
    """One coordinate as seen through a query window.

    ``address`` is the physical location of the queried coordinate; ``value``
    is the value a native application displays there (merge propagation
    applied); ``anchor_address`` is the physical cell that stores that value and
    therefore the only correct target for a correction.  For an ordinary
    unmerged cell all three coincide.
    """

    sheet: str
    row: int
    col: int
    address: str
    value: Any
    raw: str | None = None
    present: bool = False
    is_anchor: bool = False
    merged: bool = False
    merge_ref: str | None = None
    merge_range: tuple[int, int, int, int] | None = None
    anchor: tuple[int, int] | None = None
    anchor_address: str | None = None
    source_raw: str | None = None
    hidden_row: bool = False
    hidden_col: bool = False
    status: str = STATUS_OK
    pending_review: bool = False
    candidates: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def correction_target(self) -> str:
        """A1 address of the source cell a correction must write to."""
        return self.anchor_address or self.address

    @property
    def is_visible(self) -> bool:
        return not self.hidden_row and not self.hidden_col

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet": self.sheet,
            "row": self.row + 1,
            "col": self.col + 1,
            "address": self.address,
            "value": _jsonable(self.value),
            "raw": self.raw,
            "present": self.present,
            "is_anchor": self.is_anchor,
            "merged": self.merged,
            "merge_ref": self.merge_ref,
            "merge_range": list(self.merge_range) if self.merge_range else None,
            "anchor_address": self.anchor_address,
            "correction_target": self.correction_target,
            "source_raw": self.source_raw,
            "hidden_row": self.hidden_row,
            "hidden_col": self.hidden_col,
            "status": self.status,
            "pending_review": self.pending_review,
            "candidates": list(self.candidates),
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class WindowQuery:
    """The dense result of one rectangular window query."""

    sheet: str
    range_ref: str
    r1: int
    c1: int
    r2: int
    c2: int
    cells: tuple[WindowCell, ...]

    @property
    def grid(self) -> list[list[WindowCell]]:
        width = self.c2 - self.c1 + 1
        return [list(self.cells[i : i + width]) for i in range(0, len(self.cells), width)]

    @property
    def pending(self) -> bool:
        return any(c.pending_review for c in self.cells)

    @property
    def statuses(self) -> tuple[str, ...]:
        seen: list[str] = []
        for c in self.cells:
            if c.status not in seen:
                seen.append(c.status)
        return tuple(seen)

    def cell_at(self, row: int, col: int) -> WindowCell:
        return self.cells[(row - self.r1) * (self.c2 - self.c1 + 1) + (col - self.c1)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet": self.sheet,
            "range": self.range_ref,
            "rows": [self.r1 + 1, self.r2 + 1],
            "cols": [self.c1 + 1, self.c2 + 1],
            "pending_review": self.pending,
            "statuses": list(self.statuses),
            "cells": [c.to_dict() for c in self.cells],
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# XML scanning
# ---------------------------------------------------------------------------

def _q(tag: str) -> str:
    return f"{{{_NS}}}{tag}"


def _iter_text(elem: ET.Element, tag: str) -> str:
    return "".join(node.text or "" for node in elem.iter(_q(tag)))


def _shared_si_text(si: ET.Element) -> str:
    """Concatenate a shared-string ``<si>`` as Excel displays it.

    Includes the direct ``<t>`` and every rich-run ``<r><t>``, but not phonetic
    ``<rPh><t>`` annotations.
    """
    parts: list[str] = []
    direct = si.find(_q("t"))
    if direct is not None and direct.text:
        parts.append(direct.text)
    for run in si.findall(_q("r")):
        text_el = run.find(_q("t"))
        if text_el is not None and text_el.text:
            parts.append(text_el.text)
    return "".join(parts)


def _format_is_date(code: str) -> bool:
    """Heuristic for custom number formats that render a date/time."""
    if not code:
        return False
    lowered = code.lower()
    # Drop literal sections and colour/condition brackets so words like
    # ``"total"`` or ``[Red]`` do not look like date tokens.
    lowered = re.sub(r'"[^"]*"', "", lowered)
    lowered = re.sub(r"\[[^\]]*\]", "", lowered)
    if "yy" in lowered or "dd" in lowered:
        return True
    if "y" in lowered and ("m" in lowered or "d" in lowered):
        return True
    if "d" in lowered and "m" in lowered:
        return True
    return False


class _WorkbookXml:
    """Parsed workbook-level relationships and style metadata."""

    def __init__(self) -> None:
        self.sheets: list[tuple[str, str, str | None]] = []
        self.date_style_ids: frozenset[int] = frozenset()
        self.date_1904: bool = False


class WindowReader:
    """Read XLSX/XLSM windows with merge propagation and bounded memory.

    Use as a context manager for repeated adjacent windows so the workbook
    zip and the compact structure index are loaded once::

        with WindowReader("handover.xlsx") as reader:
            deep = reader.window("交接台账", "K100000:L100002")
            near = reader.window("交接台账", "A1:B3")

    Every query is independent: result ordering and error behavior do not
    depend on previous queries (cold and warm calls return equal records).
    """

    def __init__(self, path: str | Path, *, include_hidden: bool = True) -> None:
        self.path = Path(path)
        self.include_hidden = include_hidden
        self._zf: zipfile.ZipFile | None = None
        self._info: list[SheetWindowInfo] = []
        self._by_name: dict[str, SheetWindowInfo] = {}
        self._shared_strings: list[str] = []
        self._wbxml = _WorkbookXml()
        self._loaded = False
        self._closed = False
        # Tiny windows only: bounded cache makes repeated adjacent switches
        # return the identical immutable result without re-streaming the prefix.
        self._query_cache: dict[tuple[str, tuple[int, int, int, int]], WindowQuery] = {}
        self._cache_max = 256

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> "WindowReader":
        if self._loaded:
            return self
        if not self.path.is_file():
            raise SourceError(f"file not found: {self.path}")
        try:
            self._zf = zipfile.ZipFile(self.path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise CorruptFileError(f"cannot open {self.path.name} as xlsx: {exc}") from exc
        try:
            for member in self._zf.infolist():
                if member.file_size > _MAX_MEMBER_SIZE:
                    raise CorruptFileError(
                        f"zip member {member.filename} declares {member.file_size} bytes"
                    )
            self._wbxml = self._parse_workbook_level(self._zf)
            self._shared_strings = self._load_shared_strings(self._zf)
            self._parse_styles(self._zf, self._wbxml)
            for idx, (name, state, target) in enumerate(self._wbxml.sheets):
                # Structure is scanned lazily per queried sheet so opening a
                # workbook with many huge sheets stays cheap.
                info = SheetWindowInfo(
                    name=name,
                    index=idx,
                    state=state,
                    target=target,
                    scanned=not (target and self._zf and target in self._zf.namelist()),
                )
                self._info.append(info)
                self._by_name[name] = info
        except CorruptFileError:
            self.close()
            raise
        except (KeyError, ET.ParseError, OSError, ValueError) as exc:
            self.close()
            raise CorruptFileError(f"cannot read {self.path.name} as xlsx: {exc}") from exc
        self._loaded = True
        return self

    def close(self) -> None:
        if self._zf is not None:
            try:
                self._zf.close()
            except OSError:
                pass
            self._zf = None
        self._closed = True

    def __enter__(self) -> "WindowReader":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    # -- metadata ----------------------------------------------------------

    @property
    def sheet_names(self) -> list[str]:
        self._ensure_open()
        return [info.name for info in self._info]

    def sheets(self) -> list[SheetWindowInfo]:
        self._ensure_open()
        return list(self._info)

    def sheet_info(self, sheet: str) -> SheetWindowInfo:
        self._ensure_open()
        info = self._by_name.get(sheet)
        if info is None:
            raise SourceError(
                f"sheet {sheet!r} not found in {self.path.name}; "
                f"available: {self.sheet_names}"
            )
        self._ensure_sheet_scanned(info)
        return info

    def _ensure_sheet_scanned(self, info: SheetWindowInfo) -> None:
        if info.scanned:
            return
        assert self._zf is not None and info.target is not None
        try:
            self._scan_sheet_structure(self._zf, info.target, info)
        except CorruptFileError:
            raise
        except (ET.ParseError, OSError, ValueError) as exc:
            raise CorruptFileError(
                f"cannot read sheet {info.name!r} in {self.path.name}: {exc}"
            ) from exc
        info.scanned = True

    def merge_index(self, sheet: str) -> MergeIndex:
        return self.sheet_info(sheet).merge_index()

    # -- queries -----------------------------------------------------------

    def cell(
        self,
        sheet: str,
        ref: str | None = None,
        *,
        row: int | None = None,
        col: int | None = None,
    ) -> WindowCell:
        """Read one coordinate with merge display semantics."""
        self._ensure_open()
        if ref is not None:
            r, c = parse_ref(ref)
        elif row is not None and col is not None:
            r, c = int(row), int(col)
            if r < 0 or c < 0:
                raise CorruptFileError("cell coordinates must be non-negative")
        else:
            raise CorruptFileError("cell() requires an A1 reference or row and col")
        result = self.window(sheet, (r, c, r, c))
        return result.cells[0]

    def window(
        self,
        sheet: str,
        range_ref: str | tuple[int, int, int, int] | None = None,
        *,
        row: int | None = None,
        col: int | None = None,
        end_row: int | None = None,
        end_col: int | None = None,
    ) -> WindowQuery:
        """Read a dense rectangular window.

        Returns a :class:`WindowQuery` whose ``cells`` are in row-major order
        and contain exactly one record per coordinate in the rectangle -- no
        extra anchor records are synthesized outside the requested window.
        """
        self._ensure_open()
        rect = coerce_rect(
            range_ref, row=row, col=col, end_row=end_row, end_col=end_col
        )
        cache_key = (sheet, rect)
        cached = self._query_cache.get(cache_key)
        if cached is not None:
            return cached
        info = self.sheet_info(sheet)
        captured = self._scan_window_values(info, rect)
        index = info.merge_index()
        r1, c1, r2, c2 = rect
        cells: list[WindowCell] = []
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                cells.append(self._build_cell(info, index, r, c, captured))
        canonical = f"{format_ref(r1, c1)}:{format_ref(r2, c2)}"
        query = WindowQuery(
            sheet=info.name,
            range_ref=canonical,
            r1=r1,
            c1=c1,
            r2=r2,
            c2=c2,
            cells=tuple(cells),
        )
        self._query_cache[cache_key] = query
        if len(self._query_cache) > self._cache_max:
            # Drop the oldest entry; queries are tiny and immutable.
            oldest = next(iter(self._query_cache))
            del self._query_cache[oldest]
        return query

    def grid(self, sheet: str, range_ref: str | tuple[int, int, int, int]) -> list[list[WindowCell]]:
        """Convenience wrapper around :meth:`window` returning rows of cells."""
        return self.window(sheet, range_ref).grid

    def iter_used_cells(
        self, sheet: str, *, include_hidden: bool | None = None
    ) -> Iterator[WindowCell]:
        """Stream every coordinate in the sheet's used bounds.

        Used bounds are the union of the stored dimension, declared merge
        extents, and physically present cell coordinates.  This is the
        complete-readback counterpart of the small-window query; records are
        yielded row-major and are not materialized as a grid.
        """
        self._ensure_open()
        info = self.sheet_info(sheet)
        inc_hidden = self.include_hidden if include_hidden is None else include_hidden
        bounds = self._used_bounds(info)
        if bounds is None:
            return
        r1, c1, r2, c2 = bounds
        captured = self._scan_window_values(info, bounds, full=True)
        index = info.merge_index()
        for r in range(r1, r2 + 1):
            hidden_r = info.hidden_rows.is_hidden(r)
            for c in range(c1, c2 + 1):
                hidden_c = info.hidden_cols.is_hidden(c)
                if not inc_hidden and (hidden_r or hidden_c):
                    continue
                yield self._build_cell(info, index, r, c, captured)

    def collect_entities(self, sheet: str) -> list[dict[str, Any]]:
        """Collect correction-relevant value entities for reconciliation.

        One entity per merge anchor (with its rectangle) plus one per
        non-empty physical cell that is not a merge anchor or covered member.
        Values are decoded with the same semantics as window reads.
        """
        self._ensure_open()
        info = self.sheet_info(sheet)
        captured = self._scan_window_values(info, self._used_bounds(info) or (0, 0, 0, 0), full=True)
        index = info.merge_index()
        entities: list[dict[str, Any]] = []
        anchor_coords = {(m.r1, m.c1): m for m in index.regions}
        for m in index.regions:
            decoded = captured.get(m.anchor)
            entities.append(
                {
                    "kind": "merge_anchor",
                    "sheet": info.name,
                    "row": m.r1,
                    "col": m.c1,
                    "address": format_ref(m.r1, m.c1),
                    "value": decoded.value if decoded is not None else None,
                    "raw": decoded.raw if decoded is not None else None,
                    "merge": m.to_dict(),
                    "merge_region": (m.r1, m.c1, m.r2, m.c2),
                    "hidden": info.hidden_rows.is_hidden(m.r1) or info.hidden_cols.is_hidden(m.c1),
                }
            )
        for (r, c), decoded in sorted(captured.items()):
            if decoded.value is None or (r, c) in anchor_coords:
                continue
            # A physical value sitting inside a merge is a covered member, not
            # an independent correction source; point lookup stays O(merges)
            # instead of expanding a 200000x100 range into millions of coords.
            if index.covering(r, c):
                continue
            entities.append(
                {
                    "kind": "cell",
                    "sheet": info.name,
                    "row": r,
                    "col": c,
                    "address": format_ref(r, c),
                    "value": decoded.value,
                    "raw": decoded.raw,
                    "merge": None,
                    "merge_region": None,
                    "hidden": info.hidden_rows.is_hidden(r) or info.hidden_cols.is_hidden(c),
                }
            )
        entities.sort(key=lambda e: (e["row"], e["col"], e["kind"]))
        return entities

    # -- internals ----------------------------------------------------------

    def _ensure_open(self) -> None:
        if self._closed:
            raise SourceError(f"WindowReader for {self.path.name} is closed")
        if not self._loaded:
            self.open()

    def _parse_workbook_level(self, zf: zipfile.ZipFile) -> _WorkbookXml:
        wbxml = _WorkbookXml()
        rels: dict[str, str] = {}
        rels_path = "xl/_rels/workbook.xml.rels"
        if rels_path in zf.namelist():
            root = ET.fromstring(zf.read(rels_path))
            for rel in root:
                target = rel.get("Target", "")
                if target.startswith("/"):
                    target = target.lstrip("/")
                elif not target.startswith("xl/"):
                    target = "xl/" + target
                rels[rel.get("Id", "")] = target
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        pr = wb_root.find(_q("workbookPr"))
        if pr is not None and pr.get("date1904") in ("1", "true", "True"):
            wbxml.date_1904 = True
        for sheet in wb_root.iter(_q("sheet")):
            rid = sheet.get(f"{{{_REL_NS}}}id", "")
            wbxml.sheets.append(
                (
                    sheet.get("name", f"Sheet{len(wbxml.sheets) + 1}"),
                    sheet.get("state", "visible"),
                    rels.get(rid),
                )
            )
        return wbxml

    def _load_shared_strings(self, zf: zipfile.ZipFile) -> list[str]:
        path = "xl/sharedStrings.xml"
        if path not in zf.namelist():
            return []
        strings: list[str] = []
        with zf.open(path) as f:
            for _event, elem in ET.iterparse(f, events=("end",)):
                if elem.tag == _q("si"):
                    strings.append(_shared_si_text(elem))
                    elem.clear()
                elif elem.tag == _q("sst"):
                    elem.clear()
        return strings

    def _parse_styles(self, zf: zipfile.ZipFile, wbxml: _WorkbookXml) -> None:
        path = "xl/styles.xml"
        if path not in zf.namelist():
            return
        root = ET.fromstring(zf.read(path))
        custom_date_fmt: set[int] = set()
        num_fmts = root.find(_q("numFmts"))
        if num_fmts is not None:
            for nf in num_fmts.findall(_q("numFmt")):
                try:
                    fmt_id = int(nf.get("numFmtId", "0"))
                except ValueError:
                    continue
                code = nf.get("formatCode", "") or ""
                if fmt_id in _DATE_FMT_IDS or _format_is_date(code):
                    custom_date_fmt.add(fmt_id)
        date_style_ids: set[int] = set()
        cell_xfs = root.find(_q("cellXfs"))
        if cell_xfs is not None:
            for xf_index, xf in enumerate(cell_xfs.findall(_q("xf"))):
                try:
                    fmt_id = int(xf.get("numFmtId", "0"))
                except ValueError:
                    fmt_id = 0
                if fmt_id in _DATE_FMT_IDS or fmt_id in custom_date_fmt:
                    date_style_ids.add(xf_index)
        wbxml.date_style_ids = frozenset(date_style_ids)

    def _scan_sheet_structure(
        self, zf: zipfile.ZipFile, member: str, info: SheetWindowInfo
    ) -> None:
        hidden_rows: set[int] = set()
        hidden_cols: set[int] = set()
        with zf.open(member) as f:
            for _event, elem in ET.iterparse(f, events=("end",)):
                tag = elem.tag
                if tag == _q("mergeCell"):
                    ref = elem.get("ref")
                    if ref:
                        try:
                            info.merges.append(parse_range(ref))
                        except CorruptFileError:
                            # Keep the raw declaration; query-time validation
                            # will surface malformed refs deterministically.
                            info.merges.append((-1, -1, -1, -1))
                elif tag == _q("row"):
                    if elem.get("hidden") in ("1", "true", "True"):
                        r = elem.get("r")
                        if r:
                            try:
                                hidden_rows.add(int(r) - 1)
                            except ValueError:
                                pass
                    elem.clear()
                elif tag == _q("col"):
                    if elem.get("hidden") in ("1", "true", "True"):
                        try:
                            lo = int(elem.get("min", "1")) - 1
                            hi = int(elem.get("max", "1")) - 1
                        except ValueError:
                            lo = hi = 0
                        hidden_cols.update(range(lo, hi + 1))
                    elem.clear()
                elif tag == _q("c"):
                    ref = elem.get("r")
                    if ref:
                        m = _REF_RE.match(ref.strip())
                        if m:
                            r = int(m.group(2)) - 1
                            c = col_to_index(m.group(1))
                            info.max_row = r if info.max_row is None else max(info.max_row, r)
                            info.max_col = c if info.max_col is None else max(info.max_col, c)
                    elem.clear()
                elif tag == _q("dimension"):
                    ref = elem.get("ref", "")
                    if ref:
                        try:
                            _, _, r2, c2 = parse_range(ref)
                            info.dimension = (r2 + 1, c2 + 1)
                        except CorruptFileError:
                            pass
                elif tag in (_q("sheetData"), _q("worksheet")):
                    elem.clear()
        info.hidden_rows = HiddenIntervalIndex(hidden_rows)
        info.hidden_cols = HiddenIntervalIndex(hidden_cols)
        # Drop sentinel malformed merge declarations so index math stays sane;
        # they are re-reported through validation if present.
        info.merges = [m for m in info.merges if m[0] >= 0 and m[2] >= m[0] and m[3] >= m[1]]

    def _used_bounds(self, info: SheetWindowInfo) -> tuple[int, int, int, int] | None:
        max_r = info.max_row
        max_c = info.max_col
        min_r = min_c = 0
        if info.dimension is not None:
            max_r = max(max_r or -1, info.dimension[0] - 1)
            max_c = max(max_c or -1, info.dimension[1] - 1)
        for r1, c1, r2, c2 in info.merges:
            max_r = max(max_r or -1, r2)
            max_c = max(max_c or -1, c2)
        if max_r is None or max_c is None:
            return None
        return min_r, min_c, max_r, max_c

    def _scan_window_values(
        self,
        info: SheetWindowInfo,
        rect: tuple[int, int, int, int],
        *,
        full: bool = False,
    ) -> dict[tuple[int, int], _DecodedCell]:
        """Stream the sheet XML and retain window cells + needed anchors.

        With ``full=True`` every physical cell is retained (complete readback /
        entity collection).  Otherwise only coordinates inside ``rect`` and
        anchors of merges intersecting ``rect`` are kept, and scanning stops
        once the stream passes the window's bottom row.
        """
        assert self._zf is not None
        if not info.target or info.target not in self._zf.namelist():
            return {}
        r1, c1, r2, c2 = rect
        needed_anchors: set[tuple[int, int]] = set()
        if not full:
            for m in info.merges:
                region = MergeRegion(*m)
                if region.intersects(rect):
                    needed_anchors.add(region.anchor)
        captured: dict[tuple[int, int], _DecodedCell] = {}
        with self._zf.open(info.target) as f:
            for _event, elem in ET.iterparse(f, events=("end",)):
                if elem.tag == _q("c"):
                    ref = elem.get("r")
                    coord: tuple[int, int] | None = None
                    if ref:
                        try:
                            coord = parse_ref(ref)
                        except CorruptFileError:
                            coord = None
                    if coord is not None:
                        r, c = coord
                        keep = full or (r1 <= r <= r2 and c1 <= c <= c2) or coord in needed_anchors
                        if keep:
                            captured[coord] = self._decode_cell(elem, info)
                    elem.clear()
                elif elem.tag == _q("row"):
                    if not full:
                        rref = elem.get("r")
                        if rref:
                            try:
                                current_row = int(rref) - 1
                            except ValueError:
                                current_row = -1
                            if current_row > r2:
                                elem.clear()
                                break
                    elem.clear()
                elif elem.tag in (_q("sheetData"), _q("worksheet")):
                    elem.clear()
        return captured

    def _decode_cell(self, elem: ET.Element, info: SheetWindowInfo) -> _DecodedCell:
        cell_type = elem.get("t", "n")
        style_attr = elem.get("s")
        style_id = int(style_attr) if style_attr and style_attr.isdigit() else None
        v_elem = elem.find(_q("v"))
        raw_text = v_elem.text if v_elem is not None and v_elem.text is not None else None

        if cell_type == "s":
            if raw_text is None:
                return _DecodedCell(None, None, style_id)
            try:
                idx = int(raw_text)
            except ValueError:
                return _DecodedCell(raw_text, raw_text, style_id)
            if 0 <= idx < len(self._shared_strings):
                text = self._shared_strings[idx]
                # raw is the cell's textual content, not the shared-table index.
                return _DecodedCell(text, text, style_id)
            return _DecodedCell(None, raw_text, style_id)
        if cell_type == "inlineStr":
            text = _iter_text(elem, "t")
            return _DecodedCell(text, text, style_id)
        if cell_type == "b":
            return _DecodedCell(raw_text in ("1", "true", "True", "TRUE"), raw_text, style_id)
        if cell_type in ("str", "d"):
            return _DecodedCell(raw_text, raw_text, style_id)
        if cell_type == "e":
            return _DecodedCell(raw_text, raw_text, style_id, is_error=True)
        if raw_text is None or raw_text == "":
            return _DecodedCell(None, raw_text, style_id)
        value: Any = self._decode_number(raw_text, style_id, info)
        return _DecodedCell(value, raw_text, style_id)

    def _decode_number(self, text: str, style_id: int | None, info: SheetWindowInfo) -> Any:
        is_date_style = style_id is not None and style_id in self._wbxml.date_style_ids
        try:
            if re.fullmatch(r"[+-]?\d+", text):
                number: int | float = int(text)
            else:
                number = float(text)
        except ValueError:
            return text
        if is_date_style:
            try:
                epoch = _EPOCH_1904 if self._wbxml.date_1904 else _EPOCH_1900
                converted = epoch + timedelta(days=float(number))
                if number == int(number) and 0 <= number < 60000:
                    return converted.date() if (converted.hour, converted.minute, converted.second) == (0, 0, 0) else converted
                return converted
            except (OverflowError, ValueError):
                return number
        return number

    def _build_cell(
        self,
        info: SheetWindowInfo,
        index: MergeIndex,
        row: int,
        col: int,
        captured: dict[tuple[int, int], _DecodedCell],
    ) -> WindowCell:
        address = format_ref(row, col)
        own = captured.get((row, col))
        covering = index.covering(row, col)
        hidden_row = info.hidden_rows.is_hidden(row)
        hidden_col = info.hidden_cols.is_hidden(col)

        if not covering:
            value = own.value if own is not None else None
            status = STATUS_CELL_ERROR if own is not None and own.is_error else STATUS_OK
            notes: list[str] = []
            if own is not None and own.is_error:
                notes.append(f"Excel error value {own.raw!r}")
            return WindowCell(
                sheet=info.name,
                row=row,
                col=col,
                address=address,
                value=value,
                raw=own.raw if own is not None else None,
                present=own is not None,
                is_anchor=False,
                merged=False,
                anchor=(row, col),
                anchor_address=address,
                source_raw=own.raw if own is not None else None,
                hidden_row=hidden_row,
                hidden_col=hidden_col,
                status=status,
                pending_review=status != STATUS_OK,
                notes=tuple(notes),
            )

        primary = covering[0]
        anchor_coord = primary.anchor
        anchor_decoded = captured.get(anchor_coord)
        candidate_anchors = {m.anchor for m in covering}
        candidates = tuple(m.ref for m in covering)
        notes = [f"covered by merge {m.ref}" for m in covering[1:]] if len(covering) > 1 else []

        overlap = len(covering) > 1
        anchor_missing = False
        stray = False
        cell_error = own is not None and own.is_error

        if (row, col) == anchor_coord:
            value = own.value if own is not None else (
                anchor_decoded.value if anchor_decoded is not None else None
            )
            source_raw = own.raw if own is not None else None
        else:
            if anchor_decoded is None or anchor_decoded.value is None:
                # The primary anchor record was not seen or carries no stored result.
                value = own.value if own is not None else None
                anchor_missing = True
                notes.append(
                    f"merge anchor {format_ref(*anchor_coord)} has no readable stored value"
                )
            else:
                value = anchor_decoded.value
                source_raw = anchor_decoded.raw
                # A non-anchor member that itself stores a differing value is
                # anomalous; but a coordinate that is itself the anchor of a
                # *secondary* overlapping merge is part of the overlap conflict.
                if (
                    own is not None
                    and own.value is not None
                    and own.value != value
                    and (row, col) not in candidate_anchors
                ):
                    stray = True
                    notes.append(
                        "covered coordinate carries its own stored value "
                        f"{own.raw!r} differing from anchor {anchor_decoded.raw!r}; "
                        "display follows the merge anchor"
                    )

        if overlap:
            status = STATUS_OVERLAP
            notes.append(
                f"coordinate is covered by {len(covering)} overlapping merges; "
                f"deterministic primary anchor {format_ref(*anchor_coord)}; "
                f"candidate anchors: "
                + ", ".join(format_ref(*a) for a in sorted(candidate_anchors))
            )
        elif anchor_missing:
            status = STATUS_ANCHOR_MISSING
        elif stray:
            status = STATUS_STRAY_VALUE
        elif cell_error:
            status = STATUS_CELL_ERROR
        else:
            status = STATUS_OK

        pending = status != STATUS_OK

        return WindowCell(
            sheet=info.name,
            row=row,
            col=col,
            address=address,
            value=value,
            raw=own.raw if own is not None else None,
            present=own is not None,
            is_anchor=(row, col) == anchor_coord,
            merged=True,
            merge_ref=primary.ref,
            merge_range=(primary.r1, primary.c1, primary.r2, primary.c2),
            anchor=anchor_coord,
            anchor_address=format_ref(*anchor_coord),
            source_raw=source_raw,
            hidden_row=hidden_row,
            hidden_col=hidden_col,
            status=status,
            pending_review=pending,
            candidates=candidates,
            notes=tuple(notes),
        )


# ---------------------------------------------------------------------------
# Module-level convenience API: each call opens and closes its own reader, so
# repeated calls are cold, independent, and deterministic.
# ---------------------------------------------------------------------------

def list_sheet_names(path: str | Path) -> list[str]:
    with WindowReader(path) as reader:
        return reader.sheet_names


def read_cell(
    path: str | Path, sheet: str, ref: str, *, include_hidden: bool = True
) -> WindowCell:
    with WindowReader(path, include_hidden=include_hidden) as reader:
        return reader.cell(sheet, ref)


def read_window(
    path: str | Path,
    sheet: str,
    range_ref: str | tuple[int, int, int, int],
    *,
    include_hidden: bool = True,
) -> list[WindowCell]:
    """Dense row-major list of :class:`WindowCell` records for a window."""
    with WindowReader(path, include_hidden=include_hidden) as reader:
        return list(reader.window(sheet, range_ref).cells)


def read_grid(
    path: str | Path,
    sheet: str,
    range_ref: str | tuple[int, int, int, int],
    *,
    include_hidden: bool = True,
) -> list[list[WindowCell]]:
    with WindowReader(path, include_hidden=include_hidden) as reader:
        return reader.grid(sheet, range_ref)


def query_window(
    path: str | Path,
    sheet: str,
    range_ref: str | tuple[int, int, int, int],
    *,
    include_hidden: bool = True,
) -> WindowQuery:
    with WindowReader(path, include_hidden=include_hidden) as reader:
        return reader.window(sheet, range_ref)
