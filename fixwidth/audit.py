"""Offline reconciliation of fixed-width records in a raw byte window.

The line-oriented parsers in :mod:`fixwidth.fixwidth` assume that a physical
line is one record.  Old fixed-width volumes are not always that tidy: a
record may be followed by no line break at all, while a negative-width skip
field may legitimately contain LF or CRLF bytes inside a record.

:func:`audit_records` works on raw bytes instead.  It reads every record for
exactly the layout width, optionally consumes one LF or CRLF after it, and
allows whole approved byte ranges to be skipped.  All other bytes must belong
to records.  It then reports only records whose raw range and converted field
values are the same in every complete reading.
"""

from __future__ import annotations

import os
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from numbers import Integral

from .converters import CONVERTERS
from .fixwidth import FieldInfo, read_file_format

_ID_FIELD_NAMES = (
    'id', 'record_id', 'row_id', 'record_number', 'record_no', 'rid',
    'number', 'no', 'key', 'code', 'index',
)


@dataclass(frozen=True)
class RecordCandidate:
    """One way a ledger record can be read from the raw bytes."""

    start: int
    end: int
    record_id: object
    fields: OrderedDict

    @property
    def byte_range(self):
        """The candidate's half-open raw byte range."""

        return (self.start, self.end)

    @property
    def range(self):
        """Alias for :attr:`byte_range`."""

        return self.byte_range

    @property
    def values(self):
        """Alias for :attr:`fields`."""

        return self.fields

    def to_dict(self):
        """Return a plain dictionary representation."""

        return OrderedDict((
            ('start', self.start),
            ('end', self.end),
            ('range', self.byte_range),
            ('record_id', self.record_id),
            ('fields', OrderedDict(self.fields)),
        ))

    def __getitem__(self, key):
        if isinstance(key, str):
            aliases = {
                'id': 'record_id',
                'range': 'byte_range',
                'values': 'fields',
            }
            return getattr(self, aliases.get(key, key))
        return self.to_dict()[key]


@dataclass
class AuditedRecord:
    """A ledger entry together with every raw range that can explain it."""

    index: int
    expected: object
    candidates: tuple

    @property
    def accepted(self):
        """Whether every complete reading uses the same range and fields."""

        return len(self.candidates) == 1

    @property
    def posted(self):
        """Alias for :attr:`accepted`."""

        return self.accepted

    @property
    def suspicious(self):
        """Whether this record has more than one possible raw range."""

        return len(self.candidates) > 1

    @property
    def ambiguous(self):
        """Alias for :attr:`suspicious`."""

        return self.suspicious

    @property
    def unverified(self):
        """Alias for :attr:`suspicious`."""

        return self.suspicious

    @property
    def status(self):
        """``'accepted'`` or ``'suspicious'``."""

        return 'accepted' if self.accepted else 'suspicious'

    @property
    def possible_ranges(self):
        """Every real half-open raw byte range for this ledger entry."""

        return tuple(c.byte_range for c in self.candidates)

    @property
    def ranges(self):
        """Alias for :attr:`possible_ranges`."""

        return self.possible_ranges

    @property
    def candidate_ranges(self):
        """Alias for :attr:`possible_ranges`."""

        return self.possible_ranges

    @property
    def start(self):
        """Raw start byte when unambiguous, otherwise ``None``."""

        return self.candidates[0].start if self.accepted else None

    @property
    def end(self):
        """Raw end byte when unambiguous, otherwise ``None``."""

        return self.candidates[0].end if self.accepted else None

    @property
    def byte_range(self):
        """Raw range when unambiguous, otherwise ``None``."""

        return (self.start, self.end) if self.accepted else None

    @property
    def range(self):
        """Alias for :attr:`byte_range`."""

        return self.byte_range

    @property
    def fields(self):
        """Fields shared by all candidates, or ``None`` when they differ."""

        if not self.candidates:
            return None
        first = self.candidates[0].fields
        if all(c.fields == first for c in self.candidates):
            return first
        return None

    @property
    def values(self):
        """Alias for :attr:`fields`."""

        return self.fields

    @property
    def record_id(self):
        """Record number shared by all candidates, or ``None``."""

        if not self.candidates:
            return None
        first = self.candidates[0].record_id
        if all(c.record_id == first for c in self.candidates):
            return first
        return None

    @property
    def id(self):
        """Alias for :attr:`record_id`."""

        return self.record_id

    @property
    def expected_id(self):
        """The record number required by the ledger at this position."""

        return self.expected

    def to_dict(self):
        """Return a plain dictionary representation."""

        return OrderedDict((
            ('index', self.index),
            ('expected', self.expected),
            ('status', self.status),
            ('accepted', self.accepted),
            ('record_id', self.record_id),
            ('range', self.byte_range),
            ('possible_ranges', self.possible_ranges),
            ('fields', None if self.fields is None else OrderedDict(self.fields)),
            ('candidates', tuple(c.to_dict() for c in self.candidates)),
        ))

    def __getitem__(self, key):
        if isinstance(key, str):
            aliases = {
                'id': 'record_id',
                'range': 'byte_range',
                'ranges': 'possible_ranges',
                'ambiguous': 'suspicious',
                'values': 'fields',
            }
            return getattr(self, aliases.get(key, key))
        return self.candidates[key]


@dataclass(frozen=True)
class AuditFailure:
    """Why no reading explains the complete audited window."""

    reason: str
    message: str
    ledger_index: object = None
    expected: object = None
    position: object = None
    skip_segment: object = None

    @property
    def segment(self):
        """Alias for :attr:`skip_segment`."""

        return self.skip_segment

    @property
    def blocked_skip(self):
        """The approved skip segment that blocks reading, if any."""

        return self.skip_segment

    @property
    def blocking_skip(self):
        """Alias for :attr:`blocked_skip`."""

        return self.skip_segment

    @property
    def blocked_record(self):
        """The expected record number that cannot be matched, if any."""

        return self.expected if self.reason == 'expected_record' else None

    @property
    def blocking_record(self):
        """Alias for :attr:`blocked_record`."""

        return self.blocked_record

    @property
    def blocked_id(self):
        """Alias for :attr:`blocked_record`."""

        return self.blocked_record

    @property
    def error(self):
        """Alias for :attr:`message`."""

        return self.message

    def to_dict(self):
        """Return a plain dictionary representation."""

        return OrderedDict((
            ('reason', self.reason),
            ('message', self.message),
            ('ledger_index', self.ledger_index),
            ('expected', self.expected),
            ('position', self.position),
            ('skip_segment', self.skip_segment),
            ('blocked_record', self.blocked_record),
            ('blocked_skip', self.blocked_skip),
        ))

    def __str__(self):
        return self.message

    def __getitem__(self, key):
        return getattr(self, key)


class AuditResult:
    """Outcome of :func:`audit_records`.

    A truthy result means at least one reading explains the whole window.
    ``accepted`` contains records whose raw range and field values are exactly
    the same in every complete reading.  ``suspicious`` contains records with
    more than one real range; each exposes ``possible_ranges``.
    """

    def __init__(self, data, start, end, expected, records=(), failure=None,
                 reading_count=0):
        self.data = data
        self.start = start
        self.end = end
        self.expected = tuple(expected)
        self.records = tuple(records)
        self.failure = failure
        self.reading_count = reading_count

    @property
    def ok(self):
        """Whether at least one complete reading explains the window."""

        return self.failure is None

    @property
    def complete(self):
        """Alias for :attr:`ok`."""

        return self.ok

    @property
    def success(self):
        """Alias for :attr:`ok`."""

        return self.ok

    @property
    def accepted(self):
        """Records posted directly because every reading agrees."""

        return tuple(r for r in self.records if r.accepted)

    @property
    def posted(self):
        """Alias for :attr:`accepted`."""

        return self.accepted

    @property
    def suspicious(self):
        """Records whose real raw range is ambiguous."""

        return tuple(r for r in self.records if r.suspicious)

    @property
    def ambiguous(self):
        """Alias for :attr:`suspicious`."""

        return self.suspicious

    @property
    def unresolved(self):
        """Alias for :attr:`suspicious`."""

        return self.suspicious

    @property
    def accepted_ranges(self):
        """Map ledger positions to their single agreed raw range."""

        return OrderedDict(
            (r.index, r.byte_range) for r in self.accepted
        )

    @property
    def suspicious_ranges(self):
        """Map ledger positions to all real possible raw ranges."""

        return OrderedDict(
            (r.index, r.possible_ranges) for r in self.suspicious
        )

    @property
    def record_ranges(self):
        """Map every ledger position to its possible raw ranges."""

        return OrderedDict(
            (r.index, r.possible_ranges) for r in self.records
        )

    @property
    def error(self):
        """Alias for :attr:`failure`."""

        return self.failure

    @property
    def blocked_record(self):
        """The record number that blocks a complete reading, if any."""

        return None if self.failure is None else self.failure.blocked_record

    @property
    def blocking_record(self):
        """Alias for :attr:`blocked_record`."""

        return self.blocked_record

    @property
    def blocked_id(self):
        """Alias for :attr:`blocked_record`."""

        return self.blocked_record

    @property
    def blocked_skip(self):
        """The approved skip segment that blocks a reading, if any."""

        return None if self.failure is None else self.failure.blocked_skip

    @property
    def blocking_skip(self):
        """Alias for :attr:`blocked_skip`."""

        return self.blocked_skip

    @property
    def blocked_segment(self):
        """Alias for :attr:`blocked_skip`."""

        return self.blocked_skip

    @property
    def multiple_readings(self):
        """Whether more than one complete reading explains the window."""

        return self.reading_count > 1

    def to_dict(self):
        """Return a plain dictionary representation."""

        return OrderedDict((
            ('ok', self.ok),
            ('start', self.start),
            ('end', self.end),
            ('reading_count', self.reading_count),
            ('accepted', tuple(r.to_dict() for r in self.accepted)),
            ('suspicious', tuple(r.to_dict() for r in self.suspicious)),
            ('failure', None if self.failure is None else self.failure.to_dict()),
        ))

    def __bool__(self):
        return self.ok

    def __len__(self):
        return len(self.records)

    def __iter__(self):
        return iter(self.records)

    def __getitem__(self, key):
        if isinstance(key, str):
            aliases = {
                'posted': 'accepted',
                'ambiguous': 'suspicious',
                'error': 'failure',
                'complete': 'ok',
                'success': 'ok',
            }
            return getattr(self, aliases.get(key, key))
        return self.records[key]


def _coerce_bytes(data):
    """Turn bytes, a binary stream, or byte chunks into one byte string."""

    if isinstance(data, str):
        raise TypeError('data must be bytes, not str')
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, os.PathLike):
        with open(data, 'rb') as fh:
            return fh.read()
    if hasattr(data, 'read'):
        value = data.read()
        if isinstance(value, str):
            raise TypeError('data stream must be opened in binary mode')
        return bytes(value)

    chunks = []
    for chunk in data:
        if isinstance(chunk, str):
            raise TypeError('data chunks must be bytes, not str')
        chunks.append(bytes(chunk))
    return b''.join(chunks)


def _normalise_spec(spec):
    """Return a list of :class:`FieldInfo` from the supported inputs."""

    if isinstance(spec, (str, os.PathLike)):
        _, spec = read_file_format(spec)
    elif (isinstance(spec, tuple) and len(spec) == 2
          and isinstance(spec[0], str)
          and not isinstance(spec[1], str)):
        _, spec = spec
    elif isinstance(spec, Mapping) and 'fields' in spec:
        spec = spec['fields']

    fields = []
    for item in spec:
        if isinstance(item, FieldInfo):
            fields.append(item)
        elif isinstance(item, Mapping):
            fields.append(FieldInfo(
                int(item['width']), item['datatype'], item['name']
            ))
        else:
            width, datatype, name = item
            fields.append(FieldInfo(int(width), datatype, name))

    if not fields:
        raise ValueError('layout must contain at least one field')
    if sum(abs(f.width) for f in fields) <= 0:
        raise ValueError('layout record width must be greater than zero')
    return fields


def _normalise_skip_segments(skips):
    """Validate, de-duplicate, and sort approved whole-segment ranges."""

    if skips is None:
        return ()
    if isinstance(skips, Mapping) and (
            'start' in skips or 'offset' in skips):
        skips = [skips]
    elif (isinstance(skips, (tuple, list)) and len(skips) == 2
          and all(isinstance(x, Integral) and not isinstance(x, bool)
                  for x in skips)):
        skips = [tuple(skips)]

    result = []
    seen = set()
    for item in skips:
        if item is None:
            continue
        if isinstance(item, Mapping):
            start = item.get('start', item.get('offset'))
            end = item.get('end')
            if end is None and 'stop' in item:
                end = item['stop']
            if end is None and 'length' in item:
                end = start + item['length']
        elif isinstance(item, slice):
            start, end = item.start, item.stop
        elif isinstance(item, range):
            start, end = item.start, item.stop
        elif (hasattr(item, 'start') and hasattr(item, 'end')
              and hasattr(item, 'stop')):
            start, end = item.start, item.stop
        else:
            try:
                start, end = item
            except (TypeError, ValueError):
                raise ValueError(
                    'skip segments must be start/end pairs, not {!r}'.format(
                        item
                    )
                ) from None
        if start is None or end is None:
            raise ValueError('skip segments need both start and end')
        start, end = int(start), int(end)
        if start < 0 or end < 0:
            raise ValueError('skip segment offsets must be non-negative')
        if end < start:
            raise ValueError('skip segment end must not precede its start')
        if end == start:
            continue
        if (start, end) not in seen:
            seen.add((start, end))
            result.append((start, end))
    return tuple(sorted(result))


def _normalise_expected(expected):
    """Normalise the ordered ledger into a tuple."""

    if expected is None:
        return ()
    if isinstance(expected, Integral) and not isinstance(expected, bool):
        return (expected,)
    if isinstance(expected, os.PathLike):
        with open(expected, 'r') as fh:
            expected = fh.read()
    if isinstance(expected, bytes):
        expected = expected.decode('ascii')
    if isinstance(expected, str):
        if (('\n' not in expected and ',' not in expected)
                and os.path.isfile(expected)):
            with open(expected, 'r') as fh:
                expected = fh.read()
        if '\n' in expected or ',' in expected:
            return tuple(
                x for x in expected.replace(',', '\n').splitlines()
                if x.strip()
            )
        return (expected,)
    return tuple(expected)


def _select_id_field(fields, id_field):
    """Choose the layout field carrying the record number."""

    positives = [f for f in fields if f.width > 0]
    if not positives:
        raise ValueError('layout has no positive-width field for record numbers')

    if id_field is None:
        by_name = {f.name.lower(): f for f in positives}
        for preferred in _ID_FIELD_NAMES:
            if preferred in by_name:
                return by_name[preferred]
        if len(positives) == 1:
            return positives[0]
        for info in positives:
            if info.datatype == 'int':
                return info
        return positives[0]

    if isinstance(id_field, Integral) and not isinstance(id_field, bool):
        index = int(id_field)
        if index < 0:
            index += len(positives)
        if not 0 <= index < len(positives):
            raise ValueError('id_field index is out of range')
        return positives[index]

    matches = [f for f in positives if f.name == id_field]
    if not matches:
        matches = [
            f for f in positives if f.name.lower() == str(id_field).lower()
        ]
    if not matches:
        raise ValueError('id_field {!r} is not in the layout'.format(id_field))
    return matches[0]


def _is_int_like(value):
    """Return whether a value can be compared as a decimal integer."""

    if isinstance(value, bool):
        return False
    if isinstance(value, Integral):
        return True
    if isinstance(value, bytes):
        try:
            value = value.decode('ascii')
        except UnicodeDecodeError:
            return False
    if isinstance(value, str):
        value = value.strip()
        return (
            value.lstrip('+-').isdigit()
            and value not in ('', '+', '-')
        )
    return False


def _ids_equal(left, right):
    """Compare ledger IDs, allowing ``1`` and ``'01'`` to agree."""

    if left is None or right is None:
        return left is None and right is None
    if left == right:
        return True
    if _is_int_like(left) and _is_int_like(right):
        return int(left) == int(right)
    if isinstance(left, bytes):
        left = left.decode('ascii', 'replace')
    if isinstance(right, bytes):
        right = right.decode('ascii', 'replace')
    return str(left).strip() == str(right).strip()


def _decode_record(data, position, width, fields, id_name, encoding, strip,
                   type_errors):
    """Decode one record or return ``None`` when it is not a valid record."""

    if not isinstance(position, Integral):
        return None
    raw = data[position:position + width]
    if len(raw) != width:
        return None

    values = OrderedDict()
    offset = 0
    for info in fields:
        size = abs(info.width)
        chunk = raw[offset:offset + size]
        offset += size
        if info.width < 0:
            continue
        try:
            text = chunk.decode(encoding)
        except UnicodeDecodeError:
            return None
        value_text = text.strip() if strip else text
        if len(value_text.strip()) == 0:
            values[info.name] = None
            continue
        converter = CONVERTERS[info.datatype]
        try:
            values[info.name] = converter(value_text)
        except (ValueError, TypeError, OverflowError):
            if type_errors == 'raise':
                raise
            if type_errors == 'ignore':
                values[info.name] = None
            else:
                return None

    return values[id_name], values


def _explain_failure(data, start, end, expected, fields, width, id_name,
                     encoding, strip, type_errors, positions_by_i, skips):
    """Explain which ledger ID or approved skip blocks a complete reading."""

    blocking_index = None
    for index in range(len(expected) + 1):
        if not positions_by_i[index]:
            blocking_index = index - 1
            break

    if (blocking_index is not None and 0 <= blocking_index < len(expected)):
        positions = positions_by_i[blocking_index]
        position = min(positions) if positions else start
        message = (
            'no complete reading: expected record {!r} (ledger index {}) '
            'cannot be matched at or after byte {}'
        ).format(expected[blocking_index], blocking_index, position)

        readable = []
        for candidate_position in sorted(positions):
            decoded = _decode_record(
                data, candidate_position, width, fields, id_name, encoding,
                strip, type_errors
            )
            if decoded is not None and _ids_equal(
                    decoded[0], expected[blocking_index]):
                readable.append(candidate_position)
        if readable:
            message += (
                '; it is readable at {} but no complete reading starts there'
            ).format(tuple(readable))
        segment = None
        for seg_start, seg_end in skips:
            if seg_start <= position < seg_end:
                segment = (seg_start, seg_end)
                if position == seg_start:
                    message += (
                        '; approved skip segment [{}, {}) does not lead to a '
                        'complete reading from byte {}'
                    ).format(seg_start, seg_end, position)
                else:
                    message += (
                        '; approved skip segment [{}, {}) cannot be skipped '
                        'partially from byte {}'
                    ).format(seg_start, seg_end, position)
                break
        return AuditFailure(
            reason='expected_record',
            message=message,
            ledger_index=blocking_index,
            expected=expected[blocking_index],
            position=position,
            skip_segment=segment,
        )

    positions = positions_by_i[len(expected)]
    if positions:
        non_terminal = [p for p in positions if p != end]
        position = min(non_terminal) if non_terminal else min(positions)
    else:
        position = start

    for seg_start, seg_end in skips:
        if seg_start == position:
            return AuditFailure(
                reason='skip_segment',
                message=(
                    'no complete reading: approved skip segment [{}, {}) '
                    'leaves the reading at byte {}, not approved end offset {}'
                ).format(seg_start, seg_end, seg_end, end),
                ledger_index=len(expected),
                position=position,
                skip_segment=(seg_start, seg_end),
            )
        if seg_start <= position < seg_end:
            return AuditFailure(
                reason='skip_segment',
                message=(
                    'no complete reading: approved skip segment [{}, {}) '
                    'cannot be skipped partially from byte {}'
                ).format(seg_start, seg_end, position),
                ledger_index=len(expected),
                position=position,
                skip_segment=(seg_start, seg_end),
            )

    if position < end:
        message = (
            'no complete reading: bytes [{}, {}) are not explained by any '
            'record or approved skip segment'
        ).format(position, end)
    else:
        message = (
            'no complete reading: the ledger ends at byte {} before approved '
            'end offset {}'
        ).format(position, end)
    return AuditFailure(
        reason='unexplained_bytes',
        message=message,
        ledger_index=len(expected),
        position=position,
    )


def audit_records(data, spec, start=None, end=None, expected=None, skips=(),
                  *, start_offset=None, end_offset=None, head=None, tail=None,
                  expected_ids=None, records=None, skip_segments=None,
                  skip_ranges=None, approved_skips=None, skip=None, bounds=None,
                  id_field=None, key=None, encoding='utf-8', strip=True,
                  type_errors='reject'):
    """Audit a raw byte window against one layout and an ordered ledger.

    Args:
        data: Raw bytes, a binary file object, or an iterable of byte chunks.
            Chunks are joined before auditing, so a CRLF pair may be split
            across two chunks.
        spec: Layout as ``(width, datatype, name)`` tuples,
            :class:`~fixwidth.fixwidth.FieldInfo` objects, or a layout path.
        start: First approved byte offset of the audited window, inclusive.
        end: Last approved byte offset, exclusive.
        expected: Record numbers that must appear in order.
        skips: Approved half-open byte ranges that may be skipped only as
            whole segments.
        id_field: Field name or index (among positive-width fields) carrying
            the record number.  Defaults to a conventional name such as
            ``id``/``row_id`` or, failing that, the first positive field.
        encoding: Character encoding used to decode fields.
        strip: Strip decoded field text before conversion.
        type_errors: ``'reject'`` (default) treats a converter failure as a
            non-match, ``'ignore'`` replaces it with ``None``, and ``'raise'``
            propagates the converter error.

    Returns:
        AuditResult: Unambiguous records are in ``accepted``.  Records whose
        raw range differs between complete readings are in ``suspicious`` and
        expose every real range in ``possible_ranges``.  If no reading explains
        the window, ``failure`` identifies the blocking ledger number or skip
        segment.

    Notes:
        Each record consumes exactly the layout width.  It may then be
        followed by nothing, one LF, or one CRLF.  Newlines inside a record,
        including inside a negative-width skip field, are ordinary record
        bytes.  Other bytes must be explained by records or whole approved
        skip segments.  The existing line-oriented parsers are unchanged.
    """

    if start is None:
        start = start_offset if start_offset is not None else head
    if end is None:
        end = end_offset if end_offset is not None else tail
    if bounds is not None:
        if start is None:
            start = bounds[0]
        if end is None:
            end = bounds[1]

    expected_value = expected
    if expected_value is None:
        expected_value = expected_ids
    if expected_value is None:
        expected_value = records

    # Also accept the (data, spec, expected, start, end) argument order.
    if (start is not None and end is not None and expected is not None
            and not isinstance(start, Integral) and isinstance(end, Integral)
            and isinstance(expected, Integral)):
        expected_value, start, end = start, end, expected

    raw = _coerce_bytes(data)
    if start is None:
        start = 0
    if end is None:
        end = len(raw)
    start, end = int(start), int(end)

    skip_values = []
    for candidate in (skips, skip, skip_segments, skip_ranges, approved_skips):
        if candidate is None:
            continue
        if isinstance(candidate, Mapping) and (
                'start' in candidate or 'offset' in candidate):
            skip_values.append(candidate)
        elif (isinstance(candidate, (tuple, list)) and len(candidate) == 2
              and all(isinstance(x, Integral) and not isinstance(x, bool)
                      for x in candidate)):
            skip_values.append(tuple(candidate))
        else:
            skip_values.extend(candidate)
    skip_values = _normalise_skip_segments(skip_values)

    if start < 0 or end < 0:
        raise ValueError('offsets must be non-negative')
    if start > end:
        raise ValueError('start offset must not exceed end offset')
    if end > len(raw):
        raise ValueError(
            'end offset {} exceeds data length {}'.format(end, len(raw))
        )

    fields = _normalise_spec(spec)
    if key is not None and id_field is None:
        id_field = key
    id_info = _select_id_field(fields, id_field)
    id_name = id_info.name
    width = sum(abs(f.width) for f in fields)

    for info in fields:
        if info.width > 0 and info.datatype not in CONVERTERS:
            raise ValueError(
                'unknown datatype {!r} in layout'.format(info.datatype)
            )

    ledger = _normalise_expected(expected_value)

    skip_starts = {}
    for seg_start, seg_end in skip_values:
        if seg_start < start or seg_end > end:
            continue
        skip_starts.setdefault(seg_start, []).append(seg_end)

    decode_cache = {}

    def decode_at(index, position):
        cache_key = (index, position)
        if cache_key in decode_cache:
            return decode_cache[cache_key]
        if position + width > end:
            decoded = None
        else:
            decoded = _decode_record(
                raw, position, width, fields, id_name, encoding, strip,
                type_errors
            )
            if decoded is not None and not _ids_equal(
                    decoded[0], ledger[index]):
                decoded = None
        decode_cache[cache_key] = decoded
        return decoded

    positions_by_i = [set() for _ in range(len(ledger) + 1)]
    positions_by_i[0].add(start)
    edges = []
    record_edges = []
    out_targets = {}

    for index in range(len(ledger) + 1):
        queue = list(positions_by_i[index])
        while queue:
            position = queue.pop()
            state = (index, position)

            for seg_end in skip_starts.get(position, ()):
                target = (index, seg_end)
                edges.append((state, target, 'skip', None))
                out_targets.setdefault(state, set()).add(target)
                if seg_end not in positions_by_i[index]:
                    positions_by_i[index].add(seg_end)
                    queue.append(seg_end)

            if index >= len(ledger):
                continue

            decoded = decode_at(index, position)
            if decoded is None:
                continue

            record_end = position + width
            candidate = RecordCandidate(
                position, record_end, decoded[0], decoded[1]
            )
            next_positions = [record_end]
            if record_end < end and raw[record_end:record_end + 1] == b'\n':
                next_positions.append(record_end + 1)
            if (record_end + 1 < end
                    and raw[record_end:record_end + 2] == b'\r\n'):
                next_positions.append(record_end + 2)

            for next_position in next_positions:
                target = (index + 1, next_position)
                edges.append((state, target, 'record', candidate))
                record_edges.append((state, target, candidate))
                out_targets.setdefault(state, set()).add(target)
                if next_position not in positions_by_i[index + 1]:
                    positions_by_i[index + 1].add(next_position)
                    queue.append(next_position)

    reverse = {}
    for source, target, kind, candidate in edges:
        reverse.setdefault(target, []).append(source)

    terminal = (len(ledger), end)
    forward = set()
    queue = [(0, start)]
    forward.add((0, start))
    while queue:
        state = queue.pop()
        for target in out_targets.get(state, ()):
            if target not in forward:
                forward.add(target)
                queue.append(target)

    backward = set()
    if end in positions_by_i[len(ledger)]:
        backward.add(terminal)
        queue = [terminal]
        while queue:
            state = queue.pop()
            for source in reverse.get(state, ()):
                if source not in backward:
                    backward.add(source)
                    queue.append(source)

    complete = (0, start) in backward and (0, start) in forward

    if not complete:
        failure = _explain_failure(
            raw, start, end, ledger, fields, width, id_name, encoding, strip,
            type_errors, positions_by_i, skip_values
        )
        return AuditResult(
            raw, start, end, ledger, records=(), failure=failure,
            reading_count=0
        )

    candidates_by_index = [OrderedDict() for _ in ledger]
    for source, target, candidate in record_edges:
        if source not in forward or target not in backward:
            continue
        index = source[0]
        key_span = (candidate.start, candidate.end)
        candidates_by_index[index].setdefault(key_span, candidate)

    audited = []
    for index, expected_id in enumerate(ledger):
        candidates = tuple(
            candidates_by_index[index][key_span]
            for key_span in sorted(candidates_by_index[index])
        )
        audited.append(AuditedRecord(index, expected_id, candidates))

    # States form a DAG: records advance the ledger index and skips advance
    # the byte position.  Counting paths therefore takes polynomial time and
    # does not enumerate every combination of local ambiguities.
    ways = {terminal: 1}
    for index in range(len(ledger), -1, -1):
        for position in sorted(positions_by_i[index], reverse=True):
            state = (index, position)
            if state == terminal:
                continue
            total = 0
            for target in out_targets.get(state, ()):
                total += ways.get(target, 0)
            ways[state] = total

    reading_count = ways.get((0, start), 0)

    return AuditResult(
        raw, start, end, ledger, records=audited, reading_count=reading_count
    )


def audit(data, spec, start=None, end=None, expected=None, skips=(), **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)


def audit_window(data, spec, start=None, end=None, expected=None, skips=(),
                 **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)


def audit_bytes(data, spec, start=None, end=None, expected=None, skips=(),
                **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)


def audit_file(path, spec, start=None, end=None, expected=None, skips=(),
               **kwargs):
    """Audit raw bytes read from ``path``."""

    with open(path, 'rb') as fh:
        return audit_records(
            fh.read(), spec, start, end, expected, skips, **kwargs
        )


def reconcile(data, spec, start=None, end=None, expected=None, skips=(),
              **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)


def reconcile_records(data, spec, start=None, end=None, expected=None,
                      skips=(), **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)


def reconcile_bytes(data, spec, start=None, end=None, expected=None, skips=(),
                    **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)


def verify_records(data, spec, start=None, end=None, expected=None, skips=(),
                   **kwargs):
    """Alias for :func:`audit_records`."""

    return audit_records(data, spec, start, end, expected, skips, **kwargs)
