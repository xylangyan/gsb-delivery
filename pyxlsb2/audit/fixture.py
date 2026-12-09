"""Deterministic XLSB fixture builder for the audit tests.

The builder emits genuine OOXML/XLSB packages whose binary parts parse through
the stock :mod:`pyxlsb2` readers. Audit only records (workbook identity, cell
revisions, defined name revisions and the rename log) use reserved revision
record ids plus one synthetic workbook identity id; the stock record reader
represents them as unknown records, while :class:`~pyxlsb2.audit.reader`
decodes their payloads.
"""

from dataclasses import dataclass, field
from zipfile import ZipFile, ZIP_DEFLATED
from io import BytesIO

from .. import recordtypes as rt
from . import binfmt

WORKBOOK_ID_RECORD = 2048
RR_CHG_CELL = rt.RR_CHG_CELL
RR_REN_SHEET = rt.RR_REN_SHEET
RR_DEF_NAME = rt.RR_DEF_NAME

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="bin" ContentType="application/vnd.ms-excel.'
    'sheet.binary.macroEnabled.main"/>'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
    'package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '{overrides}'
    '</Types>'
)

ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
    'relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/officeDocument" Target="xl/workbook.bin"/>'
    '</Relationships>'
)

WORKSHEET_REL_TYPE = (
    'http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet'
)
STYLES_REL_TYPE = (
    'http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles'
)


@dataclass
class CellSpec(object):
    kind: str
    value: object = None
    formula: bytes = None
    error_code: int = None
    style: int = 0


@dataclass
class SheetSpec(object):
    sheet_id: int
    name: str
    cells: dict = field(default_factory=dict)
    revisions: dict = field(default_factory=dict)


@dataclass
class ExternalLinkSpec(object):
    rid: str
    workbook_id: str


@dataclass
class ExternSheetSpec(object):
    supporting_link_index: int
    first_sheet: int
    last_sheet: int


@dataclass
class DefinedNameSpec(object):
    name: str
    formula: bytes
    itab: int = 0xFFFFFFFF
    revision: int = 0


@dataclass
class RenameSpec(object):
    sheet_id: int
    old_name: str
    new_name: str
    revision: int


@dataclass
class WorkbookSpec(object):
    workbook_id: str
    sheets: list
    external_links: list = field(default_factory=list)
    extern_sheets: list = field(default_factory=list)
    defined_names: list = field(default_factory=list)
    renames: list = field(default_factory=list)
    self_links: int = 0
    same_links: int = 0


def _cell_record(spec, col):
    if spec.kind == 'blank':
        return binfmt.cell_blank(col, spec.style)
    if spec.kind == 'num':
        if isinstance(spec.value, int) and abs(spec.value) < (1 << 29):
            return binfmt.cell_rk(col, spec.value, spec.style)
        return binfmt.cell_real(col, float(spec.value), spec.style)
    if spec.kind == 'bool':
        return binfmt.cell_bool(col, spec.value, spec.style)
    if spec.kind == 'error':
        return binfmt.cell_error(col, spec.error_code, spec.style)
    if spec.kind == 'string':
        return binfmt.cell_string(col, spec.value, spec.style)
    if spec.kind == 'fmla_num':
        return binfmt.formula_num(col, float(spec.value), spec.formula, spec.style)
    if spec.kind == 'fmla_bool':
        return binfmt.formula_bool(col, spec.value, spec.formula, spec.style)
    if spec.kind == 'fmla_error':
        return binfmt.formula_error(col, spec.error_code, spec.formula, spec.style)
    if spec.kind == 'fmla_string':
        return binfmt.formula_string(col, spec.value, spec.formula, spec.style)
    raise ValueError('unknown cell kind: {}'.format(spec.kind))


def _build_sheet_part(sheet):
    parts = [binfmt.record(rt.BEGIN_SHEET)]
    if sheet.cells:
        max_row = max(row for row, _ in sheet.cells)
        max_col = max(col for _, col in sheet.cells)
    else:
        max_row = max_col = 0
    parts.append(binfmt.ws_dim(0, max_row, 0, max_col))
    parts.append(binfmt.record(rt.BEGIN_SHEET_DATA))

    rows = {}
    for (row, col), cell in sorted(sheet.cells.items()):
        rows.setdefault(row, []).append((col, cell))
    for row in sorted(rows):
        parts.append(binfmt.row_header(row))
        for col, cell in sorted(rows[row]):
            parts.append(_cell_record(cell, col))
    parts.append(binfmt.record(rt.END_SHEET_DATA))

    for (row, col), revision in sorted(sheet.revisions.items()):
        payload = binfmt.u32(row) + binfmt.u32(col) + binfmt.u32(revision)
        parts.append(binfmt.record(RR_CHG_CELL, payload))

    parts.append(binfmt.record(rt.END_SHEET))
    return b''.join(parts)


def _build_workbook_part(spec):
    parts = [
        binfmt.record(rt.BEGIN_BOOK),
        binfmt.record(rt.FILE_VERSION),
        binfmt.wb_prop(),
        binfmt.record(WORKBOOK_ID_RECORD, binfmt.xlsb_string(spec.workbook_id)),
        binfmt.record(rt.BEGIN_BUNDLE_SHS),
    ]

    for index, sheet in enumerate(spec.sheets):
        rid = 'rIdSheet{}'.format(index + 1)
        parts.append(binfmt.bundle_sheet(0, sheet.sheet_id, rid, sheet.name))
    parts.append(binfmt.record(rt.END_BUNDLE_SHS))

    if (spec.external_links or spec.extern_sheets
            or spec.self_links or spec.same_links):
        parts.append(binfmt.record(rt.BEGIN_EXTERNALS))
        for _ in range(spec.self_links):
            parts.append(binfmt.record(rt.SUP_SELF))
        for _ in range(spec.same_links):
            parts.append(binfmt.record(rt.SUP_SAME))
        for link in spec.external_links:
            parts.append(binfmt.sup_book_src(link.rid))
        if spec.extern_sheets:
            parts.append(binfmt.extern_sheet([
                (item.supporting_link_index, item.first_sheet, item.last_sheet)
                for item in spec.extern_sheets
            ]))
        parts.append(binfmt.record(rt.END_EXTERNALS))

    for name in spec.defined_names:
        parts.append(binfmt.defined_name(name.name, name.formula, name.itab))
        payload = (binfmt.xlsb_string(name.name) + binfmt.u32(name.itab)
                   + binfmt.u32(name.revision))
        parts.append(binfmt.record(RR_DEF_NAME, payload))

    for rename in spec.renames:
        parts.append(binfmt.rename_record(
            rename.sheet_id, rename.old_name, rename.new_name, rename.revision))

    parts.append(binfmt.record(rt.END_BOOK))
    return b''.join(parts)


def _build_workbook_rels(spec):
    relationships = []
    for index in range(len(spec.sheets)):
        relationships.append(
            '<Relationship Id="rIdSheet{idx}" Type="{wstype}" '
            'Target="worksheets/sheet{idx}.bin"/>'.format(
                idx=index + 1, wstype=WORKSHEET_REL_TYPE))
    relationships.append(
        '<Relationship Id="rIdStyles" Type="{styletype}" '
        'Target="styles.bin"/>'.format(styletype=STYLES_REL_TYPE))
    for index, link in enumerate(spec.external_links):
        relationships.append(
            '<Relationship Id="{rid}" Type="http://schemas.microsoft.com/office/'
            '2006/relationships/externalLinkPath" Target="{target}"/>'.format(
                rid=link.rid, target=link.workbook_id))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        'relationships">{}</Relationships>'.format(''.join(relationships))
    )


def _build_content_types(spec):
    overrides = []
    for index in range(len(spec.sheets)):
        overrides.append(
            '<Override PartName="/xl/worksheets/sheet{}.bin" '
            'ContentType="application/vnd.ms-excel.worksheet"/>'.format(index + 1))
    return CONTENT_TYPES.format(overrides=''.join(overrides))


def _build_styles_part():
    return (binfmt.record(rt.BEGIN_STYLE_SHEET)
            + binfmt.record(rt.END_STYLE_SHEET))


def build_workbook(spec):
    """Serialize a :class:`WorkbookSpec` to XLSB package bytes."""
    buffer = BytesIO()
    with ZipFile(buffer, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', _build_content_types(spec))
        archive.writestr('_rels/.rels', ROOT_RELS)
        archive.writestr('xl/_rels/workbook.bin.rels',
                         _build_workbook_rels(spec))
        archive.writestr('xl/workbook.bin', _build_workbook_part(spec))
        archive.writestr('xl/styles.bin', _build_styles_part())
        for index, sheet in enumerate(spec.sheets):
            archive.writestr('xl/worksheets/sheet{}.bin'.format(index + 1),
                             _build_sheet_part(sheet))
    return buffer.getvalue()


def write_workbook(path, spec):
    with open(path, 'wb') as handle:
        handle.write(build_workbook(spec))
    return path
