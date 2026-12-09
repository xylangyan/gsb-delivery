from collections import namedtuple

from .blank import BLANK

_CellBase = namedtuple('Cell', ['r', 'c', 'v'])
_CellRecordBase = namedtuple('CellRecord', [
  'c', 'v', 'f', 'style', 'kind', 'formula', 'raw', 'unresolved',
  'formula_bytes', 'stored_form', 'exact_value'])


class Cell(_CellBase):
  """A stored cell with its historical tuple payload and full provenance.

  ``Cell`` still unpacks as the historical ``(r, c, v)`` triple.  The
  ``record`` attribute preserves what the raw record actually stored, so a
  boolean, a number and text that display as the same value never lose their
  type.
  """

  def __new__(cls, r, c, v, kind=None, style=None, raw=None, formula=False,
              unresolved=False, synthetic=False, source=None,
              revision=None, approved_version=None, sheet_identity=None,
              formula_bytes=None, stored_form=None, exact_value=None,
              address=None, column_label=None):
    self = super(Cell, cls).__new__(cls, r, c, v)
    self._kind = kind
    self._style = style
    self._raw = raw
    self._formula = bool(formula)
    self._unresolved = bool(unresolved)
    self._synthetic = bool(synthetic)
    self._source = source
    self._revision = revision
    self._approved_version = approved_version
    self._sheet_identity = sheet_identity
    self._formula_bytes = formula_bytes
    self._stored_form = stored_form
    self._exact_value = exact_value
    self._address = address
    self._column_label = column_label
    return self

  record = property(lambda self: self._record())

  def _record(self):
    return CellRecord(self.c, self.v, None, self._style, self._kind,
                      self._formula, self._raw, self._unresolved,
                      self._formula_bytes, self._stored_form,
                      self._exact_value)

  kind = property(lambda self: self._kind)
  type = property(lambda self: self._kind)
  cell_type = property(lambda self: self._kind)
  value_type = property(lambda self: self._kind)
  style = property(lambda self: self._style)
  raw = property(lambda self: self._raw)
  formula = property(lambda self: self._formula)
  unresolved = property(lambda self: self._unresolved)
  synthetic = property(lambda self: self._synthetic)
  source = property(lambda self: self._source)
  revision = property(lambda self: self._revision)
  approved_version = property(lambda self: self._approved_version)
  sheet_identity = property(lambda self: self._sheet_identity)
  formula_bytes = property(lambda self: self._formula_bytes)
  stored_form = property(lambda self: self._stored_form)
  exact_value = property(lambda self: self._exact_value)
  address = property(lambda self: self._address)
  column_label = property(lambda self: self._column_label)
  row = property(lambda self: self.r)
  col = property(lambda self: self.c)
  column = property(lambda self: self.c)
  is_blank = property(lambda self: self.v is BLANK)
  blank = property(lambda self: self.v is BLANK)
  missing = property(lambda self: self._synthetic)
  stored_type = property(lambda self: self._kind)
  value_kind = property(lambda self: self._kind)
  physical_column = property(lambda self: self.c)
  business_column = property(lambda self: self.c)
  is_formula = property(lambda self: self._formula)
  is_missing = property(lambda self: self._synthetic)
  exists = property(lambda self: not self._synthetic)
  is_bool = property(lambda self: self._kind in ('bool', 'formula_bool'))
  is_number = property(lambda self: self._kind in ('number', 'formula_number'))
  is_text = property(lambda self: self._kind in ('string', 'formula_string'))
  is_error = property(lambda self: self._kind in ('error', 'formula_error'))

  def to_dict(self):
    return {
      'r': self.r,
      'c': self.c,
      'row': self.r,
      'column': self.c,
      'address': self._address,
      'kind': self._kind,
      'type': self._kind,
      'value': None if self.v is BLANK else self.v,
      'blank': self.v is BLANK,
      'missing': self._synthetic,
      'formula': self._formula,
      'unresolved': self._unresolved,
      'source': self._source,
      'sheet_identity': self._sheet_identity,
      'revision': self._revision,
      'approved_version': self._approved_version,
      'column_label': self._column_label,
      'stored_form': self._stored_form,
    }

  def __repr__(self):
    extra = '' if self._kind is None else ', kind={!r}'.format(self._kind)
    return 'Cell(r={}, c={}, v={!r}{})'.format(self.r, self.c, self.v, extra)


class CellRecord(_CellRecordBase):
  """Handler-level view of one stored cell record."""

  __slots__ = ()
