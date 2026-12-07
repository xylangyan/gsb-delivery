# -*- coding: utf-8 -*-
"""Incremental binary-chunk reading for unicodecsv.

The night-shift inventory device hands binary chunks to the reader in
order.  Chunks may split UTF-8 sequences, UTF-16 surrogate pairs, or a
CRLF pair.  These readers therefore decode and parse incrementally and
emit a logical record only after it is complete.

A *receipt* contains the parsed row and the half-open byte range the
record occupied in the original volume::

    receipt.row              # list of fields
    receipt.start, receipt.end
    receipt.byte_range       # (start, end)
    receipt.raw              # original bytes for the record

:meth:`ChunkedUnicodeReader.state` saves the confirmed position and the
raw confirmed bytes.  A replacement reader can be opened at the saved
block position without seeking a file.  Bytes replayed by the device are
compared with the saved bytes: a match is ignored, while a changed
confirmed range suspends recovery with :class:`ResumeConflict`.
"""

import codecs
import csv
import hashlib

__all__ = [
    'RecordReceipt',
    'ReceiptBatch',
    'ResumeState',
    'ChunkError',
    'ResumeConflict',
    'ChunkDecodeError',
    'ChunkedUnicodeReader',
    'ChunkedDictReader',
    'ChunkReader',
    'ChunkedReader',
    'UnicodeChunkReader',
    'UnicodeChunkedReader',
    'DictChunkReader',
    'chunked_reader',
    'chunked_dict_reader',
]


def _normalise_encoding(encoding):
    return encoding.replace('_', '-').lower()


def _as_bytes(chunk):
    if isinstance(chunk, (bytes, bytearray, memoryview)):
        return bytes(chunk)
    raise TypeError('binary chunk must be bytes-like, not %r'
                    % type(chunk).__name__)


def _split_chunk(chunk):
    """Return ``(offset_or_none, data)`` for supported chunk shapes."""
    if isinstance(chunk, (bytes, bytearray, memoryview)):
        return None, bytes(chunk)
    if isinstance(chunk, tuple) and len(chunk) == 2:
        first, second = chunk
        if isinstance(first, int) and not isinstance(first, bool):
            return first, _as_bytes(second)
        if isinstance(second, int) and not isinstance(second, bool):
            return second, _as_bytes(first)
        raise TypeError('chunk tuple must contain an offset and bytes')
    if isinstance(chunk, dict):
        offset = _first_attr(chunk, ('offset', 'position', 'start',
                                     'byte_offset'))
        data = _first_attr(chunk, ('data', 'bytes', 'chunk', 'payload'))
        if data is None:
            raise TypeError('chunk mapping must contain bytes data')
        return offset, _as_bytes(data)
    offset = _first_attr(chunk, ('offset', 'position', 'start',
                                 'byte_offset'))
    data = _first_attr(chunk, ('data', 'bytes', 'chunk', 'payload'))
    if data is None:
        raise TypeError('unsupported chunk object %r' % (chunk,))
    return offset, _as_bytes(data)


def _first_attr(obj, names):
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        elif hasattr(obj, name):
            return getattr(obj, name)
    return None


def _digest(data):
    return hashlib.sha256(data).digest()


class RecordReceipt(object):
    """A complete logical record and its original byte range."""

    __slots__ = ('row', 'start', 'end', 'raw', 'volume_id', 'index',
                 'line_num')

    def __init__(self, row, start, end, raw=b'', volume_id=None, index=0,
                 line_num=None):
        self.row = row
        self.start = start
        self.end = end
        self.raw = raw
        self.volume_id = volume_id
        self.index = index
        self.line_num = index if line_num is None else line_num

    record = property(lambda self: self.row)
    fields = property(lambda self: self.row)
    data = property(lambda self: self.row)

    @property
    def byte_range(self):
        return (self.start, self.end)

    range = byte_range
    span = byte_range

    @property
    def offset(self):
        return self.start

    @property
    def length(self):
        return self.end - self.start

    start_offset = property(lambda self: self.start)
    end_offset = property(lambda self: self.end)
    start_byte = property(lambda self: self.start)
    end_byte = property(lambda self: self.end)
    range_start = property(lambda self: self.start)
    range_end = property(lambda self: self.end)

    def as_tuple(self):
        return (self.row, self.byte_range)

    def split(self):
        return self.row, self.byte_range

    @property
    def digest(self):
        return _digest(self.raw)

    def __iter__(self):
        yield self.row
        yield (self.start, self.end)

    def __len__(self):
        return 2

    def __getitem__(self, item):
        if item == 0:
            return self.row
        if item == 1:
            return (self.start, self.end)
        if isinstance(item, slice):
            return (self.row, (self.start, self.end))[item]
        raise IndexError(item)

    def __eq__(self, other):
        if isinstance(other, RecordReceipt):
            return (self.row == other.row and
                    self.start == other.start and self.end == other.end)
        if isinstance(other, tuple):
            if len(other) == 2:
                if isinstance(other[1], tuple) and len(other[1]) == 2:
                    return (self.row == other[0] and
                            self.byte_range == other[1])
                return self.row == other[0] and self.byte_range == other[1]
            if len(other) == 3:
                return (self.row, self.start, self.end) == other
        if isinstance(other, list):
            if len(other) == 2 and isinstance(other[1], tuple):
                return self.row == other[0] and self.byte_range == other[1]
            return self.row == other
        if isinstance(other, dict):
            return self.row == other
        return NotImplemented

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    __hash__ = None

    def __repr__(self):
        return 'RecordReceipt(%r, %d, %d)' % (self.row, self.start, self.end)

    def __reduce__(self):
        return (RecordReceipt, (self.row, self.start, self.end, self.raw,
                                self.volume_id, self.index, self.line_num))


class ReceiptBatch(list):
    """List of receipts returned by one chunk.

    It behaves as a list, and also proxies common receipt attributes to
    its last item so a one-record chunk can be handled either way.
    """

    def _last(self):
        return self[-1] if self else None

    def _attr(self, name):
        last = self._last()
        return None if last is None else getattr(last, name)

    row = property(lambda self: self._attr('row'))
    record = property(lambda self: self._attr('row'))
    start = property(lambda self: self._attr('start'))
    end = property(lambda self: self._attr('end'))
    byte_range = property(lambda self: self._attr('byte_range'))

    def __eq__(self, other):
        if isinstance(other, RecordReceipt):
            return len(self) == 1 and self[0] == other
        return list.__eq__(self, other)


class ResumeState(object):
    """Saved reader position, record boundaries and confirmed bytes."""

    def __init__(self, volume_id=None, position=0, records=(),
                 segments=(), byte_order=None, encoding='utf-8',
                 errors='strict', fieldnames=None, pending_bytes=b'',
                 pending_start=None):
        self.volume_id = volume_id
        self.position = position
        self.records = tuple(records)
        self.segments = tuple(segments)
        self.byte_order = byte_order
        self.encoding = encoding
        self.errors = errors
        self.fieldnames = fieldnames
        self.pending_bytes = bytes(pending_bytes)
        self.pending_start = pending_start

    @property
    def ranges(self):
        return tuple((record.start, record.end) for record in self.records)

    committed = ranges

    @property
    def end(self):
        return self.position

    def __repr__(self):
        return ('ResumeState(volume_id=%r, position=%r, records=%d)'
                % (self.volume_id, self.position, len(self.records)))


class ChunkError(csv.Error):
    pass


class ResumeConflict(ChunkError):
    """Replayed bytes differ from the caller's confirmed range."""

    def __init__(self, message, offset=None, expected=None, actual=None,
                 volume_id=None):
        super().__init__(message)
        self.offset = offset
        self.expected = expected
        self.actual = actual
        self.volume_id = volume_id
        self.suspended = True


class ChunkDecodeError(UnicodeDecodeError):
    """Strict decode error exposing the original pending bytes."""

    def __init__(self, encoding, object_, start, end, reason, raw=b'',
                 absolute=None):
        super().__init__(encoding, object_, start, end, reason)
        self.raw = raw
        self.pending_bytes = raw
        self.byte_range = (0, len(raw))
        self.absolute = absolute


class _RecordScanner(object):
    """Find logical CSV record boundaries without interpreting fields.

    The standard :mod:`csv` parser remains authoritative.  This scanner
    only decides where one logical record ends, honouring quotes, escapes
    and CR/LF/CRLF exactly as the csv module does.
    """

    def __init__(self, dialect):
        self.delimiter = dialect.delimiter
        self.quotechar = dialect.quotechar
        self.escapechar = dialect.escapechar
        self.doublequote = dialect.doublequote
        self.quoting = dialect.quoting
        self.skipinitialspace = dialect.skipinitialspace
        if self.quoting == csv.QUOTE_NONE:
            self.quotechar = None
            self.doublequote = False
        self._reset()

    def _reset(self):
        self._chars = []
        self._record_start = None
        self._record_end = None
        self._in_quote = False
        self._at_field_start = True
        self._escape_pending = False
        self._quote_pending = False
        self._pending_cr = False

    def _append(self, char, end):
        self._chars.append(char)
        self._record_end = end

    def _finish(self):
        if self._record_start is None:
            return None
        result = (''.join(self._chars), self._record_start, self._record_end)
        self._reset()
        return result

    def feed(self, char, start, end):
        results = []
        if self._record_start is None:
            self._record_start = start

        if self._pending_cr:
            self._pending_cr = False
            if char == '\n':
                self._append(char, end)
                result = self._finish()
                results.append(result)
                return results
            result = self._finish()
            results.append(result)
            self._record_start = start

        if self._escape_pending:
            self._escape_pending = False
            self._append(char, end)
            self._at_field_start = False
            return results

        if self._quote_pending:
            self._quote_pending = False
            if char == self.quotechar:
                self._append(char, end)
                return results
            self._in_quote = False
            self._at_field_start = False

        if self.escapechar is not None and char == self.escapechar:
            self._append(char, end)
            self._escape_pending = True
            return results

        if self._in_quote:
            self._append(char, end)
            if char == self.quotechar:
                if self.doublequote:
                    self._quote_pending = True
                else:
                    self._in_quote = False
                    self._at_field_start = False
            return results

        if self.quotechar is not None and char == self.quotechar and \
                self._at_field_start:
            self._append(char, end)
            self._in_quote = True
            return results

        if char == '\r':
            self._append(char, end)
            self._pending_cr = True
            return results

        if char == '\n':
            self._append(char, end)
            self._at_field_start = True
            result = self._finish()
            results.append(result)
            return results

        self._append(char, end)

        if char == self.delimiter:
            self._at_field_start = True
        elif not (self.skipinitialspace and self._at_field_start and
                  char == ' '):
            self._at_field_start = False
        return results

    def finish(self):
        results = []
        if self._pending_cr:
            self._pending_cr = False
            results.append(self._finish())
        elif self._chars:
            results.append(self._finish())
        return [result for result in results if result is not None]


class ChunkedUnicodeReader(object):
    """Read UTF encoded CSV from arbitrary binary chunks.

    ``chunks`` may be an iterable of bytes, ``(offset, bytes)`` pairs,
    or objects exposing ``offset``/``data``.  Without an explicit offset
    each chunk continues at the reader's current position.

    ``start`` is the absolute byte position of the first supplied byte.
    When a device reopens at a confirmed block position, pass the saved
    ``ResumeState`` and that same position.  Chunks may carry their own
    absolute offset, which is convenient when no seekable file exists.
    The reader skips records already covered by saved record boundaries.
    """

    def __init__(self, chunks=None, dialect=None, encoding='utf-8',
                 errors='strict', start=0, volume_id=None, resume=None,
                 byte_order=None, **kwds):
        if isinstance(chunks, str):
            raise TypeError('chunked reader expects binary chunks, not str')
        for alias in ('state', 'resume_state', 'checkpoint'):
            if alias in kwds and resume is None:
                resume = kwds.pop(alias)
            else:
                kwds.pop(alias, None)
        for alias in ('volume', 'serial', 'volume_number'):
            if alias in kwds and volume_id is None:
                volume_id = kwds.pop(alias)
            else:
                kwds.pop(alias, None)
        if 'endianness' in kwds and byte_order is None:
            byte_order = kwds.pop('endianness')
        else:
            kwds.pop('endianness', None)
        for alias in ('offset', 'position', 'byte_offset', 'from_offset'):
            if alias in kwds:
                if start == 0:
                    start = kwds.pop(alias)
                else:
                    kwds.pop(alias)
        kwds.pop('chunked', None)
        kwds.pop('chunks', None)

        format_params = ('delimiter', 'doublequote', 'escapechar',
                         'lineterminator', 'quotechar', 'quoting',
                         'skipinitialspace')
        if dialect is None and not any(
                name in kwds for name in format_params):
            dialect = csv.excel
        self._csv_probe = csv.reader([], dialect, **kwds)
        self.dialect = self._csv_probe.dialect
        del self._csv_probe

        if resume is not None:
            if volume_id is None:
                volume_id = resume.volume_id
            if byte_order is None:
                byte_order = resume.byte_order
            if encoding == 'utf-8' and resume.encoding:
                encoding = resume.encoding
            if errors == 'strict' and resume.errors:
                errors = resume.errors
        self.encoding = encoding
        self.errors = errors
        self.volume_id = volume_id
        self.start = int(start)
        self._next_offset = self.start
        self._history_start = self.start
        self._history = bytearray()
        self._scanner = _RecordScanner(self.dialect)
        self._decoder = None
        self._prologue = bytearray()
        self._prologue_start = None
        self._prologue_consumed = False
        self._pending_start = self.start
        self._stream_head = self.start == 0
        self._signature = None
        self._finished = False
        self._suspended = False
        self._suspend_reason = None
        self._receipts = []
        self._wanted_receipts = None
        self._receipt_cursor = 0
        self._record_index = 0
        self._line_num = 0
        self._committed_ranges = []
        self._expected_segments = []
        self._byte_order = byte_order
        self._discard_until = None
        self._seed_bytes = b''
        self._seed_start = None
        self._resume_active = resume is not None

        if resume is not None:
            self._committed_ranges = list(resume.ranges)
            self._expected_segments = list(resume.segments)
            if resume.fieldnames is not None:
                self.fieldnames = list(resume.fieldnames)
            for begin, finish in self._committed_ranges:
                if begin <= self.start < finish:
                    self._discard_until = finish
                    break
            pending = getattr(resume, 'pending_bytes', b'')
            pending_start = getattr(resume, 'pending_start', None)
            if pending and pending_start is not None and \
                    pending_start <= self.start <= resume.position:
                self._seed_bytes = pending
                self._seed_start = pending_start
                self._history_start = pending_start
                self._history = bytearray(pending)
                self._pending_start = pending_start
                self._next_offset = pending_start + len(pending)
                self._stream_head = False
        self._chunks = iter(chunks) if chunks is not None else None
        self._source_done = chunks is None

    # -- state -------------------------------------------------------------

    @property
    def position(self):
        return self._next_offset

    @property
    def committed(self):
        return tuple(self._committed_ranges)

    @property
    def receipts(self):
        return list(self._receipts)

    @property
    def records(self):
        return [receipt.row for receipt in self._receipts]

    @property
    def line_num(self):
        return self._line_num

    @property
    def suspended(self):
        return self._suspended

    @property
    def suspend_reason(self):
        return self._suspend_reason

    @property
    def signature_range(self):
        return self._signature

    @property
    def pending_bytes(self):
        if self._decoder is None:
            return bytes(self._prologue)
        pending = self._decoder.getstate()[0]
        return bytes(pending)

    header_receipt = None

    # -- feeding -----------------------------------------------------------

    def feed(self, chunk, offset=None):
        """Consume one chunk and return the receipts completed by it."""
        if self._finished:
            raise ChunkError('reader is already finished')
        if self._suspended:
            raise self._suspend_reason
        if offset is None:
            offset, data = _split_chunk(chunk)
        else:
            data = _as_bytes(chunk)
        if offset is None:
            offset = self._next_offset
        if not isinstance(offset, int) or isinstance(offset, bool):
            raise TypeError('chunk offset must be an integer')

        batch = ReceiptBatch()
        self._wanted_receipts = batch
        try:
            self._accept(offset, data)
        finally:
            self._wanted_receipts = None
        return batch

    push = feed
    write = feed
    read_chunk = feed
    add_chunk = feed
    feed_chunk = feed
    push_chunk = feed
    write_chunk = feed

    def _accept(self, offset, data):
        if not data:
            return
        resumed = getattr(self, '_resume_active', False)
        if not self._history and offset != self._next_offset and not resumed:
            self._rebase(offset)
        history_end = self._history_start + len(self._history)

        if offset < history_end:
            overlap_end = min(offset + len(data), history_end)
            old = bytes(self._history[offset - self._history_start:
                                      overlap_end - self._history_start])
            new = data[:overlap_end - offset]
            if old != new:
                self._suspend(offset, old, new)
            if offset + len(data) <= history_end:
                return
            data = data[history_end - offset:]
            offset = history_end

        if offset < self._next_offset:
            # All history bytes were decoded; this only guards against an
            # inconsistent history/position pair.
            cut = self._next_offset - offset
            data = data[cut:]
            offset = self._next_offset

        if offset > self._next_offset:
            raise ChunkError(
                'non-contiguous chunk: expected offset %d, got %d'
                % (self._next_offset, offset))

        self._verify_expected(offset, data)

        self._history.extend(data)
        end = offset + len(data)
        self._consume_bytes(offset, end, data)
        self._next_offset = end

    def _rebase(self, offset):
        """Adopt the first actual chunk offset as the stream baseline."""
        self._history_start = offset
        self._next_offset = offset
        self._pending_start = offset
        self._stream_head = offset == 0
        self._discard_until = None
        self._decoder = None
        self._prologue = bytearray()
        self._prologue_start = None
        self._prologue_consumed = False
        self._scanner = _RecordScanner(self.dialect)
        for begin, finish in self._committed_ranges:
            if begin <= offset < finish:
                self._discard_until = finish
                break

    def _suspend(self, offset, expected, actual):
        self._suspended = True
        self._suspend_reason = ResumeConflict(
            'volume %r confirmed bytes changed at offset %d'
            % (self.volume_id, offset),
            offset=offset, expected=expected, actual=actual,
            volume_id=self.volume_id)
        raise self._suspend_reason

    def _verify_expected(self, offset, data):
        if not self._expected_segments or not data:
            return
        end = offset + len(data)
        for segment in self._expected_segments:
            if isinstance(segment, dict):
                begin = segment.get('start', segment.get('offset'))
                finish = segment.get('end')
                raw = segment.get('raw', segment.get('bytes', b''))
            elif len(segment) >= 3:
                begin, finish, raw = segment[:3]
            else:
                continue
            raw = _as_bytes(raw) if isinstance(
                raw, (bytearray, memoryview)) else bytes(raw)
            if finish is None:
                finish = begin + len(raw)
            overlap_begin = max(offset, begin)
            overlap_end = min(end, finish)
            if overlap_begin >= overlap_end:
                continue
            old = raw[overlap_begin - begin:overlap_end - begin]
            new = data[overlap_begin - offset:overlap_end - offset]
            if old != new:
                self._suspend(overlap_begin, old, new)

    # -- decoding ----------------------------------------------------------

    def _consume_bytes(self, start, end, data):
        if self._discard_until is not None:
            if end <= self._discard_until:
                return
            if start < self._discard_until:
                cut = self._discard_until - start
                start += cut
                data = data[cut:]
            self._discard_until = None
            self._pending_start = start
        if not data:
            return

        if self._decoder is None:
            if self._prologue_start is None:
                self._prologue_start = start
            self._prologue.extend(data)
            if not self._decide_decoder(final=False, current_start=start):
                return
            prologue_start = self._pending_start
            self._append_seed()
            data = bytes(self._prologue)
            self._prologue = bytearray()
            self._prologue_start = None
            self._decode_bytes(data, final=False, data_start=prologue_start)
        else:
            self._decode_bytes(data, final=False, data_start=start)

    def _release_history(self, through):
        """Keep raw history only through ``through`` after a decode error."""
        cut = through - self._history_start
        if cut > 0:
            del self._history[cut:]

    def _append_seed(self):
        """Decode a saved partial code unit before the first new byte."""
        if not self._seed_bytes:
            return
        seed = self._seed_bytes
        seed_start = self._seed_start
        self._seed_bytes = b''
        self._pending_start = seed_start
        self._decode_bytes(seed, final=False, data_start=seed_start)

    def _decide_decoder(self, final, current_start):
        enc = _normalise_encoding(self.encoding)
        at_stream_head = self._stream_head and not self._prologue_consumed
        sig = enc.endswith('-sig')
        if sig:
            enc = enc[:-4]

        if sig and at_stream_head:
            if len(self._prologue) < 3 and not final:
                return False
            if bytes(self._prologue[:3]) == b'\xef\xbb\xbf':
                self._signature = (self._history_start,
                                   self._history_start + 3)
                del self._prologue[:3]
                self._pending_start = self._history_start + 3
            else:
                self._pending_start = self._history_start
            codec = enc
        elif enc in ('utf-16-be', 'utf-16be', 'utf16-be', 'utf16le',
                     'utf-16-le', 'utf16-le'):
            big_endian = enc.endswith('-be') or enc.endswith('be')
            codec = 'utf-16-be' if big_endian else 'utf-16-le'
            self._byte_order = 'big' if big_endian else 'little'
            if not at_stream_head:
                self._pending_start = current_start
            else:
                if len(self._prologue) < 2 and not final:
                    return False
                signature = bytes(self._prologue[:2])
                expected = b'\xfe\xff' if big_endian else b'\xff\xfe'
                if signature == expected:
                    self._signature = (self._history_start,
                                       self._history_start + 2)
                    del self._prologue[:2]
                    self._pending_start = self._history_start + 2
                else:
                    self._pending_start = self._history_start
        elif enc in ('utf-16', 'utf16'):
            if not at_stream_head:
                if not self._byte_order:
                    raise ChunkError('resuming UTF-16 requires byte_order')
                codec = ('utf-16-le' if self._byte_order == 'little'
                         else 'utf-16-be')
                self._pending_start = current_start
            else:
                if len(self._prologue) < 2 and not final:
                    return False
                signature = bytes(self._prologue[:2])
                if signature == b'\xfe\xff':
                    codec = 'utf-16-be'
                    self._byte_order = 'big'
                elif signature == b'\xff\xfe':
                    codec = 'utf-16-le'
                    self._byte_order = 'little'
                else:
                    raise UnicodeError(
                        'UTF-16 stream does not start with BOM')
                self._signature = (self._history_start,
                                   self._history_start + 2)
                del self._prologue[:2]
                self._pending_start = self._history_start + 2
        else:
            codec = enc
            self._pending_start = (self._history_start if at_stream_head
                                   else current_start)

        self._decoder = codecs.getincrementaldecoder(codec)(self.errors)
        self._prologue_consumed = True
        return True

    def _decode_bytes(self, data, final, data_start):
        decoder = self._decoder
        pending = self._pending_start
        position = data_start
        for byte in data:
            try:
                out = decoder.decode(bytes((byte,)), False)
            except UnicodeDecodeError as error:
                bad = bytes(decoder.getstate()[0]) + bytes((byte,))
                self._release_history(position)
                raise ChunkDecodeError(
                    error.encoding, bad, 0, len(bad), error.reason,
                    raw=bad, absolute=position) from error
            if out:
                for char in out:
                    self._character(char, pending, position + 1)
                pending = position + 1
            position += 1
        # If the chunk ended with an incomplete code unit, the next
        # character's span begins before the boundary; retain that start.
        if decoder.getstate()[0]:
            pending = position - len(decoder.getstate()[0])
        elif final:
            pending = position
        self._pending_start = pending

        if final:
            try:
                out = decoder.decode(b'', True)
            except UnicodeDecodeError as error:
                bad = bytes(decoder.getstate()[0])
                self._release_history(self._next_offset - len(bad))
                raise ChunkDecodeError(
                    error.encoding, bad, 0, len(bad), error.reason,
                    raw=bad, absolute=self._pending_start) from error
            if out:
                for char in out:
                    self._character(char, self._pending_start,
                                    self._pending_start)

    def _character(self, char, start, end):
        for text, record_start, record_end in self._scanner.feed(
                char, start, end):
            self._complete_record(text, record_start, record_end)

    def _complete_record(self, text, start, end):
        self._line_num += 1
        if any(begin <= start and end <= finish
               for begin, finish in self._committed_ranges):
            return
        if start < self._history_start:
            return
        raw = bytes(self._history[start - self._history_start:
                                  end - self._history_start])
        row = next(csv.reader([text], self.dialect))
        self._record_index += 1
        receipt = RecordReceipt(
            row, start, end, raw=raw, volume_id=self.volume_id,
            index=self._record_index, line_num=self._line_num)
        self._receipts.append(receipt)
        self._committed_ranges.append((start, end))
        if self._wanted_receipts is not None:
            self._wanted_receipts.append(receipt)

    @property
    def raw_bytes(self):
        """Every input byte accepted so far, in offset order."""
        return bytes(self._history)

    def raw_at(self, start, end=None):
        """Return original input bytes for a half-open range."""
        if end is None:
            end = start + 1
        return bytes(self._history[start - self._history_start:
                                  end - self._history_start])

    def next_record(self):
        """Return the next complete receipt, or ``None`` at end of input."""
        try:
            return next(self)
        except StopIteration:
            return None

    def read_records(self):
        """Iterate over complete receipts."""
        return iter(self)

    # -- completion --------------------------------------------------------

    def finish(self):
        """Finish the volume and return receipts completed by its tail."""
        if self._finished:
            return ReceiptBatch()
        if self._suspended:
            raise self._suspend_reason
        batch = ReceiptBatch()
        self._wanted_receipts = batch
        try:
            if self._decoder is None:
                current_start = (self._prologue_start
                                 if self._prologue_start is not None
                                 else self.start)
                if not self._decide_decoder(final=True,
                                            current_start=current_start):
                    self._decide_decoder(final=True,
                                         current_start=current_start)
                prologue_start = self._pending_start
                self._append_seed()
                data = bytes(self._prologue)
                self._prologue = bytearray()
                self._prologue_start = None
                if data:
                    self._decode_bytes(data, final=False,
                                       data_start=prologue_start)
            self._decode_bytes(b'', final=True,
                               data_start=self._next_offset)
            for text, start, end in self._scanner.finish():
                self._complete_record(text, start, end)
            self._finished = True
        finally:
            self._wanted_receipts = None
        return batch

    close = finish
    flush = finish
    read = finish

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            if self._receipt_cursor < len(self._receipts):
                receipt = self._receipts[self._receipt_cursor]
                self._receipt_cursor += 1
                return receipt
            if self._source_done:
                if not self._finished:
                    self.finish()
                    continue
                raise StopIteration
            try:
                chunk = next(self._chunks)
            except StopIteration:
                self._source_done = True
                continue
            if chunk is None:
                self._source_done = True
                continue
            self.feed(chunk)

    # -- resumption --------------------------------------------------------

    def state(self, include_raw=True):
        segments = list(self._expected_segments)
        if include_raw and self._history:
            segments.append((self._history_start,
                             self._history_start + len(self._history),
                             bytes(self._history)))
        pending = self.pending_bytes
        return ResumeState(
            volume_id=self.volume_id, position=self._next_offset,
            records=tuple(self._receipts), segments=tuple(segments),
            byte_order=self._byte_order, encoding=self.encoding,
            errors=self.errors,
            fieldnames=getattr(self, 'fieldnames', None),
            pending_bytes=pending,
            pending_start=self._pending_start if pending else None)

    resume_state = state
    checkpoint = state

    def resume(self):
        """Leave the suspended state after the caller resolves a conflict."""
        self._suspended = False
        self._suspend_reason = None

    @classmethod
    def from_state(cls, chunks, state, start=None, **kwds):
        if start is None:
            start = state.position
        kwds.setdefault('volume_id', state.volume_id)
        kwds.setdefault('encoding', state.encoding)
        kwds.setdefault('errors', state.errors)
        kwds.setdefault('byte_order', state.byte_order)
        return cls(chunks, start=start, resume=state, **kwds)

    @classmethod
    def from_chunks(cls, chunks, *args, **kwds):
        return cls(chunks, *args, **kwds)


class ChunkedDictReader(object):
    """Chunked counterpart of :class:`unicodecsv.DictReader`."""

    def __init__(self, chunks=None, fieldnames=None, restkey=None,
                 restval=None, dialect='excel', encoding='utf-8',
                 errors='strict', start=0, volume_id=None, resume=None,
                 byte_order=None, **kwds):
        if resume is not None and fieldnames is None:
            fieldnames = resume.fieldnames
        self.encoding = encoding
        self.errors = errors
        self.fieldnames = list(fieldnames) if fieldnames is not None else None
        self.restkey = restkey
        self.restval = restval
        self.reader = ChunkedUnicodeReader(
            None, dialect=dialect, encoding=encoding, errors=errors,
            start=start, volume_id=volume_id, resume=resume,
            byte_order=byte_order, **kwds)
        self._pending_header = self.fieldnames is None
        self._receipts = []
        self._receipt_cursor = 0
        self.header_receipt = None
        self._chunks = iter(chunks) if chunks is not None else None
        self._source_done = chunks is None

    @property
    def dialect(self):
        return self.reader.dialect

    @property
    def position(self):
        return self.reader.position

    @property
    def line_num(self):
        return self.reader.line_num

    @property
    def receipts(self):
        return list(self._receipts)

    @property
    def records(self):
        return [receipt.row for receipt in self._receipts]

    @property
    def suspended(self):
        return self.reader.suspended

    def state(self, include_raw=True):
        return self.reader.state(include_raw=include_raw)

    @property
    def committed(self):
        return self.reader.committed

    def _convert(self, raw_receipts):
        converted = ReceiptBatch()
        for receipt in raw_receipts:
            row = receipt.row
            if self._pending_header:
                self._pending_header = False
                self.fieldnames = list(row)
                self.reader.fieldnames = self.fieldnames
                self.header_receipt = receipt
                self.reader.header_receipt = receipt
                continue
            if self.fieldnames is None:
                self.fieldnames = []
            result = {}
            for index, name in enumerate(self.fieldnames):
                result[name] = row[index] if index < len(row) else self.restval
            if len(row) > len(self.fieldnames):
                result[self.restkey] = row[len(self.fieldnames):]
            item = RecordReceipt(
                result, receipt.start, receipt.end, raw=receipt.raw,
                volume_id=receipt.volume_id, index=receipt.index,
                line_num=receipt.line_num)
            self._receipts.append(item)
            converted.append(item)
        return converted

    def feed(self, chunk, offset=None):
        return self._convert(self.reader.feed(chunk, offset))

    push = feed
    write = feed
    read_chunk = feed
    add_chunk = feed
    feed_chunk = feed
    push_chunk = feed
    write_chunk = feed

    def finish(self):
        return self._convert(self.reader.finish())

    close = finish
    flush = finish
    read = finish

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            if self._receipt_cursor < len(self._receipts):
                item = self._receipts[self._receipt_cursor]
                self._receipt_cursor += 1
                return item
            if self._chunks is not None and not self._source_done:
                try:
                    chunk = next(self._chunks)
                except StopIteration:
                    self._source_done = True
                else:
                    if chunk is None:
                        self._source_done = True
                    else:
                        self.feed(chunk)
                    continue
            if not self.reader._finished:
                self.finish()
                continue
            raise StopIteration

    resume = property(lambda self: self.reader.resume)

    @classmethod
    def from_state(cls, chunks, state, start=None, **kwds):
        if start is None:
            start = state.position
        kwds.setdefault('encoding', state.encoding)
        kwds.setdefault('errors', state.errors)
        kwds.setdefault('volume_id', state.volume_id)
        kwds.setdefault('byte_order', state.byte_order)
        return cls(chunks, start=start, resume=state, **kwds)

    @classmethod
    def from_chunks(cls, chunks, *args, **kwds):
        return cls(chunks, *args, **kwds)


ChunkReader = ChunkedUnicodeReader
ChunkedReader = ChunkedUnicodeReader
UnicodeChunkReader = ChunkedUnicodeReader
UnicodeChunkedReader = ChunkedUnicodeReader
DictChunkReader = ChunkedDictReader
ByteChunkReader = ChunkedUnicodeReader
ByteChunkDictReader = ChunkedDictReader


def chunked_reader(chunks, *args, **kwds):
    return ChunkedUnicodeReader(chunks, *args, **kwds)


def chunked_dict_reader(chunks, *args, **kwds):
    return ChunkedDictReader(chunks, *args, **kwds)
