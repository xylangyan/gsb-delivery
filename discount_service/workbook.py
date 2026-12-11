"""XLSX access: one-time per-version index plus bounded streaming window reads.

Window reads never materialize a whole-sheet copy: the sheet XML is streamed
and parsing stops once every needed row has been seen, so a narrow window
inside a sheet with tens of thousands of rows only scans the rows above and
inside that window.
"""

import io
import zipfile
from xml.etree import ElementTree as ET

from .formatting import BUILTIN_FORMATS
from .model import parse_cell, parse_range

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


class SheetIndex:
    """Small per-version metadata parsed once from the workbook bytes."""

    def __init__(self, sheet_name, sheet_path, merges, style_fmts):
        self.sheet_name = sheet_name
        self.sheet_path = sheet_path
        self.merges = tuple(merges)  # (row1, col1, row2, col2)
        self.style_fmts = tuple(style_fmts)

    def merges_intersecting(self, rng):
        return [m for m in self.merges if _intersect(m, rng)]

    def merge_containing(self, row, col):
        for m in self.merges:
            if m[0] <= row <= m[2] and m[1] <= col <= m[3]:
                return m
        return None


def _intersect(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def load_index(xlsx_bytes):
    """Parse sheet location, merge table and number formats (small structures)."""
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        sheet_name, sheet_path = _first_sheet(zf)
        style_fmts = _parse_styles(zf)
        merges = _parse_merges(zf, sheet_path)
    return SheetIndex(sheet_name, sheet_path, merges, style_fmts)


def _first_sheet(zf):
    root = ET.fromstring(zf.read("xl/workbook.xml"))
    sheet_el = None
    for el in root.iter():
        if _local(el.tag) == "sheet":
            sheet_el = el
            break
    if sheet_el is None:
        raise ValueError("workbook has no sheets")
    name = sheet_el.get("name")
    rel_id = sheet_el.get("{%s}id" % _REL_NS)
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    target = None
    for rel in rels:
        if rel.get("Id") == rel_id:
            target = rel.get("Target")
            break
    if target is None:
        raise ValueError("sheet relationship not found")
    if target.startswith("/"):
        path = target.lstrip("/")
    else:
        path = "xl/" + target
    parts = []
    for part in path.split("/"):
        if part == "..":
            parts.pop()
        elif part and part != ".":
            parts.append(part)
    return name, "/".join(parts)


def _parse_styles(zf):
    try:
        root = ET.fromstring(zf.read("xl/styles.xml"))
    except KeyError:
        return []
    custom = {}
    cell_xfs = []
    for el in root.iter():
        tag = _local(el.tag)
        if tag == "numFmt":
            custom[int(el.get("numFmtId"))] = el.get("formatCode")
        elif tag == "cellXfs":
            for xf in el:
                if _local(xf.tag) == "xf":
                    cell_xfs.append(int(xf.get("numFmtId", "0")))
    fmts = []
    for num_fmt_id in cell_xfs:
        if num_fmt_id in custom:
            fmts.append(custom[num_fmt_id])
        else:
            fmts.append(BUILTIN_FORMATS.get(num_fmt_id, "General"))
    return fmts


def _parse_merges(zf, sheet_path):
    merges = []
    for _event, elem in ET.iterparse(zf.open(sheet_path), events=("end",)):
        tag = _local(elem.tag)
        if tag == "mergeCell":
            merges.append(parse_range(elem.get("ref")))
            elem.clear()
        elif tag == "row":
            elem.clear()  # keep memory bounded; merges live after sheetData
    return merges


class _Done(Exception):
    pass


def read_cells(xlsx_bytes, index, needed):
    """Read exactly the needed cells, streaming and stopping early.

    Returns (values, rows_scanned) where values maps (row, col) to
    (stored_value, number_format). Cells absent from the sheet XML are
    simply missing from the result (truly blank).
    """
    needed = set(needed)
    if not needed:
        return {}, 0
    max_row = max(row for row, _col in needed)
    found = {}
    rows_scanned = 0
    shared = None
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        try:
            for _event, elem in ET.iterparse(zf.open(index.sheet_path), events=("end",)):
                if _local(elem.tag) != "row":
                    continue
                row_num = int(elem.get("r", "0") or 0)
                if row_num > max_row:
                    raise _Done
                rows_scanned += 1
                for cell in elem:
                    if _local(cell.tag) != "c":
                        continue
                    ref = cell.get("r")
                    if not ref:
                        continue
                    row, col = parse_cell(ref)
                    if (row, col) not in needed:
                        continue
                    value, shared = _cell_value(zf, cell, shared)
                    fmt = index.style_fmts[_style_index(cell)] if index.style_fmts else "General"
                    found[(row, col)] = (value, fmt)
                elem.clear()
                if rows_scanned and not needed - found.keys() and row_num >= max_row:
                    raise _Done
        except _Done:
            pass
    return found, rows_scanned


def _style_index(cell):
    try:
        return int(cell.get("s", "0"))
    except ValueError:
        return 0


def _cell_value(zf, cell, shared):
    cell_type = cell.get("t", "n")
    raw = None
    for child in cell:
        if _local(child.tag) == "v":
            raw = child.text
            break
        if _local(child.tag) == "is":
            for node in child.iter():
                if _local(node.tag) == "t" and node.text:
                    raw = node.text
                    break
    if raw is None:
        return None, shared
    if cell_type == "s":
        if shared is None:
            shared = _load_shared_strings(zf)
        return shared[int(raw)], shared
    if cell_type in ("str", "inlineStr"):
        return raw, shared
    if cell_type == "b":
        return raw == "1", shared
    try:
        number = float(raw)
    except ValueError:
        return raw, shared
    if number.is_integer() and "." not in raw and "e" not in raw.lower():
        return int(number), shared
    return number, shared


def _load_shared_strings(zf):
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    strings = []
    for si in root:
        text = "".join(node.text or "" for node in si.iter() if _local(node.tag) == "t")
        strings.append(text)
    return strings


def create_sample_workbook(path, data_rows=30000):
    """Build the baseline workbook: merged B2:D4 anchor 0.25 formatted `0%`,
    preserved content outside the region, and tens of thousands of extra rows."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Discounts"
    ws.merge_cells("B2:D4")
    ws["B2"] = 0.25
    ws["B2"].number_format = "0%"
    # Content outside the approval region that must stay untouched.
    ws.merge_cells("F2:G3")
    ws["F2"] = 0.75
    ws["F2"].number_format = "0%"
    ws["H2"] = 0.1
    ws["H2"].number_format = "0.00%"
    ws["A1"] = "id"
    ws["A2"] = "region-anchor"
    for offset in range(data_rows):
        row = 10 + offset
        ws.cell(row=row, column=1, value=offset + 1)
        ws.cell(row=row, column=2, value=round((offset % 17) / 100.0, 2))
        ws.cell(row=row, column=3, value=1000 + offset)
    wb.save(path)
    return path
