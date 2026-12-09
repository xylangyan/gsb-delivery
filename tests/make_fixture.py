import os
import struct
import zipfile


def rid(value):
  out = []
  while True:
    byte = value & 0xFF
    value >>= 8
    if value:
      out.append(byte | 0x80)
    else:
      out.append(byte)
      return bytes(out)


def rlen(value):
  out = []
  while True:
    byte = value & 0x7F
    value >>= 7
    if value:
      out.append(byte | 0x80)
    else:
      out.append(byte)
      return bytes(out)


def rec(recid, payload=b''):
  return rid(recid) + rlen(len(payload)) + payload


def s(value):
  return struct.pack('<I', len(value)) + value.encode('utf-16le')


def rk_int(value, div100=False):
  return struct.pack('<i', (value << 2) | 2 | (1 if div100 else 0))


def cell(recid, col, payload, style=0):
  return rec(recid, struct.pack('<II', col, style) + payload)


def row(number, cells):
  return rec(0x0000, struct.pack('<I', number)) + b''.join(cells)


def sheet(rows, r1=0, c1=0, r2=4, c2=5):
  out = rec(0x0181)
  out += rec(0x0194, struct.pack('<IIII', r1, r2, c1, c2))
  out += rec(0x0191)
  for number, cells in rows:
    out += row(number, cells)
  out += rec(0x0192) + rec(0x0182)
  return out


def write(path):
  workbook = rec(0x0183) + rec(0x018F)
  workbook += rec(0x019C, struct.pack('<I', 0) + struct.pack('<I', 1) + s('rId1') + s('Old'))
  workbook += rec(0x019C, struct.pack('<I', 0) + struct.pack('<I', 2) + s('rId2') + s('New'))
  workbook += rec(0x0190) + rec(0x0184)
  rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
          '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.bin"/>'
          '<Relationship Id="rId2" Type="worksheet" Target="worksheets/sheet2.bin"/>'
          '</Relationships>').encode('utf-8')
  strings = (rec(0x019F, struct.pack('<II', 6, 3)) +
             rec(0x0013, b'\x00' + s('Old header')) +
             rec(0x0013, b'\x00' + s('New header')) +
             rec(0x0013, b'\x00' + s('Text 1')) + rec(0x01A0))
  old_rows = [
    (0, [cell(0x0007, 0, b'\x00' + struct.pack('<I', 0)),
         cell(0x0007, 1, b'\x00' + struct.pack('<I', 1)),
         cell(0x0001, 2, b''), cell(0x0001, 3, b''), cell(0x0001, 4, b'')]),
    (1, [cell(0x0004, 0, struct.pack('<B', 1)),
         cell(0x0002, 1, rk_int(1)),
         cell(0x0007, 2, b'\x00' + struct.pack('<I', 2)),
         cell(0x000B, 3, struct.pack('<BB', 7, 1)),
         cell(0x0005, 4, struct.pack('<d', 0.1))]),
    (2, [cell(0x0001, 0, b''), cell(0x0002, 2, rk_int(0))]),
    (4, [cell(0x0002, 0, rk_int(7)), cell(0x0003, 1, struct.pack('<BB', 0, 0))]),
  ]
  new_rows = [
    (0, [cell(0x0001, 0, b''), cell(0x0007, 1, b'\x00' + struct.pack('<I', 2)),
         cell(0x0007, 2, b'\x00' + struct.pack('<I', 0), style=1)]),
    (1, [cell(0x0002, 0, rk_int(1)), cell(0x0002, 1, rk_int(2)),
         cell(0x0002, 2, rk_int(3), style=2)])]
  # Shared strings intentionally carry one corrupt reference (index 99).
  old_rows = list(old_rows)
  old_rows[1] = (1, old_rows[1][1] + [cell(0x0007, 5, b'\x00' + struct.pack('<I', 99))])
  with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
    zf.writestr('xl/workbook.bin', workbook)
    zf.writestr('xl/_rels/workbook.bin.rels', rels)
    zf.writestr('xl/sharedStrings.bin', strings)
    zf.writestr('xl/worksheets/sheet1.bin', sheet(old_rows, c2=6))
    zf.writestr('xl/worksheets/sheet2.bin', sheet(new_rows))


if __name__ == '__main__':
  target = os.path.join(os.path.dirname(__file__), 'fixture.xlsb')
  write(target)
  print(target)
