"""
Raw-XML XLSX factory for the formula-credential / audit tests.

The task's workbooks deliberately contain structures openpyxl cannot write
through its public API (formula cells with explicit cached values, shared
formula followers that only carry a shared index, boolean caches, ...).  This
helper writes minimal but valid XLSX packages so the tests exercise the real
on-disk records.
"""

from __future__ import annotations

import zipfile
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

WORKSHEET_CONTENT_TYPE = (
    'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml'
)

NO_CACHE = object()


def column_letter(column: int) -> str:
    letters = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def address(row: int, column: int) -> str:
    return f"{column_letter(column)}{row}"


def parse_address(ref: str) -> Tuple[int, int]:
    column_letters = ""
    index = 0
    while index < len(ref) and ref[index].isalpha():
        column_letters += ref[index]
        index += 1
    row = int(ref[index:])
    column = 0
    for char in column_letters:
        column = column * 26 + (ord(char.upper()) - 64)
    return row, column


def encode_cell(
    ref: str,
    *,
    value: Any = None,
    kind: str = "literal",
    formula: Optional[str] = None,
    formula_attrs: str = "",
    cache: Any = NO_CACHE,
    cache_type: Optional[str] = None,
) -> str:
    """
    Encode one ``<c>`` record.

    kind:
        ``literal`` (default) -- ``value`` is a python str/int/float/bool/None;
        ``text`` -- force inline string;
        ``blank`` -- an explicit empty cell record.
    formula:
        formula body as stored (leading ``=`` optional); ``""`` with
        formula_attrs produces a self-closing ``<f .../>`` shared follower.
    cache:
        cached python value to write next to the formula; use ``NO_CACHE`` to
        omit the ``<v>`` element.  Numeric ``0`` and boolean ``False`` are
        written faithfully.
    """
    attributes = [f'r="{ref}"']
    cell_type: Optional[str] = None
    inner = ""

    if formula is not None:
        body = formula[1:] if formula.startswith("=") else formula
        attrs = f" {formula_attrs}" if formula_attrs else ""
        if body:
            inner += f"<f{attrs}>{escape(body)}</f>"
        else:
            inner += f"<f{attrs}/>"

        if cache is not NO_CACHE:
            if cache_type == "boolean" or isinstance(cache, bool):
                cell_type = "b"
                inner += f"<v>{1 if cache else 0}</v>"
            elif isinstance(cache, str):
                cell_type = cache_type or "str"
                inner += f"<v>{escape(cache)}</v>"
            elif cache is None:
                inner += "<v></v>"
            else:
                inner += f"<v>{cache}</v>"

    if kind == "blank":
        pass
    elif kind == "text" or isinstance(value, str):
        cell_type = "inlineStr"
        inner += f'<is><t xml:space="preserve">{escape("" if value is None else value)}</t></is>'
    elif isinstance(value, bool):
        cell_type = "b"
        inner += f"<v>{1 if value else 0}</v>"
    elif isinstance(value, (int, float)):
        inner += f"<v>{value}</v>"
    elif value is None and formula is None:
        # Explicit empty record.
        pass

    if cell_type is not None:
        attributes.append(f't="{cell_type}"')
    return f"<c {' '.join(attributes)}>{inner}</c>"


class SheetBuilder:
    def __init__(self, name: str):
        self.name = name
        self._cells: Dict[str, str] = {}
        self._dimension: Optional[str] = None

    def set_dimension(self, ref: str) -> "SheetBuilder":
        self._dimension = ref
        return self

    def add(self, cell_xml: str) -> "SheetBuilder":
        ref = cell_xml.split('r="', 1)[1].split('"', 1)[0]
        self._cells[ref] = cell_xml
        return self

    def text(self, ref: str, value: str) -> "SheetBuilder":
        return self.add(encode_cell(ref, value=value, kind="text"))

    def number(self, ref: str, value: Any) -> "SheetBuilder":
        return self.add(encode_cell(ref, value=value, kind="literal"))

    def boolean(self, ref: str, value: bool) -> "SheetBuilder":
        return self.add(encode_cell(ref, value=value, kind="literal"))

    def blank(self, ref: str) -> "SheetBuilder":
        return self.add(encode_cell(ref, kind="blank"))

    def space(self, ref: str, spaces: str = " ") -> "SheetBuilder":
        return self.add(encode_cell(ref, value=spaces, kind="text"))

    def formula(
        self,
        ref: str,
        body: str,
        *,
        cache: Any = NO_CACHE,
        cache_type: Optional[str] = None,
    ) -> "SheetBuilder":
        return self.add(encode_cell(
            ref, formula=body, cache=cache, cache_type=cache_type
        ))

    def shared_master(
        self,
        ref: str,
        shared_index: str,
        range_ref: str,
        body: str,
        *,
        cache: Any = NO_CACHE,
        cache_type: Optional[str] = None,
    ) -> "SheetBuilder":
        return self.add(encode_cell(
            ref,
            formula=body,
            formula_attrs=f't="shared" si="{shared_index}" ref="{range_ref}"',
            cache=cache,
            cache_type=cache_type,
        ))

    def shared_follower(
        self,
        ref: str,
        shared_index: str,
        *,
        cache: Any = NO_CACHE,
        cache_type: Optional[str] = None,
    ) -> "SheetBuilder":
        return self.add(encode_cell(
            ref,
            formula="",
            formula_attrs=f't="shared" si="{shared_index}"',
            cache=cache,
            cache_type=cache_type,
        ))

    def xml(self) -> str:
        rows: Dict[int, List[Tuple[int, str]]] = {}
        max_row = max_col = 0
        min_row = min_col = 10**9
        for ref, cell_xml in self._cells.items():
            row, column = parse_address(ref)
            rows.setdefault(row, []).append((column, cell_xml))
            max_row = max(max_row, row)
            max_col = max(max_col, column)
            min_row = min(min_row, row)
            min_col = min(min_col, column)
        dimension = self._dimension or (
            f"{address(min_row, min_col)}:{address(max_row, max_col)}"
        )
        parts = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            f'<worksheet xmlns="{MAIN_NS}">',
            f'<dimension ref="{dimension}"/>',
            "<sheetData>",
        ]
        for row_number in sorted(rows):
            cells = "".join(xml for _column, xml in sorted(rows[row_number]))
            parts.append(f'<row r="{row_number}">{cells}</row>')
        parts.append("</sheetData></worksheet>")
        return "".join(parts)


class WorkbookBuilder:
    def __init__(self) -> None:
        self.sheets: List[SheetBuilder] = []

    def add_sheet(self, name: str) -> SheetBuilder:
        sheet = SheetBuilder(name)
        self.sheets.append(sheet)
        return sheet

    def save(self, path: str) -> str:
        overrides = "\n".join(
            f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
            f'ContentType="{WORKSHEET_CONTENT_TYPE}"/>'
            for i in range(len(self.sheets))
        )
        sheet_tags = "".join(
            f'<sheet name="{escape(sheet.name)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
            for i, sheet in enumerate(self.sheets)
        )
        rels = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            f'<Relationships xmlns="{PKG_REL_NS}">',
        ]
        for i in range(len(self.sheets)):
            rels.append(
                f'<Relationship Id="rId{i + 1}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{i + 1}.xml"/>'
            )
        rels.append(
            f'<Relationship Id="rId{len(self.sheets) + 1}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            f'Target="styles.xml"/>'
        )
        rels.append("</Relationships>")

        content_types = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml"
    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
{overrides}
<Override PartName="/xl/styles.xml"
    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

        root_rels = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="{PKG_REL_NS}">
<Relationship Id="rId1"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    Target="xl/workbook.xml"/>
</Relationships>"""

        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}">'
            f"<sheets>{sheet_tags}</sheets></workbook>"
        )
        styles_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<styleSheet xmlns="{MAIN_NS}">'
            '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
            '<borders count="1"><border/></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>"
        )

        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", content_types)
            archive.writestr("_rels/.rels", root_rels)
            archive.writestr("xl/workbook.xml", workbook_xml)
            archive.writestr("xl/_rels/workbook.xml.rels", "".join(rels))
            archive.writestr("xl/styles.xml", styles_xml)
            for i, sheet in enumerate(self.sheets):
                archive.writestr(f"xl/worksheets/sheet{i + 1}.xml", sheet.xml())
        return path


# ---------------------------------------------------------------------------
# Spec scenario builders
# ---------------------------------------------------------------------------


def build_small_roll(path: str, *, fourth_row: str = "formula") -> str:
    """
    The 小卷 workbook with a same-shaped decoy page.

    fourth_row:
        ``"formula"`` -- A4 is a normal formula without cache (spec default);
        ``"space"``   -- A4 is an explicit single-space text cell;
        ``"blank"``   -- A4 is an explicit empty record.
    """
    book = WorkbookBuilder()
    real = book.add_sheet("小卷")
    real.text("A1", "收货账备注：第 1 行作备注")
    real.text("A2", "金额")
    real.number("A3", 7)
    if fourth_row == "formula":
        real.formula("A4", "1+1")
    elif fourth_row == "space":
        real.space("A4", " ")
    elif fourth_row == "blank":
        real.blank("A4")
    else:
        raise ValueError(fourth_row)
    real.formula("A5", "2-2", cache=0)
    real.number("A6", 80)

    decoy = book.add_sheet("同形假页")
    decoy.text("A1", "同形假页备注")
    decoy.text("A2", "金额")
    decoy.number("A3", 7)
    decoy.formula("A4", "999+1", cache=42)
    decoy.formula("A5", "3-3", cache=0)
    decoy.number("A6", 80)

    return book.save(path)


def build_shared_pair(path: str) -> str:
    """Two same-shaped pages that both use shared index 0 but different masters."""
    book = WorkbookBuilder()

    page1 = book.add_sheet("共享一页")
    page1.number("C1", 100)
    page1.number("A2", 1)
    page1.shared_master("B2", "0", "B2:B5", "A2+$C$1")
    page1.shared_follower("B3", "0")
    page1.number("A4", 40)
    page1.shared_follower("B4", "0", cache=0)
    page1.number("A5", 50)
    page1.shared_follower("B5", "0")
    page1.set_dimension("A1:C5")

    page2 = book.add_sheet("共享二页")
    page2.number("C1", 200)
    page2.number("D2", 2)
    page2.shared_master("B2", "0", "B2:B5", "D2+$C$1")
    page2.shared_follower("B3", "0")
    page2.number("D4", 70)
    page2.shared_follower("B4", "0", cache=0)
    page2.number("D5", 80)
    page2.shared_follower("B5", "0")
    page2.set_dimension("A1:D5")

    return book.save(path)


def build_zero_bool_workbook(path: str) -> str:
    """Numeric zero cache and boolean false cache must stay distinct."""
    book = WorkbookBuilder()
    sheet = book.add_sheet("零与假")
    sheet.text("A1", "数值零")
    sheet.formula("A2", "2-2", cache=0)
    sheet.text("B1", "布尔假")
    sheet.formula("B2", "TRUE()", cache=False, cache_type="boolean")
    sheet.boolean("C2", False)
    sheet.number("D2", 0)
    return book.save(path)


def build_plain_workbook(path: str) -> str:
    book = WorkbookBuilder()
    sheet = book.add_sheet("普通")
    sheet.text("A1", "name")
    sheet.text("B1", "amount")
    sheet.text("A2", "alpha")
    sheet.number("B2", 1)
    sheet.text("A3", "beta")
    sheet.number("B3", 2)
    return book.save(path)
