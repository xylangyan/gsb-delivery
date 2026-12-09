"""Read, index and trim Kafka log segments without a broker.

A Kafka log segment is a sequence of record batches.  Browsing a small offset
range must not materialize the whole segment: this module keeps a sparse byte
checkpoint index built from batch headers only, decodes only the batches that
overlap the requested offsets, and can re-emit a range as a legal segment that
the normal Kafka reader (``MemoryRecords`` / ``DefaultRecordBatch`` /
``LegacyRecordBatch``) can open again.

Compressed batches fully covered by a range are copied byte for byte, preserving
their native codec and CRC.  Batches cut by a range boundary are decoded,
filtered and re-encoded with the same magic, codec, transactional and
timestamp-type attributes, and with absolute base offsets taken from the source
records.  Every emitted record carries the source batch credential (CRC) and
whether that credential was verified.
"""
import bisect
import collections
import os
import struct
import threading

from kafka.record.default_records import (
    DefaultRecordBase, DefaultRecordBatch, DefaultRecordBatchBuilder,
)
from kafka.record.legacy_records import (
    LegacyRecordBase, LegacyRecordBatchBuilder,
)
from kafka.record.memory_records import MemoryRecords


LOG_OVERHEAD = struct.calcsize(">qi")
LENGTH_OFFSET = struct.calcsize(">q")
MAGIC_OFFSET = struct.calcsize(">qii")
V2_HEADER_STRUCT = DefaultRecordBatch.HEADER_STRUCT
V2_HEADER_SIZE = V2_HEADER_STRUCT.size
LEGACY_V0_HEADER = struct.Struct(">q i I b b")
LEGACY_V1_HEADER = struct.Struct(">q i I b b q")
MAX_HEADER_SIZE = max(V2_HEADER_SIZE, LEGACY_V1_HEADER.size)

MAX_SEQUENCE = DefaultRecordBase.MAX_INT
SEQUENCE_SPAN = MAX_SEQUENCE + 1

# One sparse checkpoint per this many bytes of segment file.  A 1 GiB segment
# therefore needs only ~1024 checkpoints, independent of batch count.  With tiny
# batches this bounds worst-case header reads per range to the batches in ~1 MiB
# plus the offset window itself.
CHECKPOINT_INTERVAL = 1024 * 1024

_CODECS = {
    DefaultRecordBase.CODEC_NONE: "none",
    DefaultRecordBase.CODEC_GZIP: "gzip",
    DefaultRecordBase.CODEC_SNAPPY: "snappy",
    DefaultRecordBase.CODEC_LZ4: "lz4",
    DefaultRecordBase.CODEC_ZSTD: "zstd",
}


def sequence_at(base_sequence, offset_delta):
    """Sequence number at an offset delta, wrapping at Kafka's max int."""
    if base_sequence is None or base_sequence == -1:
        return None
    return (base_sequence + offset_delta) % SEQUENCE_SPAN


class BatchIndexEntry:
    """Header-level metadata for one batch in a segment."""

    __slots__ = (
        "position", "size", "magic", "base_offset", "last_offset",
        "first_offset", "row_count", "crc", "attributes", "compression_type",
        "timestamp_type", "first_timestamp", "max_timestamp", "timestamp",
        "producer_id", "producer_epoch", "base_sequence", "last_sequence",
        "partition_leader_epoch", "is_transactional", "is_control_batch",
        "resolved", "offset_correction",
    )

    def __init__(self, position, size, magic, base_offset, last_offset,
                 crc, attributes, compression_type, timestamp_type,
                 first_timestamp=None, max_timestamp=None, timestamp=None,
                 producer_id=-1, producer_epoch=-1, base_sequence=-1,
                 partition_leader_epoch=-1, row_count=None, first_offset=None,
                 is_transactional=False, is_control_batch=False):
        self.position = position
        self.size = size
        self.magic = magic
        self.base_offset = base_offset
        self.last_offset = last_offset
        self.first_offset = first_offset
        self.row_count = row_count
        self.crc = crc
        self.attributes = attributes
        self.compression_type = compression_type
        self.timestamp_type = timestamp_type
        self.first_timestamp = first_timestamp
        self.max_timestamp = max_timestamp
        self.timestamp = timestamp
        self.producer_id = producer_id
        self.producer_epoch = producer_epoch
        self.base_sequence = base_sequence
        self.last_sequence = (
            sequence_at(base_sequence, last_offset - base_offset)
            if base_sequence not in (None, -1) else -1)
        self.partition_leader_epoch = partition_leader_epoch
        self.is_transactional = is_transactional
        self.is_control_batch = is_control_batch
        self.resolved = first_offset is not None and row_count is not None
        # Applied to legacy compressed records whose wrapper offset cannot
        # express the true absolute base (normally 0).
        self.offset_correction = 0

    @property
    def compression_name(self):
        return _CODECS.get(self.compression_type, str(self.compression_type))

    def overlaps(self, start_offset, end_offset):
        if self.first_offset is None or self.row_count is None:
            # Unresolved compressed legacy batch: its inner span is only known
            # after decoding, so it must always be considered a candidate.
            return True
        if end_offset is None:
            return self.last_offset >= start_offset
        return self.first_offset < end_offset and self.last_offset >= start_offset

    def __repr__(self):
        return (
            "BatchIndexEntry(magic={}, position={}, base_offset={}, "
            "last_offset={}, size={}, compression={}, timestamp_type={})"
            .format(self.magic, self.position, self.base_offset,
                    self.last_offset, self.size, self.compression_name,
                    self.timestamp_type))


class BatchCredential:
    """The source batch identity used to confirm emitted records."""

    __slots__ = ("position", "magic", "base_offset", "last_offset", "size",
                 "crc", "verified")

    def __init__(self, entry, verified):
        self.position = entry.position
        self.magic = entry.magic
        self.base_offset = entry.base_offset
        self.last_offset = entry.last_offset
        self.size = entry.size
        self.crc = entry.crc
        self.verified = verified

    def as_dict(self):
        return {
            "position": self.position,
            "magic": self.magic,
            "base_offset": self.base_offset,
            "last_offset": self.last_offset,
            "size": self.size,
            "crc": self.crc,
            "verified": self.verified,
        }

    def __repr__(self):
        return ("BatchCredential(magic={}, base_offset={}, last_offset={}, "
                "crc={}, verified={})".format(
                    self.magic, self.base_offset, self.last_offset,
                    self.crc, self.verified))


class SegmentRecord(collections.namedtuple(
        "SegmentRecord",
        ["offset", "timestamp", "timestamp_type", "key", "value", "headers",
         "sequence", "checksum", "verified", "source_position",
         "source_batch_offset", "source_crc"])):
    """A record read from a segment, with its source batch provenance."""

    __slots__ = ()

    def as_dict(self):
        return {
            "offset": self.offset,
            "timestamp": self.timestamp,
            "timestamp_type": self.timestamp_type,
            "key": self.key,
            "value": self.value,
            "headers": list(self.headers),
            "sequence": self.sequence,
            "checksum": self.checksum,
            "verified": self.verified,
            "source_position": self.source_position,
            "source_batch_offset": self.source_batch_offset,
            "source_crc": self.source_crc,
        }

    __hash__ = None


class UnconfirmedSpan:
    """A requested offset span that the source segment could not confirm."""

    __slots__ = ("start_offset", "end_offset", "reason", "source_position",
                 "source_crc")

    def __init__(self, start_offset, end_offset, reason,
                 source_position=None, source_crc=None):
        self.start_offset = start_offset
        self.end_offset = end_offset
        self.reason = reason
        self.source_position = source_position
        self.source_crc = source_crc

    def as_dict(self):
        return {
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "reason": self.reason,
            "source_position": self.source_position,
            "source_crc": self.source_crc,
        }

    def __repr__(self):
        return ("UnconfirmedSpan(start_offset={}, end_offset={}, reason={!r})"
                .format(self.start_offset, self.end_offset, self.reason))


class _Checkpoint:
    __slots__ = ("position", "first_offset", "last_offset")

    def __init__(self, position, first_offset, last_offset):
        self.position = position
        self.first_offset = first_offset
        self.last_offset = last_offset

    def __repr__(self):
        return ("_Checkpoint(position={}, first_offset={}, last_offset={})"
                .format(self.position, self.first_offset, self.last_offset))


class SegmentIndex:
    """Sparse header-level index for one log segment file.

    Only byte checkpoints, the segment offset bounds and a small dict of
    resolved compressed-batch metadata are retained.  Batch entries are built
    on demand for the byte window that can overlap a requested offset range.
    """

    CHECKPOINT_INTERVAL = CHECKPOINT_INTERVAL

    __slots__ = ("path", "size", "mtime_ns", "checkpoints", "_checkpoint_offsets",
                 "count", "_first_offset", "_last_offset", "unparsed_tail",
                 "unparsed_tail_position", "_resolved", "_lock",
                 "header_reads", "_entries", "_entry_cache_limit")

    def __init__(self, path):
        self.path = path
        self.size = 0
        self.mtime_ns = 0
        self.checkpoints = []
        self._checkpoint_offsets = []
        self.count = 0
        self._first_offset = None
        self._last_offset = None
        self.unparsed_tail = 0
        self.unparsed_tail_position = None
        self._resolved = collections.OrderedDict()
        self._lock = threading.RLock()
        self.header_reads = 0
        # Small bounded cache of recently parsed batch entries.  Bounded so a
        # huge segment with tiny batches cannot blow the memory budget.
        self._entries = collections.OrderedDict()
        self._entry_cache_limit = 4096

    @property
    def first_offset(self):
        return self._first_offset

    @property
    def last_offset(self):
        return self._last_offset

    def _add_checkpoint(self, checkpoint):
        if (self.checkpoints and
                checkpoint.position - self.checkpoints[-1].position
                < self.CHECKPOINT_INTERVAL):
            # Effective checkpoints are at least CHECKPOINT_INTERVAL bytes
            # apart.  Keeping this invariant regardless of batch size avoids
            # one checkpoint per tiny batch on a huge segment.
            return
        self.checkpoints.append(checkpoint)
        self._checkpoint_offsets.append(checkpoint.last_offset)

    def _read_header(self, f, pos, remaining):
        f.seek(pos)
        data = f.read(min(MAX_HEADER_SIZE, remaining))
        self.header_reads += 1
        return data

    def _parse_header(self, pos, data, remaining):
        if len(data) < MAGIC_OFFSET + 1:
            return None, "short batch header"
        length = struct.unpack_from(">i", data, LENGTH_OFFSET)[0]
        if length <= 0:
            return None, "invalid batch length {}".format(length)
        batch_size = LOG_OVERHEAD + length
        if batch_size > remaining:
            return None, "truncated batch ({} bytes needed, {} available)".format(
                batch_size, remaining)
        magic = struct.unpack_from(">b", data, MAGIC_OFFSET)[0]
        if magic in (0, 1):
            if len(data) < LEGACY_V1_HEADER.size and magic == 1:
                return None, "short legacy v1 batch header"
            return self._legacy_entry(pos, batch_size, magic, data), None
        if magic == 2:
            if len(data) < V2_HEADER_SIZE:
                return None, "short v2 batch header"
            return self._v2_entry(pos, batch_size, data), None
        return None, "unsupported magic {}".format(magic)

    def scan(self):
        with open(self.path, "rb") as f:
            stat = os.fstat(f.fileno())
            self.size = stat.st_size
            self.mtime_ns = stat.st_mtime_ns
            total = self.size
            pos = 0
            previous_last = None
            last_legacy = None
            while pos < total:
                remaining = total - pos
                if remaining < MAGIC_OFFSET + 1:
                    self.unparsed_tail = remaining
                    self.unparsed_tail_position = pos
                    break
                data = self._read_header(f, pos, remaining)
                entry, error = self._parse_header(pos, data, remaining)
                if entry is None:
                    self.unparsed_tail = remaining
                    self.unparsed_tail_position = pos
                    break
                if entry.row_count == 0:
                    # Zero-record v2 batch: legal, carries no offsets.  Keep
                    # walking but do not checkpoint or expose it as a candidate.
                    self.count += 1
                    pos += entry.size
                    continue
                if (entry.magic in (0, 1) and entry.compression_type
                        and entry.first_offset is None):
                    # Legacy compressed wrappers carry only the last absolute
                    # offset, and nonstandard wrappers can understate it.  When
                    # the wrapper is consistent with the preceding batch, use a
                    # provisional span (decoded offsets still gate the output);
                    # otherwise decode it now to recover the true absolute span.
                    if (previous_last is not None
                            and entry.last_offset > previous_last
                            and self._first_offset is not None):
                        entry.first_offset = previous_last + 1
                        entry.row_count = max(entry.last_offset - entry.first_offset + 1, 1)
                        last_legacy = entry
                    else:
                        self._resolve_compressed_legacy(f, entry, previous_last)
                self._add_checkpoint(
                    _Checkpoint(pos, entry.first_offset, entry.last_offset))
                if self._first_offset is None and entry.first_offset is not None:
                    self._first_offset = entry.first_offset
                if entry.last_offset is not None:
                    if entry.magic in (0, 1) and entry.compression_type \
                            and entry.first_offset is not None \
                            and entry.row_count is not None:
                        entry.last_offset = entry.first_offset + entry.row_count - 1
                    if self._last_offset is None or entry.last_offset > self._last_offset:
                        self._last_offset = entry.last_offset
                previous_last = entry.last_offset
                self.count += 1
                pos += entry.size
            if last_legacy is not None:
                # The last wrapper may understate its true last offset; decode
                # it once so segment bounds and open-ended ranges are exact.
                self._resolve_compressed_legacy(
                    f, last_legacy,
                    last_legacy.first_offset - 1 if last_legacy.first_offset else None)
        return self

    def _resolve_compressed_legacy(self, f, entry, previous_last=None):
        try:
            f.seek(entry.position)
            data = f.read(entry.size)
            batch = MemoryRecords(data).next_batch()
            reported = [record.offset for record in batch]
            entry.row_count = len(reported)
        except Exception:
            return None
        if not reported:
            return None
        inner_first = reported[0]
        inner_last = reported[-1]
        wrapper_offset = entry.base_offset
        if entry.magic == 0:
            # Magic 0 has no timestamp and the Kafka reader never applies a
            # wrapper-derived base; keep the decoded offsets exactly as read.
            correction = 0
            first_offset = inner_first
        else:
            # Magic 1+ stores relative inner offsets.  The Kafka reader derives
            # the base from the wrapper offset only when that yields a
            # non-negative correction; otherwise it leaves the inner offsets
            # untouched.  Recover a missing base from the segment context when
            # the payload is clearly relative (starts at 0) but the wrapper
            # cannot express it.
            native_base = wrapper_offset - inner_last
            if native_base < 0:
                native_base = 0
            base = native_base
            if (base == 0 and inner_first == 0 and previous_last is not None
                    and previous_last + 1 > inner_last):
                base = previous_last + 1
            correction = base - native_base
            first_offset = inner_first + native_base
        entry.offset_correction = correction
        first_offset += correction
        last_offset = first_offset + (inner_last - inner_first)
        entry.first_offset = first_offset
        entry.last_offset = last_offset
        entry.row_count = len(reported)
        entry.resolved = True
        if self._first_offset is None:
            self._first_offset = first_offset
        if self._last_offset is None or last_offset > self._last_offset:
            self._last_offset = last_offset
        self._resolved[self._resolve_key(entry)] = (
            first_offset, len(reported), last_offset, entry.offset_correction)
        return entry

    def _v2_entry(self, position, batch_size, header):
        fields = V2_HEADER_STRUCT.unpack_from(header)
        base_offset = fields[0]
        partition_leader_epoch = fields[2]
        magic = fields[3]
        crc = fields[4]
        attributes = fields[5]
        last_offset_delta = fields[6]
        first_timestamp = fields[7]
        max_timestamp = fields[8]
        producer_id = fields[9]
        producer_epoch = fields[10]
        base_sequence = fields[11]
        row_count = fields[12]
        last_offset = base_offset + max(last_offset_delta, 0)
        compression_type = attributes & DefaultRecordBase.CODEC_MASK
        timestamp_type = int(bool(attributes & DefaultRecordBase.TIMESTAMP_TYPE_MASK))
        return BatchIndexEntry(
            position=position, size=batch_size, magic=magic,
            base_offset=base_offset, last_offset=last_offset, crc=crc,
            attributes=attributes, compression_type=compression_type,
            timestamp_type=timestamp_type, first_timestamp=first_timestamp,
            max_timestamp=max_timestamp, producer_id=producer_id,
            producer_epoch=producer_epoch, base_sequence=base_sequence,
            partition_leader_epoch=partition_leader_epoch,
            row_count=row_count, first_offset=base_offset,
            is_transactional=bool(attributes & DefaultRecordBase.TRANSACTIONAL_MASK),
            is_control_batch=bool(attributes & DefaultRecordBase.CONTROL_MASK))

    def _legacy_entry(self, position, batch_size, magic, header):
        if magic == 0:
            offset, length, crc, magic_read, attributes = \
                LEGACY_V0_HEADER.unpack_from(header)
            timestamp = None
        else:
            offset, length, crc, magic_read, attributes, timestamp = \
                LEGACY_V1_HEADER.unpack_from(header)
        compression_type = attributes & LegacyRecordBase.CODEC_MASK
        timestamp_type = (int(bool(attributes & LegacyRecordBase.TIMESTAMP_TYPE_MASK))
                          if magic > 0 else None)
        if compression_type:
            # The wrapper offset is the absolute offset of the last inner
            # record; the first inner offset is only known after decoding.
            row_count = None
            first_offset = None
        else:
            row_count = 1
            first_offset = offset
        return BatchIndexEntry(
            position=position, size=batch_size, magic=magic,
            base_offset=offset, last_offset=offset, crc=crc,
            attributes=attributes, compression_type=compression_type,
            timestamp_type=timestamp_type, timestamp=timestamp,
            first_offset=first_offset, row_count=row_count)

    def _resolve_key(self, entry):
        return (entry.position, entry.size, entry.crc)

    def _cache_entry(self, entry):
        self._entries[entry.position] = entry
        self._entries.move_to_end(entry.position)
        while len(self._entries) > self._entry_cache_limit:
            self._entries.popitem(last=False)
        return entry

    def _cached_entry(self, position):
        entry = self._entries.get(position)
        if entry is not None:
            self._entries.move_to_end(position)
        return entry

    def resolve(self, entry, first_offset, row_count):
        with self._lock:
            key = self._resolve_key(entry)
            self._resolved[key] = (
                first_offset, row_count, entry.last_offset, entry.offset_correction)
            self._resolved.move_to_end(key)
            while len(self._resolved) > self._entry_cache_limit:
                self._resolved.popitem(last=False)
            if entry.first_offset is None:
                entry.first_offset = first_offset
            if entry.row_count is None:
                entry.row_count = row_count
            if entry.magic in (0, 1) and entry.compression_type:
                entry.last_offset = first_offset + row_count - 1
            entry.resolved = True
            if (self._first_offset is None
                    and self.checkpoints
                    and entry.position == self.checkpoints[0].position):
                self._first_offset = first_offset
            if (self.checkpoints
                    and entry.position >= self.checkpoints[-1].position
                    and entry.position - self.checkpoints[-1].position
                    >= self.CHECKPOINT_INTERVAL):
                self._add_checkpoint(
                    _Checkpoint(entry.position, first_offset,
                                entry.last_offset))
        return entry

    def _entry_with_resolution(self, entry):
        known = self._resolved.get(self._resolve_key(entry))
        if known is not None:
            first_offset, row_count, last_offset, correction = known
            entry.first_offset = first_offset
            entry.row_count = row_count
            entry.last_offset = last_offset
            entry.offset_correction = correction
            entry.resolved = True
        return entry

    def _start_position(self, start_offset):
        if not self.checkpoints:
            return 0
        i = bisect.bisect_left(self._checkpoint_offsets, start_offset)
        if i <= 0:
            return self.checkpoints[0].position
        return self.checkpoints[i - 1].position

    def _last_before(self, position):
        """Last offset of the batch immediately before ``position``, if known."""
        best = None
        for checkpoint in self.checkpoints:
            if checkpoint.position < position:
                best = checkpoint.last_offset
            else:
                break
        return best

    def iter_window(self, start_offset, end_offset=None):
        """Yield batch entries from the checkpoint window overlapping the range."""
        if not self.count:
            return
        pos = self._start_position(start_offset)
        previous_last = None
        total = self.size
        with open(self.path, "rb") as f:
            while pos < total:
                remaining = total - pos
                if remaining < MAGIC_OFFSET + 1:
                    break
                entry = self._cached_entry(pos)
                if entry is None:
                    data = self._read_header(f, pos, remaining)
                    entry, error = self._parse_header(pos, data, remaining)
                    if entry is None:
                        break
                    self._cache_entry(entry)
                entry = self._entry_with_resolution(entry)
                if entry.first_offset is None and entry.compression_type:
                    if previous_last is None:
                        previous_last = self._last_before(pos)
                    self._resolve_compressed_legacy(f, entry, previous_last)
                if (self.checkpoints
                        and pos >= self.checkpoints[-1].position + self.CHECKPOINT_INTERVAL):
                    self._add_checkpoint(
                        _Checkpoint(pos, entry.first_offset, entry.last_offset))
                if entry.last_offset is not None:
                    previous_last = entry.last_offset
                if entry.row_count != 0 and entry.overlaps(start_offset, end_offset):
                    yield entry
                if (end_offset is not None and entry.first_offset is not None
                        and entry.last_offset >= end_offset):
                    # Later batches begin after this batch's last offset.
                    break
                pos += entry.size

    def candidates(self, start_offset, end_offset=None):
        return list(self.iter_window(start_offset, end_offset))

    def iter_all(self):
        pos = 0
        total = self.size
        with open(self.path, "rb") as f:
            while pos < total:
                remaining = total - pos
                if remaining < MAGIC_OFFSET + 1:
                    break
                entry = self._cached_entry(pos)
                if entry is None:
                    data = self._read_header(f, pos, remaining)
                    entry, error = self._parse_header(pos, data, remaining)
                    if entry is None:
                        break
                    self._cache_entry(entry)
                entry = self._entry_with_resolution(entry)
                if entry.first_offset is None and entry.compression_type:
                    self._resolve_compressed_legacy(f, entry)
                yield entry
                pos += entry.size

    @property
    def batches(self):
        """Materialize all batch entries (only for whole-segment workflows)."""
        return list(self.iter_all())

    def __len__(self):
        return self.count

    def __iter__(self):
        return self.iter_all()

    def __repr__(self):
        return ("SegmentIndex(path={!r}, batches={}, first_offset={}, "
                "last_offset={}, checkpoints={}, unparsed_tail={})".format(
                    self.path, self.count, self.first_offset,
                    self.last_offset, len(self.checkpoints),
                    self.unparsed_tail))


_INDEX_CACHE = collections.OrderedDict()
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE_MAX = 8


def _clear_index_cache():
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE.clear()


def scan_segment(path, use_cache=True):
    """Index a segment from batch headers only.

    The retained index is sparse (one checkpoint per ``CHECKPOINT_INTERVAL``
    bytes), so building it never holds the whole segment or every batch header
    in memory.
    """
    real = os.path.realpath(path)
    stat = os.stat(real)
    key = (real, stat.st_size, stat.st_mtime_ns)
    if use_cache:
        with _INDEX_CACHE_LOCK:
            cached = _INDEX_CACHE.get(key)
            if cached is not None:
                _INDEX_CACHE.move_to_end(key)
                return cached
    index = SegmentIndex(real).scan()
    if use_cache:
        with _INDEX_CACHE_LOCK:
            _INDEX_CACHE[key] = index
            _INDEX_CACHE.move_to_end(key)
            while len(_INDEX_CACHE) > _INDEX_CACHE_MAX:
                _INDEX_CACHE.popitem(last=False)
    return index


class _DecodedBatch:
    __slots__ = ("entry", "records", "verified", "first_offset",
                 "last_offset", "credential", "error", "cache_bytes", "bad_offsets")

    def __init__(self, entry, records, verified, credential, error=None):
        self.entry = entry
        self.records = records
        self.verified = verified
        self.credential = credential
        self.error = error
        self.first_offset = records[0].offset if records else None
        self.last_offset = records[-1].offset if records else None
        self.bad_offsets = ()
        self.cache_bytes = entry.size + 64 * len(records) + sum(
            len(r.key or b"") + len(r.value or b"") +
            sum(len(k.encode("utf-8")) + len(v or b"") for k, v in r.headers)
            for r in records)

    def __repr__(self):
        return ("_DecodedBatch(base_offset={}, records={}, verified={})"
                .format(self.entry.base_offset, len(self.records), self.verified))


class OfflineLogSegment:
    """A read-only view over a log segment, with a bounded range cache."""

    DEFAULT_CACHE_BYTES = 16 * 1024 * 1024

    def __init__(self, path, cache_bytes=None, use_index_cache=True):
        self.path = os.path.realpath(path)
        self.index = scan_segment(self.path, use_cache=use_index_cache)
        self._cache_bytes_limit = (
            self.DEFAULT_CACHE_BYTES if cache_bytes is None else cache_bytes)
        self._decoded = collections.OrderedDict()
        self._decoded_bytes = 0
        self._lock = threading.RLock()
        self.bytes_read = 0
        self.batches_decoded = 0
        self.cache_hits = 0
        # Cache the last decoded range (records only) so sliding and
        # overlapping range queries do not re-read stored batches.
        self._range_cache = collections.OrderedDict()
        self._range_cache_limit = 4

    @property
    def first_offset(self):
        return self.index.first_offset

    @property
    def last_offset(self):
        return self.index.last_offset

    def _batch_bytes(self, entry):
        with open(self.path, "rb") as f:
            f.seek(entry.position)
            data = f.read(entry.size)
        self.bytes_read += len(data)
        if len(data) != entry.size:
            raise ValueError("short read for batch at byte {}".format(entry.position))
        return data

    def _decode(self, entry, verify=True):
        key = (entry.position, entry.size, entry.crc, verify)
        with self._lock:
            cached = self._decoded.get(key)
            if cached is not None:
                self._decoded.move_to_end(key)
                self.cache_hits += 1
                return cached
        data = self._batch_bytes(entry)
        try:
            batch = MemoryRecords(data).next_batch()
            if batch is None:
                raise ValueError("no batch decoded")
            batch_crc_ok = batch.validate_crc() if verify else None
            records = []
            for record in batch:
                record_crc_ok = record.validate_crc() if verify else False
                records.append((record, record_crc_ok))
        except Exception as err:  # corrupt source stays reportable, not fatal
            credential = BatchCredential(entry, False)
            decoded = _DecodedBatch(entry, [], False, credential, error=err)
            with self._lock:
                self._remember(key, decoded)
            return decoded
        if verify and not batch_crc_ok:
            credential = BatchCredential(entry, False)
            decoded = _DecodedBatch(
                entry, [], False, credential,
                error="batch CRC mismatch at byte {}".format(entry.position))
            with self._lock:
                self._remember(key, decoded)
            return decoded
        good = []
        bad_offsets = []
        correction = entry.offset_correction
        for record, ok in records:
            offset = record.offset + correction
            if verify and not ok:
                bad_offsets.append(offset)
                continue
            good.append(SegmentRecord(
                offset, record.timestamp, record.timestamp_type,
                record.key, record.value, list(record.headers),
                sequence_at(entry.base_sequence, offset - entry.base_offset),
                record.checksum, bool(ok),
                entry.position, entry.base_offset, entry.crc))
        if records and entry.first_offset is None:
            self.index.resolve(entry, records[0][0].offset + entry.offset_correction,
                               len(records))
        verified = bool(batch_crc_ok) if verify else False
        decoded = _DecodedBatch(entry, good, verified,
                                BatchCredential(entry, verified))
        decoded.bad_offsets = tuple(bad_offsets)
        with self._lock:
            self._remember(key, decoded)
        self.batches_decoded += 1
        return decoded


    def _remember(self, key, decoded):
        self._decoded[key] = decoded
        self._decoded.move_to_end(key)
        self._decoded_bytes += decoded.cache_bytes
        while self._decoded_bytes > self._cache_bytes_limit and len(self._decoded) > 1:
            _, old = self._decoded.popitem(last=False)
            self._decoded_bytes -= old.cache_bytes

    def _range_hit(self, start_offset, end_offset):
        if end_offset is None:
            return None
        for (cached_start, cached_end), records in reversed(self._range_cache.items()):
            if cached_start <= start_offset and end_offset <= cached_end:
                selected = [r for r in records
                            if r.offset >= start_offset and r.offset < end_offset]
                if len(selected) == end_offset - start_offset:
                    return selected
        return None

    def _cache_range(self, start_offset, end_offset, records):
        if end_offset is None:
            return
        # Only cache small windows; a whole-segment read must not be pinned in
        # memory just because a range was queried.
        approx = sum(len(r.key or b"") + len(r.value or b"") +
                     sum(len(k.encode("utf-8")) + len(v or b"")
                         for k, v in r.headers)
                     for r in records)
        if approx > 4 * 1024 * 1024 or len(records) > 65536:
            return
        key = (start_offset, end_offset)
        self._range_cache[key] = records
        self._range_cache.move_to_end(key)
        # Keep the cache small: at most a few recent windows.
        while len(self._range_cache) > self._range_cache_limit:
            self._range_cache.popitem(last=False)

    def read_range(self, start_offset, end_offset=None, verify=True):
        """Return records whose absolute offsets are in ``[start, end)``.

        Memory is proportional to the records actually returned (plus at most
        one decoded batch), never the segment size.  Use :meth:`iter_range`
        for streaming huge ranges.
        """
        if end_offset is not None and end_offset < start_offset:
            raise ValueError("end_offset must not be less than start_offset")
        if verify:
            cached = self._range_hit(start_offset, end_offset)
            if cached is not None:
                return list(cached)
        result = []
        for entry in self.index.candidates(start_offset, end_offset):
            decoded = self._decode(entry, verify=verify)
            for record in decoded.records:
                if record.offset < start_offset:
                    continue
                if end_offset is not None and record.offset >= end_offset:
                    continue
                result.append(record)
        if end_offset is not None:
            self._cache_range(start_offset, end_offset, result)
        return result

    def iter_range(self, start_offset, end_offset=None, verify=True):
        """Stream records in ``[start, end)`` without materializing the range.

        Only overlapping batches are decoded, one at a time.  Unlike
        :meth:`read_range`, results are not cached, so the memory used stays
        proportional to the largest batch.
        """
        if end_offset is not None and end_offset < start_offset:
            raise ValueError("end_offset must not be less than start_offset")
        for entry in self.index.candidates(start_offset, end_offset):
            decoded = self._decode(entry, verify=verify)
            for record in decoded.records:
                if record.offset < start_offset:
                    continue
                if end_offset is not None and record.offset >= end_offset:
                    return
                yield record

    def read_batch(self, entry, verify=True):
        return self._decode(entry, verify=verify).records

    def verify_range(self, start_offset, end_offset=None):
        """Validate source credentials for ``[start, end)`` without emitting records.

        Returns ``(verified_record_count, bad_offsets, batch_errors)``.  Only
        overlapping batches are read.
        """
        count = 0
        bad_offsets = []
        errors = []
        for entry in self.index.candidates(start_offset, end_offset):
            decoded = self._decode(entry, verify=True)
            if decoded.error is not None:
                errors.append((entry, decoded.error))
                continue
            for record in decoded.records:
                if record.offset < start_offset:
                    continue
                if end_offset is not None and record.offset >= end_offset:
                    continue
                if not record.verified:
                    bad_offsets.append(record.offset)
                else:
                    count += 1
        return count, bad_offsets, errors

    def __iter__(self):
        for entry in self.index.iter_all():
            decoded = self._decode(entry)
            for record in decoded.records:
                yield record

    def __repr__(self):
        return ("OfflineLogSegment(path={!r}, batches={}, first_offset={}, "
                "last_offset={})".format(
                    self.path, len(self.index), self.first_offset,
                    self.last_offset))


class LogSegmentReader(OfflineLogSegment):
    """Alias with the name used by range-browsing clients."""


class TrimmedBatch:
    __slots__ = ("position", "size", "magic", "first_offset", "last_offset",
                 "crc", "compression_type", "timestamp_type", "row_count",
                 "copied", "source_position", "source_crc", "source_verified",
                 "source_offset_correction", "base_sequence", "last_sequence",
                 "records")

    def __init__(self, **kwargs):
        for name in self.__slots__:
            setattr(self, name, kwargs.get(name))

    def as_dict(self):
        data = {}
        for name in self.__slots__:
            value = getattr(self, name)
            if name == "records" and value is not None:
                value = [r.as_dict() for r in value]
            data[name] = value
        return data

    def __repr__(self):
        return ("TrimmedBatch(position={}, first_offset={}, last_offset={}, "
                "magic={}, copied={}, crc={})".format(
                    self.position, self.first_offset, self.last_offset,
                    self.magic, self.copied, self.crc))


class TrimmedRecord:
    __slots__ = ("offset", "timestamp", "timestamp_type", "key", "value",
                 "headers", "sequence", "source_offset", "source_batch_offset",
                 "source_crc", "source_verified", "output_batch_position",
                 "output_batch_crc")

    def __init__(self, record, source_verified, output_batch_position=None,
                 output_batch_crc=None):
        self.offset = record.offset
        self.timestamp = record.timestamp
        self.timestamp_type = record.timestamp_type
        self.key = record.key
        self.value = record.value
        self.headers = list(record.headers)
        self.sequence = record.sequence
        self.source_offset = record.offset
        self.source_batch_offset = record.source_batch_offset
        self.source_crc = record.source_crc
        self.source_verified = source_verified
        self.output_batch_position = output_batch_position
        self.output_batch_crc = output_batch_crc

    def as_dict(self):
        return {
            "offset": self.offset,
            "timestamp": self.timestamp,
            "timestamp_type": self.timestamp_type,
            "key": self.key,
            "value": self.value,
            "headers": list(self.headers),
            "sequence": self.sequence,
            "source_offset": self.source_offset,
            "source_batch_offset": self.source_batch_offset,
            "source_crc": self.source_crc,
            "source_verified": self.source_verified,
            "output_batch_position": self.output_batch_position,
            "output_batch_crc": self.output_batch_crc,
        }

    def __repr__(self):
        return ("TrimmedRecord(offset={}, timestamp={}, timestamp_type={}, "
                "key={!r}, value={!r}, headers={!r}, sequence={})".format(
                    self.offset, self.timestamp, self.timestamp_type,
                    self.key, self.value, self.headers, self.sequence))


class TrimResult:
    __slots__ = ("path", "source_path", "start_offset", "end_offset",
                 "bytes_written", "batches", "records", "unconfirmed",
                 "copied_batches", "reencoded_batches", "source_batches",
                 "reopened_records", "reopened_sequences", "verified",
                 "index")

    def __init__(self, path, source_path, start_offset, end_offset):
        self.path = path
        self.source_path = source_path
        self.start_offset = start_offset
        self.end_offset = end_offset
        self.bytes_written = 0
        self.batches = []
        self.records = []
        self.unconfirmed = []
        self.copied_batches = 0
        self.reencoded_batches = 0
        self.source_batches = 0
        self.reopened_records = []
        self.reopened_sequences = []
        self.verified = False
        self.index = None

    @property
    def ok(self):
        return self.verified and not self.unconfirmed

    def as_dict(self):
        return {
            "path": self.path,
            "source_path": self.source_path,
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "bytes_written": self.bytes_written,
            "copied_batches": self.copied_batches,
            "reencoded_batches": self.reencoded_batches,
            "source_batches": self.source_batches,
            "records": [r.as_dict() for r in self.records],
            "batches": [b.as_dict() for b in self.batches],
            "unconfirmed": [u.as_dict() for u in self.unconfirmed],
            "reopened_sequences": list(self.reopened_sequences),
            "verified": self.verified,
        }

    def __repr__(self):
        return ("TrimResult(path={!r}, range=[{!r}, {!r}), records={}, "
                "batches={}, unconfirmed={}, verified={})".format(
                    self.path, self.start_offset, self.end_offset,
                    len(self.records), len(self.batches),
                    len(self.unconfirmed), self.verified))


def _segment_end(index, start_offset):
    if index.last_offset is not None:
        return index.last_offset + 1
    return start_offset


def _estimate_default_batch_size(records, timestamp_type, first_timestamp):
    total = V2_HEADER_SIZE
    first_offset = records[0].offset
    first_ts = (records[0].timestamp if timestamp_type == DefaultRecordBase.CREATE_TIME
                else first_timestamp)
    for r in records:
        ts = (r.timestamp if timestamp_type == DefaultRecordBase.CREATE_TIME
              else first_ts)
        delta_ts = ts - first_ts
        total += DefaultRecordBatchBuilder.size_in_bytes(
            r.offset - first_offset, delta_ts, r.key, r.value, r.headers)
    return total + 1024


def _default_record_timestamp(entry, record):
    if entry.timestamp_type == DefaultRecordBase.LOG_APPEND_TIME:
        return entry.max_timestamp
    return record.timestamp


def _encode_default_batch(entry, records):
    batch_base = records[0].offset
    timestamp_type = entry.timestamp_type or 0
    base_sequence = sequence_at(
        entry.base_sequence, records[0].offset - entry.base_offset)
    batch_size = max(entry.size,
                     _estimate_default_batch_size(records, timestamp_type,
                                                  entry.max_timestamp))
    builder = DefaultRecordBatchBuilder(
        magic=2, compression_type=entry.compression_type,
        is_transactional=entry.is_transactional,
        producer_id=entry.producer_id, producer_epoch=entry.producer_epoch,
        base_sequence=-1 if base_sequence is None else base_sequence,
        batch_size=batch_size, base_offset=batch_base,
        timestamp_type=timestamp_type,
        partition_leader_epoch=entry.partition_leader_epoch,
        is_control_batch=entry.is_control_batch)
    for record in records:
        timestamp = _default_record_timestamp(entry, record)
        metadata = builder.append(
            record.offset - batch_base, timestamp,
            record.key, record.value, record.headers)
        if metadata is None:
            raise ValueError("cannot re-encode record at offset {}".format(record.offset))
    return builder.build()


def _estimate_legacy_batch_size(builder, records, first_offset, magic):
    total = 0
    for record in records:
        offset = record.offset - first_offset if magic == 1 else record.offset
        timestamp = None if magic == 0 else record.timestamp
        total += builder.size_in_bytes(offset, timestamp, record.key, record.value)
    return total + 1024


def _encode_legacy_batch(entry, records):
    if entry.compression_type == DefaultRecordBase.CODEC_ZSTD:
        raise ValueError("zstd compression is not supported for legacy message format")
    first_offset = records[0].offset
    magic = entry.magic
    builder = LegacyRecordBatchBuilder(
        magic=magic, compression_type=entry.compression_type,
        batch_size=max(entry.size * 2, 1024))
    batch_size = _estimate_legacy_batch_size(
        builder, records, first_offset, magic)
    builder._batch_size = max(builder._batch_size, batch_size)
    for record in records:
        offset = record.offset - first_offset if magic == 1 else record.offset
        timestamp = None if magic == 0 else record.timestamp
        metadata = builder.append(offset, timestamp, record.key, record.value)
        if metadata is None:
            raise ValueError("cannot re-encode record at offset {}".format(record.offset))
    builder.set_wrapper_offset(records[-1].offset)
    if magic > 0:
        wrapper_ts = entry.timestamp
        if (entry.timestamp_type or 0) == LegacyRecordBase.CREATE_TIME:
            wrapper_ts = max(r.timestamp for r in records
                             if r.timestamp is not None) \
                if any(r.timestamp is not None for r in records) else 0
        elif wrapper_ts is None:
            wrapper_ts = max(r.timestamp for r in records
                             if r.timestamp is not None) \
                if any(r.timestamp is not None for r in records) else 0
        builder.set_wrapper_timestamp(wrapper_ts)
        builder.set_timestamp_type(entry.timestamp_type or 0)
    return builder.build()


def _read_batch_for_trim(reader, entry):
    """Decode one source batch and confirm every record with its CRC.

    Trimming always verifies, regardless of the caller's ``verify`` argument:
    it never emits records it cannot confirm.  A batch-level CRC failure
    invalidates the whole batch; a record-level CRC failure (legacy formats)
    invalidates only that record.
    """
    try:
        batch = MemoryRecords(reader._batch_bytes(entry)).next_batch()
        batch_crc_ok = batch.validate_crc()
        raw_records = []
        for record in batch:
            raw_records.append((record, record.validate_crc()))
    except Exception as err:
        return None, None, str(err)
    if not batch_crc_ok:
        return None, None, "batch CRC mismatch"
    if raw_records and entry.first_offset is None:
        reader.index.resolve(
            entry, raw_records[0][0].offset + entry.offset_correction,
            len(raw_records))
    good = []
    bad_offsets = []
    correction = entry.offset_correction
    for record, ok in raw_records:
        offset = record.offset + correction
        if not ok:
            bad_offsets.append(offset)
            continue
        good.append(SegmentRecord(
            offset, record.timestamp, record.timestamp_type,
            record.key, record.value, list(record.headers),
            sequence_at(entry.base_sequence, offset - entry.base_offset),
            record.checksum, True,
            entry.position, entry.base_offset, entry.crc))
    return good, bad_offsets, None



def trim_log_segment(source_path, target_path, start_offset, end_offset=None,
                     verify=True, report=True, use_index_cache=True,
                     index=None):
    """Write the most compact legal segment covering ``[start_offset, end)``.

    Fully covered batches are copied verbatim, so native compressed batches
    keep their bytes and CRC.  Boundary batches are decoded and re-encoded with
    absolute base offsets from the source.  Records outside the range are never
    written, and records from unverifiable source batches are reported as
    unconfirmed instead of being exposed to the reader.  Source credentials are
    always checked here; ``verify`` controls whether the reopened output is
    re-read and cross-checked before the result is marked verified.
    """
    if target_path is None:
        raise ValueError("target_path is required")
    if end_offset is not None and end_offset < start_offset:
        raise ValueError("end_offset must not be less than start_offset")
    source_path = os.path.realpath(source_path)
    reader = OfflineLogSegment(source_path, use_index_cache=use_index_cache)
    if index is not None:
        reader.index = index
    index = reader.index
    if end_offset is None:
        end_offset = _segment_end(index, start_offset)
    result = TrimResult(os.path.realpath(target_path), source_path,
                        start_offset, end_offset)
    result.index = index
    result.source_batches = len(index)
    if start_offset == end_offset:
        with open(target_path, "wb"):
            pass
        result.verified = True
        result.unconfirmed = []
        return result
    captured = []
    failure_spans = []
    for entry in index.candidates(start_offset, end_offset):
        records, bad_offsets, error = _read_batch_for_trim(reader, entry)
        if error is not None:
            if entry.first_offset is None:
                span_start = max(start_offset, entry.base_offset)
            else:
                span_start = max(start_offset, entry.first_offset)
            span_end = min(end_offset, entry.last_offset + 1)
            if span_start < span_end:
                failure_spans.append(UnconfirmedSpan(
                    span_start, span_end, error, entry.position, entry.crc))
            continue
        selected = [r for r in records
                    if r.offset >= start_offset and r.offset < end_offset]
        in_range_bad = [o for o in bad_offsets
                        if o >= start_offset and o < end_offset]
        if in_range_bad:
            failure_spans.append(UnconfirmedSpan(
                in_range_bad[0], in_range_bad[-1] + 1,
                "record CRC mismatch", entry.position, entry.crc))
        if not selected:
            continue
        full = (entry.first_offset is not None and
                entry.first_offset >= start_offset and
                entry.last_offset < end_offset and
                len(selected) == len(records) and
                not in_range_bad)
        if full and entry.magic == 1 and entry.compression_type \
                and entry.offset_correction:
            # This legacy wrapper's declared offset cannot reproduce the
            # absolute offsets when the batch is reopened in isolation.  Re-encode
            # it so the trimmed segment is self-describing.
            full = False
        captured.append((entry, records, selected, full))
    tmp_path = target_path + ".tmp"
    batches = []
    out_records = []
    try:
        with open(tmp_path, "wb") as out:
            position = 0
            skipped = []
            for entry, records, selected, full in captured:
                if full:
                    # Byte-for-byte copy keeps the native codec, CRC and
                    # timestamp-type header untouched.
                    data = reader._batch_bytes(entry)
                    copied = True
                elif entry.magic == 2:
                    try:
                        data = _encode_default_batch(entry, selected)
                    except Exception as err:
                        skipped.append((entry, selected, err))
                        continue
                    copied = False
                else:
                    try:
                        data = _encode_legacy_batch(entry, selected)
                    except Exception as err:
                        skipped.append((entry, selected, err))
                        continue
                    copied = False
                out.write(data)
                if copied:
                    result.copied_batches += 1
                else:
                    result.reencoded_batches += 1
                batch_meta = _reopen_batch_meta(
                    data, entry, position, selected, copied)
                batch_meta.records = selected
                batches.append(batch_meta)
                for record in selected:
                    out_records.append(TrimmedRecord(
                        record, record.verified,
                        output_batch_position=position,
                        output_batch_crc=batch_meta.crc))
                position += len(data)
            result.bytes_written = position
            for entry, selected, err in skipped:
                failure_spans.append(UnconfirmedSpan(
                    selected[0].offset, selected[-1].offset + 1,
                    "cannot re-encode batch: {}".format(err),
                    entry.position, entry.crc))
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    result.batches = batches
    result.records = out_records
    result.unconfirmed = _compose_unconfirmed(
        out_records, failure_spans, start_offset, end_offset, index)
    if report:
        reopened_reader = OfflineLogSegment(
            target_path, use_index_cache=False)
        reopened = reopened_reader.read_range(
            start_offset, end_offset, verify=True)
        result.reopened_records = reopened
        result.reopened_sequences = [r.sequence for r in reopened]
        result.verified = (
            _verify_reopened(result, reopened, start_offset, end_offset)
            and not result.unconfirmed)
    else:
        result.verified = False
    return result


def _reopen_batch_meta(data, entry, position, selected, copied):
    if copied:
        first_offset = selected[0].offset
        last_offset = selected[-1].offset
        crc = entry.crc
        compression_type = entry.compression_type
        timestamp_type = entry.timestamp_type
        base_sequence = entry.base_sequence
        last_sequence = entry.last_sequence
        row_count = entry.row_count
    else:
        batch = MemoryRecords(data).next_batch()
        crc = batch.crc if entry.magic == 2 else batch._crc
        compression_type = entry.compression_type
        timestamp_type = entry.timestamp_type
        row_count = len(selected)
        if entry.magic == 2:
            first_offset = batch.base_offset
            last_offset = batch.last_offset
            base_sequence = batch.base_sequence
            last_sequence = batch.last_sequence
        else:
            first_offset = selected[0].offset
            last_offset = selected[-1].offset
            base_sequence = -1
            last_sequence = -1
    return TrimmedBatch(
        position=position, size=len(data), magic=entry.magic,
        first_offset=first_offset, last_offset=last_offset, crc=crc,
        compression_type=compression_type, timestamp_type=timestamp_type,
        row_count=row_count, copied=copied,
        source_position=entry.position, source_crc=entry.crc,
        source_verified=True,
        source_offset_correction=entry.offset_correction,
        base_sequence=base_sequence, last_sequence=last_sequence)


def _compose_unconfirmed(records, failure_spans, start_offset, end_offset,
                         index):
    spans = list(failure_spans)
    # Intra-batch holes (compaction) are legitimate absent offsets, not
    # unconfirmed content.  Only report spans where there is no source
    # credential at all: before the segment's first offset, after its last
    # readable offset (including an unparsed tail), or a corrupt batch.
    if index.first_offset is not None and start_offset < index.first_offset:
        unexplained_end = min(end_offset, index.first_offset)
        if start_offset < unexplained_end:
            spans.append(UnconfirmedSpan(
                start_offset, unexplained_end,
                "source segment starts at offset {}; no source batch "
                "credential covers earlier offsets".format(index.first_offset),
                None, None))
    known_end = (index.last_offset + 1
                 if index.last_offset is not None else start_offset)
    if end_offset > known_end:
        if index.unparsed_tail and index.unparsed_tail_position is not None:
            reason = ("source segment has an unparsed tail starting at byte "
                      "{}; no source batch credential available".format(
                          index.unparsed_tail_position))
            position = index.unparsed_tail_position
        elif index.count == 0:
            reason = "empty source segment"
            position = None
        else:
            reason = ("source segment ends at offset {}; no source batch "
                      "credential covers later offsets".format(
                          index.last_offset))
            position = None
        span_start = max(start_offset, known_end)
        if span_start < end_offset:
            spans.append(UnconfirmedSpan(
                span_start, end_offset, reason, position, None))
    spans.sort(key=lambda s: (s.start_offset, s.end_offset))
    merged = []
    for span in spans:
        if (merged and merged[-1].end_offset == span.start_offset
                and merged[-1].reason == span.reason
                and merged[-1].source_position == span.source_position
                and merged[-1].source_crc == span.source_crc):
            merged[-1] = UnconfirmedSpan(
                merged[-1].start_offset, span.end_offset, span.reason,
                span.source_position, span.source_crc)
        else:
            merged.append(span)
    return merged


def _verify_reopened(result, reopened, start_offset, end_offset):
    if len(reopened) != len(result.records):
        return False
    for expected, actual in zip(result.records, reopened):
        if actual.offset != expected.offset:
            return False
        if actual.timestamp != expected.timestamp:
            return False
        if actual.timestamp_type != expected.timestamp_type:
            return False
        if actual.key != expected.key or actual.value != expected.value:
            return False
        if list(actual.headers) != list(expected.headers):
            return False
        if expected.sequence is not None and actual.sequence != expected.sequence:
            return False
        if not actual.verified:
            return False
    return True


def read_range(path, start_offset, end_offset=None, verify=True):
    """Read ``[start_offset, end_offset)`` from a segment file."""
    return OfflineLogSegment(path).read_range(
        start_offset, end_offset, verify=verify)


def trim_range(source_path, target_path, start_offset, end_offset=None,
               verify=True):
    """Convenience wrapper for :func:`trim_log_segment`."""
    return trim_log_segment(source_path, target_path, start_offset, end_offset,
                            verify=verify)


OfflineVolume = OfflineLogSegment
SegmentReader = OfflineLogSegment
scan = scan_segment
trim_segment = trim_log_segment

__all__ = [
    "BatchCredential", "BatchIndexEntry", "LogSegmentReader", "OfflineLogSegment",
    "OfflineVolume", "SegmentIndex", "SegmentReader", "SegmentRecord",
    "TrimmedBatch", "TrimmedRecord", "TrimResult", "UnconfirmedSpan",
    "read_range", "scan", "scan_segment", "sequence_at", "trim_log_segment",
    "trim_range", "trim_segment",
]


