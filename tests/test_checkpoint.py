# -*- coding: utf-8 -*-
from __future__ import division
from __future__ import print_function
from __future__ import absolute_import
from __future__ import unicode_literals

import csv
import io
import json

import pytest

from tabulator import Checkpoint
from tabulator import exceptions


# Helpers

class _Dialect(csv.excel):
    delimiter = ';'


DATA = (
    'id;title;qty\n'
    '1;"a title\nspanning two lines";10\n'
    '2;second;20\n'
    '3;"qty with\n;and quote";30\n'
    '4;fourth;40\n'
)


def _lines(text):
    stream = io.StringIO(text)
    lines = []
    number = 1
    while True:
        line = stream.readline()
        if line == '':
            break
        lines.append((number, line))
        number += 1
    return lines


def _checkpoint(text, header_rows=1):
    checkpoint = Checkpoint(dialect=_Dialect(), header_rows=header_rows)
    checkpoint.feed(_lines(text))
    checkpoint.parse()
    return checkpoint


# States and physical line spans

def test_checkpoint_separates_header_ready_and_seen():
    checkpoint = _checkpoint(DATA)
    assert checkpoint.headers == [['id', 'title', 'qty']]
    assert checkpoint.ready_records() == [1, 2, 3, 4]
    assert checkpoint.signed_records() == []
    assert checkpoint.seen_record() is None
    # One header plus four data records
    assert checkpoint.record_count == 5


def test_checkpoint_physical_lines_span_quoted_newlines():
    checkpoint = _checkpoint(DATA)
    assert checkpoint.physical_lines(1) == (2, 3)
    assert checkpoint.physical_lines(2) == (4, 4)
    assert checkpoint.physical_lines(3) == (5, 6)
    assert checkpoint.physical_lines(4) == (7, 7)


def test_checkpoint_claim_marks_records_signed():
    checkpoint = _checkpoint(DATA)
    claimed = checkpoint.claim(limit=1)
    assert claimed == [
        (1, ['1', 'a title\nspanning two lines', '10'], (2, 3)),
    ]
    assert checkpoint.signed_records() == [1]
    assert checkpoint.ready_records() == [2, 3, 4]


def test_checkpoint_keeps_dangling_record_as_seen_only():
    partial = ''.join(DATA.splitlines(keepends=True)[:5])
    checkpoint = Checkpoint(dialect=_Dialect(), header_rows=1)
    checkpoint.feed(_lines(partial))
    checkpoint.parse()
    # Entries 1 and 2 are complete; entry 3 only had its beginning read
    assert checkpoint.ready_records() == [1, 2]
    assert checkpoint.seen_record() == (3, [5])
    assert checkpoint.physical_lines(3) is None
    # The dangling physical line stays buffered, never dropped or re-read
    assert checkpoint.next_physical_line == 6
    assert [number for number, text in checkpoint.pending_physical_lines] == [5]


def test_checkpoint_resume_completes_the_seen_record():
    partial = ''.join(DATA.splitlines(keepends=True)[:5])
    checkpoint = Checkpoint(dialect=_Dialect(), header_rows=1)
    checkpoint.feed(_lines(partial))
    checkpoint.parse()
    checkpoint.claim(limit=1)

    snapshot = json.loads(json.dumps(checkpoint.to_dict()))
    resumed = Checkpoint.from_dict(snapshot)
    assert resumed.signed_records() == [1]
    assert resumed.seen_record() == (3, [5])

    # Only the never-read physical lines (6 and 7) are fed again
    next_line = resumed.next_physical_line
    new_lines = [
        (next_line + index, line)
        for index, line in enumerate(DATA.splitlines(keepends=True)[5:])
    ]
    resumed.feed(new_lines)
    resumed.parse()
    assert resumed.ready_records() == [2, 3, 4]
    assert resumed.seen_record() is None
    assert resumed.physical_lines(3) == (5, 6)
    assert resumed.physical_lines(4) == (7, 7)


def test_checkpoint_without_header_numbers_from_the_first_record():
    checkpoint = _checkpoint(DATA, header_rows=0)
    assert checkpoint.headers == []
    first = checkpoint.claim(limit=1)
    assert first[0][0] == 1
    assert first[0][2] == (1, 1)


def test_checkpoint_requires_a_trusted_dialect():
    checkpoint = Checkpoint()
    checkpoint.feed(_lines('a;b\n'))
    with pytest.raises(exceptions.DialectError):
        checkpoint.parse()
