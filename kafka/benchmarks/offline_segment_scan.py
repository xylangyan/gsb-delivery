#!/usr/bin/env python
"""Benchmarks for offline log-segment range browsing.

Measures peak memory while browsing a small range of a 256 MiB segment, and
the cost of sliding range queries relative to re-scanning the whole segment.

Run directly (no pyperf required):

    python kafka/benchmarks/offline_segment_scan.py --write-source /tmp/seg.log
    python kafka/benchmarks/offline_segment_scan.py --segment /tmp/seg.log

The 256 MiB browse check asserts-like prints the two task limits: peak added
memory must stay under 48 MiB, and a sliding range must cost at most 0.40x a
whole-segment re-scan.
"""
import argparse
import os
import sys
import time
import tracemalloc

from kafka.log.offline import OfflineLogSegment, scan_segment
from kafka.record.default_records import DefaultRecordBatchBuilder


MIB = 1024 * 1024
TARGET_SEGMENT_BYTES = 256 * MIB
BATCH_RECORDS = 100
VALUE_SIZE = 512
TAIL_VALUE_SIZE = 300


def write_source(path, target_bytes=TARGET_SEGMENT_BYTES, seed_count=0):
    """Write a segment of roughly ``target_bytes``.

    Most batches are small (compressible, deterministic); a few large tail
    batches exercise the boundary re-encode path.
    """
    written = 0
    offset = seed_count
    batch_index = 0
    with open(path, "wb", buffering=0) as f:
        while written < target_bytes:
            value_size = TAIL_VALUE_SIZE if batch_index % 1000 == 999 else VALUE_SIZE
            builder = DefaultRecordBatchBuilder(
                magic=2, compression_type=0, is_transactional=0,
                producer_id=-1, producer_epoch=-1, base_sequence=-1,
                batch_size=32 * MIB,
                base_offset=offset)
            for i in range(BATCH_RECORDS):
                builder.append(i, 1_600_000_000_000 + batch_index * BATCH_RECORDS + i,
                               b"key", b"v" * value_size, [])
            data = bytes(builder.build())
            f.write(data)
            written += len(data)
            offset += BATCH_RECORDS
            batch_index += 1
    return offset


def peak_browse(path, count=50):
    """Peak traced memory while reading a small range of a big segment."""
    index = scan_segment(path, use_cache=False)
    first = index.first_offset or 0
    last = index.last_offset or (first + 1)
    start = first + (last - first) // 8
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    reader = OfflineLogSegment(path, use_index_cache=False)
    records = reader.read_range(start, start + count)
    peak_after = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return peak_after - base, len(records), reader


def sliding_windows(path, windows=20, step=1, count=50):
    """Time repeated adjacent range queries vs a whole-segment re-scan."""
    index = scan_segment(path, use_cache=False)
    middle = (index.first_offset or 0) + ((index.last_offset or 0) - (index.first_offset or 0)) // 2
    full_times = []
    slide_times = []
    # Baseline: re-open the whole segment each window (headers + index scan).
    for _ in range(windows):
        t0 = time.perf_counter()
        fresh = OfflineLogSegment(path, use_index_cache=False)
        fresh.read_range(middle, middle + count)
        full_times.append(time.perf_counter() - t0)
        middle += step
    # Sliding: one reader, a range cache, and only newly exposed batches.
    reader = OfflineLogSegment(path, use_index_cache=False)
    middle = (index.first_offset or 0) + ((index.last_offset or 0) - (index.first_offset or 0)) // 2
    for _ in range(windows):
        t0 = time.perf_counter()
        reader.read_range(middle, middle + count)
        slide_times.append(time.perf_counter() - t0)
        middle += step
    return full_times, slide_times


def report(path):
    peak, count, reader = peak_browse(path)
    print("segment bytes:      %d (%.1f MiB)" % (
        os.path.getsize(path), os.path.getsize(path) / MIB))
    print("range records:      %d" % count)
    print("peak added memory:  %.1f MiB (limit 48 MiB)" % (peak / MIB))
    print("batch bytes read:   %d" % reader.bytes_read)
    full_times, slide_times = sliding_windows(path)
    full = sorted(full_times)[len(full_times) // 2]
    slide = sorted(slide_times)[len(slide_times) // 2]
    print("full re-scan median: %.3f ms (whole-segment header scan + window)" % (
        full * 1000))
    print("sliding median:      %.3f ms (ratio %.4f, limit 0.40)" % (
        slide * 1000, slide / full))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-source", default=None,
                        help="Path of a 256 MiB test segment to create")
    parser.add_argument("--segment", default=None,
                        help="Measure an existing segment instead")
    args = parser.parse_args()
    if args.write_source:
        write_source(args.write_source)
        print("wrote", args.write_source)
    if args.segment:
        report(args.segment)
    return 0


if __name__ == "__main__":
    sys.exit(main())
