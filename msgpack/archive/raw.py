"""Byte-preserving, streaming MessagePack scanning.

The standard unpackers turn MessagePack into Python objects.  The archive must
also know where every original byte came from and must copy values without
re-encoding them, so this module walks the wire format directly and only
materialises the two small leading fields of a report item.  Bodies are skipped
with length arithmetic, which keeps memory use bounded even for very large
reports.

A report is a MessagePack array of three-element arrays::

    [time, original_id, body]

``time`` must be an integer or float and ``original_id`` must be an integer,
string, or binary value.  ``body`` may be any valid MessagePack value.
"""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
from dataclasses import dataclass
from typing import BinaryIO, Callable

from .errors import IncompleteBatchError, InvalidMessagePack, ReportShapeError

MAX_DEPTH = 512
MAX_SCALAR_BYTES = 16 * 1024 * 1024
_COPY_CHUNK = 64 * 1024


def _too_deep(*_args):
    raise InvalidMessagePack("MessagePack nesting is too deep")


@dataclass(frozen=True)
class ParsedItem:
    time: int | float
    original_id: int | str | bytes
    original_start: int
    length: int
    sha256: str
    item_index: int


@dataclass(frozen=True)
class ParsedReport:
    start: int
    length: int
    header_length: int
    sha256: str
    item_count: int
    items: tuple[ParsedItem, ...]


@dataclass(frozen=True)
class ReportSummary:
    start: int
    length: int
    header_length: int
    sha256: str
    item_count: int


@dataclass(frozen=True)
class MemberSummary:
    report_index: int
    item_index: int
    offset: int
    length: int
    sha256: str
    time: int | float
    original_id: int | str | bytes


@dataclass(frozen=True)
class ParseResult:
    reports: tuple[ParsedReport, ...]
    total_bytes: int
    batch_sha256: str

    @property
    def item_count(self) -> int:
        return sum(report.item_count for report in self.reports)

    @property
    def report_count(self) -> int:
        return len(self.reports)

    def member_ranges(self, offset: int = 0) -> list[tuple[int, int]]:
        ranges = []
        for report in self.reports:
            for item in report.items:
                ranges.append((offset + report.start + item.original_start, item.length))
        return ranges


class ByteStream:
    """Sequential reader over a byte range with optional hashing and sinks."""

    def __init__(self, fp: BinaryIO, start: int, end: int):
        if start < 0 or end < start:
            raise ValueError("invalid byte stream range")
        self._fp = fp
        self._start = start
        self._end = end
        self._pos = start
        self._taps: list = []
        self._sinks: list = []

    @property
    def pos(self) -> int:
        return self._pos

    @property
    def remaining(self) -> int:
        return self._end - self._pos

    def tell(self) -> int:
        return self._pos

    def at_eof(self) -> bool:
        return self._pos >= self._end

    def add_tap(self, digest) -> None:
        self._taps.append(digest)

    def remove_tap(self, digest) -> None:
        self._taps.remove(digest)

    def add_sink(self, sink) -> None:
        self._sinks.append(sink)

    def remove_sink(self, sink) -> None:
        self._sinks.remove(sink)

    def _emit(self, data: bytes) -> None:
        for digest in self._taps:
            digest.update(data)
        for sink in self._sinks:
            sink.write(data)

    def read(self, n: int) -> bytes:
        if n < 0:
            raise ValueError("negative read")
        if n > self.remaining:
            raise IncompleteBatchError(
                f"need {n} bytes, have {self.remaining}", unread=self.remaining
            )
        data = self._fp.read(n)
        if len(data) != n:
            raise IncompleteBatchError("short read from spool file", unread=len(data))
        self._pos += n
        self._emit(data)
        return data

    def read_byte(self) -> int:
        return self.read(1)[0]

    def read_uint(self, size: int, fmt: str):
        return struct.unpack(fmt, self.read(size))[0]

    def skip(self, n: int) -> None:
        if n < 0 or n > self.remaining:
            raise IncompleteBatchError(
                f"need {n} bytes, have {self.remaining}", unread=self.remaining
            )
        self._fp.seek(self._pos)
        while n:
            chunk = self._fp.read(min(_COPY_CHUNK, n))
            if not chunk:
                raise IncompleteBatchError("short read from spool file", unread=0)
            self._pos += len(chunk)
            self._emit(chunk)
            n -= len(chunk)

    def seek(self, pos: int) -> None:
        if not self._start <= pos <= self._end:
            raise ValueError("seek outside stream")
        self._pos = pos


def copy_range(source: BinaryIO, start: int, length: int, sink, hasher=None) -> None:
    if start < 0 or length < 0:
        raise ValueError("invalid copy range")
    source.seek(start)
    remaining = length
    while remaining:
        chunk = source.read(min(_COPY_CHUNK, remaining))
        if not chunk:
            raise VolumeSourceError("source ended before requested range")
        if hasher is not None:
            hasher.update(chunk)
        sink.write(chunk)
        remaining -= len(chunk)


class VolumeSourceError(InvalidMessagePack):
    """A stored report or volume does not contain its recorded byte range."""


def ranges_equal(
    fp_a: BinaryIO,
    start_a: int,
    length_a: int,
    fp_b: BinaryIO,
    start_b: int,
    length_b: int,
) -> bool:
    if length_a != length_b:
        return False
    fp_a.seek(start_a)
    fp_b.seek(start_b)
    remaining = length_a
    while remaining:
        n = min(_COPY_CHUNK, remaining)
        chunk_a = fp_a.read(n)
        chunk_b = fp_b.read(n)
        if len(chunk_a) != n or len(chunk_b) != n:
            return False
        if chunk_a != chunk_b:
            return False
        remaining -= n
    return True


def files_ranges_equal(path_a: str, start_a: int, path_b: str, start_b: int, length: int) -> bool:
    with open(path_a, "rb") as fp_a, open(path_b, "rb") as fp_b:
        return ranges_equal(fp_a, start_a, length, fp_b, start_b, length)


def _read_array_header(stream: ByteStream) -> int:
    marker = stream.read_byte()
    if 0x90 <= marker <= 0x9F:
        return marker & 0x0F
    if marker == 0xDC:
        return stream.read_uint(2, ">H")
    if marker == 0xDD:
        return stream.read_uint(4, ">I")
    raise ReportShapeError(f"expected array header, got 0x{marker:02x}")


def _check_container_size(stream: ByteStream, count: int, multiplier: int = 1) -> None:
    if count * multiplier > stream.remaining:
        raise IncompleteBatchError(
            f"container declares {count} elements but only {stream.remaining} bytes remain",
            unread=stream.remaining,
        )


def _read_variable_string(stream: ByteStream, length: int, field: str):
    if length > MAX_SCALAR_BYTES:
        raise ReportShapeError(f"{field} string is too large ({length} bytes)")
    raw = stream.read(length)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReportShapeError(f"{field} is not valid UTF-8") from exc


def _read_scalar_binary(stream: ByteStream, length: int, field: str):
    if length > MAX_SCALAR_BYTES:
        raise ReportShapeError(f"{field} binary is too large ({length} bytes)")
    return bytes(stream.read(length))


def _read_scalar(stream: ByteStream, *, field: str):
    marker = stream.read_byte()
    if marker <= 0x7F:
        return marker
    if marker >= 0xE0:
        return marker - 0x100
    if 0xA0 <= marker <= 0xBF:
        return _read_variable_string(stream, marker & 0x1F, field)
    if marker == 0xD9:
        return _read_variable_string(stream, stream.read_uint(1, ">B"), field)
    if marker == 0xDA:
        return _read_variable_string(stream, stream.read_uint(2, ">H"), field)
    if marker == 0xDB:
        return _read_variable_string(stream, stream.read_uint(4, ">I"), field)
    if marker == 0xC4:
        return _read_scalar_binary(stream, stream.read_uint(1, ">B"), field)
    if marker == 0xC5:
        return _read_scalar_binary(stream, stream.read_uint(2, ">H"), field)
    if marker == 0xC6:
        return _read_scalar_binary(stream, stream.read_uint(4, ">I"), field)
    if marker == 0xCA:
        return stream.read_uint(4, ">f")
    if marker == 0xCB:
        return stream.read_uint(8, ">d")
    if marker == 0xCC:
        return stream.read_uint(1, ">B")
    if marker == 0xCD:
        return stream.read_uint(2, ">H")
    if marker == 0xCE:
        return stream.read_uint(4, ">I")
    if marker == 0xCF:
        return stream.read_uint(8, ">Q")
    if marker == 0xD0:
        return stream.read_uint(1, ">b")
    if marker == 0xD1:
        return stream.read_uint(2, ">h")
    if marker == 0xD2:
        return stream.read_uint(4, ">i")
    if marker == 0xD3:
        return stream.read_uint(8, ">q")
    raise ReportShapeError(f"{field} must be an integer or string, got marker 0x{marker:02x}")


def skip_value(stream: ByteStream, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise InvalidMessagePack("MessagePack nesting is too deep")
    marker = stream.read_byte()
    if marker <= 0x7F or marker >= 0xE0:
        return
    if 0x80 <= marker <= 0x8F:
        count = marker & 0x0F
        _check_container_size(stream, count, 2)
        for _ in range(count):
            skip_value(stream, depth + 1)
            skip_value(stream, depth + 1)
        return
    if 0x90 <= marker <= 0x9F:
        count = marker & 0x0F
        _check_container_size(stream, count)
        for _ in range(count):
            skip_value(stream, depth + 1)
        return
    if 0xA0 <= marker <= 0xBF:
        stream.skip(marker & 0x1F)
        return
    if marker in (0xC0, 0xC2, 0xC3):
        return
    if marker == 0xC4:
        stream.skip(stream.read_uint(1, ">B"))
        return
    if marker == 0xC5:
        stream.skip(stream.read_uint(2, ">H"))
        return
    if marker == 0xC6:
        stream.skip(stream.read_uint(4, ">I"))
        return
    if marker in (0xC7, 0xC8, 0xC9):
        if marker == 0xC7:
            length = stream.read_uint(1, ">B")
        elif marker == 0xC8:
            length = stream.read_uint(2, ">H")
        else:
            length = stream.read_uint(4, ">I")
        stream.skip(1 + length)
        return
    if marker == 0xCA:
        stream.skip(4)
        return
    if marker == 0xCB:
        stream.skip(8)
        return
    if marker in (0xCC, 0xD0):
        stream.skip(1)
        return
    if marker in (0xCD, 0xD1):
        stream.skip(2)
        return
    if marker in (0xCE, 0xD2):
        stream.skip(4)
        return
    if marker in (0xCF, 0xD3):
        stream.skip(8)
        return
    if 0xD4 <= marker <= 0xD8:
        stream.skip(1 + (1 << (marker - 0xD4)))
        return
    if marker == 0xD9:
        stream.skip(stream.read_uint(1, ">B"))
        return
    if marker == 0xDA:
        stream.skip(stream.read_uint(2, ">H"))
        return
    if marker == 0xDB:
        stream.skip(stream.read_uint(4, ">I"))
        return
    if marker in (0xDC, 0xDD):
        count = (
            stream.read_uint(2, ">H")
            if marker == 0xDC
            else stream.read_uint(4, ">I")
        )
        _check_container_size(stream, count)
        for _ in range(count):
            skip_value(stream, depth + 1)
        return
    if marker in (0xDE, 0xDF):
        count = (
            stream.read_uint(2, ">H")
            if marker == 0xDE
            else stream.read_uint(4, ">I")
        )
        _check_container_size(stream, count, 2)
        for _ in range(count):
            skip_value(stream, depth + 1)
            skip_value(stream, depth + 1)
        return
    if marker == 0xC1:
        raise InvalidMessagePack("0xc1 is not a valid MessagePack marker")
    raise InvalidMessagePack(f"unknown MessagePack marker 0x{marker:02x}")


MemberConsumer = Callable[[MemberSummary, int, int], None]


def _scan_one_report(
    stream: ByteStream,
    report_index: int,
    *,
    consumer: MemberConsumer | None = None,
    report_start: int | None = None,
) -> ReportSummary:
    if report_start is None:
        report_start = stream.pos
    report_hash = hashlib.sha256()
    stream.add_tap(report_hash)
    try:
        count = _read_array_header(stream)
        header_length = stream.pos - report_start
        _check_container_size(stream, count)
        member_count = 0
        for item_index in range(count):
            item_start = stream.pos
            item_hash = hashlib.sha256()
            stream.add_tap(item_hash)
            try:
                field_count = _read_array_header(stream)
                if field_count != 3:
                    raise ReportShapeError(
                        f"report item must have 3 fields, got {field_count}"
                    )
                item_time = _read_scalar(stream, field="time")
                item_id = _read_scalar(stream, field="original_id")
                skip_value(stream)
            finally:
                stream.remove_tap(item_hash)
            member = MemberSummary(
                report_index=report_index,
                item_index=item_index,
                offset=item_start,
                length=stream.pos - item_start,
                sha256=item_hash.hexdigest(),
                time=item_time,
                original_id=item_id,
            )
            member_count += 1
            if consumer is not None:
                consumer(member, report_start, header_length)
    finally:
        stream.remove_tap(report_hash)
    return ReportSummary(
        start=report_start,
        length=stream.pos - report_start,
        header_length=header_length,
        sha256=report_hash.hexdigest(),
        item_count=member_count,
    )


def _scan_stream(
    fp: BinaryIO,
    start: int,
    end: int,
    *,
    store=None,
) -> tuple[tuple[ReportSummary, ...], str]:
    stream = ByteStream(fp, start, end)
    batch_hash = hashlib.sha256()
    stream.add_tap(batch_hash)
    reports: list[ReportSummary] = []
    try:
        while not stream.at_eof():
            report_index = len(reports)
            report_start = stream.pos
            sink = None
            if store is not None:
                sink = store.new_report_sink()
                stream.add_sink(sink)
            try:
                report = _scan_one_report(
                    stream, report_index, report_start=report_start, consumer=None
                )
            finally:
                if sink is not None:
                    stream.remove_sink(sink)
            if store is not None:
                digest = store.commit_report(report.sha256, sink)
                if digest != report.sha256:
                    raise InvalidMessagePack("report changed while being stored")
            # A second scan would double I/O.  Instead, items are emitted by a
            # dedicated pass over the stored report; here only boundaries and
            # hashes are collected.
            reports.append(report)
    except BaseException:
        if "sink" in locals() and sink is not None:
            store.discard_report(sink)
        raise
    return tuple(reports), batch_hash.hexdigest()


def scan_batch(
    fp: BinaryIO,
    *,
    start: int = 0,
    end: int | None = None,
    store=None,
) -> tuple[tuple[ReportSummary, ...], str]:
    """Scan and optionally store complete reports, returning summaries."""

    if end is None:
        fp.seek(0, 2)
        end = fp.tell()
    fp.seek(start)
    return _scan_stream(fp, start, end, store=store)


def scan_report(
    fp: BinaryIO,
    report_index: int,
    *,
    expected_length: int | None = None,
    consumer: MemberConsumer,
) -> ReportSummary:
    """Scan one report from ``fp`` and call ``consumer(member, start, hdr)``.

    ``consumer`` receives the member summary, the report's absolute start
    offset, and its header length.  The completed report summary is returned.
    """

    stream = ByteStream(fp, 0, expected_length if expected_length is not None else _file_size(fp))
    return _scan_one_report(stream, report_index, consumer=consumer)


def _file_size(fp: BinaryIO) -> int:
    position = fp.tell()
    fp.seek(0, 2)
    size = fp.tell()
    fp.seek(position)
    return size


def parse_reports(fp: BinaryIO, *, start: int = 0, end: int | None = None) -> ParseResult:
    """Parse all reports and items into memory.  Intended for validation."""

    if end is None:
        fp.seek(0, 2)
        end = fp.tell()
    fp.seek(start)
    stream = ByteStream(fp, start, end)
    batch_hash = hashlib.sha256()
    stream.add_tap(batch_hash)
    reports: list[ParsedReport] = []
    while not stream.at_eof():
        report_start = stream.pos
        report_hash = hashlib.sha256()
        stream.add_tap(report_hash)
        try:
            count = _read_array_header(stream)
            header_length = stream.pos - report_start
            _check_container_size(stream, count)
            items: list[ParsedItem] = []
            for item_index in range(count):
                item_start = stream.pos
                item_hash = hashlib.sha256()
                stream.add_tap(item_hash)
                try:
                    field_count = _read_array_header(stream)
                    if field_count != 3:
                        raise ReportShapeError(
                            f"report item must have 3 fields, got {field_count}"
                        )
                    item_time = _read_scalar(stream, field="time")
                    item_id = _read_scalar(stream, field="original_id")
                    skip_value(stream)
                finally:
                    stream.remove_tap(item_hash)
                items.append(
                    ParsedItem(
                        time=item_time,
                        original_id=item_id,
                        original_start=item_start - report_start,
                        length=stream.pos - item_start,
                        sha256=item_hash.hexdigest(),
                        item_index=item_index,
                    )
                )
        finally:
            stream.remove_tap(report_hash)
        report_length = stream.pos - report_start
        reports.append(
            ParsedReport(
                start=report_start,
                length=report_length,
                header_length=header_length,
                sha256=report_hash.hexdigest(),
                item_count=len(items),
                items=tuple(items),
            )
        )
    return ParseResult(
        reports=tuple(reports),
        total_bytes=end - start,
        batch_sha256=batch_hash.hexdigest(),
    )


def spool_reports(
    fp: BinaryIO,
    *,
    start: int = 0,
    end: int | None = None,
    store,
) -> tuple[tuple[ReportSummary, ...], tuple[MemberSummary, ...], str]:
    """Store reports and return report summaries plus all member summaries.

    This helper materialises member summaries and is meant for small inputs.
    ``Archive`` uses :func:`scan_batch` and :func:`scan_report` so a single
    very large report never has all of its members in memory.
    """

    if end is None:
        fp.seek(0, 2)
        end = fp.tell()
    fp.seek(start)
    reports, batch_sha256 = _scan_stream(fp, start, end, store=store)
    members: list[MemberSummary] = []
    for report_index, report in enumerate(reports):
        path = store.path_for(report.sha256)
        with open(path, "rb") as report_fp:

            def collect(member, _report_start, _header, _out=members):
                _out.append(member)

            scan_report(
                report_fp,
                report_index,
                expected_length=report.length,
                consumer=collect,
            )
    return reports, tuple(members), batch_sha256


class ReportStore:
    """Content-addressed report storage built on a directory."""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = os.fspath(root)
        os.makedirs(self.root, exist_ok=True)

    def path_for(self, digest: str) -> str:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("invalid report digest")
        return os.path.join(self.root, digest[:2], digest[2:] + ".report")

    def new_report_sink(self):
        fd, path = tempfile.mkstemp(prefix="report-", dir=self.root)
        return _ReportSink(os.fdopen(fd, "wb"), path)

    def discard_report(self, sink) -> None:
        sink.discard()

    def commit_report(self, digest: str, sink) -> str:
        return sink.commit(self.path_for(digest))

    def open(self, digest: str) -> BinaryIO:
        return open(self.path_for(digest), "rb")

    def exists(self, digest: str) -> bool:
        return os.path.exists(self.path_for(digest))


class _ReportSink:
    def __init__(self, fp: BinaryIO, path: str):
        self._fp = fp
        self._path = path
        self._hash = hashlib.sha256()
        self._size = 0

    @property
    def path(self) -> str:
        return self._path

    def write(self, data: bytes) -> int:
        self._hash.update(data)
        self._size += len(data)
        return self._fp.write(data)

    def commit(self, destination: str) -> str:
        digest = self._hash.hexdigest()
        self._fp.flush()
        os.fsync(self._fp.fileno())
        self._fp.close()
        if os.path.exists(destination):
            os.unlink(self._path)
            return digest
        parent = os.path.dirname(destination)
        os.makedirs(parent, exist_ok=True)
        # fsync the new shard directory so the rename is durable.
        directory_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
            os.replace(self._path, destination)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return digest

    def discard(self) -> None:
        if not self._fp.closed:
            self._fp.close()
        try:
            os.unlink(self._path)
        except FileNotFoundError:
            pass


class ReportView:
    """Random access to a single content-addressed report."""

    def __init__(self, path: str, digest: str):
        self.path = path
        self.digest = digest
        self._fp = None

    def __enter__(self):
        self._fp = open(self.path, "rb")
        return self

    def __exit__(self, *exc):
        if self._fp is not None:
            self._fp.close()
            self._fp = None
        return False

    def copy_range(self, start: int, length: int, sink, hasher=None) -> None:
        if self._fp is None:
            raise ValueError("report view is not open")
        copy_range(self._fp, start, length, sink, hasher=hasher)

    def read_range(self, start: int, length: int) -> bytes:
        if self._fp is None:
            raise ValueError("report view is not open")
        self._fp.seek(start)
        data = self._fp.read(length)
        if len(data) != length:
            raise VolumeSourceError("report ended before requested range")
        return data

    def equal_to(self, other: "ReportView", start: int, other_start: int, length: int) -> bool:
        if self._fp is None or other._fp is None:
            raise ValueError("report view is not open")
        return ranges_equal(self._fp, start, length, other._fp, other_start, length)
