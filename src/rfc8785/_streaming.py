"""
Streaming RFC 8785 (JCS) canonicalization.

This module is NOT a public API, and is not considered stable.

The canonicalizers in `_impl` require a fully decoded Python object tree,
which means that the complete JSON package (and its decoded form) has to fit
in memory.  The code in this module instead drives a single forward-only
pass over a binary JSON stream:

* the input is read in fixed-size chunks and can never be seeked;
* object member values are spooled to temporary storage in source order and
  only emitted in UTF-16 key order once the whole document has been
  validated;
* array elements are spooled in their true order, which is also the
  canonical order;
* duplicate object keys (including differently-escaped forms of the same
  key) are rejected, instead of letting the last occurrence win;
* every accepted key/value pair is recorded together with the byte span it
  occupied in the original package and the span it occupies in the signed
  canonical output.

Neither the complete source nor a complete decoded tree is ever held in
memory: decoded strings are re-encoded straight into spool storage, and the
only per-key in-memory state is the encoded key and the bookkeeping needed
to sort it and locate its spooled value.
"""

from __future__ import annotations

import codecs
import io
import tempfile
import typing
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from . import _impl


@runtime_checkable
class _ByteSource(Protocol):
    """The only input capability the canonicalizer needs: blocking reads."""

    def read(self, size: int = -1) -> bytes: ...


_LITERALS = {
    ord("t"): b"true",
    ord("f"): b"false",
    ord("n"): b"null",
}

_WS = frozenset((0x20, 0x09, 0x0A, 0x0D))

# Re-encode decoded string chunks in batches of this many characters; the
# boundary is only ever crossed on ordinary scalar values, so surrogate
# pairs can never be split across two chunks.
_STRING_FLUSH_CHARS = 4096


class StreamingCanonicalizationError(_impl.CanonicalizationError):
    """
    A failure while streaming a JSON package.

    The package is never published in partial form: when this error is
    raised, no canonical output is available and all temporary storage for
    the attempt has been discarded.

    Attributes:
        position: Absolute byte offset in the source stream at which the
            problem was detected, or `None` if unavailable.
        object_position: Absolute byte offset of the opening brace of the
            nearest enclosing object, or `None` when no object encloses the
            failure.
    """

    position: int | None
    object_position: int | None

    def __init__(
        self,
        message: str,
        *,
        position: int | None = None,
        object_position: int | None = None,
    ) -> None:
        super().__init__(message)
        self.position = position
        self.object_position = object_position


class DuplicateKeyError(StreamingCanonicalizationError):
    """
    An object contained two members with the same decoded key.

    JSON member names are compared after unescaping, so `"x"` and
    `"\\u0078"` are the same key.  The second occurrence is rejected
    instead of overwriting the first one.
    """


@dataclass(frozen=True)
class Span:
    """A half-open byte interval ``[start, end)``."""

    start: int
    end: int


@dataclass(frozen=True)
class KeyLocation:
    """
    Where one object member lives in the source and in the canonical output.

    Attributes:
        key: The decoded member name.
        key_span: Bytes occupied by the key token (including its quotes)
            in the original package.
        value_span: Bytes occupied by the value token in the original
            package.
        canonical_span: Bytes occupied by the canonical ``"key":value``
            member in the signed output.
    """

    key: str
    key_span: Span
    value_span: Span
    canonical_span: Span


@dataclass(frozen=True)
class CanonicalizationResult:
    """The signed bytes together with the source/output cross-reference."""

    canonical: bytes
    locations: tuple[KeyLocation, ...]


class _BytesAdapter:
    """Minimal binary file-like wrapper around an in-memory `bytes` value."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._idx = 0

    def read(self, size: int = -1) -> bytes:
        start = self._idx
        if size is None or size < 0:
            self._idx = len(self._data)
        else:
            self._idx = min(len(self._data), start + size)
        return self._data[start : self._idx]


class _ByteReader:
    """Forward-only byte reader over a stream or a `bytes` buffer."""

    def __init__(self, source: _ByteSource | bytes, chunk_size: int) -> None:
        if isinstance(source, (bytes, bytearray, memoryview)):
            self._stream: _ByteSource = _BytesAdapter(bytes(source))
        elif isinstance(source, _ByteSource):
            self._stream = source
        else:
            raise TypeError("source must be bytes or a binary stream with a read() method")

        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self._chunk_size = chunk_size
        self._buf = b""
        self._idx = 0
        self.pos = 0
        self.max_buffered = 0

    def read_byte(self) -> int:
        if self._idx >= len(self._buf):
            self._buf = self._stream.read(self._chunk_size) or b""
            self._idx = 0
            if len(self._buf) > self.max_buffered:
                self.max_buffered = len(self._buf)
            if not self._buf:
                return -1
        byte = self._buf[self._idx]
        self._idx += 1
        self.pos += 1
        return byte

    def unread(self) -> None:
        # Only single-byte ASCII lookahead is ever pushed back.
        if self._idx == 0:
            raise StreamingCanonicalizationError("internal reader underflow")
        self._idx -= 1
        self.pos -= 1


def _escape_replace(match: typing.Any) -> str:
    return _impl._ESCAPE_DCT[match.group(0)]


def _encode_chunk(text: str) -> bytes:
    # Strict UTF-8 encoding mirrors `_impl._serialize_str`, including the
    # rejection of lone surrogates.
    try:
        return _impl._ESCAPE.sub(_escape_replace, text).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StreamingCanonicalizationError("input contains non-UTF-8 codepoints") from exc


class _StringScanner:
    """
    Scans one JSON string token.

    The opening quote has already been consumed by the caller.  In value
    mode the canonical string is streamed into `sink` as it is decoded, so
    arbitrarily long string values never need to be held as a whole.  In
    key mode (`sink` is `None`) the decoded characters are returned instead.
    """

    _SIMPLE_ESCAPES = {
        ord('"'): '"',
        ord("\\"): "\\",
        ord("/"): "/",
        ord("b"): "\b",
        ord("f"): "\f",
        ord("n"): "\n",
        ord("r"): "\r",
        ord("t"): "\t",
    }

    def __init__(self, reader: _ByteReader, sink: typing.IO[bytes] | None) -> None:
        self._reader = reader
        self._sink = sink
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._buffer: list[str] = []
        self._pending_surrogate: str | None = None

    def _flush(self) -> None:
        if self._sink is not None and self._buffer:
            self._sink.write(_encode_chunk("".join(self._buffer)))
        self._buffer.clear()

    def _take_char(self) -> str:
        # Feed the incremental decoder one byte at a time until it emits a
        # complete character; multi-byte sequences may straddle two reads.
        while True:
            byte = self._reader.read_byte()
            if byte == -1:
                raise StreamingCanonicalizationError(
                    "unterminated string", position=self._reader.pos
                )
            try:
                char = self._decoder.decode(bytes((byte,)))
            except UnicodeDecodeError as exc:
                raise StreamingCanonicalizationError(
                    "input contains non-UTF-8 codepoints", position=self._reader.pos
                ) from exc
            if char:
                return char

    def _accept(self, char: str) -> None:
        code = ord(char)
        if 0xD800 <= code <= 0xDBFF:
            if self._pending_surrogate is not None:
                raise StreamingCanonicalizationError(
                    "invalid surrogate pair", position=self._reader.pos
                )
            self._pending_surrogate = char
            return
        if 0xDC00 <= code <= 0xDFFF:
            high = self._pending_surrogate
            if high is None:
                # Lone low surrogate; strict UTF-8 encoding rejects it.
                self._buffer.append(char)
            else:
                self._pending_surrogate = None
                paired = 0x10000 + ((ord(high) - 0xD800) << 10) + (code - 0xDC00)
                self._buffer.append(chr(paired))
        else:
            if self._pending_surrogate is not None:
                self._buffer.append(self._pending_surrogate)
                self._pending_surrogate = None
            self._buffer.append(char)

        if self._sink is not None and len(self._buffer) >= _STRING_FLUSH_CHARS:
            self._flush()

    def _read_escape(self) -> str:
        marker = self._reader.read_byte()
        if marker == -1:
            raise StreamingCanonicalizationError(
                "unterminated string escape", position=self._reader.pos
            )
        simple = self._SIMPLE_ESCAPES.get(marker)
        if simple is not None:
            return simple
        if marker != ord("u"):
            raise StreamingCanonicalizationError(
                f"invalid string escape: \\{chr(marker)}",
                position=self._reader.pos,
            )
        digits = bytearray()
        for _ in range(4):
            nibble = self._reader.read_byte()
            if nibble == -1:
                raise StreamingCanonicalizationError(
                    "truncated \\u escape", position=self._reader.pos
                )
            digits.append(nibble)
        try:
            code = int(digits.decode("ascii"), 16)
        except ValueError as exc:
            raise StreamingCanonicalizationError(
                f"invalid \\u escape: \\u{digits.decode('ascii', 'replace')}",
                position=self._reader.pos,
            ) from exc
        return chr(code)

    def run(self) -> str:
        if self._sink is not None:
            self._sink.write(b'"')
        while True:
            char = self._take_char()
            if char == '"':
                break
            if char == "\\":
                char = self._read_escape()
            elif ord(char) < 0x20:
                raise StreamingCanonicalizationError(
                    "unescaped control character in string", position=self._reader.pos
                )
            # The same surrogate pairing applies to keys and values; key
            # mode simply keeps the decoded characters instead of encoding.
            self._accept(char)

        if self._pending_surrogate is not None:
            self._buffer.append(self._pending_surrogate)
            self._pending_surrogate = None

        if self._sink is None:
            return "".join(self._buffer)

        self._flush()
        self._sink.write(b'"')
        return ""


@dataclass
class _Entry:
    utf16_key: bytes
    key_span: Span
    value_span: Span
    seg_start: int
    seg_len: int
    child_locations: list[KeyLocation]


class _Frame:
    def __init__(self, kind: str, source_start: int, sink: typing.IO[bytes]) -> None:
        self.kind = kind  # "o" for object, "a" for array
        self.source_start = source_start
        self.sink = sink
        # Object state: "key" (expect key or }), "value", "after".
        # Array state: "elem" (expect value or ]), "after".
        self.state = "key" if kind == "o" else "elem"
        self.after_comma = False
        self.entries: list[_Entry] = []
        self.keys: set[bytes] = set()
        self.element_count = 0
        self.locations: list[KeyLocation] = []
        self.pending_seg_start = 0
        self.pending_value_start: int | None = None
        self.pending_value_span: Span | None = None
        self.pending_key_span: Span | None = None
        self.pending_utf16: bytes | None = None


def _shift(location: KeyLocation, delta: int) -> KeyLocation:
    span = location.canonical_span
    return KeyLocation(
        location.key,
        location.key_span,
        location.value_span,
        Span(span.start + delta, span.end + delta),
    )


class CanonicalStream:
    """
    Incremental JCS canonicalizer for one forward-only JSON package.

    Args:
        source: A binary stream (anything with a blocking `read(int)`) or
            a `bytes` object.  The stream is read exactly once and never
            seeked.
        chunk_size: Number of bytes pulled from `source` per read.  Every
            output (canonical bytes, locations, failure positions) is
            independent of this value; it only controls memory usage.
        spool_size: How many bytes a frame's spool buffer may hold in
            memory before rolling over to a temporary file.
        spool_dir: Directory for rolled-over temporary files.

    Typical use:

        with CanonicalStream(stream) as canonical:
            canonical.run()
            signed = canonical.read_output()
            for loc in canonical.locations:
                ...
    """

    def __init__(
        self,
        source: _ByteSource | bytes,
        *,
        chunk_size: int = 1 << 16,
        spool_size: int = 1 << 20,
        spool_dir: str | None = None,
    ) -> None:
        self._reader = _ByteReader(source, chunk_size)
        self._spool_size = spool_size
        self._spool_dir = spool_dir
        self._spools: list[typing.IO[bytes]] = []
        self._stack: list[_Frame] = []
        self._root_sink: typing.IO[bytes] | None = None
        self._root_locations: list[KeyLocation] = []
        self._done = False
        self._failed = False
        self._locations: tuple[KeyLocation, ...] | None = None

    def __enter__(self) -> CanonicalStream:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Discard all temporary storage, including any partial output."""
        while self._spools:
            self._spools.pop().close()
        self._root_sink = None

    def _new_spool(self) -> typing.IO[bytes]:
        spool = tempfile.SpooledTemporaryFile(max_size=self._spool_size, dir=self._spool_dir)
        self._spools.append(spool)
        return spool

    @property
    def locations(self) -> tuple[KeyLocation, ...]:
        """The source/output cross-reference, available only after success."""
        if not self._done or self._locations is None:
            raise StreamingCanonicalizationError("stream has not produced a verified package")
        return self._locations

    @property
    def reader_position(self) -> int:
        """Absolute source offset reached so far."""
        return self._reader.pos

    @property
    def max_input_bytes_buffered(self) -> int:
        """Largest single input chunk held in memory at any point."""
        return self._reader.max_buffered

    def read_output(self) -> bytes:
        """Read back the signed canonical bytes; only valid after `run`."""
        if not self._done or self._root_sink is None:
            raise StreamingCanonicalizationError("stream has not produced a verified package")
        self._root_sink.seek(0)
        return self._root_sink.read()

    def iter_output(self, block_size: int = 1 << 20) -> typing.Iterator[bytes]:
        """
        Yield the signed canonical bytes in fixed-size blocks.

        Unlike `read_output`, this never materializes the whole package in
        memory, which is what makes the result a genuinely signable stream
        for multi-million-key packages.  Only valid after a successful `run`.
        """
        if not self._done or self._root_sink is None:
            raise StreamingCanonicalizationError("stream has not produced a verified package")
        if block_size <= 0:
            raise ValueError("block_size must be positive")
        self._root_sink.seek(0)
        while True:
            block = self._root_sink.read(block_size)
            if not block:
                return
            yield block

    def write_output(self, sink: typing.IO[bytes]) -> int:
        """
        Stream the signed canonical bytes into `sink`, returning byte count.

        Only valid after a successful `run`; the spooled package is copied in
        bounded blocks rather than being read into memory all at once.
        """
        written = 0
        for block in self.iter_output():
            sink.write(block)
            written += len(block)
        return written

    def _error(
        self, message: str, *, frame: _Frame | None = None
    ) -> StreamingCanonicalizationError:
        object_position: int | None = None
        if frame is not None and frame.kind == "o":
            object_position = frame.source_start
        else:
            for ancestor in reversed(self._stack):
                if ancestor.kind == "o":
                    object_position = ancestor.source_start
                    break
        return StreamingCanonicalizationError(
            message,
            position=self._reader.pos,
            object_position=object_position,
        )

    def _skip_ws(self) -> None:
        while True:
            byte = self._reader.read_byte()
            if byte == -1:
                return
            if byte not in _WS:
                self._reader.unread()
                return

    def _scan_string(self, sink: typing.IO[bytes] | None) -> tuple[str, Span]:
        start = self._reader.pos - 1  # opening quote already consumed
        decoded = _StringScanner(self._reader, sink).run()
        return decoded, Span(start, self._reader.pos)

    def _scan_number(self, first: int) -> tuple[bytes, Span]:
        start = self._reader.pos - 1  # first number byte already consumed
        raw = bytearray((first,))

        def take() -> int:
            byte = self._reader.read_byte()
            if byte != -1:
                raw.append(byte)
            return byte

        def take_digits() -> None:
            while True:
                byte = self._reader.read_byte()
                if byte == -1 or not (ord("0") <= byte <= ord("9")):
                    if byte != -1:
                        self._reader.unread()
                    return
                raw.append(byte)

        digit = first
        if digit == ord("-"):
            digit = take()
        if digit == ord("0"):
            pass
        elif ord("1") <= digit <= ord("9"):
            take_digits()
        else:
            raise self._error("invalid number")

        byte = self._reader.read_byte()
        if byte == ord("."):
            raw.append(byte)
            digit = take()
            if not (ord("0") <= digit <= ord("9")):
                raise self._error("invalid number fraction")
            take_digits()
            byte = self._reader.read_byte()

        if byte in (ord("e"), ord("E")):
            raw.append(byte)
            sign_or_digit = take()
            if sign_or_digit in (ord("+"), ord("-")):
                sign_or_digit = take()
            if not (ord("0") <= sign_or_digit <= ord("9")):
                raise self._error("invalid number exponent")
            take_digits()
        elif byte != -1:
            self._reader.unread()

        return bytes(raw), Span(start, self._reader.pos)

    def _canonical_number(self, raw: bytes, frame: _Frame | None) -> bytes:
        if 0x2E in raw or 0x65 in raw or 0x45 in raw:  # '.', 'e', 'E'
            try:
                value = float(raw)
            except ValueError as exc:
                raise self._error("invalid number", frame=frame) from exc
            buffer = io.BytesIO()
            try:
                _impl._serialize_float(value, buffer)
            except _impl.FloatDomainError as exc:
                self._attach_position(exc, frame)
                raise
            return buffer.getvalue()

        try:
            value = int(raw)
        except ValueError as exc:
            raise self._error("invalid number", frame=frame) from exc
        if value < _impl._INT_MIN or value > _impl._INT_MAX:
            error = _impl.IntegerDomainError(value)
            self._attach_position(error, frame)
            raise error
        return str(value).encode("ascii")

    def _attach_position(self, error: Exception, frame: _Frame | None) -> None:
        object_position: int | None = None
        if frame is not None and frame.kind == "o":
            object_position = frame.source_start
        else:
            for ancestor in reversed(self._stack):
                if ancestor.kind == "o":
                    object_position = ancestor.source_start
                    break
        error.position = self._reader.pos  # type: ignore[attr-defined]
        error.object_position = object_position  # type: ignore[attr-defined]

    def _scan_literal(self, first: int) -> bytes:
        expected = _LITERALS.get(first)
        if expected is None:
            raise self._error("unexpected token")
        for byte in expected[1:]:
            actual = self._reader.read_byte()
            if actual != byte:
                raise self._error(f"invalid literal starting with {chr(first)}")
        return expected

    def _release(self, spool: typing.IO[bytes]) -> None:
        spool.close()
        self._spools.remove(spool)

    @staticmethod
    def _copy(src: typing.IO[bytes], dst: typing.IO[bytes]) -> None:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                return
            dst.write(chunk)

    def _complete_member(self, frame: _Frame, child_locations: list[KeyLocation]) -> None:
        seg_start = frame.pending_seg_start
        seg_len = frame.sink.tell() - seg_start
        assert frame.pending_utf16 is not None
        assert frame.pending_key_span is not None
        assert frame.pending_value_span is not None
        frame.entries.append(
            _Entry(
                frame.pending_utf16,
                frame.pending_key_span,
                frame.pending_value_span,
                seg_start,
                seg_len,
                child_locations,
            )
        )
        frame.pending_utf16 = None
        frame.pending_key_span = None
        frame.pending_value_span = None
        frame.pending_value_start = None
        frame.state = "after"

    def _handoff(self, out: typing.IO[bytes], locations: list[KeyLocation]) -> None:
        """Place a completed child container into its parent's sink."""
        out.seek(0)
        if not self._stack:
            assert self._root_sink is not None
            self._root_locations.extend(locations)
            self._copy(out, self._root_sink)
            return

        parent = self._stack[-1]
        if parent.kind == "a":
            start = parent.sink.tell()
            self._copy(out, parent.sink)
            parent.locations.extend(_shift(loc, start) for loc in locations)
            parent.element_count += 1
            parent.state = "after"
            return

        start = parent.sink.tell()
        assert start == parent.pending_seg_start
        self._copy(out, parent.sink)
        if parent.pending_value_span is None:
            assert parent.pending_value_start is not None
            parent.pending_value_span = Span(parent.pending_value_start, self._reader.pos)
        self._complete_member(parent, [_shift(loc, start) for loc in locations])

    def _begin_value(self, first: int) -> None:
        frame = self._stack[-1] if self._stack else None

        if frame is not None and frame.kind == "a":
            frame.after_comma = False
            if frame.element_count:
                frame.sink.write(b",")

        value_start = self._reader.pos - 1
        if frame is not None and frame.kind == "o":
            frame.pending_value_start = value_start

        if first == ord("{"):
            self._stack.append(_Frame("o", value_start, self._new_spool()))
            return
        if first == ord("["):
            self._stack.append(_Frame("a", value_start, self._new_spool()))
            return

        if first == ord('"'):
            target = self._root_sink if frame is None else frame.sink
            self._scan_string(target)
            value_span = Span(value_start, self._reader.pos)
            canonical: bytes | None = None
        elif first in _LITERALS:
            canonical = self._scan_literal(first)
            value_span = Span(value_start, self._reader.pos)
        elif first == ord("-") or ord("0") <= first <= ord("9"):
            raw, value_span = self._scan_number(first)
            canonical = self._canonical_number(raw, frame)
        else:
            raise self._error("unexpected token", frame=frame)

        if frame is None:
            assert self._root_sink is not None
            if canonical is not None:
                self._root_sink.write(canonical)
            return

        if frame.kind == "a":
            if canonical is not None:
                frame.sink.write(canonical)
            frame.element_count += 1
            frame.state = "after"
            return

        frame.pending_value_span = value_span
        if canonical is not None:
            frame.sink.write(canonical)
        self._complete_member(frame, [])

    def _finalize_array(self, frame: _Frame) -> None:
        out = self._new_spool()
        out.write(b"[")
        frame.sink.seek(0)
        self._copy(frame.sink, out)
        out.write(b"]")
        locations = [_shift(loc, 1) for loc in frame.locations]
        self._handoff(out, locations)
        self._release(frame.sink)
        self._release(out)

    def _finalize_object(self, frame: _Frame) -> None:
        out = self._new_spool()
        out.write(b"{")
        locations: list[KeyLocation] = []
        frame.entries.sort(key=lambda entry: entry.utf16_key)
        for index, entry in enumerate(frame.entries):
            if index:
                out.write(b",")
            canonical_start = out.tell()
            key = entry.utf16_key.decode("utf-16-be")
            _impl._serialize_str(key, out)
            out.write(b":")
            segment_origin = out.tell()
            frame.sink.seek(entry.seg_start)
            remaining = entry.seg_len
            while remaining:
                chunk = frame.sink.read(min(1 << 20, remaining))
                if not chunk:
                    raise StreamingCanonicalizationError("truncated spooled value")
                out.write(chunk)
                remaining -= len(chunk)
            locations.append(
                KeyLocation(
                    key,
                    entry.key_span,
                    entry.value_span,
                    Span(canonical_start, out.tell()),
                )
            )
            delta = segment_origin - entry.seg_start
            locations.extend(_shift(loc, delta) for loc in entry.child_locations)
        out.write(b"}")
        self._handoff(out, locations)
        self._release(frame.sink)
        self._release(out)

    def run(self) -> None:
        """Drive the package to completion, validating every byte."""
        if self._done:
            raise StreamingCanonicalizationError("stream has already been consumed")
        if self._failed:
            raise StreamingCanonicalizationError("stream has already failed")
        self._root_sink = self._new_spool()
        try:
            self._skip_ws()
            first = self._reader.read_byte()
            if first == -1:
                raise self._error("empty JSON package")
            self._begin_value(first)

            while self._stack:
                frame = self._stack[-1]
                self._skip_ws()
                byte = self._reader.read_byte()

                if frame.kind == "o":
                    if frame.state == "key":
                        if byte == ord("}"):
                            if frame.after_comma:
                                raise self._error("trailing comma in object", frame=frame)
                            self._stack.pop()
                            self._finalize_object(frame)
                            continue
                        if byte != ord('"'):
                            raise self._error("expected object key", frame=frame)
                        frame.after_comma = False
                        key, key_span = self._scan_string(None)
                        try:
                            key.encode("utf-8")
                        except UnicodeEncodeError as exc:
                            raise StreamingCanonicalizationError(
                                "input contains non-UTF-8 codepoints",
                                position=key_span.start,
                                object_position=frame.source_start,
                            ) from exc
                        utf16_key = key.encode("utf-16-be")
                        if utf16_key in frame.keys:
                            raise DuplicateKeyError(
                                f"duplicate object key: {key!r}",
                                position=key_span.start,
                                object_position=frame.source_start,
                            )
                        frame.keys.add(utf16_key)
                        self._skip_ws()
                        colon = self._reader.read_byte()
                        if colon != ord(":"):
                            raise self._error("expected ':' after object key", frame=frame)
                        frame.pending_key_span = key_span
                        frame.pending_utf16 = utf16_key
                        frame.pending_seg_start = frame.sink.tell()
                        frame.state = "value"
                    elif frame.state == "value":
                        if byte == -1:
                            raise self._error("unterminated object", frame=frame)
                        self._begin_value(byte)
                    else:
                        if byte == ord(","):
                            frame.state = "key"
                            frame.after_comma = True
                        elif byte == ord("}"):
                            self._stack.pop()
                            self._finalize_object(frame)
                        else:
                            raise self._error("expected ',' or '}'", frame=frame)
                else:
                    if frame.state == "elem":
                        if byte == ord("]"):
                            if frame.after_comma:
                                raise self._error("trailing comma in array", frame=frame)
                            self._stack.pop()
                            self._finalize_array(frame)
                            continue
                        if byte == -1:
                            raise self._error("unterminated array", frame=frame)
                        self._begin_value(byte)
                    else:
                        if byte == ord(","):
                            frame.state = "elem"
                            frame.after_comma = True
                        elif byte == ord("]"):
                            self._stack.pop()
                            self._finalize_array(frame)
                        else:
                            raise self._error("expected ',' or ']'", frame=frame)

            self._skip_ws()
            trailing = self._reader.read_byte()
            if trailing != -1:
                raise self._error("trailing data after JSON package")
        except BaseException:
            self._failed = True
            self.close()
            raise

        self._done = True
        self._locations = tuple(self._root_locations)


def canonicalize(
    source: _ByteSource | bytes,
    *,
    chunk_size: int = 1 << 16,
    spool_size: int = 1 << 20,
    spool_dir: str | None = None,
) -> CanonicalizationResult:
    """
    Canonicalize one forward-only JSON package.

    Returns the signed RFC 8785 bytes and a cross-reference between object
    members in the source package and their canonical positions.  Raises a
    `CanonicalizationError` subclass (with `position` and
    `object_position` attributes where applicable) without publishing any
    partial output when the package cannot be fully verified.
    """
    with CanonicalStream(
        source,
        chunk_size=chunk_size,
        spool_size=spool_size,
        spool_dir=spool_dir,
    ) as stream:
        stream.run()
        return CanonicalizationResult(stream.read_output(), stream.locations)
