"""Minimal formula PTG byte builders used by the audit fixtures.

The produced bytes use the same grammar consumed by
:class:`pyxlsb2.tokenreader.TokenReader`, so fixture formulas are real
formulas rather than invented placeholders.
"""

from . import binfmt

PTG_EXP = 0x01
PTG_ADD = 0x03
PTG_INTEGER = 0x1E
PTG_NUMBER = 0x1F
PTG_NAME = 0x23
PTG_REF = 0x24
PTG_AREA = 0x25
PTG_REF3D = 0x3A
PTG_AREA3D = 0x3B


def integer(value):
    return binfmt.u8(PTG_INTEGER) + binfmt.u16(int(value))


def number(value):
    return binfmt.u8(PTG_NUMBER) + binfmt.double(float(value))


def add():
    return binfmt.u8(PTG_ADD)


def ref(row, col, row_absolute=False, col_absolute=False):
    flags = (0x8000 if row_absolute else 0) | (0x4000 if col_absolute else 0)
    return (binfmt.u8(PTG_REF) + binfmt.u32(row)
            + binfmt.u16(flags | (col & 0x3FFF)))


def area(first_row, last_row, first_col, last_col):
    c1 = first_col & 0x3FFF
    c2 = last_col & 0x3FFF
    return (binfmt.u8(PTG_AREA) + binfmt.u32(first_row) + binfmt.u32(last_row)
            + binfmt.u16(c1) + binfmt.u16(c2))


def ref3d(extern_sheet_idx, row, col, row_absolute=True, col_absolute=True):
    flags = (0x8000 if row_absolute else 0) | (0x4000 if col_absolute else 0)
    return (binfmt.u8(PTG_REF3D) + binfmt.u16(extern_sheet_idx)
            + binfmt.u32(row) + binfmt.u16(flags | (col & 0x3FFF)))


def area3d(extern_sheet_idx, first_row, last_row, first_col, last_col):
    return (binfmt.u8(PTG_AREA3D) + binfmt.u16(extern_sheet_idx)
            + binfmt.u32(first_row) + binfmt.u32(last_row)
            + binfmt.u16(first_col & 0x3FFF) + binfmt.u16(last_col & 0x3FFF))


def name_ref(defined_name_index):
    # NamePtg idx is 1 based; two reserved bytes follow.
    return (binfmt.u8(PTG_NAME) + binfmt.u16(defined_name_index)
            + b'\x00\x00')
