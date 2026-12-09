"""Joint correction of a single CSV file for two parties that parse it with different dialects.

Two parties keep their books in the *same* CSV file, but their historical readers disagree on the
dialect (delimiter, quote character, escape character, ...).  A newline or a quote that one party
treats as data inside a quoted cell may be a record boundary or a field boundary for the other, so
the "same" physical byte can live in a different logical cell for each side.

An approval grants each party a set of logical cells (row/column coordinates *in that party's own
parse*) together with the new values those cells must take.  The union of both parties' approved
cell spans defines the editable region of the file.  This module produces a **single** corrected
file such that:

* re-opening the corrected file with party A's dialect yields exactly A's approved values at A's
  approved cells, and likewise for party B -- each side sees its own signed values;
* for each party, every record/field coordinate outside the approved region still lines up and
  every cell outside the region is unchanged, so the only changes either side can observe are
  the jointly approved ones;
* every byte outside the approved region -- original data, delimiters and line endings -- is
  preserved exactly and can be audited back against the original file;
* when several corrected files satisfy both parties, the one that modifies the fewest bytes is
  chosen.

If no single file can satisfy both approvals, a :class:`ConflictError` is raised carrying a JSON
report with the smallest conflicting byte range and the original-cell evidence that explains each
side's view of it.

Verification re-parses both files as a stream: a 256 MiB ledger with a handful of corrections is
checked without ever loading the whole file into memory (a few MiB of working buffers at most).

The module can be used as a library or via ``python -m graphtage.csvfix``::

    python -m graphtage.csvfix apply  --original in.csv --output out.csv \
        --party-a party_a.json --party-b party_b.json
    python -m graphtage.csvfix verify --original in.csv --corrected out.csv \
        --party-a party_a.json --party-b party_b.json

A party specification is JSON of the form::

    {
      "dialect": {"delimiter": ",", "quotechar": "\"", "escapechar": null,
                  "doublequote": true, "skipinitialspace": false, "strict": false,
                  "encoding": "utf-8"},
      "edits": [{"row": 12, "col": 3, "value": "approved new value",
                 "old": "optional signed previous value"}]
    }

Row and column indices are zero-based over the records/fields produced by that party's dialect
(empty records produced by blank lines count as rows).  ``apply`` exits 0 on success and 2 when
the approvals conflict; ``verify`` exits 0 when the corrected file checks out and 1 otherwise.
"""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

DEFAULT_CHUNK_SIZE = 1 << 20
# Fields larger than this are streamed out of the parser in chunks instead of a single event.
_SPILL_THRESHOLD = 1 << 20

# Parser states
_ST_START = 0          # at the start of a field (record start or right after a delimiter)
_ST_UNQUOTED = 1       # inside an unquoted field
_ST_QUOTED = 2         # inside a quoted field
_ST_QUOTE_IN_QUOTED = 3  # just saw a quote char inside a quoted field
_ST_ESC_UNQUOTED = 4   # just saw the escape char inside an unquoted field
_ST_ESC_QUOTED = 5     # just saw the escape char inside a quoted field

# Event tags
_EV_FIELD_BEGIN = 0  # (0, row, col, start): a field started spilling its value in chunks
_EV_DATA = 1         # (1, chunk): spilled value bytes of the current field
_EV_FIELD_END = 2    # (2, end): end of a spilled field
_EV_RECORD = 3       # (3, term_start, term_end): a record terminator was consumed
_EV_FIELD = 4        # (4, row, col, start, end, value): a complete field
_EV_CHECKPOINT = 5   # (5, state, row, col): parser state snapshot at a requested position


class CSVDialectError(Exception):
    """Raised when a strict dialect encounters malformed CSV."""


class ConflictError(Exception):
    """Raised when no single corrected file can satisfy both parties' approvals.

    The ``report`` attribute is a JSON-serializable dict describing the smallest conflicting
    byte range together with the original-cell evidence for each party.
    """

    def __init__(self, report: dict):
        super().__init__(report.get('reason', 'the approvals cannot be jointly satisfied'))
        self.report = report


@dataclass(frozen=True)
class Dialect:
    """How one party reads the CSV file."""
    delimiter: str = ','
    quotechar: str | None = '"'
    escapechar: str | None = None
    doublequote: bool = True
    skipinitialspace: bool = False
    strict: bool = False
    encoding: str = 'utf-8'

    @classmethod
    def from_spec(cls, spec: dict | str | None) -> 'Dialect':
        """Builds a dialect from a JSON spec dict, a :mod:`csv` dialect name, or the default."""
        if spec is None:
            return cls()
        if isinstance(spec, str):
            spec = {'name': spec}
        spec = dict(spec)
        if 'name' in spec:
            d = csv.get_dialect(spec['name'])
            return cls(
                delimiter=d.delimiter,
                quotechar=d.quotechar if d.quoting != csv.QUOTE_NONE else None,
                escapechar=d.escapechar,
                doublequote=d.doublequote,
                skipinitialspace=d.skipinitialspace,
                strict=d.strict,
                encoding=spec.get('encoding', 'utf-8'),
            )
        quoting = spec.get('quoting')
        quotechar = spec.get('quotechar', '"')
        if quoting in (csv.QUOTE_NONE, 'none', 'QUOTE_NONE'):
            quotechar = None
        return cls(
            delimiter=spec.get('delimiter', ','),
            quotechar=quotechar,
            escapechar=spec.get('escapechar'),
            doublequote=spec.get('doublequote', True),
            skipinitialspace=spec.get('skipinitialspace', False),
            strict=spec.get('strict', False),
            encoding=spec.get('encoding', 'utf-8'),
        )

    def to_spec(self) -> dict:
        """Returns a JSON-serializable description of this dialect."""
        return {
            'delimiter': self.delimiter,
            'quotechar': self.quotechar,
            'escapechar': self.escapechar,
            'doublequote': self.doublequote,
            'skipinitialspace': self.skipinitialspace,
            'strict': self.strict,
            'encoding': self.encoding,
        }

    def csv_kwargs(self) -> dict:
        """Keyword arguments reproducing this dialect for :func:`csv.reader` (single-char specials)."""
        kwargs = {
            'delimiter': self.delimiter,
            'doublequote': self.doublequote,
            'skipinitialspace': self.skipinitialspace,
            'strict': self.strict,
        }
        if self.quotechar is None:
            kwargs['quoting'] = csv.QUOTE_NONE
        else:
            kwargs['quotechar'] = self.quotechar
        if self.escapechar is not None:
            kwargs['escapechar'] = self.escapechar
        return kwargs


@dataclass(frozen=True)
class CellEdit:
    """One approved change: the cell at ``row``/``col`` must become ``value``.

    ``old``, when given, is the value the approver signed off on; verification fails if the
    original file does not contain it at that cell.
    """
    row: int
    col: int
    value: str
    old: str | None = None

    @classmethod
    def from_spec(cls, spec: dict) -> 'CellEdit':
        return cls(row=int(spec['row']), col=int(spec['col']), value=str(spec['value']),
                   old=spec.get('old'))


@dataclass(frozen=True)
class PartySpec:
    """One party's dialect plus the edits approved for that party."""
    dialect: Dialect
    edits: tuple[CellEdit, ...] = ()

    @classmethod
    def from_spec(cls, spec: dict) -> 'PartySpec':
        return cls(
            dialect=Dialect.from_spec(spec.get('dialect')),
            edits=tuple(CellEdit.from_spec(e) for e in spec.get('edits', ())),
        )


class Field(NamedTuple):
    """A parsed field: logical position, physical byte span, and unescaped value bytes."""
    row: int
    col: int
    start: int
    end: int
    value: bytes


@dataclass(frozen=True)
class Replacement:
    """Replaces the original bytes in ``[start, end)`` with ``data``."""
    start: int
    end: int
    data: bytes


@dataclass
class CorrectionPlan:
    """The byte replacements that produce the jointly corrected file."""
    replacements: list[Replacement] = field(default_factory=list)
    changed_bytes: int = 0


class _ChunkBuffer:
    """A bounded-memory sliding window over a binary stream."""
    __slots__ = ('_chunk_size', '_fileobj', 'base', 'buf', 'eof', 'idx')

    def __init__(self, fileobj, chunk_size: int):
        self._fileobj = fileobj
        self._chunk_size = max(chunk_size, 16)
        self.buf = bytearray()
        self.idx = 0
        self.base = 0
        self.eof = False

    def fill(self, need: int = 1) -> int:
        """Ensures at least ``need`` unconsumed bytes are buffered, or EOF is reached."""
        while not self.eof and len(self.buf) - self.idx < need:
            if self.idx:
                del self.buf[:self.idx]
                self.base += self.idx
                self.idx = 0
            chunk = self._fileobj.read(self._chunk_size)
            if chunk:
                self.buf += chunk
            else:
                self.eof = True
        return len(self.buf) - self.idx

    def tell(self) -> int:
        return self.base + self.idx


def _utf8_char_len(lead: int) -> int:
    if lead < 0x80:
        return 1
    if lead < 0xC0:
        return 1
    if lead < 0xE0:
        return 2
    if lead < 0xF0:
        return 3
    if lead < 0xF8:
        return 4
    return 1


def _parse_events(fileobj, dialect: Dialect, chunk_size: int = DEFAULT_CHUNK_SIZE,
                  state_sink: list | None = None, stop_at=None,
                  resume: tuple[int, int, int] | None = None,
                  final_checkpoint: bool = False) -> Iterator[tuple]:
    """Streams parse events for ``fileobj`` under ``dialect``, tracking byte positions.

    Events are ``_EV_FIELD`` (complete field with value), ``_EV_FIELD_BEGIN``/``_EV_DATA``/
    ``_EV_FIELD_END`` (a field whose value exceeded the spill threshold, delivered in chunks),
    ``_EV_RECORD`` (a record terminator), and ``_EV_CHECKPOINT`` (a parser state snapshot).

    Args:
        state_sink: if given, the parser's final state is appended to it.
        stop_at: a byte offset or sorted collection of offsets; parsing stops after the last
            one, emitting a checkpoint at each.
        resume: optional ``(state, row, col)`` to start parsing mid-stream, used to check how
            replacement bytes parse in the context of a dialect at a segment boundary.
        final_checkpoint: if given, parsing ends with a checkpoint event instead of the
            synthetic end-of-data field/record finalization.
    """
    encoding = dialect.encoding
    delim = dialect.delimiter.encode(encoding)
    quote = dialect.quotechar.encode(encoding) if dialect.quotechar is not None else None
    escape = dialect.escapechar.encode(encoding) if dialect.escapechar is not None else None
    if not delim:
        raise ValueError('delimiter must not be empty')
    if quote is not None and not quote:
        raise ValueError('quotechar must not be empty')
    if escape is not None and not escape:
        raise ValueError('escapechar must not be empty')
    utf8 = encoding.lower().replace('-', '').replace('_', '') in ('utf8', 'utf')
    max_special = max(len(delim), len(quote) if quote else 1, len(escape) if escape else 1, 2)

    unquoted_pat = re.compile(b'|'.join(
        [re.escape(delim)] + ([re.escape(escape)] if escape else []) + [b'\r\n', b'\r', b'\n']
    ))
    quoted_parts = ([re.escape(quote)] if quote else []) + ([re.escape(escape)] if escape else [])
    quoted_pat = re.compile(b'|'.join(quoted_parts)) if quoted_parts else None

    cb = _ChunkBuffer(fileobj, chunk_size)
    state = _ST_START
    row = 0
    col = 0
    if resume is not None:
        state, row, col = resume
    field_start = 0
    value = bytearray()
    spilled = False
    skipped_space = False
    if stop_at is None:
        stop_list: list[int] = []
    elif isinstance(stop_at, int):
        stop_list = [stop_at]
    else:
        stop_list = sorted(stop_at)
    stop_idx = 0

    while True:
        if cb.idx >= len(cb.buf):
            cb.fill(1)
        if not spilled and len(value) > _SPILL_THRESHOLD:
            yield (_EV_FIELD_BEGIN, row, col, field_start)
            yield (_EV_DATA, bytes(value))
            value = bytearray()
            spilled = True
        if stop_list:
            while stop_idx < len(stop_list) and cb.tell() >= stop_list[stop_idx]:
                if state in (_ST_UNQUOTED, _ST_QUOTE_IN_QUOTED):
                    pos = cb.tell()
                    if spilled:
                        if value:
                            yield (_EV_DATA, bytes(value))
                        yield (_EV_FIELD_END, pos)
                    else:
                        yield (_EV_FIELD, row, col, field_start, pos, bytes(value))
                yield (_EV_CHECKPOINT, state, row, col)
                stop_idx += 1
            if stop_idx >= len(stop_list):
                return
        if cb.idx >= len(cb.buf):
            if final_checkpoint:
                if state in (_ST_UNQUOTED, _ST_QUOTE_IN_QUOTED):
                    pos = cb.tell()
                    if spilled:
                        if value:
                            yield (_EV_DATA, bytes(value))
                        yield (_EV_FIELD_END, pos)
                    else:
                        yield (_EV_FIELD, row, col, field_start, pos, bytes(value))
                yield (_EV_CHECKPOINT, state, row, col)
                if state_sink is not None:
                    state_sink.append(state)
                return
            # End of file: finish any pending field/record the way CPython's csv reader does.
            if state == _ST_START:
                if col > 0 or skipped_space:
                    pos = cb.tell()
                    yield (_EV_FIELD, row, col, pos, pos, b'')
                    yield (_EV_RECORD, pos, pos)
            elif state in (_ST_ESC_UNQUOTED, _ST_ESC_QUOTED):
                if dialect.strict:
                    raise CSVDialectError('unexpected end of data')
                # CPython quirk: a dangling escape at end of data yields a newline.
                value += b'\n'
                pos = cb.tell()
                if spilled:
                    if value:
                        yield (_EV_DATA, bytes(value))
                    yield (_EV_FIELD_END, pos)
                else:
                    yield (_EV_FIELD, row, col, field_start, pos, bytes(value))
                yield (_EV_RECORD, pos, pos)
            elif state == _ST_QUOTED:
                if dialect.strict:
                    raise CSVDialectError('unexpected end of data')
                pos = cb.tell()
                if spilled:
                    if value:
                        yield (_EV_DATA, bytes(value))
                    yield (_EV_FIELD_END, pos)
                else:
                    yield (_EV_FIELD, row, col, field_start, pos, bytes(value))
                yield (_EV_RECORD, pos, pos)
            elif state in (_ST_UNQUOTED, _ST_QUOTE_IN_QUOTED):
                pos = cb.tell()
                if spilled:
                    if value:
                        yield (_EV_DATA, bytes(value))
                    yield (_EV_FIELD_END, pos)
                else:
                    yield (_EV_FIELD, row, col, field_start, pos, bytes(value))
                yield (_EV_RECORD, pos, pos)
            if state_sink is not None:
                state_sink.append(state)
            return

        if state == _ST_START:
            cb.fill(max_special)
            if cb.buf.startswith(delim, cb.idx):
                pos = cb.tell()
                yield (_EV_FIELD, row, col, pos, pos, b'')
                cb.idx += len(delim)
                col += 1
                continue
            byte = cb.buf[cb.idx]
            if byte == 0x0D or byte == 0x0A:  # \r, \r\n or \n
                tlen = 2 if byte == 0x0D and bytes(cb.buf[cb.idx:cb.idx + 2]) == b'\r\n' else 1
                pos = cb.tell()
                if col > 0 or skipped_space:
                    # a line that held only skipped spaces still yields one empty field
                    yield (_EV_FIELD, row, col, pos, pos, b'')
                cb.idx += tlen
                yield (_EV_RECORD, pos, cb.tell())
                row += 1
                col = 0
                skipped_space = False
                continue
            if dialect.skipinitialspace and byte == 0x20:
                skipped_space = True
                cb.idx += 1
                continue
            field_start = cb.tell()
            value = bytearray()
            spilled = False
            if quote is not None and cb.buf.startswith(quote, cb.idx):
                cb.idx += len(quote)
                state = _ST_QUOTED
                continue
            if escape is not None and cb.buf.startswith(escape, cb.idx):
                cb.idx += len(escape)
                state = _ST_ESC_UNQUOTED
                continue
            state = _ST_UNQUOTED
            continue

        if state == _ST_UNQUOTED:
            m = unquoted_pat.search(cb.buf, cb.idx)
            if m is not None and not cb.eof and m.end() > len(cb.buf) - max_special:
                cb.fill((m.end() - cb.idx) + max_special)
                continue
            if m is None:
                if cb.eof:
                    value += cb.buf[cb.idx:]
                    cb.idx = len(cb.buf)
                    continue
                cutoff = len(cb.buf) - max_special
                if cutoff > cb.idx:
                    value += cb.buf[cb.idx:cutoff]
                    cb.idx = cutoff
                cb.fill(max_special + 1)
                continue
            if m.start() > cb.idx:
                value += cb.buf[cb.idx:m.start()]
                cb.idx = m.start()
                if stop_list:
                    continue  # re-dispatch so position checkpoints fire before the special
                m = unquoted_pat.match(cb.buf, cb.idx)
            matched = m.group()
            if matched == delim:
                end = cb.tell()
                if spilled:
                    if value:
                        yield (_EV_DATA, bytes(value))
                    yield (_EV_FIELD_END, end)
                else:
                    yield (_EV_FIELD, row, col, field_start, end, bytes(value))
                cb.idx = m.end()
                col += 1
                state = _ST_START
                continue
            if escape is not None and matched == escape:
                cb.idx = m.end()
                state = _ST_ESC_UNQUOTED
                continue
            end = cb.tell()  # record terminator
            if spilled:
                if value:
                    yield (_EV_DATA, bytes(value))
                yield (_EV_FIELD_END, end)
            else:
                yield (_EV_FIELD, row, col, field_start, end, bytes(value))
            cb.idx = m.end()
            yield (_EV_RECORD, end, cb.tell())
            row += 1
            col = 0
            skipped_space = False
            state = _ST_START
            continue

        if state == _ST_QUOTED:
            m = quoted_pat.search(cb.buf, cb.idx)
            if m is not None and not cb.eof and m.end() > len(cb.buf) - max_special:
                cb.fill((m.end() - cb.idx) + max_special)
                continue
            if m is None:
                if cb.eof:
                    value += cb.buf[cb.idx:]
                    cb.idx = len(cb.buf)
                    continue
                cutoff = len(cb.buf) - max_special
                if cutoff > cb.idx:
                    value += cb.buf[cb.idx:cutoff]
                    cb.idx = cutoff
                cb.fill(max_special + 1)
                continue
            if m.start() > cb.idx:
                value += cb.buf[cb.idx:m.start()]
                cb.idx = m.start()
                if stop_list:
                    continue  # re-dispatch so position checkpoints fire before the special
                m = quoted_pat.match(cb.buf, cb.idx)
            if quote is not None and m.group() == quote:
                cb.idx = m.end()
                # with doublequote off, a quote inside a quoted field closes it outright and
                # parsing continues as an unquoted field; otherwise wait to see if it doubles
                state = _ST_QUOTE_IN_QUOTED if dialect.doublequote else _ST_UNQUOTED
            else:
                cb.idx = m.end()
                state = _ST_ESC_QUOTED
            continue

        if state == _ST_QUOTE_IN_QUOTED:
            cb.fill(max_special)
            if dialect.doublequote and quote is not None and cb.buf.startswith(quote, cb.idx):
                value += quote
                cb.idx += len(quote)
                state = _ST_QUOTED
                continue
            if cb.buf.startswith(delim, cb.idx):
                end = cb.tell()
                if spilled:
                    if value:
                        yield (_EV_DATA, bytes(value))
                    yield (_EV_FIELD_END, end)
                else:
                    yield (_EV_FIELD, row, col, field_start, end, bytes(value))
                cb.idx += len(delim)
                col += 1
                state = _ST_START
                continue
            byte = cb.buf[cb.idx]
            if byte == 0x0D or byte == 0x0A:
                tlen = 2 if byte == 0x0D and bytes(cb.buf[cb.idx:cb.idx + 2]) == b'\r\n' else 1
                end = cb.tell()
                if spilled:
                    if value:
                        yield (_EV_DATA, bytes(value))
                    yield (_EV_FIELD_END, end)
                else:
                    yield (_EV_FIELD, row, col, field_start, end, bytes(value))
                cb.idx += tlen
                yield (_EV_RECORD, end, cb.tell())
                row += 1
                col = 0
                skipped_space = False
                state = _ST_START
                continue
            if dialect.strict:
                raise CSVDialectError("delimiter expected after closing quote")
            # the first character after a closing quote is always literal data, even an
            # escape character; subsequent characters follow normal unquoted-field rules
            n = _utf8_char_len(byte) if utf8 else 1
            cb.fill(n)
            n = min(n, len(cb.buf) - cb.idx)
            value += cb.buf[cb.idx:cb.idx + n]
            cb.idx += n
            state = _ST_UNQUOTED
            continue

        # state in (_ST_ESC_UNQUOTED, _ST_ESC_QUOTED): the next character is literal data.
        lead = cb.buf[cb.idx]
        n = _utf8_char_len(lead) if utf8 else 1
        cb.fill(n)
        n = min(n, len(cb.buf) - cb.idx)
        value += cb.buf[cb.idx:cb.idx + n]
        cb.idx += n
        state = _ST_UNQUOTED if state == _ST_ESC_UNQUOTED else _ST_QUOTED


def _iter_fields(fileobj, dialect: Dialect, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Iterator[Field]:
    """Yields every field of the stream in order, with byte spans and unescaped values."""
    chunks = None
    row = col = start = 0
    for ev in _parse_events(fileobj, dialect, chunk_size):
        tag = ev[0]
        if tag == _EV_FIELD:
            _, row, col, start, end, val = ev
            yield Field(row, col, start, end, val)
        elif tag == _EV_FIELD_BEGIN:
            _, row, col, start = ev
            chunks = []
        elif tag == _EV_DATA:
            chunks.append(ev[1])
        elif tag == _EV_FIELD_END:
            yield Field(row, col, start, ev[1], b''.join(chunks))
            chunks = None


def iter_fields(path: str, dialect: Dialect, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Iterator[Field]:
    """Yields every field of the CSV file at ``path`` under ``dialect``."""
    with open(path, 'rb') as f:
        yield from _iter_fields(f, dialect, chunk_size)


def parse_records(path: str, dialect: Dialect, chunk_size: int = DEFAULT_CHUNK_SIZE) -> list[list[str]]:
    """Parses the whole file into records of strings (small files and tests only)."""
    records = []
    current: list[str] = []
    spilled: list[bytes] | None = None
    with open(path, 'rb') as f:
        for ev in _parse_events(f, dialect, chunk_size):
            tag = ev[0]
            if tag == _EV_FIELD:
                current.append(ev[5].decode(dialect.encoding))
            elif tag == _EV_DATA:
                if spilled is None:
                    spilled = []
                spilled.append(ev[1])
            elif tag == _EV_FIELD_END:
                current.append(b''.join(spilled or ()).decode(dialect.encoding))
                spilled = None
            elif tag == _EV_RECORD:
                records.append(current)
                current = []
    return records


def _merge_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merges overlapping or touching ``[start, end)`` intervals."""
    merged: list[list[int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _span_intersects(seg: tuple[int, int], start: int, end: int) -> bool:
    """Whether the field span ``[start, end)`` intersects segment ``seg``.

    A zero-length span (an empty cell) intersects only a segment starting at the same point.
    """
    s0, s1 = seg
    if start < s1 and end > s0:
        return True
    return start == end == s0


def collect_cells(path: str, dialect: Dialect, wanted: set[tuple[int, int]] | None = None,
                  regions: Sequence[tuple[int, int]] | None = None,
                  chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict[tuple[int, int], Field]:
    """Collects specific cells in one streaming pass.

    Args:
        wanted: logical ``(row, col)`` coordinates to collect.
        regions: byte intervals; every field whose span intersects one is collected.
    """
    wanted = set(wanted or ())
    regions = sorted(regions or ())
    max_end = max((e for _, e in regions), default=-1)
    found: dict[tuple[int, int], Field] = {}
    remaining = len(wanted)
    with open(path, 'rb') as f:
        for fld in _iter_fields(f, dialect, chunk_size):
            key = (fld.row, fld.col)
            take = False
            if key in wanted:
                remaining -= 1
                take = True
            elif fld.start >= 0 and regions and fld.start < max_end:
                take = any(_span_intersects(region, fld.start, fld.end) for region in regions)
            if take:
                found[key] = fld
            if (wanted or regions) and remaining == 0 and fld.start >= max_end:
                break
    return found


def _collect_segment_cells(path: str, dialect: Dialect, segments: Sequence[tuple[int, int]],
                           chunk_size: int = DEFAULT_CHUNK_SIZE) -> list:
    """Collects, in one pass, all fields whose spans intersect ``segments`` (for evidence)."""
    segments = sorted(segments)
    max_end = max(e for _, e in segments)
    cells: list[Field] = []
    chunks: list[bytes] | None = None
    cur = (-1, -1, -1)

    def intersects(start: int, end: int) -> bool:
        return any(_span_intersects(seg, start, end) for seg in segments)

    with open(path, 'rb') as f:
        for ev in _parse_events(f, dialect, chunk_size):
            tag = ev[0]
            if tag == _EV_FIELD:
                _, row, col, start, end, val = ev
                if intersects(start, end):
                    cells.append(Field(row, col, start, end, val))
                if start >= max_end:
                    break
            elif tag == _EV_FIELD_BEGIN:
                _, row, col, start = ev
                chunks = []
                cur = (row, col, start)
            elif tag == _EV_DATA:
                chunks.append(ev[1])
            elif tag == _EV_FIELD_END:
                end = ev[1]
                if chunks is not None and intersects(cur[2], end):
                    cells.append(Field(cur[0], cur[1], cur[2], end, b''.join(chunks)))
                chunks = None
                if end >= max_end:
                    break
    return cells


def _parser_states_at(path: str, dialect: Dialect, offsets: Sequence[int],
                      chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict[int, tuple[int, int, int]]:
    """Returns the parser ``(state, row, col)`` of the original file at each byte offset."""
    offsets = sorted(set(offsets))
    result: dict[int, tuple[int, int, int]] = {}
    with open(path, 'rb') as f:
        for ev in _parse_events(f, dialect, chunk_size, stop_at=offsets, final_checkpoint=True):
            if ev[0] == _EV_CHECKPOINT:
                result[offsets[len(result)]] = (ev[1], ev[2], ev[3])
    return result


def _changed_bytes(old: bytes, new: bytes) -> int:
    """Counts the bytes that actually differ between ``old`` and ``new``."""
    prefix = 0
    limit = min(len(old), len(new))
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]:
        suffix += 1
    return max(len(old), len(new)) - prefix - suffix


def _parse_bytes_events(data: bytes, dialect: Dialect):
    """Parses an in-memory byte string; returns (event list, final parser state)."""
    got: list[tuple] = []
    sink: list[int] = []
    chunks: list[bytes] | None = None
    for ev in _parse_events(io.BytesIO(data), dialect, max(len(data), 16), sink):
        tag = ev[0]
        if tag == _EV_FIELD:
            got.append(('field', ev[5]))
        elif tag == _EV_DATA:
            if chunks is None:
                chunks = []
            chunks.append(ev[1])
        elif tag == _EV_FIELD_END:
            got.append(('field', b''.join(chunks or ())))
            chunks = None
        elif tag == _EV_RECORD:
            got.append(('record',))
    return got, (sink[0] if sink else _ST_START)


def _strip_eof_record(got: list[tuple], final_state: int) -> list[tuple]:
    """Drops the synthetic record end the parser emits at end of data.

    A byte string that does not end with a terminator still yields a final record marker at EOF;
    when the bytes are spliced mid-file that marker does not exist, so it is stripped before
    comparing against the events the original file produces inside the same byte range.
    """
    if got and got[-1] == ('record',) and final_state != _ST_START:
        return got[:-1]
    return got


def _parse_single_field(data: bytes, dialect: Dialect) -> bytes | None:
    """Returns the value ``data`` parses to as exactly one field, or ``None`` if it is not one."""
    if not data:
        return b''
    got, final_state = _parse_bytes_events(data, dialect)
    if final_state not in (_ST_START, _ST_UNQUOTED, _ST_QUOTE_IN_QUOTED):
        return None
    got = _strip_eof_record(got, final_state)
    if len(got) == 1 and got[0][0] == 'field':
        return got[0][1]
    return None


def _encodings_for(value: str, dialect: Dialect) -> list[bytes]:
    """Candidate byte strings that parse back to ``value`` as a single field under ``dialect``."""
    encoding = dialect.encoding
    raw = value.encode(encoding)
    delim = dialect.delimiter.encode(encoding)
    quote = dialect.quotechar.encode(encoding) if dialect.quotechar is not None else None
    escape = dialect.escapechar.encode(encoding) if dialect.escapechar is not None else None
    candidates: list[bytes] = []

    unquoted_ok = (
        delim not in raw and b'\r' not in raw and b'\n' not in raw
        and not (escape and escape in raw)
        and not (quote and raw.startswith(quote))
        and not (dialect.skipinitialspace and raw.startswith(b' '))
    )
    if unquoted_ok:
        candidates.append(raw)
    if quote is not None:
        if dialect.doublequote:
            candidates.append(quote + raw.replace(quote, quote + quote) + quote)
        elif quote not in raw:
            candidates.append(quote + raw + quote)
        if escape:
            candidates.append(quote + raw.replace(escape, escape + escape).replace(quote, escape + quote) + quote)
    elif escape:
        escaped = raw.replace(escape, escape + escape)
        for special in (delim, b'\r', b'\n'):
            escaped = escaped.replace(special, escape + special)
        candidates.append(escaped)

    seen = set()
    valid = []
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if _parse_single_field(candidate, dialect) == raw:
            valid.append(candidate)
    return valid


def _cell_json(fld: Field, dialect: Dialect, edit: CellEdit | None) -> dict:
    out = {
        'row': fld.row,
        'col': fld.col,
        'span': [fld.start, fld.end],
        'value': fld.value.decode(dialect.encoding, 'backslashreplace'),
        'approved': edit is not None,
    }
    if edit is not None:
        out['new_value'] = edit.value
    return out


def _segment_evidence(reason: str, seg: tuple[int, int], orig_seg: bytes,
                      cells_a: list[Field], cells_b: list[Field],
                      party_a: PartySpec, edits_a: dict, party_b: PartySpec, edits_b: dict) -> dict:
    limit = 256
    shown = orig_seg[:limit]
    return {
        'status': 'conflict',
        'reason': reason,
        'segment': {
            'start': seg[0],
            'end': seg[1],
            'length': len(orig_seg),
            'bytes_hex': shown.hex() + ('...' if len(orig_seg) > limit else ''),
            'text': shown.decode(party_a.dialect.encoding, 'backslashreplace')
                    + ('...' if len(orig_seg) > limit else ''),
        },
        'party_a': {
            'dialect': party_a.dialect.to_spec(),
            'cells': [_cell_json(c, party_a.dialect, edits_a.get((c.row, c.col))) for c in cells_a],
        },
        'party_b': {
            'dialect': party_b.dialect.to_spec(),
            'cells': [_cell_json(c, party_b.dialect, edits_b.get((c.row, c.col))) for c in cells_b],
        },
    }


def _suffix_kind(suffix: bytes, dialect: Dialect) -> str:
    """Classifies what the bytes right after a segment are for a dialect's parser."""
    if not suffix:
        return 'eof'
    delim = dialect.delimiter.encode(dialect.encoding)
    if suffix.startswith(delim):
        return 'delim'
    if suffix[:1] in (b'\r', b'\n'):
        return 'term'
    return 'data'


def _end_states_compatible(original_state: int, new_state: int, col: int,
                           suffix: bytes, dialect: Dialect) -> bool:
    """Whether two parser states at a segment end keep the downstream parse aligned.

    ``suffix`` holds the original bytes right after the segment (empty at end of file) and
    ``col`` is the shared column index at that point.  A pending field and a fresh field start
    are interchangeable exactly when the following bytes still make both sides produce one field
    at the same coordinates before resynchronizing.
    """
    if original_state == new_state:
        return True
    kind = _suffix_kind(suffix, dialect)
    if kind == 'data':
        return False
    open_states = (_ST_UNQUOTED, _ST_QUOTE_IN_QUOTED)
    if original_state in open_states and new_state in open_states:
        return True
    if (original_state == _ST_START) != (new_state == _ST_START):
        if kind == 'delim':
            return True
        # a terminator or end of file only turns a fresh start into a field mid-record
        return col > 0
    return False


def _segment_check(repl: bytes, dialect: Dialect,
                   start_ctx: tuple[int, int, int], end_ctx: tuple[int, int, int],
                   suffix: bytes, approved: dict[tuple[int, int], bytes]) -> bool:
    """Checks replacement bytes for one segment under one party's dialect.

    The replacement is parsed starting from the dialect's original parser context at the segment
    start.  It is accepted iff every approved cell of that party inside the segment parses to its
    approved value and the parser ends coordinate-aligned with the original file at the segment
    end, in a state that interprets the following bytes identically.
    """
    seen: dict[tuple[int, int], bytes] = {}
    spilled: list[bytes] | None = None
    spilled_key: tuple[int, int] | None = None
    final = None
    for ev in _parse_events(io.BytesIO(repl), dialect, max(len(repl), 16),
                            resume=start_ctx, final_checkpoint=True):
        tag = ev[0]
        if tag == _EV_FIELD:
            key = (ev[1], ev[2])
            if key in approved:
                seen[key] = ev[5]
        elif tag == _EV_FIELD_BEGIN:
            spilled_key = (ev[1], ev[2])
            if spilled_key in approved:
                spilled = []
        elif tag == _EV_DATA:
            if spilled is not None:
                spilled.append(ev[1])
        elif tag == _EV_FIELD_END:
            if spilled is not None and spilled_key is not None:
                seen[spilled_key] = b''.join(spilled)
            spilled = None
            spilled_key = None
        elif tag == _EV_CHECKPOINT:
            final = (ev[1], ev[2], ev[3])
    if final is None or final[1:] != end_ctx[1:]:
        return False
    if not _end_states_compatible(end_ctx[0], final[0], final[2], suffix, dialect):
        return False
    if final[0] == _ST_START:
        # a fresh start still yields one empty field here when a delimiter follows, or when a
        # terminator/end of file follows mid-record
        kind = _suffix_kind(suffix, dialect)
        if kind == 'delim' or (kind in ('term', 'eof') and final[2] > 0):
            key = (final[1], final[2])
            if key in approved:
                seen.setdefault(key, b'')
    return all(seen.get(key) == value for key, value in approved.items())


def _span_candidates(orig_span: bytes, requirements: list[tuple[str, CellEdit]],
                     party_a: PartySpec, party_b: PartySpec) -> list[tuple[bytes, int]]:
    """Byte strings satisfying every party's requirement for one physical span.

    Returns ``(candidate, changed_byte_count)`` pairs ordered by fewest modified bytes first.
    """
    dialects = {'a': party_a.dialect, 'b': party_b.dialect}
    raw_candidates: list[bytes] = [orig_span]
    for label, edit in requirements:
        raw_candidates.extend(_encodings_for(edit.value, dialects[label]))
    seen = set()
    scored = []
    for candidate in raw_candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if all(_parse_single_field(candidate, dialects[label]) == edit.value.encode(dialects[label].encoding)
               for label, edit in requirements):
            scored.append((_changed_bytes(orig_span, candidate), candidate))
    scored.sort(key=lambda item: item[0])
    return [(candidate, score) for score, candidate in scored]


def _candidate_combos(cand_lists: list[tuple[tuple[int, int], list[tuple[bytes, int]]]],
                      limit: int = 4096) -> Iterator[tuple[tuple[bytes, int], ...]]:
    """Yields candidate combinations across the spans of a segment, cheapest first."""
    if len(cand_lists) == 1:
        for candidate in cand_lists[0][1]:
            yield (candidate,)
        return
    lists = [cands[:8] for _, cands in cand_lists]
    combos: list[tuple[int, tuple[tuple[bytes, int], ...]]] = []

    def walk(i: int, acc: list[tuple[bytes, int]], score: int):
        if len(combos) >= limit:
            return
        if i == len(lists):
            combos.append((score, tuple(acc)))
            return
        for candidate in lists[i]:
            walk(i + 1, [*acc, candidate], score + candidate[1])

    walk(0, [], 0)
    combos.sort(key=lambda item: item[0])
    for _, combo in combos:
        yield combo


class _SegmentConflict(Exception):
    """Internal: one edit segment cannot be solved; evidence is attached by the planner."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _solve_segment(seg: tuple[int, int], orig_seg: bytes,
                   approved: list[tuple[int, int, str, CellEdit]],
                   ctx_a: tuple, ctx_b: tuple,
                   party_a: PartySpec, party_b: PartySpec) -> tuple[bytes, int]:
    """Finds the cheapest replacement bytes for one merged segment, or raises _SegmentConflict."""
    s0, s1 = seg

    spans: dict[tuple[int, int], list[tuple[str, CellEdit]]] = {}
    for start, end, label, edit in approved:
        if s0 <= start and end <= s1:
            spans.setdefault((start, end), []).append((label, edit))
    maximal = [span for span in spans
               if not any(other != span and other[0] <= span[0] and span[1] <= other[1] for other in spans)]
    maximal.sort()
    for i, (s, e) in enumerate(maximal):
        for s2, e2 in maximal[i + 1:]:
            if s < e2 and s2 < e:
                raise _SegmentConflict(
                    'approved cells of the two parties partially overlap; '
                    'no single byte string can carry both approvals')

    cand_lists = []
    for span in maximal:
        orig_span = orig_seg[span[0] - s0:span[1] - s0]
        cands = _span_candidates(orig_span, spans[span], party_a, party_b)
        if not cands:
            raise _SegmentConflict(
                'no encoding of the approved value exists that both parties read back correctly')
        cand_lists.append((span, cands))

    approved_a = {(edit.row, edit.col): edit.value.encode(party_a.dialect.encoding)
                  for start, end, label, edit in approved
                  if label == 'a' and s0 <= start and end <= s1}
    approved_b = {(edit.row, edit.col): edit.value.encode(party_b.dialect.encoding)
                  for start, end, label, edit in approved
                  if label == 'b' and s0 <= start and end <= s1}

    for combo in _candidate_combos(cand_lists):
        repl = orig_seg
        changed = 0
        for (span, _), (data, score) in zip(cand_lists, combo, strict=True):
            repl = repl[:span[0] - s0] + data + repl[span[1] - s0:]
            changed += score
        if (_segment_check(repl, party_a.dialect, ctx_a[0], ctx_a[1], ctx_a[2], approved_a)
                and _segment_check(repl, party_b.dialect, ctx_b[0], ctx_b[1], ctx_b[2], approved_b)):
            return repl, changed
    raise _SegmentConflict(
        'no combination of encodings lets both parties re-parse the segment to their approved values')


def _edits_map(party: PartySpec, label: str) -> dict[tuple[int, int], CellEdit]:
    edits: dict[tuple[int, int], CellEdit] = {}
    for edit in party.edits:
        key = (edit.row, edit.col)
        if key in edits:
            raise ConflictError({
                'status': 'conflict',
                'reason': f"party {label} has two approvals for the same cell "
                          f"(row {edit.row}, col {edit.col})",
            })
        edits[key] = edit
    return edits


def _check_cells_exist(found: dict, edits: dict, label: str, path: str, dialect: Dialect) -> None:
    missing = [key for key in edits if key not in found]
    if not missing:
        return
    rows = 0
    with open(path, 'rb') as f:
        for ev in _parse_events(f, dialect):
            if ev[0] == _EV_RECORD:
                rows += 1
    raise ConflictError({
        'status': 'conflict',
        'reason': f"party {label} approved cells that do not exist in its parse of the original file",
        'missing_cells': [{'row': r, 'col': c} for r, c in sorted(missing)],
        'rows_in_original': rows,
    })


def _check_old_values(found: dict, edits: dict, label: str, dialect: Dialect) -> None:
    for key, edit in edits.items():
        if edit.old is not None and found[key].value.decode(dialect.encoding, 'backslashreplace') != edit.old:
            raise ConflictError({
                'status': 'conflict',
                'reason': f"party {label} signed off on a previous value that does not match the file",
                'cell': {'row': key[0], 'col': key[1]},
                'signed_old': edit.old,
                'actual': found[key].value.decode(dialect.encoding, 'backslashreplace'),
            })


def plan_correction(original_path: str, party_a: PartySpec, party_b: PartySpec,
                    chunk_size: int = DEFAULT_CHUNK_SIZE) -> CorrectionPlan:
    """Computes the cheapest byte replacements satisfying both parties' approvals.

    Raises:
        ConflictError: if no single corrected file can satisfy both approvals.  The exception's
            ``report`` describes the smallest conflicting byte range with each party's evidence.
    """
    edits_a = _edits_map(party_a, 'a')
    edits_b = _edits_map(party_b, 'b')
    cells_a = collect_cells(original_path, party_a.dialect, wanted=set(edits_a), chunk_size=chunk_size)
    _check_cells_exist(cells_a, edits_a, 'a', original_path, party_a.dialect)
    _check_old_values(cells_a, edits_a, 'a', party_a.dialect)
    cells_b = collect_cells(original_path, party_b.dialect, wanted=set(edits_b), chunk_size=chunk_size)
    _check_cells_exist(cells_b, edits_b, 'b', original_path, party_b.dialect)
    _check_old_values(cells_b, edits_b, 'b', party_b.dialect)

    approved: list[tuple[int, int, str, CellEdit]] = []
    for key, edit in edits_a.items():
        fld = cells_a[key]
        approved.append((fld.start, fld.end, 'a', edit))
    for key, edit in edits_b.items():
        fld = cells_b[key]
        approved.append((fld.start, fld.end, 'b', edit))
    if not approved:
        return CorrectionPlan()

    segments = _merge_intervals([(s, e) for s, e, _, _ in approved])
    boundaries = sorted({p for seg in segments for p in seg})
    states_a = _parser_states_at(original_path, party_a.dialect, boundaries, chunk_size)
    states_b = _parser_states_at(original_path, party_b.dialect, boundaries, chunk_size)

    replacements: list[Replacement] = []
    changed_bytes = 0
    conflicts: list[tuple[tuple[int, int], bytes, _SegmentConflict]] = []
    with open(original_path, 'rb') as f:
        for seg in segments:
            f.seek(seg[0])
            orig_seg = f.read(seg[1] - seg[0])
            suffix = f.read(16)
            ctx_a = (states_a[seg[0]], states_a[seg[1]], suffix)
            ctx_b = (states_b[seg[0]], states_b[seg[1]], suffix)
            try:
                repl, changed = _solve_segment(seg, orig_seg, approved, ctx_a, ctx_b, party_a, party_b)
            except _SegmentConflict as err:
                conflicts.append((seg, orig_seg, err))
                continue
            if repl != orig_seg:
                replacements.append(Replacement(seg[0], seg[1], repl))
                changed_bytes += changed
    if conflicts:
        # collect both parties' original cells for the conflicting segments as evidence,
        # then report the physically smallest conflict
        bad_segments = [seg for seg, _, _ in conflicts]
        cells_a = _collect_segment_cells(original_path, party_a.dialect, bad_segments, chunk_size)
        cells_b = _collect_segment_cells(original_path, party_b.dialect, bad_segments, chunk_size)
        seg, orig_seg, err = min(conflicts, key=lambda item: (item[0][1] - item[0][0], item[0][0]))
        cells_a = [c for c in cells_a if _span_intersects(seg, c.start, c.end)]
        cells_b = [c for c in cells_b if _span_intersects(seg, c.start, c.end)]
        raise ConflictError(_segment_evidence(err.reason, seg, orig_seg, cells_a, cells_b,
                                              party_a, edits_a, party_b, edits_b))
    return CorrectionPlan(replacements=replacements, changed_bytes=changed_bytes)


def apply_plan(original_path: str, plan: CorrectionPlan, output_path: str,
               chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
    """Writes the corrected file by streaming the original with the planned replacements."""
    with open(original_path, 'rb') as fin, open(output_path, 'wb') as fout:
        pos = 0
        for repl in plan.replacements:
            while pos < repl.start:
                chunk = fin.read(min(chunk_size, repl.start - pos))
                if not chunk:
                    break
                fout.write(chunk)
                pos += len(chunk)
            fout.write(repl.data)
            fin.seek(repl.end)
            pos = repl.end
        while True:
            chunk = fin.read(chunk_size)
            if not chunk:
                break
            fout.write(chunk)


def _pull_item(events: Iterator[tuple], keep: set[tuple[int, int]]):
    """Pulls one comparable item (field or record marker) from a parse event stream.

    Field values travel as raw bytes when small and as a digest when large, so comparison
    stays streaming without hashing every normal-sized cell.
    """
    for ev in events:
        tag = ev[0]
        if tag == _EV_RECORD:
            return ('record',)
        if tag == _EV_FIELD:
            _, row, col, start, end, val = ev
            if (row, col) in keep:
                return ('field', row, col, start, end, val, val)
            if len(val) <= 4096:
                return ('field', row, col, start, end, val, None)
            return ('field', row, col, start, end, hashlib.sha256(val).digest(), None)
        if tag == _EV_FIELD_BEGIN:
            _, row, col, start = ev
            want = (row, col) in keep
            digest = None if want else hashlib.sha256()
            val = bytearray() if want else None
            for ev2 in events:
                if ev2[0] == _EV_DATA:
                    if want:
                        val += ev2[1]
                    else:
                        digest.update(ev2[1])
                elif ev2[0] == _EV_FIELD_END:
                    if want:
                        return ('field', row, col, start, ev2[1], bytes(val), bytes(val))
                    return ('field', row, col, start, ev2[1], digest.digest(), None)
    return None


def _compare_party(original_path: str, corrected_path: str, dialect: Dialect,
                   edits: dict[tuple[int, int], CellEdit],
                   label: str, problems: list, chunk_size: int):
    """Lockstep-streams both files under one dialect.

    Both parses must stay coordinate-aligned, and each approved cell must hold its approved
    value.  Returns ``(spans_orig, spans_corr, mismatches, checked)``: the approved cells' spans
    in each file and the unapproved cells whose values differ, for later exemption filtering
    against the union of both parties' approved regions.
    """
    spans_orig: dict[tuple[int, int], tuple[int, int]] = {}
    spans_corr: dict[tuple[int, int], tuple[int, int]] = {}
    mismatches: list[tuple[int, int, tuple[int, int], tuple[int, int]]] = []
    checked = 0
    with open(original_path, 'rb') as fo, open(corrected_path, 'rb') as fc:
        eo = _parse_events(fo, dialect, chunk_size)
        ec = _parse_events(fc, dialect, chunk_size)
        while True:
            io_ = _pull_item(eo, set(edits))
            ic = _pull_item(ec, set(edits))
            if io_ is None or ic is None:
                if io_ is not None or ic is not None:
                    problems.append({'party': label, 'kind': 'structure',
                                     'message': 'one file has more records/fields than the other'})
                break
            if io_[0] != ic[0]:
                problems.append({'party': label, 'kind': 'structure',
                                 'message': 'record structure diverged'})
                break
            if io_[0] == 'record':
                continue
            _, row, col = io_[0], io_[1], io_[2]
            if (row, col) != (ic[1], ic[2]):
                problems.append({'party': label, 'kind': 'structure',
                                 'message': f'field alignment diverged at row {row}, col {col}'})
                break
            edit = edits.get((row, col))
            if edit is not None:
                spans_orig[(row, col)] = (io_[3], io_[4])
                spans_corr[(row, col)] = (ic[3], ic[4])
                expected = edit.value.encode(dialect.encoding)
                if ic[6] != expected:
                    problems.append({'party': label, 'kind': 'approved-value-mismatch',
                                     'row': row, 'col': col,
                                     'message': 'approved cell does not have the approved value'})
                if edit.old is not None and io_[6] != edit.old.encode(dialect.encoding):
                    problems.append({'party': label, 'kind': 'signed-old-mismatch',
                                     'row': row, 'col': col,
                                     'message': 'original does not contain the signed old value'})
            elif io_[5] != ic[5]:
                mismatches.append((row, col, (io_[3], io_[4]), (ic[3], ic[4])))
            checked += 1
    for key in edits:
        if key not in spans_orig:
            problems.append({'party': label, 'kind': 'approved-cell-missing',
                             'row': key[0], 'col': key[1],
                             'message': 'approved cell does not exist in this parse'})
    return spans_orig, spans_corr, mismatches, checked


def _iter_bytes_outside(path: str, intervals: Sequence[tuple[int, int]],
                        chunk_size: int = DEFAULT_CHUNK_SIZE) -> Iterator[bytes]:
    """Yields the file's bytes outside the given intervals, in order."""
    pos = 0
    with open(path, 'rb') as f:
        for start, end in _merge_intervals(intervals):
            while pos < start:
                chunk = f.read(min(chunk_size, start - pos))
                if not chunk:
                    return
                yield chunk
                pos += len(chunk)
            f.seek(end)
            pos = end
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                return
            yield chunk


def _streams_equal(stream_a: Iterator[bytes], stream_b: Iterator[bytes]) -> int | None:
    """Compares two byte streams; returns the first differing offset, or ``None`` if equal."""
    buf_a = b''
    buf_b = b''
    offset = 0
    while True:
        if not buf_a:
            buf_a = next(stream_a, None)
        if not buf_b:
            buf_b = next(stream_b, None)
        if buf_a is None or buf_b is None:
            return None if buf_a in (None, b'') and buf_b in (None, b'') else offset
        n = min(len(buf_a), len(buf_b))
        if buf_a[:n] != buf_b[:n]:
            for i in range(n):
                if buf_a[i] != buf_b[i]:
                    return offset + i
        buf_a = buf_a[n:]
        buf_b = buf_b[n:]
        offset += n


def verify_correction(original_path: str, corrected_path: str, party_a: PartySpec, party_b: PartySpec,
                      chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict:
    """Re-opens both files and audits the correction for both parties, streaming.

    The union of both parties' approved cell spans defines the editable region.  Verification
    checks, for each party's own dialect, that its approved cells hold the approved values, that
    every cell outside the union is unchanged, and that the record/field coordinates still line
    up; it also checks that every byte outside the union (data, delimiters, line endings) is
    preserved exactly.
    """
    edits_a = _edits_map(party_a, 'a')
    edits_b = _edits_map(party_b, 'b')
    problems: list[dict] = []
    union_orig: list[tuple[int, int]] = []
    union_corr: list[tuple[int, int]] = []
    deferred: list[tuple[str, tuple]] = []
    stats = {}
    for label, party, edits in (('a', party_a, edits_a), ('b', party_b, edits_b)):
        spans_o, spans_c, mismatches, checked = _compare_party(
            original_path, corrected_path, party.dialect, edits, label, problems, chunk_size)
        union_orig.extend(spans_o.values())
        union_corr.extend(spans_c.values())
        deferred.extend((label, m) for m in mismatches)
        stats[f'party_{label}'] = {'cells_checked': checked, 'edits_approved': len(edits)}
    union_orig = _merge_intervals(union_orig)
    union_corr = _merge_intervals(union_corr)

    for label, (row, col, span_o, span_c) in deferred:
        exempt = any(_span_intersects(iv, span_o[0], span_o[1]) for iv in union_orig) \
            or any(_span_intersects(iv, span_c[0], span_c[1]) for iv in union_corr)
        if not exempt:
            problems.append({'party': label, 'kind': 'unapproved-change',
                             'row': row, 'col': col,
                             'message': 'a cell outside the approval changed'})

    diff_at = _streams_equal(
        _iter_bytes_outside(original_path, union_orig, chunk_size),
        _iter_bytes_outside(corrected_path, union_corr, chunk_size))
    if diff_at is not None:
        problems.append({'party': 'bytes', 'kind': 'bytes-not-preserved',
                         'offset': diff_at,
                         'message': 'bytes outside the approved cells differ'})
    return {
        'ok': not problems,
        'problems': problems,
        'bytes_preserved': diff_at is None,
        **stats,
    }


def fix_csv(original_path: str, output_path: str, party_a: PartySpec, party_b: PartySpec,
            chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict:
    """Produces the single jointly corrected file and verifies it before returning.

    Raises:
        ConflictError: if the approvals cannot be jointly satisfied.
    """
    plan = plan_correction(original_path, party_a, party_b, chunk_size)
    out_dir = os.path.dirname(os.path.abspath(output_path))
    fd, tmp_path = tempfile.mkstemp(prefix='.csvfix-', dir=out_dir)
    os.close(fd)
    try:
        apply_plan(original_path, plan, tmp_path, chunk_size)
        report = verify_correction(original_path, tmp_path, party_a, party_b, chunk_size)
        if not report['ok']:
            raise ConflictError({
                'status': 'conflict',
                'reason': 'the generated correction failed re-open verification',
                'problems': report['problems'],
            })
        os.replace(tmp_path, output_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return {
        'status': 'ok',
        'output': output_path,
        'replacements': len(plan.replacements),
        'changed_bytes': plan.changed_bytes,
        'verified': True,
    }


def load_party_spec(path: str) -> PartySpec:
    """Loads a party specification (dialect + approved edits) from a JSON file."""
    with open(path, encoding='utf-8') as f:
        return PartySpec.from_spec(json.load(f))


def _load_party(args, label: str) -> PartySpec:
    combined = getattr(args, f'party_{label}')
    if combined:
        return load_party_spec(combined)
    dialect_path = getattr(args, f'dialect_{label}')
    edits_path = getattr(args, f'edits_{label}')
    dialect = Dialect()
    edits: list[CellEdit] = []
    if dialect_path:
        with open(dialect_path, encoding='utf-8') as f:
            dialect = Dialect.from_spec(json.load(f))
    if edits_path:
        with open(edits_path, encoding='utf-8') as f:
            spec = json.load(f)
        entries = spec.get('edits', spec) if isinstance(spec, dict) else spec
        edits = [CellEdit.from_spec(e) for e in entries]
    return PartySpec(dialect=dialect, edits=tuple(edits))


def _add_party_args(parser: argparse.ArgumentParser) -> None:
    for label in ('a', 'b'):
        parser.add_argument(f'--party-{label}', metavar='JSON',
                            help=f'JSON file with party {label.upper()}\'s dialect and approved edits')
        parser.add_argument(f'--dialect-{label}', metavar='JSON',
                            help=f'JSON file with party {label.upper()}\'s dialect only')
        parser.add_argument(f'--edits-{label}', metavar='JSON',
                            help=f'JSON file with party {label.upper()}\'s approved edits only')


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point for joint CSV correction and verification."""
    parser = argparse.ArgumentParser(
        prog='graphtage.csvfix',
        description='Produce or verify a single CSV correction approved by two parties that '
                    'parse the file with different dialects.')
    sub = parser.add_subparsers(dest='command', required=True)

    p_apply = sub.add_parser('apply', help='write the jointly corrected file')
    p_apply.add_argument('--original', required=True)
    p_apply.add_argument('--output', required=True)
    _add_party_args(p_apply)

    p_verify = sub.add_parser('verify', help='audit a corrected file for both parties')
    p_verify.add_argument('--original', required=True)
    p_verify.add_argument('--corrected', required=True)
    _add_party_args(p_verify)

    for p in (p_apply, p_verify):
        p.add_argument('--report', metavar='PATH', help='write the JSON report to this path')

    args = parser.parse_args(argv)
    party_a = _load_party(args, 'a')
    party_b = _load_party(args, 'b')

    if args.command == 'apply':
        try:
            result = fix_csv(args.original, args.output, party_a, party_b)
        except ConflictError as err:
            report = err.report
            if args.report:
                with open(args.report, 'w', encoding='utf-8') as f:
                    json.dump(report, f, indent=2)
            json.dump(report, sys.stdout, indent=2)
            sys.stdout.write('\n')
            return 2
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write('\n')
        return 0

    report = verify_correction(args.original, args.corrected, party_a, party_b)
    if args.report:
        with open(args.report, 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=2)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write('\n')
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
