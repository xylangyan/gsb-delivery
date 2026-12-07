#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright (C) 2015-2020 Richard Hughes <richard@hughsie.com>
#
# SPDX-License-Identifier: LGPL-2.1+
#
# pylint: disable=protected-access,too-few-public-methods

"""A minimal raw DEFLATE (RFC1951) decoder that records, for every byte it
outputs, where the byte came from.

Each output position is described by a ``(kind, index, pos)`` tuple:

* ``("block", block_index, pos)``: a literal or previously produced byte of
  DEFLATE block ``block_index`` (blocks are numbered per decompression run,
  starting at zero);
* ``("dict", None, pos)``: a byte copied out of the preset dictionary, at
  dictionary offset ``pos``.

The decoder supports stored, fixed-Huffman and dynamic-Huffman blocks, which
covers everything an MSZIP CFDATA block is allowed to contain.
"""

from typing import List, Optional, Tuple

# origin tuple: (kind, block index or None, position inside that block/dict)
Origin = Tuple[str, Optional[int], int]

_CLEN_ORDER = [16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15]
_LENGTH_BASE = [
    3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31,
    35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258,
]
_LENGTH_EXTRA = [
    0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2,
    3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0,
]
_DIST_BASE = [
    1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193,
    257, 385, 513, 769, 1025, 1537, 2049, 3073, 4097, 6145, 8193,
    12289, 16385, 24577,
]
_DIST_EXTRA = [
    0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6,
    7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13,
]


class _BitReader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self._nbits = 0
        self._acc = 0

    def bit(self) -> int:
        if self._nbits == 0:
            self._acc = self._data[self._pos]
            self._pos += 1
            self._nbits = 8
        val = self._acc & 1
        self._acc >>= 1
        self._nbits -= 1
        return val

    def bits(self, count: int) -> int:
        val = 0
        for i in range(count):
            val |= self.bit() << i
        return val

    def align(self) -> None:
        self._nbits = 0


def _build_canonical(lengths: List[int]) -> dict:
    max_bits = max(lengths) if lengths else 0
    bit_count = [0] * (max_bits + 1)
    for length in lengths:
        if length:
            bit_count[length] += 1
    code = 0
    next_code = [0] * (max_bits + 1)
    for bits in range(1, max_bits + 1):
        code = (code + bit_count[bits - 1]) << 1
        next_code[bits] = code
    tree: dict = {}
    for symbol, length in enumerate(lengths):
        if length:
            tree[(length, next_code[length])] = symbol
            next_code[length] += 1
    return tree


def _read_symbol(br: _BitReader, tree: dict) -> int:
    code = 0
    for length in range(1, 16):
        code = (code << 1) | br.bit()
        symbol = tree.get((length, code))
        if symbol is not None:
            return symbol
    raise ValueError("invalid DEFLATE huffman code")


def _read_code_lengths(br: _BitReader, tree: dict, count: int) -> List[int]:
    lengths: List[int] = []
    while len(lengths) < count:
        symbol = _read_symbol(br, tree)
        if symbol < 16:
            lengths.append(symbol)
        elif symbol == 16:
            repeat = br.bits(2) + 3
            lengths += [lengths[-1]] * repeat
        elif symbol == 17:
            repeat = br.bits(3) + 3
            lengths += [0] * repeat
        else:
            repeat = br.bits(7) + 11
            lengths += [0] * repeat
    return lengths


def _fixed_trees() -> Tuple[dict, dict]:
    lit_lengths = [0] * 288
    for symbol in range(0, 144):
        lit_lengths[symbol] = 8
    for symbol in range(144, 256):
        lit_lengths[symbol] = 9
    for symbol in range(256, 280):
        lit_lengths[symbol] = 7
    for symbol in range(280, 288):
        lit_lengths[symbol] = 8
    dist_lengths = [5] * 30
    return _build_canonical(lit_lengths), _build_canonical(dist_lengths)


def decode_with_origins(data: bytes, zdict: bytes) -> Tuple[bytearray, List[Origin]]:
    """Decode a raw DEFLATE stream while tracking every output byte.

    Args:
        data: the raw DEFLATE byte stream (no zlib/gzip header).
        zdict: preset dictionary bytes available to back references.

    Returns:
        A tuple of the decompressed bytes and one origin tuple per byte.
    """
    br = _BitReader(data)
    out = bytearray()
    origins: List[Origin] = []
    block_index = 0
    while True:
        bfinal = br.bit()
        btype = br.bits(2)

        if btype == 0:
            # stored block
            br.align()
            length = br.bits(16)
            br.bits(16)  # one's complement of length, ignored
            for _ in range(length):
                out.append(br._data[br._pos])
                origins.append(("block", block_index, len(out) - 1))
                br._pos += 1
        else:
            if btype == 1:
                lit_tree, dist_tree = _fixed_trees()
            elif btype == 2:
                hlit = br.bits(5) + 257
                hdist = br.bits(5) + 1
                hclen = br.bits(4) + 4
                clen_lengths = [0] * 19
                for i in range(hclen):
                    clen_lengths[_CLEN_ORDER[i]] = br.bits(3)
                clen_tree = _build_canonical(clen_lengths)
                lit_lengths = _read_code_lengths(br, clen_tree, hlit)
                dist_lengths = _read_code_lengths(br, clen_tree, hdist)
                lit_tree = _build_canonical(lit_lengths)
                dist_tree = _build_canonical(dist_lengths)
            else:
                raise ValueError("invalid DEFLATE block type")

            while True:
                symbol = _read_symbol(br, lit_tree)
                if symbol == 256:
                    break
                if symbol < 256:
                    out.append(symbol)
                    origins.append(("block", block_index, len(out) - 1))
                    continue
                idx = symbol - 257
                length = _LENGTH_BASE[idx] + br.bits(_LENGTH_EXTRA[idx])
                dist_symbol = _read_symbol(br, dist_tree)
                distance = _DIST_BASE[dist_symbol] + br.bits(
                    _DIST_EXTRA[dist_symbol]
                )
                for _ in range(length):
                    src = len(out) - distance
                    if src >= 0:
                        out.append(out[src])
                        origins.append(origins[src])
                    else:
                        # reference reaches into the preset dictionary
                        dict_pos = len(zdict) + src
                        out.append(zdict[dict_pos])
                        origins.append(("dict", None, dict_pos))
            br.align()

        if bfinal:
            break
        block_index += 1
    return out, origins
