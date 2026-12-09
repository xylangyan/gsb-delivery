import hashlib
import os
import sys
import xml.etree.ElementTree as ET
from tempfile import TemporaryFile

from . import biff12
from .reader import BIFF12Reader
from .stringtable import StringTable
from .worksheet import Worksheet, Layout, SheetIdentity

if sys.version_info > (3,):
  basestring = (str, bytes)


def _sha256(data):
  return hashlib.sha256(data).hexdigest()


class Workbook(object):
  def __init__(self, fp, debug=False, source=None, layouts=None,
               approved_versions=None, revision=None):
    super(Workbook, self).__init__()
    self._zf = fp
    self._debug = debug
    self._sheets = []
    self._workbook_digest = None
    self.source = source
    self.layouts = {key: (Layout.from_dict(value) if isinstance(value, dict)
                          else value)
                    for key, value in dict(layouts or {}).items()}
    self.approved_versions = dict(approved_versions or {})
    self.revision = revision
    self.stringtable = None
    self._parse()

  def __enter__(self):
    return self

  def __exit__(self, type, value, traceback):
    self.close()

  @property
  def sheets(self):
    return [v[0] for v in self._sheets]

  @property
  def identity(self):
    return self.workbook_identity()

  def workbook_identity(self):
    from .worksheet import SheetIdentity
    return SheetIdentity(self.source, None, None, 'xl/workbook.bin',
                         self._workbook_digest)

  def _parse(self):
    rels = {}
    with self._zf.open('xl/_rels/workbook.bin.rels', 'r') as zf:
      for el in ET.parse(zf).getroot():
        rels[el.attrib['Id']] = el.attrib['Target']

    raw = None
    with TemporaryFile() as temp:
      with self._zf.open('xl/workbook.bin', 'r') as zf:
        raw = zf.read()
        temp.write(raw)
        temp.seek(0, os.SEEK_SET)
      self._workbook_digest = _sha256(raw)
      reader = BIFF12Reader(fp=temp, debug=self._debug)
      for item in reader:
        if item[0] == biff12.SHEET:
          target = rels.get(item[1].rId)
          self._sheets.append((item[1].name, target, item[1].sheetId,
                               item[1].rId))
        elif item[0] == biff12.SHEETS_END:
          break

    temp = None
    try:
      temp = TemporaryFile()
      with self._zf.open('xl/sharedStrings.bin', 'r') as zf:
        temp.write(zf.read())
        temp.seek(0, os.SEEK_SET)
      self.stringtable = StringTable(fp=temp)
    except KeyError:
      temp.close()
    except Exception:
      temp.close()
      raise

  def _normalise_target(self, target):
    target = (target or '').lstrip('/')
    if target.startswith('xl/'):
      return target
    return 'xl/' + target

  def _layout_for(self, idx, name):
    for key in (idx, name, self._sheets[idx - 1][2], str(name)):
      if key in self.layouts:
        return self.layouts[key]
    return None

  def _approved_for(self, idx, name):
    for key in (idx, name, self._sheets[idx - 1][2]):
      if key in self.approved_versions:
        return self.approved_versions[key]
    return None

  def get_sheet(self, idx, rels=False, layout=None, approved_version=None):
    if isinstance(idx, basestring):
      idx = [s.lower() for s, _, _, _ in self._sheets].index(idx.lower()) + 1
    if idx < 1 or idx > len(self._sheets):
      raise IndexError('sheet index out of range')

    name, target, sheet_id, rel_id = self._sheets[idx - 1]
    part = self._normalise_target(target)

    temp = TemporaryFile()
    with self._zf.open(part, 'r') as zf:
      data = zf.read()
      temp.write(data)
      temp.seek(0, os.SEEK_SET)
    digest = _sha256(data)

    rels_temp = None
    if rels:
      base = part.rsplit('/', 1)
      rels_part = '{}/_rels/{}.rels'.format(base[0], base[1])
      rels_temp = TemporaryFile()
      with self._zf.open(rels_part, 'r') as zf:
        rels_temp.write(zf.read())
        rels_temp.seek(0, os.SEEK_SET)

    if layout is None:
      layout = self._layout_for(idx, name)
    if approved_version is None:
      approved_version = self._approved_for(idx, name)
    if layout is not None and not isinstance(layout, Layout) and isinstance(layout, dict):
      layout = Layout.from_dict(layout)

    return Worksheet(name=name, fp=temp, rels_fp=rels_temp,
                     stringtable=self.stringtable, debug=self._debug,
                     sheet_id=sheet_id, part=part, source=self.source,
                     revision=self.revision,
                     approved_version=approved_version,
                     layout=layout, digest=digest)

  def sheet_identity(self, idx):
    if isinstance(idx, basestring):
      idx = [s.lower() for s, _, _, _ in self._sheets].index(idx.lower()) + 1
    name, target, sheet_id, rel_id = self._sheets[idx - 1]
    part = self._normalise_target(target)
    with self._zf.open(part, 'r') as zf:
      digest = _sha256(zf.read())
    return SheetIdentity(self.source, sheet_id, name, part, digest)

  def close(self):
    self._zf.close()
    if self.stringtable is not None:
      self.stringtable.close()
