#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright (C) 2015-2020 Richard Hughes <richard@hughsie.com>
#
# SPDX-License-Identifier: LGPL-2.1+
#
# pylint: disable=protected-access

"""Helpers to assemble small cabinet archives with full control over the
CFFOLDER layout, CFDATA block boundaries and the raw MSZIP DEFLATE stream.

The production writer only emits single-folder, 32KiB-chunked archives, so
the selective-reader tests build their fixtures byte by byte here.
"""

import struct
import zlib

from typing import List, Sequence, Tuple

from cabarchive.utils import FMT_CFHEADER, FMT_CFFOLDER, FMT_CFFILE, FMT_CFDATA, _checksum_compute


class BitWriter:
    """LSB-first DEFLATE bit writer; Huffman codes are written MSB first."""

    def __init__(self) -> None:
        self._bytes = bytearray()
        self._acc = 0
        self._nbits = 0

    def bit(self, value: int) -> None:
        self._acc |= (value & 1) << self._nbits
        self._nbits += 1
        if self._nbits == 8:
            self._bytes.append(self._acc)
            self._acc = 0
            self._nbits = 0

    def bits_lsb(self, value: int, count: int) -> None:
        for i in range(count):
            self.bit((value >> i) & 1)

    def code(self, value: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            self.bit((value >> i) & 1)

    def align(self) -> None:
        if self._nbits:
            self._bytes.append(self._acc)
            self._acc = 0
            self._nbits = 0

    def data(self) -> bytes:
        return bytes(self._bytes)


def fixed_refs_block(distances: Sequence[int]) -> bytes:
    """Build a fixed-Huffman DEFLATE block of len-3 back references.

    Only distances 5..8 are needed by the test fixtures; each distance is
    encoded with the canonical fixed distance code plus its extra bit.
    """
    bw = BitWriter()
    bw.bit(1)          # BFINAL
    bw.bits_lsb(1, 2)  # BTYPE = 01 fixed Huffman
    for distance in distances:
        bw.code(1, 7)  # length symbol 257 -> length 3
        if distance in (7, 8):
            bw.code(5, 5)  # distance symbol 5, base 7
            bw.bits_lsb(distance - 7, 1)
        elif distance in (5, 6):
            bw.code(4, 5)  # distance symbol 4, base 5
            bw.bits_lsb(distance - 5, 1)
        else:
            raise ValueError("unsupported fixture distance")
    bw.code(0, 7)  # end-of-block symbol 256
    bw.align()
    return bw.data()


def mszip_compress(chunk: bytes, zdict: bytes) -> bytes:
    """Compress one CFDATA-sized MSZIP block, CK signature included."""
    compressobj = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    return b"CK" + compressobj.compress(chunk) + compressobj.flush()


def _cfdata(body: bytes, uncomp_size: int) -> bytes:
    checksum = _checksum_compute(body)
    checksum = _checksum_compute(
        struct.pack("<HH", len(body), uncomp_size), checksum
    )
    return struct.pack(FMT_CFDATA, checksum, len(body), uncomp_size) + body


def build_cab(
    folders: Sequence[Tuple[int, List[bytes]]],
    files: Sequence[Tuple[str, int, int, int]],
) -> bytes:
    """Assemble a cabinet.

    Args:
        folders: one ``(compression, block_bodies)`` tuple per CFFOLDER;
            block bodies are the raw CFDATA payload (MSZIP includes CK).
        files: ``(filename, size, uncompressed offset, folder index)``.
    """
    nr_folders = len(folders)
    nr_files = len(files)
    header_size = struct.calcsize(FMT_CFHEADER)
    folder_size = struct.calcsize(FMT_CFFOLDER)
    cffile_offset = header_size + nr_folders * folder_size
    data_offset = cffile_offset
    for filename, _size, _offset, _folder in files:
        data_offset += struct.calcsize(FMT_CFFILE) + len(filename.encode()) + 1

    parts: List[bytes] = []
    parts.append(
        struct.pack(
            FMT_CFHEADER,
            b"MSCF",
            0,  # size patched in at the end
            cffile_offset,
            3,
            1,
            nr_folders,
            nr_files,
            0,
            0x1234,  # set ID
            0,
        )
    )

    cursor = data_offset
    for compression, blocks in folders:
        parts.append(
            struct.pack(FMT_CFFOLDER, cursor, len(blocks), compression)
        )
        for body, _uncomp_size in blocks:
            cursor += struct.calcsize(FMT_CFDATA) + len(body)

    for filename, size, offset, folder_index in files:
        parts.append(
            struct.pack(FMT_CFFILE, size, offset, folder_index, 0, 0, 0)
        )
        parts.append(filename.encode() + b"\x00")

    for _compression, blocks in folders:
        for body, uncomp_size in blocks:
            parts.append(_cfdata(body, uncomp_size))

    blob = b"".join(parts)
    blob = blob[:8] + struct.pack("<I", len(blob)) + blob[12:]
    return blob
