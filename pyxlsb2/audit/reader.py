"""Streaming XLSB reader used by the audit engine.

The stock :class:`pyxlsb2.recordreader.RecordReader` parses the ordinary cell
records, while a small raw record walker additionally captures the audit
specific records (workbook identity, cell revisions, rename log and defined
name revisions). Only the parts the audit actually needs are opened, so the
hundreds of unrelated sheets that may be present in a reviewed workbook never
leave the zip container.
"""

import zlib
from io import BytesIO
from zipfile import ZipFile

from .. import recordtypes as rt
from ..datareader import DataReader
from ..recordreader import RecordReader
from ..records import SheetRecord, Name as NameRecord
from .model import (
    WorkbookIdentity,
    SheetIdentity,
    RenameRecord,
    CellRevision,
    ORIGIN_CONSTANT,
    ORIGIN_FORMULA_CACHE,
    ORIGIN_ERROR_CACHE,
    ORIGIN_NO_VALUE,
)

# Synthetic audit record ids. The RR_* values reuse the MS-XLSB revision
# record identifiers; WORKBOOK_ID lives in the unused 0x800 range.
AUDIT_WORKBOOK_ID = 2048
RR_CHG_CELL = rt.RR_CHG_CELL
RR_REN_SHEET = rt.RR_REN_SHEET
RR_DEF_NAME = rt.RR_DEF_NAME

_FORMULA_TYPES = {rt.FMLA_STRING, rt.FMLA_NUM, rt.FMLA_BOOL, rt.FMLA_ERROR}


class MeteredPackage(object):
    """Zip wrapper counting the decompressed bytes handed to readers."""

    def __init__(self, source):
        if hasattr(source, 'read') and hasattr(source, 'namelist'):
            self._zf = source
            self._owns = False
        else:
            self._zf = ZipFile(source, 'r')
            self._owns = True
        self.bytes_read = 0

    def namelist(self):
        return self._zf.namelist()

    def read(self, name):
        try:
            data = self._zf.read(name)
        except KeyError:
            return None
        self.bytes_read += len(data)
        return data

    def open_part(self, name):
        data = self.read(name)
        if data is None:
            return None
        return BytesIO(data)

    def close(self):
        if self._owns:
            self._zf.close()


def _read_var_int(data, offset):
    value = 0
    for shift in range(0, 28, 7):
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
    return value, offset


def iter_raw_records(data):
    """Yield ``(record_type, payload_bytes)`` tuples from a binary part."""
    offset = 0
    size = len(data)
    while offset < size:
        rectype, offset = _read_var_int(data, offset)
        reclen, offset = _read_var_int(data, offset)
        payload = data[offset:offset + reclen]
        offset += reclen
        yield rectype, payload


class SupportingLink(object):
    """One BrtSup* entry in the externals section."""

    __slots__ = ('kind', 'workbook_id')

    def __init__(self, kind, workbook_id=None):
        self.kind = kind
        self.workbook_id = workbook_id


class ObservedCell(object):
    """A cell exactly as stored in the sheet part."""

    __slots__ = ('row', 'col', 'rectype', 'origin_kind', 'value',
                 'formula', 'style_id', 'origin_ref')

    def __init__(self, row, col, rectype, origin_kind, value, formula,
                 style_id, origin_ref):
        self.row = row
        self.col = col
        self.rectype = rectype
        self.origin_kind = origin_kind
        self.value = value
        self.formula = formula
        self.style_id = style_id
        self.origin_ref = origin_ref


class SheetObservation(object):
    """The cells and per cell revisions gathered from one sheet part."""

    def __init__(self, part_name, sheet):
        self.part_name = part_name
        self.sheet = sheet
        self.cells = {}
        self.revisions = {}

    def cell_revision(self, row, col):
        return self.revisions.get((row, col))


class PackageReader(object):
    """Reads identity metadata and sheet observations from one package."""

    def __init__(self, source):
        self.package = MeteredPackage(source)
        self.external_readers = {}
        self._parse_workbook()

    def attach_external_readers(self, readers):
        self.external_readers.update(readers)

    def _parse_workbook(self):
        data = self.package.read('xl/workbook.bin')
        if data is None:
            data = self.package.read('xl\\workbook.bin')

        self.workbook_id = None
        self.sheets = []
        self.renames = []
        self.supporting_links = []
        self.extern_sheets = []
        self.defined_names = {}
        self.name_revisions = {}
        self.name_keys = []
        self._relationships = self._read_relationships()

        for rectype, payload in iter_raw_records(data):
            reader = DataReader(payload)
            if rectype == AUDIT_WORKBOOK_ID:
                self.workbook_id = reader.read_string()
            elif rectype == rt.BUNDLE_SH:
                sheet = SheetRecord.read(reader, rectype, len(payload))
                sheet.loc = self._relationships.get(sheet.rId, (None, None))[1]
                self.sheets.append(sheet)
            elif rectype == rt.SUP_SELF:
                self.supporting_links.append(SupportingLink('self'))
            elif rectype == rt.SUP_SAME:
                self.supporting_links.append(SupportingLink('same'))
            elif rectype == rt.SUP_ADDIN:
                self.supporting_links.append(SupportingLink('addin'))
            elif rectype == rt.SUP_BOOK_SRC:
                rid = reader.read_string()
                target = self._relationships.get(rid, (None, rid))[1]
                self.supporting_links.append(SupportingLink('external', target))
            elif rectype == rt.EXTERN_SHEET:
                count = reader.read_int()
                for _ in range(count):
                    self.extern_sheets.append((
                        reader.read_signed_int(),
                        reader.read_signed_int(),
                        reader.read_signed_int(),
                    ))
            elif rectype == rt.NAME:
                # The stock Name record discards itab; decode it here so the
                # workbook global vs sheet local scope of a name is retained.
                reader.read_int()  # flags
                reader.read_byte()  # chKey
                itab = reader.read_int()
                name_text = reader.read_string()
                formula_size = reader.read_int()
                formula_raw = reader.read(formula_size) if formula_size else b''
                name = NameRecord(name_text, formula_raw)
                name.itab = itab
                key = (name.itab, name.name)
                self.name_keys.append(key)
                self.defined_names[key] = name
            elif rectype == RR_DEF_NAME:
                name = reader.read_string()
                itab = reader.read_int()
                self.name_revisions[(itab, name)] = reader.read_int()
            elif rectype == RR_REN_SHEET:
                sheet_id = reader.read_int()
                old_name = reader.read_string()
                new_name = reader.read_string()
                revision = reader.read_int()
                self.renames.append(RenameRecord(
                    str(sheet_id), old_name, new_name, revision))

        if self.workbook_id is None:
            self.workbook_id = 'workbook-{:08x}'.format(
                zlib.crc32(data) & 0xFFFFFFFF)

        self.identity = WorkbookIdentity(self.workbook_id)
        self._sheet_by_id = {str(sheet.sheetId): sheet for sheet in self.sheets}

    def _read_relationships(self):
        rels = self.package.read('xl/_rels/workbook.bin.rels')
        if rels is None:
            rels = self.package.read('xl\\_rels\\workbook.bin.rels')
        if rels is None:
            return {}
        from xml.etree import ElementTree
        root = ElementTree.fromstring(rels)
        ns = {'r': 'http://schemas.openxmlformats.org/package/2006/relationships'}
        relationships = {}
        for rel in root.findall('.//r:Relationship', namespaces=ns):
            relationships[rel.attrib['Id']] = (
                rel.attrib['Type'], rel.attrib['Target'])
        return relationships

    @property
    def sheet_identities(self):
        return [
            SheetIdentity(str(sheet.sheetId), sheet.name)
            for sheet in self.sheets
        ]

    def get_sheet_identity(self, sheet_id):
        sheet = self._sheet_by_id[str(sheet_id)]
        return SheetIdentity(str(sheet.sheetId), sheet.name)

    def sheet_part_name(self, sheet):
        target = sheet.loc or 'worksheets/sheet{}.bin'.format(sheet.sheetId)
        target = target.replace('\\', '/').lstrip('/')
        if target.startswith('xl/'):
            return target
        return 'xl/' + target

    def read_sheet_by_id(self, sheet_id):
        sheet = self._sheet_by_id[str(sheet_id)]
        part_name = self.sheet_part_name(sheet)
        data = self.package.read(part_name)
        if data is None:
            alt = part_name.replace('/', '\\')
            part_name = alt
            data = self.package.read(part_name)

        observation = SheetObservation(part_name, sheet)
        self._read_revisions(data, observation)
        self._read_cells(data, observation)
        return observation

    def _read_revisions(self, data, observation):
        for rectype, payload in iter_raw_records(data):
            if rectype == RR_CHG_CELL:
                reader = DataReader(payload)
                row = reader.read_int()
                col = reader.read_int()
                revision = reader.read_int()
                observation.revisions[(row, col)] = revision

    def _read_cells(self, data, observation):
        current_row = 0
        for rectype, rec in RecordReader(BytesIO(data)):
            if rectype == rt.ROW_HDR:
                current_row = rec.r
            elif rt.CELL_BLANK <= rectype <= rt.CELL_ISST:
                origin_kind = (ORIGIN_NO_VALUE if rectype == rt.CELL_BLANK
                               else ORIGIN_CONSTANT)
                self._add_cell(observation, current_row, rec, rectype,
                               origin_kind)
            elif rectype in _FORMULA_TYPES:
                origin_kind = (ORIGIN_ERROR_CACHE if rectype == rt.FMLA_ERROR
                               else ORIGIN_FORMULA_CACHE)
                self._add_cell(observation, current_row, rec, rectype,
                               origin_kind)

    def _add_cell(self, observation, row, rec, rectype, origin_kind):
        col = rec.c
        if col is None:
            return
        if rectype != rt.CELL_BLANK and rec.v is None:
            origin_kind = ORIGIN_NO_VALUE
        origin_ref = '{}!{}'.format(
            observation.part_name,
            CellRevision(self.workbook_id, str(observation.sheet.sheetId),
                         row, col, 0).address,
        )
        observed = ObservedCell(
            row, col, rectype, origin_kind, rec.v, rec.f, rec.style, origin_ref)
        observation.cells[(row, col)] = observed

    def resolve_extern(self, extern_sheet_idx):
        """Resolve an XTI index to ``(workbook_id, sheet_id_or_None)``."""
        support_idx, first_sheet_idx, _last = self.extern_sheets[extern_sheet_idx]
        link = self.supporting_links[support_idx]
        if link.kind in ('self', 'same'):
            if 0 <= first_sheet_idx < len(self.sheets):
                return self.workbook_id, str(self.sheets[first_sheet_idx].sheetId)
            return self.workbook_id, None

        external = self.external_readers.get(link.workbook_id)
        if external is not None and 0 <= first_sheet_idx < len(external.sheets):
            return link.workbook_id, str(external.sheets[first_sheet_idx].sheetId)
        return link.workbook_id, first_sheet_idx

    def defined_name(self, itab, name):
        return self.defined_names.get((itab, name))

    def name_revision(self, itab, name):
        return self.name_revisions.get((itab, name), 0)

    def close(self):
        self.package.close()
