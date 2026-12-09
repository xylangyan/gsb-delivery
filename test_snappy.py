#!/usr/bin/env python
#
# Copyright (c) 2011, Andres Moreira <andres@andresmoreira.com>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#     * Redistributions of source code must retain the above copyright
#       notice, this list of conditions and the following disclaimer.
#     * Redistributions in binary form must reproduce the above copyright
#       notice, this list of conditions and the following disclaimer in the
#       documentation and/or other materials provided with the distribution.
#     * Neither the name of the authors nor the
#       names of its contributors may be used to endorse or promote products
#       derived from this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL ANDRES MOREIRA BE LIABLE FOR ANY DIRECT,
# INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
# (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
# LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND
# ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
# SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
#

import os
import platform
import sys
import random
import snappy
from unittest import TestCase


class SnappyModuleTest(TestCase):
    def test_version(self):
        assert tuple(map(int, snappy.__version__.split("."))) >= (0, 6, 1)
        # Make sure that __version__ is identical to the version defined in setup.py
        with open(os.path.join(os.path.dirname(__file__), "setup.py")) as f:
            version_line, = (l for l in f.read().splitlines() if l.startswith("version"))
        assert version_line.split("=")[1].strip(" '\"") == snappy.__version__


class SnappyCompressionTest(TestCase):
    def test_simple_compress(self):
        text = "hello world!".encode('utf-8')
        compressed = snappy.compress(text)
        self.assertEqual(text, snappy.uncompress(compressed))

    def test_moredata_compress(self):
        text = "snappy +" * 1000 + " " + "by " * 1000 + " google"
        text = text.encode('utf-8')
        compressed = snappy.compress(text)
        self.assertEqual(text, snappy.uncompress(compressed))

    def test_randombytes_compress(self):
        _bytes = repr(os.urandom(1000)).encode('utf-8')
        compressed = snappy.compress(_bytes)
        self.assertEqual(_bytes, snappy.uncompress(compressed))

    def test_randombytes2_compress(self):
        _bytes = bytes(os.urandom(10000))
        compressed = snappy.compress(_bytes)
        self.assertEqual(_bytes, snappy.uncompress(compressed))

    def test_uncompress_error(self):
        self.assertRaises(snappy.UncompressError, snappy.uncompress,
                          "hoa".encode('utf-8'))

    def test_decompress(self):
        # decompress == uncompress, just to support compatibility with zlib
        text = "hello world!".encode('utf-8')
        compressed = snappy.compress(text)
        self.assertEqual(text, snappy.decompress(compressed))

    def test_big_string(self):
        text = ('a'*10000000).encode('utf-8')
        compressed = snappy.compress(text)
        self.assertEqual(text, snappy.decompress(compressed))

    if platform.python_implementation() == 'CPython':
        def test_compress_memoryview(self):
            data = b"hello world!"
            expected = snappy.compress(data)
            actual = snappy.compress(memoryview(data))
            self.assertEqual(actual, expected)

        def test_decompress_memoryview(self):
            data = b"hello world!"
            compressed = snappy.compress(data)
            expected = snappy.uncompress(compressed)
            actual = snappy.uncompress(memoryview(compressed))
            self.assertEqual(actual, expected)


class SnappyValidBufferTest(TestCase):

    def test_valid_compressed_buffer(self):
        text = "hello world!".encode('utf-8')
        compressed = snappy.compress(text)
        uncompressed = snappy.uncompress(compressed)
        self.assertEqual(text == uncompressed,
                         snappy.isValidCompressed(compressed))

    def test_invalid_compressed_buffer(self):
        self.assertFalse(snappy.isValidCompressed(
                "not compressed".encode('utf-8')))


class SnappyStreaming(TestCase):

    def test_random(self):
        for _ in range(100):
            compressor = snappy.StreamCompressor()
            decompressor = snappy.StreamDecompressor()
            data = b""
            compressed = b""
            for _ in range(random.randint(0, 3)):
                chunk = os.urandom(random.randint(0, snappy.snappy._CHUNK_MAX * 2))
                data += chunk
                compressed += compressor.add_chunk(
                        chunk, compress=random.choice([True, False, None]))

            upper_bound = random.choice([256, snappy.snappy._CHUNK_MAX * 2])
            while compressed:
                size = random.randint(0, upper_bound)
                chunk, compressed = compressed[:size], compressed[size:]
                chunk = decompressor.decompress(chunk)
                self.assertEqual(data[:len(chunk)], chunk)
                data = data[len(chunk):]

            decompressor.flush()
            self.assertEqual(len(data), 0)

    def test_concatenation(self):
        data1 = os.urandom(snappy.snappy._CHUNK_MAX * 2)
        data2 = os.urandom(4096)
        decompressor = snappy.StreamDecompressor()
        self.assertEqual(
                decompressor.decompress(
                    snappy.StreamCompressor().compress(data1) +
                    snappy.StreamCompressor().compress(data2)),
                data1 + data2)


class SnappyStreamCopy(TestCase):

    def test_decompressor_copy_is_independent(self):
        compressor = snappy.StreamCompressor()
        data1 = os.urandom(1000)
        data2 = os.urandom(1000)
        stream = compressor.add_chunk(data1) + compressor.add_chunk(data2)
        decompressor = snappy.StreamDecompressor()
        branch = decompressor.copy()
        self.assertIsNot(branch, decompressor)
        self.assertEqual(decompressor.decompress(stream), data1 + data2)
        self.assertEqual(branch.decompress(stream), data1 + data2)

    def test_decompressor_copy_mid_block(self):
        # fork the receiving state while a physical block is half received
        compressor = snappy.StreamCompressor()
        data1 = os.urandom(1000)
        data2 = os.urandom(1000)
        data3 = os.urandom(500)
        common = compressor.add_chunk(data1) + compressor.add_chunk(data2)
        rest = compressor.add_chunk(data3)
        decompressor = snappy.StreamDecompressor()
        out = decompressor.decompress(common + rest[:5])
        self.assertEqual(out, data1 + data2)
        branch = decompressor.copy()
        out_a = decompressor.decompress(rest[5:])
        out_b = branch.decompress(rest[5:])
        self.assertEqual(out + out_a, data1 + data2 + data3)
        self.assertEqual(out + out_b, data1 + data2 + data3)

    def test_decompressor_copy_divergent_streams(self):
        # branches share the common prefix but receive their own suffixes
        compressor = snappy.StreamCompressor()
        data1 = os.urandom(1000)
        data2 = os.urandom(1000)
        common = compressor.add_chunk(data1) + compressor.add_chunk(data2)
        branch_compressor = compressor.copy()
        data_a = os.urandom(700)
        data_b = os.urandom(900)
        rest_a = compressor.add_chunk(data_a)
        rest_b = branch_compressor.add_chunk(data_b)
        self.assertNotEqual(data_a, data_b)
        header = snappy.snappy._STREAM_HEADER_BLOCK
        self.assertFalse(rest_b.startswith(header))
        decompressor = snappy.StreamDecompressor()
        branch = decompressor.copy()
        self.assertEqual(decompressor.decompress(common + rest_a),
                         data1 + data2 + data_a)
        self.assertEqual(branch.decompress(common + rest_b),
                         data1 + data2 + data_b)

    def test_copy_before_any_data(self):
        # an empty member still gets its own independent stream header
        compressor = snappy.StreamCompressor()
        branch = compressor.copy()
        header = snappy.snappy._STREAM_HEADER_BLOCK
        self.assertTrue(branch.add_chunk(b"one").startswith(header))
        self.assertTrue(compressor.add_chunk(b"two").startswith(header))
        decompressor = snappy.StreamDecompressor()
        branch = decompressor.copy()
        data = os.urandom(100)
        stream = snappy.StreamCompressor().add_chunk(data)
        self.assertEqual(branch.decompress(stream), data)
        self.assertEqual(decompressor.decompress(stream), data)

    def test_hadoop_decompressor_copy_is_independent(self):
        compressor = snappy.HadoopStreamCompressor()
        data1 = os.urandom(100)
        data2 = os.urandom(100)
        stream = compressor.add_chunk(data1) + compressor.add_chunk(data2)
        decompressor = snappy.HadoopStreamDecompressor()
        out = decompressor.decompress(stream[:90])
        branch = decompressor.copy()
        self.assertIsNot(branch, decompressor)
        self.assertEqual(out + decompressor.decompress(stream[90:]),
                         data1 + data2)
        self.assertEqual(out + branch.decompress(stream[90:]),
                         data1 + data2)


if __name__ == "__main__":
    import unittest
    unittest.main()
