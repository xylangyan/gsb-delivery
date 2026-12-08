'''
Regression and reproducible reconciliation tests for paged, resumable replay
of rotated HdrHistogram log volumes.

The fixtures below deliberately encode every hazard called out in the bug
report:

- a boundary sample lands exactly on a page end,
- the same tag and the same histoblob bytes are emitted by two independent
  stations (they must not collapse into one occurrence),
- one logical line is relocated onto another physical volume during rotation
  and carries an explicit Origin sequence number,
- one volume is written with relative offsets (StartTime header) and another
  one with native absolute epoch timestamps.

Three faulty readers are injected to prove the reconciliation surfaces each
defect on the exact page where it happens: a wrong page position (inclusive
window end), a wrong time basis (base time ignored) and a wrong de-duplication
identity (physical coordinates used for a relocated line).
'''
# Fixture names are injected by pytest and intentionally shadow module names.
# pylint: disable=redefined-outer-name
import json
import os
import tracemalloc

import pytest

from hdrh.histogram import HdrHistogram
from hdrh.replay import LogInterval
from hdrh.replay import MODE_ABSOLUTE
from hdrh.replay import MODE_NATIVE
from hdrh.replay import MODE_RELATIVE
from hdrh.replay import PagedReplayReader
from hdrh.replay import Window
from hdrh.replay import monthly_totals
from hdrh.replay import reconcile
from hdrh.replay import scan_truth
from hdrh.replay import split_windows

START_EPOCH = 1700000000.0
PAGE_SPAN = 4.0
LAST_OFFSET = 23
EXTRA_STATION_OFFSET = 5
RELOCATED_SEQ = 12

# Faulty reader markers.


class InclusiveEndReader(PagedReplayReader):
    '''Page-position fault: the window end is treated as inclusive.

    The boundary line is consumed by the previous page and goes missing on the
    page it belongs to.
    '''

    def _window_end_exclusive(self):
        return False


class ZeroBaseReader(PagedReplayReader):
    '''Time-basis fault: relative offsets are read as absolute epoch seconds.'''

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ignore_base_time = True


class PhysicalIdentityReader(PagedReplayReader):
    '''De-duplication fault: Origin markers are ignored, every physical line is
    treated as its own identity, so a relocated line is delivered twice.'''

    def _assign_origin(self, origin_marker, volume_id, line_number):
        return ('phys', volume_id, line_number)

    def _is_duplicate(self, interval):
        return False

    def _remember_delivery(self, interval):
        return None


# -- fixture builders --------------------------------------------------------

def make_blob(seed):
    histogram = HdrHistogram(1, 100000, 2)
    for value in range(1, 20):
        histogram.record_value(seed * 100 + value)
    return histogram.encode().decode('utf-8')


def write_interval(handle, offset, blob, tag=None, origin_marker=None,
                   absolute=False):
    prefix = ''
    if origin_marker is not None:
        prefix = 'Origin=%d,' % origin_marker
    if tag is not None:
        prefix += 'Tag=%s,' % tag
    timestamp = START_EPOCH + offset if absolute else float(offset)
    handle.write('%s%f,1.000000,1.000000,%s\n' % (prefix, timestamp, blob))


@pytest.fixture(scope='module')
def blobs():
    return {seed: make_blob(seed) for seed in range(4)}


def build_rotated_scenario(tmp_path, blobs_map, absolute=False):
    '''Two physical volumes covering logical offsets 0..23 (one per second).

    Volume 0 holds offsets 0..11 plus a relocated copy of offset 12; volume 1
    holds offsets 12..23 with the home line of offset 12 carrying the same
    Origin marker. Two independent stations share tag/bytes at offset 5.
    '''
    paths = [str(tmp_path / ('vol%d.hlog' % index)) for index in range(2)]
    ids = ['vol0', 'vol1']

    def tag_for(offset):
        return ['A', 'B', None][offset % 3]

    with open(paths[0], 'w', encoding='utf-8') as handle:
        if not absolute:
            handle.write('#[Histogram log format version 1.2]\n')
            handle.write('#[StartTime: %.3f (seconds since epoch), fixture]\n'
                         % START_EPOCH)
        handle.write('"StartTimestamp","Interval_Length",'
                     '"Interval_Max","Interval_Compressed_Histogram"\n')
        for offset in range(0, 12):
            write_interval(handle, offset, blobs_map[offset % 4],
                           tag=tag_for(offset), absolute=absolute)
            if offset == EXTRA_STATION_OFFSET:
                # Independent station: identical tag and identical bytes,
                # different physical line.
                write_interval(handle, offset, blobs_map[offset % 4],
                               tag=tag_for(offset), absolute=absolute)
        # Rotation relocates the offset-12 line onto the previous volume.
        write_interval(handle, RELOCATED_SEQ,
                       blobs_map[RELOCATED_SEQ % 4], tag='C',
                       origin_marker=RELOCATED_SEQ, absolute=absolute)

    with open(paths[1], 'w', encoding='utf-8') as handle:
        for offset in range(RELOCATED_SEQ, LAST_OFFSET + 1):
            marker = RELOCATED_SEQ if offset == RELOCATED_SEQ else None
            write_interval(handle, offset, blobs_map[offset % 4],
                           tag=('C' if offset == RELOCATED_SEQ
                                else tag_for(offset)),
                           origin_marker=marker, absolute=absolute)
    return paths, ids


@pytest.fixture
def relative_scenario(tmp_path, blobs):
    return build_rotated_scenario(tmp_path, blobs, absolute=False)


@pytest.fixture
def absolute_scenario(tmp_path, blobs):
    return build_rotated_scenario(tmp_path, blobs, absolute=True)


def offset_windows():
    return split_windows(0, LAST_OFFSET + 1, PAGE_SPAN)


def epoch_windows():
    return split_windows(START_EPOCH, START_EPOCH + LAST_OFFSET + 1,
                         PAGE_SPAN)


def all_origins(report):
    return {interval.origin for page in report.pages for interval in page}


def all_intervals(report):
    return [interval for page in report.pages for interval in page]


# -- windowing basics --------------------------------------------------------

def test_split_windows_are_contiguous_and_half_open():
    windows = split_windows(2.0, 11.0, 3.0)
    assert [window.start for window in windows] == [2.0, 5.0, 8.0]
    assert [window.end for window in windows] == [5.0, 8.0, 11.0]
    for previous, current in zip(windows, windows[1:]):
        assert previous.end == current.start
    assert windows[-1] == Window(8.0, 11.0)


# -- independent parser agreement across all time bases ---------------------

@pytest.mark.parametrize('mode,windows_builder', [
    (MODE_RELATIVE, offset_windows),
    (MODE_NATIVE, offset_windows),
])
def test_relative_log_reconciles_in_relative_and_native_modes(
        relative_scenario, mode, windows_builder):
    paths, ids = relative_scenario
    report = reconcile(paths, windows_builder(), mode=mode, volume_ids=ids)
    assert report.ok, report.summary()
    # 26 physical lines, one relocated duplicate, 25 logical occurrences.
    assert report.truth_count == 26
    assert report.delivered_count == 25
    assert report.duplicate_count == 1
    assert report.pages[0][0].time_basis == 'start-time'


def test_relative_log_reconciles_in_absolute_mode(relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, epoch_windows(), mode=MODE_ABSOLUTE,
                       volume_ids=ids)
    assert report.ok, report.summary()
    assert report.delivered_count == 25
    assert report.duplicate_count == 1


def test_absolute_native_log_reconciles_in_all_modes(absolute_scenario):
    paths, ids = absolute_scenario
    reports = {
        MODE_ABSOLUTE: reconcile(paths, epoch_windows(),
                                 mode=MODE_ABSOLUTE, volume_ids=ids),
        MODE_NATIVE: reconcile(paths, epoch_windows(),
                               mode=MODE_NATIVE, volume_ids=ids),
        MODE_RELATIVE: reconcile(paths, offset_windows(),
                                 mode=MODE_RELATIVE, volume_ids=ids),
    }
    for mode, report in reports.items():
        assert report.ok, '%s\n%s' % (mode, report.summary())
        assert report.delivered_count == 25
        assert report.duplicate_count == 1
    assert reports[MODE_ABSOLUTE].pages[0][0].time_basis == \
        'implicit-absolute'


def test_explicit_base_time_header_is_honored(tmp_path, blobs):
    path = str(tmp_path / 'based.hlog')
    base = 5000000.0
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('#[BaseTime: %.3f (seconds since epoch)]\n' % base)
        write_interval(handle, 7.0, blobs[0])
    truth = scan_truth([path], ['based'])[0]
    assert truth['base_time_sec'] == base
    assert truth['absolute_start_sec'] == base + 7.0
    report = reconcile([path], [Window(base + 7.0, base + 8.0)],
                       mode=MODE_ABSOLUTE, volume_ids=['based'])
    assert report.ok, report.summary()
    assert report.pages[0][0].time_basis == 'base-time'


# -- boundary, identity and tag audits ---------------------------------------

def test_boundary_samples_land_on_the_next_page_once(relative_scenario):
    paths, ids = relative_scenario
    windows = offset_windows()
    report = reconcile(paths, windows, mode=MODE_RELATIVE, volume_ids=ids)
    assert report.ok, report.summary()
    for page_index, page in enumerate(report.pages):
        for interval in page:
            assert windows[page_index].start <= \
                interval.relative_start_sec < windows[page_index].end
    # Every line stamped exactly on a page end is delivered on the next page.
    boundary_offsets = set(range(int(PAGE_SPAN),
                                 LAST_OFFSET + 1, int(PAGE_SPAN)))
    seen_offsets = []
    for page_index, page in enumerate(report.pages):
        for interval in page:
            if interval.relative_start_sec in boundary_offsets:
                expected_page = int(interval.relative_start_sec // PAGE_SPAN)
                assert page_index == expected_page
                seen_offsets.append(interval.relative_start_sec)
    assert sorted(seen_offsets) == sorted(boundary_offsets)


def test_each_interval_carries_real_readback_identity(relative_scenario):
    paths, ids = relative_scenario
    truth = scan_truth(paths, ids)
    truth_by_origin = {}
    for record in truth:
        truth_by_origin.setdefault(record['origin'], record)
    report = reconcile(paths, offset_windows(), mode=MODE_RELATIVE,
                       volume_ids=ids)
    assert report.ok, report.summary()
    for interval in all_intervals(report):
        oracle = truth_by_origin[interval.origin]
        assert interval.tag == oracle['tag']
        assert interval.encoding == oracle['encoding']
        assert interval.origin_seq == oracle['origin_seq']
        assert interval.physical_origin == oracle['physical_origin']
        assert abs(interval.absolute_start_sec -
                   oracle['absolute_start_sec']) < 1e-9
        # The raw encoding really decodes back to a histogram.
        decoded = interval.decode_histogram()
        assert decoded.get_total_count() == 19


def test_independent_stations_with_same_bytes_are_not_collapsed(
        relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, offset_windows(), mode=MODE_RELATIVE,
                       volume_ids=ids)
    assert report.ok, report.summary()
    station_lines = [
        interval for interval in all_intervals(report)
        if interval.relative_start_sec == EXTRA_STATION_OFFSET]
    assert len(station_lines) == 2
    identities = {interval.origin for interval in station_lines}
    encodings = {interval.encoding for interval in station_lines}
    assert len(identities) == 2
    assert len(encodings) == 1


def test_relocated_line_is_delivered_exactly_once(relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, offset_windows(), mode=MODE_RELATIVE,
                       volume_ids=ids)
    assert report.ok, report.summary()
    relocated = [interval for interval in all_intervals(report)
                 if interval.origin == ('origin', RELOCATED_SEQ)]
    assert len(relocated) == 1
    assert report.duplicate_count == 1
    origins = all_origins(report)
    assert len(origins) == report.delivered_count == 25


def test_native_wide_window_spans_several_small_pages(relative_scenario):
    paths, ids = relative_scenario
    wide_windows = split_windows(0, LAST_OFFSET + 1, 10.0)
    report = reconcile(paths, wide_windows, mode=MODE_NATIVE,
                       volume_ids=ids)
    assert report.ok, report.summary()
    # [0,10): offsets 0..9 plus the extra station line at offset 5;
    # [10,20): offsets 10..19; [20,24): offsets 20..23.
    assert [len(page) for page in report.pages] == [11, 10, 4]
    assert report.delivered_count == 25


# -- restart / checkpoint behavior -------------------------------------------

class VolumeOpenTrackingReader(PagedReplayReader):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened_volume_ids = []

    def _ensure_open(self):
        if self._file is None and self._volume_index < len(self.volumes):
            self.opened_volume_ids.append(
                self.volumes[self._volume_index][0])
        return super()._ensure_open()


def test_resume_represents_unhanded_boundary_line_once(relative_scenario):
    paths, ids = relative_scenario
    windows = offset_windows()
    reader = VolumeOpenTrackingReader(paths, ids)
    first_page = reader.read_page(windows[0])
    checkpoint = reader.checkpoint()
    reader.close()
    # The boundary line at t=4 was read but never handed to the caller.
    assert all(interval.relative_start_sec != PAGE_SPAN
               for interval in first_page)

    resumed = VolumeOpenTrackingReader.from_checkpoint(checkpoint, paths, ids)
    remaining = []
    for window in windows[1:]:
        remaining.extend(resumed.read_page(window))
    resumed.close()

    boundary = [interval for interval in remaining
                if interval.relative_start_sec == PAGE_SPAN]
    assert len(boundary) == 1
    all_pages = first_page + remaining
    assert len(all_pages) == 25
    origins = [interval.origin for interval in all_pages]
    assert len(origins) == len(set(origins))

    # The interrupted/resumed playback must be identical to one uninterrupted
    # read of every page.
    reference = PagedReplayReader(paths, ids)
    reference_origins = []
    for window in windows:
        reference_origins.extend(
            interval.origin for interval in reference.read_page(window))
    reference.close()
    assert sorted(map(repr, origins)) == sorted(map(repr, reference_origins))


def test_resume_never_reopens_earlier_volumes(relative_scenario):
    paths, ids = relative_scenario
    windows = offset_windows()
    reader = VolumeOpenTrackingReader(paths, ids)
    for window in windows[:4]:
        reader.read_page(window)
    checkpoint = reader.checkpoint()
    assert checkpoint['volume_index'] == 1
    reader.close()

    resumed = VolumeOpenTrackingReader.from_checkpoint(checkpoint, paths, ids)
    for window in windows[4:]:
        resumed.read_page(window)
    resumed.close()
    assert resumed.opened_volume_ids == ['vol1']
    assert resumed.delivered_count == 25
    assert resumed.duplicate_count == 1


def test_checkpoint_round_trips_through_file(tmp_path, relative_scenario):
    paths, ids = relative_scenario
    windows = offset_windows()
    reader = PagedReplayReader(paths, ids)
    first_page = reader.read_page(windows[0])
    checkpoint_path = str(tmp_path / 'checkpoint.json')
    reader.save_checkpoint(checkpoint_path)
    reader.close()
    with open(checkpoint_path, encoding='utf-8') as handle:
        encoded = json.load(handle)
    assert encoded['version'] == 1
    resumed = PagedReplayReader.from_checkpoint(checkpoint_path)
    rest = []
    for window in windows[1:]:
        rest.extend(resumed.read_page(window))
    resumed.close()
    assert len(first_page) + len(rest) == 25


def test_full_paged_and_truth_playback_have_equal_monthly_totals(
        relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, offset_windows(), mode=MODE_RELATIVE,
                       volume_ids=ids)
    assert report.ok, report.summary()
    paged_totals = monthly_totals(all_intervals(report))
    truth_intervals = [
        LogInterval(**{key: value for key, value in record.items()
                       if key in LogInterval.__slots__})
        for record in scan_truth(paths, ids)]
    logical = {}
    for interval in truth_intervals:
        logical.setdefault(interval.origin, interval)
    truth_totals = monthly_totals(list(logical.values()))
    assert paged_totals == truth_totals
    assert sum(paged_totals.values()) == 25 * 19


def test_monthly_totals_alone_hide_page_position_faults(relative_scenario):
    # The inclusive-end reader misplaces the boundary sample but never loses a
    # sample globally: monthly totals still match while reconciliation fails.
    paths, ids = relative_scenario
    windows = offset_windows()
    faulty = reconcile(paths, windows, mode=MODE_RELATIVE,
                       volume_ids=ids, reader_factory=InclusiveEndReader)
    healthy = reconcile(paths, windows, mode=MODE_RELATIVE,
                        volume_ids=ids)
    assert not faulty.ok
    assert healthy.ok
    assert monthly_totals(all_intervals(faulty)) == \
        monthly_totals(all_intervals(healthy))


# -- fault injection: which page exposes each defect ------------------------

def test_wrong_page_position_is_exposed_on_boundary_pages(
        relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, offset_windows(), mode=MODE_RELATIVE,
                       volume_ids=ids, reader_factory=InclusiveEndReader)
    assert not report.ok
    kinds_by_page = {}
    for mismatch in report.mismatches:
        kinds_by_page.setdefault(mismatch.page, set()).add(mismatch.kind)
    # Page 0 steals the t=4 boundary line; page 1 then misses it.
    assert 'unexpected-origin' in kinds_by_page[0]
    assert 'missing-origin' in kinds_by_page[1]
    assert report.first_mismatch_page() == 0


def test_wrong_time_basis_is_exposed_on_first_page(relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, epoch_windows(), mode=MODE_ABSOLUTE,
                       volume_ids=ids, reader_factory=ZeroBaseReader)
    assert not report.ok
    first_page_kinds = {mismatch.kind for mismatch in report.mismatches
                        if mismatch.page == 0}
    # With the base time dropped, every line sits billions of seconds before
    # the absolute window: page 0 is empty, which the audit attributes to the
    # time basis rather than to a missing identity.
    assert 'time-basis' in first_page_kinds
    assert 'missing-origin' in first_page_kinds
    assert not any(mismatch.kind == 'duplicate-origin'
                   for mismatch in report.mismatches)
    assert report.first_mismatch_page() == 0
    assert report.delivered_count == 0


def test_wrong_dedup_identity_is_exposed_on_relocation_page(
        relative_scenario):
    paths, ids = relative_scenario
    report = reconcile(paths, offset_windows(), mode=MODE_RELATIVE,
                       volume_ids=ids,
                       reader_factory=PhysicalIdentityReader)
    assert not report.ok
    relocation_page = RELOCATED_SEQ // int(PAGE_SPAN)
    duplicate_pages = {mismatch.page for mismatch in report.mismatches
                       if mismatch.kind == 'duplicate-origin'}
    assert relocation_page in duplicate_pages
    assert report.first_mismatch_page() == relocation_page
    # Both physical copies of the relocated line were handed out.
    assert report.delivered_count == 26
    assert report.duplicate_count == 0


# -- defensive paths and small API contracts ---------------------------------

def test_malformed_and_legend_lines_are_skipped(tmp_path, blobs):
    path = str(tmp_path / 'mixed.hlog')
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('#[StartTime: %.3f (seconds since epoch), x]\n'
                     % START_EPOCH)
        handle.write('"StartTimestamp","Interval_Length"\n')
        handle.write('not an interval line\n')
        write_interval(handle, 0.0, blobs[0])
        handle.write('only,two,fields\n')
        write_interval(handle, 1.0, blobs[1])
    truth = scan_truth([path], ['mixed'])
    assert [record['log_timestamp_sec'] for record in truth] == [0.0, 1.0]
    report = reconcile([path], [Window(0.0, 2.0)], mode=MODE_NATIVE,
                       volume_ids=['mixed'])
    assert report.ok, report.summary()
    assert report.delivered_count == 2


def test_constructor_rejects_empty_and_mismatched_volumes(tmp_path):
    path = str(tmp_path / 'one.hlog')
    open(path, 'w', encoding='utf-8').close()
    with pytest.raises(ValueError):
        PagedReplayReader([])
    with pytest.raises(ValueError):
        PagedReplayReader([path], volume_ids=['a', 'b'])


def test_checkpoint_rejects_unknown_version(tmp_path):
    path = str(tmp_path / 'one.hlog')
    open(path, 'w', encoding='utf-8').close()
    bad_checkpoint = {'version': 999, 'volumes': [
        {'volume_id': 'a', 'path': path}]}
    with pytest.raises(ValueError):
        PagedReplayReader.from_checkpoint(bad_checkpoint)


def test_context_manager_closes_reader(tmp_path, blobs):
    path = str(tmp_path / 'ctx.hlog')
    with open(path, 'w', encoding='utf-8') as handle:
        write_interval(handle, 0.0, blobs[0])
    with PagedReplayReader([path], ['ctx']) as reader:
        page = reader.read_page(Window(0.0, 1.0), mode=MODE_NATIVE)
        assert len(page) == 1
    assert reader.closed


def test_window_equality_hash_and_max_intervals(tmp_path, blobs):
    assert Window(1.0, 2.0) == Window(1.0, 2.0)
    assert hash(Window(1.0, 2.0)) == hash(Window(1.0, 2.0))
    path = str(tmp_path / 'cap.hlog')
    with open(path, 'w', encoding='utf-8') as handle:
        for offset in range(3):
            write_interval(handle, float(offset), blobs[offset % 4])
    reader = PagedReplayReader([path], ['cap'])
    page = reader.read_page(Window(0.0, 3.0), mode=MODE_NATIVE,
                            max_intervals=1)
    reader.close()
    assert len(page) == 1


# -- large rotated volumes: bounded IO and memory ----------------------------

LARGE_VOLUME_TARGET_BYTES = 320 * 1024 * 1024
MEMORY_BUDGET_BYTES = 32 * 1024 * 1024
LARGE_PAGE_SPAN = 20000.0


def _max_line_size(path):
    largest = 0
    with open(path, 'rb') as handle:
        for line in handle:
            largest = max(largest, len(line))
    return largest


def _write_page_aligned_volume(path, start_offset, lines_per_volume,
                               blobs_map, marker_every):
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('#[StartTime: %.3f (seconds since epoch), large]\n'
                     % START_EPOCH)
        buffer = []
        for index in range(lines_per_volume):
            offset = start_offset + index
            marker = offset if offset % marker_every == 0 else None
            prefix = ''
            if marker is not None:
                prefix = 'Origin=%d,' % marker
            prefix += 'Tag=%s,' % ('MARK' if marker is not None else 'A')
            buffer.append('%s%f,1.000000,1.000000,%s\n' %
                          (prefix, float(offset),
                           blobs_map[offset % len(blobs_map)]))
            if len(buffer) == 8192:
                handle.write(''.join(buffer))
                buffer.clear()
        if buffer:
            handle.write(''.join(buffer))


class _LargeVolumeCase:
    '''Builds two page-aligned, hundreds-of-MiB volumes and drives a
    checkpointed resume so the test body only contains assertions.'''

    volume_ids = ['large0', 'large1']

    def __init__(self, tmp_path, blobs_map):
        self.blobs = blobs_map
        self.marker_every = int(LARGE_PAGE_SPAN)
        self.paths = [str(tmp_path / ('large%d.hlog' % index))
                      for index in range(2)]
        self.pages_per_volume = 0
        self.lines_per_volume = 0
        self.volume_sizes = []
        self.total_size = 0
        self.max_line_bytes = 0
        self.windows = []
        self.crash_page_count = 0
        self.checkpoint = None
        self.unread_bytes = 0
        self.result = {}
        self._build_volumes()
        self.windows = split_windows(0, 2 * self.lines_per_volume,
                                     LARGE_PAGE_SPAN)
        self.crash_page_count = \
            self.pages_per_volume + self.pages_per_volume // 2

    def _build_volumes(self):
        sample_line = ('Tag=A,%f,1.000000,1.000000,%s\n' %
                       (0.0, self.blobs[0])).encode('utf-8')
        target_lines = LARGE_VOLUME_TARGET_BYTES // (2 * len(sample_line))
        self.pages_per_volume = max(
            2, (target_lines + self.marker_every - 1) // self.marker_every)
        self.lines_per_volume = self.pages_per_volume * self.marker_every
        _write_page_aligned_volume(self.paths[0], 0,
                                   self.lines_per_volume, self.blobs,
                                   self.marker_every)
        _write_page_aligned_volume(self.paths[1], self.lines_per_volume,
                                   self.lines_per_volume, self.blobs,
                                   self.marker_every)
        self.volume_sizes = [os.path.getsize(path) for path in self.paths]
        self.total_size = sum(self.volume_sizes)
        self.max_line_bytes = max(_max_line_size(path) for path in self.paths)

    def drain_until_crash(self):
        reader = PagedReplayReader(self.paths, self.volume_ids)
        for window in self.windows[:self.crash_page_count]:
            reader.read_page(window)
        self.checkpoint = reader.checkpoint()
        reader.close()
        index = self.checkpoint['volume_index']
        self.unread_bytes = sum(self.volume_sizes[index + 1:]) + \
            self.volume_sizes[index] - self.checkpoint['offset']

    def resume_and_measure(self):
        tracemalloc.start()
        resumed = PagedReplayReader.from_checkpoint(
            self.checkpoint, self.paths, self.volume_ids)
        page_bytes = []
        marker_pages = 0
        for window in self.windows[self.crash_page_count:]:
            page = resumed.read_page(window)
            page_bytes.append(resumed.page_bytes_read)
            marker_pages += sum(1 for interval in page
                                if interval.tag == 'MARK')
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        resumed.close()
        self.result = {
            'peak_bytes': peak,
            'page_bytes': page_bytes,
            'marker_pages': marker_pages,
            'bytes_after_resume':
                resumed.total_bytes_read -
                self.checkpoint['total_bytes_read'],
            'resumed_page_count':
                len(self.windows) - self.crash_page_count}

    def assert_within_budget(self):
        assert self.total_size >= LARGE_VOLUME_TARGET_BYTES
        assert self.checkpoint['volume_index'] == 1
        result = self.result
        assert result['bytes_after_resume'] <= self.unread_bytes + \
            (result['resumed_page_count'] + 1) * self.max_line_bytes
        expected_page_bytes = self.marker_every * self.max_line_bytes
        assert all(byte_count <= expected_page_bytes +
                   2 * self.max_line_bytes
                   for byte_count in result['page_bytes'])
        assert result['marker_pages'] >= 1
        assert result['peak_bytes'] < MEMORY_BUDGET_BYTES


@pytest.mark.large
def test_large_rotated_volumes_resume_within_io_and_memory_budget(
        tmp_path, blobs):
    case = _LargeVolumeCase(tmp_path, blobs)
    case.drain_until_crash()
    case.resume_and_measure()
    case.assert_within_budget()

