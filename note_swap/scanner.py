# -*- coding: utf-8 -*-
"""Byte-accurate, block-streaming CSV scanner.

The scanner works on raw bytes with the Excel dialect (comma delimiter,
double-quote quoting, ``""`` escaping, CR/LF and CRLF terminators).  Keeping
the lexical layer on bytes gives exact absolute file offsets for every field
and makes the result independent of the read block size: a quote, an escaped
quote pair or a line terminator may sit on a block boundary without changing
the parsed records.

The scanner is the strict ("first") read port.  It never strips spaces after
a delimiter, so a bare field such as ``" ?"``... ``?`` with a leading space
keeps its exact original value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO, Iterator, List, Optional

COMMA = 0x2C
QUOTE = 0x22
CR = 0x0D
LF = 0x0A

MODE_FIELD_START = "field_start"
MODE_UNQUOTED = "unquoted"
MODE_QUOTED = "quoted"
MODE_QUOTE_CLOSED = "quote_closed"


@dataclass(frozen=True)
class Token:
    """One lexical CSV field.

    ``start``/``end`` are half-open absolute byte offsets in the source file
    covering the complete lexical token, including surrounding quote marks
    for quoted fields.  An empty unquoted slot has ``start == end``.
    """

    start: int
    end: int
    quoted: bool

    def bytes_from(self, record_raw: bytes, record_abs_start: int) -> bytes:
        lo = self.start - record_abs_start
        hi = self.end - record_abs_start
        return record_raw[lo:hi]


@dataclass
class RawRecord:
    ordinal: int
    abs_start: int
    raw: bytes
    tokens: List[Token] = field(default_factory=list)
    terminator: bytes = b""
    blank: bool = False
    defects: List[dict] = field(default_factory=list)

    def token_bytes(self, token: Token) -> bytes:
        return token.bytes_from(self.raw, self.abs_start)


class ByteRecordScanner:
    """Incremental state machine fed with arbitrary byte blocks."""

    def __init__(self, delimiter: int = COMMA, quotechar: int = QUOTE):
        self.delimiter = delimiter
        self.quotechar = quotechar
        self._records: List[RawRecord] = []
        self.ordinal = 0
        self.file_pos = 0
        self._reset_record(0)

    def _reset_record(self, abs_start: int) -> None:
        self.rec_abs_start = abs_start
        self.rec_buf = bytearray()
        self.tokens: List[Token] = []
        self.record_defects: List[dict] = []
        self.fld_start = abs_start
        self.fld_quoted = False
        self.mode = MODE_FIELD_START
        self.cr_pos: Optional[int] = None
        self.cr_pending = False
        self.escape_pending = False

    def feed(self, block: bytes, base: Optional[int] = None) -> List[RawRecord]:
        if base is None:
            base = self.file_pos
        index = 0
        length = len(block)
        while index < length:
            pos = base + index
            byte = block[index]

            if self.cr_pending:
                if byte == LF:
                    self.rec_buf.append(byte)
                    self._finish_record(terminator=b"\r\n", cr_end=pos + 1)
                    index += 1
                    continue
                self._finish_record(terminator=b"\r", cr_end=self.cr_pos + 1)
                self._reset_record(pos)
                continue

            if self.escape_pending:
                if byte == self.quotechar:
                    self.rec_buf.append(byte)
                    self.mode = MODE_QUOTED
                    self.escape_pending = False
                    index += 1
                    continue
                self.mode = MODE_QUOTE_CLOSED
                self.escape_pending = False
                # Reprocess this byte as the character after the closing quote.
                continue

            self.rec_buf.append(byte)

            if self.mode == MODE_QUOTED:
                if byte == self.quotechar:
                    if index + 1 < length:
                        nxt = block[index + 1]
                        if nxt == self.quotechar:
                            self.rec_buf.append(nxt)
                            index += 2
                            continue
                        self.mode = MODE_QUOTE_CLOSED
                        index += 1
                        continue
                    self.escape_pending = True
                    index += 1
                    continue
                index += 1
                continue

            if byte == self.quotechar and self.mode == MODE_FIELD_START:
                self.mode = MODE_QUOTED
                self.fld_quoted = True
                index += 1
                continue

            if byte == self.delimiter and self.mode in (
                MODE_FIELD_START,
                MODE_UNQUOTED,
                MODE_QUOTE_CLOSED,
            ):
                self._close_field(end=pos)
                self.fld_start = pos + 1
                self.fld_quoted = False
                self.mode = MODE_FIELD_START
                index += 1
                continue

            if byte == CR and self.mode in (
                MODE_FIELD_START,
                MODE_UNQUOTED,
                MODE_QUOTE_CLOSED,
            ):
                self._close_field(end=pos)
                self.cr_pending = True
                self.cr_pos = pos
                index += 1
                continue

            if byte == LF and self.mode in (
                MODE_FIELD_START,
                MODE_UNQUOTED,
                MODE_QUOTE_CLOSED,
            ):
                self._close_field(end=pos)
                self._finish_record(terminator=b"\n", cr_end=pos + 1)
                index += 1
                continue

            if byte == self.quotechar and self.mode == MODE_UNQUOTED:
                self.record_defects.append(
                    {
                        "kind": "unexpected_quote_in_unquoted_field",
                        "offset": pos,
                        "length": 1,
                        "bytes": bytes([byte]).hex(),
                    }
                )
                index += 1
                continue

            if self.mode == MODE_QUOTE_CLOSED:
                self.record_defects.append(
                    {
                        "kind": "extra_chars_after_closing_quote",
                        "offset": pos,
                        "length": 1,
                        "bytes": bytes([byte]).hex(),
                    }
                )
                self.mode = MODE_UNQUOTED
                index += 1
                continue

            self.mode = MODE_UNQUOTED
            index += 1

        self.file_pos = base + length
        produced = self._records
        self._records = []
        return produced

    def finish(self) -> List[RawRecord]:
        if self.cr_pending:
            self._finish_record(terminator=b"\r", cr_end=self.cr_pos + 1)
        elif self.mode == MODE_QUOTED:
            self.record_defects.append(
                {
                    "kind": "unterminated_quoted_field",
                    "offset": self.fld_start,
                    "length": self.file_pos - self.fld_start,
                    "bytes": bytes(self.rec_buf[self.fld_start - self.rec_abs_start :]).hex(),
                }
            )
            self._close_field(end=self.file_pos)
            self._finish_record(terminator=b"", cr_end=self.file_pos)
        elif self.rec_buf:
            self._close_field(end=self.file_pos)
            self._finish_record(terminator=b"", cr_end=self.file_pos)
        produced = self._records
        self._records = []
        return produced

    def _close_field(self, end: int) -> None:
        self.tokens.append(
            Token(start=self.fld_start, end=end, quoted=self.fld_quoted)
        )

    def _finish_record(self, terminator: bytes, cr_end: int) -> None:
        raw = bytes(self.rec_buf)
        is_blank = terminator in (b"\n", b"\r", b"\r\n") and not raw.strip(
            b"\r\n"
        )
        record = RawRecord(
            ordinal=self.ordinal,
            abs_start=self.rec_abs_start,
            raw=raw,
            tokens=list(self.tokens),
            terminator=terminator,
            blank=is_blank,
            defects=list(self.record_defects),
        )
        self.ordinal += 1
        self._records.append(record)
        self._reset_record(cr_end)


def iter_raw_records(
    fileobj: BinaryIO, block_size: int = 65536, scanner: Optional[ByteRecordScanner] = None
) -> Iterator[RawRecord]:
    """Yield records from a binary file object using fixed-size blocks."""
    if block_size < 1:
        raise ValueError("block_size must be >= 1")
    state = scanner or ByteRecordScanner()
    while True:
        block = fileobj.read(block_size)
        if not block:
            break
        for record in state.feed(block):
            yield record
    for record in state.finish():
        yield record


def scan_file(
    path: str, block_size: int = 65536, encoding: str = "utf-8"
) -> List[RawRecord]:
    """Convenience scan that materializes all records (tests/small files)."""
    with open(path, "rb") as handle:
        return list(iter_raw_records(handle, block_size))


def decode_field(token: Token, record: RawRecord, encoding: str, errors: str = "replace") -> str:
    """Decode a token's lexical bytes.

    For quoted fields the surrounding quotes are removed and ``""`` is
    unescaped to one quote, matching the standard CSV parsed value.
    """
    raw = record.token_bytes(token)
    if token.quoted and len(raw) >= 2 and raw[:1] == b'"' and raw[-1:] == b'"':
        interior = raw[1:-1].replace(b'""', b'"')
        return interior.decode(encoding, errors=errors)
    return raw.decode(encoding, errors=errors)


def raw_value(token: Token, record: RawRecord, encoding: str, errors: str = "replace") -> str:
    """Decode the exact field bytes without CSV quote unescaping."""
    return record.token_bytes(token).decode(encoding, errors=errors)
