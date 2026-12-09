import hashlib
import json

from collections import namedtuple

class RegionReceipt(namedtuple('RegionReceiptBase', [
    'fingerprint', 'sheet', 'rect', 'layout_version', 'approved_version',
    'include_missing', 'confirmed', 'pending', 'rows', 'state'])):
  __slots__ = ()

  def to_dict(self):
    data = dict(self._asdict())
    data['sheet'] = self.sheet.to_dict() if self.sheet else None
    return data

  @classmethod
  def from_dict(cls, data):
    data = dict(data)
    sheet = data.get('sheet')
    if isinstance(sheet, dict):
      from .worksheet import SheetIdentity
      data['sheet'] = SheetIdentity(**sheet)
    return cls(**data)


class DataChangedError(Exception):
  pass


class CursorQueryMismatchError(Exception):
  pass


class LayoutVersionError(Exception):
  pass


def _fingerprint(obj):
  data = json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)
  return hashlib.sha256(data.encode('utf-8')).hexdigest()


class RegionPage(object):
  """A page of region rows with explicit confirmation boundaries.

  ``confirm`` accepts a contiguous prefix (a row, a row number, or a count).
  Rows after the confirmed prefix remain re-claimable and stay unconfirmed.
  """

  def __init__(self, query, rows, start_index, generation):
    self._query = query
    self.rows = rows
    self.start_index = start_index
    self.generation = generation
    self.confirmed = 0
    self.closed = False

  def __iter__(self):
    return iter(self.rows)

  def __len__(self):
    return len(self.rows)

  def __getitem__(self, item):
    return self.rows[item]

  def __bool__(self):
    return bool(self.rows)

  __nonzero__ = __bool__

  @property
  def extended_rows(self):
    return [(row[0].r, None, row) for row in self.rows if row]

  def confirm(self, value=None, count=None):
    if self.closed:
      return self.confirmed
    if count is None:
      if value is None:
        count = len(self.rows)
      elif isinstance(value, int) and not isinstance(value, bool):
        count = value
      else:
        count = 0
        for index, row in enumerate(self.rows):
          if row is value or row == value:
            count = index + 1
            break
    count = max(0, min(int(count), len(self.rows)))
    accepted = self._query._confirm(self, count)
    self.confirmed = max(self.confirmed, accepted)
    return self.confirmed

  def close(self):
    self.closed = True

  def __enter__(self):
    return self

  def __exit__(self, type, value, traceback):
    self.close()


class RegionQuery(object):
  """Sparse, resumable rectangle query over one worksheet.

  Only stored records are decoded.  Unstored positions stay absent (``None``)
  unless ``include_missing`` is requested; an explicitly stored blank is
  ``BLANK`` and is never conflated with absence or numeric zero.
  """

  def __init__(self, sheet, rect, layout_version=None, approved_version=None,
               include_missing=False, page_size=None, limit=None,
               layout=None, start=0):
    self.sheet = sheet
    self.rect = tuple(rect)
    self.layout_version = layout_version
    self.approved_version = approved_version
    self.include_missing = include_missing
    self.page_size = page_size
    self.limit = limit
    self._layout = layout
    self._report = sheet.region(*self.rect, layout=layout,
                                approved_version=approved_version,
                                include_missing=include_missing,
                                require_approved=approved_version is not None)
    self._rows = list(self._report.rows)
    self._confirmed = min(max(int(start or 0), 0), len(self._rows))
    self._pending = list(self._rows[self._confirmed:])
    self._cursor = len(self._rows)
    self._generation = 0
    self._stale = []
    self._closed = False

  @property
  def report(self):
    return self._report

  def sheet_identity(self):
    return self.sheet.sheet_identity()

  @property
  def receipt(self):
    return RegionReceipt(self.fingerprint(), self.sheet_identity(), self.rect,
                         self.layout_version, self.approved_version,
                         self.include_missing, self._confirmed,
                         len(self._pending), len(self._rows),
                         'closed' if self._closed else 'open')

  def fingerprint(self):
    return _fingerprint((self.sheet_identity().to_dict(), self.rect))

  @property
  def confirmed(self):
    return self._confirmed

  @property
  def pending(self):
    return list(self._pending)

  @property
  def stale_confirmations(self):
    return list(self._stale)

  def fetch(self, limit=None):
    return list(self.read_page(limit))

  def read_page(self, limit=None):
    if self._closed:
      return RegionPage(self, [], self._confirmed, self._generation)
    limit = limit or self.page_size or self.limit or len(self._pending)
    limit = max(0, int(limit))
    if len(self._pending) < limit and self._cursor < len(self._rows):
      stop = min(len(self._rows), self._cursor + (limit - len(self._pending)))
      self._pending.extend(self._rows[self._cursor:stop])
      self._cursor = stop
    rows = self._pending[:limit]
    return RegionPage(self, rows, self._confirmed, self._generation)

  def _confirm(self, page, count):
    if page.generation != self._generation:
      self._stale.append(page)
      return 0
    if page.start_index != self._confirmed:
      # Only a contiguous prefix from the current boundary can advance it.
      if page.start_index < self._confirmed:
        overlap = max(0, page.start_index + count - self._confirmed)
        count = overlap
      else:
        self._stale.append(page)
        return 0
    if count <= 0:
      return 0
    del self._pending[:count]
    self._confirmed += count
    return count

  def confirm(self, page=None):
    if page is None:
      peer = RegionPage(self, self._pending, self._confirmed, self._generation)
      return peer.confirm(count=len(self._pending))
    return page.confirm()

  def close(self):
    self._closed = True

  def __enter__(self):
    return self

  def __exit__(self, type, value, traceback):
    self.close()

  @classmethod
  def resume(cls, sheet, receipt, layout=None):
    if not isinstance(receipt, RegionReceipt):
      raise CursorQueryMismatchError('receipt is not a region receipt')
    current = _fingerprint((sheet.sheet_identity().to_dict(), receipt.rect))
    if receipt.fingerprint != current:
      raise DataChangedError('the sheet or region changed since the receipt')
    if receipt.layout_version is not None and layout is None:
      layout = sheet.layout
      if layout is not None and getattr(layout, 'version', None) != receipt.layout_version:
        raise CursorQueryMismatchError(
          'continuation uses a different header version')
    return cls(sheet, receipt.rect, layout_version=receipt.layout_version,
               approved_version=receipt.approved_version,
               include_missing=receipt.include_missing, layout=layout,
               start=receipt.confirmed)


def region_query(sheet, rect=None, layout_version=None, approved_version=None,
                 include_missing=False, page_size=None, layout=None,
                 r1=None, c1=None, r2=None, c2=None):
  if rect is None:
    rect = (r1, c1, r2, c2)
  if any(value is None for value in rect):
    raise ValueError('region requires r1, c1, r2 and c2')
  return RegionQuery(sheet, rect, layout_version=layout_version,
                     approved_version=approved_version,
                     include_missing=include_missing, page_size=page_size,
                     layout=layout)


def query_pages(sheet, rect, page_size=None, **options):
  query = region_query(sheet, rect, page_size=page_size, **options)
  while True:
    page = query.read_page()
    if not page:
      break
    yield page
