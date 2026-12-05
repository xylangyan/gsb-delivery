"""End-to-end checks for member-aware auto reading of Snappy combined volumes.

These tests build the exact narrative from the task with the three local
generators (``HadoopStreamCompressor`` via the ``hadoop`` format, plain
``snappy.compress`` for ``raw`` and ``StreamCompressor`` via the ``framing``
format), add reserved retention bytes outside every approved interval, and
exercise the interleaved cursor workflow, frame-accurate receipts, identical
prefix/source attribution, hadoop two-read resume and the framed header
reconciliation.
"""
from __future__ import absolute_import

import io
import json
import os
import tempfile
import unittest

import snappy
from snappy import snappy_formats as formats
from snappy.members import MemberCursor, MemberReader, MemberError


RETENTION = b"\xa5RETENTION-RESERVED-NOT-AN-APPROVED-MEMBER\x5a" * 12

BODY_A = b"A-hadoop-body-" * 40 + bytes(range(64))
BODY_B = (b"raw-B-" + bytes(range(256))) * 4
BODY_C = b"framed-C-body-" * 30
BODY_X = b"shared-source-X-" * 25
BODY_Y = b"twin-raw-Y-" * 60 + bytes(range(128)) * 2

SPECS = [
    ("A", "hadoop", BODY_A),
    ("B", "raw", BODY_B),
    ("C", "framing", BODY_C),
    ("D", "hadoop", BODY_X),
    ("E", "raw", BODY_X),
    ("F", "raw", BODY_Y),
    ("G", "raw", BODY_Y),
]

EXPECTED_FORMAT = {
    "A": "hadoop",
    "B": "raw",
    "C": "framed",
    "D": "hadoop",
    "E": "raw",
    "F": "raw",
    "G": "raw",
}


def compress_with(kind, data):
    stream = io.BytesIO()
    formats.get_compress_function(kind)(io.BytesIO(data), stream)
    return stream.getvalue()


def build_volume():
    """Concatenate members with retention gaps; record exact half-open offsets."""
    parts = [RETENTION]
    offset = len(RETENTION)
    registry = []
    for member_id, kind, body in SPECS:
        blob = compress_with(kind, body)
        start = offset
        parts.append(blob)
        offset += len(blob)
        end = offset
        registry.append({
            "id": member_id,
            "kind": kind,
            "body": body,
            "blob": blob,
            "start": start,
            "end": end,
        })
        parts.append(RETENTION)
        offset += len(RETENTION)
    return b"".join(parts), registry


VOLUME, REGISTRY = build_volume()
BY_ID = {item["id"]: item for item in REGISTRY}


class RecordingFile(io.BytesIO):
    """Binary file-like that traces every seek/read range."""

    def __init__(self, data):
        super(RecordingFile, self).__init__(data)
        self.reads = []
        self.seeks = []

    def read(self, size=-1):
        position = self.tell()
        chunk = super(RecordingFile, self).read(size)
        self.reads.append((position, len(chunk)))
        return chunk

    def seek(self, offset, whence=os.SEEK_SET):
        result = super(RecordingFile, self).seek(offset, whence)
        self.seeks.append((offset, whence, result))
        return result


class RecordingCursor(MemberCursor):
    def __init__(self, *args, **kwargs):
        super(RecordingCursor, self).__init__(*args, **kwargs)
        self.seek_log = []

    def seek(self, offset, whence=os.SEEK_SET):
        result = super(RecordingCursor, self).seek(offset, whence)
        self.seek_log.append((offset, whence, result))
        return result


class MemberVolumeShapeTest(unittest.TestCase):
    def test_registry_intervals_are_exact_and_disjoint(self):
        for item in REGISTRY:
            self.assertEqual(VOLUME[item["start"]:item["end"]], item["blob"])
        for previous, current in zip(REGISTRY, REGISTRY[1:]):
            self.assertLess(previous["end"], current["start"])

    def test_each_member_standalone_goes_through_plain_auto(self):
        for item in REGISTRY:
            with self.subTest(member=item["id"]):
                standalone = snappy.extract_member(
                    VOLUME, item["start"], item["end"])
                self.assertEqual(standalone, item["blob"])
                probe = io.BytesIO(standalone)
                decompress = formats.get_decompress_function("auto", probe)
                probe.seek(0)
                output = io.BytesIO()
                decompress(probe, output)
                self.assertEqual(output.getvalue(), item["body"])
                detected, _ = formats.detect_auto_format(
                    io.BytesIO(standalone))
                self.assertEqual(detected, EXPECTED_FORMAT[item["id"]])

    def test_detect_member_format_entry(self):
        for item in REGISTRY:
            with self.subTest(member=item["id"]):
                self.assertEqual(
                    snappy.detect_member_format(
                        VOLUME, item["start"], item["end"]),
                    EXPECTED_FORMAT[item["id"]])


class RequiredInterleavingTest(unittest.TestCase):
    def test_c_detect_pause_b_read_all_then_c_resume(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "combined.snappy")
            with open(path, "wb") as handle:
                handle.write(VOLUME)

            c_item = BY_ID["C"]
            b_item = BY_ID["B"]

            # 1) Open C and run format detection, then pause before body read.
            reader_c = snappy.open_member(
                path, c_item["start"], c_item["end"], member_id="C")
            self.assertEqual(reader_c.detect_format(), "framed")
            self.assertEqual(reader_c.format, "framed")
            # The real ten-byte header probe is the only read so far and the
            # cursor sits immediately after the recognized header.
            self.assertEqual(reader_c.cursor.tell(), 10)
            self.assertEqual(reader_c.cursor.read_log,
                             [(c_item["start"], 10)])
            self.assertEqual([f.kind for f in reader_c.frames],
                             ["stream-header"])

            # 2) Open B, detect and read it to completion.
            receipt_b = snappy.read_member(
                path, b_item["start"], b_item["end"], member_id="B")
            self.assertEqual(receipt_b.format, "raw")
            self.assertEqual(receipt_b.body, BODY_B)
            self.assertEqual(receipt_b.frames[0].kind, "raw-slice")
            self.assertEqual(receipt_b.frames[0].input_range,
                             (b_item["start"], b_item["end"]))
            for offset, length in receipt_b.read_ranges:
                self.assertGreaterEqual(offset, b_item["start"])
                self.assertLessEqual(offset + length, b_item["end"])

            # 3) Resume C from its own detected position; only C is delivered.
            body_c = reader_c.read_all()
            self.assertEqual(body_c, BODY_C)
            receipt_c = reader_c.receipt()
            self.assertEqual(receipt_c.format, "framed")
            self.assertEqual(receipt_c.body, BODY_C)
            self.assertEqual(
                [frame.kind for frame in receipt_c.frames],
                ["stream-header", "framed-chunk"])

            header_frame, chunk_frame = receipt_c.frames
            self.assertEqual(header_frame.input_range,
                             (c_item["start"], c_item["start"] + 10))
            self.assertEqual(
                header_frame.detail["header"],
                b"\xff\x06\x00\x00sNaPpY".hex())
            self.assertIsNone(header_frame.output_range)
            self.assertEqual(chunk_frame.input_range,
                             (c_item["start"] + 10, c_item["end"]))
            self.assertEqual(chunk_frame.output_range, (0, len(BODY_C)))
            self.assertEqual(receipt_c.frame_input_union,
                             (c_item["start"], c_item["end"]))

            # The resume decode's first physical request starts at C+10; the
            # header bytes were consumed by the genuine probe and are only
            # virtually re-injected by StreamDecompressor.
            self.assertEqual(reader_c.cursor.read_log[1],
                             (c_item["start"] + 10, 4))
            for offset, length in reader_c.cursor.read_log:
                self.assertGreaterEqual(offset, c_item["start"])
                self.assertLessEqual(offset + length, c_item["end"])

    def test_interleaving_over_shared_file_like_and_no_physical_reset(self):
        audit = RecordingFile(VOLUME)
        c_item = BY_ID["C"]
        b_item = BY_ID["B"]
        a_item = BY_ID["A"]

        reader_c = snappy.open_member(
            audit, c_item["start"], c_item["end"], member_id="C")
        self.assertEqual(reader_c.detect_format(), "framed")

        reader_b = snappy.open_member(
            audit, b_item["start"], b_item["end"], member_id="B")
        self.assertEqual(reader_b.detect_format(), "raw")
        self.assertEqual(reader_b.read_all(), BODY_B)

        self.assertEqual(reader_c.read_all(), BODY_C)

        # Underlying file receives only absolute seeks inside approved ranges;
        # the whole volume is never seeked back to offset zero.
        for offset, whence, _result in audit.seeks:
            if whence == os.SEEK_SET:
                self.assertGreater(offset, 0)
        for reader, item in ((reader_c, c_item), (reader_b, b_item)):
            for offset, length in reader.cursor.read_log:
                self.assertGreaterEqual(offset, item["start"])
                self.assertLessEqual(offset + length, item["end"])

        # Two independent cursors on the same stream advance separately.
        cursor_a = MemberCursor(audit, a_item["start"], a_item["end"])
        cursor_c = MemberCursor(audit, c_item["start"], c_item["end"])
        first_a = cursor_a.read(3)
        first_c = cursor_c.read(3)
        self.assertEqual(first_a, a_item["blob"][:3])
        self.assertEqual(first_c, c_item["blob"][:3])
        second_a = cursor_a.read(4)
        second_c = cursor_c.read(4)
        self.assertEqual(second_a, a_item["blob"][3:7])
        self.assertEqual(second_c, c_item["blob"][3:7])
        self.assertEqual(cursor_a.tell(), 7)
        self.assertEqual(cursor_c.tell(), 7)
        self.assertEqual(cursor_a.readall(), a_item["blob"][7:])
        self.assertEqual(cursor_c.readall(), c_item["blob"][7:])


class IdenticalSourceAttributionTest(unittest.TestCase):
    def test_shared_compressed_prefix_and_body_keep_own_receipts(self):
        d_item = BY_ID["D"]  # hadoop(X)
        e_item = BY_ID["E"]  # raw(X)
        self.assertEqual(d_item["blob"][8:], e_item["blob"])
        self.assertEqual(d_item["body"], e_item["body"])

        receipt_d = snappy.read_member(
            VOLUME, d_item["start"], d_item["end"], member_id="D")
        receipt_e = snappy.read_member(
            VOLUME, e_item["start"], e_item["end"], member_id="E")

        self.assertEqual(receipt_d.format, "hadoop")
        self.assertEqual(receipt_e.format, "raw")
        self.assertEqual(receipt_d.body, BODY_X)
        self.assertEqual(receipt_e.body, BODY_X)

        block = receipt_d.frames[0]
        self.assertEqual(block.kind, "hadoop-block")
        self.assertEqual(block.input_range, (d_item["start"], d_item["end"]))
        self.assertEqual(block.payload_range,
                         (d_item["start"] + 8, d_item["end"]))
        self.assertEqual(receipt_e.frames[0].input_range,
                         (e_item["start"], e_item["end"]))
        # The shared raw prefix lives at D's payload and at E's own slice;
        # tracing an output offset must return the true respective member.
        self.assertEqual(receipt_d.frame_for_output(10).input_range,
                         (d_item["start"], d_item["end"]))
        self.assertEqual(receipt_e.frame_for_output(10).input_range,
                         (e_item["start"], e_item["end"]))

    def test_byte_identical_twins_are_counted_by_their_own_intervals(self):
        f_item = BY_ID["F"]
        g_item = BY_ID["G"]
        self.assertEqual(f_item["blob"], g_item["blob"])
        self.assertNotEqual(f_item["start"], g_item["start"])

        ledger = snappy.build_ledger(VOLUME, REGISTRY)
        receipts = ledger.read_all()
        by_id = {receipt.member_id: receipt for receipt in receipts}
        self.assertEqual(set(by_id), set(BY_ID))
        for member_id, item in BY_ID.items():
            receipt = by_id[member_id]
            self.assertEqual(receipt.body, item["body"])
            self.assertEqual(receipt.input_range, (item["start"], item["end"]))

        receipt_f = by_id["F"]
        receipt_g = by_id["G"]
        self.assertEqual(receipt_f.frames[0].input_range,
                         (f_item["start"], f_item["end"]))
        self.assertEqual(receipt_g.frames[0].input_range,
                         (g_item["start"], g_item["end"]))
        self.assertEqual(ledger.audit_reads(), [])
        ledger.close()


class HadoopResumeTest(unittest.TestCase):
    def test_probe_may_jump_to_member_end_but_reread_starts_at_head(self):
        a_item = BY_ID["A"]
        cursor = RecordingCursor(
            VOLUME, a_item["start"], a_item["end"], member_id="A")
        reader = MemberReader(cursor=cursor)

        self.assertEqual(reader.detect_format(), "hadoop")
        end_seeks = [entry for entry in cursor.seek_log
                     if entry[1] == os.SEEK_END]
        self.assertTrue(end_seeks, "hadoop probe should seek to member end")
        self.assertEqual(end_seeks[0][2], a_item["end"] - a_item["start"])
        # The auto path resets hadoop/raw probes back to the member head.
        self.assertEqual(cursor.tell(), 0)

        first_chunk = reader.read(37)
        self.assertEqual(len(first_chunk), 37)
        remainder = reader.read_all()
        self.assertEqual(first_chunk + remainder, BODY_A)
        receipt = reader.receipt()
        self.assertEqual(receipt.format, "hadoop")
        self.assertEqual(len(receipt.frames), 1)
        self.assertEqual(receipt.frames[0].kind, "hadoop-block")
        self.assertEqual(receipt.frames[0].input_range,
                         (a_item["start"], a_item["end"]))
        for offset, length in cursor.read_log:
            self.assertGreaterEqual(offset, a_item["start"])
            self.assertLessEqual(offset + length, a_item["end"])

    def test_original_hadoop_stream_function_in_many_small_reads(self):
        a_item = BY_ID["A"]
        cursor = MemberCursor(VOLUME, a_item["start"], a_item["end"])
        decompress = formats.get_decompress_function("auto", cursor)
        self.assertEqual(decompress.__name__, "hadoop_stream_decompress")
        self.assertEqual(cursor.tell(), 0)

        output = io.BytesIO()
        decompress(cursor, output, blocksize=11)
        self.assertEqual(output.getvalue(), BODY_A)
        self.assertGreaterEqual(len(cursor.read_log), 2)
        # First real body read restarts at this member's own header.
        self.assertEqual(cursor.read_log[0][0], a_item["start"])
        for offset, length in cursor.read_log:
            self.assertGreaterEqual(offset, a_item["start"])
            self.assertLessEqual(offset + length, a_item["end"])


class FramedHeaderTest(unittest.TestCase):
    def test_header_is_real_recognized_ten_bytes(self):
        c_item = BY_ID["C"]
        standalone = c_item["blob"]
        self.assertTrue(standalone.startswith(b"\xff\x06\x00\x00sNaPpY"))

        # Directly reproduce the resume condition: probe consumed the header,
        # so the first decode call only sees the post-header chunk; the
        # repo decompressor re-injects the recognized header and still
        # reproduces the body.
        decompressor = snappy.StreamDecompressor()
        chunk = standalone[10:]
        output = decompressor.decompress(chunk)
        output += decompressor.flush()
        self.assertEqual(output, BODY_C)

        receipt = snappy.read_member(
            VOLUME, c_item["start"], c_item["end"], member_id="C")
        header = receipt.frames[0]
        self.assertEqual(header.kind, "stream-header")
        self.assertEqual(
            VOLUME[header.input_start:header.input_end],
            b"\xff\x06\x00\x00sNaPpY")
        self.assertEqual(header.input_end - header.input_start, 10)


class LongVolumeCursorTest(unittest.TestCase):
    def test_long_volume_multiple_cursors_stream_without_member_files(self):
        long_specs = [
            ("H", "hadoop", b"hadoop-long-block-pattern-" * 9000),
            ("R", "raw", os.urandom(262144)),
            ("F", "framing", b"framed-long-pattern-" * 20000),
        ]
        parts = [RETENTION]
        offset = len(RETENTION)
        long_registry = []
        for member_id, kind, body in long_specs:
            blob = compress_with(kind, body)
            start = offset
            parts.append(blob)
            offset += len(blob)
            long_registry.append({
                "id": member_id, "body": body, "start": start, "end": offset})
            parts.append(RETENTION)
            offset += len(RETENTION)
        long_volume = b"".join(parts)

        with tempfile.TemporaryDirectory() as tmpdir:
            volume_path = os.path.join(tmpdir, "long-combined.snappy")
            with open(volume_path, "wb") as handle:
                handle.write(long_volume)
            before = sorted(os.listdir(tmpdir))

            ledger = snappy.build_ledger(volume_path, long_registry)
            readers = {
                item["id"]: ledger.open_member({"id": item["id"],
                                                 "start": item["start"],
                                                 "end": item["end"]})
                for item in long_registry
            }
            for reader in readers.values():
                self.assertIn(reader.detect_format(),
                              ("framed", "hadoop", "raw"))

            served = {member_id: b"" for member_id in readers}
            for _round in range(5):
                for member_id, reader in readers.items():
                    served[member_id] += reader.read(4096)
            for member_id, reader in readers.items():
                served[member_id] += reader.read_all()
                item = next(entry for entry in long_registry
                             if entry["id"] == member_id)
                self.assertEqual(served[member_id], item["body"])
                for offset_read, length in reader.cursor.read_log:
                    self.assertGreaterEqual(offset_read, item["start"])
                    self.assertLessEqual(offset_read + length, item["end"])

            self.assertEqual(ledger.audit_reads(), [])
            ledger.close()
            # The API never materializes per-member files in the volume dir.
            self.assertEqual(sorted(os.listdir(tmpdir)), before)
            self.assertEqual(sorted(os.listdir(tmpdir)),
                             ["long-combined.snappy"])


class CompletenessAndCompatibilityTest(unittest.TestCase):
    def test_truncated_member_is_rejected(self):
        c_item = BY_ID["C"]
        with self.assertRaises((MemberError, snappy.UncompressError)):
            snappy.read_member(
                VOLUME, c_item["start"], c_item["end"] - 7, member_id="C-cut")

    def test_garbage_region_is_not_guessed_as_member(self):
        gap_start = 0
        gap_end = len(RETENTION)
        reader = snappy.open_member(VOLUME, gap_start, gap_end, member_id="gap")
        with self.assertRaises(snappy.UncompressError):
            reader.detect_format()

    def test_invalid_interval_rejected(self):
        with self.assertRaises(ValueError):
            snappy.open_member(VOLUME, 100, 50)
        with self.assertRaises(ValueError):
            snappy.MemberInterval(-1, 10)

    def test_receipt_dict_is_serializable_and_traceable(self):
        receipt = snappy.read_member(VOLUME, BY_ID["C"]["start"],
                                    BY_ID["C"]["end"], member_id="C")
        payload = receipt.to_dict(include_body=False)
        encoded = json.dumps(payload)
        self.assertIn('"format": "framed"', encoded)
        self.assertEqual(
            [frame["kind"] for frame in payload["frames"]],
            ["stream-header", "framed-chunk"])
        self.assertIsNotNone(receipt.trace_output(5, 12))
        self.assertEqual(receipt.trace_output(5, 12)[0].kind, "framed-chunk")

    def test_read_members_helper_with_shared_source(self):
        receipts = snappy.read_members(VOLUME, [
            {"id": "A", "start": BY_ID["A"]["start"], "end": BY_ID["A"]["end"]},
            (BY_ID["B"]["start"], BY_ID["B"]["end"]),
            ("C", BY_ID["C"]["start"], BY_ID["C"]["end"]),
        ])
        self.assertEqual([receipt.format for receipt in receipts],
                         ["hadoop", "raw", "framed"])
        self.assertEqual([receipt.body for receipt in receipts],
                         [BODY_A, BODY_B, BODY_C])

    def test_explicit_format_reads_still_work_on_member_cursor(self):
        a_item = BY_ID["A"]
        cursor = MemberCursor(VOLUME, a_item["start"], a_item["end"])
        decompress = formats.get_decompress_function("hadoop", cursor)
        output = io.BytesIO()
        decompress(cursor, output)
        self.assertEqual(output.getvalue(), BODY_A)

        b_item = BY_ID["B"]
        cursor_b = MemberCursor(VOLUME, b_item["start"], b_item["end"])
        decompress_b = formats.get_decompress_function("raw", cursor_b)
        output_b = io.BytesIO()
        decompress_b(cursor_b, output_b)
        self.assertEqual(output_b.getvalue(), BODY_B)


if __name__ == "__main__":
    unittest.main(verbosity=2)
