# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import io

import pytest
from mock import Mock

from tabulator import Checkpoint
from tabulator import ForwardStream
from tabulator import Stream
from tabulator import exceptions
from tabulator.parsers.forward_csv import ForwardCSVParser


# Helpers

DATA = (
    'id;title;qty\n'
    '1;"a title\nspanning two lines";10\n'
    '2;second;20\n'
    '3;"qty with\n;and quote";30\n'
    '4;fourth;40\n'
)
LINES = DATA.splitlines(keepends=True)


class GuardedBytesIO(io.BytesIO):
    """BytesIO that fails if a read starts inside already consumed bytes."""

    def __init__(self, data):
        io.BytesIO.__init__(self, data)
        self.high_water = 0

    def read(self, n=-1):
        if self.tell() < self.high_water:
            raise AssertionError('A consumed physical line was re-read')
        chunk = io.BytesIO.read(self, n)
        self.high_water = max(self.high_water, self.tell())
        return chunk

    def append(self, data):
        if isinstance(data, str):
            data = data.encode('utf-8')
        position = self.tell()
        self.seek(0, io.SEEK_END)
        self.write(data)
        self.seek(position)


# Pause / resume

def test_forward_stream_pause_after_first_entry_then_resume():
    partial = ''.join(LINES[:5])  # sniff stops inside entry 3's quoted field

    with ForwardStream(io.BytesIO(partial.encode('utf-8')),
                       snif_bytes=len(partial)) as stream:
        assert stream.headers == ['id', 'title', 'qty']
        assert stream.dialect['delimiter'] == ';'
        assert stream.read_rows(limit=1) == [
            (1, ['1', 'a title\nspanning two lines', '10'], (2, 3)),
        ]
        # Entry 1 is signed; entry 2 is complete but unclaimed; entry 3 only
        # had its beginning read because the sniff cut inside its quoted field
        assert stream.signed_records() == [1]
        assert stream.checkpoint.ready_records() == [2]
        assert stream.seen_record() == (3, [5])
        snapshot = stream.snapshot()
        assert snapshot['nextPhysicalLine'] == 6

    with ForwardStream.resume(io.BytesIO(DATA.encode('utf-8')),
                              snapshot) as stream:
        assert stream.signed_records() == [1]
        assert stream.seen_record() == (3, [5])
        remaining = stream.read_rows()
        assert [(n, span) for n, _, span in remaining] == [
            (2, (4, 4)),
            (3, (5, 6)),
            (4, (7, 7)),
        ]
        assert stream.signed_records() == [1, 2, 3, 4]
        assert stream.seen_record() is None
        # Every logical entry maps back to its original physical lines
        assert stream.physical_lines(1) == (2, 3)
        assert stream.physical_lines(2) == (4, 4)
        assert stream.physical_lines(3) == (5, 6)
        assert stream.physical_lines(4) == (7, 7)


def test_forward_stream_resume_keeps_sniffing_material_without_rereading():
    source = GuardedBytesIO(''.join(LINES[:5]).encode('utf-8'))
    stream = ForwardStream(source).open()
    stream.read_rows(limit=1)
    snapshot = stream.snapshot()
    source.append(''.join(LINES[5:]))

    resumed = ForwardStream.resume(source, snapshot, reopened=False).open()
    assert resumed.signed_records() == [1]
    assert resumed.seen_record() == (3, [5])
    assert [(n, span) for n, _, span in resumed.read_rows()] == [
        (2, (4, 4)),
        (3, (5, 6)),
        (4, (7, 7)),
    ]
    resumed.close()


def test_forward_stream_resume_from_checkpoint_object():
    with ForwardStream(io.BytesIO(''.join(LINES[:5]).encode('utf-8'))) as stream:
        stream.read_rows(limit=1)
        checkpoint = Checkpoint.from_dict(stream.snapshot())

    with ForwardStream.resume(io.BytesIO(DATA.encode('utf-8')),
                              checkpoint) as stream:
        assert stream.signed_records() == [1]
        assert stream.read(limit=1) == [['2', 'second', '20']]
        assert stream.signed_records() == [1, 2]


def test_forward_stream_one_shot_read_returns_every_data_row():
    with ForwardStream(io.BytesIO(DATA.encode('utf-8'))) as stream:
        assert stream.read() == [
            ['1', 'a title\nspanning two lines', '10'],
            ['2', 'second', '20'],
            ['3', 'qty with\n;and quote', '30'],
            ['4', 'fourth', '40'],
        ]


# Dialect handling

def test_forward_stream_detects_comma_dialect():
    source = b'a,b\n1,2\n3,4\n'
    with ForwardStream(io.BytesIO(source)) as stream:
        assert stream.dialect['delimiter'] == ','
        assert stream.read_rows() == [
            (1, ['1', '2'], (2, 2)),
            (2, ['3', '4'], (3, 3)),
        ]


def test_forward_stream_rejects_short_sample_without_trusted_delimiter():
    with pytest.raises(exceptions.DialectError):
        ForwardStream(io.BytesIO(b'abc')).open()


def test_forward_stream_holds_when_dialects_give_different_columns():
    source = b'a;b,c;d\n1;2,3;4\n'
    with pytest.raises(exceptions.AmbiguousDialectError) as excinfo:
        ForwardStream(io.BytesIO(source)).open()
    assert excinfo.value.candidates == {',': 2, ';': 3}


def test_forward_stream_trusts_an_explicit_delimiter():
    source = b'a;b\n1;2\n'
    with ForwardStream(io.BytesIO(source), delimiter=';') as stream:
        assert stream.dialect['delimiter'] == ';'
        assert stream.read_rows() == [(1, ['1', '2'], (2, 2))]


# Sources and headers

def test_forward_stream_reads_a_local_file(tmp_path):
    path = tmp_path.joinpath('submission.csv')
    path.write_bytes(DATA.encode('utf-8'))
    with ForwardStream(str(path)) as stream:
        assert stream.headers == ['id', 'title', 'qty']
        assert stream.read_rows(limit=1) == [
            (1, ['1', 'a title\nspanning two lines', '10'], (2, 3)),
        ]


def test_forward_stream_without_header_rows_numbers_from_first_record():
    with ForwardStream(io.BytesIO(DATA.encode('utf-8')),
                       header_rows=0) as stream:
        assert stream.headers == []
        assert stream.read_rows(limit=1) == [
            (1, ['id', 'title', 'qty'], (1, 1)),
        ]


# Parser and Stream integration

def _text_stream():
    return io.TextIOWrapper(io.BytesIO(DATA.encode('utf-8')), 'utf-8')


def test_forward_csv_parser_extended_rows_keep_state_across_access():
    loader = Mock()
    loader.load = Mock(return_value=_text_stream())
    parser = ForwardCSVParser(loader, header_rows=1)
    parser.open('submission.csv')

    # Stream re-reads the property for each row; the iterator must persist
    first = next(parser.extended_rows)
    second = next(parser.extended_rows)
    assert first == (1, None, ['1', 'a title\nspanning two lines', '10'])
    assert second[0] == 2
    assert len(list(parser.extended_rows)) == 2
    parser.close()
    assert parser.closed


def test_forward_csv_parser_cannot_reset():
    loader = Mock()
    loader.load = Mock(return_value=_text_stream())
    parser = ForwardCSVParser(loader, header_rows=1)
    parser.open('submission.csv')
    with pytest.raises(exceptions.TabulatorException):
        parser.reset()
    parser.close()


def test_stream_uses_the_forward_csv_format():
    source = 'text://id;name\n1;a\n2;b\n'
    with Stream(source, format='fcsv', headers=1) as stream:
        assert stream.headers == ['id', 'name']
        assert stream.read(extended=True) == [
            (2, ['id', 'name'], ['1', 'a']),
            (3, ['id', 'name'], ['2', 'b']),
        ]
