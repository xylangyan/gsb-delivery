"""Minimal BIFF12/XLSB writer used to build deterministic test fixtures.

The real library only reads files, so the test suite synthesises a small
binary workbook by hand. The encoding mirrors what ``pyxlsb.reader`` expects:

* a record id is little-endian; every byte except the last has the high bit
  set (all ids used here naturally satisfy that in their plain LE form),
* a record length is a 7-bit LEB128 little-endian integer,
* strings are a 32-bit UTF-16 code-unit count followed by UTF-16-LE bytes.
"""

import struct
import zipfile

from pyxlsb import biff12

uint32 = struct.Struct('<I')
double = struct.Struct('<d')


def _encode_id(recid):
  out = bytearray()
  value = recid
  while value > 0 or not out:
    out.append(value & 0xFF)
    value >>= 8
  return bytes(out)


def _encode_len(length):
  out = bytearray()
  while True:
    byte = length & 0x7F
    length >>= 7
    if length:
      out.append(byte | 0x80)
    else:
      out.append(byte)
      break
  return bytes(out)


def record(recid, payload=b''):
  return _encode_id(recid) + _encode_len(len(payload)) + payload


def enc_string(value):
  data = value.encode('utf-16-le')
  return uint32.pack(len(value)) + data


def enc_int(value):
  return uint32.pack(value)


def enc_double(value):
  return double.pack(value)


def sheet_record(sheet_id, rid, name):
  payload = b'\x00' * 4 + enc_int(sheet_id) + enc_string(rid) + enc_string(name)
  return record(biff12.SHEET, payload)


def dimension(r1, r2, c1, c2):
  return record(biff12.DIMENSION,
                enc_int(r1) + enc_int(r2) + enc_int(c1) + enc_int(c2))


def row(r):
  return record(biff12.ROW, enc_int(r))


def cell_blank(c, style=0):
  return record(biff12.BLANK, enc_int(c) + enc_int(style))


def cell_float(c, value, style=0):
  return record(biff12.FLOAT, enc_int(c) + enc_int(style) + enc_double(value))


def cell_string(c, sst_index, style=0):
  return record(biff12.STRING, enc_int(c) + enc_int(style) + enc_int(sst_index))


def cell_formula_error(c, error_byte=0x07, style=0):
  return record(biff12.FORMULA_BOOLERR,
                enc_int(c) + enc_int(style) + bytes(bytearray([error_byte])))


def hyperlink(r1, r2, c1, c2, rid):
  payload = enc_int(r1) + enc_int(r2) + enc_int(c1) + enc_int(c2) + enc_string(rid)
  return record(biff12.HYPERLINK, payload)


def shared_strings(strings):
  parts = [record(biff12.SST, enc_int(len(strings)) + enc_int(len(strings)))]
  for value in strings:
    parts.append(record(biff12.SI, b'\x00' + enc_string(value)))
  parts.append(record(biff12.SST_END))
  return b''.join(parts)


def workbook_bin():
  return b''.join([
    record(biff12.WORKBOOK),
    record(biff12.SHEETS),
    sheet_record(1, 'rId1', 'Sheet1'),
    record(biff12.SHEETS_END),
    record(biff12.WORKBOOK_END),
  ])


def worksheet_bin():
  # Stored rows are 0, 2, 3, 4. Row 1 has no ROW record at all, so a
  # non-sparse read synthesises it while a sparse read skips it.
  parts = [
    record(biff12.WORKSHEET),
    dimension(0, 4, 0, 1),
    record(biff12.SHEETDATA),

    # Row 0: two ordinary values.
    row(0),
    cell_string(0, 0),          # 'alpha'
    cell_float(1, 1.5),

    # Row 2: an explicit blank next to a formula error.
    row(2),
    cell_blank(0),
    cell_formula_error(1, 0x07),

    # Row 3: a broken shared-string reference in column 0, and no cell
    # record at all in column 1 (only the hyperlink range below).
    row(3),
    cell_string(0, 99),         # index 99 is out of range

    # Row 4: valid records proving parsing continues after the bad ref.
    row(4),
    cell_string(0, 1),          # 'beta'
    cell_float(1, 2.5),

    record(biff12.SHEETDATA_END),

    # One range link covering column 1 of rows 2 and 3 (the 3rd/4th rows).
    hyperlink(2, 3, 1, 1, 'rId10'),
    record(biff12.WORKSHEET_END),
  ]
  return b''.join(parts)


WORKBOOK_RELS = (
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
  '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
  '<Relationship Id="rId1" '
  'Type="http://schemas.microsoft.com/office/2006/relationships/worksheet" '
  'Target="worksheets/sheet1.bin"/>'
  '</Relationships>'
)

SHEET_RELS = (
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
  '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
  '<Relationship Id="rId10" '
  'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
  'Target="http://example.com/responsible-area" TargetMode="External"/>'
  '</Relationships>'
)

CONTENT_TYPES = (
  '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
  '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
  '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
  '<Default Extension="bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/>'
  '</Types>'
)


def build_workbook(path):
  """Write the inspection-sheet fixture described in the task to ``path``."""
  with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
    zf.writestr('[Content_Types].xml', CONTENT_TYPES)
    zf.writestr('xl/_rels/workbook.bin.rels', WORKBOOK_RELS)
    zf.writestr('xl/workbook.bin', workbook_bin())
    zf.writestr('xl/sharedStrings.bin', shared_strings(['alpha', 'beta']))
    zf.writestr('xl/worksheets/sheet1.bin', worksheet_bin())
    zf.writestr('xl/worksheets/_rels/sheet1.bin.rels', SHEET_RELS)
  return path
