"""Tests for the spool-and-commit USTAR writer in :mod:`libarchive.spool`."""

import hashlib
import os
import resource
import tarfile
import threading
import time

import pytest

from libarchive import file_reader, memory_reader
from libarchive.spool import (
    BIG_MEMBER_LIMIT,
    FileSink,
    InputStream,
    InputStreamError,
    LongStream,
    MemorySink,
    OutputAckError,
    Receipt,
    ShortStream,
    SMALL_SPOOL_LIMIT,
    SpoolingArchiveWriter,
    StreamNoData,
    hash_patterned,
    iterable_stream,
    patterned_chunks,
    spooling_writer,
)


MiB = 1024 * 1024


def make_stream(chunks=(), error=None):
    stream = InputStream()
    for chunk in chunks:
        stream.push(chunk)
    stream.end(error=error)
    return stream


def read_archive_bytes(data):
    members = {}
    with memory_reader(data) as archive:
        for entry in archive:
            members[entry.pathname] = (
                entry.size, b''.join(entry.get_blocks())
            )
    return members


def test_round_trip_name_length_and_bytes():
    sink = MemorySink()
    with spooling_writer(sink) as writer:
        first = writer.add_stream(
            'first.txt', make_stream((b'hello', b' world')), 11
        )
        empty = writer.add_stream('empty', make_stream(()), 0)
        odd = writer.add_stream(
            'odd.bin', make_stream((b'x' * 1000,)), 1000
        )

    assert isinstance(first, Receipt)
    assert first.pathname == 'first.txt'
    assert first.size == 11
    assert first.offset == 0
    assert first.data_offset == 512
    assert first.end_offset == 1024
    assert empty.offset == 1024
    assert empty.data_offset == empty.end_offset == 1536
    assert odd.offset == 1536
    assert odd.end_offset == 3072

    members = read_archive_bytes(sink.getvalue())
    assert members == {
        'first.txt': (11, b'hello world'),
        'empty': (0, b''),
        'odd.bin': (1000, b'x' * 1000),
    }


def test_native_reader_on_real_file(tmp_path):
    path = str(tmp_path / 'volume.tar')
    with SpoolingArchiveWriter(FileSink(path)) as writer:
        for name, payload in (
            ('a/one.txt', b'one'),
            ('a/two.txt', b'two' * 1000),
            ('a/empty', b''),
        ):
            receipt = writer.add_stream(
                name, make_stream((payload,) if payload else ()),
                len(payload),
            )
            assert receipt.size == len(payload)

    with file_reader(path) as archive:
        seen = {
            entry.pathname: (entry.size, b''.join(entry.get_blocks()))
            for entry in archive
        }
    assert seen['a/one.txt'] == (3, b'one')
    assert seen['a/two.txt'][0] == 3000
    assert seen['a/empty'] == (0, b'')
    assert os.path.getsize(path) % 512 == 0


def test_short_stream_is_rejected_and_not_committed():
    sink = MemorySink()
    with spooling_writer(sink) as writer:
        with pytest.raises(ShortStream) as info:
            writer.add_stream('short', make_stream((b'abc',)), 10)
        assert info.value.received == 3
        assert info.value.expected == 10
        assert info.value.pathname == 'short'

        good = writer.add_stream(
            'good', make_stream((b'data',)), 4
        )
    assert good.offset == 0
    assert read_archive_bytes(sink.getvalue()) == {'good': (4, b'data')}


def test_long_stream_is_distinct_from_short():
    sink = MemorySink()
    with spooling_writer(sink) as writer:
        with pytest.raises(LongStream) as info:
            writer.add_stream('long', make_stream((b'x' * 50,)), 10)
        assert info.value.received == info.value.expected == 10
        assert writer.stats['members_rejected'] == 1
    assert read_archive_bytes(sink.getvalue()) == {}


def make_stream_open_at_count():
    stream = InputStream()
    stream.push(b'abcd')  # exactly the announced count, but never ends
    return stream


def test_exact_bytes_without_end_is_not_committed():
    # Reaching the announced count is not enough: the source must actually
    # end.  A stream that stalls right at the boundary stays uncommitted.
    with spooling_writer(
        MemorySink(), nodata_timeout=0.05
    ) as writer:
        with pytest.raises(StreamNoData):
            writer.add_stream('open', make_stream_open_at_count(), 4)


def test_overshoot_after_idle_is_long_stream():
    stream = InputStream()

    def feeder():
        time.sleep(0.1)
        stream.push(b'abcd')
        time.sleep(0.1)
        stream.push(b'extra')
        stream.end()

    threading.Thread(target=feeder, daemon=True).start()
    with spooling_writer(MemorySink()) as writer:
        with pytest.raises(LongStream):
            writer.add_stream('overshoot', stream, 4)


def test_legal_empty_member_is_not_treated_as_short():
    sink = MemorySink()
    with spooling_writer(sink) as writer:
        short = writer.add_stream('empty', make_stream(()), 0)
    assert short.size == 0
    assert read_archive_bytes(sink.getvalue()) == {'empty': (0, b'')}


def test_transient_no_data_waits_then_succeeds():
    sink = MemorySink()
    stream = InputStream()

    def feeder():
        time.sleep(0.15)
        stream.push(b'late')
        stream.end()

    threading.Thread(target=feeder, daemon=True).start()
    with spooling_writer(sink) as writer:
        receipt = writer.add_stream('late', stream, 4)
    assert receipt.size == 4
    assert writer.stats['nodata_events'] >= 1
    assert read_archive_bytes(sink.getvalue()) == {'late': (4, b'late')}


def test_nodata_timeout_is_distinct_from_end_of_input():
    with spooling_writer(
        MemorySink(), nodata_timeout=0.05
    ) as writer:
        with pytest.raises(StreamNoData):
            writer.add_stream('stuck', InputStream(), 8)
        # The member was never committed; the writer stays usable.
        receipt = writer.add_stream(
            'ok', make_stream((b'fine',)), 4
        )
    assert receipt.pathname == 'ok'


def test_source_error_is_wrapped_with_original_preserved():
    original = ValueError('source exploded')
    sink = MemorySink()
    with spooling_writer(sink) as writer:
        with pytest.raises(InputStreamError) as info:
            writer.add_stream('boom', make_stream(error=original), 3)
        assert info.value.original is original
        assert info.value.__cause__ is original
    assert read_archive_bytes(sink.getvalue()) == {}


def test_no_header_is_promised_before_the_stream_ends():
    # The sink must not receive a single byte while the source is still
    # open, even across several no-data rounds.
    stream = InputStream()

    class GatedSink(MemorySink):
        def write(self, data):
            assert stream.ended, \
                "volume received bytes before the source ended"
            return super().write(data)

    sink = GatedSink()
    with spooling_writer(sink) as writer:
        def feeder():
            time.sleep(0.2)
            stream.push(b'abc')
            time.sleep(0.1)
            stream.end()

        threading.Thread(target=feeder, daemon=True).start()
        writer.add_stream('spooled', stream, 3)
    assert stream.ended
    assert read_archive_bytes(sink.getvalue()) == {'spooled': (3, b'abc')}


class FlakyFileSink(FileSink):

    def __init__(self, path):
        super().__init__(path)
        self.fail_next_ack = False

    def write(self, data):
        count = super().write(data)
        if self.fail_next_ack:
            self.fail_next_ack = False
            return 0
        return count


def test_lost_ack_isolates_member_and_keeps_volume_valid(tmp_path):
    path = str(tmp_path / 'volume.tar')
    sink = FlakyFileSink(path)
    with SpoolingArchiveWriter(sink) as writer:
        first = writer.add_stream(
            'a', make_stream((b'AAAA',)), 4
        )
        second = writer.add_stream(
            'b', make_stream((b'BBBBBB',)), 6
        )

        sink.fail_next_ack = True
        with pytest.raises(OutputAckError) as info:
            writer.add_stream(
                'victim', make_stream((b'C' * 2000,)), 2000
            )
        assert info.value.offset == second.end_offset

        following = writer.add_stream(
            'd', make_stream((b'DDDD',)), 4
        )
        empty = writer.add_stream('e', make_stream(()), 0)

    assert first.end_offset == second.offset
    assert following.offset == second.end_offset
    assert following.end_offset == empty.offset
    assert writer.stats['ack_failures'] == 1
    assert writer.stats['members_committed'] == 4

    with file_reader(path) as archive:
        seen = {
            entry.pathname: (entry.size, b''.join(entry.get_blocks()))
            for entry in archive
        }
    assert seen == {
        'a': (4, b'AAAA'),
        'b': (6, b'BBBBBB'),
        'd': (4, b'DDDD'),
        'e': (0, b''),
    }

    # The standard library reader must reach the same conclusion, proving
    # the truncation/reopen cycle produced an ordinary USTAR volume.
    with tarfile.open(path) as standard_archive:
        assert [m.name for m in standard_archive.getmembers()] == [
            'a', 'b', 'd', 'e'
        ]
        assert standard_archive.extractfile('d').read() == b'DDDD'


def test_reopened_volume_reports_confirmed_offsets(tmp_path):
    path = str(tmp_path / 'volume.tar')
    sink = FlakyFileSink(path)
    with SpoolingArchiveWriter(sink) as writer:
        good = writer.add_stream(
            'kept', make_stream((b'z' * 700,)), 700
        )
        sink.fail_next_ack = True
        with pytest.raises(OutputAckError):
            writer.add_stream(
                'dropped', make_stream((b'q' * 10,)), 10
            )
        next_member = writer.add_stream(
            'next', make_stream((b'n' * 600,)), 600
        )

    assert next_member.offset == good.end_offset
    with file_reader(path) as archive:
        entries = list(archive)
    assert [entry.pathname for entry in entries] == ['kept', 'next']
    assert entries[1].size == 600


def test_failure_on_first_member_rolls_back_to_zero(tmp_path):
    # Regression test: a falsy member start (offset 0) must still be used as
    # the rollback point rather than being confused with "no record yet".
    path = str(tmp_path / 'volume.tar')
    sink = FlakyFileSink(path)
    sink.fail_next_ack = True
    with SpoolingArchiveWriter(sink) as writer:
        with pytest.raises(OutputAckError) as info:
            writer.add_stream(
                'first-victim', make_stream((b'z' * 200 * 1024,)),
                200 * 1024,
            )
        assert info.value.offset == 0
        replacement = writer.add_stream(
            'replacement', make_stream((b'after',)), 5
        )
    assert replacement.offset == 0
    with file_reader(path) as archive:
        entries = [
            (entry.pathname, b''.join(entry.get_blocks()))
            for entry in archive
        ]
    assert entries == [('replacement', b'after')]


def test_sink_exception_surfaces_as_output_ack_error(tmp_path):
    class ExplodingSink(MemorySink):
        def write(self, data):
            raise RuntimeError('disk gone')

    with spooling_writer(ExplodingSink()) as writer:
        with pytest.raises(OutputAckError) as info:
            writer.add_stream('x', make_stream((b'ab',)), 2)
        assert isinstance(info.value.original, RuntimeError)


def test_spool_directory_is_cleaned_up(tmp_path):
    sink = MemorySink()
    writer = SpoolingArchiveWriter(sink, spool_dir=str(tmp_path))
    spool_dir = writer.spool_directory
    writer.add_stream('x', make_stream((b'data',)), 4)
    writer.close()
    assert not os.path.exists(spool_dir)


def test_admission_caps_live_spool():
    events = []
    lock = threading.Lock()

    class InstrumentedWriter(SpoolingArchiveWriter):
        def _account_spool(self, delta):
            super()._account_spool(delta)
            with lock:
                events.append(self.spool_bytes())

    writer = InstrumentedWriter(MemorySink())
    try:
        for index in range(40):
            writer.add_stream(
                f'small-{index}', make_stream((b's' * 1000,)), 1000
            )
        assert max(events) <= SMALL_SPOOL_LIMIT
        assert writer.stats['spool_bytes_max'] <= SMALL_SPOOL_LIMIT
    finally:
        writer.close()


def test_two_big_streams_small_member_latency_and_memory_caps(tmp_path):
    big_size = 512 * MiB
    chunk_size = MiB
    baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    path = str(tmp_path / 'big.tar')
    writer = SpoolingArchiveWriter(FileSink(path))
    stall = threading.Event()
    errors = []
    small_elapsed = []

    def produce_big(name, stalls):
        try:
            stream = InputStream(max_queue=4)
            total = 0

            def pump():
                nonlocal total
                for chunk in patterned_chunks(
                    name, big_size, chunk_size
                ):
                    if stalls and total >= big_size - chunk_size:
                        stall.wait()
                    stream.push(chunk)
                    total += len(chunk)
                stream.end()

            thread = threading.Thread(target=pump, daemon=True)
            thread.start()
            writer.add_stream(name, stream, big_size)
            thread.join()
        except Exception as exc:  # noqa: BLE001 - recorded for assertion
            errors.append(exc)

    def produce_small():
        stream = make_stream((b'small-payload',))
        start = time.monotonic()
        writer.add_stream('small.txt', stream, 13)
        small_elapsed.append(time.monotonic() - start)

    thread_a = threading.Thread(
        target=produce_big, args=('big-a.bin', True)
    )
    thread_b = threading.Thread(
        target=produce_big, args=('big-b.bin', False)
    )
    thread_a.start()
    thread_b.start()
    time.sleep(2)
    thread_small = threading.Thread(target=produce_small)
    thread_small.start()
    thread_small.join()
    stall.set()
    thread_a.join()
    thread_b.join()
    writer.close()

    assert not errors
    # The small member only has to get its receipt quickly; its position is
    # not asserted because, if the non-stalling big member finished first,
    # the small one legitimately lands behind it on the single volume.
    assert len(small_elapsed) == 1
    assert small_elapsed[0] < 2.0
    assert writer.stats['spool_bytes_max'] <= big_size + SMALL_SPOOL_LIMIT
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    assert peak - baseline <= 48 * MiB

    expected = {
        'big-a.bin': hash_patterned('big-a.bin', big_size, chunk_size),
        'big-b.bin': hash_patterned('big-b.bin', big_size, chunk_size),
        'small.txt': hashlib.sha256(b'small-payload').hexdigest(),
    }
    with file_reader(path) as archive:
        for entry in archive:
            digest = hashlib.sha256()
            received = 0
            for block in entry.get_blocks():
                digest.update(block)
                received += len(block)
            expected_size = 13 if entry.pathname == 'small.txt' \
                else big_size
            assert entry.size == expected_size
            assert received == expected_size
            assert digest.hexdigest() == expected[entry.pathname]


def test_big_member_limit_is_enforced():
    with spooling_writer(MemorySink()) as writer:
        with pytest.raises(ValueError):
            writer.add_stream('too-big', InputStream(), BIG_MEMBER_LIMIT + 1)


def test_live_spool_bound_under_stalled_big_and_small_load():
    big_size = 30 * MiB
    sink = MemorySink()
    writer = SpoolingArchiveWriter(sink)
    release = threading.Event()
    try:
        def produce_big():
            stream = InputStream()

            def pump():
                stream.push(b'B' * big_size)
                release.wait()
                stream.end()

            threading.Thread(target=pump, daemon=True).start()
            writer.add_stream('big', stream, big_size)

        big_thread = threading.Thread(target=produce_big)
        big_thread.start()
        time.sleep(0.4)

        def produce_small(index):
            stream = make_stream((b's' * MiB,))
            writer.add_stream(f'small-{index}', stream, MiB)

        small_threads = [
            threading.Thread(target=produce_small, args=(i,))
            for i in range(30)
        ]
        for thread in small_threads:
            thread.start()
        time.sleep(0.4)
        assert writer.stats['spool_bytes_max'] <= \
            big_size + SMALL_SPOOL_LIMIT

        release.set()
        for thread in small_threads:
            thread.join()
        big_thread.join()
    finally:
        writer.close()

    assert writer.stats['members_committed'] == 31
    assert writer.stats['spool_bytes_max'] <= \
        big_size + SMALL_SPOOL_LIMIT
    assert read_archive_bytes(sink.getvalue())['big'] == (
        big_size, b'B' * big_size
    )


def test_iterable_stream_adapter():
    sink = MemorySink()
    stream = iterable_stream(iter((b'one', b'two')))
    with spooling_writer(sink) as writer:
        receipt = writer.add_stream('iter', stream, 6)
    assert receipt.size == 6
    assert read_archive_bytes(sink.getvalue()) == {'iter': (6, b'onetwo')}
