"""Build test_files/amounts.xlsb from record-level literals.

This keeps the fixture self-describing: each cell below is emitted as the XLSB
record an Excel writer would produce, including the RK flag bits and a
deliberately short RK payload.
"""

import os
import struct
import sys
import zipfile
from io import BytesIO

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, 'test.xlsb')
TARGET = os.path.join(HERE, 'amounts.xlsb')


def _record(rectype, payload=b''):
    def length(value):
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            if value:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                return bytes(out)
    return length(rectype) + length(len(payload)) + payload


def _string(value):
    encoded = value.encode('utf-16-le')
    return struct.pack('<I', len(value)) + encoded


def _rk_integer(value, divide_by_100=False):
    flags = 0x02 | (0x01 if divide_by_100 else 0)
    return struct.pack('<i', (value << 2) | flags)


def _rk_double(value, divide_by_100=False):
    high = struct.unpack('<I', struct.pack('<d', value)[4:])[0]
    packed = (high & 0xFFFFFFFC) | (0x01 if divide_by_100 else 0)
    return struct.pack('<I', packed)


def _double(value):
    return struct.pack('<d', value)


def _cell_rk(col, raw):
    return _record(2, struct.pack('<II', col, 0) + raw)


def _cell_double(col, raw):
    return _record(5, struct.pack('<II', col, 0) + raw)


def _row(row_num, cells):
    row = struct.pack('<I', row_num) + b'\x00' * 21
    return _record(0, row) + b''.join(cells)


def _read_record(stream):
    def read_varint():
        value = 0
        shift = 0
        while True:
            byte = stream.read(1)
            if not byte:
                return None
            number = ord(byte)
            value |= (number & 0x7F) << shift
            if not number & 0x80:
                return value
            shift += 7
    rectype = read_varint()
    if rectype is None:
        return None
    length = read_varint()
    return rectype, stream.read(length)


def build_workbook_part(source):
    stream = BytesIO(source)
    out = bytearray()
    while True:
        record = _read_record(stream)
        if record is None:
            break
        rectype, payload = record
        if rectype == 156:
            payload = (struct.pack('<II', 0, 1) + _string('rId1') +
                       _string('Amounts'))
        out.extend(_record(rectype, payload))
    return bytes(out)


def build_sheet_part(source):
    stream = BytesIO(source)
    prefix_types = {129, 147, 148, 133, 137, 152, 138, 134, 390, 391}
    prefix = []
    while True:
        record = _read_record(stream)
        if record is None:
            raise RuntimeError('sheet data marker not found')
        rectype, payload = record
        if rectype == 145:
            break
        if rectype in prefix_types:
            if rectype == 148:
                payload = struct.pack('<IIII', 0, 6, 0, 1)
            prefix.append(_record(rectype, payload))
        if rectype == 129:
            continue

    rows = [
        _row(0, [
            _cell_rk(0, _rk_integer(29, divide_by_100=True)),
            _cell_rk(1, _rk_integer(123)),
        ]),
        _row(1, [
            _cell_double(0, _double(0.29)),
            _cell_double(1, _double(1.23)),
        ]),
        _row(2, [
            _cell_rk(0, _rk_double(12.5, divide_by_100=True)),
            _cell_rk(1, _rk_double(42.5)),
        ]),
        _row(3, [
            _cell_double(0, _double(-0.125)),
            _cell_double(1, _double(-42.1337)),
        ]),
        _row(4, [
            _cell_rk(0, _rk_integer(-1135, divide_by_100=True)),
        ]),
        _row(5, [
            _cell_rk(0, _rk_integer(29, divide_by_100=True)[:2]),
            _cell_rk(1, _rk_integer(7)),
        ]),
    ]

    body = bytearray()
    body.extend(_record(145))
    for row in rows:
        body.extend(row)
    body.extend(_record(146))
    body.extend(_record(130))
    return b''.join(prefix) + bytes(body)


def main():
    with zipfile.ZipFile(SOURCE) as source:
        files = {name: source.read(name) for name in source.namelist()}

    files['xl/workbook.bin'] = build_workbook_part(files['xl/workbook.bin'])
    files['xl/worksheets/sheet1.bin'] = build_sheet_part(
        files['xl/worksheets/sheet1.bin'])

    with zipfile.ZipFile(TARGET, 'w', zipfile.ZIP_DEFLATED) as target:
        for name in files:
            target.writestr(name, files[name])
    print('wrote {}'.format(TARGET))


if __name__ == '__main__':
    sys.exit(main())
