import os

import pytest

from kafka.log.offline import (
    BatchIndexEntry, OfflineLogSegment, UnconfirmedSpan, scan_segment,
    sequence_at, trim_log_segment,
)
from kafka.record.default_records import DefaultRecordBatchBuilder
from kafka.record.legacy_records import LegacyRecordBatchBuilder
from kafka.record.memory_records import MemoryRecords, MemoryRecordsBuilder


def _v2_batch(base_offset, count, compression=0, timestamp_type=0,
              producer_id=-1, producer_epoch=-1, base_sequence=-1,
              value_size=1, headers=None, extra_offsets=0):
    builder = DefaultRecordBatchBuilder(
        magic=2, compression_type=compression, is_transactional=0,
        producer_id=producer_id, producer_epoch=producer_epoch,
        base_sequence=base_sequence, batch_size=16 * 1024 * 1024,
        base_offset=base_offset, timestamp_type=timestamp_type)
    for i in range(count):
        builder.append(
            i + extra_offsets,
            1_500_000_000_000 + i,
            b"key-%d" % i,
            b"v" * value_size,
            headers or [])
    return bytes(builder.build())


def _legacy_batch(wrapper_offset, inner_offset, count, magic=1, compression=1):
    builder = LegacyRecordBatchBuilder(
        magic=magic, compression_type=compression, batch_size=16 * 1024 * 1024)
    for i in range(count):
        builder.append(inner_offset + i, 1_500_000_000_000 + i,
                       b"key-%d" % i, b"value-%d" % i)
    buf = bytearray(builder.build())
    if magic > 0 and wrapper_offset is not None:
        import struct
        struct.pack_into(">q", buf, 0, wrapper_offset)
    return bytes(buf)


def _write(path, *parts):
    with open(path, "wb") as f:
        for part in parts:
            f.write(part)
    return path


def test_sequence_wraps_at_max_int():
    assert sequence_at(-1, 0) is None
    assert sequence_at(2147483646, 0) == 2147483646
    assert sequence_at(2147483646, 1) == 2147483647
    assert sequence_at(2147483646, 2) == 0
    assert sequence_at(2147483640, 100) == (2147483640 + 100) % (2147483647 + 1)


def test_scan_segment_is_sparse(tmp_path):
    path = str(tmp_path / "00000000000000000000.log")
    with open(path, "wb") as f:
        for i in range(200):
            f.write(_v2_batch(i * 100, 100, value_size=128))
    index = scan_segment(path, use_cache=False)
    assert index.count == 200
    assert index.first_offset == 0
    assert index.last_offset == 19999
    # One checkpoint per ~1 MiB, not one per batch.
    assert len(index.checkpoints) < 30
    assert index.unparsed_tail == 0


def test_read_range_only_decodes_overlapping_batches(tmp_path):
    path = str(tmp_path / "00000000000000000000.log")
    with open(path, "wb") as f:
        for i in range(20):
            f.write(_v2_batch(i * 10, 10, compression=0))
    reader = OfflineLogSegment(path)
    records = reader.read_range(105, 110)
    assert [r.offset for r in records] == list(range(105, 110))
    assert reader.batches_decoded == 1
    # Only batch headers plus the two overlapping batches were read.
    assert reader.bytes_read < os.path.getsize(path)


def test_reopened_offsets_and_timestamps_match_source(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(100, 20, timestamp_type=1, value_size=200))
    source = OfflineLogSegment(path).read_range(0, 10 ** 6, verify=True)
    assert [r.offset for r in source] == list(range(100, 120))
    assert all(r.timestamp_type == 1 for r in source)
    # LOG_APPEND_TIME batches report the batch max timestamp, not a delta.
    assert source[0].timestamp == source[-1].timestamp
    assert len({r.timestamp for r in source}) == 1


def test_header_order_and_duplicate_keys_are_preserved(tmp_path):
    path = str(tmp_path / "source.log")
    headers = [("dup", b"first"), ("empty", b""), ("dup", None),
               ("missing", None), ("dup", b"last")]
    _write(path, _v2_batch(0, 1, headers=headers))
    record = OfflineLogSegment(path).read_range(0, 1)[0]
    assert record.headers == headers


def test_trim_is_written_as_native_batches_and_reopens(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path,
           _v2_batch(0, 10, compression=0, value_size=256),
           _v2_batch(10, 10, compression=1, value_size=256),
           _v2_batch(20, 10, compression=0, value_size=256))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 8, 22)
    assert result.verified, result
    assert not result.unconfirmed
    assert [r.offset for r in result.reopened_records] == list(range(8, 22))
    trimmed = OfflineLogSegment(str(tmp_path / "trimmed.log"))
    for batch in trimmed.index.batches:
        assert batch.magic == 2
    # The middle batch is fully covered and copied byte for byte, so it keeps
    # the native gzip payload and CRC.
    copied = [b for b in result.batches if b.copied]
    assert len(copied) == 1
    assert copied[0].compression_type == DefaultRecordBatchBuilder.CODEC_GZIP
    assert result.reencoded_batches == 2


def test_trim_never_exposes_unverified_source(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(0, 5), _v2_batch(5, 5))
    # Flip a payload byte in the second batch's CRC-protected region.
    with open(path, "r+b") as f:
        f.seek(len(_v2_batch(0, 5)) + 30)
        f.write(b"\xff")
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 0, 10)
    assert not result.verified
    assert any("CRC" in span.reason for span in result.unconfirmed)
    assert all(r.offset < 5 for r in result.records)
    reader = OfflineLogSegment(str(tmp_path / "trimmed.log"))
    assert [r.offset for r in reader.read_range(0, 100)] == list(range(5))


def test_out_of_bounds_request_reports_unconfirmed_boundaries(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(100, 10), _v2_batch(110, 10))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 95, 125)
    assert [r.offset for r in result.records] == list(range(100, 120))
    reasons = {(s.start_offset, s.end_offset) for s in result.unconfirmed}
    assert reasons == {(95, 100), (120, 125)}
    assert not result.verified


def test_compaction_holes_are_not_reported_as_unconfirmed(tmp_path):
    path = str(tmp_path / "source.log")
    # Batch covers 0..9 but two records were compacted away (offsets 3 and 8).
    builder = DefaultRecordBatchBuilder(
        magic=2, compression_type=0, is_transactional=0,
        producer_id=-1, producer_epoch=-1, base_sequence=-1,
        batch_size=1 << 20, base_offset=0)
    for i in [0, 1, 2, 4, 5, 6, 7, 9]:
        builder.append(i, 1_500_000_000_000 + i, b"k", b"v", [])
    _write(path, bytes(builder.build()))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 0, 10)
    assert [r.offset for r in result.records] == [0, 1, 2, 4, 5, 6, 7, 9]
    assert not result.unconfirmed
    assert result.verified


def test_missing_credential_span_is_reported(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(0, 5), b"\x00" * 3)
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 0, 8)
    assert result.unconfirmed
    span = result.unconfirmed[0]
    assert span.end_offset == 8
    assert "credential" in span.reason


def test_range_cache_makes_sliding_windows_fast(tmp_path):
    path = str(tmp_path / "source.log")
    with open(path, "wb") as f:
        for i in range(50):
            f.write(_v2_batch(i * 10, 10, value_size=64))
    reader = OfflineLogSegment(path)
    first = reader.read_range(200, 210)
    assert [r.offset for r in first] == list(range(200, 210))
    reads_after_first = reader.bytes_read
    hits_after_first = reader.cache_hits
    # Fully inside the cached window: no new batch bytes are read.
    inside = reader.read_range(202, 208)
    assert [r.offset for r in inside] == list(range(202, 208))
    assert reader.bytes_read == reads_after_first
    assert [r.offset for r in reader.read_range(205, 208)] == [205, 206, 207]
    assert reader.bytes_read == reads_after_first
    # Sliding forward by one batch boundary: one extra batch is decoded,
    # never the whole segment.
    second = reader.read_range(205, 215)
    assert [r.offset for r in second] == list(range(205, 215))
    assert reader.bytes_read < os.path.getsize(path)


def test_legacy_compressed_offsets_are_absolute_on_reopen(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _legacy_batch(49, 0, 50))
    records = OfflineLogSegment(path).read_range(0, 100)
    # The wrapper offset is the last absolute inner offset (49) and the inner
    # offsets are relative (0..49), so the base is 0.
    assert [r.offset for r in records] == list(range(0, 50))
    assert [r.timestamp for r in records] == [
        1_500_000_000_000 + i for i in range(50)]


def test_nonstandard_legacy_wrapper_is_reencoded_not_copied(tmp_path):
    import struct
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(0, 10), _legacy_batch(0, 0, 10), _v2_batch(20, 10))
    # The legacy wrapper declares offset 0 and its inner payload is relative
    # (0..9); the preceding batch establishes the real base (10).  A verbatim
    # copy would reopen at 0..9, so it must be re-encoded.
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 10, 20)
    assert result.verified, result
    assert result.copied_batches == 0
    assert [r.offset for r in result.reopened_records] == list(range(10, 20))


def test_legacy_standard_relative_batches_trim_cleanly(tmp_path):
    import struct
    path = str(tmp_path / "source.log")

    def legacy(inner, count):
        builder = LegacyRecordBatchBuilder(
            magic=1, compression_type=1, batch_size=1 << 20)
        for i in range(count):
            builder.append(inner + i, 1_500_000_000_000 + i, b"k", b"v")
        buf = bytearray(builder.build())
        struct.pack_into(">q", buf, 0, inner + count - 1)
        return bytes(buf)

    _write(path, legacy(0, 10), legacy(10, 10))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 3, 17)
    assert result.verified, result
    assert not result.unconfirmed
    assert [r.offset for r in result.reopened_records] == list(range(3, 17))


def test_legacy_boundary_trim_preserves_offsets(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _legacy_batch(49, 0, 50))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 20, 30)
    assert result.verified, result
    assert [r.offset for r in result.reopened_records] == list(range(20, 30))
    assert result.reopened_records[0].timestamp == 1_500_000_000_020


def test_producer_sequence_wrap_survives_trim(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(
        100, 10, producer_id=42, producer_epoch=3, base_sequence=2147483645))
    reader = OfflineLogSegment(path)
    records = reader.read_range(100, 110)
    assert [r.sequence for r in records] == [
        2147483645, 2147483646, 2147483647, 0, 1, 2, 3, 4, 5, 6]
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 102, 106)
    assert result.verified, result
    assert result.reopened_sequences == [2147483647, 0, 1, 2]


def test_boundary_crossing_two_batches_only_exposes_in_range_records(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(0, 10, compression=1), _v2_batch(10, 10, compression=1))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 7, 13)
    assert result.verified, result
    assert not result.unconfirmed
    assert [r.offset for r in result.records] == list(range(7, 13))
    assert [r.offset for r in result.reopened_records] == list(range(7, 13))
    assert result.reencoded_batches == 2
    for record in result.records:
        assert record.source_verified
        assert record.source_crc is not None
        assert record.output_batch_crc is not None


def test_verify_range_reports_bad_record_offsets(tmp_path):
    path = str(tmp_path / "source.log")
    _write(path, _v2_batch(0, 3), _v2_batch(3, 3))
    reader = OfflineLogSegment(path)
    count, bad, errors = reader.verify_range(0, 6)
    assert count == 6
    assert bad == []
    assert errors == []
    # Corrupt the payload, then verify with a fresh index (mtime/size changed).
    with open(path, "r+b") as f:
        f.seek(30)
        f.write(b"\xff")
    reader = OfflineLogSegment(path, use_index_cache=False)
    count, bad, errors = reader.verify_range(0, 6)
    assert errors
    assert count == 3  # second batch is corrupt, first batch is still good


def test_unconfirmable_batch_without_original_credential_is_reported(tmp_path):
    path = str(tmp_path / "source.log")
    second = _v2_batch(5, 5)
    _write(path, _v2_batch(0, 5), second)
    # Corrupt the second batch's CRC-protected payload; its records cannot be
    # confirmed even when trimming is asked not to verify.
    with open(path, "r+b") as f:
        f.seek(len(_v2_batch(0, 5)) + 40)
        f.write(b"\xff")
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 0, 10,
                              verify=False)
    assert result.unconfirmed
    assert any("CRC" in s.reason for s in result.unconfirmed)
    # Unconfirmed records are not written out, and the unverified output is
    # never reported as verified.
    assert [r.offset for r in result.records] == list(range(5))
    assert not result.verified


def test_legacy_compressed_context_recovers_absolute_offsets(tmp_path):
    import struct
    path = str(tmp_path / "source.log")
    # Three legacy compressed batches whose wrapper offset cannot express an
    # absolute base (all 0).  The inner payload is relative (0..9).  The index
    # must recover the true base from the preceding batch, not read 0..9.
    def legacy(inner, count):
        builder = LegacyRecordBatchBuilder(
            magic=1, compression_type=1, batch_size=1 << 20)
        for i in range(count):
            builder.append(inner + i, 1_500_000_000_000 + i, b"k", b"v")
        buf = bytearray(builder.build())
        struct.pack_into(">q", buf, 0, inner + count - 1)
        return bytes(buf)
    _write(path, legacy(0, 10), legacy(10, 10), _v2_batch(20, 10))
    reader = OfflineLogSegment(path)
    assert [r.offset for r in reader.read_range(12, 18)] == list(range(12, 18))
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 12, 18)
    assert result.verified, result
    assert [r.offset for r in result.reopened_records] == list(range(12, 18))


def test_trimmed_segment_opens_with_plain_kafka_reader(tmp_path):
    path = str(tmp_path / "source.log")
    source_batches = [
        _v2_batch(0, 10, compression=0, timestamp_type=0, value_size=200),
        _v2_batch(10, 10, compression=0, timestamp_type=1, value_size=200),
    ]
    _write(path, *source_batches)
    result = trim_log_segment(path, str(tmp_path / "trimmed.log"), 5, 15)
    assert result.verified
    with open(str(tmp_path / "trimmed.log"), "rb") as f:
        records = MemoryRecords(f.read())
    got = []
    while records.has_next():
        batch = records.next_batch()
        assert batch.validate_crc()
        got.extend((r.offset, r.timestamp, r.timestamp_type, r.headers)
                   for r in batch)
    expected = [(r.offset, r.timestamp, r.timestamp_type, r.headers)
                for r in result.records]
    assert got == expected


def test_legacy_log_append_time_trim_keeps_wrapper_timestamp(tmp_path):
    from kafka.record.util import calc_crc32
    # Build a magic-1 compressed batch with LOG_APPEND_TIME and wrapper ts 5555.
    builder = LegacyRecordBatchBuilder(
        magic=1, compression_type=1, batch_size=1 << 20)
    for i in range(10):
        builder.append(i, 1000 + i, b"k", b"v")
    buf = bytearray(builder.build())
    buf[17] |= 0x08
    import struct
    struct.pack_into(">q", buf, 18, 5555)
    struct.pack_into(">I", buf, 12, calc_crc32(memoryview(buf)[16:]))
    struct.pack_into(">q", buf, 0, 9)
    _write(str(tmp_path / "source.log"), bytes(buf))
    result = trim_log_segment(
        str(tmp_path / "source.log"), str(tmp_path / "trimmed.log"), 3, 8)
    assert result.verified, result
    assert [(r.offset, r.timestamp, r.timestamp_type)
            for r in result.reopened_records] == [
                (o, 5555, 1) for o in range(3, 8)]


def test_batch_index_entry_reports_timestamp_type():
    entry = BatchIndexEntry(
        position=0, size=10, magic=2, base_offset=0, last_offset=0,
        crc=0, attributes=0x08, compression_type=0, timestamp_type=1)
    assert entry.timestamp_type == 1
    assert entry.compression_name == "none"
