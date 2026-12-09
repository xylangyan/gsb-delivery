class _Blank(object):
  """Sentinel for a cell record that the workbook explicitly stores as blank."""

  __slots__ = ()

  def __bool__(self):
    return False

  __nonzero__ = __bool__

  def __repr__(self):
    return 'BLANK'

  def __str__(self):
    return ''

  def __reduce__(self):
    return (_blank, ())


def _blank():
  return BLANK


BLANK = _Blank()
