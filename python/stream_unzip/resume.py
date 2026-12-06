"""Resumable streaming-unzip support.

The regular :func:`stream_unzip.stream_unzip` API deliberately has no knowledge
of checkpoints: it hands bytes to a caller in the order they are decompressed.
This module adds the offline, read-only pieces that are needed to reopen an
interrupted transfer of an ordinary, unencrypted Deflate ZIP.

* :func:`index_zip` indexes members, Deflate block boundaries and the
  uncompressed/compressed positions at which a stream can be restarted.
* :func:`make_resume_plan` takes acknowledgement points (uncompressed member
  offsets), the compressed byte ranges that may be read back from the original
  volume, and the uncompressed prefixes a retention roster allows.  It returns
  the smallest set of locally-retained uncompressed bytes and a restart recipe
  for every acknowledgement point.
* :func:`verify_resume_plan` is a read-only check.  It replays the compressed
  bytes named by the plan, discards bytes before the acknowledgement point,
  and checks the resumed suffix, the continued CRC32 and the real end of the
  member.

A Deflate stream cannot be started at an arbitrary output byte.  A useful
restart point is a Deflate block boundary.  If a symbol in that block looks
backwards, some of the 32 KiB window before the block boundary is required;
the planner records only the actually-referenced span, not the whole window.
History can be retained, supplied as evidence, or recomputed by restarting at
an earlier block.  The planner treats all three as candidates and minimises
the union of locally-retained spans, reporting any span that exceeds the
allowed history roster.

Only Deflate (ZIP compression method 8) and stored (method 0) members are
supported.  Encryption, Deflate64 and BZip2 are intentionally outside this
module's scope.
"""

from dataclasses import dataclass, field, replace
from typing import Any, BinaryIO, Dict, Iterable, List, Optional, Sequence, Tuple
import itertools
import struct
import zlib

_LOCAL_SIGNATURE = b'PK\x03\x04'
_CENTRAL_SIGNATURE = b'PK\x01\x02'
_EOCD_SIGNATURE = b'PK\x05\x06'
_ZIP64_EOCD_SIGNATURE = b'PK\x06\x06'
_ZIP64_LOCATOR_SIGNATURE = b'PK\x06\x07'
_DATA_DESCRIPTOR_SIGNATURE = b'PK\x07\x08'

_ZIP64_EXTRA = b'\x01\x00'


class ResumeError(Exception):
    """Base class for resumability errors."""


class NotResumableError(ResumeError):
    """The ZIP contains a member that the supported ZIP subset cannot reopen."""


class PlanError(ResumeError):
    """A plan cannot be made or verified with the supplied evidence."""


class EvidenceError(ResumeError):
    """The evidence supplied to the verifier does not match the plan."""


@dataclass(frozen=True)
class StoredRange:
    """A range of the original compressed volume that can be read back.

    Offsets are absolute, zero-based byte offsets in the original ZIP volume.
    ``start`` is inclusive and ``end`` is exclusive.
    """

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError('invalid stored range')

    def contains(self, start: int, end: int) -> bool:
        return self.start <= start and end <= self.end

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class RetainedRange:
    """A range of already-confirmed uncompressed bytes kept locally.

    These bytes are the only uncompressed history that may be used as the
    dictionary for a restart.  Ranges are member-relative, ``end`` exclusive.
    """

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError('invalid retained range')

    def contains(self, start: int, end: int) -> bool:
        return self.start <= start and end <= self.end

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class RestartPoint:
    """A restartable position in a member's Deflate stream.

    ``block_index`` identifies the Deflate block.  ``bit_offset`` is the
    absolute bit offset of the block header in the member's compressed bytes.
    ``uncompressed_offset`` is the output offset at that block boundary.
    """

    member_index: int
    member_name: str
    block_index: int
    bit_offset: int
    byte_offset: int
    bit_in_byte: int
    uncompressed_offset: int
    is_final: bool
    block_type: int
    needs_history: bool
    history_start: int
    history_end: int
    earliest_reference: Optional[int] = None


@dataclass(frozen=True)
class MemberInfo:
    index: int
    name: str
    compression: int
    flags: int
    crc32: int
    compressed_size: Optional[int]
    uncompressed_size: Optional[int]
    local_header_offset: int
    data_offset: int
    data_end: int
    uses_data_descriptor: bool
    has_zip64: bool
    restart_points: Tuple[RestartPoint, ...] = field(default_factory=tuple)
    member_end: int = 0
    crc32_actual: int = 0
    uncompressed_size_actual: int = 0
    data: bytes = field(default=b'', repr=False, compare=False)

    @property
    def resumable(self) -> bool:
        return (
            self.compression in (0, 8)
            and (self.flags & 0x1) == 0
            and self.data_end > self.data_offset
        )

    @property
    def identity(self) -> Tuple[int, str, int, int, int]:
        """Fields that distinguish this member from a same-name neighbour."""
        return (self.local_header_offset, self.name, self.compression, self.crc32, self.data_end)


@dataclass(frozen=True)
class ZipIndex:
    members: Tuple[MemberInfo, ...]
    volume_size: int

    def member(self, index: int) -> MemberInfo:
        if index < 0 or index >= len(self.members):
            raise PlanError('no member with index %d' % index)
        return self.members[index]


@dataclass(frozen=True)
class Checkpoint:
    """A callers' acknowledgement point in a member.

    ``offset`` is the number of uncompressed bytes of the member that have
    already been confirmed.  The resumed stream must start strictly after it.

    ``crc32`` is the running CRC32 of exactly the first ``offset`` bytes,
    when the acknowledger has it.  ``identity`` can hold the volume/member
    identity the acknowledger recorded.  Both are verified, not trusted.
    """

    member_index: int
    offset: int
    label: Optional[str] = None
    crc32: Optional[int] = None
    identity: Optional[Tuple[int, str, int, int, int]] = None

    def __post_init__(self) -> None:
        if self.member_index < 0 or self.offset < 0:
            raise ValueError('invalid checkpoint')


@dataclass(frozen=True)
class RestartRecipe:
    """How to reopen one acknowledgement point."""

    checkpoint: Checkpoint
    member_index: int
    member_name: str
    resume_offset: int
    restart: RestartPoint
    needs_history: bool
    history_start: int
    history_end: int
    history_source: str
    read_ranges: Tuple[StoredRange, ...]
    retained: Tuple[RetainedRange, ...]
    checks: Tuple[str, ...]


@dataclass(frozen=True)
class UnresumableCheckpoint:
    checkpoint: Checkpoint
    member_index: int
    member_name: str
    missing_compressed: Tuple[StoredRange, ...]
    missing_state: Tuple[str, ...]
    explanation: str


@dataclass(frozen=True)
class ResumePlan:
    """The result of :func:`make_resume_plan`."""

    members: Tuple[MemberInfo, ...]
    checkpoints: Tuple[Checkpoint, ...]
    recipes: Tuple[RestartRecipe, ...]
    unresumable: Tuple[UnresumableCheckpoint, ...]
    retained: Tuple[RetainedRange, ...]
    retained_bytes: int
    evidence_bytes: int
    allowed_history: Tuple[RetainedRange, ...] = ()
    extra_history: Tuple[RetainedRange, ...] = ()
    supplied_history: Tuple[RetainedRange, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.unresumable


def _bit_offset(absolute_bit: int) -> Tuple[int, int]:
    return absolute_bit // 8, absolute_bit % 8


def _shift_bytes(data: bytes, bit: int) -> bytes:
    """Discard ``bit`` bits from the start of ``data``."""
    if bit == 0:
        return data
    if bit % 8 == 0:
        return data[bit // 8:]
    out = bytearray()
    current = 0
    n = 0
    total = len(data) * 8
    for i in range(bit, total):
        current |= ((data[i // 8] >> (i % 8)) & 1) << n
        n += 1
        if n == 8:
            out.append(current)
            current = 0
            n = 0
    if n:
        out.append(current)
    return bytes(out)


def _read_exact(stream: BinaryIO, offset: int, size: int) -> bytes:
    if offset < 0 or size < 0:
        raise ValueError('invalid read')
    stream.seek(offset)
    data = stream.read(size)
    if len(data) != size:
        raise EvidenceError('unexpected end of evidence at offset %d' % offset)
    return data


class _BoundedReader:
    """Present a sub-range of a seekable stream as a stream starting at zero."""

    def __init__(self, stream: BinaryIO, start: int, end: int):
        self.stream = stream
        self.start = start
        self.end = end
        self.pos = 0

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.pos = offset
        elif whence == 1:
            self.pos += offset
        elif whence == 2:
            self.pos = (self.end - self.start) + offset
        else:
            raise ValueError('invalid whence')
        return self.pos

    def tell(self) -> int:
        return self.pos

    def read(self, size: int = -1) -> bytes:
        length = self.end - self.start
        remaining = max(0, length - self.pos)
        if size is None or size < 0:
            size = remaining
        size = min(size, remaining)
        if size <= 0:
            return b''
        data = _read_exact(self.stream, self.start + self.pos, size)
        self.pos += len(data)
        return data


def _merge_ranges(ranges: Sequence[StoredRange]) -> Tuple[StoredRange, ...]:
    ordered = sorted(ranges, key=lambda r: (r.start, r.end))
    merged: List[StoredRange] = []
    for r in ordered:
        if merged and r.start <= merged[-1].end:
            merged[-1] = StoredRange(merged[-1].start, max(merged[-1].end, r.end))
        else:
            merged.append(r)
    return tuple(merged)


def _locate_eocd(stream: BinaryIO) -> Tuple[int, int]:
    """Return ``(eocd_offset, eocd_length)`` from a seekable volume."""
    stream.seek(0, 2)
    size = stream.tell()
    start = max(0, size - (22 + 0xFFFF))
    data = _read_exact(stream, start, size - start)
    idx = data.rfind(_EOCD_SIGNATURE)
    if idx < 0:
        raise EvidenceError('end of central directory not found')
    eocd = start + idx
    if len(data) < idx + 22:
        raise EvidenceError('truncated end of central directory')
    comment_length = struct.unpack_from('<H', data, idx + 20)[0]
    if idx + 22 + comment_length > len(data):
        raise EvidenceError('truncated end of central directory comment')
    return eocd, 22 + comment_length


def _parse_zip64_extra(extra: bytes) -> Dict[bytes, bytes]:
    result: Dict[bytes, bytes] = {}
    pos = 0
    while pos + 4 <= len(extra):
        sig = extra[pos:pos + 2]
        length = struct.unpack_from('<H', extra, pos + 2)[0]
        pos += 4
        if pos + length > len(extra):
            break
        result[sig] = extra[pos:pos + length]
        pos += length
    return result


def _parse_central_directory(stream: BinaryIO) -> Tuple[List[Dict[str, Any]], int]:
    eocd_offset, eocd_length = _locate_eocd(stream)
    eocd = _read_exact(stream, eocd_offset, eocd_length)

    disk, cd_disk, entries_disk, entries_total, cd_size, cd_offset = \
        struct.unpack_from('<HHHHII', eocd, 4)

    if entries_total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        locator = _read_exact(stream, eocd_offset - 20, 20)
        if locator[:4] != _ZIP64_LOCATOR_SIGNATURE:
            raise EvidenceError('zip64 locator missing')
        zip64_offset = struct.unpack_from('<Q', locator, 8)[0]
        zip64_eocd = _read_exact(stream, zip64_offset, 56)
        if zip64_eocd[:4] != _ZIP64_EOCD_SIGNATURE:
            raise EvidenceError('zip64 end of central directory missing')
        entries_total = struct.unpack_from('<Q', zip64_eocd, 32)[0]
        cd_size = struct.unpack_from('<Q', zip64_eocd, 40)[0]
        cd_offset = struct.unpack_from('<Q', zip64_eocd, 48)[0]

    if entries_total > 1_000_000:
        raise EvidenceError('too many central directory entries')

    entries: List[Dict[str, Any]] = []
    pos = cd_offset
    for _ in range(entries_total):
        header = _read_exact(stream, pos, 46)
        if header[:4] != _CENTRAL_SIGNATURE:
            raise EvidenceError('bad central directory signature at %d' % pos)
        (version_made, version_needed, flags, compression, mod_time, mod_date,
         crc32, compressed_size, uncompressed_size, name_length, extra_length,
         comment_length, disk_start, internal_attr, external_attr,
         local_offset) = struct.unpack_from('<HHHHHHIIIHHHHHII', header, 4)
        name = _read_exact(stream, pos + 46, name_length).decode('utf-8', 'surrogateescape')
        extra = _read_exact(stream, pos + 46 + name_length, extra_length)
        zip64 = _parse_zip64_extra(extra)
        if 0xFFFFFFFF in (compressed_size, uncompressed_size, local_offset):
            zip64_raw = zip64.get(_ZIP64_EXTRA, b'')
            if len(zip64_raw) < 16:
                raise EvidenceError('truncated zip64 extra')
            v = 0
            if uncompressed_size == 0xFFFFFFFF:
                uncompressed_size, = struct.unpack_from('<Q', zip64_raw, v); v += 8
            if compressed_size == 0xFFFFFFFF:
                compressed_size, = struct.unpack_from('<Q', zip64_raw, v); v += 8
            if local_offset == 0xFFFFFFFF:
                local_offset, = struct.unpack_from('<Q', zip64_raw, v); v += 8
        entries.append(dict(
            name=name,
            compression=compression,
            flags=flags,
            crc32=crc32,
            compressed_size=compressed_size,
            uncompressed_size=uncompressed_size,
            local_offset=local_offset,
            version_needed=version_needed,
            zip64=bool(zip64),
        ))
        pos += 46 + name_length + extra_length + comment_length

    return entries, eocd_offset


def _read_local_header(stream: BinaryIO, offset: int) -> Tuple[Dict[str, Any], int]:
    header = _read_exact(stream, offset, 30)
    if header[:4] != _LOCAL_SIGNATURE:
        raise EvidenceError('bad local header signature at %d' % offset)
    (version, flags, compression, mod_time, mod_date, crc32, compressed_size,
     uncompressed_size, name_length, extra_length) = struct.unpack_from('<HHHHHIIIHH', header, 4)
    name = _read_exact(stream, offset + 30, name_length).decode('utf-8', 'surrogateescape')
    extra = _read_exact(stream, offset + 30 + name_length, extra_length)
    zip64 = _parse_zip64_extra(extra)
    v = 0
    if compressed_size == 0xFFFFFFFF:
        raw = zip64.get(_ZIP64_EXTRA, b'')
        compressed_size, = struct.unpack_from('<Q', raw, v); v += 8
    if uncompressed_size == 0xFFFFFFFF:
        raw = zip64.get(_ZIP64_EXTRA, b'')
        uncompressed_size, = struct.unpack_from('<Q', raw, v); v += 8
    return dict(
        name=name,
        flags=flags,
        compression=compression,
        crc32=crc32,
        compressed_size=compressed_size,
        uncompressed_size=uncompressed_size,
        data_offset=offset + 30 + name_length + extra_length,
    ), offset + 30 + name_length + extra_length


# ---------------------------------------------------------------------------
# Deflate block scanning


class _BitReader:
    def __init__(self, data: bytes, bit_offset: int = 0):
        self.data = data
        self.bit = bit_offset
        self.limit = len(data) * 8

    def eof(self) -> bool:
        return self.bit >= self.limit

    def read(self, n: int) -> int:
        if self.bit + n > self.limit:
            raise EvidenceError('truncated Deflate bitstream')
        value = 0
        for i in range(n):
            if (self.data[self.bit // 8] >> (self.bit % 8)) & 1:
                value |= 1 << i
            self.bit += 1
        return value

    def read_bit(self) -> int:
        if self.bit >= self.limit:
            raise EvidenceError('truncated Deflate bitstream')
        value = (self.data[self.bit // 8] >> (self.bit % 8)) & 1
        self.bit += 1
        return value


class _Huffman:
    """Canonical Huffman decoder for a Deflate code-length list."""

    def __init__(self, lengths: Sequence[int]):
        self.table: Dict[Tuple[int, int], int] = {}
        max_bits = max(lengths) if lengths else 0
        counts = [0] * (max_bits + 1)
        for length in lengths:
            if length:
                counts[length] += 1
        code = 0
        next_code = [0] * (max_bits + 1)
        for bits in range(1, max_bits + 1):
            code = (code + counts[bits - 1]) << 1
            next_code[bits] = code
        for symbol, length in enumerate(lengths):
            if length:
                self.table[(next_code[length], length)] = symbol
                next_code[length] += 1

    def decode(self, reader: _BitReader) -> int:
        code = 0
        for length in range(1, 33):
            code = (code << 1) | reader.read_bit()
            symbol = self.table.get((code, length))
            if symbol is not None:
                return symbol
        raise EvidenceError('invalid Huffman code')


_FIXED_LITERAL_LENGTHS = tuple([8] * 144 + [9] * 112 + [7] * 24 + [8] * 8)
_FIXED_DISTANCE_LENGTHS = tuple([5] * 30)

_LENGTH_BASE = (3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31,
                35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258)
_LENGTH_EXTRA = (0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2,
                 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0)
_DIST_BASE = (1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193,
              257, 385, 513, 769, 1025, 1537, 2049, 3073, 4097, 6145, 8193, 12289,
              16385, 24577)
_DIST_EXTRA = (0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6,
               7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13)
_CODE_LENGTH_ORDER = (16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15)


@dataclass
class _BlockScan:
    start_bit: int
    end_bit: int
    start_output: int
    end_output: int
    is_final: bool
    block_type: int
    backref_start: Optional[int]
    backref_end: Optional[int]
    earliest_reference: Optional[int]


def _scan_deflate(data: bytes, start_bit: int = 0) -> Tuple[List[_BlockScan], int]:
    """Parse a raw Deflate block list.

    Returns the blocks and the bit offset just after the final block.  The
    scan is used only on complete, integrity-checked compressed bytes; any
    structural error is reported as :class:`EvidenceError`.
    """
    reader = _BitReader(data, start_bit)
    blocks: List[_BlockScan] = []
    output = 0
    fixed_lit = _Huffman(_FIXED_LITERAL_LENGTHS)
    fixed_dist = _Huffman(_FIXED_DISTANCE_LENGTHS)

    while True:
        start_bit = reader.bit
        start_output = output
        is_final = reader.read(1)
        block_type = reader.read(2)
        backref_start: Optional[int] = None
        backref_end: Optional[int] = None
        earliest_reference: Optional[int] = None

        if block_type == 0:
            reader.read((8 - (reader.bit % 8)) % 8)
            length = reader.read(16)
            nlength = reader.read(16)
            if length ^ 0xFFFF != nlength:
                raise EvidenceError('invalid stored block length')
            reader.read(length * 8)
            output += length
        elif block_type == 3:
            raise EvidenceError('invalid Deflate block type')
        else:
            if block_type == 1:
                literal_codes = fixed_lit
                distance_codes = fixed_dist
            else:
                num_lit = reader.read(5) + 257
                num_dist = reader.read(5) + 1
                num_codes = reader.read(4) + 4
                code_lengths = [0] * 19
                for i in range(num_codes):
                    code_lengths[_CODE_LENGTH_ORDER[i]] = reader.read(3)
                code_length_codes = _Huffman(code_lengths)
                lengths: List[int] = []
                while len(lengths) < num_lit + num_dist:
                    symbol = code_length_codes.decode(reader)
                    if symbol < 16:
                        lengths.append(symbol)
                    elif symbol == 16:
                        if not lengths:
                            raise EvidenceError('repeat with no previous length')
                        repeat = reader.read(2) + 3
                        lengths.extend([lengths[-1]] * repeat)
                    elif symbol == 17:
                        repeat = reader.read(3) + 3
                        lengths.extend([0] * repeat)
                    else:
                        repeat = reader.read(7) + 11
                        lengths.extend([0] * repeat)
                    if len(lengths) > num_lit + num_dist:
                        raise EvidenceError('too many code lengths')
                literal_codes = _Huffman(lengths[:num_lit])
                distance_codes = _Huffman(lengths[num_lit:])

            while True:
                symbol = literal_codes.decode(reader)
                if symbol < 256:
                    output += 1
                elif symbol == 256:
                    break
                else:
                    index = symbol - 257
                    if index >= len(_LENGTH_BASE):
                        raise EvidenceError('invalid length symbol')
                    length = _LENGTH_BASE[index] + reader.read(_LENGTH_EXTRA[index])
                    dist_symbol = distance_codes.decode(reader)
                    if dist_symbol >= len(_DIST_BASE):
                        raise EvidenceError('invalid distance symbol')
                    distance = _DIST_BASE[dist_symbol] + reader.read(_DIST_EXTRA[dist_symbol])
                    if distance > output or distance <= 0:
                        raise EvidenceError('back-reference before start of output')
                    if backref_start is None:
                        backref_start = output
                    backref_end = output + length
                    reference_start = output - distance
                    earliest_reference = \
                        reference_start if earliest_reference is None else \
                        min(earliest_reference, reference_start)
                    output += length
        blocks.append(_BlockScan(
            start_bit=start_bit,
            end_bit=reader.bit,
            start_output=start_output,
            end_output=output,
            is_final=bool(is_final),
            block_type=block_type,
            backref_start=backref_start,
            backref_end=backref_end,
            earliest_reference=earliest_reference,
        ))
        if is_final:
            break

    return blocks, reader.bit


def _scan_inflated(data: bytes) -> Tuple[int, int, List['_BlockScan'], int]:
    """Inflate complete raw Deflate bytes and return (size, crc32, blocks, end_bit).

    Inflation is done incrementally and the output is discarded after each
    step: indexing a large member must not keep its uncompressed body in
    memory.
    """
    dobj = zlib.decompressobj(-zlib.MAX_WBITS)
    crc = zlib.crc32(b'')
    size = 0
    pos = 0
    step = 65536
    while not dobj.eof:
        chunk = data[pos:pos + step]
        pos += len(chunk)
        try:
            out = dobj.decompress(chunk)
        except zlib.error as e:
            raise EvidenceError('invalid Deflate stream: %s' % e)
        if out:
            crc = zlib.crc32(out, crc)
            size += len(out)
        if not chunk:
            break
    try:
        out = dobj.flush()
    except zlib.error as e:
        raise EvidenceError('invalid Deflate stream: %s' % e)
    if out:
        crc = zlib.crc32(out, crc)
        size += len(out)
    if not dobj.eof:
        raise EvidenceError('Deflate stream did not finish')
    if dobj.unused_data:
        raise EvidenceError('trailing bytes after Deflate stream')
    blocks, end_bit = _scan_deflate(data)
    return size, crc & 0xFFFFFFFF, blocks, end_bit


def _find_member_data_end(
    stream: BinaryIO,
    member: MemberInfo,
    next_member_offset: Optional[int],
    volume_size: int,
) -> Tuple[int, int, bool]:
    """Return ``(data_end, member_end, used_descriptor)`` for a member.

    The compressed size in the local header is authoritative when it is
    present and non-zero.  Otherwise the Deflate stream itself is located, and
    an optional data descriptor is parsed only if it matches this member's
    actually-inflated CRC32 and sizes.
    """
    if member.compressed_size is not None and member.compressed_size > 0:
        data_end = member.data_offset + member.compressed_size
        member_end = data_end
        if member.uses_data_descriptor:
            dd = _find_descriptor(stream, data_end, member, volume_size)
            if dd is not None:
                member_end = dd
        return data_end, member_end, member.uses_data_descriptor

    if member.compression == 8:
        _, end_bit, crc, size = _inflate_from(stream, member.data_offset, volume_size)
        data_end = member.data_offset + (end_bit + 7) // 8
        if member.uses_data_descriptor:
            dd = _find_descriptor(stream, data_end, member, volume_size, crc, size)
            return data_end, dd if dd is not None else data_end, dd is not None
        return data_end, data_end, False

    if member.compression == 0:
        if member.uncompressed_size is None or member.uncompressed_size == 0:
            if member.uses_data_descriptor:
                # A zero-length stored member with a descriptor has no data
                # bytes at all; the descriptor alone follows the local header.
                data_end = member.data_offset
                dd = _find_descriptor(stream, data_end, member, volume_size, 0, 0)
                if dd is not None:
                    return data_end, dd, True
            if next_member_offset is None:
                raise EvidenceError('cannot determine end of stored member %r' % member.name)
            data_end = next_member_offset
        else:
            data_end = member.data_offset + member.uncompressed_size
        member_end = data_end
        if member.uses_data_descriptor:
            dd = _find_descriptor(stream, data_end, member, volume_size)
            if dd is not None:
                member_end = dd
        return data_end, member_end, member.uses_data_descriptor

    raise NotResumableError('unsupported compression method %d for %r' % (member.compression, member.name))


def _inflate_from(stream: Any, offset: int, volume_size: int) -> Tuple[bytes, int, int, int]:
    """Inflate an unknown-length Deflate stream starting at ``offset``.

    Returns ``(output, end_bit, crc32, uncompressed_size)``.  This reads
    forward until zlib reports EOF and uses the decompressor's
    ``unused_data`` to find the exact end.
    """
    chunk_size = 65536
    pos = offset
    dobj = zlib.decompressobj(-zlib.MAX_WBITS)
    output_parts: List[bytes] = []
    crc = zlib.crc32(b'')
    total = 0

    while not dobj.eof:
        if pos >= volume_size:
            raise EvidenceError('truncated Deflate stream at %d' % pos)
        take = min(chunk_size, volume_size - pos)
        chunk = _read_exact(stream, pos, take)
        try:
            out = dobj.decompress(chunk)
        except zlib.error as e:
            raise EvidenceError('invalid Deflate stream: %s' % e)
        if out:
            output_parts.append(out)
            crc = zlib.crc32(out, crc)
            total += len(out)
        pos += take

    consumed = pos - offset - len(dobj.unused_data)
    return b''.join(output_parts), consumed * 8, crc & 0xFFFFFFFF, total


def _find_descriptor(
    stream: BinaryIO,
    offset: int,
    member: MemberInfo,
    volume_size: int,
    crc: Optional[int] = None,
    size: Optional[int] = None,
) -> Optional[int]:
    """Locate and validate a data descriptor at ``offset``.

    Returns the offset just after the descriptor, or ``None`` if the bytes
    there are not a descriptor for this member.  A descriptor is only accepted
    when the CRC32 and uncompressed size match bytes actually produced by
    *this* member; a same-name following entry's descriptor therefore cannot
    be claimed by this member.
    """
    if crc is None or size is None:
        if member.compression == 8 and member.compressed_size:
            bounded = StoredRange(member.data_offset, member.data_offset + member.compressed_size)
        else:
            bounded = StoredRange(member.data_offset, volume_size)
        output, end_bit, crc, size = _inflate_from(
            _BoundedReader(stream, bounded.start, bounded.end), 0, bounded.length)
        offset = bounded.start + (end_bit + 7) // 8

    try:
        head = _read_exact(stream, offset, 4)
    except EvidenceError:
        return None

    # Layouts are (signature?, 32-bit?, 64-bit?).  A descriptor without a
    # signature is only valid when the local header's CRC32 is the visible
    # one; with a signature or a data descriptor the CRC32 is in the
    # descriptor itself.
    layouts: List[Tuple[bool, bool, Optional[bool]]] = (
        [(True, True, None), (True, False, None), (True, False, True)]
        if head == _DATA_DESCRIPTOR_SIGNATURE else
        [(False, True, None), (False, False, None), (False, False, True)]
    )

    for has_signature, is_64, is_crc_only in layouts:
        sig_len = 4 if has_signature else 0
        if is_crc_only:
            # CRC32 only; sizes were in the local header.
            if member.compressed_size is None or member.uncompressed_size is None:
                continue
            body_len = 4
            try:
                body = _read_exact(stream, offset + sig_len, body_len)
            except EvidenceError:
                continue
            crc_dd, = struct.unpack_from('<I', body, 0)
            if crc_dd != crc:
                continue
            return offset + sig_len + body_len

        body_len = 20 if is_64 else 12
        try:
            values = _read_exact(stream, offset, sig_len + body_len)
        except EvidenceError:
            continue
        body = values[sig_len:]
        if is_64:
            crc_dd, compressed_dd, uncompressed_dd = struct.unpack_from('<IQQ', body, 0)
        else:
            crc_dd, compressed_dd, uncompressed_dd = struct.unpack_from('<III', body, 0)
        if crc_dd != crc or uncompressed_dd != size:
            continue
        if compressed_dd not in (0, member.compressed_size):
            continue
        return offset + sig_len + body_len
    return None


def index_zip(stream: BinaryIO) -> ZipIndex:
    """Index a complete ZIP volume held in a seekable binary stream.

    ``stream`` must be positioned anywhere; this function seeks as needed and
    leaves the position unspecified.  Member names, identities and exact data
    ends come from the central directory and each member's own bytes.
    """
    stream.seek(0, 2)
    volume_size = stream.tell()
    entries, _ = _parse_central_directory(stream)

    members: List[MemberInfo] = []
    for index, entry in enumerate(entries):
        local, data_offset = _read_local_header(stream, entry['local_offset'])
        if entry['name'] != local['name']:
            raise EvidenceError('local/central header name mismatch at %d' % entry['local_offset'])
        if entry['compression'] != local['compression']:
            raise EvidenceError('local/central compression mismatch at %d' % entry['local_offset'])

        next_offset = \
            entries[index + 1]['local_offset'] if index + 1 < len(entries) else None

        provisional = MemberInfo(
            index=index,
            name=entry['name'],
            compression=entry['compression'],
            flags=entry['flags'],
            crc32=entry['crc32'],
            compressed_size=entry['compressed_size'],
            uncompressed_size=entry['uncompressed_size'],
            local_header_offset=entry['local_offset'],
            data_offset=data_offset,
            data_end=data_offset,
            uses_data_descriptor=bool(entry['flags'] & 0x8),
            has_zip64=entry['zip64'],
            member_end=data_offset,
        )

        if provisional.compression not in (0, 8) or (provisional.flags & 0x1):
            members.append(provisional)
            continue

        data_end, member_end, used_descriptor = _find_member_data_end(
            stream, provisional, next_offset, volume_size)

        compressed_data = _read_exact(stream, data_offset, max(0, data_end - data_offset))
        if provisional.compression == 8:
            size_actual, crc_actual, blocks, end_bit = _scan_inflated(compressed_data)
        else:
            size_actual = len(compressed_data)
            crc_actual = zlib.crc32(compressed_data) & 0xFFFFFFFF
            blocks = []
            end_bit = None

        if not provisional.uses_data_descriptor:
            if crc_actual != provisional.crc32:
                raise EvidenceError('CRC32 mismatch in stored evidence for %r' % provisional.name)
            if provisional.uncompressed_size is not None and size_actual != provisional.uncompressed_size:
                raise EvidenceError('size mismatch in stored evidence for %r' % provisional.name)

        restart_points = _restart_points_from_blocks(index, entry['name'], provisional, blocks)

        members.append(MemberInfo(
            index=index,
            name=entry['name'],
            compression=entry['compression'],
            flags=entry['flags'],
            crc32=entry['crc32'],
            compressed_size=entry['compressed_size'],
            uncompressed_size=entry['uncompressed_size'],
            local_header_offset=entry['local_offset'],
            data_offset=data_offset,
            data_end=data_end,
            uses_data_descriptor=provisional.uses_data_descriptor,
            has_zip64=entry['zip64'],
            restart_points=restart_points,
            member_end=member_end,
            crc32_actual=crc_actual,
            uncompressed_size_actual=size_actual,
            data=compressed_data,
        ))

    return ZipIndex(members=tuple(members), volume_size=volume_size)


def _restart_points_from_blocks(
    member_index: int,
    name: str,
    member: MemberInfo,
    blocks: Sequence[_BlockScan],
) -> Tuple[RestartPoint, ...]:
    """Build a restart point for every Deflate block boundary.

    Deflate keeps its 32 KiB window across non-resetting block boundaries.
    A restart at block ``B`` can therefore need history from any later block
    too: the relevant requirement is the earliest absolute output position
    referenced by blocks ``B`` onwards.  Suffix minima make that exact.
    """
    suffix_min: List[Optional[int]] = [None] * (len(blocks) + 1)
    for i in range(len(blocks) - 1, -1, -1):
        own = blocks[i].earliest_reference
        later = suffix_min[i + 1]
        if own is None:
            suffix_min[i] = later
        elif later is None:
            suffix_min[i] = own
        else:
            suffix_min[i] = min(own, later)

    points: List[RestartPoint] = []
    for block_index, block in enumerate(blocks):
        start_output = block.start_output
        earliest = suffix_min[block_index]
        needs_history = earliest is not None and earliest < start_output and start_output > 0
        history_start = (earliest if earliest is not None else start_output) if needs_history else start_output
        history_end = start_output
        byte_offset, bit_in_byte = _bit_offset(block.start_bit)
        points.append(RestartPoint(
            member_index=member_index,
            member_name=name,
            block_index=block_index,
            bit_offset=block.start_bit,
            byte_offset=byte_offset,
            bit_in_byte=bit_in_byte,
            uncompressed_offset=start_output,
            is_final=block.is_final,
            block_type=block.block_type,
            needs_history=bool(needs_history),
            history_start=history_start,
            history_end=history_end,
            earliest_reference=earliest,
        ))
    return tuple(points)



# ---------------------------------------------------------------------------
# Planning


def _coverage(ranges: Sequence[RetainedRange], start: int, end: int) -> bool:
    if end <= start:
        return True
    pos = start
    for r in sorted(ranges, key=lambda r: r.start):
        if r.start > pos:
            return False
        if r.end > pos:
            pos = r.end
        if pos >= end:
            return True
    return pos >= end


def _normalise_retained(ranges: Sequence[RetainedRange]) -> Tuple[RetainedRange, ...]:
    merged: List[RetainedRange] = []
    for r in sorted(ranges, key=lambda r: (r.start, r.end)):
        if merged and r.start <= merged[-1].end:
            merged[-1] = RetainedRange(merged[-1].start, max(merged[-1].end, r.end))
        else:
            merged.append(r)
    return tuple(merged)


def _total(ranges: Sequence[RetainedRange]) -> int:
    return sum(r.length for r in _normalise_retained(ranges))


@dataclass(frozen=True)
class _Candidate:
    checkpoint_index: int
    checkpoint_offset: int
    restart: RestartPoint
    read: Tuple[StoredRange, ...]
    histories: Tuple[RetainedRange, ...]
    retained: Tuple[RetainedRange, ...]
    missing_compressed: Tuple[StoredRange, ...]
    missing_state: Tuple[str, ...]
    explanation: str
    valid: bool


def _stored_missing(
    needed: Sequence[StoredRange],
    allowed: Sequence[StoredRange],
) -> Tuple[StoredRange, ...]:
    """Return the parts of ``needed`` not covered by ``allowed``."""
    merged = _merge_ranges(allowed)
    missing: List[StoredRange] = []
    for need in needed:
        pos = need.start
        for a in merged:
            if a.end <= pos:
                continue
            if a.start >= need.end:
                break
            if a.start > pos:
                missing.append(StoredRange(pos, min(a.start, need.end)))
            if a.end >= need.end:
                pos = need.end
                break
            pos = max(pos, a.end)
        if pos < need.end:
            missing.append(StoredRange(pos, need.end))
    return tuple(missing)


def _read_range_for_restart(member: MemberInfo, restart: RestartPoint) -> StoredRange:
    return StoredRange(member.data_offset + restart.byte_offset, member.data_end)


def _restart_candidates_for(
    checkpoint_index: int,
    checkpoint: Checkpoint,
    member: MemberInfo,
    evidence: Sequence[StoredRange],
    allowed_history: Sequence[RetainedRange],
    supplied_history: Sequence[RetainedRange] = (),
) -> List[_Candidate]:
    """Enumerate all restarts that can serve one checkpoint.

    A checkpoint is only served by a block that starts strictly before the
    checkpoint offset and whose restart can reach at least that offset.  This
    means the caller must never receive already-confirmed bytes.
    """
    result: List[_Candidate] = []
    points = member.restart_points

    for point in points:
        if point.uncompressed_offset >= checkpoint.offset:
            # A block starting exactly at the acknowledgement is ideal: the
            # confirmed prefix is complete and no byte before it is needed.
            if point.uncompressed_offset == checkpoint.offset and point.block_index != 0:
                pass
            else:
                continue

        read = _read_range_for_restart(member, point)
        missing_compressed = _stored_missing((read,), evidence)

        # Starting mid-byte at a stored block makes its byte-aligned LEN field
        # begin at a shifted position, which zlib cannot resume.  A stored
        # block whose start is not on a byte boundary is therefore skipped as
        # a restart point (the following block can still be used).
        if point.block_type == 0 and point.bit_in_byte != 0:
            missing_compressed = ()
            read = read
            result.append(_Candidate(
                checkpoint_index=checkpoint_index,
                checkpoint_offset=checkpoint.offset,
                restart=point,
                read=(),
                histories=(),
                retained=(),
                missing_compressed=(),
                missing_state=(
                    'stored block %d starts mid-byte; its aligned header cannot be re-based'
                    % point.block_index,
                ),
                explanation='block %d is a mid-byte stored block and not restartable' % point.block_index,
                valid=False,
            ))
            continue

        histories: List[RetainedRange] = []
        retained: List[RetainedRange] = []
        missing_state: List[str] = []

        if point.needs_history and point.history_end > point.history_start:
            hist = RetainedRange(point.history_start, point.history_end)
            histories.append(hist)
            if _coverage(supplied_history, hist.start, hist.end):
                pass
            elif allowed_history and not _coverage(allowed_history, hist.start, hist.end):
                missing_state.append(
                    'Deflate history %d..%d exceeds the retention roster'
                    % (hist.start, hist.end))
            else:
                retained.append(hist)

        explanation = 'restart at Deflate block %d (bit %d, output %d)' % (
            point.block_index, point.bit_offset, point.uncompressed_offset)
        if point.needs_history:
            explanation += '; needs history %d..%d' % (point.history_start, point.history_end)
        else:
            explanation += '; self-contained block, no prior output'

        if point.uncompressed_offset > checkpoint.offset:
            missing_state.append(
                'block %d starts at output %d, after acknowledgement %d'
                % (point.block_index, point.uncompressed_offset, checkpoint.offset))
        valid = not missing_compressed and not missing_state
        result.append(_Candidate(
            checkpoint_index=checkpoint_index,
            checkpoint_offset=checkpoint.offset,
            restart=point,
            read=(read,) if read.length else (),
            histories=tuple(histories),
            retained=tuple(retained),
            missing_compressed=missing_compressed,
            missing_state=tuple(missing_state),
            explanation=explanation,
            valid=valid,
        ))

    if (checkpoint.offset == member.uncompressed_size_actual
            or (member.compression == 8 and not member.restart_points)):
        # Nothing follows the acknowledgement; the plan only records the
        # identity and CRC so the receiver can confirm the member was complete.
        point = RestartPoint(
            member_index=member.index, member_name=member.name,
            block_index=-1, bit_offset=0, byte_offset=0, bit_in_byte=0,
            uncompressed_offset=checkpoint.offset, is_final=True,
            block_type=-1, needs_history=False,
            history_start=checkpoint.offset, history_end=checkpoint.offset,
        )
        result.append(_Candidate(
            checkpoint_index=checkpoint_index,
            checkpoint_offset=checkpoint.offset,
            restart=point, read=(), histories=(), retained=(),
            missing_compressed=(), missing_state=(),
            explanation='member is already complete at the acknowledgement',
            valid=True,
        ))
        return result

    if member.compression == 0:
        read = StoredRange(member.data_offset + checkpoint.offset, member.data_end)
        missing = _stored_missing((read,), evidence)
        point = RestartPoint(
            member_index=member.index, member_name=member.name, block_index=0,
            bit_offset=checkpoint.offset * 8, byte_offset=checkpoint.offset,
            bit_in_byte=0, uncompressed_offset=checkpoint.offset, is_final=True,
            block_type=0, needs_history=False, history_start=checkpoint.offset,
            history_end=checkpoint.offset,
        )
        result.append(_Candidate(
            checkpoint_index=checkpoint_index,
            checkpoint_offset=checkpoint.offset,
            restart=point,
            read=(read,) if read.length else (),
            histories=(),
            retained=(),
            missing_compressed=missing,
            missing_state=(),
            explanation='stored member: restart exactly at confirmed offset %d' % checkpoint.offset,
            valid=not missing,
        ))

    return result


def _checkpoint_supplied_problems(
    checkpoint: Checkpoint,
    member: MemberInfo,
) -> List[str]:
    problems: List[str] = []
    if checkpoint.offset > member.uncompressed_size_actual:
        problems.append(
            'acknowledgement %d exceeds member size %d'
            % (checkpoint.offset, member.uncompressed_size_actual))
    if checkpoint.identity is not None and checkpoint.identity != member.identity:
        problems.append(
            'checkpoint identity %r does not match member %r'
            % (checkpoint.identity, member.identity))
    if checkpoint.crc32 is not None:
        actual = _crc32_prefix(member, min(checkpoint.offset, member.uncompressed_size_actual))
        if actual != checkpoint.crc32:
            problems.append(
                'checkpoint CRC32 %#x does not match the original prefix %#x'
                % (checkpoint.crc32, actual))
    return problems


def _fill_checkpoint(checkpoint: Checkpoint, member: MemberInfo) -> Checkpoint:
    """Fill in member-derived CRC32 and identity the acknowledger omitted."""
    if not member.data:
        return checkpoint
    crc = checkpoint.crc32
    if crc is None:
        crc = _crc32_prefix(member, checkpoint.offset)
    identity = checkpoint.identity if checkpoint.identity is not None else member.identity
    return Checkpoint(
        member_index=checkpoint.member_index,
        offset=checkpoint.offset,
        label=checkpoint.label,
        crc32=crc,
        identity=identity,
    )


def _crc32_prefix(member: MemberInfo, length: int) -> int:
    """CRC32 of the first ``length`` uncompressed bytes of a member."""
    if member.compression == 0:
        return zlib.crc32(member.data[:length]) & 0xFFFFFFFF
    dobj = zlib.decompressobj(-zlib.MAX_WBITS)
    crc = zlib.crc32(b'')
    remaining = length
    pos = 0
    step = 65536
    while remaining > 0 and not dobj.eof:
        chunk = member.data[pos:pos + step]
        pos += len(chunk)
        if not chunk:
            break
        try:
            out = dobj.decompress(chunk, remaining)
        except zlib.error as e:
            raise EvidenceError('invalid Deflate stream: %s' % e)
        if out:
            crc = zlib.crc32(out, crc)
            remaining -= len(out)
        while dobj.unconsumed_tail and remaining > 0:
            try:
                out = dobj.decompress(dobj.unconsumed_tail, remaining)
            except zlib.error as e:
                raise EvidenceError('invalid Deflate stream: %s' % e)
            if not out:
                break
            crc = zlib.crc32(out, crc)
            remaining -= len(out)
    return crc & 0xFFFFFFFF


def _select_candidates(
    candidates_by_checkpoint: Sequence[Sequence[_Candidate]],
    allowed_history: Sequence[RetainedRange],
) -> Tuple[List[_Candidate], Tuple[RetainedRange, ...], Tuple[RetainedRange, ...]]:
    """Choose one candidate per checkpoint minimising the retained union.

    Each checkpoint is capped to a small shortlist: candidates are ranked by
    retained cost, compressed evidence size and recency.  This keeps the
    search bounded even for members with thousands of Deflate blocks, while
    first-fit over the shortlists and an explicit union cost at each step
    still shares ranges between checkpoints.
    """
    if any(not options for options in candidates_by_checkpoint):
        return [], (), ()

    shortlist_size = 8
    ordered = []
    for cp_candidates in candidates_by_checkpoint:
        valid = [c for c in cp_candidates if c.valid]
        if not valid:
            return [], (), ()
        valid.sort(key=lambda c: (
            _total(c.retained),
            len(c.read),
            -(c.restart.block_index),
        ))
        ordered.append(valid[:shortlist_size])

    chosen: List[_Candidate] = []
    retained: List[RetainedRange] = []
    for options in ordered:
        best = None
        best_key = None
        for rank, c in enumerate(options):
            union = _normalise_retained(retained + list(c.retained))
            key = (_total(union), rank)
            if best_key is None or key < best_key:
                best = c
                best_key = key
        if best is None:
            return [], (), ()
        chosen.append(best)
        retained = list(_normalise_retained(retained + list(best.retained)))

    outside = []
    for r in retained:
        if allowed_history and not _coverage(allowed_history, r.start, r.end):
            outside.append(r)
    return chosen, tuple(retained), _normalise_retained(outside)


def _unresumable(
    checkpoint: Checkpoint,
    member: MemberInfo,
    candidates: Sequence[_Candidate],
) -> UnresumableCheckpoint:
    missing_compressed: List[StoredRange] = []
    missing_state: List[str] = []
    for c in candidates:
        missing_compressed.extend(c.missing_compressed)
        missing_state.extend(c.missing_state)
    if not candidates:
        if member.compression not in (0, 8):
            missing_state = ['unsupported compression method %d' % member.compression]
        elif member.flags & 0x1:
            missing_state = ['encrypted member is not supported']
        elif member.compression == 8:
            missing_state = ['no Deflate block starts before confirmed offset %d' % checkpoint.offset]
        else:
            missing_state = ['member has no data']
    merged_missing = _merge_ranges(missing_compressed)
    lines = []
    if merged_missing:
        lines.append('missing original compressed bytes: ' +
                     ', '.join('%d..%d' % (r.start, r.end) for r in merged_missing))
    if missing_state:
        lines.append('missing state: ' + '; '.join(dict.fromkeys(missing_state)))
    return UnresumableCheckpoint(
        checkpoint=checkpoint,
        member_index=checkpoint.member_index,
        member_name=member.name,
        missing_compressed=merged_missing,
        missing_state=tuple(dict.fromkeys(missing_state)),
        explanation='; '.join(lines) or 'no viable restart',
    )


def make_resume_plan(
    index: ZipIndex,
    checkpoints: Iterable[Checkpoint],
    evidence: Iterable[StoredRange] = (),
    allowed_history: Iterable[RetainedRange] = (),
    budget: Optional[int] = None,
    supplied_history: Iterable[RetainedRange] = (),
) -> ResumePlan:
    """Build a resume plan for the given acknowledgement points.

    ``evidence`` lists the original compressed-volume ranges that may be read
    back.  ``allowed_history`` lists the uncompressed prefixes that the
    retention roster permits as pre-restart history.  The returned plan names
    the minimal union of uncompressed ranges to keep locally, and for each
    checkpoint states the restart block, the compressed bytes to fetch and the
    history source.
    """
    evidence = tuple(evidence)
    allowed_history = tuple(allowed_history)
    supplied_history = tuple(supplied_history)
    checkpoints = tuple(checkpoints)

    by_member: Dict[int, List[Tuple[int, Checkpoint]]] = {}
    for i, cp in enumerate(checkpoints):
        by_member.setdefault(cp.member_index, []).append((i, cp))

    all_chosen: List[_Candidate] = []
    all_unresumable: List[UnresumableCheckpoint] = []
    retained: List[RetainedRange] = []
    extra_history: List[RetainedRange] = []
    evidence_bytes = 0

    for member_index, items in sorted(by_member.items()):
        member = index.member(member_index)
        ordered_items = sorted(items, key=lambda item: item[1].offset)
        member_candidates: List[List[_Candidate]] = []

        for cp_index, cp in ordered_items:
            if not member.resumable:
                member_candidates.append([])
                continue
            effective_cp = _fill_checkpoint(cp, member)
            supplied_problems = _checkpoint_supplied_problems(effective_cp, member)
            if supplied_problems:
                invalid = _Candidate(
                    checkpoint_index=cp_index,
                    checkpoint_offset=effective_cp.offset,
                    restart=RestartPoint(
                        member_index=member.index, member_name=member.name,
                        block_index=-1, bit_offset=0, byte_offset=0, bit_in_byte=0,
                        uncompressed_offset=effective_cp.offset, is_final=True,
                        block_type=-1, needs_history=False,
                        history_start=effective_cp.offset, history_end=effective_cp.offset,
                    ),
                    read=(), histories=(), retained=(),
                    missing_compressed=(), missing_state=tuple(supplied_problems),
                    explanation='; '.join(supplied_problems), valid=False,
                )
                member_candidates.append([invalid])
                continue
            member_candidates.append(_restart_candidates_for(
                cp_index, effective_cp, member, evidence, allowed_history,
                supplied_history))

        for cp_index, cp, options in zip(
                [i for i, _ in ordered_items],
                [cp for _, cp in ordered_items],
                member_candidates):
            effective_cp = _fill_checkpoint(cp, member)
            if not any(c.valid for c in options):
                all_unresumable.append(_unresumable(effective_cp, member, options))
                continue

        if any(not any(c.valid for c in options) for options in member_candidates):
            continue

        chosen, member_retained, member_extra = _select_candidates(
            member_candidates, allowed_history)
        all_chosen.extend(chosen)
        retained.extend(member_retained)
        extra_history.extend(member_extra)
        for c in chosen:
            for r in c.read:
                evidence_bytes += r.length

    retained_final = _normalise_retained(retained)
    recipes: List[RestartRecipe] = []
    for c in all_chosen:
        original_checkpoint = checkpoints[c.checkpoint_index]
        member = index.member(original_checkpoint.member_index)
        checkpoint = _fill_checkpoint(original_checkpoint, member)
        read_ranges = tuple(c.read)
        retained_for_recipe = tuple(
            r for r in retained_final
            if r.start <= c.restart.history_end and r.end >= c.restart.history_start
        ) if c.restart.needs_history else ()
        recipes.append(RestartRecipe(
            checkpoint=checkpoint,
            member_index=checkpoint.member_index,
            member_name=member.name,
            resume_offset=checkpoint.offset,
            restart=c.restart,
            needs_history=c.restart.needs_history,
            history_start=c.restart.history_start,
            history_end=c.restart.history_end,
            history_source=(
                'none: block is self-contained' if not c.restart.needs_history else
                'local retained history %d..%d' % (c.restart.history_start, c.restart.history_end)
            ),
            read_ranges=read_ranges,
            retained=retained_for_recipe,
            checks=(
                'identity: local header at %d, name %r, data ends at %d' % (
                    member.local_header_offset, member.name, member.data_end),
                'restart at block %d (bit %d, output %d); drop replayed bytes before %d, '
                'and emit nothing at or before it' % (
                    c.restart.block_index, c.restart.bit_offset,
                    c.restart.uncompressed_offset, checkpoint.offset),
                'checkpoint CRC32 %s vs replayed confirmed prefix' % (
                    '%#x' % checkpoint.crc32 if checkpoint.crc32 is not None else 'NOT SUPPLIED'),
                'continue CRC32 over %d suffix bytes and compare with member CRC32 %#x' % (
                    member.uncompressed_size_actual - checkpoint.offset,
                    member.crc32_actual if member.uses_data_descriptor else member.crc32),
                'actual Deflate end must be %d, not a following same-name entry' % member.data_end,
            ),
        ))

    result = ResumePlan(
        members=index.members,
        checkpoints=tuple(_fill_checkpoint(cp, index.member(cp.member_index)) for cp in checkpoints),
        recipes=tuple(recipes),
        unresumable=tuple(all_unresumable),
        retained=retained_final,
        retained_bytes=_total(retained_final),
        evidence_bytes=evidence_bytes,
        allowed_history=tuple(allowed_history),
        extra_history=tuple(_normalise_retained(extra_history)),
        supplied_history=supplied_history,
    )
    if budget is not None and result.retained_bytes > budget:
        return replace(result, unresumable=result.unresumable + (
            UnresumableCheckpoint(
                checkpoint=checkpoints[0],
                member_index=-1,
                member_name='',
                missing_compressed=(),
                missing_state=('retention budget exceeded: need %d bytes, budget %d' % (
                    result.retained_bytes, budget),),
                explanation='retention budget exceeded: need %d bytes, budget %d' % (
                    result.retained_bytes, budget),
            ),
        ))
    return result


# ---------------------------------------------------------------------------
# Verification


@dataclass(frozen=True)
class VerificationResult:
    checkpoint: Checkpoint
    ok: bool
    resumed_offset: int
    bytes_after_ack: int
    crc32_after_ack: int
    actual_end: int
    problems: Tuple[str, ...]

    @property
    def explanation(self) -> str:
        if self.ok:
            return (
                'member %r can resume at offset %d; %d bytes follow the acknowledgement '
                'and CRC32 %#x reaches the member end at %d'
                % (self.checkpoint.member_index, self.resumed_offset,
                   self.bytes_after_ack, self.crc32_after_ack, self.actual_end)
            )
        return '; '.join(self.problems)


def _history_bytes(
    member: MemberInfo,
    restart: RestartPoint,
    supplied_history: Dict[Tuple[int, int, int], bytes],
    original_output: Optional[bytes],
) -> Tuple[bytes, str]:
    """Return the dictionary bytes for a restart and where they came from."""
    if not restart.needs_history or restart.history_end <= restart.history_start:
        return b'', 'none'
    key = (member.index, restart.history_start, restart.history_end)
    if key in supplied_history:
        data = supplied_history[key]
        if len(data) != restart.history_end - restart.history_start:
            raise EvidenceError('history length mismatch for %r' % (key,))
        return data, 'supplied evidence'
    if original_output is not None:
        return original_output[restart.history_start:restart.history_end], 'original member'
    raise EvidenceError(
        'history %d..%d is required but was not supplied' %
        (restart.history_start, restart.history_end))


def _restart_chunks(
    compressed: bytes,
    bit_in_byte: int,
    history: bytes,
):
    """Yield inflate output chunks from a block-aligned restart.

    Output is produced in bounded pieces and immediately handed to the
    caller, so a restart of a very large member does not materialise the
    whole uncompressed body.
    """
    shifted = _shift_bytes(compressed, bit_in_byte) if bit_in_byte else compressed
    kwargs: Dict[str, Any] = {}
    if history:
        kwargs['zdict'] = history
    dobj = zlib.decompressobj(-zlib.MAX_WBITS, **kwargs)
    pending = shifted
    step = 65536
    while not dobj.eof:
        try:
            out = dobj.decompress(pending, step)
        except zlib.error as e:
            raise EvidenceError('restart failed: %s' % e)
        pending = dobj.unconsumed_tail
        if out:
            yield out
        if not pending and not out:
            break
    if not dobj.eof:
        raise EvidenceError('restart did not reach the end of the Deflate stream')
    try:
        flushed = dobj.flush()
    except zlib.error as e:
        raise EvidenceError('restart failed: %s' % e)
    if flushed:
        yield flushed
    # Bytes after the stream are allowed only when they are the zero padding
    # introduced by shifting a bit-aligned start, never a following member.
    if dobj.unused_data and not (
            len(dobj.unused_data) <= 1 and sum(dobj.unused_data) == 0):
        raise EvidenceError(
            'restart left %d non-padding bytes after the Deflate stream'
            % len(dobj.unused_data))


def _restart_measure(
    compressed: bytes,
    bit_in_byte: int,
    history: bytes,
    drop_prefix: int,
) -> Tuple[int, int, int, int, int]:
    """Replay a restart while measuring it.

    Returns ``(total_size, dropped_crc, kept_crc, kept_size, end_offset)``.
    ``drop_prefix`` bytes at the start of the replay are the already-confirmed
    prefix and are not emitted; their CRC is still measured.  ``end_offset``
    is measured from the start of ``compressed`` to the end of the Deflate
    stream.
    """
    shifted = _shift_bytes(compressed, bit_in_byte) if bit_in_byte else compressed
    kwargs: Dict[str, Any] = {}
    if history:
        kwargs['zdict'] = history
    dobj = zlib.decompressobj(-zlib.MAX_WBITS, **kwargs)
    pending = shifted
    step = 65536
    total = 0
    dropped = 0
    dropped_crc = zlib.crc32(b'')
    kept_crc = zlib.crc32(b'')
    kept_size = 0

    def consume(chunk: bytes) -> None:
        nonlocal total, dropped, dropped_crc, kept_crc, kept_size
        if not chunk:
            return
        total += len(chunk)
        if dropped < drop_prefix:
            take = min(len(chunk), drop_prefix - dropped)
            dropped_crc = zlib.crc32(chunk[:take], dropped_crc)
            dropped += take
            chunk = chunk[take:]
        if chunk:
            kept_crc = zlib.crc32(chunk, kept_crc)
            kept_size += len(chunk)

    while not dobj.eof:
        try:
            out = dobj.decompress(pending, step)
        except zlib.error as e:
            raise EvidenceError('restart failed: %s' % e)
        pending = dobj.unconsumed_tail
        consume(out)
        if not pending and not out:
            break
    if not dobj.eof:
        raise EvidenceError('restart did not reach the end of the Deflate stream')
    try:
        consume(dobj.flush())
    except zlib.error as e:
        raise EvidenceError('restart failed: %s' % e)
    if dobj.unused_data and not (
            len(dobj.unused_data) <= 1 and sum(dobj.unused_data) == 0):
        raise EvidenceError(
            'restart left %d non-padding bytes after the Deflate stream'
            % len(dobj.unused_data))
    end_offset = len(shifted) - len(dobj.unused_data)
    return (total, dropped_crc & 0xFFFFFFFF, kept_crc & 0xFFFFFFFF,
            kept_size, end_offset)


def _read_recipe_compressed(
    stream: BinaryIO,
    member: MemberInfo,
    recipe: 'RestartRecipe',
) -> bytes:
    """Read the planned compressed suffix, starting at the restart byte."""
    base = member.data_offset + recipe.restart.byte_offset
    needed = StoredRange(base, member.data_end)
    missing = _stored_missing((needed,), recipe.read_ranges)
    if missing:
        raise EvidenceError('missing compressed bytes: %s' % (
            ', '.join('%d..%d' % (r.start, r.end) for r in missing)))
    return _read_exact(stream, base, member.data_end - base)


def verify_resume_plan(
    plan: ResumePlan,
    index: ZipIndex,
    volume: BinaryIO,
    supplied_history: Optional[Iterable[Tuple[int, int, int, bytes]]] = None,
    retained_data: Optional[Iterable[Tuple[int, int, int, bytes]]] = None,
) -> Tuple[VerificationResult, ...]:
    """Verify each recipe against the actual bytes of ``volume``.

    ``volume`` is a seekable binary stream holding the original
    compressed-volume regions named by the plan.  It is read only; this
    function never rewrites a member or emits already-confirmed bytes.

    ``supplied_history`` is an iterable of ``(member_index, start, end, data)``
    for uncompressed history supplied by the receiver instead of retained
    locally.  ``retained_data`` has the same shape and supplies the bytes the
    plan says are retained.  Both must be within the plan's permitted ranges.  A supplied range must also be allowed by the plan's retention
    roster, so this cannot smuggle in arbitrary or mismatched bytes.

    For each recipe this checks that the restart reproduces the whole member
    from the restart block onwards, that the checkpoint's confirmed CRC32
    matches the replayed prefix, that combining that prefix CRC32 with the
    resumed suffix CRC32 reaches the member's actual CRC32, and that the
    Deflate stream's real end equals the member evidence's end.
    """
    retained: Dict[Tuple[int, int, int], bytes] = {}
    for item in (retained_data or ()):
        member_index, start, end, data = item
        retained[(member_index, start, end)] = data

    supplied: Dict[Tuple[int, int, int], bytes] = {}
    for key, data in retained.items():
        supplied[key] = data
    for item in (supplied_history or ()):
        member_index, start, end, data = item
        supplied[(member_index, start, end)] = data

    permitted: List[RetainedRange] = (
        list(plan.allowed_history) + list(plan.supplied_history) + list(plan.retained))
    for key, data in supplied.items():
        if not any(r.start <= key[1] and key[2] <= r.end for r in permitted):
            raise EvidenceError(
                'supplied history %d..%d is not part of the plan' % (key[1], key[2]))

    results: List[VerificationResult] = []
    for recipe in plan.recipes:
        member = index.member(recipe.member_index)
        cp = recipe.checkpoint
        problems: List[str] = []

        if cp.identity is not None and cp.identity != member.identity:
            problems.append(
                'checkpoint identity %r does not match member %r' % (cp.identity, member.identity))
        if cp.offset > member.uncompressed_size_actual:
            problems.append(
                'acknowledgement %d exceeds member size %d'
                % (cp.offset, member.uncompressed_size_actual))

        if recipe.restart.block_index == -1:
            # The member was already complete at the acknowledgement; there
            # is nothing to replay and no compressed evidence needed.
            results.append(VerificationResult(
                cp, not problems, cp.offset, 0, 0, member.data_end, tuple(problems)))
            continue

        if member.compression == 0:
            try:
                data_bytes = _read_exact(volume, member.data_offset, member.data_end - member.data_offset)
            except EvidenceError as e:
                results.append(VerificationResult(
                    cp, False, recipe.resume_offset, 0, 0, member.member_end, (str(e),)))
                continue
            stored_prefix_crc = zlib.crc32(data_bytes[:cp.offset]) & 0xFFFFFFFF
            suffix = data_bytes[recipe.resume_offset:]
            suffix_crc = zlib.crc32(suffix) & 0xFFFFFFFF
            problems = []
            if cp.crc32 is not None and stored_prefix_crc != cp.crc32:
                problems.append('acknowledged CRC32 mismatch')
            expected_crc = member.crc32_actual if member.uses_data_descriptor else member.crc32
            if crc32_combine(cp.crc32 if cp.crc32 is not None else stored_prefix_crc,
                             suffix_crc, len(suffix)) != expected_crc:
                problems.append('stored suffix CRC32 does not reach member CRC32')
            if recipe.resume_offset != cp.offset:
                problems.append('stored resume must start exactly at the acknowledgement')
            results.append(VerificationResult(
                cp, not problems, recipe.resume_offset, len(suffix), suffix_crc,
                member.member_end, tuple(problems)))
            continue

        try:
            compressed = _read_recipe_compressed(volume, member, recipe)
            history, source = _history_bytes(member, recipe.restart, supplied, None)
            if source == 'supplied evidence':
                key = (member.index, recipe.restart.history_start, recipe.restart.history_end)
                roster_ranges = plan.allowed_history + plan.supplied_history + plan.retained
                if not _coverage(roster_ranges, key[1], key[2]):
                    raise EvidenceError(
                        'supplied history %d..%d is not allowed by the retention roster'
                        % (key[1], key[2]))
            if cp.offset < recipe.restart.uncompressed_offset:
                raise EvidenceError(
                    'acknowledgement %d precedes restart output %d'
                    % (cp.offset, recipe.restart.uncompressed_offset))
            drop_prefix = cp.offset - recipe.restart.uncompressed_offset
            (replayed_size, replayed_prefix_crc, suffix_crc,
             suffix_size, end_offset) = _restart_measure(
                compressed, recipe.restart.bit_in_byte, history, drop_prefix)
        except EvidenceError as e:
            results.append(VerificationResult(
                cp, False, recipe.resume_offset, 0, 0, member.member_end, (str(e),)))
            continue

        expected_len = member.uncompressed_size_actual - recipe.restart.uncompressed_offset
        if replayed_size != expected_len:
            problems.append(
                'restart produced %d bytes but %d were expected from output offset %d'
                % (replayed_size, expected_len, recipe.restart.uncompressed_offset))

        prefix_fully_replayed = (
            recipe.restart.uncompressed_offset == 0 or
            drop_prefix == replayed_size)
        if (cp.crc32 is not None
                and prefix_fully_replayed
                and replayed_prefix_crc != cp.crc32):
            problems.append(
                'acknowledged CRC32 %#x does not match the replayed bytes before '
                'the acknowledgement (%#x)' % (cp.crc32, replayed_prefix_crc))

        # The receiver already holds confirmed bytes up to cp.offset, so the
        # continuation is CRC(cp prefix) combined with the freshly resumed
        # suffix.
        prefix_crc: Optional[int] = cp.crc32
        if prefix_crc is None:
            problems.append(
                'checkpoint CRC32 for the confirmed prefix was not supplied')
            prefix_crc = replayed_prefix_crc

        expected_crc = member.crc32_actual if member.uses_data_descriptor else member.crc32
        whole_crc = crc32_combine(prefix_crc, suffix_crc, suffix_size)
        if whole_crc != expected_crc:
            problems.append(
                'checkpoint CRC32 continued over %d suffix bytes gives %#x, '
                'but the member CRC32 is %#x'
                % (suffix_size, whole_crc, expected_crc))

        base = member.data_offset + recipe.restart.byte_offset
        actual_end = base + end_offset
        if actual_end != member.data_end:
            problems.append(
                'actual Deflate end is %d but the member evidence declares %d; '
                'possibly a following same-name entry was used'
                % (actual_end, member.data_end))

        results.append(VerificationResult(
            checkpoint=cp,
            ok=not problems,
            resumed_offset=recipe.resume_offset,
            bytes_after_ack=suffix_size,
            crc32_after_ack=suffix_crc,
            actual_end=actual_end,
            problems=tuple(problems),
        ))
    return tuple(results)


def crc32_combine(crc_a: int, crc_b: int, length_b: int) -> int:
    """Combine two CRC32 values, as if ``a`` preceded ``b``."""
    if length_b < 0:
        raise ValueError('negative length')
    if length_b == 0:
        return crc_a

    def times(mat: Sequence[int], vec: int) -> int:
        out = 0
        i = 0
        while vec:
            if vec & 1:
                out ^= mat[i]
            vec >>= 1
            i += 1
        return out

    def square(mat: Sequence[int]) -> List[int]:
        return [times(mat, mat[i]) for i in range(32)]

    odd = [0] * 32
    odd[0] = 0xEDB88320
    row = 1
    for i in range(1, 32):
        odd[i] = row
        row <<= 1

    even = square(odd)
    odd = square(even)

    n = length_b
    while True:
        even = square(odd)
        if n & 1:
            crc_a = times(even, crc_a)
        n >>= 1
        if n == 0:
            break
        odd = square(even)
        if n & 1:
            crc_a = times(odd, crc_a)
        n >>= 1
        if n == 0:
            break

    return crc_a ^ crc_b
