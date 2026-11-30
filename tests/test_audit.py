"""Tests for offline byte-level record reconciliation."""

import io
from collections import OrderedDict

import pytest

from fixwidth import audit_records, AuditResult
from fixwidth.fixwidth import parse_lines

THREE_BYTE = [
    (-1, 'str', 'padding'),
    (2, 'int', 'row_id'),
]


def ranges(result):
    return {r.expected: r.possible_ranges for r in result}


def test_lf_can_separate_or_start_the_next_record():
    """A local 22 is not enough; only the separator leads on to 23."""

    result = audit_records(
        b'X01\n222Z23', THREE_BYTE, 0, 10, ['01', '22', '23']
    )

    assert result.ok
    assert result.reading_count == 1
    assert ranges(result) == {
        '01': ((0, 3),),
        '22': ((4, 7),),
        '23': ((7, 10),),
    }
    assert all(record.accepted for record in result)
    assert result.suspicious == ()


def test_approved_skip_segment_leaves_two_real_ranges():
    """Skipping either three-byte piece reads 24, so neither is posted."""

    result = audit_records(
        b'X24Y24', THREE_BYTE, 0, 6, ['24'], skips=[(0, 3), (3, 6)]
    )

    assert result.ok
    assert result.reading_count == 2
    assert [record.expected for record in result] == ['24']

    record = result.records[0]
    assert record.suspicious
    assert not record.accepted
    assert record.possible_ranges == ((0, 3), (3, 6))
    assert record.record_id == 24
    assert result.accepted == ()
    assert result.suspicious == (record,)


def test_crlf_split_across_two_chunks():
    """Chunks are joined, so a real CRLF split in two is still one break."""

    result = audit_records(
        [b'X01\r', b'\nX02\r\n'], THREE_BYTE, 0, 10, ['01', '02']
    )

    assert result.ok
    assert result.reading_count == 1
    assert ranges(result) == {'01': ((0, 3),), '02': ((5, 8),)}


def test_final_record_without_a_line_break():
    """A valid record may end exactly at the approved end offset."""

    result = audit_records(b'X01\nX02', THREE_BYTE, 0, 7, ['01', '02'])

    assert result.ok
    assert ranges(result) == {'01': ((0, 3),), '02': ((4, 7),)}


def test_unexplained_ledger_number_blocks_the_reading():
    """Failure names the first expected number that cannot be matched."""

    result = audit_records(
        b'X01\n222Z23', THREE_BYTE, 0, 10, ['01', '22', '99']
    )

    assert not result.ok
    assert not result
    assert result.failure.reason == 'expected_record'
    assert result.failure.ledger_index == 2
    assert result.failure.expected == '99'
    assert '99' in result.failure.message


def test_partial_skip_segment_blocks_the_reading():
    """An approved skip must be consumed whole, not from its middle."""

    result = audit_records(
        b'X01\n222Z23', THREE_BYTE, 0, 10, ['01', '23'], skips=[(3, 4)]
    )

    assert not result.ok
    assert result.failure.reason == 'expected_record'
    assert result.failure.expected == '23'
    assert result.failure.skip_segment == (3, 4)


def test_bytes_outside_records_are_rejected():
    """Other raw bytes must be explained by records or approved skips."""

    result = audit_records(b'X01\nZ', THREE_BYTE, 0, 5, ['01'])

    assert not result.ok
    assert result.failure.reason == 'unexplained_bytes'


def test_each_ambiguity_is_reported_without_expanding_combinations():
    """Many local ambiguities stay polynomial and still list real ranges."""

    data = b'X24Y24' + b'X24Y24'
    result = audit_records(
        data, THREE_BYTE, 0, len(data), ['24', '24'],
        skips=[(0, 3), (3, 6), (6, 9), (9, 12)],
    )

    assert result.ok
    # There are six real readings, but only four states per ledger position.
    assert result.reading_count == 6
    assert len(result.records) == 2
    assert all(record.suspicious for record in result)
    assert 0 <= result.records[0].possible_ranges[0][0] < 6
    assert result.records[0].possible_ranges[0][1] <= 9
    assert all(3 <= start < end <= 12
               for start, end in result.records[1].possible_ranges)


def test_matching_range_but_different_fields_is_not_posted():
    """A record is posted only when its range and field values agree."""

    layout = [(-1, 'str', 'padding'), (2, 'int', 'row_id')]
    data = b'X24Y24'
    result = audit_records(
        data, layout, 0, 6, ['24'], skips=[(0, 3)],
        encoding='ascii',
    )

    assert result.ok
    assert result.records[0].possible_ranges == ((3, 6),)


def test_a_record_readable_in_two_places_is_suspicious():
    """Two distinct ranges with identical values still need review."""

    layout = [(-1, 'str', 'padding'), (2, 'int', 'row_id')]
    result = audit_records(
        b'X24Y24', layout, 0, 6, ['24'], skips=[(0, 3), (3, 6)]
    )

    assert result.records[0].possible_ranges == ((0, 3), (3, 6))
    assert result.records[0].fields == OrderedDict([('row_id', 24)])


def test_newline_inside_a_skipped_field_is_record_data():
    """A newline in a negative-width field does not end the record."""

    layout = [(2, 'str', 'prefix'), (-1, 'str', 'gap'), (2, 'int', 'row_id')]
    data = b'AA\n55'
    result = audit_records(data, layout, 0, 5, ['55'])

    assert result.ok
    assert result.records[0].possible_ranges == ((0, 5),)
    assert result.records[0].fields == OrderedDict([('prefix', 'AA'), ('row_id', 55)])


def test_field_values_are_converted_with_the_layout():
    """Non-ID fields are converted just like the line-oriented parser."""

    layout = [(2, 'int', 'row_id'), (5, 'str', 'name')]
    result = audit_records(b'01Bob  \n02Susan', layout, 0, 15, ['01', '02'])

    assert result.ok
    assert result.accepted[0].fields == OrderedDict([
        ('row_id', 1), ('name', 'Bob')
    ])
    assert result.accepted[1].fields == OrderedDict([
        ('row_id', 2), ('name', 'Susan')
    ])


def test_line_oriented_parsing_is_unchanged():
    """The existing physical-line reader keeps its old behaviour."""

    layout = [(2, 'int', 'row_id'), (5, 'str', 'name')]
    rows = parse_lines(io.BytesIO(b'01Bob  \n02Susan\n03Amy  '), layout)

    assert next(rows) == OrderedDict([('row_id', 1), ('name', 'Bob')])
    assert next(rows) == OrderedDict([('row_id', 2), ('name', 'Susan')])
    assert next(rows) == OrderedDict([('row_id', 3), ('name', 'Amy')])


def test_candidate_must_be_reachable_from_the_window_start():
    """A readable record that cannot be reached is not a real range."""

    result = audit_records(
        b'X24X24', THREE_BYTE, 0, 6, ['24'], skips=[(3, 6)]
    )

    assert result.ok
    assert result.reading_count == 1
    assert result.records[0].possible_ranges == ((0, 3),)


def test_audit_matches_line_parser_on_regular_layout():
    """A regular file with one LF per record audits identically."""

    from fixwidth.fixwidth import read_file_format

    _, spec = read_file_format('example/data.layout')
    data = b'100001CEO            15000.00   1995-08-23\n' \
           b'100002Programmer      8500.00   2002-11-10\n'

    result = audit_records(data, spec, 0, len(data), ['100001', '100002'])

    assert result.ok
    assert result.reading_count == 1
    assert result.accepted[0].fields['employee_id'] == 100001
    assert result.accepted[0].fields['job_title'] == 'CEO'
    assert result.accepted[1].byte_range == (43, 85)


def test_layout_file_and_binary_stream_inputs(tmp_path):
    """A layout path and a binary stream are accepted directly."""

    layout_path = tmp_path / 'layout.txt'
    layout_path.write_text(
        'rows\n-1\tstr\tpadding\n2\tint\trow_id\n'
    )

    result = audit_records(
        io.BytesIO(b'X01\nX02'), str(layout_path), 0, 7, [1, 2]
    )

    assert result.ok
    assert ranges(result)[1] == ((0, 3),)


def test_bad_offsets_are_rejected():
    """Approved bounds must be non-negative, ordered, and inside the data."""

    with pytest.raises(ValueError):
        audit_records(b'X01', THREE_BYTE, 3, 0, ['01'])
    with pytest.raises(ValueError):
        audit_records(b'X01', THREE_BYTE, 0, 4, ['01'])
    with pytest.raises(ValueError):
        audit_records(b'X01', THREE_BYTE, -1, 3, ['01'])


def test_result_exposes_plain_dictionary():
    """Results convert to plain dictionaries for reporting."""

    result = audit_records(b'X01', THREE_BYTE, 0, 3, ['01'])
    payload = result.to_dict()

    assert isinstance(result, AuditResult)
    assert payload['ok'] is True
    assert payload['accepted'][0]['record_id'] == 1
    assert payload['accepted'][0]['range'] == (0, 3)


def test_input_aliases_and_alternate_argument_order():
    """Offsets, ledgers, and skips accept the documented aliases."""

    data = b'X01\n222Z23'
    expected = ['01', '22', '23']

    assert audit_records(
        data, THREE_BYTE, start_offset=0, end_offset=10,
        expected_ids=expected
    ).ok
    assert audit_records(
        data, THREE_BYTE, bounds=(0, 10), records=expected
    ).ok
    assert audit_records(data, THREE_BYTE, expected, 0, 10).ok

    result = audit_records(
        b'X24Y24', THREE_BYTE, 0, 6, ['24'],
        skip_ranges=[slice(0, 3), slice(3, 6)],
    )
    assert result.suspicious_ranges[0] == ((0, 3), (3, 6))


def test_failure_aliases_expose_the_blocking_item():
    """Failure aliases make the blocking ID or skip easy to consume."""

    result = audit_records(
        b'X01\n222Z23', THREE_BYTE, 0, 10, ['01', '22', '99']
    )

    assert result.blocked_record == '99'
    assert result.blocked_id == '99'
    assert result.blocking_record == '99'
    assert result.blocked_skip is None

    blocked = audit_records(
        b'X01\n222Z23', THREE_BYTE, 0, 10, ['01', '23'], skips=[(3, 4)]
    )
    assert blocked.blocked_skip == (3, 4)
    assert blocked.blocked_segment == (3, 4)


def test_audit_file_and_cli(tmp_path, capsys):
    """The audit works from a path and from the CLI subcommand."""

    from fixwidth.__main__ import cli

    layout_path = tmp_path / 'layout.txt'
    layout_path.write_text('rows\n-1\tstr\tpadding\n2\tint\trow_id\n')
    data_path = tmp_path / 'data.bin'
    data_path.write_bytes(b'X24Y24')

    assert audit_records(
        data_path, str(layout_path), 0, 6, ['24'], skips=[(0, 3), (3, 6)]
    ).ok

    exit_code = cli([
        'audit', str(layout_path), str(data_path),
        '--start', '0', '--end', '6', '--expected', '24',
        '--skip', '0:3', '--skip', '3:6',
    ])
    output = capsys.readouterr().out

    assert exit_code == 0
    assert '"reading_count": 2' in output
    assert '"possible_ranges"' in output

