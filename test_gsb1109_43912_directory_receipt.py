import asyncio
import io
import struct
import unittest
import zlib
import zipfile

from stream_unzip import (
    DirectoryMismatchError,
    DirectoryReceipt,
    DirectoryTailTruncatedError,
    async_stream_unzip,
    stream_unzip,
    stream_unzip_with_directory_check,
    stream_unzip_with_directory_receipt,
    verify_directory,
)


NAME = b'a.csv'
CONTENT_ONE = b'content-one-aaaa\n'
CONTENT_TWO = b'content-two-bbbb-different\n'


def build_two_same_named_volume(tamper_offsets=False, truncate_tail=None, compression=zipfile.ZIP_STORED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=compression) as archive:
        archive.writestr('a.csv', CONTENT_ONE)
        archive.writestr('a.csv', CONTENT_TWO)

    data = bytearray(buffer.getvalue())
    central_directory_start = data.find(b'PK\x01\x02')
    records = []
    offset = central_directory_start
    while bytes(data[offset:offset + 4]) == b'PK\x01\x02':
        body = struct.unpack('<HHHHHHIIIHHHHHII', bytes(data[offset + 4:offset + 46]))
        file_name_length = body[9]
        extra_field_length = body[10]
        comment_length = body[11]
        local_header_offset = body[15]
        records.append((offset, local_header_offset))
        offset += 46 + file_name_length + extra_field_length + comment_length

    if tamper_offsets and len(records) == 2:
        second_record_offset = records[1][0]
        data[second_record_offset + 42:second_record_offset + 46] = struct.pack(
            '<I', records[0][1]
        )

    if truncate_tail is not None:
        data = data[:len(data) - truncate_tail]

    return bytes(data)


def chunked(data, chunk_size):
    for start in range(0, len(data), chunk_size):
        yield data[start:start + chunk_size]


def consume(stream):
    files = []
    for name, size, body_chunks in stream:
        files.append((name, size, b''.join(body_chunks)))
    return files


class TestDirectoryReceipt(unittest.TestCase):

    def test_normal_directory_distinct_offsets_passes(self):
        data = build_two_same_named_volume()
        receipt = DirectoryReceipt()

        files = consume(stream_unzip(chunked(data, 1), directory_receipt=receipt))

        self.assertEqual(files, [
            (NAME, len(CONTENT_ONE), CONTENT_ONE),
            (NAME, len(CONTENT_TWO), CONTENT_TWO),
        ])
        self.assertEqual(receipt.status, 'complete')
        self.assertTrue(receipt.complete)
        self.assertTrue(receipt.passed)
        self.assertTrue(receipt.ok)
        self.assertTrue(receipt.all_items_verified)
        self.assertEqual(receipt.mismatches, [])
        receipt.raise_if_invalid()

        self.assertEqual(len(receipt.physical_entries), 2)
        self.assertEqual([entry.name for entry in receipt.physical_entries], [NAME, NAME])
        self.assertEqual(
            [entry.local_header_offset for entry in receipt.physical_entries], [0, 52]
        )
        self.assertTrue(all(entry.verified for entry in receipt.physical_entries))
        self.assertTrue(all(entry.status == 'verified' for entry in receipt.physical_entries))
        self.assertTrue(all(entry.is_verified for entry in receipt.physical_entries))
        self.assertEqual(
            [entry.crc32 for entry in receipt.physical_entries],
            [zlib.crc32(CONTENT_ONE) & 0xFFFFFFFF, zlib.crc32(CONTENT_TWO) & 0xFFFFFFFF],
        )
        self.assertEqual(
            [entry.uncompressed_size for entry in receipt.physical_entries],
            [len(CONTENT_ONE), len(CONTENT_TWO)],
        )

        self.assertEqual(len(receipt.catalog_entries), 2)
        self.assertEqual(
            [entry.local_header_offset for entry in receipt.catalog_entries], [0, 52]
        )
        self.assertTrue(all(binding['matched'] for binding in receipt.bindings))
        self.assertEqual(
            [binding['matched_physical_index'] for binding in receipt.bindings], [0, 1]
        )

        self.assertFalse(receipt.truncated)
        self.assertTrue(receipt.tail_complete)
        self.assertTrue(receipt.eocd_found)

        # The receipt is metadata only: delivered body bytes are never retained.
        self.assertNotIn(CONTENT_ONE, repr(receipt).encode())
        self.assertNotIn(CONTENT_TWO, repr(receipt).encode())

    def test_sibling_function_exposes_receipt_after_streaming(self):
        checked = stream_unzip_with_directory_check(
            chunked(build_two_same_named_volume(), 7), chunk_size=3
        )
        files = consume(checked)

        self.assertEqual([body for _name, _size, body in files], [CONTENT_ONE, CONTENT_TWO])
        receipt = checked.receipt
        self.assertIsInstance(receipt, DirectoryReceipt)
        self.assertEqual(receipt.status, 'complete')
        self.assertTrue(receipt.passed)

        checked_alias = stream_unzip_with_directory_receipt(chunked(
            build_two_same_named_volume(compression=zipfile.ZIP_DEFLATED), 1
        ))
        consume(checked_alias)
        self.assertEqual(checked_alias.receipt.status, 'complete')

        supplied = DirectoryReceipt()
        checked_supplied = stream_unzip_with_directory_check(
            chunked(build_two_same_named_volume(), 65536), receipt=supplied
        )
        consume(checked_supplied)
        self.assertIs(checked_supplied.receipt, supplied)
        self.assertTrue(supplied.passed)

    def test_verify_directory_helper_returns_receipt(self):
        receipt = verify_directory(chunked(build_two_same_named_volume(), 3))
        self.assertEqual(receipt.status, 'complete')
        self.assertTrue(receipt.passed)
        self.assertTrue(receipt.verify())

    def test_core_stream_unzip_accepts_receipt_alias(self):
        receipt = DirectoryReceipt()
        files = consume(stream_unzip(chunked(build_two_same_named_volume(), 8), receipt=receipt))
        self.assertEqual([body for _name, _size, body in files], [CONTENT_ONE, CONTENT_TWO])
        self.assertEqual(receipt.status, 'complete')
        self.assertTrue(receipt.verify())

    def test_both_directory_entries_point_to_first_physical_item_fails(self):
        data = build_two_same_named_volume(tamper_offsets=True)

        receipt = DirectoryReceipt()
        files = consume(stream_unzip(chunked(data, 1), directory_receipt=receipt))

        # Both physical items are still delivered with their correct contents and CRCs.
        self.assertEqual([body for _name, _size, body in files], [CONTENT_ONE, CONTENT_TWO])
        self.assertTrue(all(entry.verified for entry in receipt.physical_entries))
        self.assertEqual(len(receipt.physical_entries), 2)

        # But the directory no longer binds one-to-one to the received local headers.
        self.assertEqual(receipt.status, 'mismatch')
        self.assertFalse(receipt.complete)
        self.assertFalse(receipt.passed)
        self.assertFalse(receipt.ok)
        self.assertTrue(receipt.mismatches)
        self.assertTrue(
            any('referenced by 2 directory entries' in message for message in receipt.mismatches)
        )
        self.assertTrue(
            any('no directory entry pointing to its local header' in message
                for message in receipt.mismatches)
        )
        self.assertTrue(receipt.bindings[0]['matched'])
        self.assertFalse(receipt.bindings[1]['matched'])

        with self.assertRaises(DirectoryMismatchError):
            receipt.raise_if_invalid()

        helper_receipt = verify_directory(chunked(data, 4))
        self.assertEqual(helper_receipt.status, 'mismatch')
        self.assertFalse(helper_receipt.passed)
        with self.assertRaises(DirectoryMismatchError):
            helper_receipt.raise_if_invalid()

        checked = stream_unzip_with_directory_check(chunked(data, 2))
        consume(checked)
        self.assertEqual(checked.receipt.status, 'mismatch')

    def test_truncated_directory_tail_marks_items_verified_and_volume_missing_tail(self):
        for cut in (1, 10, 22, 30, 40, 124):
            with self.subTest(cut=cut):
                data = build_two_same_named_volume(truncate_tail=cut)
                receipt = DirectoryReceipt()

                files = consume(stream_unzip(chunked(data, 1), directory_receipt=receipt))

                # The two already-streamed physical items remain fully delivered and verified.
                self.assertEqual(
                    [body for _name, _size, body in files], [CONTENT_ONE, CONTENT_TWO]
                )
                self.assertEqual(len(receipt.physical_entries), 2)
                self.assertTrue(all(entry.verified for entry in receipt.physical_entries))

                # The whole volume is left in a missing-tail state rather than passing.
                self.assertEqual(receipt.status, 'tail_truncated')
                self.assertTrue(receipt.truncated)
                self.assertFalse(receipt.tail_complete)
                self.assertFalse(receipt.passed)
                self.assertFalse(receipt.complete)
                self.assertTrue(receipt.mismatches)

                with self.assertRaises(DirectoryTailTruncatedError):
                    receipt.raise_if_invalid()

                helper_receipt = verify_directory(chunked(data, 5))
                self.assertEqual(helper_receipt.status, 'tail_truncated')
                self.assertTrue(all(
                    entry.verified for entry in helper_receipt.physical_entries
                ))

    def test_default_usage_without_receipt_returns_unchanged_triples(self):
        data = build_two_same_named_volume()
        files = consume(stream_unzip(chunked(data, 13)))
        self.assertEqual(files, [
            (NAME, len(CONTENT_ONE), CONTENT_ONE),
            (NAME, len(CONTENT_TWO), CONTENT_TWO),
        ])

        # The old behaviour silently drains a truncated central directory and still
        # returns the already-read members with their names and sizes.
        truncated = build_two_same_named_volume(truncate_tail=30)
        truncated_files = consume(stream_unzip(chunked(truncated, 7)))
        self.assertEqual(truncated_files, [
            (NAME, len(CONTENT_ONE), CONTENT_ONE),
            (NAME, len(CONTENT_TWO), CONTENT_TWO),
        ])

        explicit_none = consume(stream_unzip(chunked(data, 1), directory_receipt=None))
        self.assertEqual(explicit_none, files)

    def test_async_usage_fills_receipt(self):
        async def run():
            receipt = DirectoryReceipt()

            async def data_chunks():
                for chunk in chunked(build_two_same_named_volume(), 11):
                    yield chunk

            bodies = []
            async for name, size, body_chunks in async_stream_unzip(
                data_chunks(), directory_receipt=receipt
            ):
                bodies.append(b''.join([chunk async for chunk in body_chunks]))
                self.assertEqual(name, NAME)

            return receipt, bodies

        receipt, bodies = asyncio.run(run())
        self.assertEqual(bodies, [CONTENT_ONE, CONTENT_TWO])
        self.assertEqual(receipt.status, 'complete')
        self.assertTrue(receipt.passed)


if __name__ == '__main__':
    unittest.main()
