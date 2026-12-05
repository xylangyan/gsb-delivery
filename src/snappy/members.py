"""Member-aware automatic reading for Snappy combined volumes.

A *combined volume* (合卷) concatenates several independent, complete Snappy
members.  A registry records every member as an explicit half-open byte
interval ``[start, end)`` in the physical volume; the compression method is
not always known in advance.  This module adds the entry point that opens an
independent cursor over one approved member interval and classifies the
member through the very same auto-detection path as an ordinary Snappy file
(:func:`snappy.snappy_formats.detect_auto_format`), yielding
``"framed"``, ``"hadoop"`` or ``"raw"``.

Safety rules enforced here:

* A member cursor only ever exposes bytes inside its approved interval.
  Format probes see the member end as their EOF; a probe seek-to-EOF maps to
  the member boundary, never to the physical volume end.
* Every input read is translated to an absolute range inside
  ``[start, end)`` and logged, so reads of unapproved neighbouring members
  are impossible by construction and auditable afterwards.
* Each cursor keeps its own logical position.  Several cursors may share one
  volume (path, bytes or file-like) and be interleaved arbitrarily; the
  physical volume is never seeked back to offset zero to reopen the whole
  combined volume.
* Completeness is decided by the codec/frame structure of the member itself;
  the first byte of the next member is never inspected.

The returned :class:`MemberReceipt` carries the detected format, the complete
decompressed body and frame-accurate input/output intervals: one record per
real framed chunk, per Hadoop block, or for the single raw slice.  Output
byte intervals can therefore be traced back to the exact source member and
compressed frame.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from . import snappy_formats as formats
from .snappy import (
    _STREAM_HEADER_BLOCK,
    HadoopStreamDecompressor,
    StreamDecompressor,
    UncompressError,
    uncompress as _raw_uncompress,
)

FORMAT_FRAMED = "framed"
FORMAT_HADOOP = "hadoop"
FORMAT_RAW = "raw"
MEMBER_FORMATS = (FORMAT_FRAMED, FORMAT_HADOOP, FORMAT_RAW)

_STREAM_HEADER_LENGTH = len(_STREAM_HEADER_BLOCK)

VolumeLike = Union[str, os.PathLike, bytes, bytearray, memoryview, Any]
MemberSpec = Union["MemberInterval", Tuple[int, int], Tuple[str, int, int],
                   List[Any], Dict[str, Any]]


class MemberError(UncompressError):
    """Raised when a registered member cannot be read as a complete member."""


@dataclass(frozen=True)
class MemberInterval:
    """Explicit approved half-open interval ``[start, end)`` of one member."""

    start: int
    end: int
    member_id: Optional[str] = None
    declared_format: Optional[str] = None

    def __post_init__(self) -> None:
        if isinstance(self.start, bool) or isinstance(self.end, bool):
            raise TypeError("member interval bounds must be integers")
        if not isinstance(self.start, int) or not isinstance(self.end, int):
            raise TypeError("member interval bounds must be integers")
        if self.start < 0 or self.end < self.start:
            raise ValueError(
                "member interval must satisfy 0 <= start <= end, got "
                "[{}:{}]".format(self.start, self.end)
            )
        if self.declared_format is not None and \
                self.declared_format not in MEMBER_FORMATS + ("framing", "auto"):
            raise ValueError(
                "unknown declared format {!r}".format(self.declared_format)
            )

    @property
    def length(self) -> int:
        return self.end - self.start

    def as_tuple(self) -> Tuple[int, int]:
        return (self.start, self.end)

    def contains_offset(self, offset: int) -> bool:
        return self.start <= offset < self.end


@dataclass
class FrameRecord:
    """One registered compressed frame (or raw slice) and its output span.

    Input intervals are absolute half-open offsets in the physical combined
    volume.  ``output_start``/``output_end`` are half-open offsets inside the
    member's concatenated decompressed body; they are ``None`` for frames
    that carry no output (the framing stream-identifier header).
    """

    kind: str
    input_start: int
    input_end: int
    output_start: Optional[int] = None
    output_end: Optional[int] = None
    payload_start: Optional[int] = None
    payload_end: Optional[int] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def input_range(self) -> Tuple[int, int]:
        return (self.input_start, self.input_end)

    @property
    def output_range(self) -> Optional[Tuple[int, int]]:
        if self.output_start is None or self.output_end is None:
            return None
        return (self.output_start, self.output_end)

    @property
    def payload_range(self) -> Optional[Tuple[int, int]]:
        if self.payload_start is None or self.payload_end is None:
            return None
        return (self.payload_start, self.payload_end)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "input_start": self.input_start,
            "input_end": self.input_end,
            "input_range": list(self.input_range),
            "output_start": self.output_start,
            "output_end": self.output_end,
            "output_range": (list(self.output_range)
                             if self.output_range is not None else None),
            "payload_start": self.payload_start,
            "payload_end": self.payload_end,
            "payload_range": (list(self.payload_range)
                              if self.payload_range is not None else None),
            "detail": dict(self.detail),
        }


class MemberReceipt:
    """The accounting result for one member.

    Attributes mirror the warehouse receipt: which source member it came
    from, the format the original auto path assigned, the complete body,
    the frame-accurate intervals and the raw physical read trace.
    """

    def __init__(self, *, member_id: Optional[str], start: int, end: int,
                 format: str, body: bytes, frames: Sequence[FrameRecord],
                 read_ranges: Sequence[Tuple[int, int]],
                 declared_format: Optional[str] = None) -> None:
        self.member_id = member_id
        self.start = start
        self.end = end
        self.format = format
        self.body = bytes(body)
        self.frames = list(frames)
        # Entries are (absolute_offset, actually_read_length).
        self.read_ranges = list(read_ranges)
        self.declared_format = declared_format

    @property
    def id(self) -> Optional[str]:
        return self.member_id

    @property
    def name(self) -> Optional[str]:
        return self.member_id

    @property
    def interval(self) -> MemberInterval:
        return MemberInterval(self.start, self.end, self.member_id,
                              self.declared_format)

    @property
    def input_range(self) -> Tuple[int, int]:
        return (self.start, self.end)

    @property
    def member_range(self) -> Tuple[int, int]:
        return (self.start, self.end)

    @property
    def data(self) -> bytes:
        return self.body

    @property
    def content(self) -> bytes:
        return self.body

    @property
    def output(self) -> bytes:
        return self.body

    @property
    def output_length(self) -> int:
        return len(self.body)

    @property
    def read_intervals(self) -> List[Tuple[int, int]]:
        return [(offset, offset + length) for offset, length in self.read_ranges]

    @property
    def frame_input_union(self) -> Tuple[int, int]:
        return (self.frames[0].input_start, self.frames[-1].input_end)

    def frame_for_output(self, offset: int) -> Optional[FrameRecord]:
        """Return the frame that produced output byte ``offset``."""
        for frame in self.frames:
            span = frame.output_range
            if span is not None and span[0] <= offset < span[1]:
                return frame
        return None

    def trace_output(self, start: int, end: Optional[int] = None
                     ) -> List[FrameRecord]:
        """Return every frame whose output span overlaps ``[start, end)``."""
        if end is None:
            end = start + 1
        result = []
        for frame in self.frames:
            span = frame.output_range
            if span is None:
                continue
            if span[0] < end and start < span[1]:
                result.append(frame)
        return result

    # Backwards/descriptive aliases for the source lookup.
    source_for_output = frame_for_output
    locate_output = frame_for_output
    trace_source = trace_output

    _MAPPING_KEYS = {
        "member_id": "member_id", "id": "member_id", "name": "member_id",
        "format": "format", "declared_format": "declared_format",
        "start": "start", "begin": "start",
        "end": "end", "stop": "end",
        "interval": "input_range", "range": "input_range",
        "input_range": "input_range", "member_range": "input_range",
        "body": "body", "data": "body", "content": "body", "output": "body",
        "output_length": "output_length", "length": "output_length",
        "frames": "frames", "read_ranges": "read_ranges",
        "read_intervals": "read_intervals",
    }

    def __getitem__(self, key: str) -> Any:
        attribute = self._MAPPING_KEYS.get(key)
        if attribute is None:
            raise KeyError(key)
        return getattr(self, attribute)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def to_dict(self, include_body: bool = True) -> Dict[str, Any]:
        result = {
            "member_id": self.member_id,
            "format": self.format,
            "declared_format": self.declared_format,
            "start": self.start,
            "end": self.end,
            "input_range": list(self.input_range),
            "output_length": self.output_length,
            "frames": [frame.to_dict() for frame in self.frames],
            "read_ranges": [list(item) for item in self.read_ranges],
            "read_intervals": [list(item) for item in self.read_intervals],
        }
        if include_body:
            result["body"] = self.body
        return result

    def __repr__(self) -> str:
        return ("MemberReceipt(id={!r}, format={!r}, interval=[{}, {}), "
                "output={} bytes, frames={})".format(
                    self.member_id, self.format, self.start, self.end,
                    self.output_length, len(self.frames)))


class VolumeSource:
    """Absolute-range read backend over a combined volume.

    A path is read with ``os.pread`` (no shared file offset and no Python
    buffering over-read).  Bytes volumes are sliced directly.  Any other
    binary file-like object is accessed through ``seek``/``read`` at an
    explicit absolute offset before every read, so cursors sharing one
    source never disturb each other's position.
    """

    def __init__(self, volume: VolumeLike) -> None:
        if isinstance(volume, VolumeSource):
            raise TypeError("VolumeSource cannot wrap another VolumeSource")
        self._fd = -1
        self._data: Optional[bytes] = None
        self._stream: Any = None
        self._owns = False
        if isinstance(volume, (str, os.PathLike)):
            self._path = os.fspath(volume)
            self._fd = os.open(self._path, os.O_RDONLY)
            self._kind = "path"
            self._owns = True
        elif isinstance(volume, (bytes, bytearray, memoryview)):
            self._data = bytes(volume)
            self._kind = "bytes"
            self._owns = False
        else:
            self._stream = volume
            self._kind = "stream"
            self._owns = False

    def read_at(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        if self._kind == "path":
            return os.pread(self._fd, length, offset)
        if self._kind == "bytes":
            return self._data[offset:offset + length]
        self._stream.seek(offset, os.SEEK_SET)
        return self._stream.read(length)

    def close(self) -> None:
        if self._owns and self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "VolumeSource":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class MemberCursor:
    """Independent seekable read-only view of one approved member interval.

    This is a drop-in binary stream for the existing auto-detection probes
    and decompression functions.  ``seek``/``tell`` work in member-relative
    coordinates; ``seek(0, SEEK_END)`` reports the member length (the
    approved ``end - start``), never the physical volume size.  All actual
    reads are logged as absolute ``(offset, length)`` requests.
    """

    def __init__(self, volume: VolumeLike, start: int, end: Optional[int] = None,
                 *, member_id: Optional[str] = None,
                 source: Optional[VolumeSource] = None) -> None:
        interval = normalize_member_bounds(start, end, member_id)
        self.start = interval.start
        self.end = interval.end
        self.member_id = interval.member_id or member_id
        if source is not None:
            self._source = source
            self._owns_source = False
        elif isinstance(volume, VolumeSource):
            self._source = volume
            self._owns_source = False
        else:
            self._source = VolumeSource(volume)
            self._owns_source = True
        self._position = 0
        self._closed = False
        # Physical read trace: (absolute_offset, returned_length).
        self.read_log: List[Tuple[int, int]] = []

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def absolute_position(self) -> int:
        return self.start + self._position

    def readable(self) -> bool:
        return not self._closed

    def seekable(self) -> bool:
        return not self._closed

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if self._closed:
            raise ValueError("member cursor is closed")
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._position + offset
        elif whence == os.SEEK_END:
            target = self.length + offset
        else:
            raise ValueError("unsupported seek whence: {!r}".format(whence))
        if target < 0:
            raise ValueError("negative member cursor position")
        self._position = target
        return self._position

    def read(self, size: Optional[int] = -1) -> bytes:
        if self._closed:
            raise ValueError("member cursor is closed")
        if size is None or size < 0:
            wanted = self.length - self._position
        else:
            wanted = size
        if wanted <= 0 or self._position >= self.length:
            return b""
        if self._position > self.length:
            self._position = self.length
        wanted = min(wanted, self.length - self._position)
        absolute_offset = self.start + self._position
        chunk = self._source.read_at(absolute_offset, wanted)
        self.read_log.append((absolute_offset, len(chunk)))
        self._position += len(chunk)
        return chunk

    def readall(self) -> bytes:
        return self.read(-1)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._owns_source:
                self._source.close()

    def __del__(self) -> None:  # pragma: no cover - defensive cleanup
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self) -> "MemberCursor":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return ("MemberCursor(id={!r}, interval=[{}, {}), pos={})".format(
            self.member_id, self.start, self.end, self._position))


def normalize_member_bounds(start: Any, end: Optional[int] = None,
                            member_id: Optional[str] = None) -> MemberInterval:
    """Normalize the flexible ``(start, end)``/interval argument forms."""
    if isinstance(start, MemberInterval):
        interval = start
        if end is not None:
            raise TypeError("pass either a MemberInterval or start/end bounds")
        return MemberInterval(interval.start, interval.end,
                             member_id if member_id is not None else interval.member_id,
                             interval.declared_format)
    if end is None and isinstance(start, (tuple, list)):
        return normalize_member_spec(start, member_id=member_id)
    if isinstance(start, dict):
        return normalize_member_spec(start, member_id=member_id)
    if not isinstance(start, int) or not isinstance(end, int):
        raise TypeError("member bounds must be integer start/end offsets")
    return MemberInterval(start, end, member_id)


def normalize_member_spec(spec: MemberSpec,
                          member_id: Optional[str] = None) -> MemberInterval:
    """Normalize a registry entry into a :class:`MemberInterval`.

    Accepted forms:

    * ``MemberInterval(start, end, id)``
    * ``(start, end)``
    * ``(member_id, start, end)`` or ``(start, end, member_id)``
    * mapping with ``start``/``end`` (or ``stop``) and optional
      ``id``/``name``/``member_id``/``format`` keys.
    """
    if isinstance(spec, MemberInterval):
        if member_id is not None:
            return MemberInterval(spec.start, spec.end, member_id,
                                  spec.declared_format)
        return spec
    if isinstance(spec, dict):
        start = spec["start"]
        end = spec.get("end", spec.get("stop"))
        if end is None:
            raise ValueError("registry member entry missing end/stop: {!r}".format(spec))
        resolved_id = spec.get("member_id", spec.get("id", spec.get("name")))
        if member_id is not None:
            resolved_id = member_id
        declared = spec.get("format", spec.get("compression"))
        return MemberInterval(int(start), int(end),
                              None if resolved_id is None else str(resolved_id),
                              declared)
    if isinstance(spec, (tuple, list)):
        if len(spec) == 2:
            first, second = spec
            if isinstance(first, str):
                raise ValueError(
                    "two-element spec must be (start, end), got id {!r}".format(first))
            return MemberInterval(int(first), int(second), member_id)
        if len(spec) == 3:
            first, second, third = spec
            if isinstance(first, str):
                return MemberInterval(int(second), int(third),
                                      member_id or first)
            if isinstance(third, str):
                return MemberInterval(int(first), int(second),
                                     member_id or third)
            return MemberInterval(int(first), int(second), member_id)
    raise TypeError("unsupported member spec: {!r}".format(spec))


class MemberReader:
    """Stateful entry point for reading one registered member.

    Typical interleaved usage::

        reader = snappy.open_member(volume_path, start, end, member_id="C")
        reader.detect_format()          # runs the original auto path once
        # ... pause here; another member may be opened and fully read ...
        body = reader.read_all()        # resume from the detected position
        receipt = reader.receipt        # format/body/frame intervals

    The reader decodes frame by frame using the same decompressor classes
    the auto path selects (``StreamDecompressor`` /
    ``HadoopStreamDecompressor`` / raw ``uncompress``), which gives exact
    per-frame input/output accounting and natural pause/resume.
    """

    def __init__(self, volume: Optional[VolumeLike] = None,
                 start: Any = None,
                 end: Optional[int] = None, *,
                 member_id: Optional[str] = None,
                 source: Optional[VolumeSource] = None,
                 cursor: Optional[MemberCursor] = None) -> None:
        if cursor is not None:
            self.cursor = cursor
        else:
            if volume is None:
                raise TypeError("MemberReader requires a volume or a cursor")
            self.cursor = MemberCursor(volume, start, end,
                                       member_id=member_id, source=source)
        self.member_id = self.cursor.member_id
        self._format: Optional[str] = None
        self._decompressor: Any = None
        self._body_parts: List[bytes] = []
        self._body_length = 0
        self._pending_output = bytearray()
        self.frames: List[FrameRecord] = []
        self._finished = False
        self._raw_decoded = False
        self._receipt: Optional[MemberReceipt] = None

    # -- detection ---------------------------------------------------------

    def detect_format(self) -> str:
        """Classify the member with the original auto-detection path.

        Runs :func:`snappy.snappy_formats.detect_auto_format` exactly once
        on the bounded cursor.  Safe to call again (returns the cached
        result).
        """
        if self._format is not None:
            return self._format
        format_name, _decompress_func = formats.detect_auto_format(self.cursor)
        self._format = format_name
        if format_name == FORMAT_FRAMED:
            self._decompressor = StreamDecompressor()
            # check_format() genuinely read and matched the ten-byte
            # stream-identifier header at the member head; the decoder
            # re-injects that constant header virtually on resume, but the
            # receipt must register the real header range it consumed.
            self.frames.append(FrameRecord(
                kind="stream-header",
                input_start=self.cursor.start,
                input_end=self.cursor.start + _STREAM_HEADER_LENGTH,
                detail={"header": _STREAM_HEADER_BLOCK.hex()},
            ))
        elif format_name == FORMAT_HADOOP:
            self._decompressor = HadoopStreamDecompressor()
        elif format_name == FORMAT_RAW:
            self._decompressor = None
        else:  # pragma: no cover - detect_auto_format only returns the three
            raise MemberError("unsupported detected format {!r}".format(format_name))
        return format_name

    # Convenience aliases matching probe/detect vocabulary.
    probe = detect_format
    detect = detect_format

    @property
    def format(self) -> Optional[str]:
        return self._format

    @property
    def fin(self) -> MemberCursor:
        return self.cursor

    @property
    def stream(self) -> MemberCursor:
        return self.cursor

    # -- incremental decoding ---------------------------------------------

    def _record_output(self, piece: bytes, frame: FrameRecord) -> None:
        if piece:
            frame.output_start = self._body_length
            frame.output_end = self._body_length + len(piece)
            self._body_length += len(piece)
            self._body_parts.append(piece)
            self._pending_output.extend(piece)
        self.frames.append(frame)

    def _step_framed(self) -> bool:
        cursor = self.cursor
        relative_start = cursor.tell()
        chunk_header = cursor.read(4)
        if not chunk_header:
            return False
        if len(chunk_header) < 4:
            raise MemberError(
                "truncated framed chunk header for member {!r}".format(self.member_id))
        chunk_type = chunk_header[0]
        chunk_size = int.from_bytes(chunk_header[1:4], "little")
        payload = cursor.read(chunk_size) if chunk_size else b""
        if len(payload) != chunk_size:
            raise MemberError(
                "truncated framed chunk payload for member {!r}".format(self.member_id))
        absolute_start = cursor.start + relative_start
        absolute_end = cursor.start + cursor.tell()
        frame = FrameRecord(
            kind="framed-chunk",
            input_start=absolute_start,
            input_end=absolute_end,
            payload_start=absolute_start + 4,
            payload_end=absolute_end,
            detail={"chunk_type": chunk_type, "chunk_size": chunk_size},
        )
        try:
            piece = self._decompressor.decompress(chunk_header + payload)
        except Exception as err:  # cramjam.DecompressionError etc.
            raise MemberError("failed to decode framed member {!r}".format(
                self.member_id)) from err
        self._record_output(piece or b"", frame)
        return True

    def _step_hadoop(self) -> bool:
        cursor = self.cursor
        relative_start = cursor.tell()
        block_header = cursor.read(8)
        if not block_header:
            return False
        if len(block_header) < 8:
            raise MemberError(
                "truncated hadoop block header for member {!r}".format(self.member_id))
        uncompressed_length = int.from_bytes(block_header[0:4], "big")
        compressed_length = int.from_bytes(block_header[4:8], "big")
        payload = cursor.read(compressed_length) if compressed_length else b""
        if len(payload) != compressed_length:
            raise MemberError(
                "truncated hadoop block payload for member {!r}".format(self.member_id))
        absolute_start = cursor.start + relative_start
        absolute_end = cursor.start + cursor.tell()
        frame = FrameRecord(
            kind="hadoop-block",
            input_start=absolute_start,
            input_end=absolute_end,
            payload_start=absolute_start + 8,
            payload_end=absolute_end,
            detail={
                "uncompressed_length": uncompressed_length,
                "compressed_length": compressed_length,
            },
        )
        try:
            piece = self._decompressor.decompress(block_header + payload)
        except Exception as err:
            raise MemberError("failed to decode hadoop member {!r}".format(
                self.member_id)) from err
        self._record_output(piece or b"", frame)
        return True

    def _step_raw(self) -> bool:
        if self._raw_decoded:
            return False
        self._raw_decoded = True
        cursor = self.cursor
        relative_start = cursor.tell()
        raw_slice = cursor.read()
        absolute_start = cursor.start + relative_start
        absolute_end = cursor.start + cursor.tell()
        if not raw_slice:
            raise MemberError("empty raw member {!r}".format(self.member_id))
        try:
            body = _raw_uncompress(raw_slice)
        except UncompressError:
            raise
        except Exception as err:
            raise MemberError("failed to decode raw member {!r}".format(
                self.member_id)) from err
        frame = FrameRecord(
            kind="raw-slice",
            input_start=absolute_start,
            input_end=absolute_end,
            output_start=0,
            output_end=len(body),
            detail={"raw_length": len(raw_slice)},
        )
        self._body_parts.append(body)
        self._body_length += len(body)
        self._pending_output.extend(body)
        self.frames.append(frame)
        return False

    def _advance_one_frame(self) -> bool:
        if self._format == FORMAT_FRAMED:
            return self._step_framed()
        if self._format == FORMAT_HADOOP:
            return self._step_hadoop()
        return self._step_raw()

    def _drain(self) -> None:
        if self._finished:
            return
        self.detect_format()
        while True:
            progressed = self._advance_one_frame()
            if not progressed:
                break
        if self._format == FORMAT_FRAMED:
            try:
                tail = self._decompressor.flush()
            except Exception as err:
                raise MemberError("framed member did not finish cleanly: {!r}".format(
                    self.member_id)) from err
            if tail:
                self._body_parts.append(tail)
                self._body_length += len(tail)
                self._pending_output.extend(tail)
        consumed = self.cursor.tell()
        if consumed != self.cursor.length:
            raise MemberError(
                "member {!r} decoded {} of {} approved bytes; refusing to "
                "treat trailing bytes as part of the member".format(
                    self.member_id, consumed, self.cursor.length))
        self._finished = True

    def read(self, size: Optional[int] = -1) -> bytes:
        """Read up to ``size`` decompressed bytes.

        With ``size`` negative/omitted the whole remaining body is returned
        and the member is fully decoded and accounted.  Frames are decoded
        lazily as needed, so detection and the first body read can be
        separated by arbitrary interleaving.
        """
        self.detect_format()
        if size is None or size < 0:
            self._drain()
            chunk = bytes(self._pending_output)
            self._pending_output.clear()
            return chunk
        wanted = int(size)
        while len(self._pending_output) < wanted and not self._finished:
            if not self._advance_one_frame():
                break
        if self._finished:
            self._drain()
        if not self._pending_output:
            return b""
        chunk = bytes(self._pending_output[:wanted])
        del self._pending_output[:wanted]
        return chunk

    def read_all(self) -> bytes:
        """Detect (if needed), decode the complete member and return body."""
        return self.read(-1)

    decompress_all = read_all
    decode_body = read_all

    def copy_to(self, dst: Any) -> int:
        """Decode the whole member and write its body to binary ``dst``."""
        body = self.read_all()
        dst.write(body)
        return len(body)

    @property
    def body(self) -> bytes:
        return b"".join(self._body_parts) if self._finished else self.read_all()

    def receipt(self) -> MemberReceipt:
        """Decode to completion (if needed) and build the accounting receipt."""
        self._drain()
        if self._receipt is None:
            self._receipt = MemberReceipt(
                member_id=self.member_id,
                start=self.cursor.start,
                end=self.cursor.end,
                format=self._format or "",
                body=b"".join(self._body_parts),
                frames=self.frames,
                read_ranges=self.cursor.read_log,
                declared_format=None,
            )
        return self._receipt

    def decode(self) -> MemberReceipt:
        """One-shot: detect, fully decode and return the receipt."""
        self.detect_format()
        self.read_all()
        return self.receipt()

    def close(self) -> None:
        self.cursor.close()

    def __enter__(self) -> "MemberReader":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class MemberLedger:
    """Registry-backed collection of independent cursors over one volume.

    The ledger owns a single :class:`VolumeSource` for the physical volume;
    every member cursor created from it translates reads into its own
    approved interval and advances independently.
    """

    def __init__(self, volume: VolumeLike,
                 members: Optional[Iterable[MemberSpec]] = None) -> None:
        if isinstance(volume, VolumeSource):
            self._source = volume
            self._owns_source = False
        else:
            self._source = VolumeSource(volume)
            self._owns_source = True
        self.volume = volume
        self.registry: List[MemberInterval] = []
        self.readers: List[MemberReader] = []
        self.receipts: List[MemberReceipt] = []
        self._receipt_by_id: Dict[str, MemberReceipt] = {}
        if members is not None:
            for spec in members:
                self.register(spec)

    def register(self, spec: MemberSpec) -> MemberInterval:
        interval = normalize_member_spec(spec)
        if interval.member_id is not None and \
                any(item.member_id == interval.member_id for item in self.registry):
            raise ValueError("duplicate member id {!r}".format(interval.member_id))
        self.registry.append(interval)
        return interval

    def open_member(self, spec: MemberSpec) -> MemberReader:
        interval = normalize_member_spec(spec)
        reader = MemberReader(self._source, interval.start, interval.end,
                             member_id=interval.member_id,
                             source=self._source)
        self.readers.append(reader)
        return reader

    # Short alias matching the "open C" workflow vocabulary.
    open = open_member

    def read_member(self, spec: MemberSpec) -> MemberReceipt:
        reader = self.open_member(spec)
        receipt = reader.decode()
        self.receipts.append(receipt)
        if receipt.member_id is not None:
            self._receipt_by_id[receipt.member_id] = receipt
        return receipt

    def read_all(self) -> List[MemberReceipt]:
        """Decode every registered member in registry order."""
        receipts = []
        for interval in self.registry:
            receipts.append(self.read_member(interval))
        return receipts

    def get(self, member_id: str) -> MemberReceipt:
        return self._receipt_by_id[member_id]

    def trace_output(self, member_id: str, offset: int) -> Optional[FrameRecord]:
        return self.get(member_id).frame_for_output(offset)

    def audit_reads(self) -> List[Tuple[str, Tuple[int, int], Tuple[int, int]]]:
        """Return every physical read outside its member's approved interval."""
        violations = []
        for reader in self.readers:
            interval = (reader.cursor.start, reader.cursor.end)
            for offset, length in reader.cursor.read_log:
                if offset < interval[0] or offset + length > interval[1]:
                    violations.append((reader.member_id or "?",
                                        (offset, length), interval))
        return violations

    def assert_approved_reads(self) -> None:
        violations = self.audit_reads()
        if violations:
            raise MemberError("reads outside approved member intervals: {!r}".format(
                violations))

    def close(self) -> None:
        for reader in self.readers:
            reader.close()
        if self._owns_source:
            self._source.close()

    def __enter__(self) -> "MemberLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def open_member(volume: VolumeLike, start: Any = None,
                end: Optional[int] = None, *,
                member_id: Optional[str] = None,
                source: Optional[VolumeSource] = None,
                cursor: Optional[MemberCursor] = None) -> MemberReader:
    """Open an independent auto-reading cursor for one approved member.

    ``start``/``end`` are the registry's half-open byte interval.  ``start``
    may also be a :class:`MemberInterval` or a ``(start, end)`` pair.  The
    returned :class:`MemberReader` is not detected yet; call
    :meth:`MemberReader.detect_format` for the probe phase and
    :meth:`MemberReader.read_all` later to resume.
    """
    return MemberReader(volume, start, end, member_id=member_id,
                        source=source, cursor=cursor)


def read_member(volume: VolumeLike, start: Any = None,
                end: Optional[int] = None, *,
                member_id: Optional[str] = None,
                declared_format: Optional[str] = None,
                source: Optional[VolumeSource] = None) -> MemberReceipt:
    """One-shot auto-detect and fully decode one member; return its receipt."""
    interval = normalize_member_bounds(start, end, member_id)
    if declared_format is not None:
        interval = MemberInterval(interval.start, interval.end,
                                  interval.member_id, declared_format)
    reader = MemberReader(volume, interval.start, interval.end,
                         member_id=interval.member_id, source=source)
    try:
        receipt = reader.decode()
        receipt.declared_format = interval.declared_format
        return receipt
    finally:
        reader.close()


def read_members(volume: VolumeLike,
                 members: Iterable[MemberSpec]) -> List[MemberReceipt]:
    """Decode several registered members against one shared volume source."""
    source = VolumeSource(volume)
    receipts = []
    try:
        for spec in members:
            interval = normalize_member_spec(spec)
            reader = MemberReader(source, interval.start, interval.end,
                                  member_id=interval.member_id, source=source)
            receipt = reader.decode()
            receipt.declared_format = interval.declared_format
            receipts.append(receipt)
    finally:
        source.close()
    return receipts


def build_ledger(volume: VolumeLike,
                 members: Optional[Iterable[MemberSpec]] = None) -> MemberLedger:
    """Create a :class:`MemberLedger` for a volume and its registry entries."""
    return MemberLedger(volume, members)


def extract_member(volume: VolumeLike, start: int, end: int) -> bytes:
    """Return the exact approved member bytes as a standalone slice.

    The slice is a legal standalone Snappy file that can be handed to the
    ordinary ``snappy.snappy_formats.get_decompress_function("auto", ...)``
    path.  No bytes outside ``[start, end)`` are read.
    """
    source = VolumeSource(volume)
    try:
        cursor = MemberCursor(source, start, end, source=source)
        return cursor.readall()
    finally:
        source.close()


def detect_member_format(volume: VolumeLike, start: int, end: int) -> str:
    """Run only the original auto detection on one member interval."""
    reader = MemberReader(volume, start, end)
    try:
        return reader.detect_format()
    finally:
        reader.close()


# Descriptive aliases for callers that prefer the workflow vocabulary.
MemberAutoReader = MemberReader
MemberView = MemberCursor
BoundedMemberStream = MemberCursor
MemberResult = MemberReceipt
MemberReceiptRecord = FrameRecord
auto_read_member = read_member
member_auto_read = read_member
read_member_auto = read_member
decompress_member = read_member
open_member_cursor = open_member
read_registry = build_ledger
