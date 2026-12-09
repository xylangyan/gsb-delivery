import os
from collections import namedtuple

from . import biff12
from .blank import BLANK
from .cells import Cell
from .reader import BIFF12Reader, RecordReader

class SheetIdentity(namedtuple('SheetIdentityBase', ['source', 'sheet_id',
                                                    'name', 'part', 'digest'])):
  __slots__ = ()

  @property
  def key(self):
    return (self.source, self.sheet_id, self.part, self.digest)

  def to_dict(self):
    return {'source': self.source, 'sheet_id': self.sheet_id,
            'name': self.name, 'part': self.part, 'digest': self.digest}
class HeaderVersion(namedtuple('HeaderVersionBase', [
    'name', 'version', 'approved', 'actual', 'mapped', 'labels', 'reason'])):
  __slots__ = ()

  def to_dict(self):
    return dict(self._asdict())
class RegionReport(namedtuple('RegionReportBase', [
    'rows', 'cells', 'blanks', 'missing', 'evidence', 'sheet', 'rect',
    'header', 'row_index', 'state'])):
  __slots__ = ()

  def to_dict(self):
    return {'cells': self.cells, 'blanks': self.blanks, 'missing': self.missing,
            'rect': self.rect, 'row_index': self.row_index,
            'state': self.state, 'sheet': self.sheet.to_dict(),
            'header': dict(self.header._asdict()) if self.header else None,
            'evidence': self.evidence}

CELL_RECORDS = (biff12.BLANK, biff12.NUM, biff12.BOOLERR, biff12.BOOL,
                biff12.FLOAT, biff12.STRING, biff12.FORMULA_STRING,
                biff12.FORMULA_FLOAT, biff12.FORMULA_BOOL,
                biff12.FORMULA_BOOLERR)

CELL_KIND = {
  biff12.BLANK: 'blank',
  biff12.NUM: 'number',
  biff12.BOOLERR: 'error',
  biff12.BOOL: 'bool',
  biff12.FLOAT: 'number',
  biff12.STRING: 'string',
  biff12.FORMULA_STRING: 'formula_string',
  biff12.FORMULA_FLOAT: 'formula_number',
  biff12.FORMULA_BOOL: 'formula_bool',
  biff12.FORMULA_BOOLERR: 'formula_error',
}


def column_name(col):
  name = ''
  col += 1
  while col:
    col, rem = divmod(col - 1, 26)
    name = chr(65 + rem) + name
  return name


class Layout(object):
  """A declared physical-to-business column mapping and header version."""

  def __init__(self, name=None, version=None, labels=None, columns=None,
               approved_versions=None, header_version=None):
    self.name = name
    self.version = version if version is not None else header_version
    self.header_version = self.version
    self.labels = list(labels or [])
    self.columns = dict(columns or {})
    self.approved_versions = set(approved_versions or [])

  @classmethod
  def from_dict(cls, spec):
    return cls(name=spec.get('name'),
               version=spec.get('version', spec.get('header_version')),
               labels=spec.get('labels'),
               columns=spec.get('columns', spec.get('mapping')),
               approved_versions=spec.get('approved_versions'))

  def to_dict(self):
    return {'name': self.name, 'version': self.version,
            'header_version': self.version, 'labels': list(self.labels),
            'columns': dict(self.columns),
            'approved_versions': sorted(self.approved_versions)}

  def business_column(self, physical):
    return self.columns.get(physical, physical)

  def physical_column(self, business):
    for physical, mapped in self.columns.items():
      if mapped == business:
        return physical
    return business


class Worksheet(object):
  def __init__(self, name, fp, rels_fp=None, stringtable=None, debug=False,
               sheet_id=None, part=None, source=None, revision=None,
               approved_version=None, layout=None, digest=None):
    super(Worksheet, self).__init__()
    self.name = name
    self.sheet_id = sheet_id
    self.part = part
    self.source = source
    self.revision = revision
    self.approved_version = approved_version
    self.layout = layout
    self.digest = digest
    self.state = 'open'
    self.dimension = None
    self.cols = []
    self.rels = {}
    self.hyperlinks = {}
    self._reader = BIFF12Reader(fp=fp, debug=debug)
    self._rels_fp = rels_fp
    self._rels = None
    self._stringtable = stringtable
    self._data_offset = 0
    self._data_end = None
    self._row_offsets = None
    self._row_numbers = None
    self._parse()

  def __enter__(self):
    return self

  def __exit__(self, type, value, traceback):
    self.close()

  def __iter__(self):
    return self.rows()

  @property
  def identity(self):
    return self.sheet_identity()

  def sheet_identity(self):
    return SheetIdentity(self.source, self.sheet_id, self.name, self.part,
                         self.digest)

  def position_of(self, physical):
    return self.layout.business_column(physical) if self.layout else physical

  def _parse(self):
    if self._rels_fp is not None:
      import xml.etree.ElementTree as ET
      self._rels = ET.parse(self._rels_fp).getroot()
      for el in self._rels:
        self.rels[el.attrib['Id']] = el.attrib['Target']
    for item in self._reader:
      if item[0] == biff12.DIMENSION:
        self.dimension = item[1]
      elif item[0] == biff12.COL:
        self.cols.append(item[1])
      elif item[0] == biff12.SHEETDATA:
        self._data_offset = self._reader.tell()
        if self._rels is None:
          break
      elif item[0] == biff12.HYPERLINK and self._rels is not None:
        for r in range(item[1].h):
          for c in range(item[1].w):
            self.hyperlinks[item[1].r + r, item[1].c + c] = item[1].rId

  def _scan_index(self):
    if self._row_offsets is not None:
      return
    offsets = {}
    numbers = []
    data_end = None
    self._reader.seek(self._data_offset)
    for recid, reclen, start, data_start, payload in self._reader.scan(self._data_offset):
      if recid == biff12.ROW:
        number = self._reader.read_row_number(payload)
        if number is not None:
          offsets[number] = start
          numbers.append(number)
      elif recid == biff12.SHEETDATA_END:
        data_end = start
        break
    self._row_offsets = offsets
    self._row_numbers = numbers
    self._data_end = data_end

  def row_index(self):
    self._scan_index()
    return list(self._row_numbers)

  def row_offsets(self):
    self._scan_index()
    return dict(self._row_offsets)

  def _decode(self, recid, payload):
    kind = CELL_KIND.get(recid)
    formula = recid in (biff12.FORMULA_STRING, biff12.FORMULA_FLOAT,
                        biff12.FORMULA_BOOL, biff12.FORMULA_BOOLERR)
    value = None
    style = None
    raw = None
    stored_form = None
    exact = None
    formula_bytes = None
    unresolved = False
    try:
      with RecordReader(payload) as reader:
        col = reader.read_int()
        style = reader.read_int()
        if recid == biff12.BLANK:
          value = BLANK
        elif recid == biff12.NUM:
          value, raw, evidence = reader.read_rk()
          if evidence is None:
            unresolved = True
          else:
            stored_form = evidence['form']
            exact = evidence['exact']
        elif recid == biff12.BOOLERR:
          code = reader.read_byte()
          flag = reader.read_byte()
          if flag is None:
            unresolved = True
            value = hex(code) if code is not None else None
            kind = 'error'
          elif flag:
            value = hex(code) if code is not None else None
            kind = 'error'
          else:
            value = (code != 0) if code is not None else None
            kind = 'bool'
        elif recid == biff12.BOOL:
          byte = reader.read_byte()
          value = byte != 0 if byte is not None else None
        elif recid == biff12.FLOAT:
          value = reader.read_double()
          stored_form = 'float64'
          exact = value
        elif recid == biff12.STRING:
          reader.skip(1)
          value = reader.read_int()
        elif recid == biff12.FORMULA_STRING:
          value = reader.read_string()
          formula_bytes = reader.read_remaining(len(payload))
        elif recid == biff12.FORMULA_FLOAT:
          value = reader.read_double()
          stored_form = 'float64'
          exact = value
          formula_bytes = reader.read_remaining(len(payload))
        elif recid == biff12.FORMULA_BOOL:
          byte = reader.read_byte()
          value = byte != 0 if byte is not None else None
          formula_bytes = reader.read_remaining(len(payload))
        elif recid == biff12.FORMULA_BOOLERR:
          code = reader.read_byte()
          flag = reader.read_byte()
          if flag is None:
            unresolved = True
            value = hex(code) if code is not None else None
            kind = 'formula_error'
          elif flag:
            value = hex(code) if code is not None else None
            kind = 'formula_error'
          else:
            value = (code != 0) if code is not None else None
            kind = 'formula_bool'
          formula_bytes = reader.read_remaining(len(payload))
    except (ValueError, IndexError):
      col = None
      unresolved = True
    if col is None:
      return None
    if recid == biff12.STRING and self._stringtable is not None:
      try:
        value = self._stringtable[value]
      except (IndexError, KeyError, TypeError):
        value = None
        unresolved = True
    return {
      'c': col, 'v': value, 'kind': kind, 'style': style, 'formula': formula,
      'raw': raw, 'stored_form': stored_form, 'exact': exact,
      'formula_bytes': formula_bytes, 'unresolved': unresolved,
    }

  def _make_cell(self, row, data, physical=None, business=None, label=None):
    col = data['c']
    address_col = physical if physical is not None else col
    return Cell(row, col, data['v'], kind=data['kind'], style=data['style'],
                raw=data['raw'], formula=data['formula'],
                unresolved=data['unresolved'], synthetic=False,
                source=self.part, revision=self.revision,
                approved_version=self.approved_version,
                sheet_identity=self.sheet_identity(),
                formula_bytes=data['formula_bytes'],
                stored_form=data['stored_form'], exact_value=data['exact'],
                address='{}{}'.format(column_name(address_col), row + 1),
                column_label=self.column_label(col) if label is None else label)

  def column_label(self, physical):
    if self.layout is not None:
      business = self.layout.business_column(physical)
      if 0 <= business < len(self.layout.labels):
        return self.layout.labels[business]
    return None

  def _row_items(self, row):
    self._scan_index()
    start = self._row_offsets.get(row)
    if start is None:
      return None, []
    items = []
    self._reader.seek(start)
    stop = self._data_end
    for candidate in self._row_numbers:
      if candidate > row and self._row_offsets[candidate] < (stop or 1 << 62):
        stop = self._row_offsets[candidate]
        break
    for recid, reclen, pos, data_start, payload in self._reader.scan(start, stop):
      if recid == biff12.ROW:
        number = self._reader.read_row_number(payload)
        if number != row:
          break
        continue
      if recid == biff12.SHEETDATA_END:
        break
      if recid in CELL_RECORDS:
        data = self._decode(recid, payload)
        if data is not None:
          items.append((recid, data))
    return row, items

  def rows(self, sparse=False):
    self._scan_index()
    self._reader.seek(self._data_offset, os.SEEK_SET)
    row_num = -1
    row = None
    width = self.dimension.c + self.dimension.w if self.dimension else 0
    for item in self._reader:
      if item[0] == biff12.ROW and item[1].r != row_num:
        if row is not None:
          yield row
        if not sparse:
          while row_num < item[1].r - 1:
            row_num += 1
            yield [Cell(row_num, i, None, synthetic=True) for i in range(width)]
        row_num = item[1].r
        row = [Cell(row_num, i, None, synthetic=True) for i in range(width)]
      elif item[0] in CELL_RECORDS:
        record = item[1]
        col = record.c
        if col is None:
          continue
        if item[0] == biff12.STRING and self._stringtable is not None:
          try:
            value = self._stringtable[record.v]
            unresolved = False
          except (IndexError, KeyError, TypeError):
            value = None
            unresolved = True
        elif item[0] == biff12.BLANK:
          value = BLANK
          unresolved = False
        else:
          value = record.v
          unresolved = record.unresolved
        if len(row) <= col:
          row.extend(Cell(row_num, i, None, synthetic=True)
                     for i in range(len(row), col + 1))
        cell = Cell(row_num, col, value, kind=CELL_KIND[item[0]],
                    style=record.style, raw=record.raw, formula=record.formula,
                    unresolved=unresolved, source=self.part,
                    revision=self.revision,
                    approved_version=self.approved_version,
                    sheet_identity=self.sheet_identity(),
                    formula_bytes=record.formula_bytes,
                    stored_form=record.stored_form,
                    exact_value=record.exact_value,
                    address='{}{}'.format(column_name(col), row_num + 1),
                    column_label=self.column_label(col))
        row[col] = cell
      elif item[0] == biff12.SHEETDATA_END:
        if row is not None:
          yield row
        break

  def cell(self, r, c):
    """Return the stored cell at ``(r, c)``, or ``None`` when no record exists."""
    _, items = self._row_items(r)
    for recid, data in items:
      if data['c'] == c:
        return self._make_cell(r, data)
    return None

  def has_cell(self, r, c):
    return self.cell(r, c) is not None

  def has_hyperlink(self, r, c):
    return (r, c) in self.hyperlinks

  def hyperlink(self, r, c):
    rel_id = self.hyperlinks.get((r, c))
    if rel_id is None:
      return None
    return self.rels.get(rel_id)

  def hyperlink_ranges(self):
    return sorted(self.hyperlinks.items())

  def cells(self, r1=0, c1=0, r2=None, c2=None):
    """Iterate only stored cells in a rectangle; absent positions are skipped."""
    self._scan_index()
    if r2 is None:
      r2 = max(self._row_numbers) if self._row_numbers else -1
    if c2 is None:
      c2 = (self.dimension.c + self.dimension.w - 1) if self.dimension else -1
    for row in self._row_numbers:
      if row < r1 or row > r2:
        continue
      _, items = self._row_items(row)
      for recid, data in items:
        col = data['c']
        if c1 <= col <= c2:
          yield self._make_cell(row, data)

  def iter_region(self, r1, c1, r2, c2, layout=None,
                  include_missing=False):
    """Stream rows in a rectangle, decoding only cells that fall inside it.

    The worksheet is read once sequentially; no whole-sheet cell table and no
    whole-sheet row index is built.  Rows outside the requested row span are
    skipped before any cell payload is decoded.
    """
    layout = layout if layout is not None else self.layout
    self._reader.seek(self._data_offset)
    current = None
    cells = []
    present = set()
    for recid, reclen, start, data_start, payload in self._reader.scan(
        self._data_offset, self._data_end):
      if recid == biff12.ROW:
        number = self._reader.read_row_number(payload)
        if current is not None and r1 <= current <= r2:
          if cells or include_missing:
            yield self._finish_row(current, cells, present, c1, c2,
                                   include_missing, layout)
        current = number
        cells = []
        present = set()
        continue
      if recid == biff12.SHEETDATA_END:
        if current is not None and r1 <= current <= r2 and (cells or include_missing):
          yield self._finish_row(current, cells, present, c1, c2,
                                 include_missing, layout)
        return
      if recid not in CELL_RECORDS or current is None:
        continue
      if current < r1 or current > r2 or len(payload) < 8:
        continue
      physical = int.from_bytes(payload[:4], 'little')
      business = layout.business_column(physical) if layout else physical
      if business < c1 or business > c2:
        continue
      data = self._decode(recid, payload)
      if data is None:
        continue
      data['c'] = business
      label = (layout.labels[business]
               if layout and 0 <= business < len(layout.labels) else None)
      cell = self._make_cell(current, data, physical=physical, label=label)
      cells.append(cell)
      present.add(business)

  def _finish_row(self, row, cells, present, c1, c2, include_missing, layout):
    cells.sort(key=lambda value: value.c)
    if include_missing:
      for business in range(c1, c2 + 1):
        if business not in present:
          label = (layout.labels[business]
                   if layout and 0 <= business < len(layout.labels) else None)
          cells.append(Cell(row, business, None, synthetic=True,
                            source=self.part, revision=self.revision,
                            approved_version=self.approved_version,
                            sheet_identity=self.sheet_identity(),
                            address='{}{}'.format(column_name(business),
                                                  row + 1),
                            column_label=label))
      cells.sort(key=lambda value: value.c)
    return cells

  def region(self, r1, c1, r2, c2, layout=None, approved_version=None,
             include_missing=False, require_approved=False):
    layout = layout if layout is not None else self.layout
    header = self.header_version(layout, approved_version) if layout is not None else None
    if header is not None and require_approved and not header.approved:
      raise ValueError(header.reason)
    rows = []
    total = 0
    blanks = 0
    evidence = {}
    for cells in self.iter_region(r1, c1, r2, c2, layout=layout,
                                  include_missing=include_missing):
      for cell in cells:
        if not cell.synthetic:
          total += 1
          if cell.v is BLANK:
            blanks += 1
          evidence[cell.address] = cell.to_dict()
      rows.append(cells)
    missing = sum(1 for row in rows for cell in row if cell.synthetic)
    return RegionReport(rows, total, blanks, missing, evidence,
                        self.sheet_identity(), (r1, c1, r2, c2), header,
                        self._row_numbers, self.state)

  def header_version(self, layout, approved_version=None):
    if layout is None:
      return None
    if isinstance(layout, dict):
      layout = Layout.from_dict(layout)
    version = getattr(layout, 'version', None)
    approved = True
    reason = 'ok'
    if approved_version is not None and version != approved_version:
      approved = False
      reason = 'header version {} is not approved version {}'.format(
        version, approved_version)
    labels = list(getattr(layout, 'labels', []) or [])
    declared = set(getattr(layout, 'approved_versions', set()) or [])
    if declared and version not in declared:
      approved = False
      reason = 'header version {} is not one of the approved versions'.format(
        version)
    columns = dict(getattr(layout, 'columns', {}) or {})
    business = sorted(columns.values())
    if business and business != list(range(len(business))):
      approved = False
      reason = 'physical-to-business mapping is not a complete rectangle'
    actual = list(columns.keys()) if columns else list(range(len(labels)))
    mapped = business if columns else list(range(len(labels)))
    physical_labels = [self.physical_label(physical) for physical in actual]
    for physical, label in zip(actual, physical_labels):
      if label is None:
        continue
    if len(set(labels)) != len(labels):
      approved = False
      reason = 'declared header labels are duplicated'
    for physical, mapped_col in columns.items():
      if mapped_col >= len(labels):
        approved = False
        reason = 'mapped business column is outside the declared header'
    return HeaderVersion(getattr(layout, 'name', self.name), version, approved,
                         actual, mapped, labels, reason)

  def physical_label(self, physical):
    for col in self.cols:
      if isinstance(col, tuple) and getattr(col, 'c1', None) is not None:
        if col.c1 <= physical <= col.c2:
          return physical
    return physical

  def query_region(self, r1, c1, r2, c2, **options):
    from .query import RegionQuery
    return RegionQuery(self, (r1, c1, r2, c2), **options)

  def close(self):
    self.state = 'closed'
    self._reader.close()
    if self._rels_fp is not None:
      self._rels_fp.close()


Worksheet.read_region = Worksheet.region
Worksheet.extract_region = Worksheet.region
