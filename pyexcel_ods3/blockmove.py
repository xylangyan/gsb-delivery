"""
pyexcel_ods3.blockmove
~~~~~~~~~~~~~~~~~~~~~~

Move one approved rectangular block between ODS sheets without flattening
repeated rows or losing cell types, styles, merged ranges, cached values and
formula references.

The implementation edits ``content.xml`` directly.  It deliberately does not
use ezodf's table normalisation because a template may contain a repeated
block with hundreds of thousands of logical rows; expanding that block into
physical rows would produce an unusable workbook.

Two entry points cover the task:

``apply_approved_move(template, approval, output_dir)``
    Validate the approval and write ``template.ods`` (an exact copy),
    ``relocated.ods`` (the moved workbook) and ``evidence.json``.  A refusal
    writes no workbook, so a half-valid result never exists.

``verify_move(template, relocated, evidence)``
    Re-open both workbooks independently and check values, styles, merges,
    references, untouched rows and repeat compression against the evidence.

The approval is a JSON object using zero-based logical coordinates.  Repeated
rows and repeated cells count once per repetition::

    {
      "approval_id": "APR-2026-001",
      "source": {"sheet": "Audit", "row": 2, "col": 0, "rows": 2, "cols": 3},
      "target": {"sheet": "Formal", "row": 4, "col": 0, "rows": 2, "cols": 3},
      "overwrite_cells": []
    }

Either region also accepts an inclusive A1 range instead of row/col/size::

    "source": {"sheet": "Audit", "range": "A3:C4"}

``overwrite_cells`` is the only way target content may be replaced, and each
entry must be inside the target rectangle.  A target merge or a source merge
that the rectangle only partially covers is refused.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from lxml import etree

ODF_NS = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "fo": "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0",
    "of": "urn:oasis:names:tc:opendocument:xmlns:of:1.2",
}
T = ODF_NS["table"]
O = ODF_NS["office"]
S = ODF_NS["style"]


def tn(name: str) -> str:
    return "{%s}%s" % (T, name)


def on(name: str) -> str:
    return "{%s}%s" % (O, name)


def sn(name: str) -> str:
    return "{%s}%s" % (S, name)


TABLE = tn("table")
ROW = tn("table-row")
CELL = tn("table-cell")
COVERED = tn("covered-table-cell")
COLUMN = tn("table-column")


@dataclass(frozen=True)
class Rect:
    sheet: str
    row: int
    col: int
    rows: int
    cols: int

    @property
    def row_end(self) -> int:
        return self.row + self.rows

    @property
    def col_end(self) -> int:
        return self.col + self.cols

    def contains(self, row: int, col: int) -> bool:
        return (
            self.row <= row < self.row_end and self.col <= col < self.col_end
        )

    def contains_rect(self, other: "Rect") -> bool:
        return (
            self.row <= other.row
            and self.col <= other.col
            and other.row_end <= self.row_end
            and other.col_end <= self.col_end
        )

    def intersects(self, other: "Rect") -> bool:
        return not (
            self.row >= other.row_end
            or other.row >= self.row_end
            or self.col >= other.col_end
            or other.col >= self.col_end
        )

    def to_dict(self) -> dict:
        return {
            "sheet": self.sheet,
            "row": self.row,
            "col": self.col,
            "rows": self.rows,
            "cols": self.cols,
            "range": "%s!%s:%s"
            % (
                self.sheet,
                col_row_to_a1(self.row, self.col),
                col_row_to_a1(self.row_end - 1, self.col_end - 1),
            ),
        }


def col_row_to_a1(row: int, col: int) -> str:
    if row < 0 or col < 0:
        raise ValueError("negative cell coordinates")
    letters = []
    number = col + 1
    while number:
        number, remainder = divmod(number - 1, 26)
        letters.append(chr(ord("A") + remainder))
    return "%s%d" % ("".join(reversed(letters)), row + 1)


def a1_to_col_row(address: str) -> Tuple[int, int]:
    match = re.match("^([A-Za-z]+)([0-9]+)$", address.strip().replace("$", ""))
    if not match:
        raise ValueError("invalid A1 address: %r" % (address,))
    letters, digits = match.groups()
    col = 0
    for letter in letters.upper():
        col = col * 26 + (ord(letter) - ord("A") + 1)
    return int(digits) - 1, col - 1


def parse_range(value: str) -> Tuple[int, int, int, int]:
    text = value.strip()
    start, end = (text.split(":", 1) + [text])[:2]
    row1, col1 = a1_to_col_row(start)
    row2, col2 = a1_to_col_row(end)
    if row2 < row1:
        row1, row2 = row2, row1
    if col2 < col1:
        col1, col2 = col2, col1
    return row1, col1, row2 - row1 + 1, col2 - col1 + 1


@dataclass
class CellRecord:
    row: int
    col: int
    element: etree._Element
    row_start: int
    row_repeat: int
    width: int

    def to_record(self, sheet: str, doc: "ODSDocument") -> dict:
        element = self.element
        result = {
            "sheet": sheet,
            "address": col_row_to_a1(self.row, self.col),
            "row": self.row,
            "col": self.col,
            "covered": element.tag == COVERED,
            "value_type": element.get(on("value-type")),
            "style": element.get(sn("style-name")),
            "formula": element.get(tn("formula")),
            "text": "".join(element.itertext()),
            "attributes": {
                key: value
                for key, value in element.attrib.items()
                if key.startswith("{%s}" % O)
            },
        }
        span = element.get(tn("number-rows-spanned"))
        colspan = element.get(tn("number-columns-spanned"))
        if span or colspan:
            result["span"] = [int(span or 1), int(colspan or 1)]
        return result


class ODSDocument:
    """Zip-backed ODS document with an editable ``content.xml`` tree."""

    def __init__(self, path: str):
        self.path = str(path)
        self.zip_entries: List[Tuple[zipfile.ZipInfo, bytes]] = []
        self.content_xml = b""
        with zipfile.ZipFile(self.path) as archive:
            for info in archive.infolist():
                data = archive.read(info.filename)
                self.zip_entries.append((copy.copy(info), data))
                if info.filename == "content.xml":
                    self.content_xml = data
        if not self.content_xml:
            raise ValueError("%s has no content.xml" % self.path)
        self.root = etree.fromstring(self.content_xml)
        self._sheets: Dict[str, Sheet] = {}
        self._parse_sheets()

    def _parse_sheets(self) -> None:
        spreadsheet = self.root.find(".//{%s}spreadsheet" % O)
        if spreadsheet is None:
            raise ValueError("not an ODS spreadsheet")
        for table in spreadsheet.findall(TABLE):
            name = table.get(tn("name"))
            if name is None:
                continue
            sheet = Sheet(name=name, element=table)
            self._rebuild(sheet)
            self._sheets[name] = sheet

    @staticmethod
    def _rebuild(sheet: "Sheet") -> None:
        sheet.rows = []
        cursor = 0
        for row_element in sheet.element.findall(ROW):
            repeat = int(row_element.get(tn("number-rows-repeated"), "1"))
            sheet.rows.append((cursor, repeat, row_element))
            cursor += repeat
        sheet.logical_rows = cursor

    @property
    def sheet_names(self) -> List[str]:
        return list(self._sheets)

    def sheet(self, name: str) -> "Sheet":
        if name not in self._sheets:
            raise ValueError("sheet %r not found" % (name,))
        return self._sheets[name]

    def row_location(
        self, sheet_name: str, row: int
    ) -> Tuple[int, int, etree._Element]:
        sheet = self.sheet(sheet_name)
        for start, repeat, element in sheet.rows:
            if start <= row < start + repeat:
                return start, repeat, element
        raise ValueError("row %d outside sheet %r" % (row, sheet_name))

    def row_cells(
        self, row_element: etree._Element
    ) -> List[Tuple[int, int, etree._Element]]:
        result = []
        cursor = 0
        for element in row_element:
            if element.tag not in (CELL, COVERED):
                continue
            count = int(element.get(tn("number-columns-repeated"), "1"))
            result.append((cursor, count, element))
            cursor += count
        return result

    def cell_at(
        self, sheet_name: str, row: int, col: int
    ) -> Optional[CellRecord]:
        start, repeat, row_element = self.row_location(sheet_name, row)
        for cell_start, width, element in self.row_cells(row_element):
            if cell_start <= col < cell_start + width:
                return CellRecord(
                    row=row,
                    col=col,
                    element=element,
                    row_start=start,
                    row_repeat=repeat,
                    width=width,
                )
        return None

    def column_count(self, sheet_name: str) -> int:
        sheet = self.sheet(sheet_name)
        maximum = 0
        for _start, _repeat, element in sheet.rows:
            total = 0
            for cell in element:
                if cell.tag in (CELL, COVERED):
                    total += int(cell.get(tn("number-columns-repeated"), "1"))
            maximum = max(maximum, total)
        return maximum

    def is_blank(self, record: Optional[CellRecord]) -> bool:
        if record is None:
            return True
        element = record.element
        if element.tag == COVERED:
            return True
        if element.get(on("value-type")) is not None:
            return False
        if element.get(tn("formula")) is not None:
            return False
        return not "".join(element.itertext()).strip()

    def save(self, path: str) -> None:
        payload = etree.tostring(
            self.root, xml_declaration=True, encoding="UTF-8", standalone=True
        )
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".blockmove-", suffix=".ods", dir=str(target.parent)
        )
        os.close(descriptor)
        try:
            with zipfile.ZipFile(temporary, "w") as archive:
                for info, data in self.zip_entries:
                    if info.filename == "content.xml":
                        data = payload
                    if info.filename == "mimetype":
                        info.compress_type = zipfile.ZIP_STORED
                    archive.writestr(info, data)
            os.replace(temporary, str(target))
        except BaseException:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise


@dataclass
class Sheet:
    name: str
    element: etree._Element
    rows: List[Tuple[int, int, etree._Element]] = field(default_factory=list)
    logical_rows: int = 0


@dataclass
class MergeRange:
    sheet: str
    row: int
    col: int
    rows: int
    cols: int
    element: etree._Element

    @property
    def rect(self) -> Rect:
        return Rect(self.sheet, self.row, self.col, self.rows, self.cols)

    def to_dict(self) -> dict:
        result = self.rect.to_dict()
        result["covered_cells"] = self.rows * self.cols - 1
        return result


def _cell_span(element: etree._Element) -> Tuple[int, int]:
    return (
        int(element.get(tn("number-rows-spanned"), "1")),
        int(element.get(tn("number-columns-spanned"), "1")),
    )


def merged_ranges(limit: Optional[Rect] = None) -> callable:
    """Return a function collecting merges, bounded by an optional rect."""

    def collect(doc: ODSDocument, sheet_name: str) -> List[MergeRange]:
        sheet = doc.sheet(sheet_name)
        results: List[MergeRange] = []
        for start, repeat, row_element in sheet.rows:
            row_from = start
            row_to = start + repeat
            if limit is not None:
                if limit.sheet != sheet_name:
                    continue
                row_from = max(row_from, limit.row)
                row_to = min(row_to, limit.row_end)
                if row_from >= row_to:
                    continue
            cells = doc.row_cells(row_element)
            spans = [
                (cell_start, element, _cell_span(element))
                for cell_start, _width, element in cells
            ]
            spans = [
                item for item in spans if item[2] != (1, 1)
            ]
            if not spans:
                continue
            for anchor_row in range(row_from, row_to):
                for cell_start, element, (rowspan, colspan) in spans:
                    merge = MergeRange(
                        sheet_name,
                        anchor_row,
                        cell_start,
                        rowspan,
                        colspan,
                        element,
                    )
                    if limit is not None and not limit.intersects(merge.rect):
                        continue
                    results.append(merge)
        return results

    return collect


def blocked_merges(
    merges: Sequence[MergeRange], region: Rect
) -> List[MergeRange]:
    return [
        merge
        for merge in merges
        if merge.rect.intersects(region)
        and not region.contains_rect(merge.rect)
    ]


def contained_merges(
    merges: Sequence[MergeRange], region: Rect
) -> List[MergeRange]:
    return [merge for merge in merges if region.contains_rect(merge.rect)]


@dataclass
class Region:
    sheet: str
    rect: Rect


@dataclass
class Approval:
    approval_id: str
    source: Region
    target: Region
    overwrite_cells: List[Tuple[str, int, int]] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


class Refusal(Exception):
    """Raised when an approval cannot safely be applied."""

    def __init__(self, code: str, message: str):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


def _region_from_spec(spec: dict, label: str) -> Region:
    if not isinstance(spec, dict):
        raise Refusal("BAD_APPROVAL", "%s region must be an object" % label)
    sheet = spec.get("sheet")
    if not isinstance(sheet, str) or not sheet:
        raise Refusal("BAD_APPROVAL", "%s region needs a sheet name" % label)
    if "range" in spec:
        try:
            row, col, rows, cols = parse_range(str(spec["range"]))
        except ValueError as error:
            raise Refusal("BAD_APPROVAL", "%s: %s" % (label, error))
    else:
        try:
            row = int(spec["row"])
            col = int(spec["col"])
            rows = int(spec["rows"])
            cols = int(spec["cols"])
        except (KeyError, TypeError, ValueError):
            raise Refusal(
                "BAD_APPROVAL",
                "%s region needs range or row/col/rows/cols" % label,
            )
    if row < 0 or col < 0 or rows < 1 or cols < 1:
        raise Refusal("BAD_APPROVAL", "%s region has invalid size" % label)
    return Region(sheet=sheet, rect=Rect(sheet, row, col, rows, cols))


def parse_approval(data: dict) -> Approval:
    if not isinstance(data, dict):
        raise Refusal("BAD_APPROVAL", "approval must be a JSON object")
    try:
        source = _region_from_spec(data["source"], "source")
        target = _region_from_spec(data["target"], "target")
    except KeyError as error:
        raise Refusal("BAD_APPROVAL", "approval is missing %s" % error)
    approval_id = data.get("approval_id") or data.get("id") or "unlabelled"
    overwrite = []
    for entry in data.get("overwrite_cells", []) or []:
        try:
            if isinstance(entry, str):
                sheet, address = entry.split("!", 1)
                row, col = a1_to_col_row(address)
            else:
                sheet = entry["sheet"]
                row, col = a1_to_col_row(entry["cell"])
        except (KeyError, ValueError, TypeError):
            raise Refusal(
                "BAD_APPROVAL", "invalid overwrite_cells entry %r" % (entry,)
            )
        overwrite.append((sheet, row, col))
    return Approval(
        approval_id=str(approval_id),
        source=source,
        target=target,
        overwrite_cells=overwrite,
        raw=data,
    )


def load_approval(path: str) -> Approval:
    with open(path, "r", encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except ValueError as error:
            raise Refusal("BAD_APPROVAL", "approval is not valid JSON: %s"%
                error)
    return parse_approval(data)


ODF_BRACKET_REF = re.compile(r"\[([^\[\]]+)\]")
_SHEET_PREFIX = re.compile(
    r"^(?:'([^']+)'|\$([A-Za-z_][^\s.:\[\]']*)|([A-Za-z_][^\s.:\[\]']*))\.$"
)
_OAXIS = re.compile(r"^[$]?([A-Za-z]+)[$]?([0-9]+)$")
_ROW_RANGE = re.compile(r"^[$]?([0-9]+)[$]?:[$]?([0-9]+)$")
_COL_RANGE = re.compile(r"^[$]?([A-Za-z]+)[$]?:[$]?([A-Za-z]+)$")


def _letters_to_col(letters: str) -> int:
    col = 0
    for letter in letters.upper():
        col = col * 26 + (ord(letter) - ord("A") + 1)
    return col - 1


def _quote_sheet(sheet: str) -> str:
    if re.match("^[A-Za-z_][A-Za-z0-9_.]*$", sheet):
        return sheet
    return "'%s'" % sheet.replace("'", "''")


def _endpoint_address(row: int, col: int) -> str:
    return "$%s$%d" % (col_row_to_a1(row, col).rstrip("0123456789"), row + 1)


def parse_ref_endpoint(
    text: str, default_sheet: Optional[str]
) -> Tuple[Optional[str], int, int]:
    raw = text.strip()
    if not raw:
        raise ValueError("empty reference")
    sheet = default_sheet
    if raw.startswith("."):
        raw = raw[1:]
    else:
        for index, char in enumerate(raw):
            if char != ".":
                continue
            prefix = raw[:index]
            parsed = _SHEET_PREFIX.match(prefix + ".")
            if parsed:
                sheet = (parsed.group(1) or parsed.group(2) or
                    parsed.group(3)).strip("'")
                raw = raw[index + 1:]
                break
    raw = raw.strip()
    match = _OAXIS.match(raw)
    if not match:
        raise ValueError("unsupported reference endpoint %r" % text)
    letters, digits = match.groups()
    return sheet, int(digits) - 1, _letters_to_col(letters)


@dataclass
class ParsedRef:
    sheet: Optional[str]
    row1: int
    col1: int
    row2: int
    col2: int
    raw: str


def parse_formula_ref(inner: str) -> Optional[ParsedRef]:
    raw = "[" + inner + "]"
    if ":" not in inner:
        sheet, row, col = parse_ref_endpoint(inner, None)
        return ParsedRef(sheet, row, col, row, col, raw)
    left, right = inner.split(":", 1)
    if _ROW_RANGE.match(inner):
        first, last = _ROW_RANGE.match(inner).groups()
        sheet = None
        return ParsedRef(
            sheet,
            int(first) - 1,
            0,
            int(last) - 1,
            -1,
            raw,
        )
    if _COL_RANGE.match(inner):
        first, last = _COL_RANGE.match(inner).groups()
        return ParsedRef(
            None,
            -1,
            _letters_to_col(first),
            -1,
            _letters_to_col(last),
            raw,
        )
    sheet1, row1, col1 = parse_ref_endpoint(left, None)
    sheet2, row2, col2 = parse_ref_endpoint(right, sheet1)
    sheet = sheet1 or sheet2
    if sheet1 is not None and sheet2 is not None and sheet1 != sheet2:
        raise ValueError("range crosses sheets")
    row_start, row_end = sorted((row1, row2))
    col_start, col_end = sorted((col1, col2))
    return ParsedRef(sheet, row_start, col_start, row_end, col_end, raw)


def _format_ref(ref_sheet: Optional[str],
     row: int, col: int, qualify: bool) -> str:
    address = _endpoint_address(row, col)
    if qualify:
        if ref_sheet is None:
            raise ValueError("cannot qualify an anonymous sheet")
        return "[$%s.%s]" % (_quote_sheet(ref_sheet), address)
    return "[.%s]" % address


def _format_range(
    ref_sheet: Optional[str],
    row1: int,
    col1: int,
    row2: int,
    col2: int,
    qualify: bool,
) -> str:
    first = _endpoint_address(row1, col1)
    last = _endpoint_address(row2, col2)
    if qualify:
        if ref_sheet is None:
            raise ValueError("cannot qualify an anonymous sheet")
        return "[$%s.%s:.%s]" % (_quote_sheet(ref_sheet), first, last)
    return "[.%s:.%s]" % (first, last)


def remap_formula(
    formula: str,
    formula_sheet: str,
    source: Rect,
    target: Rect,
    moves_with_block: bool,
) -> Tuple[str, List[dict]]:
    """Rewrite references touched by the move.

    Formulas moving with the block keep references to cells that move with
    them, and pin references to cells left behind as absolute references to
    the source sheet.  External formulas that point into the source rectangle
    are redirected to the target rectangle.
    """
    changes: List[dict] = []

    def replace(match: re.Match) -> str:
        inner = match.group(1)
        try:
            parsed = parse_formula_ref(inner)
        except ValueError:
            return match.group(0)

        def map_point(sheet: Optional[str], row: int, col: int):
            return sheet or formula_sheet, row, col

        def moves(point_sheet: str, row: int, col: int) -> bool:
            return source.sheet == point_sheet and source.contains(row, col)

        if parsed.col2 == -1:
            return match.group(0)
        if parsed.row1 == -1:
            return match.group(0)

        if parsed.row1 == parsed.row2 and parsed.col1 == parsed.col2:
            point_sheet, row, col = map_point(
                parsed.sheet, parsed.row1, parsed.col1
            )
            if moves(point_sheet, row, col):
                sheet = target.sheet
                new_row = target.row + (row - source.row)
                new_col = target.col + (col - source.col)
                changed = _format_ref(
                    sheet, new_row, new_col, qualify=not moves_with_block
                )
                changes.append(
                    {
                        "old": match.group(0),
                        "new": changed,
                        "reason": "reference follows moved cell",
                    }
                )
                return changed
            if moves_with_block:
                qualified = _format_ref(
                    point_sheet, row, col, qualify=True
                )
                if qualified != match.group(0):
                    changes.append(
                        {
                            "old": match.group(0),
                            "new": qualified,
                            "reason": (
                                "cell stayed behind; pinned to source sheet"
                            ),
                        }
                    )
                return qualified
            return match.group(0)

        sheet1, row1, col1 = map_point(
            parsed.sheet, parsed.row1, parsed.col1
        )
        sheet2, row2, col2 = map_point(
            parsed.sheet, parsed.row2, parsed.col2
        )
        moved1 = moves(sheet1, row1, col1)
        moved2 = moves(sheet2, row2, col2)
        if not moved1 and not moved2:
            return match.group(0)
        if sheet1 != sheet2:
            return match.group(0)
        if moved1 and moved2:
            new_sheet = target.sheet
            row1 = target.row + (row1 - source.row)
            col1 = target.col + (col1 - source.col)
            row2 = target.row + (row2 - source.row)
            col2 = target.col + (col2 - source.col)
        else:
            new_sheet = sheet1
        changed = _format_range(
            new_sheet, row1, col1, row2, col2, qualify=not moves_with_block
        )
        changes.append(
            {
                "old": match.group(0),
                "new": changed,
                "reason": "range boundary follows moved cells",
            }
        )
        return changed

    rewritten = ODF_BRACKET_REF.sub(replace, formula or "")
    return rewritten, changes


def formula_brackets(formula: str) -> List[str]:
    return [
        match.group(1)
        for match in ODF_BRACKET_REF.finditer(formula or "")
    ]


VALUE_ATTRS = (
    on("value-type"),
    on("value"),
    on("string-value"),
    on("date-value"),
    on("time-value"),
    on("boolean-value"),
    on("currency"),
)
STRUCT_ATTRS = (
    tn("formula"),
    tn("number-rows-spanned"),
    tn("number-columns-spanned"),
    tn("number-matrix-rows-spanned"),
    tn("number-matrix-columns-spanned"),
)


def _split_row_boundary(
    doc: ODSDocument, sheet_name: str, logical_row: int
) -> None:
    sheet = doc.sheet(sheet_name)
    for start, repeat, element in sheet.rows:
        if start < logical_row < start + repeat:
            offset = logical_row - start
            tail = copy.deepcopy(element)
            tail.set(tn("number-rows-repeated"), str(repeat - offset))
            element.set(tn("number-rows-repeated"), str(offset))
            element.addnext(tail)
            doc._rebuild(sheet)
            return


def _split_cell_boundary(row_element: etree._Element, column: int) -> None:
    cursor = 0
    for cell in [
        child for child in row_element if child.tag in (CELL, COVERED)
    ]:
        width = int(cell.get(tn("number-columns-repeated"), "1"))
        if cursor < column < cursor + width:
            _split_cell_run(cell, column - cursor, width)
            return
        cursor += width


def _split_cell_run(cell: etree._Element, offset: int, width: int) -> None:
    left = copy.deepcopy(cell)
    right = copy.deepcopy(cell)
    left.set(tn("number-columns-repeated"), str(offset))
    right.set(tn("number-columns-repeated"), str(width - offset))
    parent = cell.getparent()
    position = parent.index(cell)
    parent.remove(cell)
    parent.insert(position, left)
    parent.insert(position + 1, right)


def _ensure_boundaries(doc: ODSDocument, rect: Rect) -> None:
    for boundary in range(rect.row, rect.row_end + 1):
        _split_row_boundary(doc, rect.sheet, boundary)
    for row in range(rect.row, rect.row_end):
        _start, _repeat, row_element = doc.row_location(rect.sheet, row)
        for boundary in range(rect.col, rect.col_end + 1):
            _split_cell_boundary(row_element, boundary)


def _selected_cells(
    doc: ODSDocument, sheet_name: str, row: int, col_start: int, col_end: int
) -> Tuple[int, List[etree._Element]]:
    _start, _repeat, row_element = doc.row_location(sheet_name, row)
    selected = []
    first_index = None
    cursor = 0
    for index, child in enumerate(row_element):
        if child.tag not in (CELL, COVERED):
            continue
        width = int(child.get(tn("number-columns-repeated"), "1"))
        if cursor >= col_start and cursor < col_end:
            selected.append(child)
            if first_index is None:
                first_index = index
        cursor += width
    return (first_index if first_index is not None else 0), selected


def _blank_clone(element: etree._Element) -> etree._Element:
    blank = copy.deepcopy(element)
    blank.tag = CELL
    for attr in VALUE_ATTRS + STRUCT_ATTRS:
        blank.attrib.pop(attr, None)
    for child in list(blank):
        blank.remove(child)
    return blank


def _extract_block(doc: ODSDocument, rect: Rect) -> List[List[etree._Element]]:
    block = []
    for row in range(rect.row, rect.row_end):
        _index, cells = _selected_cells(
            doc, rect.sheet, row, rect.col, rect.col_end
        )
        block.append([copy.deepcopy(cell) for cell in cells])
    return block


def _vacate_block(doc: ODSDocument, rect: Rect) -> None:
    for row in range(rect.row, rect.row_end):
        _index, cells = _selected_cells(
            doc, rect.sheet, row, rect.col, rect.col_end
        )
        parent = cells[0].getparent() if cells else None
        if parent is None:
            continue
        position = parent.index(cells[0])
        blanks = [_blank_clone(cell) for cell in cells]
        for cell in cells:
            parent.remove(cell)
        for offset, blank in enumerate(blanks):
            parent.insert(position + offset, blank)


def _insert_block(
    doc: ODSDocument, rect: Rect, block: List[List[etree._Element]]
) -> None:
    for offset, row in enumerate(range(rect.row, rect.row_end)):
        _start, _repeat, row_element = doc.row_location(rect.sheet, row)
        _index, cells = _selected_cells(
            doc, rect.sheet, row, rect.col, rect.col_end
        )
        if cells:
            parent = cells[0].getparent()
            position = parent.index(cells[0])
            for cell in cells:
                parent.remove(cell)
            for cell_offset, new_cell in enumerate(block[offset]):
                parent.insert(position + cell_offset, copy.deepcopy(new_cell))
        else:
            insert_at = 0
            cursor = 0
            for index, child in enumerate(row_element):
                if child.tag in (CELL, COVERED):
                    width = int(child.get(tn("number-columns-repeated"), "1"))
                    if cursor + width > rect.col:
                        insert_at = index
                        break
                    cursor += width
                    insert_at = index + 1
            for cell_offset, new_cell in enumerate(block[offset]):
                row_element.insert(insert_at+
                    cell_offset, copy.deepcopy(new_cell))


def _sheet_formulas(doc: ODSDocument) -> Dict[str,
     List[Tuple[int, int, int, int, etree._Element]]]:
    """Formulas per physical row: (start, repeat, col, width, element)."""
    result: Dict[str, List[Tuple[int, int, int, int, etree._Element]]] = {}
    for sheet_name in doc.sheet_names:
        sheet = doc.sheet(sheet_name)
        found = []
        for start, repeat, row_element in sheet.rows:
            for cell_start, width, element in doc.row_cells(row_element):
                if element.get(tn("formula")):
                    found.append((start, repeat, cell_start, width, element))
        result[sheet_name] = found
    return result


def source_dependents(doc: ODSDocument, source: Rect) -> List[dict]:
    """Formulas outside the source rectangle that reference it.

    Recorded before the move so the evidence shows exactly which other
    sheets pointed at the old address.
    """
    results = []
    for sheet_name, formulas in _sheet_formulas(doc).items():
        for start, repeat, col, width, element in formulas:
            if sheet_name == source.sheet and source.contains(start, col):
                continue
            formula = element.get(tn("formula"))
            refs = []
            for inner in formula_brackets(formula):
                try:
                    parsed = parse_formula_ref(inner)
                except ValueError:
                    continue
                target_sheet = parsed.sheet or sheet_name
                if target_sheet == source.sheet and source.contains(
                    parsed.row1, parsed.col1
                ):
                    refs.append(inner)
            if not refs:
                continue
            entry = {
                "sheet": sheet_name,
                "address": col_row_to_a1(start, col),
                "formula": formula,
                "references": refs,
            }
            if repeat > 1:
                entry["row_repeat"] = repeat
            if width > 1:
                entry["column_repeat"] = width
            results.append(entry)
    return results


def _external_dependencies(doc: ODSDocument) -> List[dict]:
    """References no rewrite can confirm: other files, named ranges."""
    external = []
    for sheet_name, formulas in _sheet_formulas(doc).items():
        for start, repeat, col, width, element in formulas:
            formula = element.get(tn("formula"))
            address = col_row_to_a1(start, col)
            reason = None
            if "|" in formula or "file:" in formula or "#" in formula:
                reason = "external workbook or named-range reference"
            else:
                for inner in formula_brackets(formula):
                    try:
                        parsed = parse_formula_ref(inner)
                    except ValueError:
                        reason = "reference could not be resolved"
                        break
                    if parsed.sheet and parsed.sheet not in doc.sheet_names:
                        reason = "reference to unknown sheet %r" % parsed.sheet
                        break
            if reason:
                entry = {
                    "sheet": sheet_name,
                    "address": address,
                    "formula": formula,
                    "reason": reason,
                }
                if repeat > 1:
                    entry["row_repeat"] = repeat
                if width > 1:
                    entry["column_repeat"] = width
                external.append(entry)
    return external


@dataclass
class Inspection:
    sheets: List[dict]
    merges: List[dict]
    formulas: List[dict]
    external: List[dict]

    def to_dict(self) -> dict:
        return {
            "sheets": self.sheets,
            "merged_ranges": self.merges,
            "formula_references": self.formulas,
            "external_dependencies": self.external,
        }


def inspect_sheet(doc: ODSDocument, sheet_name: str) -> dict:
    sheet = doc.sheet(sheet_name)
    columns = doc.column_count(sheet_name)
    checksum = hashlib.sha256(etree.tostring(sheet.element)).hexdigest()
    repeated_rows = sum(1 for _s, _r, e in sheet.rows if _r > 1)
    repeated_cells = 0
    for _start, _repeat, element in sheet.rows:
        for child in element:
            if child.tag in (CELL, COVERED):
                if int(child.get(tn("number-columns-repeated"), "1")) > 1:
                    repeated_cells += 1
    return {
        "name": sheet_name,
        "physical_rows": len(sheet.rows),
        "logical_rows": sheet.logical_rows,
        "logical_columns": columns,
        "repeated_rows": repeated_rows,
        "repeated_cells": repeated_cells,
        "checksum": checksum,
    }


def inspect_template(path: str) -> Inspection:
    doc = ODSDocument(path)
    return _inspect_document(doc)


def _inspect_document(doc: ODSDocument) -> Inspection:
    sheets = [inspect_sheet(doc, name) for name in doc.sheet_names]
    merges = []
    formulas = []
    for name in doc.sheet_names:
        merges.extend(m.to_dict() for m in merged_ranges()(doc, name))
        for start, repeat, col, width, element in _sheet_formulas(doc)[name]:
            entry = {
                "sheet": name,
                "address": col_row_to_a1(start, col),
                "formula": element.get(tn("formula")),
                "brackets": formula_brackets(element.get(tn("formula"))),
            }
            if repeat > 1:
                entry["row_repeat"] = repeat
            if width > 1:
                entry["column_repeat"] = width
            formulas.append(entry)
    return Inspection(
        sheets=sheets,
        merges=merges,
        formulas=formulas,
        external=_external_dependencies(doc),
    )


def _validate_move(doc: ODSDocument, approval: Approval) -> dict:
    source = approval.source
    target = approval.target
    if (
        source.rect.rows != target.rect.rows
        or source.rect.cols != target.rect.cols
    ):
        raise Refusal(
            "SHAPE_MISMATCH",
            "source is %dx%d but target is %dx%d"
            % (source.rect.rows, source.rect.cols,
               target.rect.rows, target.rect.cols),
        )
    if source.sheet == target.sheet and source.rect.intersects(target.rect):
        raise Refusal("OVERLAP", "source and target overlap on the same sheet")
    for name, rect in ((source.sheet, source.rect), (target.sheet,
        target.rect)):
        if name not in doc.sheet_names:
            raise Refusal(
                "SHEET_MISSING", "sheet %r does not exist" % name
            )
    source_merges = merged_ranges()(doc, source.sheet)
    target_merges = merged_ranges()(doc, target.sheet)
    source_anchor = doc.cell_at(source.sheet, source.rect.row, source.rect.col)
    if (
        source_anchor is not None
        and source_anchor.element.tag == COVERED
    ):
        raise Refusal(
            "SOURCE_ANCHOR_COVERED",
            "source starts inside a merged range; include its anchor cell",
        )
    blocked = blocked_merges(source_merges, source.rect)
    if blocked:
        raise Refusal(
            "SOURCE_MERGE_SPLIT",
            "source covers only part of merged range(s): %s"
            % ", ".join(m.to_dict()["range"] for m in blocked),
        )
    if source.rect.row_end > doc.sheet(source.sheet).logical_rows:
        raise Refusal("SOURCE_OUT_OF_BOUNDS", "source extends past sheet end")
    if target.rect.row_end > doc.sheet(target.sheet).logical_rows:
        raise Refusal("TARGET_OUT_OF_BOUNDS", "target extends past sheet end")
    blocked = blocked_merges(target_merges, target.rect)
    if blocked:
        raise Refusal(
            "TARGET_MERGE_SPLIT",
            "target covers only part of merged range(s): %s"
            % ", ".join(m.to_dict()["range"] for m in blocked),
        )
    for merge in contained_merges(source_merges, source.rect):
        record = doc.cell_at(merge.sheet, merge.row, merge.col)
        if record is None or record.element is not merge.element:
            raise Refusal(
                "MERGE_ANCHOR_MISMATCH",
                "merged range %s does not anchor on its top-left cell"
                % merge.to_dict()["range"],
            )

    for row in range(target.rect.row, target.rect.row_end):
        for col in range(target.rect.col, target.rect.col_end):
            record = doc.cell_at(target.sheet, row, col)
            if not doc.is_blank(record):
                if (target.sheet, row, col) not in approval.overwrite_cells:
                    raise Refusal(
                        "TARGET_OCCUPIED",
                        "%s!%s is not blank and is not on overwrite_cells"
                        % (target.sheet, col_row_to_a1(row, col)),
                    )

    for sheet, row, col in approval.overwrite_cells:
        if sheet != target.sheet or not target.rect.contains(row, col):
            raise Refusal(
                "OVERWRITE_OUTSIDE_TARGET",
                "overwrite %s!%s is outside the approved target"
                % (sheet, col_row_to_a1(row, col)),
            )
    return {
        "source_merges": [
            m.to_dict()
            for m in contained_merges(source_merges, source.rect)
        ],
        "target_merges": [
            m.to_dict()
            for m in contained_merges(target_merges, target.rect)
        ],
        "overwrite_cells": [
            "%s!%s" % (sheet, col_row_to_a1(row, col))
            for sheet, row, col in approval.overwrite_cells
        ],
    }


def _snapshot_region(doc: ODSDocument, rect: Rect) -> List[List[dict]]:
    result = []
    for row in range(rect.row, rect.row_end):
        line = []
        for col in range(rect.col, rect.col_end):
            record = doc.cell_at(rect.sheet, row, col)
            line.append(record.to_record(rect.sheet, doc) if record else None)
        result.append(line)
    return result


def _snapshot_untouched_rows(
    doc: ODSDocument, changed: Sequence[Rect]
) -> List[dict]:
    """Checksum rows that are wholly outside every approved region.

    Rows are matched by their logical start.  A physical row that starts
    before a region but repeats across it is treated as changed, because the
    splice has to split it at the boundary.
    """
    result = []
    for sheet_name in doc.sheet_names:
        sheet = doc.sheet(sheet_name)
        relevant = [rect for rect in changed if rect.sheet == sheet_name]
        for start, repeat, row_element in sheet.rows:
            end = start + repeat
            overlaps = any(
                not (end <= rect.row or start >= rect.row_end)
                for rect in relevant
            )
            if overlaps:
                continue
            result.append(
                {
                    "sheet": sheet_name,
                    "logical_row": start,
                    "physical_repeat": repeat,
                    "checksum": hashlib.sha256(
                        etree.tostring(row_element)
                    ).hexdigest(),
                }
            )
    return result


def _copy_with_sha(template: str, destination: str) -> str:
    shutil.copyfile(template, destination)
    digest = hashlib.sha256()
    with open(destination, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prepare_target(
    doc: ODSDocument, approval: Approval
) -> None:
    """Blank approved overwrite cells and remove stale target merges."""
    target = approval.target
    for sheet, row, col in approval.overwrite_cells:
        record = doc.cell_at(sheet, row, col)
        if record is not None:
            replacement = _blank_clone(record.element)
            parent = record.element.getparent()
            position = parent.index(record.element)
            parent.remove(record.element)
            parent.insert(position, replacement)
    for merge in contained_merges(
        merged_ranges()(doc, target.sheet), target.rect
    ):
        _remove_merge(doc, merge)


def _remove_merge(doc: ODSDocument, merge: MergeRange) -> None:
    parent_element = merge.element
    for attr in (
        tn("number-rows-spanned"),
        tn("number-columns-spanned"),
        tn("number-matrix-rows-spanned"),
        tn("number-matrix-columns-spanned"),
    ):
        parent_element.attrib.pop(attr, None)
    for row in range(merge.row, merge.row + merge.rows):
        for col in range(merge.col, merge.col + merge.cols):
            record = doc.cell_at(merge.sheet, row, col)
            if record is not None and record.element.tag == COVERED:
                record.element.tag = CELL


def _apply_transformation(
    doc: ODSDocument, approval: Approval, source_rect: Rect, target_rect: Rect
) -> dict:
    _ensure_boundaries(doc, source_rect)
    _ensure_boundaries(doc, target_rect)
    _prepare_target(doc, approval)

    merge_payloads = _source_merge_payloads(doc, source_rect)
    block = _extract_block(doc, source_rect)
    _remove_overlapping_merges(doc, source_rect.sheet, source_rect)
    _vacate_block(doc, source_rect)

    _insert_block(doc, target_rect, block)
    _apply_merge_payloads(
        doc,
        target_rect.sheet,
        target_rect.row,
        target_rect.col,
        merge_payloads,
    )
    return _map_unmoved_formulas(doc, approval, source_rect, target_rect)


def apply_approved_move(
    template: str,
    approval: Approval,
    output_dir: str,
    *,
    write_evidence: bool = True,
) -> dict:
    """Validate an approval and write template, moved workbook and evidence."""
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    template_copy = output / "template.ods"
    moved_copy = output / "relocated.ods"
    evidence_path = output / "evidence.json"

    digest = _copy_with_sha(template, str(template_copy))

    try:
        doc = ODSDocument(template)
        details = _validate_move(doc, approval)
    except Refusal as refusal:
        evidence = {
            "approval_id": approval.approval_id,
            "approval": approval.raw,
            "status": "refused",
            "code": refusal.code,
            "message": refusal.message,
            "template": {"path": "template.ods", "sha256": digest},
            "outputs": {
                "template": "template.ods",
                "relocated": None,
            },
        }
        if write_evidence:
            evidence_path.write_text(
                json.dumps(evidence, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        if moved_copy.exists():
            moved_copy.unlink()
        external_stale = output / "external_dependencies.json"
        if external_stale.exists():
            external_stale.unlink()
        raise

    source_rect = approval.source.rect
    target_rect = approval.target.rect
    try:
        dependents = source_dependents(doc, source_rect)
        unaffected_before = _snapshot_untouched_rows(
            doc, [source_rect, target_rect]
        )
        target_before = _snapshot_region(doc, target_rect)
        source_payload_before = _snapshot_region(doc, source_rect)
        unmoved = _apply_transformation(
            doc, approval, source_rect, target_rect
        )
    except Exception:
        if moved_copy.exists():
            moved_copy.unlink()
        raise
    try:
        doc.save(str(moved_copy))
    except Exception:
        if moved_copy.exists():
            moved_copy.unlink()
        raise

    rewritten_rows = set()
    for update in unmoved["reference_updates"]:
        row, _col = a1_to_col_row(update["address"])
        rewritten_rows.add((update["sheet"], row))
    unaffected_before = [
        item
        for item in unaffected_before
        if (item["sheet"], item["logical_row"]) not in rewritten_rows
    ]

    evidence = {
        "approval_id": approval.approval_id,
        "approval": approval.raw,
        "status": "moved",
        "template": {
            "path": "template.ods",
            "sha256": digest,
        },
        "relocated": {
            "path": "relocated.ods",
            "sha256": _file_sha256(str(moved_copy)),
        },
        "source": {
            "region": source_rect.to_dict(),
            "payload": source_payload_before,
            "left_behind": _snapshot_region(doc, source_rect),
            "merges": details["source_merges"],
        },
        "target": {
            "region": target_rect.to_dict(),
            "before": target_before,
            "after": _snapshot_region(doc, target_rect),
            "merges": details["target_merges"],
        },
        "overwrite_cells": details["overwrite_cells"],
        "dependents": dependents,
        "reference_updates": unmoved["reference_updates"],
        "internal_dependencies": unmoved["internal_dependencies"],
        "external_dependencies": _external_dependencies(doc),
        "untouched_rows": unaffected_before,
    }
    if write_evidence:
        evidence_path.write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        external_path = output / "external_dependencies.json"
        if evidence["external_dependencies"]:
            external_path.write_text(
                json.dumps(
                    {
                        "approval_id": approval.approval_id,
                        "template_sha256": digest,
                        "dependencies": evidence["external_dependencies"],
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
        elif external_path.exists():
            external_path.unlink()
    return evidence


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_merge_payloads(
    doc: ODSDocument, rect: Rect
) -> List[dict]:
    """Record merged ranges fully inside the source, relative to the block."""
    payloads = []
    for merge in contained_merges(merged_ranges()(doc, rect.sheet), rect):
        payloads.append(
            {
                "row": merge.row - rect.row,
                "col": merge.col - rect.col,
                "rows": merge.rows,
                "cols": merge.cols,
            }
        )
    return payloads


def _apply_merge_payloads(
    doc: ODSDocument,
    sheet: str,
    origin_row: int,
    origin_col: int,
    payloads: Sequence[dict],
) -> None:
    for merge in payloads:
        row = origin_row + merge["row"]
        col = origin_col + merge["col"]
        record = doc.cell_at(sheet, row, col)
        if record is None:
            continue
        element = record.element
        if merge["rows"] == 1 and merge["cols"] == 1:
            continue
        element.set(tn("number-rows-spanned"), str(merge["rows"]))
        element.set(tn("number-columns-spanned"), str(merge["cols"]))
    # Mark covered cells after all anchors are in place so overlapping
    # temporary coverage from partial anchors does not hide a real cell.
    for merge in payloads:
        row = origin_row + merge["row"]
        col = origin_col + merge["col"]
        for offset_row in range(merge["rows"]):
            for offset_col in range(merge["cols"]):
                if offset_row == 0 and offset_col == 0:
                    continue
                record = doc.cell_at(
                    sheet, row + offset_row, col + offset_col
                )
                if record is not None and record.element.tag == CELL:
                    record.element.tag = COVERED


def _remove_overlapping_merges(
    doc: ODSDocument, sheet: str, rect: Rect
) -> List[dict]:
    removed = []
    for merge in merged_ranges()(doc, sheet):
        if merge.rect.intersects(rect):
            removed.append(
                {
                    "row": merge.row,
                    "col": merge.col,
                    "rows": merge.rows,
                    "cols": merge.cols,
                }
            )
            _remove_merge(doc, merge)
    return removed


def _formula_cell_records(
    doc: ODSDocument,
) -> Iterator[Tuple[str, int, int, etree._Element]]:
    """Yield one record per physical formula cell, not per repeated copy."""
    for sheet_name, formulas in _sheet_formulas(doc).items():
        for start, _repeat, col, _width, element in formulas:
            yield sheet_name, start, col, element


def _map_unmoved_formulas(
    doc: ODSDocument, approval: Approval, source: Rect, target: Rect
) -> dict:
    """Rewrite formula references after cells have reached their new home.

    A formula is moving when its cell is inside the target rectangle.  All
    other formulas are external observers and keep the source sheet's old
    addresses redirected to the target.
    """
    updates = []
    changed = {}
    for sheet_name, row, col, element in _formula_cell_records(doc):
        formula = element.get(tn("formula"))
        moving = sheet_name == target.sheet and target.contains(row, col)
        rewritten, changes = remap_formula(
            formula, sheet_name, source, target, moves_with_block=moving
        )
        if rewritten != formula:
            element.set(tn("formula"), rewritten)
            changed[(sheet_name, row, col)] = rewritten
            updates.append(
                {
                    "sheet": sheet_name,
                    "address": col_row_to_a1(row, col),
                    "old": formula,
                    "new": rewritten,
                    "changes": changes,
                }
            )
    dependencies = _internal_dependency_records(doc, changed)
    return {
        "reference_updates": updates,
        "internal_dependencies": dependencies,
    }


def _internal_dependency_records(
    doc: ODSDocument, changed: Dict[Tuple[str, int, int], str]
) -> List[dict]:
    records = []
    for (sheet_name, row, col), formula in changed.items():
        for inner in formula_brackets(formula):
            try:
                parsed = parse_formula_ref(inner)
            except ValueError:
                continue
            target_sheet = parsed.sheet or sheet_name
            record = doc.cell_at(target_sheet, parsed.row1, parsed.col1)
            records.append(
                {
                    "from": "%s!%s" % (sheet_name, col_row_to_a1(row, col)),
                    "to": "%s!%s" % (
                        target_sheet,
                        col_row_to_a1(parsed.row1, parsed.col1),
                    ),
                    "to_formula": record.element.get(tn("formula"))
                    if record is not None
                    else None,
                }
            )
    return records


def verify_move(
    template: str, relocated: str, evidence: dict
) -> List[str]:
    """Independently re-open both workbooks and check the applied move."""
    problems: List[str] = []
    original = ODSDocument(template)
    result = ODSDocument(relocated)

    original_digest = _file_sha256(template)
    if evidence.get("template", {}).get("sha256") != original_digest:
        problems.append("template.sha256 does not match template.ods")

    approval = parse_approval(evidence["approval"])
    source = approval.source.rect
    target = approval.target.rect

    if list(original.sheet_names) != list(result.sheet_names):
        problems.append("sheet order changed")
        return problems

    template_info = inspect_template(template)
    moved_info = _inspect_document(result)
    by_name = {item["name"]: item for item in template_info.sheets}
    moved_by_name = {item["name"]: item for item in moved_info.sheets}
    for name, item in by_name.items():
        moved = moved_by_name[name]
        if item["logical_rows"] != moved["logical_rows"]:
            problems.append("%s logical row count changed" % name)
        if item["logical_columns"] != moved["logical_columns"]:
            problems.append("%s logical column count changed" % name)
        if name not in (source.sheet, target.sheet):
            if item["physical_rows"] != moved["physical_rows"]:
                problems.append("%s physical rows changed" % name)
            if item["repeated_rows"] != moved["repeated_rows"]:
                problems.append("%s repeat compression changed" % name)
            if item["repeated_cells"] != moved["repeated_cells"]:
                problems.append("%s repeated cells changed" % name)

    if source.sheet != target.sheet:
        if not _all_blank(result, source):
            problems.append("source region is not blank after the move")
    else:
        for row in range(source.row, source.row_end):
            for col in range(source.col, source.col_end):
                if target.contains(row, col):
                    continue
                if not result.is_blank(result.cell_at(source.sheet, row, col)):
                    problems.append(
                        "source cell %s!%s was not left blank"
                        % (source.sheet, col_row_to_a1(row, col))
                    )

    expected = evidence["source"]["payload"]
    for offset_row, line in enumerate(expected):
        for offset_col, item in enumerate(line):
            record = result.cell_at(
                target.sheet, target.row + offset_row, target.col + offset_col
            )
            if item is None:
                continue
            if record is None:
                problems.append(
                    "missing moved cell %s!%s"
                    % (
                        target.sheet,
                        col_row_to_a1(
                            target.row + offset_row, target.col + offset_col
                        ),
                    )
                )
                continue
            if not _same_cell(item, record):
                problems.append(
                    "moved cell differs at %s!%s"
                    % (
                        target.sheet,
                        col_row_to_a1(
                            target.row + offset_row, target.col + offset_col
                        ),
                    )
                )

    for merge in evidence["source"]["merges"]:
        record = result.cell_at(
            target.sheet,
            target.row + merge["row"] - source.row,
            target.col + merge["col"] - source.col,
        )
        if record is None:
            problems.append("moved merge anchor is missing")
            continue
        span = (
            int(record.element.get(tn("number-rows-spanned"), "1")),
            int(record.element.get(tn("number-columns-spanned"), "1")),
        )
        if span != (merge["rows"], merge["cols"]):
            problems.append("moved merge %s lost its span" % merge["range"])
        for offset_row in range(merge["rows"]):
            for offset_col in range(merge["cols"]):
                if offset_row == 0 and offset_col == 0:
                    continue
                covered = result.cell_at(
                    target.sheet,
                    target.row + merge["row"] - source.row + offset_row,
                    target.col + merge["col"] - source.col + offset_col,
                )
                if covered is None or covered.element.tag != COVERED:
                    problems.append("moved merge %s is not fully covered"%
                        merge["range"])

    for update in evidence["reference_updates"]:
        record = result.cell_at(update["sheet"],
            *a1_to_col_row(update["address"]))
        if record is None:
            problems.append("formula cell %s!%s vanished"%
                (update["sheet"], update["address"]))
            continue
        if record.element.get(tn("formula")) != update["new"]:
            problems.append(
                "formula at %s!%s was not updated"
                % (update["sheet"], update["address"])
            )

    for item in evidence.get("dependents", []):
        row, col = a1_to_col_row(item["address"])
        record = result.cell_at(item["sheet"], row, col)
        if record is None:
            problems.append(
                "dependent formula %s!%s vanished"
                % (item["sheet"], item["address"])
            )

    for item in evidence["internal_dependencies"]:
        sheet, address = item["to"].split("!", 1)
        row, col = a1_to_col_row(address)
        record = result.cell_at(sheet, row, col)
        if record is None:
            problems.append("dependency target %s is missing" % item["to"])

    original_untouched = {
        (item["sheet"], item["logical_row"]): item["checksum"]
        for item in evidence["untouched_rows"]
    }
    for sheet_name in result.sheet_names:
        sheet = result.sheet(sheet_name)
        for start, _repeat, row_element in sheet.rows:
            key = (sheet_name, start)
            if key in original_untouched:
                checksum = hashlib.sha256(
                    etree.tostring(row_element)
                ).hexdigest()
                if checksum != original_untouched[key]:
                    problems.append(
                        "untouched row %s!%d changed" % (sheet_name, start + 1)
                    )
    return problems


def _all_blank(doc: ODSDocument, rect: Rect) -> bool:
    for row in range(rect.row, rect.row_end):
        for col in range(rect.col, rect.col_end):
            if not doc.is_blank(doc.cell_at(rect.sheet, row, col)):
                return False
    return True


def _same_cell(expected: dict, record: CellRecord) -> bool:
    element = record.element
    if expected.get("value_type") != element.get(on("value-type")):
        return False
    if expected.get("style") != element.get(sn("style-name")):
        return False
    if expected.get("formula") != element.get(tn("formula")):
        return False
    if expected.get("text") != "".join(element.itertext()):
        return False
    for key, value in expected.get("attributes", {}).items():
        if element.get(key) != value:
            return False
    if expected.get("covered") != (element.tag == COVERED):
        return False
    span = expected.get("span")
    if span:
        actual = (
            int(element.get(tn("number-rows-spanned"), "1")),
            int(element.get(tn("number-columns-spanned"), "1")),
        )
        if actual != tuple(span):
            return False
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Move an approved block between ODS sheets"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser(
        "inspect", help="list sheets, merges and formula dependencies"
    )
    inspect_parser.add_argument("template")

    apply_parser = subparsers.add_parser(
        "apply", help="apply an approval and write both workbooks"
    )
    apply_parser.add_argument("template")
    apply_parser.add_argument("approval")
    apply_parser.add_argument(
        "--output", default="relocated", help="output directory"
    )

    verify_parser = subparsers.add_parser(
        "verify", help="re-check a moved workbook against its evidence"
    )
    verify_parser.add_argument("template")
    verify_parser.add_argument("relocated")
    verify_parser.add_argument("evidence")

    arguments = parser.parse_args(argv)
    if arguments.command == "inspect":
        report = inspect_template(arguments.template)
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0
    if arguments.command == "apply":
        approval = load_approval(arguments.approval)
        try:
            evidence = apply_approved_move(
                arguments.template, approval, arguments.output
            )
        except Refusal as refusal:
            print(
                json.dumps(
                    {"status": "refused", "code": refusal.code,
                        "message": refusal.message},
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 2
        print(
            json.dumps(
                {
                    "status": evidence["status"],
                    "approval_id": evidence["approval_id"],
                    "template": evidence["template"],
                    "relocated": evidence["relocated"],
                    "reference_updates": len(evidence["reference_updates"]),
                    "external_dependencies": len(
                        evidence["external_dependencies"]
                    ),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if arguments.command == "verify":
        with open(arguments.evidence, "r", encoding="utf-8") as handle:
            evidence = json.load(handle)
        problems = verify_move(
            arguments.template, arguments.relocated, evidence
        )
        print(
            json.dumps(
                {"status": "ok" if
                    not problems else "problems", "problems": problems},
                indent=2,
            )
        )
        return 0 if not problems else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
