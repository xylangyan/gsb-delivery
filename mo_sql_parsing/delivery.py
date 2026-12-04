# encoding: utf-8
"""
Streaming delivery framing for the offline cleaning chain around mo_sql_parsing.

Two incoming reels (channels) may deliver arbitrarily long byte chunks in any
interleaving.  Each :class:`ChannelSession` owns, independently:

* its SQL dialect (``mysql`` / ``sqlserver`` / ...), which decides how
  ``"..."`` and ``[...]`` are lexed;
* its current outer delimiter (default ``;``), switched only by a real
  ``DELIMITER <x>`` line encountered in SQL code state -- a look-alike switch
  line inside a string or a cross-line comment is ignored;
* the original line / column / byte position of every framed piece;
* the unfinished buffer and lexical state carried across chunks (including a
  delimiter or UTF-8 character split in the middle);
* the keys of already-confirmed queries restored from receipts, so a redelivered
  confirmed block is never booked twice.

Every framed statement is parsed with the repository grammar through
:func:`parse_single`, the one-statement entry that bypasses
:func:`mo_sql_parsing.parse_delimiters` (the frozen whole-reel splitter is
characterized directly by the regression tests).

The module imports only the stdlib at module scope; the SQL grammar is built
lazily so ``import mo_sql_parsing`` stays cheap (see tests/smoke_test1.py).
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass
from typing import Any, Optional

__all__ = [
    "Pos",
    "DeliveryRecord",
    "ChannelSession",
    "DeliveryHub",
    "ScriptEvent",
    "JournalEntry",
    "RestartableDriver",
    "parse_single",
    "position_at",
    "DIALECT_PARSERS",
]

DIALECT_PARSERS = {
    "common": "common_parser",
    "mysql": "mysql_parser",
    "sqlserver": "sqlserver_parser",
    "bigquery": "bigquery_parser",
}


@dataclass(frozen=True)
class Pos:
    """1-based line and character column in the original reel, plus the
    absolute UTF-8 byte offset of the character."""

    line: int
    col: int
    byte: int

    def as_tuple(self) -> tuple[int, int, int]:
        return (self.line, self.col, self.byte)


@dataclass
class DeliveryRecord:
    """One outcome of framing a reel: a confirmed query, a parse failure, a
    suppressed redelivery of an already-confirmed query, or a delimiter
    switch control line."""

    channel: str
    kind: str  # "query" | "bad" | "duplicate" | "switch"
    text: str
    start: Optional[Pos]
    end: Optional[Pos]
    delimiter: Optional[str]
    dialect: str
    seq: Optional[int] = None
    receipt_id: Optional[str] = None
    key: Optional[str] = None
    tree: Any = None
    error: Optional[str] = None
    error_pos: Optional[Pos] = None


@dataclass
class FrameEvent:
    text: str
    start: Pos
    terminator: str
    terminator_pos: Pos
    delimiter: str


@dataclass
class SwitchEvent:
    directive: str
    pos: Pos
    new_delimiter: str


@dataclass
class ScanResult:
    events: list
    delimiter: str
    safe_end: int


def position_at(text: str, offset: int, base: Pos) -> Pos:
    """Position of ``text[offset]`` given the absolute position of
    ``text[0]`` (``base``)."""
    prefix = text[:offset]
    line = base.line + prefix.count("\n")
    last_newline = prefix.rfind("\n")
    if last_newline >= 0:
        col = len(prefix[last_newline + 1:]) + 1
    else:
        col = base.col + len(prefix)
    return Pos(line, col, base.byte + len(prefix.encode("utf-8")))


class _Cursor:
    """Character cursor that keeps original line/column/byte accounting."""

    __slots__ = ("text", "i", "line", "col", "byte")

    def __init__(self, text: str, base: Pos):
        self.text = text
        self.i = 0
        self.line = base.line
        self.col = base.col
        self.byte = base.byte

    def pos(self) -> Pos:
        return Pos(self.line, self.col, self.byte)

    def step(self) -> None:
        char = self.text[self.i]
        self.i += 1
        self.byte += len(char.encode("utf-8"))
        if char == "\n":
            self.line += 1
            self.col = 1
        else:
            self.col += 1

    def advance(self, count: int) -> None:
        for _ in range(count):
            self.step()

    def starts(self, token: str) -> bool:
        return self.text.startswith(token, self.i)


def _match_directive(text: str, i: int) -> Optional[tuple[str, int]]:
    """Match a line-leading ``DELIMITER <value>`` directive at ``i``.

    Returns ``(new_delimiter, index_after_line_feed)`` or ``None`` when the
    text at ``i`` is not a complete directive line.  Only spaces/tabs may
    precede the keyword (the caller guarantees the position is a line start).
    """
    n = len(text)
    j = i
    while j < n and text[j] in " \t":
        j += 1
    if not text[j:j + 9].lower().startswith("delimiter"):
        return None
    j += 9
    if j >= n or text[j] not in " \t":
        return None
    while j < n and text[j] in " \t":
        j += 1
    value_start = j
    while j < n and text[j] != "\n":
        j += 1
    value = text[value_start:j].strip()
    if not value:
        return None
    line_end = j + 1 if j < n else n
    return value, line_end


def _separator_span_end(text: str, delim_start: int, delim_len: int, final: bool) -> tuple[int, bool]:
    """After a delimiter match at ``delim_start``, check the frozen splitter's
    trailing boundary rule (optional whitespace then a newline / end).

    Returns ``(index_after_separator, confirmed)``.  At chunk boundaries a
    delimiter followed only by horizontal whitespace at buffer end stays
    tentative until the newline arrives or the reel is flushed.
    """
    j = delim_start + delim_len
    while j < len(text) and text[j] in " \t\r":
        j += 1
    if j < len(text) and text[j] == "\n":
        return j + 1, True
    if j == len(text):
        return j, final
    return j, False


def scan_frames(
    text: str,
    base: Pos,
    dialect: str,
    delimiter: str,
    final: bool,
) -> ScanResult:
    """Lex one pending buffer and extract complete frames / directives.

    The scan is stateless between calls apart from the retained buffer in the
    session: every character still relevant to an unfinished statement lives in
    ``text`` and is re-scanned, so a chunk boundary can never discard the
    pre-boundary lexical state.
    """
    cursor = _Cursor(text, base)
    n = len(text)
    delim = delimiter
    events: list = []

    frame_start = 0
    frame_start_pos = base
    safe_end = 0

    state = "code"  # code | block | line | sq | dq | bt | br
    comment_depth = 0

    while cursor.i < n:
        char = cursor.text[cursor.i]

        if state == "block":
            if cursor.starts("/*"):
                comment_depth += 1
                cursor.advance(2)
                continue
            if cursor.starts("*/"):
                comment_depth -= 1
                cursor.advance(2)
                if comment_depth == 0:
                    state = "code"
                continue
            cursor.step()
            continue

        if state == "line":
            cursor.step()
            if char == "\n":
                state = "code"
            continue

        if state in ("sq", "dq", "bt", "br"):
            if state == "sq":
                if char == "'":
                    if cursor.starts("''"):
                        cursor.advance(2)
                        continue
                    state = "code"
                cursor.step()
                continue
            if state == "dq":
                if char == '"':
                    if cursor.starts('""'):
                        cursor.advance(2)
                        continue
                    state = "code"
                cursor.step()
                continue
            if state == "bt":
                if char == "`":
                    if cursor.starts("``"):
                        cursor.advance(2)
                        continue
                    state = "code"
                cursor.step()
                continue
            # bracket identifier (SQL Server)
            if char == "]":
                if cursor.starts("]]"):
                    cursor.advance(2)
                    continue
                state = "code"
            cursor.step()
            continue

        # SQL code state: comments and quoted spans first.
        if cursor.starts("/*"):
            state = "block"
            comment_depth = 1
            cursor.advance(2)
            continue
        if cursor.starts("--"):
            state = "line"
            cursor.advance(2)
            continue
        if dialect in ("mysql", "bigquery") and char == "#":
            state = "line"
            cursor.step()
            continue
        if char == "'":
            state = "sq"
            cursor.step()
            continue
        if char == '"':
            state = "dq"
            cursor.step()
            continue
        if char == "`":
            state = "bt"
            cursor.step()
            continue
        if dialect == "sqlserver" and char == "[":
            state = "br"
            cursor.step()
            continue

        # A real DELIMITER switch is only recognized at a line start in code
        # state; the regex-shaped line inside a comment/quote never reaches here.
        if cursor.col == 1:
            directive = _match_directive(text, cursor.i)
            if directive is not None:
                new_delimiter, line_end = directive
                line_complete = line_end > cursor.i and text[line_end - 1] == "\n"
                if line_complete or final:
                    events.append(SwitchEvent(
                        directive=text[cursor.i:line_end].strip(),
                        pos=cursor.pos(),
                        new_delimiter=new_delimiter,
                    ))
                    delim = new_delimiter
                    cursor.advance(line_end - cursor.i)
                    frame_start = cursor.i
                    frame_start_pos = cursor.pos()
                    safe_end = cursor.i
                    continue

        if text.startswith(delim, cursor.i):
            sep_end, confirmed = _separator_span_end(
                text, cursor.i, len(delim), final
            )
            if confirmed:
                events.append(FrameEvent(
                    text=text[frame_start:cursor.i],
                    start=frame_start_pos,
                    terminator=delim,
                    terminator_pos=cursor.pos(),
                    delimiter=delim,
                ))
                cursor.advance(sep_end - cursor.i)
                frame_start = cursor.i
                frame_start_pos = cursor.pos()
                safe_end = cursor.i
                continue

        cursor.step()

    if final:
        tail = text[frame_start:]
        if tail.strip():
            events.append(FrameEvent(
                text=tail,
                start=frame_start_pos,
                terminator=delim,
                terminator_pos=cursor.pos(),
                delimiter=delim,
            ))
        safe_end = n

    return ScanResult(events=events, delimiter=delim, safe_end=safe_end)


def parse_single(dialect: str, sql: str) -> Any:
    """Parse one complete statement with the existing flavour grammar.

    This is the single-statement entry that does **not** call
    ``parse_delimiters``; the framing above already removed the outer
    delimiter and control lines.
    """
    from mo_sql_parsing import SQL_NULL, _get_or_create_parser, parse_locker, simple_op
    from mo_sql_parsing.sql_parser import scrub
    from mo_sql_parsing import utils as _utils

    parser_name = DIALECT_PARSERS[dialect]
    with parse_locker:
        parser = _get_or_create_parser(parser_name, None)
        _utils.null_locations = []
        _utils.scrub_op = simple_op
        _utils.fmap = {}
        parse_result = parser.parse_string(sql, parse_all=True)
        output = scrub(parse_result)
        for obj, name in _utils.null_locations:
            obj[name] = SQL_NULL
        return output


def error_position(exc: BaseException, text: str, start: Pos) -> Optional[Pos]:
    loc = getattr(exc, "loc", None)
    if isinstance(loc, int) and 0 <= loc <= len(text):
        return position_at(text, loc, start)
    return None


class ChannelSession:
    """One reel: own dialect, delimiter, positions, buffer and receipts."""

    def __init__(
        self,
        name: str,
        dialect: str = "common",
        delimiter: str = ";",
        confirmed_keys: Optional[set[str]] = None,
    ):
        if dialect not in DIALECT_PARSERS:
            raise ValueError(f"unknown dialect {dialect!r}; expected one of {sorted(DIALECT_PARSERS)}")
        self.name = name
        self.dialect = dialect
        self.delimiter = delimiter
        self.confirmed_keys: set[str] = set(confirmed_keys or ())

        self.pending = ""
        self.base = Pos(1, 1, 0)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")

        self.records: list[DeliveryRecord] = []
        self.frame_count = 0
        self.query_count = 0
        self.bad_count = 0
        self.last_confirmed: Optional[DeliveryRecord] = None

    def feed(self, data: "str | bytes", origin: Optional[Pos] = None) -> list[DeliveryRecord]:
        if isinstance(data, str):
            data = data.encode("utf-8")
        chunk = self._decoder.decode(data, final=False)
        # A new block starting an empty buffer is anchored at its original
        # reel coordinates; this keeps a redelivered block at its original
        # line/column instead of shifting the cursor along the resend stream.
        if not self.pending and origin is not None:
            self.base = origin
        self.pending += chunk
        return self._pump(final=False)

    def flush(self) -> list[DeliveryRecord]:
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self.pending += tail
        return self._pump(final=True)

    def _pump(self, final: bool) -> list[DeliveryRecord]:
        scan = scan_frames(self.pending, self.base, self.dialect, self.delimiter, final)
        produced: list[DeliveryRecord] = []

        for event in scan.events:
            if isinstance(event, SwitchEvent):
                self.delimiter = event.new_delimiter
                record = DeliveryRecord(
                    channel=self.name,
                    kind="switch",
                    text=event.directive,
                    start=event.pos,
                    end=event.pos,
                    delimiter=event.new_delimiter,
                    dialect=self.dialect,
                )
                produced.append(record)
                self.records.append(record)
                continue

            assert isinstance(event, FrameEvent)
            key = event.text.strip()
            self.frame_count += 1

            if key in self.confirmed_keys:
                record = DeliveryRecord(
                    channel=self.name,
                    kind="duplicate",
                    text=event.text,
                    start=event.start,
                    end=event.terminator_pos,
                    delimiter=event.delimiter,
                    dialect=self.dialect,
                    seq=self.frame_count,
                    key=key,
                )
                produced.append(record)
                self.records.append(record)
                continue

            record = self._parse_frame(event, key)
            produced.append(record)
            self.records.append(record)

        if scan.safe_end:
            self.base = position_at(self.pending, scan.safe_end, self.base)
            self.pending = self.pending[scan.safe_end:]
        self.delimiter = scan.delimiter
        return produced

    def _parse_frame(self, event: FrameEvent, key: str) -> DeliveryRecord:
        try:
            tree = parse_single(self.dialect, event.text)
        except Exception as exc:  # the chain records bad pieces instead of dying
            self.bad_count += 1
            first_line = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            record = DeliveryRecord(
                channel=self.name,
                kind="bad",
                text=event.text,
                start=event.start,
                end=event.terminator_pos,
                delimiter=event.delimiter,
                dialect=self.dialect,
                seq=self.frame_count,
                receipt_id=f"{self.name}-E{self.bad_count:02d}",
                key=key,
                error=f"{type(exc).__name__}: {first_line}",
                error_pos=error_position(exc, event.text, event.start),
            )
            return record

        self.query_count += 1
        record = DeliveryRecord(
            channel=self.name,
            kind="query",
            text=event.text,
            start=event.start,
            end=event.terminator_pos,
            delimiter=event.delimiter,
            dialect=self.dialect,
            seq=self.frame_count,
            receipt_id=f"{self.name}-Q{self.query_count:02d}",
            key=key,
            tree=tree,
        )
        self.confirmed_keys.add(key)
        self.last_confirmed = record
        return record


class DeliveryHub:
    """Holds one independent :class:`ChannelSession` per reel."""

    def __init__(
        self,
        dialects: dict[str, str],
        confirmed: Optional[dict[str, set[str]]] = None,
    ):
        self.dialects = dict(dialects)
        self.channels: dict[str, ChannelSession] = {
            name: ChannelSession(
                name,
                dialect,
                confirmed_keys=(confirmed or {}).get(name),
            )
            for name, dialect in self.dialects.items()
        }
        self.order: list[DeliveryRecord] = []

    def feed(
        self,
        channel: str,
        data: "str | bytes",
        origin: Optional[Pos] = None,
    ) -> list[DeliveryRecord]:
        records = self.channels[channel].feed(data, origin=origin)
        self.order.extend(records)
        return records

    def flush(self) -> list[DeliveryRecord]:
        records: list[DeliveryRecord] = []
        for session in self.channels.values():
            records.extend(session.flush())
        self.order.extend(records)
        return records

    @property
    def receipts(self) -> list[DeliveryRecord]:
        return [record for record in self.order if record.kind == "query"]

    @property
    def failures(self) -> list[DeliveryRecord]:
        return [record for record in self.order if record.kind == "bad"]


@dataclass
class ScriptEvent:
    event_id: str
    channel: str
    chunk_id: str
    note: str = ""


@dataclass
class JournalEntry:
    seq: int
    event_id: str
    channel: str
    chunk_id: str
    data: bytes


class RestartableDriver:
    """Restartable input driver.

    Every delivered chunk is appended to :attr:`journal`; confirmed queries are
    kept as :attr:`receipts` with their dedup keys.  :meth:`restart` simulates a
    process restart: a fresh hub is seeded with the receipt keys and the whole
    journal is replayed in order, rebuilding each reel's unfinished buffer and
    lexical state.  Already-confirmed originals come back as ``duplicate``
    records and are never delivered as new receipts.
    """

    def __init__(
        self,
        script: list[ScriptEvent],
        chunks: dict[str, "str | bytes"],
        dialects: dict[str, str],
        hub_factory: type[DeliveryHub] = DeliveryHub,
        chunk_origins: Optional[dict[str, Pos]] = None,
    ):
        self.script = list(script)
        self.chunks: dict[str, bytes] = {
            chunk_id: (data.encode("utf-8") if isinstance(data, str) else data)
            for chunk_id, data in chunks.items()
        }
        self.chunk_origins: dict[str, Pos] = dict(chunk_origins or {})
        self.dialects = dict(dialects)
        self.hub_factory = hub_factory

        self.journal: list[JournalEntry] = []
        self.receipts: list[DeliveryRecord] = []
        self.failures: list[DeliveryRecord] = []
        self.duplicates: list[DeliveryRecord] = []
        self.restart_count = 0
        self.next_index = 0
        self._journal_seq = 0
        self.hub: DeliveryHub = hub_factory(self.dialects)

    def run(self, until_index: Optional[int] = None) -> DeliveryHub:
        """Deliver script events ``[next_index, until_index)``."""
        end = len(self.script) if until_index is None else until_index
        while self.next_index < end:
            event = self.script[self.next_index]
            self._deliver(event)
            self.next_index += 1
        return self.hub

    def _deliver(self, event: ScriptEvent) -> list[DeliveryRecord]:
        data = self.chunks[event.chunk_id]
        self._journal_seq += 1
        self.journal.append(JournalEntry(
            seq=self._journal_seq,
            event_id=event.event_id,
            channel=event.channel,
            chunk_id=event.chunk_id,
            data=data,
        ))
        records = self.hub.feed(
            event.channel, data, origin=self.chunk_origins.get(event.chunk_id)
        )
        self._classify(records)
        return records

    def resend_chunk(self, channel: str, chunk_id: str, event_id: Optional[str] = None) -> list[DeliveryRecord]:
        """Redeliver an existing block at-least-once (same bytes, new occurrence)."""
        data = self.chunks[chunk_id]
        self._journal_seq += 1
        self.journal.append(JournalEntry(
            seq=self._journal_seq,
            event_id=event_id or f"resend-{chunk_id}-{self._journal_seq}",
            channel=channel,
            chunk_id=chunk_id,
            data=data,
        ))
        records = self.hub.feed(channel, data, origin=self.chunk_origins.get(chunk_id))
        self._classify(records)
        return records

    def flush(self) -> list[DeliveryRecord]:
        records = self.hub.flush()
        self._classify(records)
        return records

    def restart(self) -> list[DeliveryRecord]:
        """Rebuild the chain from receipts + the chunk journal."""
        confirmed: dict[str, set[str]] = {}
        for receipt in self.receipts:
            confirmed.setdefault(receipt.channel, set()).add(receipt.key or receipt.text.strip())

        self.hub = self.hub_factory(self.dialects, confirmed=confirmed)
        self.restart_count += 1

        replayed: list[DeliveryRecord] = []
        for entry in self.journal:
            replayed.extend(
                self.hub.feed(
                    entry.channel,
                    entry.data,
                    origin=self.chunk_origins.get(entry.chunk_id),
                )
            )
        self._classify(replayed)
        return replayed

    def _classify(self, records: list[DeliveryRecord]) -> None:
        for record in records:
            if record.kind == "query":
                self.receipts.append(record)
            elif record.kind == "bad":
                self.failures.append(record)
            elif record.kind == "duplicate":
                self.duplicates.append(record)
