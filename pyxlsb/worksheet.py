import os
import sys
import xml.etree.ElementTree as ET
from . import biff12
from .reader import BIFF12Reader
from collections import namedtuple

if sys.version_info > (3,):
  xrange = range

Cell = namedtuple('Cell', ['r', 'c', 'v'])


class _Blank(object):
  """Falsy sentinel for a cell that is explicitly stored as blank.

  Distinct from ``None``, which marks a position that had no cell record at
  all (a gap in the sheet or a row synthesised by a non-sparse read). The
  sentinel is falsy so legacy scripts that filter on ``if cell.v:`` keep
  treating explicit blanks as empty.
  """

  _instance = None

  def __new__(cls):
    if cls._instance is None:
      cls._instance = super(_Blank, cls).__new__(cls)
    return cls._instance

  def __bool__(self):
    return False

  __nonzero__ = __bool__

  def __len__(self):
    return 0

  def __repr__(self):
    return 'BLANK'


BLANK = _Blank()


class Worksheet(object):
  def __init__(self, name, fp, rels_fp=None, stringtable=None, debug=False):
    super(Worksheet, self).__init__()
    self.name = name
    self._reader = BIFF12Reader(fp=fp, debug=debug)
    self._rels_fp = rels_fp
    self._rels = ET.parse(rels_fp).getroot() if rels_fp is not None else None
    self._stringtable = stringtable
    self._data_offset = 0
    self._cell_records = None
    self.dimension = None
    self.cols = []
    self.rels = {}
    self.hyperlinks = {}
    self._parse()

  def __enter__(self):
    return self

  def __exit__(self, type, value, traceback):
    self.close()

  def __iter__(self):
    return self.rows()

  def _parse(self):
    if self._rels is not None:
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
        for r in xrange(item[1].h):
          for c in xrange(item[1].w):
            self.hyperlinks[item[1].r + r, item[1].c + c] = item[1].rId

  def _lookup_shared_string(self, idx):
    try:
      return self._stringtable[idx]
    except (IndexError, TypeError):
      return None

  def _cell_value(self, recid, item):
    if recid == biff12.BLANK:
      return BLANK
    if recid == biff12.STRING and self._stringtable is not None:
      return self._lookup_shared_string(item.v)
    return item.v

  def _build_cell_index(self):
    if self._cell_records is not None:
      return
    self._reader.seek(self._data_offset, os.SEEK_SET)
    records = {}
    row_num = -1
    for recid, item in self._reader:
      if recid == biff12.ROW:
        row_num = item.r
      elif biff12.BLANK <= recid <= biff12.FORMULA_BOOLERR:
        records[(row_num, item.c)] = Cell(row_num, item.c, self._cell_value(recid, item))
      elif recid == biff12.SHEETDATA_END:
        break
    self._cell_records = records

  def rows(self, sparse=False):
    self._reader.seek(self._data_offset, os.SEEK_SET)
    row_num = -1
    row = None
    for item in self._reader:
      if item[0] == biff12.ROW and item[1].r != row_num:
        if row is not None:
          yield row
        if not sparse:
          while row_num < item[1].r - 1:
            row_num += 1
            yield [Cell(row_num, i, None) for i in xrange(self.dimension.c + self.dimension.w)]
        row_num = item[1].r
        row = [Cell(row_num, i, None) for i in xrange(self.dimension.c + self.dimension.w)]
      elif item[0] >= biff12.BLANK and item[0] <= biff12.FORMULA_BOOLERR:
        row[item[1].c] = Cell(row_num, item[1].c, self._cell_value(item[0], item[1]))
      elif item[0] == biff12.SHEETDATA_END:
        if row is not None:
          yield row
        break

  def cells(self):
    """Yield every cell that has an explicit worksheet record.

    Positions without a record (including synthesised empty rows and cells
    only reachable through a hyperlink range) are absent here.
    """
    self._build_cell_index()
    return iter(self._cell_records.values())

  def has_cell(self, r, c):
    """Return True when an explicit cell record exists at (r, c)."""
    self._build_cell_index()
    return (r, c) in self._cell_records

  def cell(self, r, c):
    """Return the explicit Cell at (r, c), or None when no record exists.

    An explicitly blank cell is returned with ``v == BLANK``; a formula
    error keeps its error code value, while a position with no record
    returns None.
    """
    self._build_cell_index()
    return self._cell_records.get((r, c))

  def has_hyperlink(self, r, c):
    """Return True when a hyperlink range covers (r, c).

    This is independent of whether the position has a cell record, so link
    evidence remains visible for addresses that never stored a cell.
    """
    return (r, c) in self.hyperlinks

  def hyperlink(self, r, c):
    """Return the hyperlink target covering (r, c), or None."""
    rId = self.hyperlinks.get((r, c))
    if rId is None:
      return None
    return self.rels.get(rId)

  def close(self):
    self._reader.close()
    if self._rels_fp is not None:
      self._rels_fp.close()
