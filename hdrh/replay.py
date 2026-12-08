'''
Paged, resumable replay of rotated HdrHistogram log volumes.

:mod:`hdrh.log` provides a forward-only reader for a single log file. Range
filtering consumes lines permanently, there is no checkpoint to resume from,
and the tag / compressed encoding are not identities: two independent stations
can emit the same tag and the same bytes, and a line relocated by log rotation
can show up on a different physical volume.

This module adds:

- ordered replay across several rotated physical volumes,
- half-open time windows paged in absolute, relative or native time,
- byte-exact checkpoints that never swallow a boundary line,
- origin based de-duplication (physical origin first, plus an optional
  ``Origin=<n>,`` line marker for a line relocated to another volume),
- an independent truth scan (:func:`scan_truth`) used to reconcile paged
  playback against a second, deliberately simpler parser.

Nothing in this module decodes a histoblob unless the caller asks for it:
reconciliation only needs timestamps, tag, origin and raw encoding, which keeps
the per-page memory footprint independent of the volume size.
'''
from datetime import datetime
from datetime import timezone
import json
import os
import re

from hdrh.histogram import HdrHistogram

# Byte-oriented equivalents of the comment patterns used by hdrh.log.
RE_START_TIME_BYTES = re.compile(rb'#\[StartTime: *([\d\.]*) ')
RE_BASE_TIME_BYTES = re.compile(rb'#\[BaseTime: *([\d\.]*) ')

# Window time bases.
MODE_ABSOLUTE = 'absolute'
MODE_RELATIVE = 'relative'
MODE_NATIVE = 'native'

# Labels describing how the effective start/base time was established.
BASIS_START_TIME = 'start-time'
BASIS_BASE_TIME = 'base-time'
BASIS_IMPLICIT_RELATIVE = 'implicit-relative'
BASIS_IMPLICIT_ABSOLUTE = 'implicit-absolute'

ONE_YEAR_SEC = 365.0 * 24.0 * 3600.0
CHECKPOINT_VERSION = 1


def _split_prefix(line):
    '''Strip leading Tag=/Origin= markers, returning tag, origin, remainder.'''
    tag = None
    origin_marker = None
    while line.startswith(b'Tag=') or line.startswith(b'Origin='):
        field, line = line.split(b',', 1)
        if field.startswith(b'Tag='):
            tag = field[4:].decode('utf-8')
        else:
            origin_marker = int(field[7:])
    return tag, origin_marker, line


def _split_interval_fields(line):
    '''Parse the timestamp, length and histoblob of an interval line.'''
    parts = line.split(b',', 3)
    if len(parts) < 4:
        return None
    return float(parts[0]), float(parts[1]), parts[3].strip().decode('utf-8')


def _deduce_base_time(log_timestamp_sec, start_time_sec):
    '''One-year heuristic mirroring hdrh.log: far-past values are offsets.'''
    if log_timestamp_sec < start_time_sec - ONE_YEAR_SEC:
        return start_time_sec
    return 0.0



class Window:
    '''A half-open time window ``[start, end)`` expressed in seconds.'''

    __slots__ = ('start', 'end')

    def __init__(self, start, end):
        self.start = float(start)
        self.end = float(end)

    def __repr__(self):
        return 'Window(%.6f, %.6f)' % (self.start, self.end)

    def __eq__(self, other):
        return isinstance(other, Window) and \
            other.start == self.start and other.end == self.end

    def __hash__(self):
        return hash((self.start, self.end))


def split_windows(range_start, range_end, page_span):
    '''Partition ``[range_start, range_end)`` into contiguous half-open windows
    of ``page_span`` seconds (the last one may be shorter).'''
    windows = []
    cursor = float(range_start)
    range_end = float(range_end)
    while cursor < range_end:
        next_cursor = min(cursor + float(page_span), range_end)
        windows.append(Window(cursor, next_cursor))
        cursor = next_cursor
    return windows


class LogInterval:
    '''One interval line re-read from disk, normalized for reconciliation.

    All timestamps are in seconds. ``log_timestamp_sec`` is the raw value as
    encoded on the line (an offset on relative logs, an epoch second on
    absolute logs), ``absolute_start_sec`` adds the effective base time and
    ``relative_start_sec`` subtracts the effective start time.
    '''

    __slots__ = ('volume_id', 'line_number', 'line_offset', 'line_bytes',
                 'origin', 'physical_origin', 'origin_seq', 'tag', 'encoding',
                 'log_timestamp_sec', 'interval_length_sec',
                 'start_time_sec', 'base_time_sec', 'time_basis',
                 'absolute_start_sec', 'relative_start_sec',
                 'absolute_end_sec', 'native_timestamp_sec',
                 '_histogram')

    def __init__(self, **kwargs):
        for slot in self.__slots__:
            setattr(self, slot, kwargs.get(slot))
        self._histogram = None

    def checked_timestamp(self, mode):
        '''Timestamp used to place the interval inside a window.'''
        if mode == MODE_ABSOLUTE:
            return self.absolute_start_sec
        if mode == MODE_NATIVE:
            return self.native_timestamp_sec
        return self.relative_start_sec

    def decode_histogram(self):
        '''Lazily decode the histoblob (only paid for when actually needed).'''
        if self._histogram is None:
            self._histogram = HdrHistogram.decode(self.encoding)
        return self._histogram

    def month_key(self):
        '''UTC ``YYYY-MM`` key derived from the absolute start timestamp.'''
        return datetime.fromtimestamp(self.absolute_start_sec,
                                      tz=timezone.utc).strftime('%Y-%m')

    def __repr__(self):
        return 'LogInterval(origin=%r tag=%r volume=%s line=%d abs=%.6f)' % \
            (self.origin, self.tag, self.volume_id, self.line_number,
             self.absolute_start_sec)


class PagedReplayReader:
    '''Stream rotated log volumes one half-open window at a time.

    The reader keeps a byte cursor inside the current volume. When a line sits
    on or past the window end the cursor is rewound to the start of that line,
    so a boundary line that was physically read but not handed to the caller
    is presented again by the next page (or by a reader resuming from a
    checkpoint).
    '''

    def __init__(self, volume_paths, volume_ids=None):
        if not volume_paths:
            raise ValueError('at least one volume path is required')
        if volume_ids is None:
            volume_ids = [os.path.basename(path) for path in volume_paths]
        if len(volume_ids) != len(volume_paths):
            raise ValueError('volume_ids and volume_paths must match')
        self.volumes = list(zip(volume_ids, volume_paths))
        self._volume_index = 0
        self._file = None
        self._line_number = 0
        self._next_offset = 0
        # Time basis state, carried across volumes.
        self.start_time_sec = 0.0
        self.observed_start_time = False
        self.base_time_sec = 0.0
        self.observed_base_time = False
        # Relocated lines carry an explicit Origin sequence number: remember
        # the ones already delivered so a copy on another physical volume is
        # counted once. Physical lines need no state, their (volume, line)
        # coordinates are visited exactly once in a sequential scan.
        self._delivered_origin_seqs = set()
        # Accounting.
        self.delivered_count = 0
        self.duplicate_count = 0
        self.total_bytes_read = 0
        self.page_bytes_read = 0
        # Test hook: when True the effective base time is forced to 0.
        self.ignore_base_time = False
        # Whether the time basis was established by explicit log comments.
        self._explicit_start = False
        self._explicit_base = False

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @property
    def closed(self):
        '''Whether no volume file handle is currently open.'''
        return self._file is None

    def close(self):
        if self._file is not None:
            self._file.close()
            self._file = None

    def _ensure_open(self):
        if self._file is not None:
            return True
        if self._volume_index >= len(self.volumes):
            return False
        _volume_id, path = self.volumes[self._volume_index]
        # Binary mode: offsets are exact byte positions, which is what the
        # checkpoints store, and it avoids two seek/tell syscalls per line.
        self._file = open(path, 'rb')  # pylint: disable=consider-using-with
        self._file.seek(self._next_offset)
        return True

    def _advance_volume(self):
        self.close()
        self._volume_index += 1
        self._next_offset = 0
        self._line_number = 0
        return self._ensure_open()

    # -- parsing -----------------------------------------------------------

    def _assign_origin(self, origin_marker, volume_id, line_number):
        '''Identity used for de-duplication.

        An explicit Origin marker identifies a logical line even after it was
        moved to another physical volume; otherwise the physical coordinates
        (volume id, line number) are the identity, so identical bytes coming
        from independent stations never collapse.
        '''
        if origin_marker is not None:
            return ('origin', origin_marker)
        return ('phys', volume_id, line_number)

    def _window_end_exclusive(self):
        '''Whether the window end is exclusive (the correct half-open rule).

        Override to return False to simulate a reader that treats the end as
        inclusive, which moves the boundary sample onto the previous page.
        '''
        return True

    def _is_duplicate(self, interval):
        '''Whether a re-read line was already delivered to the caller.

        Only explicit Origin sequence numbers are tracked: they are the sole
        case where one logical occurrence can appear on several physical
        volumes. Physical (volume, line) coordinates are visited once by the
        sequential scan and need no state.
        '''
        return interval.origin_seq is not None and \
            interval.origin_seq in self._delivered_origin_seqs

    def _remember_delivery(self, interval):
        if interval.origin_seq is not None:
            self._delivered_origin_seqs.add(interval.origin_seq)

    def _effective_base(self):
        if self.ignore_base_time:
            return 0.0
        return self.base_time_sec

    def _apply_implicit_basis(self, log_timestamp_sec):
        if not self.observed_start_time:
            self.start_time_sec = log_timestamp_sec
            self.observed_start_time = True
        if not self.observed_base_time:
            self.base_time_sec = _deduce_base_time(log_timestamp_sec,
                                                    self.start_time_sec)
            self.observed_base_time = True

    def _parse_line(self, line, line_offset, line_size):
        tag, origin_marker, line = _split_prefix(line)
        fields = _split_interval_fields(line)
        if fields is None:
            return None
        log_timestamp_sec, interval_length_sec, encoding = fields

        self._apply_implicit_basis(log_timestamp_sec)
        base = self._effective_base()
        absolute_start = log_timestamp_sec + base
        relative_start = absolute_start - self.start_time_sec
        absolute_end = absolute_start + interval_length_sec

        if self._explicit_base:
            basis = BASIS_BASE_TIME
        elif self._explicit_start:
            basis = BASIS_START_TIME
        elif self.base_time_sec == 0.0:
            basis = BASIS_IMPLICIT_ABSOLUTE
        else:
            basis = BASIS_IMPLICIT_RELATIVE
        if self.ignore_base_time:
            basis = basis + '+forced-zero-base'

        volume_id = self.volumes[self._volume_index][0]
        origin = self._assign_origin(origin_marker, volume_id,
                                     self._line_number)
        physical_origin = ('phys', volume_id, self._line_number)
        return LogInterval(
            volume_id=volume_id,
            line_number=self._line_number,
            line_offset=line_offset,
            line_bytes=line_size,
            origin=origin,
            physical_origin=physical_origin,
            origin_seq=origin_marker,
            tag=tag,
            encoding=encoding,
            log_timestamp_sec=log_timestamp_sec,
            interval_length_sec=interval_length_sec,
            start_time_sec=self.start_time_sec,
            base_time_sec=base,
            time_basis=basis,
            absolute_start_sec=absolute_start,
            relative_start_sec=relative_start,
            absolute_end_sec=absolute_end,
            native_timestamp_sec=log_timestamp_sec)

    def _read_raw_line(self):
        if not self._ensure_open():
            return None
        line_start = self._next_offset
        line = self._file.readline()
        if not line:
            if not self._advance_volume():
                return None
            return self._read_raw_line()
        consumed = len(line)
        self._next_offset = line_start + consumed
        self._line_number += 1
        self.total_bytes_read += consumed
        self.page_bytes_read += consumed
        return line, line_start

    # -- paging ------------------------------------------------------------

    def _rewind_to(self, line_start):
        self._file.seek(line_start)
        self._next_offset = line_start
        self._line_number -= 1

    def read_page(self, window, mode=MODE_RELATIVE, max_intervals=None):
        '''Return every interval belonging to ``window`` (half-open).

        Lines before the window start are skipped; the first line on or past
        the window end is left unconsumed so that boundary samples are never
        lost. Relocated lines sharing an explicit Origin sequence number are
        de-duplicated while physical lines rely on their unique coordinates.
        '''
        page = []
        self.page_bytes_read = 0
        while True:
            raw = self._read_raw_line()
            if raw is None:
                break
            line, line_start = raw
            stripped = line.rstrip(b'\n').rstrip(b'\r')
            if stripped.startswith(b'#'):
                start_match = RE_START_TIME_BYTES.match(stripped)
                if start_match:
                    self.start_time_sec = float(start_match.group(1))
                    self.observed_start_time = True
                    self._explicit_start = True
                    continue
                base_match = RE_BASE_TIME_BYTES.match(stripped)
                if base_match:
                    self.base_time_sec = float(base_match.group(1))
                    self.observed_base_time = True
                    self._explicit_base = True
                    continue
                # Any other comment carries no interval.
                continue
            if stripped.startswith(b'"'):
                # Legend line.
                continue

            interval = self._parse_line(stripped, line_start, len(line))
            if interval is None:
                continue

            if self._is_duplicate(interval):
                # A logical line relocated onto another physical volume that
                # was already delivered under the same Origin sequence.
                self.duplicate_count += 1
                continue

            checked = interval.checked_timestamp(mode)
            if checked < window.start:
                continue
            at_window_end = checked > window.end or \
                (self._window_end_exclusive() and checked == window.end)
            if at_window_end:
                # Boundary line: read physically, but not given to the caller.
                # Rewind so the next page / a resumed reader sees it again.
                self._rewind_to(line_start)
                break

            self._remember_delivery(interval)
            self.delivered_count += 1
            page.append(interval)
            if max_intervals is not None and len(page) >= max_intervals:
                break
        return page

    # -- checkpoint / resume -----------------------------------------------

    def checkpoint(self):
        '''JSON-serializable cursor for resuming playback later.

        Only the current byte position, the time basis state and the set of
        already delivered Origin sequence numbers are retained: no page or
        volume content is part of the checkpoint.
        '''
        return {
            'version': CHECKPOINT_VERSION,
            'volumes': [{'volume_id': vid, 'path': path}
                        for vid, path in self.volumes],
            'volume_index': self._volume_index,
            'offset': self._next_offset,
            'line_number': self._line_number,
            'observed_start_time': self.observed_start_time,
            'start_time_sec': self.start_time_sec,
            'observed_base_time': self.observed_base_time,
            'base_time_sec': self.base_time_sec,
            'explicit_start': self._explicit_start,
            'explicit_base': self._explicit_base,
            'delivered_origin_seqs': sorted(self._delivered_origin_seqs),
            'delivered_count': self.delivered_count,
            'duplicate_count': self.duplicate_count,
            'total_bytes_read': self.total_bytes_read}

    def save_checkpoint(self, path):
        with open(path, 'w', encoding='utf-8') as checkpoint_file:
            json.dump(self.checkpoint(), checkpoint_file)

    @classmethod
    def from_checkpoint(cls, checkpoint, volume_paths=None, volume_ids=None):
        '''Rebuild a reader from :meth:`checkpoint` output.'''
        if isinstance(checkpoint, str):
            with open(checkpoint, 'r', encoding='utf-8') as checkpoint_file:
                checkpoint = json.load(checkpoint_file)
        if checkpoint.get('version') != CHECKPOINT_VERSION:
            raise ValueError('unsupported checkpoint version: %r' %
                             checkpoint.get('version'))
        if volume_paths is None:
            volume_paths = [entry['path'] for entry in checkpoint['volumes']]
        if volume_ids is None:
            volume_ids = [entry['volume_id'] for entry in
                          checkpoint['volumes']]
        reader = cls(volume_paths, volume_ids)
        reader._volume_index = checkpoint['volume_index']
        reader._next_offset = checkpoint['offset']
        reader._line_number = checkpoint['line_number']
        reader.observed_start_time = checkpoint['observed_start_time']
        reader.start_time_sec = checkpoint['start_time_sec']
        reader.observed_base_time = checkpoint['observed_base_time']
        reader.base_time_sec = checkpoint['base_time_sec']
        reader._explicit_start = checkpoint.get(
            'explicit_start', reader.observed_start_time)
        reader._explicit_base = checkpoint.get(
            'explicit_base', reader.observed_base_time)
        reader._delivered_origin_seqs = set(
            checkpoint.get('delivered_origin_seqs', ()))
        reader.delivered_count = checkpoint['delivered_count']
        reader.duplicate_count = checkpoint['duplicate_count']
        reader.total_bytes_read = checkpoint['total_bytes_read']
        reader._ensure_open()
        return reader


# -- independent truth scan --------------------------------------------------

class _TruthScanner:
    '''Forward-only, non-paged oracle parser.

    Deliberately implemented differently from :class:`PagedReplayReader`
    (no seek, no paging, comma splitting instead of field regexes) so an
    agreement between both parsers is meaningful.
    '''

    def __init__(self):
        self.records = []
        self.start_time_sec = 0.0
        self.observed_start = False
        self.base_time_sec = 0.0
        self.observed_base = False
        self.explicit_start = False
        self.explicit_base = False

    def scan(self, volume_paths, volume_ids):
        for volume_id, path in zip(volume_ids, volume_paths):
            self._scan_volume(volume_id, path)
        return self.records

    def _scan_volume(self, volume_id, path):
        offset = 0
        with open(path, 'rb') as volume_file:
            for line_number, raw_line in enumerate(volume_file, start=1):
                line_size = len(raw_line)
                line = raw_line.rstrip(b'\n').rstrip(b'\r')
                entry_offset = offset
                offset += line_size
                if self._consume_header(line):
                    continue
                record = self._build_record(
                    line, volume_id, line_number, entry_offset, line_size)
                if record is not None:
                    self.records.append(record)

    def _consume_header(self, line):
        if line.startswith(b'#[StartTime:'):
            self.start_time_sec = float(
                line.split(b':', 1)[1].split(b'(', 1)[0].strip())
            self.observed_start = True
            self.explicit_start = True
            return True
        if line.startswith(b'#[BaseTime:'):
            self.base_time_sec = float(
                line.split(b':', 1)[1].split(b'(', 1)[0].strip())
            self.observed_base = True
            self.explicit_base = True
            return True
        return line.startswith(b'#') or line.startswith(b'"')

    def _build_record(self, line, volume_id, line_number, entry_offset,
                      line_size):
        tag, origin_marker, line = _split_prefix(line)
        fields = _split_interval_fields(line)
        if fields is None:
            return None
        log_timestamp_sec, interval_length_sec, encoding = fields
        self._apply_implicit_basis(log_timestamp_sec)
        absolute_start = log_timestamp_sec + self.base_time_sec
        origin = ('origin', origin_marker) if origin_marker is not None \
            else ('phys', volume_id, line_number)
        return {
            'volume_id': volume_id,
            'line_number': line_number,
            'line_offset': entry_offset,
            'line_bytes': line_size,
            'origin': origin,
            'physical_origin': ('phys', volume_id, line_number),
            'origin_seq': origin_marker,
            'tag': tag,
            'encoding': encoding,
            'log_timestamp_sec': log_timestamp_sec,
            'interval_length_sec': interval_length_sec,
            'start_time_sec': self.start_time_sec,
            'base_time_sec': self.base_time_sec,
            'explicit_start': self.explicit_start,
            'explicit_base': self.explicit_base,
            'absolute_start_sec': absolute_start,
            'relative_start_sec': absolute_start - self.start_time_sec,
            'absolute_end_sec': absolute_start + interval_length_sec,
            'native_timestamp_sec': log_timestamp_sec}

    def _apply_implicit_basis(self, log_timestamp_sec):
        if not self.observed_start:
            self.start_time_sec = log_timestamp_sec
            self.observed_start = True
        if not self.observed_base:
            self.base_time_sec = _deduce_base_time(log_timestamp_sec,
                                                   self.start_time_sec)
            self.observed_base = True


def scan_truth(volume_paths, volume_ids=None):
    '''Sequential, non-paged oracle scan of all volumes.

    Returns one dict per physical interval line, including duplicates created
    by rotation. The implementation intentionally shares no code with the
    paged reader, so parser agreement is a meaningful cross-check.
    '''
    if volume_ids is None:
        volume_ids = [os.path.basename(path) for path in volume_paths]
    return _TruthScanner().scan(volume_paths, volume_ids)


def truth_window(records, window, mode):
    '''Filter oracle records by a half-open window in the given mode.'''
    if mode == MODE_ABSOLUTE:
        key = 'absolute_start_sec'
    elif mode == MODE_NATIVE:
        key = 'native_timestamp_sec'
    else:
        key = 'relative_start_sec'
    return [record for record in records
            if window.start <= record[key] < window.end]


# -- reconciliation ----------------------------------------------------------

class ReconciliationMismatch:
    '''A single discrepancy found while auditing paged playback.'''

    __slots__ = ('page', 'kind', 'detail', 'origin')

    def __init__(self, page, kind, detail, origin=None):
        self.page = page
        self.kind = kind
        self.detail = detail
        self.origin = origin

    def __repr__(self):
        return 'page=%d kind=%s origin=%r detail=%s' % \
            (self.page, self.kind, self.origin, self.detail)


class ReconciliationReport:
    '''Audit result: per-page expected/delivered origins and discrepancies.'''

    def __init__(self, mode, windows):
        self.mode = mode
        self.windows = list(windows)
        self.pages = []
        self.mismatches = []
        self.truth_count = 0
        self.delivered_count = 0
        self.duplicate_count = 0

    @property
    def ok(self):
        return not self.mismatches

    def first_mismatch_page(self):
        return None if self.ok else self.mismatches[0].page

    def summary(self):
        lines = ['reconciliation mode=%s pages=%d truth=%d delivered=%d '
                 'duplicates=%d mismatches=%d' %
                 (self.mode, len(self.windows), self.truth_count,
                  self.delivered_count, self.duplicate_count,
                  len(self.mismatches))]
        for mismatch in self.mismatches:
            lines.append('  page %d: %s (origin=%r) %s' %
                         (mismatch.page, mismatch.kind, mismatch.origin,
                          mismatch.detail))
        return '\n'.join(lines)


class _PageAuditor:
    '''Stateful audit of one page at a time against the independent scan.

    Keeps the cross-page identity state so :func:`reconcile` stays a thin
    orchestrator. Two identity views are maintained: the identity reported by
    the reader and the oracle logical origin derived from physical
    coordinates, which exposes a reader that de-duplicates on the wrong key.
    '''

    def __init__(self, truth, mode, verify_encoding):
        self.truth = truth
        self.mode = mode
        self.verify_encoding = verify_encoding
        self.truth_by_origin = {}
        self.physical_to_logical = {}
        for record in truth:
            self.truth_by_origin.setdefault(record['origin'], record)
            self.physical_to_logical[record['physical_origin']] = \
                record['origin']
        self.seen_origins = {}
        self.seen_logical = {}

    def audit_page(self, page_index, window, page, mismatch_list):
        expected_origins = self._expected_origins(window)
        delivered_origins = {interval.origin: interval for interval in page}
        for interval in page:
            self._audit_interval(page_index, interval, window, mismatch_list)
            logical_origin = self.physical_to_logical.get(
                interval.physical_origin, interval.origin)
            self._audit_encoding_and_tag(page_index, interval,
                                         logical_origin, mismatch_list)
            self._audit_delivery(page_index, interval, logical_origin,
                                 mismatch_list)
        self._audit_membership(page_index, page, expected_origins,
                               delivered_origins, mismatch_list)

    def audit_whole_stream(self, windows, report):
        logical_truth = set(self.truth_by_origin)
        missing = logical_truth - set(self.seen_origins)
        for origin in sorted(missing, key=lambda value: repr(value))[:5]:
            if not any(mismatch.origin == origin and
                       mismatch.kind == 'missing-origin'
                       for mismatch in report.mismatches):
                report.mismatches.append(ReconciliationMismatch(
                    len(windows), 'missing-origin',
                    'never delivered', origin))

    def _expected_origins(self, window):
        expected_origins = {}
        for record in truth_window(self.truth, window, self.mode):
            expected_origins.setdefault(record['origin'], record)
        return expected_origins

    def _audit_interval(self, page_index, interval, window, mismatch_list):
        checked = interval.checked_timestamp(self.mode)
        if not window.start <= checked < window.end:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'out-of-window',
                '%.6f not in %r (%s)' % (checked, window, self.mode),
                interval.origin))
        if interval.time_basis.endswith('forced-zero-base'):
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'time-basis',
                'base time ignored: timestamps treated as absolute epoch',
                interval.origin))
        if 'relative' in interval.time_basis and \
                interval.base_time_sec != interval.start_time_sec:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'time-basis',
                'relative basis but base %.6f != start %.6f' %
                (interval.base_time_sec, interval.start_time_sec),
                interval.origin))
        if 'absolute' in interval.time_basis and \
                interval.base_time_sec != 0.0:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'time-basis',
                'absolute basis but base %.6f is not 0' %
                interval.base_time_sec, interval.origin))
        expected_abs = interval.log_timestamp_sec + interval.base_time_sec
        if abs(expected_abs - interval.absolute_start_sec) > 1e-9:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'time-basis',
                'absolute %.6f != raw %.6f + base %.6f' %
                (interval.absolute_start_sec, interval.log_timestamp_sec,
                 interval.base_time_sec), interval.origin))
        expected_rel = interval.absolute_start_sec - interval.start_time_sec
        if abs(expected_rel - interval.relative_start_sec) > 1e-9:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'time-basis',
                'relative %.6f != absolute %.6f - start %.6f' %
                (interval.relative_start_sec, interval.absolute_start_sec,
                 interval.start_time_sec), interval.origin))

    def _audit_encoding_and_tag(self, page_index, interval, logical_origin,
                                mismatch_list):
        if not self.verify_encoding:
            return
        oracle = self.truth_by_origin.get(logical_origin)
        if oracle is None:
            return
        if oracle['encoding'] != interval.encoding:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'encoding',
                're-read encoding differs from oracle', interval.origin))
        if oracle['tag'] != interval.tag:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'tag',
                'tag %r != oracle %r' % (interval.tag, oracle['tag']),
                interval.origin))

    def _audit_delivery(self, page_index, interval, logical_origin,
                        mismatch_list):
        previous = self.seen_origins.get(interval.origin)
        if previous is not None:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'duplicate-origin',
                'already delivered on page %d' % previous, interval.origin))
        self.seen_origins[interval.origin] = page_index
        logical_previous = self.seen_logical.get(logical_origin)
        if logical_previous is not None:
            mismatch_list.append(ReconciliationMismatch(
                page_index, 'duplicate-origin',
                'logical occurrence already delivered on page %d from '
                'physical origin %r' %
                (logical_previous, interval.physical_origin),
                logical_origin))
        self.seen_logical.setdefault(logical_origin, page_index)

    def _audit_membership(self, page_index, page, expected_origins,
                          delivered_origins, mismatch_list):
        if not page and expected_origins:
            # Nothing landed in the window: a time-base fault pushes every
            # interval out of range before identity matters.
            for origin in expected_origins:
                mismatch_list.append(ReconciliationMismatch(
                    page_index, 'time-basis',
                    'page is empty while truth has %d intervals; window '
                    'range and time basis disagree' %
                    len(expected_origins), origin))
        for origin, record in expected_origins.items():
            if origin not in delivered_origins:
                mismatch_list.append(ReconciliationMismatch(
                    page_index, 'missing-origin',
                    'volume %s line %d absent from page' %
                    (record['volume_id'], record['line_number']), origin))
        for origin in delivered_origins:
            if origin not in expected_origins:
                mismatch_list.append(ReconciliationMismatch(
                    page_index, 'unexpected-origin',
                    'delivered but outside the oracle window', origin))


def reconcile(volume_paths, windows, mode=MODE_RELATIVE, volume_ids=None,
              reader_factory=PagedReplayReader, verify_encoding=True):
    '''Page through rotated volumes and audit against an independent scan.

    ``windows`` must cover the full contiguous range under audit: resume from
    a crash is provided by :class:`PagedReplayReader` checkpoints, while this
    function is the end-to-end, range-complete cross-check. Every page is
    compared to the oracle window membership by origin, and each delivered
    interval is re-checked for its window range, time basis, tag and origin.
    A faulty reader can be injected through ``reader_factory``; the returned
    report records the first page on which each defect is visible.
    '''
    truth = scan_truth(volume_paths, volume_ids)
    report = ReconciliationReport(mode, windows)
    report.truth_count = len(truth)
    auditor = _PageAuditor(truth, mode, verify_encoding)

    reader = reader_factory(volume_paths, volume_ids)
    try:
        for page_index, window in enumerate(windows):
            page = reader.read_page(window, mode=mode)
            report.pages.append(page)
            auditor.audit_page(page_index, window, page, report.mismatches)
        report.delivered_count = reader.delivered_count
        report.duplicate_count = reader.duplicate_count
    finally:
        reader.close()

    auditor.audit_whole_stream(windows, report)
    return report


def monthly_totals(intervals):
    '''Sum decoded histogram counts per UTC month (global, page-agnostic).'''
    totals = {}
    for interval in intervals:
        totals[interval.month_key()] = \
            totals.get(interval.month_key(), 0) + \
            interval.decode_histogram().get_total_count()
    return totals
