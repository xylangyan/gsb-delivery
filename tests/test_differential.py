# -*- coding: utf-8 -*-
"""Differential checks: the byte scanner must agree with stdlib csv on
well-formed documents containing delimiters, doubled quotes, real newlines,
CRLF, spaces and non-ASCII bytes, at every chunk size."""

import csv
import io
import random

import pytest

from note_swap.scanner import ByteRecordScanner, decode_field


def scan_parsed(data: bytes, chunk_size: int, encoding: str):
    scanner = ByteRecordScanner()
    records = []
    for offset in range(0, len(data), chunk_size):
        records.extend(scanner.feed(data[offset : offset + chunk_size], base=offset))
    records.extend(scanner.finish())
    parsed = []
    for record in records:
        if record.blank:
            continue
        parsed.append([decode_field(token, record, encoding) for token in record.tokens])
    return parsed


def stdlib_parsed(data: bytes, encoding: str):
    text_stream = io.TextIOWrapper(io.BytesIO(data), encoding=encoding, newline="")
    return [row for row in csv.reader(text_stream) if row]


FIELD_ALPHABET = [
    "plain", "?", " ?", "  two spaces", "", " ", "a,b", 'say "hi"', 'q""x',
    "line1\nline2", "cr\rinside", "tab\there", "设备备注", "café", "naïve",
    '"quoted-like"', "尾空格 ",
]


def build_document(seed: int, encoding: str, terminator: bytes) -> bytes:
    rng = random.Random(seed)
    buffer = io.StringIO(newline="")
    writer = csv.writer(
        buffer, delimiter=",", quotechar='"', quoting=csv.QUOTE_MINIMAL,
        lineterminator=terminator.decode("ascii"),
    )
    header = ["id", "note", "area", "note"]
    writer.writerow(header)
    for row_index in range(120):
        row = [f"row-{row_index}"]
        for column in range(3):
            if rng.random() < 0.35:
                value = rng.choice(FIELD_ALPHABET)
            else:
                value = f"v{row_index}-{column}-{rng.randrange(10**6)}"
            if encoding == "latin-1":
                value = value.encode("latin-1", errors="replace").decode("latin-1")
            row.append(value)
        writer.writerow(row)
    return buffer.getvalue().encode(encoding, errors="replace")


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 31, 4096])
@pytest.mark.parametrize("encoding,terminator", [("utf-8", b"\n"), ("utf-8", b"\r\n"), ("latin-1", b"\n")])
def test_scanner_matches_stdlib_csv(seed, chunk_size, encoding, terminator):
    data = build_document(seed, encoding, terminator)
    expected = stdlib_parsed(data, encoding)
    actual = scan_parsed(data, chunk_size, encoding)
    assert actual == expected


def test_marker_space_semantics_differ_between_ports_but_raw_is_authority():
    data = b"id,note,note\nr1,? , ?\n"
    records = scan_parsed(data, 1, "utf-8")
    assert records[1] == ["r1", "? ", " ?"]
    standard = stdlib_parsed(data, "utf-8")
    assert standard[1] == ["r1", "? ", " ?"]
    skipped = [row for row in csv.reader(io.StringIO("id,note,note\nr1,? , ?\n"), skipinitialspace=True)]
    assert skipped[1] == ["r1", "? ", "?"]
