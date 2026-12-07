#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright (C) 2015-2020 Richard Hughes <richard@hughsie.com>
#
# SPDX-License-Identifier: LGPL-2.1+
#
# pylint: disable=wrong-import-position

import os
import sys
import unittest
import zlib

# allows us to run this from the project root
sys.path.append(os.path.realpath("."))

from cabarchive import CabArchive, CorruptionError
from cabarchive.cabbuild import build_cab, mszip_compress, fixed_refs_block
from cabarchive.deflate import decode_with_origins
from cabarchive.selective import (
    BlockKey,
    BlockReader,
    FullBufferReader,
    SelectiveReader,
    StampUse,
    parse_directory,
)

BLOCK = 32768


class RecordingProxy(BlockReader):
    """Block reader enforcing read quotas and recording every access."""

    def __init__(self, buf, bodies=None, stamps=None):
        self.buf = buf
        self.directory = parse_directory(buf)
        self.bodies = set(bodies or [])
        # BlockKey -> list of (start, end, bytes) stamped fragments
        self.stamps = stamps or {}
        self.body_calls = []
        self.stamp_calls = []

    def read_block_body(self, key):
        self.body_calls.append(key)
        if key not in self.bodies:
            return None
        block = self.directory.folders[key.folder].blocks[key.block]
        return self.buf[block.body_offset : block.body_offset + block.comp_size]

    def read_stamped(self, key, start, end):
        self.stamp_calls.append((key, start, end))
        for frag_start, frag_end, frag_bytes in sorted(
            self.stamps.get(key, [])
        ):
            if frag_start < end and frag_end > start and frag_start >= start:
                cut = min(frag_end, end)
                return frag_start, cut, frag_bytes[: cut - frag_start]
        return None


def _two_folder_cab():
    p0 = bytearray(b"\x50" * BLOCK)
    p0[-2:] = b"ab"
    p1 = bytearray(b"\x51" * BLOCK)
    p1[:2] = b"cd"
    p2 = bytearray(b"\x52" * BLOCK)
    p2[:4] = b"EFGH"

    # MSZIP folder whose first block starts with different bytes than P
    z0 = bytearray(b"\x5a" * BLOCK)
    z0[-8:] = b"ABCxDEFy"
    z0_body = mszip_compress(bytes(z0), b"")
    # block 1 really back-references block 0's dictionary
    z1_body = b"CK" + fixed_refs_block([8, 7, 6])

    return build_cab(
        folders=[
            (0, [(bytes(p0), BLOCK), (bytes(p1), BLOCK), (bytes(p2), BLOCK)]),
            (1, [(z0_body, BLOCK), (z1_body, 9)]),
        ],
        files=[
            ("p_cross.txt", 4, BLOCK - 2, 0),
            ("p_ef.txt", 2, 2 * BLOCK, 0),
            ("p_gh.txt", 2, 2 * BLOCK + 2, 0),
            ("z_target.txt", 9, BLOCK, 1),
        ],
    )


def _stamp_cab(tail):
    s0 = bytearray(b"\x42" * BLOCK)
    s0[-8:] = b"ABCx" + tail + b"y"
    s0_body = mszip_compress(bytes(s0), b"")
    s1_body = b"CK" + fixed_refs_block([8, 7, 6])
    cab = build_cab(
        folders=[(1, [(s0_body, BLOCK), (s1_body, 9)])],
        files=[
            ("U", 3, BLOCK, 0),
            ("V", 3, BLOCK + 3, 0),
            ("W", 3, BLOCK + 6, 0),
        ],
    )
    return cab


class TestDeflateOrigins(unittest.TestCase):
    def test_fixed_refs(self):
        body = fixed_refs_block([8, 7, 6])
        # every byte is copied from the dictionary, at concrete positions:
        # d8 reaches ABC, d7 reaches DEF (skipping the 'x' marker), d6 ABC
        out, origins = decode_with_origins(body, b"X" * 32760 + b"ABCxDEFy")
        self.assertEqual(bytes(out), b"ABCDEFABC")
        self.assertTrue(all(origin[0] == "dict" for origin in origins))
        self.assertEqual(
            [origin[2] for origin in origins],
            [32760, 32761, 32762, 32764, 32765, 32766, 32760, 32761, 32762],
        )

    def test_dynamic_block_with_self_reference(self):
        plain = b"cabinet-" * 500
        co = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        stream = co.compress(plain) + co.flush()
        out, origins = decode_with_origins(stream, b"")
        self.assertEqual(bytes(out), plain)
        self.assertTrue(any(origin[0] == "block" for origin in origins))

    def test_stored_block(self):
        payload = b"stored payload"
        stream = b"\x01" + bytes([len(payload), 0]) + bytes(
            [len(payload) ^ 0xFF, 0xFF]
        ) + payload
        out, origins = decode_with_origins(stream, b"")
        self.assertEqual(bytes(out), payload)
        self.assertEqual(origins[0], ("block", 0, 0))

    def test_bad_block_type(self):
        with self.assertRaises(ValueError):
            decode_with_origins(b"\x06", b"")


class TestTwoFolderCabinet(unittest.TestCase):
    def setUp(self):
        self.cab = _two_folder_cab()
        self.directory = parse_directory(self.cab)
        # original entry point re-reads filenames and bytes from the full cab
        self.native = CabArchive(self.cab)
        self.assertEqual(
            {name: cff.buf for name, cff in self.native.items()},
            {
                "p_cross.txt": b"abcd",
                "p_ef.txt": b"EF",
                "p_gh.txt": b"GH",
                "z_target.txt": b"ABCDEFABC",
            },
        )

    def test_z_folder_has_its_own_prefix(self):
        # the MSZIP folder's decompressed prefix differs from folder P's
        p_block0 = self.directory.folders[0].blocks[0]
        z_block0 = self.directory.folders[1].blocks[0]
        p_prefix = self.cab[p_block0.body_offset : p_block0.body_offset + 1]
        z_body = self.cab[z_block0.body_offset : z_block0.body_offset + z_block0.comp_size]
        z_prefix = zlib.decompressobj(-zlib.MAX_WBITS).decompress(z_body[2:])[:1]
        self.assertNotEqual(p_prefix, z_prefix)
        self.assertEqual(p_prefix, b"\x50")
        self.assertEqual(z_prefix, b"\x5a")

    def test_first_request_ef_and_z_with_partial_quota(self):
        proxy = RecordingProxy(
            self.cab, bodies={BlockKey(0, 2), BlockKey(1, 1)}
        )
        result = SelectiveReader(proxy.directory, proxy).read(
            ["p_ef.txt", "z_target.txt"]
        )

        # EF is delivered, Z is withheld as a half file
        self.assertEqual(sorted(result.delivered), ["p_ef.txt"])
        self.assertEqual(sorted(result.pending), ["z_target.txt"])

        receipt = result.delivered["p_ef.txt"]
        self.assertEqual(receipt.buf, b"EF")
        self.assertEqual(receipt.blocks_read, [2])
        self.assertEqual(
            [(c.block, c.file_start, c.file_end, c.source_start, c.source_end)
             for c in receipt.contributions],
            [(2, 0, 2, 0, 2)],
        )

        # Z owes the exact dictionary positions actually referenced; the
        # unused marker bytes x (32763) and y (32767) are not requested
        shortage = result.pending["z_target.txt"]
        self.assertEqual(
            [(s.folder, s.block, s.ranges) for s in shortage],
            [(1, 0, [(32760, 32763), (32764, 32767)])],
        )

        # only granted bodies were actually fetched; P blocks 0/1 stay shut
        self.assertEqual(
            sorted(set(proxy.body_calls)),
            [BlockKey(0, 2), BlockKey(1, 0), BlockKey(1, 1)],
        )
        self.assertEqual(
            sorted(result.blocks_read), [BlockKey(0, 2), BlockKey(1, 1)]
        )

    def test_grant_z_first_block_afterwards(self):
        proxy = RecordingProxy(
            self.cab,
            bodies={BlockKey(0, 2), BlockKey(1, 0), BlockKey(1, 1)},
        )
        result = SelectiveReader(proxy.directory, proxy).read(
            ["p_ef.txt", "z_target.txt"]
        )
        self.assertEqual(sorted(result.pending), [])
        zreceipt = result.delivered["z_target.txt"]
        self.assertEqual(zreceipt.buf, self.native["z_target.txt"].buf)
        self.assertEqual(zreceipt.buf, b"ABCDEFABC")
        # every byte traces into folder block 0, its own dictionary prefix
        self.assertEqual(
            sorted({c.block for c in zreceipt.contributions}), [0]
        )
        self.assertEqual(zreceipt.blocks_read, [0, 1])

    def test_cross_block_file(self):
        proxy = RecordingProxy(
            self.cab, bodies={BlockKey(0, 0), BlockKey(0, 1)}
        )
        result = SelectiveReader(proxy.directory, proxy).read(["p_cross.txt"])
        receipt = result.delivered["p_cross.txt"]
        self.assertEqual(receipt.buf, b"abcd")
        self.assertEqual(
            [(c.block, c.file_start, c.file_end, c.source_start, c.source_end)
             for c in receipt.contributions],
            [
                (0, 0, 2, BLOCK - 2, BLOCK),
                (1, 2, 4, 0, 2),
            ],
        )

    def test_missing_block_withholds_half_file(self):
        proxy = RecordingProxy(self.cab, bodies={BlockKey(0, 0)})
        result = SelectiveReader(proxy.directory, proxy).read(["p_cross.txt"])
        self.assertEqual(result.delivered, {})
        self.assertEqual(
            [(s.folder, s.block, s.ranges) for s in result.pending["p_cross.txt"]],
            [(0, 1, [(0, 2)])],
        )

    def test_shared_physical_block_fetched_once(self):
        proxy = RecordingProxy(self.cab, bodies={BlockKey(0, 2)})
        result = SelectiveReader(proxy.directory, proxy).read(
            ["p_ef.txt", "p_gh.txt"]
        )
        self.assertEqual(sorted(result.delivered), ["p_ef.txt", "p_gh.txt"])
        self.assertEqual(proxy.body_calls, [BlockKey(0, 2)])
        self.assertEqual(result.blocks_read, [BlockKey(0, 2)])

    def test_order_independence(self):
        order_a = ["z_target.txt", "p_cross.txt", "p_ef.txt"]
        order_b = list(reversed(order_a))
        proxy_a = RecordingProxy(
            self.cab,
            bodies={
                BlockKey(0, 0), BlockKey(0, 1), BlockKey(0, 2),
                BlockKey(1, 0), BlockKey(1, 1),
            },
        )
        proxy_b = RecordingProxy(
            self.cab,
            bodies={
                BlockKey(0, 0), BlockKey(0, 1), BlockKey(0, 2),
                BlockKey(1, 0), BlockKey(1, 1),
            },
        )
        res_a = SelectiveReader(proxy_a.directory, proxy_a).read(order_a)
        res_b = SelectiveReader(proxy_b.directory, proxy_b).read(order_b)
        for name in order_a:
            self.assertEqual(
                res_a.delivered[name].buf, res_b.delivered[name].buf
            )
            self.assertEqual(
                [(c.block, c.source_start, c.source_end)
                 for c in res_a.delivered[name].contributions],
                [(c.block, c.source_start, c.source_end)
                 for c in res_b.delivered[name].contributions],
            )
        self.assertEqual(
            sorted(res_a.blocks_read), sorted(res_b.blocks_read)
        )

    def test_incremental_requests_reuse_decoded_blocks(self):
        proxy = RecordingProxy(self.cab, bodies={BlockKey(0, 2)})
        reader = SelectiveReader(proxy.directory, proxy)
        first = reader.read(["p_ef.txt"])
        self.assertEqual(first.blocks_read, [BlockKey(0, 2)])

        proxy.bodies.update({BlockKey(0, 0), BlockKey(0, 1)})
        second = reader.read(["p_cross.txt"])
        self.assertEqual(second.delivered["p_cross.txt"].buf, b"abcd")
        # block 2 is not fetched a second time
        self.assertEqual(
            sorted(second.blocks_read), [BlockKey(0, 0), BlockKey(0, 1)]
        )

    def test_unknown_filename(self):
        proxy = RecordingProxy(self.cab)
        with self.assertRaises(KeyError):
            SelectiveReader(proxy.directory, proxy).read(["nope.txt"])

    def test_selector_never_reads_bodies_from_directory_buffer(self):
        # headers/directory stay readable; every CFDATA body is zeroed, so
        # any direct touch of body bytes through the directory buffer fails
        gutted = bytearray(self.cab)
        for folder in parse_directory(self.cab).folders:
            for block in folder.blocks:
                for pos in range(
                    block.body_offset, block.body_offset + block.comp_size
                ):
                    gutted[pos] = 0

        class SplitReader(BlockReader):
            def __init__(self, headers_only, full):
                self.directory = parse_directory(headers_only)
                self.full = full
                self.calls = []

            def read_block_body(self, key):
                self.calls.append(key)
                block = self.directory.folders[key.folder].blocks[key.block]
                return self.full[
                    block.body_offset : block.body_offset + block.comp_size
                ]

            def read_stamped(self, key, start, end):
                return None

        reader = SplitReader(bytes(gutted), self.cab)
        result = SelectiveReader(reader.directory, reader).read(["p_ef.txt"])
        self.assertEqual(result.delivered["p_ef.txt"].buf, b"EF")
        self.assertEqual(reader.calls, [BlockKey(0, 2)])

    def test_mszip_quota_granted_on_follow_up_call(self):
        proxy = RecordingProxy(self.cab, bodies={BlockKey(1, 1)})
        reader = SelectiveReader(proxy.directory, proxy)
        first = reader.read(["z_target.txt"])
        self.assertNotIn("z_target.txt", first.delivered)
        self.assertEqual(
            first.pending["z_target.txt"][0].ranges,
            [(32760, 32763), (32764, 32767)],
        )

        # same reader, newly granted quota; decoded state is reused
        proxy.bodies.add(BlockKey(1, 0))
        second = reader.read(["z_target.txt"])
        self.assertEqual(
            second.delivered["z_target.txt"].buf, b"ABCDEFABC"
        )
        self.assertEqual(
            sorted(second.blocks_read), [BlockKey(1, 0)]
        )

    def test_checksum_failure_is_surfaced(self):
        class BadReader(RecordingProxy):
            def read_block_body(self, key):
                body = super().read_block_body(key)
                if key == BlockKey(0, 2) and body is not None:
                    return b"\x00" + body[1:]
                return body

        proxy = BadReader(self.cab, bodies={BlockKey(0, 2)})
        with self.assertRaises(CorruptionError):
            SelectiveReader(proxy.directory, proxy).read(["p_ef.txt"])


class TestStampedMszipCabinet(unittest.TestCase):
    def _run(self, tail, expected_v):
        cab = _stamp_cab(tail)
        native = CabArchive(cab)
        self.assertEqual(
            {name: cff.buf for name, cff in native.items()},
            {
                "U": b"ABC",
                "V": expected_v,
                "W": b"ABC",
            },
        )

        stamps = {BlockKey(0, 0): [(32760, 32763, b"ABC")]}
        proxy = RecordingProxy(
            cab, bodies={BlockKey(0, 1)}, stamps=stamps
        )
        result = SelectiveReader(proxy.directory, proxy).read(["U", "V", "W"])

        # U and W proven entirely from stamped bytes; V stays withheld
        self.assertEqual(sorted(result.delivered), ["U", "W"])
        self.assertEqual(
            [(s.folder, s.block, s.ranges) for s in result.pending["V"]],
            [(0, 0, [(32764, 32767)])],
        )
        for name in ("U", "W"):
            receipt = result.delivered[name]
            self.assertEqual(receipt.buf, b"ABC")
            self.assertEqual(
                [(c.block, c.source_start, c.source_end)
                 for c in receipt.contributions],
                [(0, 32760, 32763)],
            )
        # W's back reference lands in block 1 but originates in block 0
        self.assertEqual(
            result.delivered["W"].stamps_used,
            [StampUse(0, 0, 32760, 32763)],
        )
        # block 1 body is read; block 0 body is never requested
        self.assertEqual(proxy.body_calls, [BlockKey(0, 1)])
        self.assertEqual(
            result.stamps_read, [StampUse(0, 0, 32760, 32763)]
        )

        # supplement V's exact missing range
        stamps[BlockKey(0, 0)].append((32764, 32767, expected_v))
        proxy2 = RecordingProxy(
            cab, bodies={BlockKey(0, 1)}, stamps=stamps
        )
        result2 = SelectiveReader(proxy2.directory, proxy2).read(
            ["U", "V", "W"]
        )
        self.assertEqual(sorted(result2.pending), [])
        self.assertEqual(result2.delivered["V"].buf, expected_v)
        self.assertNotIn(BlockKey(0, 0), proxy2.body_calls)
        return cab, result2

    def test_def_tail(self):
        self._run(b"DEF", b"DEF")

    def test_ghi_tail(self):
        self._run(b"GHI", b"GHI")

    def test_unprovided_bytes_never_assemble_v(self):
        # both cabinets, without the second stamped range, can only prove U/W
        for tail in (b"DEF", b"GHI"):
            cab = _stamp_cab(tail)
            stamps = {BlockKey(0, 0): [(32760, 32763, b"ABC")]}
            proxy = RecordingProxy(
                cab, bodies={BlockKey(0, 1)}, stamps=stamps
            )
            result = SelectiveReader(proxy.directory, proxy).read(
                ["U", "V", "W"]
            )
            self.assertNotIn("V", result.delivered)
            self.assertEqual(
                result.pending["V"][0].ranges, [(32764, 32767)]
            )


class TestFullBufferRoundTrip(unittest.TestCase):
    def test_generated_and_shipped_cabinets(self):
        buffers = [_two_folder_cab(), _stamp_cab(b"DEF"), _stamp_cab(b"GHI")]
        for name in (
            "simple.cab",
            "compressed.cab",
            "multi-folder.cab",
            "multi-folder-compressed.cab",
        ):
            with open(os.path.join("data", name), "rb") as handle:
                buffers.append(handle.read())

        for buf in buffers:
            native = CabArchive(buf)
            directory = parse_directory(buf)
            reader = FullBufferReader(buf, directory)
            result = CabArchive().read_selective(
                list(native.keys()), reader, buf
            )
            self.assertEqual(sorted(result.pending), [])
            self.assertEqual(sorted(result.delivered), sorted(native.keys()))
            for name, receipt in result.delivered.items():
                self.assertEqual(receipt.buf, native[name].buf)
                self.assertEqual(receipt.size, len(native[name].buf))
                # contributions partition the file without overlap
                cursor = 0
                for contribution in receipt.contributions:
                    self.assertEqual(contribution.file_start, cursor)
                    cursor = contribution.file_end
                self.assertEqual(cursor, len(native[name].buf))


if __name__ == "__main__":
    unittest.main()
