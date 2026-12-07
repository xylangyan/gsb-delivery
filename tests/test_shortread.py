#!/usr/bin/env python
# vim: set et sw=4 sts=4 fileencoding=utf-8:
#
# Tests for short-read handling, truncation reporting, and concurrent use of
# CompoundFileReader instances backed by a seekable object without a file
# descriptor.

from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )
str = type('')


import io
import threading
import warnings

import pytest

import compoundfiles as cf
from compoundfiles.const import (
    COMPOUND_HEADER,
    DIR_HEADER,
    DIR_ROOT,
    DIR_STREAM,
    END_OF_CHAIN,
    FREE_SECTOR,
    NORMAL_FAT_SECTOR,
    NO_STREAM,
)


# Layout of the synthetic compound document
SECTOR_SIZE = 512
MINI_SIZE = 64
HEADER_SIZE = 512
MINI_LIMIT = 4096
N_SECTORS = 12
FILE_SIZE = HEADER_SIZE + N_SECTORS * SECTOR_SIZE

# Sector roles (normal FAT):
#   0 = mini FAT
#   1 = directory, and second sector of the root mini-stream chain
#   2 = normal FAT
#   4,1 = root mini-stream chain (mini sectors 0-7 then 8-15)
#   3,5-11 = normal stream N chain (8 sectors, 4096 bytes >= mini limit)
SECTOR_MINI_FAT = 0
SECTOR_DIR = 1
SECTOR_FAT = 2
N_CHAIN = [3, 5, 6, 7, 8, 9, 10, 11]
N_START = N_CHAIN[0]
ROOT_START = 4
M_START_MINI = 7
M_NEXT_MINI = 9

N_LENGTH = len(N_CHAIN) * SECTOR_SIZE   # 4096: large enough to be a normal stream
M_LENGTH = 128                          # spans mini sectors 7 and 9

# Absolute file offsets of the interesting physical blocks
OFF_MINI_7 = HEADER_SIZE + ROOT_START * SECTOR_SIZE + 7 * MINI_SIZE
OFF_MINI_8 = HEADER_SIZE + SECTOR_DIR * SECTOR_SIZE
OFF_MINI_9 = OFF_MINI_8 + MINI_SIZE
OFF_N_FIRST = HEADER_SIZE + N_CHAIN[0] * SECTOR_SIZE
OFF_N_SECOND = HEADER_SIZE + N_CHAIN[1] * SECTOR_SIZE
# M position 56 sits 56 bytes into mini sector 7; that exact offset is where the
# first short read is injected and where subsequent retries resume.
OFF_M_56 = OFF_MINI_7 + 56


def _dir_entry(name, entry_type, start, size, child=NO_STREAM,
               left=NO_STREAM, right=NO_STREAM):
    encoded = name.encode('utf-16-le') + b'\x00\x00'
    return DIR_HEADER.pack(
        encoded,
        len(encoded),
        entry_type,
        1,
        left,
        right,
        child,
        b'\x00' * 16,
        0,
        0,
        0,
        start,
        size & 0xFFFFFFFF,
        (size >> 32) & 0xFFFFFFFF,
    )


def build_document():
    """Construct a legal, self-contained compound document as bytes."""
    sectors = [bytearray(SECTOR_SIZE) for _ in range(N_SECTORS)]

    # Normal FAT in sector 2; everything starts free
    fat = [FREE_SECTOR] * (SECTOR_SIZE // 4)
    fat[SECTOR_MINI_FAT] = END_OF_CHAIN
    fat[SECTOR_DIR] = END_OF_CHAIN
    fat[SECTOR_FAT] = NORMAL_FAT_SECTOR
    for index, sector in enumerate(N_CHAIN):
        fat[sector] = (
            N_CHAIN[index + 1]
            if index + 1 < len(N_CHAIN) else END_OF_CHAIN)
    fat[ROOT_START] = SECTOR_DIR
    sectors[SECTOR_FAT][:] = b''.join(
        v.to_bytes(4, 'little') for v in fat)

    # Mini FAT in sector 0: chain 7 -> 9 -> end
    mini_fat = [FREE_SECTOR] * (SECTOR_SIZE // 4)
    mini_fat[M_START_MINI] = M_NEXT_MINI
    mini_fat[M_NEXT_MINI] = END_OF_CHAIN
    sectors[SECTOR_MINI_FAT][:] = b''.join(
        v.to_bytes(4, 'little') for v in mini_fat)

    # Directory: root entry (index 0) holding the mini stream, M (index 1),
    # then the normal stream N (index 2). The root's child tree walks M then
    # N through the right-sibling pointer.
    directory = b''.join((
        _dir_entry('Root Entry', DIR_ROOT, ROOT_START,
                   2 * SECTOR_SIZE, child=1),
        _dir_entry('M', DIR_STREAM, M_START_MINI, M_LENGTH, right=2),
        _dir_entry('N', DIR_STREAM, N_START, N_LENGTH),
    ))
    sectors[SECTOR_DIR][:len(directory)] = directory
    # Remaining directory slots are unused: give their sibling/child pointers
    # the NO_STREAM sentinel so the document is spec-clean and warning-free.
    for slot in range(3, SECTOR_SIZE // DIR_HEADER.size):
        base = slot * DIR_HEADER.size
        sectors[SECTOR_DIR][base + 68:base + 80] = b'\xFF' * 12

    # Root mini stream container, sector 4 first (mini sectors 0-7). Fill the
    # mini sectors with recognisable, position-dependent content.
    for mini in range(8):
        base = mini * MINI_SIZE
        if mini == M_START_MINI:
            pattern = bytes(0x70 + i for i in range(MINI_SIZE))
        else:
            pattern = bytes([0xCC] * MINI_SIZE)
        sectors[ROOT_START][base:base + MINI_SIZE] = pattern
    # Second root sector (normal sector 1) holds mini sectors 8-15. These
    # physically overlap the directory entries (mini 8 and 9 fall inside the
    # 128-byte root entry); the directory content is deterministic so the
    # bytes read back from mini sector 9 are still recognisably distinct from
    # those in mini sectors 7 and 8.

    # Normal stream N content; each chain sector gets a distinct deterministic
    # pattern so the physical block that supplied any byte is identifiable.
    for chain_index, sector in enumerate(N_CHAIN):
        base = 0x30 + chain_index
        sectors[sector][:] = bytes(
            (base + (i % 16)) & 0xFF for i in range(SECTOR_SIZE))

    header = bytearray(HEADER_SIZE)
    header[:COMPOUND_HEADER.size] = COMPOUND_HEADER.pack(
        b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1',
        b'\x00' * 16,
        0x003E,
        3,
        0xFFFE,
        9,          # log2(512)
        6,          # log2(64)
        b'\x00' * 6,
        0,          # directory sector count (unused in v3)
        1,          # normal FAT sector count
        SECTOR_DIR,
        0,          # transaction signature
        MINI_LIMIT,
        SECTOR_MINI_FAT,
        1,          # mini FAT sector count
        END_OF_CHAIN,
        0,          # master FAT count
    )
    # DIFAT inside the header: first entry locates the sole FAT sector
    difat = [FREE_SECTOR] * 109
    difat[0] = SECTOR_FAT
    header[COMPOUND_HEADER.size:COMPOUND_HEADER.size + 109 * 4] = b''.join(
        v.to_bytes(4, 'little') for v in difat)

    return bytes(header) + b''.join(bytes(s) for s in sectors)


DOCUMENT = build_document()


class RecordingSource(object):
    """
    Seekable file-like object with no fileno(), backed by an in-memory image.

    It logs every seek/read with the absolute source position, can inject
    short reads, empty reads, and exceptions at chosen absolute offsets, and
    can pause a read after positioning so concurrency scenarios can be driven
    deterministically.
    """

    def __init__(self, data):
        self._data = data
        self._pos = 0
        self.seek_log = []
        self.read_log = []
        self.short_at = {}       # offset -> maximum bytes to hand back
        self.empty_at = set()    # offsets that must return b''
        self.error_at = {}       # offset -> exception instance
        self.gate = None         # (offset, threading.Event)

    def fileno(self):
        raise OSError('no file descriptor')

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        else:
            self._pos = len(self._data) + offset
        self.seek_log.append((self._pos, whence))
        return self._pos

    def tell(self):
        return self._pos

    def read(self, n=-1):
        offset = self._pos
        if self.gate is not None and self.gate[0] == offset:
            self.gate[1].wait()
        if offset in self.error_at:
            exc = self.error_at[offset]
            self.read_log.append((offset, n, 'error'))
            raise exc
        if n is None or n == -1:
            n = len(self._data) - offset
        available = self._data[offset:offset + n]
        if offset in self.empty_at:
            chunk = b''
        elif offset in self.short_at:
            chunk = available[:min(len(available), self.short_at[offset])]
        else:
            chunk = available
        self.read_log.append((offset, n, len(chunk)))
        self._pos = offset + len(chunk)
        return chunk


@pytest.fixture
def source():
    return RecordingSource(DOCUMENT)


@pytest.fixture
def reader(source):
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        doc = cf.CompoundFileReader(source)
    yield doc
    doc.close()


def open_m(reader):
    return reader.open('M')


def open_n(reader):
    return reader.open('N')


def wait_for_seek(source, offset, timeout=2.0):
    deadline = threading.Event()
    for _ in range(int(timeout * 1000)):
        if any(seen[0] == offset for seen in source.seek_log):
            return
        deadline.wait(0.001)
    raise AssertionError('timed out waiting for seek to %d' % offset)


def test_layout_is_accepted(reader):
    assert reader.root['M'].size == M_LENGTH
    assert reader.root['N'].size == N_LENGTH
    with open_m(reader) as stream:
        assert stream.seek(0, io.SEEK_END) == M_LENGTH
    with open_n(reader) as stream:
        assert stream.seek(0, io.SEEK_END) == N_LENGTH


def test_mini_short_read_advances_by_bytes_received(reader, source):
    # Inject a short read only at the exact physical offset of M position 56
    source.short_at[OFF_M_56] = 3
    with open_m(reader) as stream:
        stream.seek(56)
        logged = len(source.read_log)
        first = stream.read1(20)
        assert first == DOCUMENT[OFF_M_56:OFF_M_56 + 3]
        assert len(first) == 3
        assert stream.tell() == 59
        # read1 issues exactly one underlying data read, asking for no more
        # than the 8 bytes remaining in mini sector 7
        assert [entry for entry in source.read_log
                if entry[0] == OFF_M_56][-1] == (OFF_M_56, 8, 3)

        rest = stream.read(10)
        expected = (
            DOCUMENT[OFF_MINI_7 + 59:OFF_MINI_7 + 64] +
            DOCUMENT[OFF_MINI_9:OFF_MINI_9 + 5]
        )
        assert rest == expected
        assert stream.tell() == 69
        # Mini sector 8 (first mini sector in the next normal sector) must
        # never be read by the stream; mini sector 9 content crosses the
        # boundary instead. Reads during reader construction are excluded.
        stream_reads = source.read_log[logged:]
        assert not any(entry[0] == OFF_MINI_8 for entry in stream_reads)
        assert rest[5:] == DOCUMENT[OFF_MINI_9:OFF_MINI_9 + 5]
        assert rest[5:] != DOCUMENT[OFF_MINI_8:OFF_MINI_8 + 5]


def test_mini_full_read_matches_image_without_injection(reader):
    with open_m(reader) as stream:
        assert stream.read() == (
            DOCUMENT[OFF_MINI_7:OFF_MINI_7 + MINI_SIZE] +
            DOCUMENT[OFF_MINI_9:OFF_MINI_9 + MINI_SIZE]
        )


def test_normal_short_read_then_crosses_sector(reader, source):
    source.short_at[OFF_N_FIRST] = 3
    with open_n(reader) as stream:
        first = stream.read1(10)
        assert first == DOCUMENT[OFF_N_FIRST:OFF_N_FIRST + 3]
        assert stream.tell() == 3
        stream.seek(0)
        source.short_at.clear()
        expected = (
            DOCUMENT[OFF_N_FIRST:OFF_N_FIRST + SECTOR_SIZE] +
            DOCUMENT[OFF_N_SECOND:OFF_N_SECOND + N_LENGTH - SECTOR_SIZE]
        )
        assert stream.read(N_LENGTH) == expected


def test_normal_truncation_keeps_real_prefix_only(reader, source):
    # The second declared sector returns nothing while content is still due
    source.empty_at.add(OFF_N_SECOND)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        with open_n(reader) as stream:
            data = stream.read(N_LENGTH)
    assert data == DOCUMENT[OFF_N_FIRST:OFF_N_FIRST + SECTOR_SIZE]
    assert len(data) == SECTOR_SIZE
    # The N pattern contains no zero bytes, so any padding would be detectable
    assert b'\x00' not in data
    assert len([w for w in caught
                if issubclass(w.category, cf.CompoundFileTruncatedWarning)]) == 1
    # Exactly one attempt at the dead sector; no busy-loop, no later sectors
    second_reads = [entry for entry in source.read_log
                    if entry[0] == OFF_N_SECOND]
    assert second_reads == [(OFF_N_SECOND, SECTOR_SIZE, 0)]


def test_end_of_stream_and_read_zero_do_not_report_truncation(reader):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        with open_n(reader) as stream:
            stream.seek(0, io.SEEK_END)
            assert stream.read(10) == b''
            assert stream.read1(10) == b''
        with open_m(reader) as stream:
            assert stream.read(0) == b''
            assert stream.read1(0) == b''
    assert not [w for w in caught
                if issubclass(w.category, cf.CompoundFileTruncatedWarning)]


def test_source_position_restored_after_every_attempt(reader, source):
    source.seek(123)
    with open_m(reader) as mini, open_n(reader) as normal:
        mini.seek(56)
        mini.read1(20)
        assert source.tell() == 123
        normal.read(40)
        assert source.tell() == 123
        normal.seek(700)
        assert source.tell() == 123
    assert source.tell() == 123


def test_concurrent_streams_keep_independent_positions(reader, source):
    source.short_at[OFF_M_56] = 3
    normal = open_n(reader)
    mini = open_m(reader)
    errors = []

    gate = threading.Event()
    source.gate = (OFF_N_FIRST, gate)
    result = {}

    def normal_read():
        try:
            result['normal'] = normal.read(64)
        except Exception as exc:  # pragma: no cover - recorded below
            errors.append(exc)

    worker = threading.Thread(target=normal_read)
    worker.start()
    # Wait until the normal read has positioned at the first N block and is
    # parked before returning data.
    wait_for_seek(source, OFF_N_FIRST)

    # The mini inspection must block while the normal read holds the mapping,
    # then succeed with the three-byte short read once it is released.
    mini.seek(56)
    mini_done = threading.Event()
    mini_result = {}

    def mini_read():
        mini_result['first'] = mini.read1(20)
        mini_done.set()

    mini_worker = threading.Thread(target=mini_read)
    mini_worker.start()
    threading.Event().wait(0.02)
    assert not mini_done.is_set()
    gate.set()
    worker.join(timeout=2)
    mini_worker.join(timeout=2)
    source.gate = None

    assert not errors
    assert result['normal'] == DOCUMENT[OFF_N_FIRST:OFF_N_FIRST + 64]
    assert normal.tell() == 64
    assert mini_result['first'] == DOCUMENT[
        OFF_MINI_7 + 56:OFF_MINI_7 + 59]
    assert mini.tell() == 59

    remainder = mini.read(10)
    assert remainder == (
        DOCUMENT[OFF_MINI_7 + 59:OFF_MINI_7 + 64] +
        DOCUMENT[OFF_MINI_9:OFF_MINI_9 + 5])
    assert mini.tell() == 69
    assert source.tell() == 0
    normal.close()
    mini.close()


def test_paused_read_that_raises_leaves_position_untouched(reader, source):
    failure = IOError('injected read failure')
    normal = open_n(reader)
    mini = open_m(reader)
    source.error_at[OFF_N_FIRST] = failure
    gate = threading.Event()
    source.gate = (OFF_N_FIRST, gate)
    captured = {}

    def normal_read():
        try:
            normal.read(32)
        except IOError as exc:
            captured['exc'] = exc

    worker = threading.Thread(target=normal_read)
    worker.start()
    wait_for_seek(source, OFF_N_FIRST)

    mini.seek(56)
    mini_worker = threading.Thread(
        target=lambda: captured.setdefault('mini', mini.read(64)))
    mini_worker.start()
    threading.Event().wait(0.02)
    gate.set()
    worker.join(timeout=2)
    mini_worker.join(timeout=2)
    source.gate = None

    assert captured['exc'] is failure
    assert normal.tell() == 0
    # The mini stream was positioned at 56 before its read(64), so it returns
    # the 8 bytes left in mini sector 7 followed by the first 56 of mini 9.
    assert captured['mini'] == (
        DOCUMENT[OFF_M_56:OFF_MINI_7 + MINI_SIZE] +
        DOCUMENT[OFF_MINI_9:OFF_MINI_9 + 56])
    assert mini.tell() == 120
    normal.close()
    mini.close()


def test_two_readers_share_source_without_position_borrowing(source):
    source.seek(77)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        first = cf.CompoundFileReader(source)
    first_normal = first.open('N')

    gate = threading.Event()
    source.gate = (OFF_N_FIRST, gate)
    parked = threading.Event()

    def parked_read():
        first_normal.read(16)
        parked.set()

    worker = threading.Thread(target=parked_read)
    worker.start()
    wait_for_seek(source, OFF_N_FIRST)

    opened = threading.Event()

    def open_second():
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            second = cf.CompoundFileReader(source)
        opened.set()
        mini = second.open('M')
        # Probing seekability and size must not move the first stream
        assert mini.seekable()
        assert mini.seek(0, io.SEEK_END) == M_LENGTH
        mini.seek(56)
        opened.mini_data = mini.read(8)
        opened.mini_tell = mini.tell()
        second.close()

    opener = threading.Thread(target=open_second)
    opener.start()
    threading.Event().wait(0.02)
    assert not opened.is_set()
    gate.set()
    worker.join(timeout=2)
    opener.join(timeout=2)
    source.gate = None

    assert parked.is_set()
    assert opened.is_set()
    assert first_normal.tell() == 16
    assert opened.mini_data == DOCUMENT[OFF_MINI_7 + 56:OFF_MINI_7 + 64]
    assert opened.mini_tell == 64
    assert source.tell() == 77
    first_normal.close()
    first.close()


def test_independent_source_does_not_wait_on_shared_lock(source):
    other = RecordingSource(DOCUMENT)
    gate = threading.Event()
    source.gate = (OFF_N_FIRST, gate)
    done = threading.Event()

    def parked():
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            doc = cf.CompoundFileReader(source)
        with doc.open('N') as stream:
            stream.read(16)
        done.set()

    threading.Thread(target=parked).start()
    wait_for_seek(source, OFF_N_FIRST)

    independent = threading.Event()

    def independent_read():
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            doc = cf.CompoundFileReader(other)
        with doc.open('N') as stream:
            independent.data = stream.read(16)
        independent.set()

    worker = threading.Thread(target=independent_read)
    worker.start()
    assert independent.wait(timeout=2)
    assert independent.data == DOCUMENT[OFF_N_FIRST:OFF_N_FIRST + 16]
    assert not done.is_set()
    gate.set()
    assert done.wait(timeout=2)


def test_second_reader_short_read_and_error_isolated(source):
    source.seek(31)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        first = cf.CompoundFileReader(source)
    first_normal = first.open('N')
    assert first_normal.read(32) == DOCUMENT[
        OFF_N_FIRST:OFF_N_FIRST + 32]

    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        second = cf.CompoundFileReader(source)
    second_mini = second.open('M')
    source.short_at[OFF_M_56] = 3
    second_mini.seek(56)
    assert second_mini.read1(20) == DOCUMENT[OFF_M_56:OFF_M_56 + 3]

    source.error_at[OFF_N_SECOND] = IOError('injected')
    second_normal = second.open('N')
    second_normal.seek(SECTOR_SIZE)
    with pytest.raises(IOError):
        second_normal.read1(10)
    assert second_normal.tell() == SECTOR_SIZE

    # The first reader continues from its own real position on the same object
    assert first_normal.tell() == 32
    assert first_normal.read(8) == DOCUMENT[
        OFF_N_FIRST + 32:OFF_N_FIRST + 40]
    second.close()

    # The caller can still use the object and the first stream keeps working
    assert source.tell() == 31
    assert first_normal.read(8) == DOCUMENT[
        OFF_N_FIRST + 40:OFF_N_FIRST + 48]

    # A fresh reader does not inherit the second reader's short-read progress
    source.short_at.clear()
    source.error_at.clear()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        third = cf.CompoundFileReader(source)
    with third.open('M') as fresh:
        assert fresh.tell() == 0
        assert fresh.read(64) == DOCUMENT[
            OFF_MINI_7:OFF_MINI_7 + MINI_SIZE]
    third.close()
    first_normal.close()
    first.close()
    assert source.tell() == 31


def test_real_mmap_and_emulated_reads_identically(tmp_path):
    path = tmp_path / 'small.dat'
    with io.open(str(path), 'wb') as handle:
        handle.write(DOCUMENT)

    with cf.CompoundFileReader(str(path)) as mapped:
        with mapped.open('N') as stream:
            mapped_n = stream.read()
        with mapped.open('M') as stream:
            mapped_m = stream.read()

    buffered = io.BytesIO(DOCUMENT)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        emulated = cf.CompoundFileReader(buffered)
    with emulated.open('N') as stream:
        emulated_n = stream.read()
    with emulated.open('M') as stream:
        emulated_m = stream.read()
    emulated.close()

    assert emulated_n == mapped_n
    assert emulated_m == mapped_m
    assert emulated_n == (
        DOCUMENT[OFF_N_FIRST:OFF_N_FIRST + SECTOR_SIZE] +
        DOCUMENT[OFF_N_SECOND:OFF_N_SECOND + N_LENGTH - SECTOR_SIZE])
    assert emulated_m == (
        DOCUMENT[OFF_MINI_7:OFF_MINI_7 + MINI_SIZE] +
        DOCUMENT[OFF_MINI_9:OFF_MINI_9 + MINI_SIZE])
