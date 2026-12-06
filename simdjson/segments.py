"""Segment-claim handoff reading for versioned NDJSON volumes.

Quality inspection distributes one immutable NDJSON *volume version* across
byte segments chosen by storage blocks.  A segment boundary may land inside a
CRLF, inside a multi-byte UTF-8 character, or in the middle of a long record.
This module provides the handoff layer around :mod:`simdjson`:

* :class:`Volume` indexes physical lines and byte segments for one volume
  version.  A record is owned by the segment that contains its first original
  byte; the owning claim may read past its segment end to finish that record.
* :class:`SegmentHandoff` is the thread-safe coordinator.  Workers claim a
  segment with :meth:`SegmentHandoff.claim`, parse each owned line with
  pysimdjson (native Python values via ``Parser.parse(..., recursive=True)``)
  and acknowledge actual physical lines individually.
* Every :class:`Record` carries the physical line number, the original
  half-open byte interval, the volume version and the segment that processed
  it, for values, rejections and confirmed-empty lines alike.  ``null`` is a
  real value (``kind='value'`` with ``value=None``); blank lines are
  ``kind='empty'`` and only advance coverage.
* :attr:`SegmentHandoff.published` is the ordered output, released only up to
  the longest contiguous prefix of confirmed lines, so segments may finish out
  of order.
* :class:`ResumeCheckpoint` is an HMAC-signed continuation position that names
  the exact next physical line and byte offset; it is bound to one volume
  version, so an old claim or checkpoint can never resume a new version.

The whole volume is never parsed into Python objects up front: only the lines
inside a claimed segment (plus the read-ahead bytes needed to close a record
that started there) are handed to pysimdjson.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json as _json
import os
import threading
import time
import uuid
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

try:  # pragma: no cover - the extension is always present in the shipped env
    import csimdjson as _csimdjson
except ImportError:  # pragma: no cover
    _csimdjson = None

__all__ = [
    "BOM",
    "DEFAULT_MAX_RECORD_BYTES",
    "RecordKind",
    "RejectCode",
    "ByteRange",
    "PhysicalLine",
    "SegmentSpec",
    "Record",
    "Confirmation",
    "ClaimToken",
    "ConfirmedRange",
    "MergedRange",
    "ResumeCheckpoint",
    "ResumePlan",
    "Volume",
    "SegmentHandoff",
    "Claim",
    "OrderedPublisher",
    "SegmentHandoffError",
    "VolumeVersionError",
    "ClaimError",
    "StaleClaimError",
    "CheckpointError",
    "ResumeTokenError",
    "build_handoff",
    "claim_segment",
    "read_segment",
    "read_all_segments",
    "read_segmented_ndjson",
    "iter_segmented_ndjson",
    "segmented_records",
    "order_records",
    "parse_record_bytes",
    "SegmentReader",
    "SegmentHandoffReader",
    "HandoffReader",
    "HandoffSegmentReader",
    "NdjsonSegmentReader",
    "SegmentCoordinator",
    "VolumeHandoff",
    "SegmentedReader",
    "SegmentedNDJSONReader",
    "NDJSONSegmentReader",
    "NDJSONHandoffReader",
    "SegmentFileReader",
    "SegmentClaim",
    "SegmentClaimReader",
    "ClaimReader",
    "ClaimTicket",
    "SegmentClaimToken",
    "LineRecord",
    "SegmentRecord",
    "SegmentResult",
    "ProvenancedRecord",
    "VolumeVersion",
    "NdjsonVolume",
    "NDJSONVolume",
    "NdjsonVolumeVersion",
    "ResumeToken",
    "Checkpoint",
    "CheckpointToken",
    "SignedCheckpoint",
]

BOM = b"\xef\xbb\xbf"
DEFAULT_MAX_RECORD_BYTES = 1_000_000

BytesLike = Union[bytes, bytearray, memoryview]
RangeLike = Union["ByteRange", Tuple[int, int], Sequence[int]]
SecretLike = Union[bytes, str, None]


class RecordKind(str, Enum):
    """Outcome of processing one physical NDJSON line."""

    VALUE = "value"
    REJECTED = "rejected"
    EMPTY = "empty"


class RejectCode(str, Enum):
    """Stable machine-readable rejection reasons."""

    TOO_LONG = "record_too_long"
    INVALID_JSON = "invalid_json"
    INVALID_UTF8 = "invalid_utf8"
    UNEXPECTED_BOM = "unexpected_bom"


class SegmentHandoffError(Exception):
    """Base class for segment handoff failures."""


class VolumeVersionError(SegmentHandoffError):
    """A volume version does not match the supplied claim or checkpoint."""


class ClaimError(SegmentHandoffError):
    """A segment claim cannot be used."""


class StaleClaimError(ClaimError, VolumeVersionError):
    """A claim or checkpoint belongs to a different (usually older) volume."""


class CheckpointError(SegmentHandoffError):
    """A resume checkpoint is malformed, unsigned or misplaced."""


class ResumeTokenError(CheckpointError):
    """A resume token could not be decoded or verified."""


class ByteRange(namedtuple("_ByteRange", ("start", "end"))):
    """Half-open byte interval ``[start, end)`` in the original volume."""

    __slots__ = ()

    @property
    def length(self) -> int:
        return self.end - self.start

    def contains(self, offset: int) -> bool:
        return self.start <= offset < self.end

    def as_tuple(self) -> Tuple[int, int]:
        return (self.start, self.end)

    def __str__(self) -> str:
        return f"[{self.start}, {self.end})"


def _as_range(value: RangeLike) -> ByteRange:
    if isinstance(value, ByteRange):
        return value
    if isinstance(value, SegmentSpec):  # type: ignore[misc]
        return ByteRange(value.start, value.end)
    if isinstance(value, Mapping):
        return ByteRange(int(value["start"]), int(value["end"]))
    pair = tuple(value)
    if len(pair) != 2:
        raise ValueError(f"a byte range must have exactly two endpoints, got {value!r}")
    return ByteRange(int(pair[0]), int(pair[1]))


@dataclass(frozen=True)
class PhysicalLine:
    """One physical line of the original byte volume.

    ``start`` is the offset of the line's first original byte.  ``content_end``
    is the exclusive end of the line content, excluding a trailing CRLF/LF
    terminator.  ``end`` is the offset immediately after the terminator (the
    start of the next physical line).
    """

    number: int
    start: int
    content_end: int
    terminator: bytes

    @property
    def end(self) -> int:
        return self.content_end + len(self.terminator)

    @property
    def span(self) -> ByteRange:
        """Interval of the record line bytes, excluding the line ending."""

        return ByteRange(self.start, self.content_end)

    @property
    def line_span(self) -> ByteRange:
        """Interval covering the line including its CRLF/LF terminator."""

        return ByteRange(self.start, self.end)


@dataclass(frozen=True)
class SegmentSpec:
    """A byte segment assigned to one worker."""

    index: int
    start: int
    end: int

    @property
    def span(self) -> ByteRange:
        return ByteRange(self.start, self.end)

    @property
    def length(self) -> int:
        return self.end - self.start

    def contains(self, offset: int) -> bool:
        return self.start <= offset < self.end


@dataclass(frozen=True)
class Record:
    """One provenanced line outcome.

    ``kind`` is ``"value"`` (a pysimdjson native value, including ``None`` for
    a JSON ``null``), ``"empty"`` (a blank/whitespace-only physical line that
    was confirmed without a value), or ``"rejected"`` (an over-wide or invalid
    line, with ``reason_code`` and ``reason``).
    """

    kind: str
    line: int
    start: int
    end: int
    volume_id: str
    segment: int
    value: Any = None
    reason: Optional[str] = None
    reason_code: Optional[str] = None
    claim_id: Optional[str] = None
    worker: Optional[str] = None
    attempt: int = 0
    parse_start: Optional[int] = None
    parse_end: Optional[int] = None
    term_end: Optional[int] = None

    @property
    def span(self) -> ByteRange:
        """Original half-open byte interval of the physical record line."""

        return ByteRange(self.start, self.end)

    byte_range = span
    range = span
    interval = span
    position = span
    offsets = span

    @property
    def line_span(self) -> ByteRange:
        """Interval covering the whole physical line including its CRLF/LF."""

        return ByteRange(self.start, self.term_end if self.term_end is not None else self.end)

    full_span = line_span
    physical_span = line_span

    @property
    def parse_span(self) -> ByteRange:
        """Exact bytes handed to pysimdjson (volume-start BOM excluded)."""

        if self.parse_start is None or self.parse_end is None:
            return self.span
        return ByteRange(self.parse_start, self.parse_end)

    @property
    def line_number(self) -> int:
        return self.line

    lineno = line_number
    physical_line = line_number

    @property
    def offset(self) -> int:
        return self.start

    byte_offset = offset
    start_offset = offset

    @property
    def volume(self) -> str:
        return self.volume_id

    version = volume
    volume_version = volume

    @property
    def segment_index(self) -> int:
        return self.segment

    segment_id = segment_index
    seg = segment_index

    @property
    def status(self) -> str:
        return self.kind

    outcome = status

    @property
    def is_value(self) -> bool:
        return self.kind == RecordKind.VALUE.value

    @property
    def is_empty(self) -> bool:
        return self.kind == RecordKind.EMPTY.value

    @property
    def is_rejected(self) -> bool:
        return self.kind == RecordKind.REJECTED.value

    @property
    def accepted(self) -> bool:
        return self.kind != RecordKind.REJECTED.value

    ok = accepted

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "line": self.line,
            "line_number": self.line,
            "start": self.start,
            "end": self.end,
            "span": self.span.as_tuple(),
            "byte_range": self.span.as_tuple(),
            "volume_id": self.volume_id,
            "volume": self.volume_id,
            "segment": self.segment,
            "segment_index": self.segment,
            "value": self.value,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "claim_id": self.claim_id,
            "worker": self.worker,
            "attempt": self.attempt,
        }

    def __getitem__(self, key: str) -> Any:
        if key in ("span", "byte_range", "range", "interval", "position"):
            return self.span
        if key in ("line", "line_number", "lineno", "physical_line"):
            return self.line
        if key in ("volume_id", "volume", "version", "volume_version"):
            return self.volume_id
        if key in ("segment", "segment_index", "segment_id", "seg"):
            return self.segment
        if key in ("kind", "status", "outcome"):
            return self.kind
        if key in ("error", "message"):
            return self.reason
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        try:
            self[key]
        except KeyError:
            return False
        return True


@dataclass(frozen=True)
class Confirmation:
    """Fine-grained acknowledgement of one actual physical line."""

    line: int
    claim_id: str
    worker: Optional[str]
    attempt: int
    confirmed_at: float


@dataclass(frozen=True)
class ClaimToken:
    """The handoff certificate held by a worker for one segment claim."""

    volume_id: str
    segment: int
    claim_id: str
    worker: Optional[str]
    attempt: int
    issued_at: float

    @property
    def token(self) -> str:
        return f"{self.volume_id}:seg{self.segment}:{self.claim_id}:a{self.attempt}"

    def belongs_to(self, volume: "Volume") -> bool:
        return self.volume_id == volume.volume_id

    def ensure_volume(self, volume: "Volume") -> None:
        if not self.belongs_to(volume):
            raise StaleClaimError(
                f"claim token {self.token} belongs to volume {self.volume_id!r}, "
                f"not {volume.volume_id!r}; claim certificates are scoped to one volume version"
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "segment": self.segment,
            "claim_id": self.claim_id,
            "worker": self.worker,
            "attempt": self.attempt,
            "issued_at": self.issued_at,
            "token": self.token,
        }


@dataclass(frozen=True)
class ConfirmedRange:
    """A contiguous run of confirmed lines inside one segment."""

    segment: int
    first_line: int
    last_line: int
    start: int
    end: int

    @property
    def line_count(self) -> int:
        return self.last_line - self.first_line + 1

    @property
    def span(self) -> ByteRange:
        return ByteRange(self.start, self.end)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "segment": self.segment,
            "first_line": self.first_line,
            "last_line": self.last_line,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class MergedRange:
    """A contiguous confirmed run across segment boundaries."""

    first_line: int
    last_line: int
    start: int
    end: int
    segments: Tuple[int, ...]

    @property
    def line_count(self) -> int:
        return self.last_line - self.first_line + 1

    @property
    def span(self) -> ByteRange:
        return ByteRange(self.start, self.end)


def _resolve_limit(
    max_record_bytes: Optional[int],
    record_limit: Optional[int],
    max_line_bytes: Optional[int],
    limit: Optional[int],
    batch_size: Optional[int],
    max_capacity: Optional[int],
) -> int:
    for candidate in (
        max_record_bytes,
        record_limit,
        max_line_bytes,
        limit,
        batch_size,
        max_capacity,
    ):
        if candidate is not None:
            try:
                value = int(candidate)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"record size limit must be an integer, got {candidate!r}") from exc
            if value < 1:
                raise ValueError("record size limit must be at least 1 byte")
            return value
    return DEFAULT_MAX_RECORD_BYTES


def _coerce_bytes(data: BytesLike) -> bytes:
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, bytes):
        return data
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    raise TypeError("volume data must be bytes, bytearray or memoryview")


class Volume:
    """One immutable version of an NDJSON original volume.

    The volume keeps the original bytes, the physical line index and the
    storage-block segment layout.  It performs byte-level scanning only; no
    JSON document is parsed while constructing a volume.
    """

    def __init__(
        self,
        data: BytesLike,
        *,
        volume_id: Optional[str] = None,
        version: Optional[str] = None,
        name: Optional[str] = None,
        boundaries: Sequence[int] = (),
        cuts: Sequence[int] = (),
        segment_bounds: Sequence[int] = (),
        bounds: Sequence[int] = (),
        segments: Sequence[RangeLike] = (),
        max_record_bytes: Optional[int] = None,
        record_limit: Optional[int] = None,
        max_line_bytes: Optional[int] = None,
        limit: Optional[int] = None,
        batch_size: Optional[int] = None,
        max_capacity: Optional[int] = None,
    ) -> None:
        self._data = _coerce_bytes(data)
        identifier = volume_id if volume_id is not None else version
        self.volume_id = str(identifier) if identifier is not None else f"volume-{uuid.uuid4().hex[:12]}"
        self.version = self.volume_id
        self.name = name
        self.max_record_bytes = _resolve_limit(
            max_record_bytes,
            record_limit,
            max_line_bytes,
            limit,
            batch_size,
            max_capacity,
        )
        self.lines: Tuple[PhysicalLine, ...] = self._scan_lines()
        cut_offsets = boundaries or cuts or segment_bounds or bounds
        self.segments: Tuple[SegmentSpec, ...] = self._build_segments(cut_offsets, segments)
        self._segment_starts = tuple(segment.start for segment in self.segments)
        self.owner_of_line: Dict[int, int] = {}
        self.lines_by_segment: Dict[int, List[PhysicalLine]] = {
            segment.index: [] for segment in self.segments
        }
        for line in self.lines:
            owner = self.segment_index_at(line.start)
            self.owner_of_line[line.number] = owner
            self.lines_by_segment[owner].append(line)

    @classmethod
    def from_blocks(
        cls,
        blocks: Sequence[BytesLike],
        *,
        volume_id: Optional[str] = None,
        **kwargs: Any,
    ) -> "Volume":
        """Build a volume whose storage blocks become one segment each."""

        chunks = [_coerce_bytes(block) for block in blocks]
        data = b"".join(chunks)
        segments: List[ByteRange] = []
        offset = 0
        for chunk in chunks:
            segments.append(ByteRange(offset, offset + len(chunk)))
            offset += len(chunk)
        return cls(data, volume_id=volume_id, segments=segments, **kwargs)

    def derive(
        self,
        data: BytesLike,
        *,
        volume_id: Optional[str] = None,
        version: Optional[str] = None,
        name: Optional[str] = None,
        max_record_bytes: Optional[int] = None,
        **kwargs: Any,
    ) -> "Volume":
        """Create a new volume version with the same segment layout."""

        return Volume(
            data,
            volume_id=volume_id,
            version=version,
            name=name if name is not None else self.name,
            segments=[segment.span for segment in self.segments],
            max_record_bytes=self.max_record_bytes if max_record_bytes is None else max_record_bytes,
            **kwargs,
        )

    @property
    def data(self) -> bytes:
        return self._data

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def nbytes(self) -> int:
        return len(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return (
            f"Volume(volume_id={self.volume_id!r}, bytes={len(self._data)}, "
            f"lines={len(self.lines)}, segments={len(self.segments)})"
        )

    def _scan_lines(self) -> Tuple[PhysicalLine, ...]:
        data = self._data
        lines: List[PhysicalLine] = []
        position = 0
        number = 1
        while position < len(data):
            newline = data.find(b"\n", position)
            if newline == -1:
                lines.append(PhysicalLine(number, position, len(data), b""))
                break
            if newline > position and data[newline - 1] == 0x0D:
                content_end = newline - 1
                terminator = b"\r\n"
            else:
                content_end = newline
                terminator = b"\n"
            lines.append(PhysicalLine(number, position, content_end, terminator))
            position = newline + 1
            number += 1
        return tuple(lines)

    def _build_segments(
        self,
        boundaries: Sequence[int],
        explicit: Sequence[RangeLike],
    ) -> Tuple[SegmentSpec, ...]:
        total = len(self._data)
        if explicit:
            ranges = [_as_range(item) for item in explicit]
            normalized: List[SegmentSpec] = []
            for index, span in enumerate(ranges):
                if span.start < 0 or span.end > total or span.start >= span.end:
                    raise VolumeVersionError(
                        f"segment {index} range {span} is outside volume [0, {total}) or empty"
                    )
                normalized.append(SegmentSpec(index, span.start, span.end))
            if normalized:
                if normalized[0].start != 0:
                    raise VolumeVersionError(
                        f"first segment must start at offset 0, got {normalized[0].start}"
                    )
                if normalized[-1].end != total:
                    raise VolumeVersionError(
                        f"last segment must end at volume length {total}, got {normalized[-1].end}"
                    )
                for previous, current in zip(normalized, normalized[1:]):
                    if previous.end != current.start:
                        raise VolumeVersionError(
                            f"segments {previous.index} and {current.index} are not contiguous: "
                            f"{previous.span} then {current.span}"
                        )
            return tuple(normalized)

        cuts = sorted({int(cut) for cut in boundaries})
        cuts = [cut for cut in cuts if 0 < cut < total]
        endpoints = [0, *cuts, total]
        segments: List[SegmentSpec] = []
        for index, (start, end) in enumerate(zip(endpoints, endpoints[1:])):
            segments.append(SegmentSpec(index, start, end))
        return tuple(segments)

    def segment_index_at(self, offset: int) -> int:
        if not self.segments:
            raise VolumeVersionError("volume has no segments")
        if offset < 0 or offset > len(self._data):
            raise VolumeVersionError(f"offset {offset} is outside volume [0, {len(self._data)}]")
        index = -1
        for candidate, start in enumerate(self._segment_starts):
            if start <= offset:
                index = candidate
            else:
                break
        return index

    def segment(self, index: int) -> SegmentSpec:
        try:
            return self.segments[index]
        except IndexError as exc:
            raise ClaimError(f"segment {index} does not exist (have {len(self.segments)})") from exc

    def line(self, number: int) -> PhysicalLine:
        try:
            return self.lines[number - 1]
        except IndexError as exc:
            raise VolumeVersionError(f"physical line {number} does not exist (have {len(self.lines)})") from exc

    def read_range(self, start: int, end: int) -> bytes:
        if start < 0 or end > len(self._data) or start > end:
            raise VolumeVersionError(f"cannot read range [{start}, {end}) in volume of {len(self._data)} bytes")
        return self._data[start:end]

    def line_bytes(self, line: PhysicalLine) -> bytes:
        """Return the original line content (CRLF/LF excluded)."""

        return self._data[line.start:line.content_end]

    def record_bytes(self, line: PhysicalLine) -> Tuple[bytes, bool, int]:
        """Return ``(bytes handed to the parser, bom_skipped, parse_start)``.

        A UTF-8 BOM is framing only when it is the very first bytes of the
        whole volume (physical line 1 at offset 0).  The same three bytes on
        any other line are left in place so the policy layer rejects them.
        """

        raw = self._data[line.start:line.content_end]
        parse_start = line.start
        bom_skipped = False
        if line.number == 1 and line.start == 0 and raw.startswith(BOM):
            raw = raw[len(BOM):]
            parse_start = line.start + len(BOM)
            bom_skipped = True
        return raw, bom_skipped, parse_start


def parse_record_bytes(raw: bytes, parser: Optional[Any] = None) -> Any:
    """Parse one record's bytes with pysimdjson and return a native value."""

    if parser is None:
        if _csimdjson is not None:
            parser = _csimdjson.Parser()
        else:  # pragma: no cover
            import simdjson as _simdjson

            parser = _simdjson.Parser()
    return parser.parse(raw, recursive=True)


class OrderedPublisher:
    """Tracks confirmed line outcomes and releases the contiguous prefix.

    The publisher is intentionally independent of the claim machinery so that
    workers which return batches out of process can feed it directly.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: Dict[int, Record] = {}
        self._confirmed: set = set()
        self._published: List[Record] = []
        self._frontier = 0
        self._listeners: List[Callable[[Record], None]] = []

    def add_listener(self, listener: Callable[[Record], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def submit(self, record: Record, *, confirmed: bool = True) -> List[Record]:
        """Store a line outcome and optionally confirm it.

        Returns the records newly released into ordered publication.
        """

        newly_published: List[Record] = []
        with self._lock:
            existing = self._records.get(record.line)
            if existing is None or record.line not in self._confirmed:
                self._records[record.line] = record
            if confirmed:
                self._confirmed.add(record.line)
                while self._frontier + 1 in self._confirmed:
                    self._frontier += 1
                    published = self._records[self._frontier]
                    self._published.append(published)
                    newly_published.append(published)
            listeners = list(self._listeners)
        for published in newly_published:
            for listener in listeners:
                listener(published)
        return newly_published

    def confirm(self, line: int) -> Optional[Record]:
        with self._lock:
            if line in self._confirmed:
                return self._records.get(line)
            if line not in self._records:
                raise SegmentHandoffError(f"cannot confirm line {line}: no processed record")
            self._confirmed.add(line)
            newly: List[Record] = []
            while self._frontier + 1 in self._confirmed:
                self._frontier += 1
                published = self._records[self._frontier]
                self._published.append(published)
                newly.append(published)
            listeners = list(self._listeners)
        for published in newly:
            for listener in listeners:
                listener(published)
        return self._records[line]

    @property
    def frontier_line(self) -> int:
        with self._lock:
            return self._frontier

    @property
    def published(self) -> Tuple[Record, ...]:
        with self._lock:
            return tuple(self._published)

    def records(self) -> Tuple[Record, ...]:
        with self._lock:
            return tuple(self._records.get(number) for number in sorted(self._records))

    def is_confirmed(self, line: int) -> bool:
        with self._lock:
            return line in self._confirmed


@dataclass(frozen=True)
class ResumeCheckpoint:
    """A signed, version-bound continuation position.

    ``next_line`` is the 1-based physical line where reading must continue and
    ``next_offset`` is that line's first original byte.  ``ranges`` carries
    the signed confirmed runs per segment so a resumed worker can skip lines
    already acknowledged (their values remain with the workers that produced
    them).
    """

    volume_id: str
    next_line: int
    next_offset: int
    published_through: int
    ranges: Tuple[Dict[str, int], ...] = ()
    created_at: float = field(default_factory=time.time)
    nonce: str = field(default_factory=lambda: uuid.uuid4().hex)
    signature: str = ""
    checkpoint_format: int = 1

    def _canonical_payload(self) -> bytes:
        payload = {
            "format": self.checkpoint_format,
            "volume_id": self.volume_id,
            "next_line": self.next_line,
            "next_offset": self.next_offset,
            "published_through": self.published_through,
            "ranges": list(self.ranges),
            "created_at": self.created_at,
            "nonce": self.nonce,
        }
        return _json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _key_bytes(secret: SecretLike) -> bytes:
        if secret is None:
            raise CheckpointError("a signing secret is required to sign or verify a resume checkpoint")
        return secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)

    def sign(self, secret: SecretLike) -> "ResumeCheckpoint":
        key = self._key_bytes(secret)
        signature = hmac.new(key, self._canonical_payload(), hashlib.sha256).hexdigest()
        return replace(self, signature=signature)

    def verify(self, secret: SecretLike) -> bool:
        if not self.signature:
            return False
        key = self._key_bytes(secret)
        expected = hmac.new(key, self._canonical_payload(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, self.signature)

    def require_valid(self, secret: SecretLike) -> None:
        if not self.verify(secret):
            raise ResumeTokenError("resume checkpoint signature verification failed")

    def encode(self, secret: SecretLike) -> str:
        signed = self.sign(secret) if not self.signature else self
        envelope = {
            "volume_id": signed.volume_id,
            "next_line": signed.next_line,
            "next_offset": signed.next_offset,
            "published_through": signed.published_through,
            "ranges": list(signed.ranges),
            "created_at": signed.created_at,
            "nonce": signed.nonce,
            "signature": signed.signature,
            "format": signed.checkpoint_format,
        }
        raw = _json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @classmethod
    def decode(cls, token: str, secret: SecretLike) -> "ResumeCheckpoint":
        try:
            raw = base64.urlsafe_b64decode(token.encode("ascii") + b"=" * (-len(token) % 4))
            envelope = _json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ResumeTokenError(f"malformed resume token: {exc}") from exc
        try:
            checkpoint = cls(
                volume_id=envelope["volume_id"],
                next_line=int(envelope["next_line"]),
                next_offset=int(envelope["next_offset"]),
                published_through=int(envelope["published_through"]),
                ranges=tuple(envelope.get("ranges", ())),
                created_at=float(envelope.get("created_at", time.time())),
                nonce=str(envelope.get("nonce", "")),
                signature=str(envelope.get("signature", "")),
                checkpoint_format=int(envelope.get("format", 1)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ResumeTokenError(f"malformed resume checkpoint fields: {exc}") from exc
        checkpoint.require_valid(secret)
        return checkpoint


@dataclass(frozen=True)
class ResumePlan:
    """Verified continuation position and the claim that starts there."""

    handoff: "SegmentHandoff"
    checkpoint: ResumeCheckpoint
    next_line: int
    next_offset: int
    next_segment: int
    skip_lines: frozenset

    def claim(self, worker: Optional[str] = None, claim_id: Optional[str] = None) -> "Claim":
        return self.handoff.claim(
            self.next_segment,
            worker=worker,
            claim_id=claim_id,
            skip_lines=self.skip_lines,
            start_line=self.next_line,
        )

    def run(self, worker: Optional[str] = None, *, confirm: bool = True) -> List[Record]:
        return self.claim(worker=worker).run(confirm=confirm)


class Claim:
    """A worker's claim on one segment of one volume version.

    Processing ascends the physical lines owned by the segment.  Lines that
    are already confirmed in the shared handoff ledger (or covered by a
    signed resume checkpoint) are skipped, so a re-claim only fills the
    unconfirmed actual lines.
    """

    def __init__(
        self,
        handoff: "SegmentHandoff",
        segment: SegmentSpec,
        *,
        worker: Optional[str],
        claim_id: str,
        attempt: int,
        skip_lines: Iterable[int] = (),
        start_line: Optional[int] = None,
    ) -> None:
        self.handoff = handoff
        self.volume = handoff.volume
        self.segment = segment
        self.index = segment.index
        self.worker = worker
        self.claim_id = claim_id
        self.attempt = attempt
        self.token = ClaimToken(
            volume_id=self.volume.volume_id,
            segment=segment.index,
            claim_id=claim_id,
            worker=worker,
            attempt=attempt,
            issued_at=time.time(),
        )
        self._skip_lines = frozenset(skip_lines)
        self._start_line = start_line
        self._parser: Any = None
        self._produced: List[Record] = []
        self._confirmed_lines: set = set()
        self._closed = False

    def __repr__(self) -> str:
        return (
            f"Claim(volume={self.volume.volume_id!r}, segment={self.index}, "
            f"claim_id={self.claim_id!r}, attempt={self.attempt}, worker={self.worker!r})"
        )

    def __iter__(self) -> Iterator[Record]:
        return self.iter_records(confirm=True)

    def __enter__(self) -> "Claim":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True
        self._parser = None

    @property
    def produced(self) -> Tuple[Record, ...]:
        return tuple(self._produced)

    records = produced

    @property
    def confirmed_lines(self) -> Tuple[int, ...]:
        return tuple(sorted(self._confirmed_lines))

    def _parser_instance(self) -> Any:
        if self._parser is None:
            if _csimdjson is not None:
                self._parser = _csimdjson.Parser()
            else:  # pragma: no cover
                import simdjson as _simdjson

                self._parser = _simdjson.Parser()
        return self._parser

    def owned_lines(self) -> List[PhysicalLine]:
        return list(self.volume.lines_by_segment[self.index])

    def pending_lines(self) -> List[PhysicalLine]:
        """Owned lines that still need processing by this claim generation."""

        confirmed = self.handoff.confirmed_line_numbers(self.index)
        result: List[PhysicalLine] = []
        for line in self.owned_lines():
            if line.number in confirmed or line.number in self._skip_lines:
                continue
            if self._start_line is not None and line.number < self._start_line:
                continue
            result.append(line)
        return result

    def process_line(self, line: Union[int, PhysicalLine]) -> Record:
        physical = self.volume.line(line) if isinstance(line, int) else line
        if self.volume.owner_of_line[physical.number] != self.index:
            raise ClaimError(
                f"line {physical.number} is owned by segment "
                f"{self.volume.owner_of_line[physical.number]}, not segment {self.index}"
            )
        raw, bom_skipped, parse_start = self.volume.record_bytes(physical)
        parse_end = parse_start + len(raw)
        length = len(raw)
        base_kwargs = dict(
            line=physical.number,
            start=physical.start,
            end=physical.content_end,
            volume_id=self.volume.volume_id,
            segment=self.index,
            claim_id=self.claim_id,
            worker=self.worker,
            attempt=self.attempt,
            parse_start=parse_start if bom_skipped else None,
            parse_end=parse_end if bom_skipped else None,
            term_end=physical.end,
        )

        if length > self.volume.max_record_bytes:
            record = Record(
                **base_kwargs,
                kind=RecordKind.REJECTED.value,
                reason_code=RejectCode.TOO_LONG.value,
                reason=(
                    f"record too long: {length} byte(s) exceeds max_record_bytes="
                    f"{self.volume.max_record_bytes} at line {physical.number} "
                    f"span [{physical.start}, {physical.content_end})"
                ),
            )
        elif not raw.strip():
            record = Record(**base_kwargs, kind=RecordKind.EMPTY.value, value=None)
        elif physical.number != 1 and raw.startswith(BOM):
            bom_offset = physical.start
            record = Record(
                **base_kwargs,
                kind=RecordKind.REJECTED.value,
                reason_code=RejectCode.UNEXPECTED_BOM.value,
                reason=(
                    f"unexpected UTF-8 BOM at byte offset {bom_offset}; a BOM is only "
                    f"accepted at the very start of volume {self.volume.volume_id!r}"
                ),
            )
        else:
            try:
                value = parse_record_bytes(raw, self._parser_instance())
            except UnicodeDecodeError as exc:
                record = Record(
                    **base_kwargs,
                    kind=RecordKind.REJECTED.value,
                    reason_code=RejectCode.INVALID_UTF8.value,
                    reason=f"invalid UTF-8 in record: {exc}",
                )
            except Exception as exc:  # noqa: BLE001 - every parse failure becomes a rejection
                message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                record = Record(
                    **base_kwargs,
                    kind=RecordKind.REJECTED.value,
                    reason_code=RejectCode.INVALID_JSON.value,
                    reason=f"{type(exc).__name__}: {message}",
                )
            else:
                record = Record(**base_kwargs, kind=RecordKind.VALUE.value, value=value)

        self.handoff.submit(record)
        self._produced.append(record)
        return record

    def confirm(self, line: Union[int, Record, PhysicalLine]) -> Record:
        number = line.line if isinstance(line, Record) else (
            line.number if isinstance(line, PhysicalLine) else int(line)
        )
        record = self.handoff.confirm_line(number, self)
        self._confirmed_lines.add(number)
        return record

    def confirm_all(self) -> Tuple[Record, ...]:
        for record in self._produced:
            self.confirm(record)
        return tuple(self._produced)

    def iter_records(self, *, confirm: bool = False) -> Iterator[Record]:
        for physical in self.pending_lines():
            record = self.process_line(physical)
            if confirm:
                self.confirm(record)
            yield record

    def run(self, *, confirm: bool = True) -> List[Record]:
        return list(self.iter_records(confirm=confirm))

    read = run
    process = run
    execute = run


class SegmentHandoff:
    """Thread-safe coordinator for segment claims and ordered publication."""

    def __init__(
        self,
        volume: Union[Volume, BytesLike, None] = None,
        *,
        data: Optional[BytesLike] = None,
        secret: SecretLike = None,
        sign_key: SecretLike = None,
        on_publish: Optional[Callable[[Record], None]] = None,
        **volume_kwargs: Any,
    ) -> None:
        if isinstance(volume, Volume):
            self.volume = volume
        else:
            source = data if data is not None else volume
            if source is None:
                raise TypeError("SegmentHandoff requires a Volume or NDJSON bytes")
            self.volume = Volume(source, **volume_kwargs)
        key = secret if secret is not None else sign_key
        self._sign_key: bytes = (
            key.encode("utf-8") if isinstance(key, str) else (bytes(key) if key is not None else os.urandom(32))
        )
        self._on_publish = on_publish
        self._lock = threading.RLock()
        self._records: Dict[int, Record] = {}
        self._confirmations: Dict[int, Confirmation] = {}
        self._claims: Dict[int, List[Claim]] = {segment.index: [] for segment in self.volume.segments}
        self._publisher = OrderedPublisher()
        if on_publish is not None:
            self._publisher.add_listener(on_publish)
        self._monotonic = time.monotonic

    def __repr__(self) -> str:
        return f"SegmentHandoff({self.volume!r}, published={len(self._publisher.published)})"

    @property
    def volume_id(self) -> str:
        return self.volume.volume_id

    @property
    def published(self) -> Tuple[Record, ...]:
        return self._publisher.published

    @property
    def frontier_line(self) -> int:
        return self._publisher.frontier_line

    def ordered(self) -> List[Record]:
        return list(self._publisher.published)

    def publish(self) -> List[Record]:
        """Return the confirmed, globally ordered publication prefix."""

        return self.ordered()

    def all_records(self) -> Tuple[Record, ...]:
        with self._lock:
            return tuple(self._records[number] for number in sorted(self._records))

    def record_for(self, line: int) -> Optional[Record]:
        with self._lock:
            return self._records.get(line)

    def confirmed_line_numbers(self, segment_index: Optional[int] = None) -> frozenset:
        with self._lock:
            if segment_index is None:
                return frozenset(self._confirmations)
            return frozenset(
                number
                for number in self._confirmations
                if self.volume.owner_of_line.get(number) == segment_index
            )

    def is_confirmed(self, line: int) -> bool:
        with self._lock:
            return line in self._confirmations

    def claim(
        self,
        segment_index: int,
        *,
        worker: Optional[str] = None,
        claim_id: Optional[str] = None,
        skip_lines: Iterable[int] = (),
        start_line: Optional[int] = None,
    ) -> Claim:
        segment = self.volume.segment(segment_index)
        with self._lock:
            attempts = self._claims.setdefault(segment_index, [])
            attempt = len(attempts) + 1
            identifier = claim_id or f"claim-{uuid.uuid4().hex[:10]}"
            claim = Claim(
                self,
                segment,
                worker=worker,
                claim_id=identifier,
                attempt=attempt,
                skip_lines=skip_lines,
                start_line=start_line,
            )
            attempts.append(claim)
            return claim

    take = claim
    acquire = claim
    checkout = claim
    assign = claim
    reclaim = claim
    claim_segment = claim

    def reclaim_token(self, token: ClaimToken, *, worker: Optional[str] = None) -> Claim:
        """Re-attach a worker thread to a previously issued claim certificate.

        The certificate is bound to its volume version; presenting an old
        volume's token to this handoff raises :class:`StaleClaimError`.
        """

        token.ensure_volume(self.volume)
        return self.claim(token.segment, worker=worker or token.worker, claim_id=token.claim_id)

    def submit(self, record: Record) -> None:
        with self._lock:
            existing = self._records.get(record.line)
            if existing is not None and record.line in self._confirmations:
                return
            self._records[record.line] = record

    def confirm_line(self, line: int, claim: Optional[Claim] = None) -> Record:
        with self._lock:
            if line in self._confirmations:
                return self._records[line]
            record = self._records.get(line)
            if record is None:
                raise SegmentHandoffError(f"line {line} has no processed record to confirm")
            if claim is not None and self.volume.owner_of_line.get(line) != claim.index:
                raise ClaimError(
                    f"claim for segment {claim.index} cannot confirm line {line} "
                    f"owned by segment {self.volume.owner_of_line.get(line)}"
                )
            confirmation = Confirmation(
                line=line,
                claim_id=claim.claim_id if claim is not None else record.claim_id or "batch",
                worker=claim.worker if claim is not None else record.worker,
                attempt=claim.attempt if claim is not None else record.attempt,
                confirmed_at=self._monotonic(),
            )
            self._confirmations[line] = confirmation
        self._publisher.submit(record, confirmed=True)
        return record

    def submit_batch(
        self,
        segment_index: int,
        records: Iterable[Record],
        *,
        worker: Optional[str] = None,
        claim_id: Optional[str] = None,
        confirm: bool = True,
    ) -> List[Record]:
        """Hand a completed segment batch into the coordinator.

        This is the integration point for workers implemented outside the
        :class:`Claim` iterator (for example a process pool).  Records must
        already carry their provenance; the segment index is validated against
        each record.
        """

        batch = list(records)
        segment = self.volume.segment(segment_index)
        identifier = claim_id or f"batch-{uuid.uuid4().hex[:10]}"
        for record in batch:
            if record.segment != segment_index:
                raise ClaimError(
                    f"record for line {record.line} reports segment {record.segment}, "
                    f"but batch targets segment {segment_index}"
                )
            if record.volume_id != self.volume.volume_id:
                raise StaleClaimError(
                    f"record volume {record.volume_id!r} does not match handoff volume "
                    f"{self.volume.volume_id!r}"
                )
            if not record.claim_id:
                object.__setattr__(record, "claim_id", identifier)
            self.submit(record)
        if confirm:
            for record in sorted(batch, key=lambda item: item.line):
                self.confirm_line(record.line)
        return batch

    def attach_records(
        self,
        records: Iterable[Record],
        *,
        confirm: bool = True,
        worker: str = "history",
    ) -> Tuple[Record, ...]:
        """Attach outcomes extracted by earlier workers or an earlier process.

        Historical :class:`Record` objects keep their native values and
        provenance (including the segment that processed them).  Attaching the
        signed-confirmed prefix lets a resumed coordinator publish the full
        ordered trail without re-parsing the old volume.
        """

        batch = list(records)
        with self._lock:
            for record in batch:
                if record.volume_id != self.volume.volume_id:
                    raise StaleClaimError(
                        f"record volume {record.volume_id!r} does not match handoff volume "
                        f"{self.volume.volume_id!r}"
                    )
                self._records[record.line] = record
                if confirm and record.line not in self._confirmations:
                    self._confirmations[record.line] = Confirmation(
                        line=record.line,
                        claim_id=record.claim_id or "history",
                        worker=record.worker or worker,
                        attempt=record.attempt,
                        confirmed_at=self._monotonic(),
                    )
            ordered = sorted(batch, key=lambda item: item.line)
        if confirm:
            for record in ordered:
                self._publisher.submit(self._records[record.line], confirmed=True)
        return self.published

    def read_segment(self, segment_index: int, *, worker: Optional[str] = None, confirm: bool = True) -> List[Record]:
        return self.claim(segment_index, worker=worker).run(confirm=confirm)

    def process_segment(self, segment_index: int, *, worker: Optional[str] = None) -> List[Record]:
        return self.read_segment(segment_index, worker=worker, confirm=True)

    def process_all(self, *, max_workers: int = 1, worker_prefix: str = "worker") -> Tuple[Dict[int, List[Record]], Tuple[Record, ...]]:
        """Claim and process every segment, optionally on a thread pool."""

        results: Dict[int, List[Record]] = {}
        indices = [segment.index for segment in self.volume.segments]
        if max_workers is None or max_workers <= 1:
            for index in indices:
                results[index] = self.process_segment(index, worker=f"{worker_prefix}-{index}")
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(
                        self.process_segment, index, worker=f"{worker_prefix}-{index}"
                    ): index
                    for index in indices
                }
                for future in as_completed(futures):
                    index = futures[future]
                    results[index] = future.result()
        return results, self.published

    def read_all(self, *, max_workers: int = 1) -> List[Record]:
        """Claim and process every segment, then return ordered publication."""

        self.process_all(max_workers=max_workers)
        return self.ordered()

    read_all_records = read_all
    read = read_all

    def confirmed_ranges(self) -> Tuple[ConfirmedRange, ...]:
        """Confirmed contiguous runs, one per segment."""

        ranges: List[ConfirmedRange] = []
        with self._lock:
            for segment in self.volume.segments:
                numbers = sorted(
                    number
                    for number in self._confirmations
                    if self.volume.owner_of_line.get(number) == segment.index
                )
                for first, last in _contiguous_runs(numbers):
                    first_line = self.volume.line(first)
                    last_line = self.volume.line(last)
                    ranges.append(
                        ConfirmedRange(
                            segment=segment.index,
                            first_line=first,
                            last_line=last,
                            start=first_line.start,
                            end=last_line.end,
                        )
                    )
        return tuple(ranges)

    def merged_confirmed_ranges(self) -> Tuple[MergedRange, ...]:
        """Merge all confirmed lines into global contiguous coverage runs."""

        with self._lock:
            numbers = sorted(self._confirmations)
        merged: List[MergedRange] = []
        for first, last in _contiguous_runs(numbers):
            first_line = self.volume.line(first)
            last_line = self.volume.line(last)
            segments = tuple(
                dict.fromkeys(
                    self.volume.owner_of_line[number] for number in range(first, last + 1)
                )
            )
            merged.append(
                MergedRange(
                    first_line=first,
                    last_line=last,
                    start=first_line.start,
                    end=last_line.end,
                    segments=segments,
                )
            )
        return tuple(merged)

    coverage_ranges = merged_confirmed_ranges

    def checkpoint(self, secret: SecretLike = None) -> ResumeCheckpoint:
        """Create a signed continuation position at the confirmed frontier."""

        key = secret if secret is not None else self._sign_key
        ranges = self.confirmed_ranges()
        frontier = self.frontier_line
        total_lines = len(self.volume.lines)
        if frontier >= total_lines:
            next_line = total_lines + 1
            next_offset = len(self.volume.data)
            next_segment = self.volume.segments[-1].index if self.volume.segments else 0
        else:
            next_line = frontier + 1
            next_line_object = self.volume.line(next_line)
            next_offset = next_line_object.start
            next_segment = self.volume.owner_of_line[next_line]
        checkpoint = ResumeCheckpoint(
            volume_id=self.volume.volume_id,
            next_line=next_line,
            next_offset=next_offset,
            published_through=frontier,
            ranges=tuple(range_.to_dict() for range_ in ranges),
        )
        return checkpoint.sign(key)

    resume_point = checkpoint
    make_checkpoint = checkpoint
    signed_position = checkpoint

    def resume(
        self,
        checkpoint: Union[ResumeCheckpoint, str],
        secret: SecretLike = None,
    ) -> ResumePlan:
        """Verify a signed checkpoint and build a continuation plan."""

        key = secret if secret is not None else self._sign_key
        if isinstance(checkpoint, str):
            checkpoint = ResumeCheckpoint.decode(checkpoint, key)
        else:
            checkpoint.require_valid(key)
        if checkpoint.volume_id != self.volume.volume_id:
            raise StaleClaimError(
                f"resume checkpoint is signed for volume {checkpoint.volume_id!r}, "
                f"but this handoff serves {self.volume.volume_id!r}"
            )
        total_lines = len(self.volume.lines)
        if checkpoint.next_line <= total_lines:
            expected_offset = self.volume.line(checkpoint.next_line).start
            next_segment = self.volume.owner_of_line[checkpoint.next_line]
        elif checkpoint.next_line == total_lines + 1:
            expected_offset = len(self.volume.data)
            next_segment = self.volume.segments[-1].index
        else:
            raise CheckpointError(
                f"checkpoint next_line={checkpoint.next_line} is beyond volume lines={total_lines + 1}"
            )
        if checkpoint.next_offset != expected_offset:
            raise CheckpointError(
                f"checkpoint next_offset={checkpoint.next_offset} does not match layout "
                f"offset {expected_offset} for line {checkpoint.next_line}"
            )
        skip: set = set()
        for run in checkpoint.ranges:
            for number in range(int(run["first_line"]), int(run["last_line"]) + 1):
                skip.add(number)
        return ResumePlan(
            handoff=self,
            checkpoint=checkpoint,
            next_line=checkpoint.next_line,
            next_offset=checkpoint.next_offset,
            next_segment=next_segment,
            skip_lines=frozenset(skip),
        )

    restore = resume
    continue_from = resume
    load_checkpoint = resume


def _contiguous_runs(numbers: Sequence[int]) -> List[Tuple[int, int]]:
    runs: List[Tuple[int, int]] = []
    for number in numbers:
        if runs and number == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], number)
        else:
            runs.append((number, number))
    return runs


def order_records(records: Iterable[Record]) -> List[Record]:
    """Return provenanced records sorted by physical line number."""

    return sorted(records, key=lambda record: (record.volume_id, record.line))


def build_handoff(
    data: BytesLike,
    *,
    volume_id: Optional[str] = None,
    version: Optional[str] = None,
    boundaries: Sequence[int] = (),
    cuts: Sequence[int] = (),
    segment_bounds: Sequence[int] = (),
    bounds: Sequence[int] = (),
    segments: Sequence[RangeLike] = (),
    max_record_bytes: Optional[int] = None,
    record_limit: Optional[int] = None,
    max_line_bytes: Optional[int] = None,
    limit: Optional[int] = None,
    batch_size: Optional[int] = None,
    max_capacity: Optional[int] = None,
    secret: SecretLike = None,
    on_publish: Optional[Callable[[Record], None]] = None,
) -> SegmentHandoff:
    """Construct a :class:`SegmentHandoff` for one NDJSON volume version."""

    volume = Volume(
        data,
        volume_id=volume_id,
        version=version,
        boundaries=boundaries,
        cuts=cuts,
        segment_bounds=segment_bounds,
        bounds=bounds,
        segments=segments,
        max_record_bytes=max_record_bytes,
        record_limit=record_limit,
        max_line_bytes=max_line_bytes,
        limit=limit,
        batch_size=batch_size,
        max_capacity=max_capacity,
    )
    return SegmentHandoff(volume, secret=secret, on_publish=on_publish)


def claim_segment(
    source: Union[SegmentHandoff, BytesLike],
    segment_index: int,
    *,
    worker: Optional[str] = None,
    claim_id: Optional[str] = None,
    boundaries: Sequence[int] = (),
    cuts: Sequence[int] = (),
    segments: Sequence[RangeLike] = (),
    volume_id: Optional[str] = None,
    max_record_bytes: Optional[int] = None,
    secret: SecretLike = None,
) -> Claim:
    """Claim one segment from an existing handoff or build one from bytes."""

    if isinstance(source, SegmentHandoff):
        return source.claim(segment_index, worker=worker, claim_id=claim_id)
    handoff = build_handoff(
        source,
        volume_id=volume_id,
        boundaries=boundaries,
        cuts=cuts,
        segments=segments,
        max_record_bytes=max_record_bytes,
        secret=secret,
    )
    return handoff.claim(segment_index, worker=worker, claim_id=claim_id)


def read_segment(
    data: BytesLike,
    segment_index: int,
    *,
    worker: Optional[str] = None,
    confirm: bool = True,
    boundaries: Sequence[int] = (),
    cuts: Sequence[int] = (),
    segments: Sequence[RangeLike] = (),
    volume_id: Optional[str] = None,
    max_record_bytes: Optional[int] = None,
    secret: SecretLike = None,
) -> List[Record]:
    """One-shot claim, process and acknowledge a single segment."""

    handoff = build_handoff(
        data,
        volume_id=volume_id,
        boundaries=boundaries,
        cuts=cuts,
        segments=segments,
        max_record_bytes=max_record_bytes,
        secret=secret,
    )
    return handoff.read_segment(segment_index, worker=worker, confirm=confirm)


def read_all_segments(
    data: BytesLike,
    *,
    max_workers: int = 1,
    boundaries: Sequence[int] = (),
    cuts: Sequence[int] = (),
    segments: Sequence[RangeLike] = (),
    volume_id: Optional[str] = None,
    max_record_bytes: Optional[int] = None,
    secret: SecretLike = None,
) -> Tuple[Dict[int, List[Record]], List[Record]]:
    """Process every segment and return ``(by_segment, ordered_publication)``."""

    handoff = build_handoff(
        data,
        volume_id=volume_id,
        boundaries=boundaries,
        cuts=cuts,
        segments=segments,
        max_record_bytes=max_record_bytes,
        secret=secret,
    )
    by_segment, published = handoff.process_all(max_workers=max_workers)
    return by_segment, list(published)


def read_segmented_ndjson(
    data: BytesLike,
    *,
    boundaries: Sequence[int] = (),
    cuts: Sequence[int] = (),
    segments: Sequence[RangeLike] = (),
    volume_id: Optional[str] = None,
    max_record_bytes: Optional[int] = None,
    max_workers: int = 1,
    secret: SecretLike = None,
) -> List[Record]:
    """Process every segment and return the globally ordered provenanced records."""

    _, published = read_all_segments(
        data,
        max_workers=max_workers,
        boundaries=boundaries,
        cuts=cuts,
        segments=segments,
        volume_id=volume_id,
        max_record_bytes=max_record_bytes,
        secret=secret,
    )
    return published


def iter_segmented_ndjson(
    data: BytesLike,
    **kwargs: Any,
) -> Iterator[Record]:
    """Yield :class:`Record` outcomes in physical-line order."""

    yield from read_segmented_ndjson(data, **kwargs)


segmented_records = read_segmented_ndjson


# Convenience aliases for callers that arrive with different vocabulary.
SegmentReader = SegmentHandoff
SegmentHandoffReader = SegmentHandoff
HandoffReader = SegmentHandoff
HandoffSegmentReader = SegmentHandoff
NdjsonSegmentReader = SegmentHandoff
SegmentCoordinator = SegmentHandoff
VolumeHandoff = SegmentHandoff
SegmentedReader = SegmentHandoff
SegmentedNDJSONReader = SegmentHandoff
NDJSONSegmentReader = SegmentHandoff
NDJSONHandoffReader = SegmentHandoff
SegmentFileReader = SegmentHandoff

SegmentClaim = Claim
SegmentClaimReader = Claim
ClaimReader = Claim

ClaimTicket = ClaimToken
SegmentClaimToken = ClaimToken

LineRecord = Record
SegmentRecord = Record
SegmentResult = Record
ProvenancedRecord = Record

VolumeVersion = Volume
NdjsonVolume = Volume
NDJSONVolume = Volume
NdjsonVolumeVersion = Volume

ResumeToken = ResumeCheckpoint
Checkpoint = ResumeCheckpoint
CheckpointToken = ResumeCheckpoint
SignedCheckpoint = ResumeCheckpoint
