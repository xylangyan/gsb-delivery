# -*- coding: utf-8 -*-
"""Byte scanner invariants: three lexical states, block boundaries, newlines."""

import pytest

from note_swap.scanner import ByteRecordScanner, iter_raw_records, decode_field
from note_swap.ports import compare_block_sizes


def scan_chunks(data: bytes, chunk_size: int):
    scanner = ByteRecordScanner()
    records = []
    for offset in range(0, len(data), chunk_size):
        records.extend(scanner.feed(data[offset : offset + chunk_size], base=offset))
    records.extend(scanner.finish())
    return records


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 64, 4096])
def test_scan_matches_one_shot_across_block_sizes(chunk_size):
    data = (
        b"id,note,note\r\n"
        b'a,"",x\r\n'
        b'b,plain,y\r\n'
        b'c,,z\r\n'
        b'd,short\r\n'
        b'e,"quote""ed\nmulti",tail\r\n'
        b'f,"split' + b'"' + b' at block",end\r\n'
        b"\n"
        b"g, ? ,keep\r\n"
    )
    chunked = scan_chunks(data, chunk_size)
    one_shot = scan_chunks(data, len(data))
    assert [(r.ordinal, r.raw, [(t.start, t.end, t.quoted) for t in r.tokens]) for r in chunked] == [
        (r.ordinal, r.raw, [(t.start, t.end, t.quoted) for t in r.tokens]) for r in one_shot
    ]


def test_three_states_have_distinct_lexical_spans():
    data = b"h,note,note\n" b'a,"",empty-slot\n' b"b,device,\n" b"c,short\n"
    records = scan_chunks(data, 3)
    header, row_clear, row_blank, row_short = records

    clear_note = row_clear.tokens[1]
    assert row_clear.token_bytes(clear_note) == b'""'
    assert clear_note.quoted is True
    assert decode_field(clear_note, row_clear, "utf-8") == ""

    blank_note = row_blank.tokens[2]
    assert row_blank.token_bytes(blank_note) == b""
    assert blank_note.quoted is False
    assert blank_note.start == blank_note.end

    assert len(row_short.tokens) == 2
    assert len(row_short.tokens) < 3


def test_real_newline_in_quoted_field_is_not_physical_missing():
    data = b'id,note,note\nr1,"line1\nline2",manual\n'
    records = scan_chunks(data, 1)
    assert len(records) == 2
    row = records[1]
    assert len(row.tokens) == 3
    note_token = row.tokens[1]
    raw = row.token_bytes(note_token)
    assert b"\n" in raw
    assert decode_field(note_token, row, "utf-8") == "line1\nline2"


def test_crlf_terminator_split_across_blocks():
    data = b"a,b\r\nc,d\r\n"
    records = scan_chunks(data, 3)
    assert [r.terminator for r in records] == [b"\r\n", b"\r\n"]
    assert [r.raw for r in records] == [b"a,b\r\n", b"c,d\r\n"]


def test_escaped_quote_pair_split_across_blocks():
    data = b'a,"he""llo",b\n'
    for chunk_size in (1, 2, 3, 4, 5):
        records = scan_chunks(data, chunk_size)
        token = records[0].tokens[1]
        assert decode_field(token, records[0], "utf-8") == 'he"llo'


def test_blank_lines_are_marked_and_do_not_create_fields():
    records = scan_chunks(b"a,b\n\nc,d\n", 2)
    blanks = [r for r in records if r.blank]
    assert len(blanks) == 1
    assert blanks[0].raw == b"\n"
    assert [r.raw for r in records if not r.blank] == [b"a,b\n", b"c,d\n"]


def test_unterminated_quote_is_recorded_as_defect_but_yields_record():
    data = b'a,"unterminated\nx'
    records = scan_chunks(data, 4)
    assert len(records) == 1
    assert any(d["kind"] == "unterminated_quoted_field" for d in records[0].defects)


def test_compare_block_sizes_on_file(tmp_path):
    path = tmp_path / "bigish.csv"
    payload = b"id,note,note\n" + b"".join(
        f"r{i},device-{i},zone-{i},manual-{i}\n".encode() for i in range(500)
    )
    path.write_bytes(payload)
    result = compare_block_sizes(str(path), block_sizes=(1, 7, 64, 4096))
    assert result["consistent"] is True
    assert result["mismatching_block_sizes"] == []
    assert set(result["record_counts"].values()) == {501}


def test_iter_raw_records_rejects_bad_block_size(tmp_path):
    path = tmp_path / "x.csv"
    path.write_bytes(b"a\n")
    with pytest.raises(ValueError):
        list(iter_raw_records(open(path, "rb"), block_size=0))
