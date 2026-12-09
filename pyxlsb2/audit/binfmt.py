"""Low level MS-XLSB record framing and payload encoders.

The audit fixtures are real, self contained XLSB packages. Only the small
subset of record types needed to express cells, formulas, cached values,
external links, defined names and the rename log is encoded here. Record type
identifiers are reused from :mod:`pyxlsb2.recordtypes` so the produced parts
parse through the stock :class:`~pyxlsb2.recordreader.RecordReader`.
"""

import struct

from .. import recordtypes as rt

_uint8 = struct.Struct('<B')
_uint16 = struct.Struct('<H')
_uint32 = struct.Struct('<I')
_int32 = struct.Struct('<i')
_double = struct.Struct('<d')


def encode_type(rectype):
    """Encode a record type id as a one or two byte variable integer."""
    if rectype < 0x80:
        return _uint8.pack(rectype)
    return bytes([(rectype & 0x7F) | 0x80, (rectype >> 7) & 0x7F])


def encode_len(length):
    """Encode a record length as a variable length 7 bit integer."""
    out = bytearray()
    while True:
        byte = length & 0x7F
        length >>= 7
        if length:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def record(rectype, payload=b''):
    """Frame a single record."""
    return encode_type(rectype) + encode_len(len(payload)) + payload


def u8(value):
    return _uint8.pack(value)


def u16(value):
    return _uint16.pack(value)


def u32(value):
    return _uint32.pack(value & 0xFFFFFFFF)


def i32(value):
    return _int32.pack(value)


def double(value):
    return _double.pack(value)


def xlsb_string(value):
    """Encode an XLSB string: uint32 character count followed by UTF-16LE."""
    if value is None:
        value = ''
    encoded = value.encode('utf-16-le')
    return u32(len(value)) + encoded


def rk_integer(value):
    """Encode an integer as a 4 byte RK value (integer branch, no scaling)."""
    return i32((int(value) << 2) | 0x02)


def wb_prop(date1904=False, theme_version=0, code_name=''):
    flags = 0x01 if date1904 else 0x00
    return record(rt.WB_PROP, u32(flags) + u32(theme_version) + xlsb_string(code_name))


def bundle_sheet(state, sheet_id, rid, name):
    payload = u32(int(state)) + u32(sheet_id) + xlsb_string(rid) + xlsb_string(name)
    return record(rt.BUNDLE_SH, payload)


def ws_dim(row_first, row_last, col_first, col_last):
    payload = u32(row_first) + u32(row_last) + u32(col_first) + u32(col_last)
    return record(rt.WS_DIM, payload)


def row_header(row):
    return record(rt.ROW_HDR, u32(row))


def cell_blank(col, style=0):
    return record(rt.CELL_BLANK, u32(col) + u32(style))


def cell_rk(col, value, style=0):
    return record(rt.CELL_RK, u32(col) + u32(style) + rk_integer(value))


def cell_real(col, value, style=0):
    return record(rt.CELL_REAL, u32(col) + u32(style) + double(value))


def cell_bool(col, value, style=0):
    return record(rt.CELL_BOOL, u32(col) + u32(style) + u8(1 if value else 0))


def cell_error(col, error_code, style=0):
    return record(rt.CELL_ERROR, u32(col) + u32(style) + u8(error_code))


def cell_string(col, value, style=0):
    return record(rt.CELL_ST, u32(col) + u32(style) + xlsb_string(value))


def cell_isst(col, sst_index, style=0):
    return record(rt.CELL_ISST, u32(col) + u32(style) + u32(sst_index))


def formula_cell(rectype, col, value_payload, formula_bytes, style=0, flags=0):
    payload = u32(col) + u32(style) + value_payload
    payload += u16(flags) + u32(len(formula_bytes)) + formula_bytes
    return record(rectype, payload)


def formula_num(col, value, formula_bytes, style=0):
    return formula_cell(rt.FMLA_NUM, col, double(value), formula_bytes, style)


def formula_bool(col, value, formula_bytes, style=0):
    return formula_cell(rt.FMLA_BOOL, col, u8(1 if value else 0), formula_bytes, style)


def formula_error(col, error_code, formula_bytes, style=0):
    return formula_cell(rt.FMLA_ERROR, col, u8(error_code), formula_bytes, style)


def formula_string(col, value, formula_bytes, style=0):
    return formula_cell(rt.FMLA_STRING, col, xlsb_string(value), formula_bytes, style)


def sst_item(value):
    return record(rt.SST_ITEM, u8(0) + xlsb_string(value))


def begin_sst(count, unique_count):
    return record(rt.BEGIN_SST, u32(count) + u32(unique_count))


def extern_sheet(triples):
    payload = u32(len(triples))
    for supporting_link_idx, first_sheet_idx, last_sheet_idx in triples:
        payload += i32(supporting_link_idx) + i32(first_sheet_idx) + i32(last_sheet_idx)
    return record(rt.EXTERN_SHEET, payload)


def sup_book_src(rid):
    # BrtSupBookSrc carries an XLSBRELID string; the stock reader skips the
    # payload, the audit reader (externals.py) decodes it explicitly.
    return record(rt.SUP_BOOK_SRC, xlsb_string(rid))


def defined_name(name, formula_bytes, itab=0xFFFFFFFF):
    payload = u32(0) + u8(0) + u32(itab)
    payload += xlsb_string(name) + u32(len(formula_bytes)) + formula_bytes
    return record(rt.NAME, payload)


def rename_record(stable_sheet_id, old_name, new_name, revision):
    payload = u32(stable_sheet_id) + xlsb_string(old_name) + xlsb_string(new_name) + u32(revision)
    return record(rt.RR_REN_SHEET, payload)
