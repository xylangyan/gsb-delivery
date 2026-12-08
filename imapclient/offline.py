"""Offline reconciliation of recorded IMAP FETCH responses.

An IMAP conversation can be recorded as a sequence of server responses
(the ``* 12 FETCH (...)`` lines plus their literals).  When several such
recordings are available they often contain overlapping fragments of the
same message part.  This module provides a conservative way to turn those
recordings into an offline product:

* every fragment is tied to a mailbox generation (:rfc:`3501` UIDVALIDITY),
  a UID, a body part and an offset;
* only bytes that every complete recording agrees on are confirmed;
* disagreements, holes and positions with several equally valid sources are
  kept separately together with the original literal bytes and the replay
  that provided them;
* a persistent :class:`Archive` keeps append-only versions, so versions
  confirmed before a restart (or before a late recording was added) remain
  queryable.

The parser works with both raw server transcripts and the record lists
produced by :mod:`imaplib` (``bytes`` or ``(line, literal)`` tuples), which
makes it usable against captured traces as well as test doubles.
"""

import dataclasses
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from .exceptions import IMAPClientError
from .response_lexer import TokenSource
from .response_parser import parse_fetch_response

__all__ = [
    "Archive",
    "ArchiveError",
    "Conflict",
    "ConflictError",
    "FetchEvent",
    "Fragment",
    "Gap",
    "GapError",
    "Ignored",
    "Key",
    "MemoryLimitError",
    "ReadAmplificationError",
    "Reconciliation",
    "Recording",
    "SignedAnchor",
    "SourceRef",
    "SparseFetchResult",
    "UnconfirmedError",
    "confirmed_ranges",
    "parse_recording",
    "parse_transcript",
    "query",
    "reconcile",
    "sparse_fetch",
]


class ArchiveError(IMAPClientError):
    """Base class for errors raised by the offline archive."""


class ConflictError(ArchiveError):
    """The requested range contains bytes that do not agree."""


class GapError(ArchiveError):
    """The requested range contains bytes not covered by any recording."""


class UnconfirmedError(ArchiveError):
    """The requested range is not fully confirmed."""


class MemoryLimitError(ArchiveError):
    """A sparse fetch would exceed the allowed additional peak memory."""


class ReadAmplificationError(ArchiveError):
    """A sparse fetch read more bytes than it asked for."""


_LITERAL_RE = re.compile(rb"\{(\d+)\}$")
_FETCH_RE = re.compile(rb"^(\d+) FETCH(?: |$)")
_UIDVALIDITY_RE = re.compile(rb"\[UIDVALIDITY (\d+)\]")
_RFC822_SIZE_RE = re.compile(rb"^RFC822\.SIZE$")
_SECTION_RE = re.compile(
    rb"^(BODY(?:\.PEEK)?\[(?P<section>[^\]]*)\])(?:<(?P<offset>\d+)(?:\.(?P<count>\d+))?>)?$",
    re.IGNORECASE,
)
_RFC822_PARTS = {
    b"RFC822": b"BODY[]",
    b"RFC822.HEADER": b"BODY[HEADER]",
    b"RFC822.TEXT": b"BODY[TEXT]",
    b"RFC822.MIME": b"BODY[MIME]",
}


def _to_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    return str(value).encode("ascii")


def _normalise_part(part: Any) -> bytes:
    part = _to_bytes(part).strip().upper()
    match = _SECTION_RE.match(part)
    if match:
        return match.group(1).upper()
    return part


def _part_and_range(field: bytes) -> Optional[Tuple[bytes, int, Optional[int]]]:
    """Return ``(part, offset, count)`` for a FETCH item holding body bytes."""
    field = field.upper()
    if field in _RFC822_PARTS:
        return _RFC822_PARTS[field], 0, None
    match = _SECTION_RE.match(field)
    if not match:
        return None
    offset = int(match.group("offset")) if match.group("offset") else 0
    count = int(match.group("count")) if match.group("count") else None
    return match.group(1).upper(), offset, count


@dataclasses.dataclass(frozen=True)
class Key:
    """Identity of a body part in a mailbox generation.

    ``uidvalidity`` may be ``None`` when the recordings do not contain enough
    information to establish a mailbox generation.  UIDs are only comparable
    when this value is the same (or explicitly unknown).
    """

    mailbox: str
    uidvalidity: Optional[int]
    uid: int
    part: bytes

    def __post_init__(self) -> None:
        object.__setattr__(self, "part", _normalise_part(self.part))

    def __str__(self) -> str:
        generation = "*" if self.uidvalidity is None else str(self.uidvalidity)
        return f"{self.mailbox or '-'}/{generation}/{self.uid}/{self.part.decode('ascii', 'replace')}"


@dataclasses.dataclass(frozen=True)
class SourceRef:
    """Where a fragment came from.

    ``literal`` and ``raw`` retain the original bytes so that a conflict,
    hole or multi-source result can be checked without re-running the
    recording.
    """

    replay_id: str
    seq: int
    field: bytes
    literal: bytes = dataclasses.field(repr=False)
    raw: bytes = dataclasses.field(repr=False)
    uid: Optional[int] = None
    uidvalidity: Optional[int] = None
    complete: bool = True

    def to_json(self) -> Dict[str, Any]:
        return {
            "replay_id": self.replay_id,
            "seq": self.seq,
            "field": self.field.decode("ascii"),
            "literal": _b64encode(self.literal),
            "raw": _b64encode(self.raw),
            "uid": self.uid,
            "uidvalidity": self.uidvalidity,
            "complete": self.complete,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "SourceRef":
        return cls(
            replay_id=data["replay_id"],
            seq=data["seq"],
            field=data["field"].encode("ascii"),
            literal=_b64decode(data["literal"]),
            raw=_b64decode(data["raw"]),
            uid=data.get("uid"),
            uidvalidity=data.get("uidvalidity"),
            complete=data.get("complete", True),
        )


@dataclasses.dataclass(frozen=True)
class Fragment:
    """A contiguous run of body bytes attributed to a :class:`Key`."""

    key: Key
    offset: int
    data: bytes = dataclasses.field(repr=False)
    source: SourceRef

    @property
    def end(self) -> int:
        return self.offset + len(self.data)


@dataclasses.dataclass(frozen=True)
class FetchEvent:
    """A single recorded untagged FETCH response."""

    replay_id: str
    mailbox: str
    uidvalidity: Optional[int]
    seq: int
    uid: Optional[int]
    fields: Dict[bytes, Any]
    literals: Dict[bytes, bytes] = dataclasses.field(repr=False)
    raw: bytes = dataclasses.field(repr=False)
    complete: bool = True

    def fragments(self) -> Iterator[Fragment]:
        key_prefix = Key(self.mailbox, self.uidvalidity, self.uid, b"")
        for field, literal in self.literals.items():
            body = _part_and_range(field)
            if body is None:
                continue
            part, offset, count = body
            data = literal if count is None else literal[:count]
            source = SourceRef(
                replay_id=self.replay_id,
                seq=self.seq,
                field=field,
                literal=literal,
                raw=self.raw,
                uid=self.uid,
                uidvalidity=self.uidvalidity,
                complete=self.complete,
            )
            yield Fragment(
                key=Key(
                    key_prefix.mailbox,
                    key_prefix.uidvalidity,
                    key_prefix.uid,
                    part,
                ),
                offset=offset,
                data=data,
                source=source,
            )


@dataclasses.dataclass
class Recording:
    """A parsed recording of one IMAP replay."""

    replay_id: str
    mailbox: str = ""
    uidvalidity: Optional[int] = None
    complete: bool = True
    events: List[FetchEvent] = dataclasses.field(default_factory=list)
    raw: bytes = dataclasses.field(default=b"", repr=False)

    def add_event(self, event: FetchEvent) -> None:
        self.events.append(event)
        event_uidvalidity = event.uidvalidity
        if event_uidvalidity is not None:
            self.uidvalidity = event_uidvalidity

    def fragments(self) -> Iterator[Fragment]:
        for event in self.events:
            if event.uid is None:
                continue
            yield from event.fragments()


@dataclasses.dataclass(frozen=True)
class SignedAnchor:
    """A reviewed mapping from an original receive position to a UID.

    ``replay_id`` scopes an anchor to one recording (useful when a sequence
    number later referred to another UID).  ``uidvalidity`` scopes it to a
    mailbox generation.  ``size`` optionally gives the expected total size of
    the full body (``BODY[]``), which lets :func:`reconcile` report trailing
    holes.
    """

    uid: int
    seq: Optional[int] = None
    mailbox: Optional[str] = None
    uidvalidity: Optional[int] = None
    replay_id: Optional[str] = None
    size: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class ConfirmedSegment:
    key: Key
    offset: int
    data: bytes = dataclasses.field(repr=False)
    sources: Tuple[SourceRef, ...] = ()
    complete_replays: Tuple[str, ...] = ()

    @property
    def end(self) -> int:
        return self.offset + len(self.data)

    @property
    def multiple_sources(self) -> bool:
        return len(self.sources) > 1

    @property
    def source_ambiguous(self) -> bool:
        """Bytes are agreed but their providing response is not unique."""

        return self.multiple_sources


@dataclasses.dataclass(frozen=True)
class Conflict:
    key: Key
    offset: int
    values: Tuple[bytes, ...]
    sources: Tuple[SourceRef, ...]

    @property
    def length(self) -> int:
        return min((len(value) for value in self.values), default=0)


@dataclasses.dataclass(frozen=True)
class Gap:
    key: Key
    offset: int
    length: Optional[int]

    @property
    def end(self) -> Optional[int]:
        return None if self.length is None else self.offset + self.length


@dataclasses.dataclass(frozen=True)
class Ignored:
    replay_id: str
    seq: Optional[int]
    uid: Optional[int]
    reason: str


@dataclasses.dataclass
class Reconciliation:
    """The result of reconciling a set of complete recordings."""

    confirmed: Tuple[ConfirmedSegment, ...] = ()
    conflicts: Tuple[Conflict, ...] = ()
    gaps: Tuple[Gap, ...] = ()
    ignored: Tuple[Ignored, ...] = ()

    @property
    def complete_replays(self) -> Tuple[str, ...]:
        return tuple(sorted({s.replay_id for s in self.confirmed for s in s.sources}))

    @property
    def ambiguous_sources(self) -> Tuple[ConfirmedSegment, ...]:
        return tuple(s for s in self.confirmed if s.multiple_sources)

    def segments(self, key: Key) -> Tuple[ConfirmedSegment, ...]:
        return tuple(s for s in self.confirmed if s.key == key)

    def conflicts_for(self, key: Key) -> Tuple[Conflict, ...]:
        return tuple(c for c in self.conflicts if c.key == key)

    def gaps_for(self, key: Key) -> Tuple[Gap, ...]:
        return tuple(g for g in self.gaps if g.key == key)

    def is_complete(self, key: Key, size: int) -> bool:
        """Return ``True`` when ``0..size`` is fully confirmed."""

        cursor = 0
        for segment in sorted(self.segments(key), key=lambda s: s.offset):
            if segment.offset != cursor:
                return False
            cursor = segment.end
        return cursor == size

    def bytes_for(self, key: Key) -> Optional[bytes]:
        """Return the complete confirmed part, or ``None`` if incomplete."""

        segments = sorted(self.segments(key), key=lambda s: s.offset)
        if not segments:
            return None
        cursor = 0
        out = bytearray()
        for segment in segments:
            if segment.offset != cursor:
                return None
            out.extend(segment.data)
            cursor = segment.end
        return bytes(out)

    def lookup(self, key: Key, offset: int, length: int) -> bytes:
        """Return a confirmed range or raise :class:`UnconfirmedError`."""

        data = query(self, key, offset, length)
        if data is None:
            raise UnconfirmedError(
                "no confirmed bytes for %s at offset %d" % (key, offset)
            )
        return data


def _b64encode(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def _b64decode(data: str) -> bytes:
    import base64

    return base64.b64decode(data.encode("ascii"))


def _iter_raw_responses(data: bytes) -> Iterator[Tuple[str, bytes, bytes]]:
    """Yield ``(name, records, raw)`` from a raw IMAP transcript.

    ``records`` use the same shape as the values returned by ``imaplib``:
    a list of ``bytes`` and ``(line, literal)`` items.
    Literal markers are only respected at the end of a line, as required by
    the IMAP protocol.
    """

    offset = 0
    total = len(data)
    while offset < total:
        start = offset
        records: List[Any] = []
        label: Optional[bytes] = None
        while True:
            eol = data.find(b"\r\n", offset)
            if eol < 0:
                raise ArchiveError("unterminated response line in recording")
            line = data[offset:eol]
            offset = eol + 2
            if label is None:
                label = line
                if line.startswith(b"* "):
                    line = line[2:]
                elif not line.startswith(b"* "):
                    # Tagged/continuation responses are retained verbatim.
                    yield _response_name(label), [line], data[start:offset]
                    break
            marker = _LITERAL_RE.search(line)
            if marker:
                size = int(marker.group(1))
                literal = data[offset : offset + size]
                if len(literal) != size:
                    raise ArchiveError("truncated literal in recording")
                offset += size
                records.append((bytes(line), literal))
                continue
            records.append(bytes(line))
            yield _response_name(label), records, data[start:offset]
            break


def _response_name(line: Any) -> str:
    if isinstance(line, tuple):
        line = line[0]
    if not isinstance(line, bytes):
        line = _to_bytes(line)
    parts = line.split(b" ", 2)
    if len(parts) < 2:
        return ""
    if parts[0] == b"*":
        if parts[1].isdigit() and len(parts) > 2:
            return parts[2].split(b" ", 1)[0].decode("ascii", "replace").upper()
        return parts[1].decode("ascii", "replace").upper()
    return parts[1].decode("ascii", "replace").upper()


def _records_from_imaplib(data: Sequence[Any]) -> Iterator[Tuple[str, bytes, List[Any]]]:
    """Yield response records from an ``imaplib``-style list.

    A single ``imaplib`` FETCH entry is one response; grouping literal
    continuation records is already done by ``imaplib``.
    """

    grouped: List[Any] = []
    raw_parts: List[bytes] = []
    for item in data:
        if isinstance(item, tuple):
            line, literal = item
        else:
            line, literal = item, None
        line_bytes = line if isinstance(line, bytes) else _to_bytes(line)
        if line_bytes.startswith(b"* "):
            if grouped:
                yield _response_name(grouped[0]), tuple(grouped), b"".join(raw_parts)
                grouped = []
                raw_parts = []
            grouped.append((line_bytes[2:], literal) if literal is not None else line_bytes)
            raw_parts.append(line_bytes + b"\r\n")
            if literal is not None:
                raw_parts.append(literal)
        else:
            if literal is not None:
                grouped.append((line_bytes, literal))
            else:
                grouped.append(line_bytes)
            raw_parts.append(line_bytes + b"\r\n")
            if literal is not None:
                raw_parts.append(literal)
            if not _continues_response(line_bytes):
                yield _response_name(grouped[0]), tuple(grouped), b"".join(raw_parts)
                grouped = []
                raw_parts = []
    if grouped:
        yield _response_name(grouped[0]), tuple(grouped), b"".join(raw_parts)


def _continues_response(line: bytes) -> bool:
    return bool(_LITERAL_RE.search(line))


def _literal_fields(records: Sequence[Any]) -> Dict[bytes, bytes]:
    """Extract ``field -> literal`` pairs from a FETCH response."""

    source = TokenSource(list(records))
    tokens = iter(source)
    try:
        next(tokens)  # sequence number
        next(tokens)  # opening "("
    except StopIteration:
        return {}

    fields: Dict[bytes, bytes] = {}
    depth = 1
    current_field: Optional[bytes] = None
    for token in tokens:
        if token == b"(":
            depth += 1
            current_field = None
            continue
        if token == b")":
            depth -= 1
            if depth == 0:
                break
            continue
        if depth != 1:
            continue
        if current_field is None:
            current_field = token
            continue
        if token[:1] == b"{":
            literal = source.current_literal
            if literal is not None:
                fields[current_field] = literal
            current_field = None
            continue
        current_field = None
    return fields


def _fetch_fields(records: Sequence[Any], seq: int) -> Dict[bytes, Any]:
    try:
        parsed = parse_fetch_response(list(records), normalise_times=False, uid_is_key=False)
    except Exception as exc:  # pragma: no cover - defensive conversion
        raise ArchiveError("invalid FETCH response: %s" % exc) from exc
    return dict(parsed.get(seq, {}))


def _parse_fetch_event(
    name: str,
    records: Sequence[Any],
    raw: bytes,
    recording: Recording,
    uidvalidity: Optional[int],
) -> Optional[FetchEvent]:
    if name != "FETCH" or not records:
        return None
    first = records[0]
    text = first[0] if isinstance(first, tuple) else first
    if not isinstance(text, bytes):
        text = _to_bytes(text)
    match = _FETCH_RE.match(text)
    if match:
        seq = int(match.group(1))
        # imaplib excludes the response name; feed the parser the same form.
        cleaned: List[Any] = []
        for index, record in enumerate(records):
            if isinstance(record, tuple):
                line, literal = record
            else:
                line, literal = record, None
            line_bytes = line if isinstance(line, bytes) else _to_bytes(line)
            if index == 0:
                line_bytes = line_bytes.replace(b" FETCH", b"", 1)
            cleaned.append((line_bytes, literal) if literal is not None else line_bytes)
        records = cleaned
    else:
        return None

    fields = _fetch_fields(records, seq)
    uid = fields.get(b"UID")
    if not isinstance(uid, int):
        uid = None
    literals = _literal_fields(records)
    return FetchEvent(
        replay_id=recording.replay_id,
        mailbox=recording.mailbox,
        uidvalidity=uidvalidity,
        seq=seq,
        uid=uid,
        fields=fields,
        literals=literals,
        raw=raw,
        complete=recording.complete,
    )


def parse_recording(
    data: Any,
    replay_id: str = "replay",
    mailbox: str = "",
    uidvalidity: Optional[int] = None,
    complete: bool = True,
) -> Recording:
    """Parse a raw transcript or ``imaplib`` record list into a recording."""

    recording = Recording(
        replay_id=replay_id,
        mailbox=mailbox,
        uidvalidity=uidvalidity,
        complete=complete,
        raw=data if isinstance(data, bytes) else b"",
    )
    current_uidvalidity = uidvalidity
    if isinstance(data, bytes):
        responses = _iter_raw_responses(data)
    else:
        responses = (
            (name, records, raw)
            for name, records, raw in _records_from_imaplib(data)
        )

    for name, records, raw in responses:
        if name == "OK":
            first = records[0]
            text = first[0] if isinstance(first, tuple) else first
            if not isinstance(text, bytes):
                text = _to_bytes(text)
            marker = _UIDVALIDITY_RE.search(text)
            if marker:
                current_uidvalidity = int(marker.group(1))
                recording.uidvalidity = current_uidvalidity
                continue
        event = _parse_fetch_event(name, records, raw, recording, current_uidvalidity)
        if event is not None:
            recording.add_event(event)
    return recording


def parse_transcript(
    data: Any,
    replay_id: str = "replay",
    mailbox: str = "",
    uidvalidity: Optional[int] = None,
    complete: bool = True,
) -> Recording:
    """Alias for :func:`parse_recording`."""

    return parse_recording(data, replay_id, mailbox, uidvalidity, complete)


def _anchor_candidates(
    recording: Recording,
    event: FetchEvent,
    anchors: Sequence[SignedAnchor],
) -> List[SignedAnchor]:
    candidates = [
        anchor
        for anchor in anchors
        if (anchor.mailbox is None or anchor.mailbox == recording.mailbox)
        and (anchor.uidvalidity is None or event.uidvalidity is None or anchor.uidvalidity == event.uidvalidity)
        and (anchor.replay_id is None or anchor.replay_id == recording.replay_id)
        and (anchor.seq is None or event.seq is None or anchor.seq == event.seq)
    ]
    return candidates


def _resolve_uid(
    recording: Recording,
    event: FetchEvent,
    anchors: Sequence[SignedAnchor],
) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """Resolve the event to ``(uid, uidvalidity, ignore_reason)``."""

    if event.uid is not None:
        for anchor in _anchor_candidates(recording, event, anchors):
            if anchor.uid != event.uid:
                return None, event.uidvalidity, "contradicts-signed-anchor"
        if event.uidvalidity is None:
            matching = [
                anchor for anchor in anchors
                if anchor.uid == event.uid
                and (anchor.replay_id is None or anchor.replay_id == recording.replay_id)
            ]
            if len({anchor.uidvalidity for anchor in matching}) == 1:
                event_uidvalidity = matching[0].uidvalidity
            else:
                event_uidvalidity = None
        else:
            event_uidvalidity = event.uidvalidity
        return event.uid, event_uidvalidity, None

    scoped = [
        anchor
        for anchor in _anchor_candidates(recording, event, anchors)
        if anchor.uidvalidity is None or event.uidvalidity is None or anchor.uidvalidity == event.uidvalidity
    ]
    uids = {anchor.uid for anchor in scoped}
    if len(uids) == 1:
        anchor = scoped[0]
        return next(iter(uids)), anchor.uidvalidity if anchor.uidvalidity is not None else event.uidvalidity, None
    if len(uids) > 1:
        return None, event.uidvalidity, "ambiguous-uid"
    return None, event.uidvalidity, "no-signed-uid"


def _expected_size(
    key: Key,
    anchors: Sequence[SignedAnchor],
    expected_sizes: Mapping[Key, int],
) -> Optional[int]:
    if key in expected_sizes:
        return expected_sizes[key]
    for anchor in anchors:
        if (
            anchor.uid == key.uid
            and (anchor.uidvalidity is None or key.uidvalidity is None or anchor.uidvalidity == key.uidvalidity)
            and (anchor.mailbox is None or anchor.mailbox == key.mailbox)
            and anchor.size is not None
        ):
            return anchor.size
    return None


def _fragment_observations(
    recordings: Sequence[Recording],
    anchors: Sequence[SignedAnchor],
    ignored: List[Ignored],
    include_incomplete: bool,
    target_uidvalidities: Optional[set] = None,
    target_mailbox: Optional[str] = None,
) -> Dict[Key, List[Fragment]]:
    observations: Dict[Key, List[Fragment]] = {}
    for recording in recordings:
        if not include_incomplete and not recording.complete:
            for event in recording.events:
                ignored.append(
                    Ignored(recording.replay_id, event.seq, event.uid, "incomplete-replay")
                )
            continue
        if target_mailbox is not None and recording.mailbox != target_mailbox:
            for event in recording.events:
                ignored.append(
                    Ignored(recording.replay_id, event.seq, event.uid, "other-mailbox")
                )
            continue
        for event in recording.events:
            if not event.literals:
                continue
            if (
                target_uidvalidities is not None
                and event.uidvalidity is not None
                and event.uidvalidity not in target_uidvalidities
            ):
                ignored.append(
                    Ignored(
                        recording.replay_id,
                        event.seq,
                        event.uid,
                        "stale-uidvalidity-%d" % event.uidvalidity,
                    )
                )
                continue
            uid, uidvalidity, reason = _resolve_uid(recording, event, anchors)
            if reason is not None:
                ignored.append(Ignored(recording.replay_id, event.seq, event.uid, reason))
                continue
            if uid is None:
                ignored.append(Ignored(recording.replay_id, event.seq, event.uid, "no-uid"))
                continue
            event_with_epoch = dataclasses.replace(event, uid=uid, uidvalidity=uidvalidity)
            for fragment in event_with_epoch.fragments():
                observations.setdefault(fragment.key, []).append(fragment)
    return observations


def _key_sort(key: "Key") -> Tuple[str, int, int, bytes]:
    return (
        key.mailbox,
        -1 if key.uidvalidity is None else key.uidvalidity,
        key.uid,
        key.part,
    )


def _interval_starts(fragments: Sequence[Fragment], size: Optional[int]) -> List[int]:
    starts = {0}
    if size is not None:
        starts.add(size)
    for fragment in fragments:
        starts.add(fragment.offset)
        starts.add(fragment.end)
    return sorted(starts)


def _value_at(
    fragments: Sequence[Fragment], offset: int, end: int
) -> Tuple[Optional[bytes], Tuple[SourceRef, ...]]:
    """Return the agreed bytes in ``[offset, end)`` or differing values."""

    values: List[bytes] = []
    sources: List[SourceRef] = []
    for fragment in fragments:
        if fragment.offset <= offset and fragment.end >= end:
            chunk = fragment.data[offset - fragment.offset : end - fragment.offset]
            if chunk not in values:
                values.append(chunk)
            if fragment.source not in sources:
                sources.append(fragment.source)
    if len(values) == 1:
        return values[0], tuple(sources)
    return None, tuple(sources)


def reconcile(
    recordings: Iterable[Recording],
    anchors: Iterable[SignedAnchor] = (),
    expected_sizes: Optional[Mapping[Key, int]] = None,
    include_incomplete: bool = False,
    target_uidvalidities: Optional[Iterable[int]] = None,
    target_mailbox: Optional[str] = None,
) -> Reconciliation:
    """Reconcile recordings into confirmed bytes, conflicts and gaps.

    Only complete recordings contribute by default.  A fragment is attributed
    to a UID through its own ``UID`` item or through a :class:`SignedAnchor`:
    an event without a UID and without a unique signed anchor is ignored rather
    than guessed.  *target_uidvalidities* (and optionally *target_mailbox*)
    restrict the mailbox generation: responses recorded under any other
    generation are reported as stale and never contribute bytes.
    """

    recordings = list(recordings)
    anchors = list(anchors)
    expected_sizes = dict(expected_sizes or {})
    targets = None if target_uidvalidities is None else set(target_uidvalidities)
    ignored: List[Ignored] = []
    observations = _fragment_observations(
        recordings,
        anchors,
        ignored,
        include_incomplete,
        targets,
        target_mailbox,
    )

    confirmed: List[ConfirmedSegment] = []
    conflicts: List[Conflict] = []
    gaps: List[Gap] = []
    for key, fragments in sorted(
        observations.items(), key=lambda item: _key_sort(item[0])
    ):
        ordered = sorted(fragments, key=lambda f: (f.offset, len(f.data)))
        size = _expected_size(key, anchors, expected_sizes)
        starts = _interval_starts(ordered, size)
        for start, end in zip(starts, starts[1:]):
            value, sources = _value_at(ordered, start, end)
            if not sources:
                gaps.append(Gap(key, start, end - start))
                continue
            if value is None:
                values: List[bytes] = []
                for fragment in ordered:
                    if fragment.offset <= start and fragment.end >= end:
                        chunk = fragment.data[start - fragment.offset : end - fragment.offset]
                        if chunk not in values:
                            values.append(chunk)
                prefix = 0
                shortest = min(len(chunk) for chunk in values)
                while prefix < shortest and len({chunk[prefix] for chunk in values}) == 1:
                    prefix += 1
                suffix = 0
                while (
                    suffix < shortest - prefix
                    and len({chunk[-1 - suffix] for chunk in values}) == 1
                ):
                    suffix += 1
                if prefix:
                    confirmed.append(
                        ConfirmedSegment(
                            key=key,
                            offset=start,
                            data=values[0][:prefix],
                            sources=sources,
                            complete_replays=tuple(
                                sorted({source.replay_id for source in sources})
                            ),
                        )
                    )
                conflict_offset = start + prefix
                conflict_length = shortest - prefix - suffix
                conflicts.append(
                    Conflict(
                        key,
                        conflict_offset,
                        tuple(chunk[prefix : prefix + conflict_length] for chunk in values),
                        sources,
                    )
                )
                if suffix:
                    confirmed.append(
                        ConfirmedSegment(
                            key=key,
                            offset=end - suffix,
                            data=values[0][-suffix:],
                            sources=sources,
                            complete_replays=tuple(
                                sorted({source.replay_id for source in sources})
                            ),
                        )
                    )
            else:
                confirmed.append(
                    ConfirmedSegment(
                        key=key,
                        offset=start,
                        data=value,
                        sources=sources,
                        complete_replays=tuple(
                            sorted({source.replay_id for source in sources})
                        ),
                    )
                )
        # A trailing hole is only known when the expected size is known.
        if size is not None and size > (starts[-1] if starts else 0):
            gaps.append(Gap(key, starts[-1], size - starts[-1]))

    # Merge adjacent confirmed segments when they came from the same sources.
    merged: List[ConfirmedSegment] = []
    for segment in sorted(confirmed, key=lambda s: (_key_sort(s.key), s.offset)):
        if merged and merged[-1].key == segment.key and merged[-1].end == segment.offset:
            previous = merged[-1]
            same_sources = previous.sources == segment.sources
            if same_sources:
                merged[-1] = ConfirmedSegment(
                    key=previous.key,
                    offset=previous.offset,
                    data=previous.data + segment.data,
                    sources=previous.sources,
                    complete_replays=previous.complete_replays,
                )
                continue
        merged.append(segment)

    merged_conflicts: List[Conflict] = []
    for conflict in sorted(conflicts, key=lambda c: (_key_sort(c.key), c.offset)):
        if merged_conflicts:
            previous = merged_conflicts[-1]
            if (
                previous.key == conflict.key
                and previous.end == conflict.offset
                and previous.values == conflict.values
                and previous.sources == conflict.sources
            ):
                merged_conflicts[-1] = Conflict(
                    key=previous.key,
                    offset=previous.offset,
                    values=tuple(previous.values[i] + conflict.values[i] for i in range(len(previous.values))),
                    sources=previous.sources,
                )
                continue
        merged_conflicts.append(conflict)

    merged_gaps: List[Gap] = []
    for gap in sorted(gaps, key=lambda g: (_key_sort(g.key), g.offset)):
        if merged_gaps:
            previous = merged_gaps[-1]
            if previous.key == gap.key and previous.end == gap.offset:
                merged_gaps[-1] = Gap(previous.key, previous.offset, (previous.length or 0) + (gap.length or 0))
                continue
        merged_gaps.append(gap)

    return Reconciliation(
        confirmed=tuple(merged),
        conflicts=tuple(merged_conflicts),
        gaps=tuple(merged_gaps),
        ignored=tuple(ignored),
    )


def query(reconciliation: Reconciliation, key: Key, offset: int, length: int) -> Optional[bytes]:
    """Return an exactly confirmed range, or ``None``.

    The call is all-or-nothing: overlapping conflicts, holes or a partial
    confirmation make it return ``None``.  Use :meth:`Reconciliation.lookup`
    to raise instead.
    """

    if offset < 0 or length < 0:
        raise ValueError("offset and length must not be negative")
    if length == 0:
        return b""
    end = offset + length
    if reconciliation.conflicts_for(key) or reconciliation.gaps_for(key):
        for conflict in reconciliation.conflicts_for(key):
            if conflict.offset < end and conflict.offset + conflict.length > offset:
                return None
        for gap in reconciliation.gaps_for(key):
            if gap.end is None or (gap.offset < end and gap.end > offset):
                return None
    out = bytearray()
    cursor = offset
    for segment in sorted(reconciliation.segments(key), key=lambda s: s.offset):
        if segment.end <= cursor:
            continue
        if segment.offset > cursor:
            return None
        take_start = cursor - segment.offset
        take_end = min(len(segment.data), end - segment.offset)
        if take_end <= take_start:
            continue
        out.extend(segment.data[take_start:take_end])
        cursor += take_end - take_start
        if cursor >= end:
            break
    return bytes(out) if len(out) == length else None


def confirmed_ranges(reconciliation: Reconciliation, key: Key) -> Tuple[ConfirmedSegment, ...]:
    """Return confirmed segments for *key* sorted by offset."""

    return tuple(sorted(reconciliation.segments(key), key=lambda s: s.offset))


def _key_json(key: Key) -> Dict[str, Any]:
    return {
        "mailbox": key.mailbox,
        "uidvalidity": key.uidvalidity,
        "uid": key.uid,
        "part": key.part.decode("ascii"),
    }


def _key_from_json(data: Mapping[str, Any]) -> Key:
    return Key(
        data.get("mailbox", ""),
        data.get("uidvalidity"),
        data["uid"],
        data["part"].encode("ascii"),
    )


def _segment_json(
    segment: ConfirmedSegment, blob: str, archive: "Archive"
) -> Dict[str, Any]:
    return {
        "key": _key_json(segment.key),
        "offset": segment.offset,
        "length": len(segment.data),
        "blob": blob,
        "sources": [_source_ref_json(source, archive) for source in segment.sources],
        "complete_replays": list(segment.complete_replays),
    }


def _source_ref_json(source: SourceRef, archive: "Archive") -> Dict[str, Any]:
    data = source.to_json()
    literal = data.pop("literal")
    raw = data.pop("raw")
    data["literal_object"] = archive._write_object(_b64decode(literal))
    data["raw_object"] = archive._write_object(_b64decode(raw))
    return data


def _source_ref_from_json(data: Mapping[str, Any], archive: "Archive") -> SourceRef:
    if "literal_object" in data:
        data = dict(data)
        data["literal"] = _b64encode(archive._read_object(data.pop("literal_object")))
        data["raw"] = _b64encode(archive._read_object(data.pop("raw_object")))
    return SourceRef.from_json(data)


class Archive:
    """An append-only, restart-safe store of reconciled recordings.

    Layout::

        <root>/
            objects/<sha256>       literal and fragment bytes
            replays/<replay>.json  parsed recording metadata
            versions/00000001.json reconciliation snapshot
            anchors.json           signed anchors

    Every :meth:`commit` writes a new immutable version.  Adding a late
    recording never rewrites earlier versions, so an old version remains
    queryable.
    """

    def __init__(self, root: Any, max_peak: int = 64 * 1024 * 1024):
        self.root = Path(root)
        self.max_peak = int(max_peak)
        self._recordings: List[Recording] = []
        self._anchors: List[SignedAnchor] = []
        self.root.mkdir(parents=True, exist_ok=True)
        for name in ("objects", "replays", "versions"):
            (self.root / name).mkdir(exist_ok=True)
        self._load()

    @property
    def recordings(self) -> Tuple[Recording, ...]:
        return tuple(self._recordings)

    @property
    def anchors(self) -> Tuple[SignedAnchor, ...]:
        return tuple(self._anchors)

    def _load(self) -> None:
        replays_dir = self.root / "replays"
        if not replays_dir.exists():
            return
        for path in sorted(replays_dir.glob("*.json")):
            data = json.loads(path.read_text())
            recording = Recording(
                replay_id=data["replay_id"],
                mailbox=data.get("mailbox", ""),
                uidvalidity=data.get("uidvalidity"),
                complete=data.get("complete", True),
                raw=_b64decode(data.get("raw", "")),
            )
            for event_data in data.get("events", []):
                fields = {
                    _decode_field_name(key): _decode_field(value)
                    for key, value in event_data.get("fields", {}).items()
                }
                literals = {
                    _decode_field_name(key): self._read_object(value)
                    for key, value in event_data.get("literals", {}).items()
                }
                recording.events.append(
                    FetchEvent(
                        replay_id=recording.replay_id,
                        mailbox=recording.mailbox,
                        uidvalidity=event_data.get("uidvalidity"),
                        seq=event_data["seq"],
                        uid=event_data.get("uid"),
                        fields=fields,
                        literals=literals,
                        raw=(
                            self._read_object(event_data["raw"])
                            if event_data.get("raw")
                            else b""
                        ),
                        complete=recording.complete,
                    )
                )
            self._recordings.append(recording)
        anchors_path = self.root / "anchors.json"
        if anchors_path.exists():
            self._anchors = [
                SignedAnchor(**anchor) for anchor in json.loads(anchors_path.read_text())
            ]

    def add_anchor(self, anchor: SignedAnchor) -> None:
        self._anchors.append(anchor)
        self._write_json(self.root / "anchors.json", [dataclasses.asdict(a) for a in self._anchors])

    def add_anchors(self, anchors: Iterable[SignedAnchor]) -> None:
        for anchor in anchors:
            self.add_anchor(anchor)

    def add_recording(self, recording: Recording) -> None:
        if any(r.replay_id == recording.replay_id for r in self._recordings):
            raise ArchiveError("replay %r already exists" % recording.replay_id)
        self._store_recording(recording)
        self._recordings.append(recording)

    def _store_recording(self, recording: Recording) -> None:
        events_json = []
        for event in recording.events:
            literals = {}
            for field, literal in event.literals.items():
                literals[_b64encode(field)] = self._write_object(literal)
            fields = {}
            for field, value in event.fields.items():
                if isinstance(value, bytes):
                    fields[_b64encode(field)] = {"kind": "bytes", "value": _b64encode(value)}
                else:
                    fields[_b64encode(field)] = {"kind": "value", "value": value}
            events_json.append(
                {
                    "seq": event.seq,
                    "uid": event.uid,
                    "uidvalidity": event.uidvalidity,
                    "fields": fields,
                    "literals": literals,
                    "raw": self._write_object(event.raw),
                }
            )
        data = {
            "replay_id": recording.replay_id,
            "mailbox": recording.mailbox,
            "uidvalidity": recording.uidvalidity,
            "complete": recording.complete,
            "raw": _b64encode(recording.raw) if recording.raw else "",
            "events": events_json,
        }
        self._write_json(
            self.root / "replays" / (recording.replay_id + ".json"),
            data,
        )

    def commit(
        self,
        expected_sizes: Optional[Mapping[Key, int]] = None,
        target_uidvalidities: Optional[Iterable[int]] = None,
        target_mailbox: Optional[str] = None,
    ) -> int:
        """Reconcile current recordings and persist a new version."""

        result = reconcile(
            self._recordings,
            self._anchors,
            expected_sizes,
            target_uidvalidities=target_uidvalidities,
            target_mailbox=target_mailbox,
        )
        number = self.latest_version + 1
        self._write_version(number, result)
        return number

    @property
    def latest_version(self) -> int:
        versions = sorted((self.root / "versions").glob("*.json"))
        if not versions:
            return 0
        return max(int(path.stem) for path in versions)

    def _write_version(self, number: int, result: Reconciliation) -> None:
        segments = []
        for segment in result.confirmed:
            blob = self._write_object(segment.data)
            segments.append(_segment_json(segment, blob, self))
        data = {
            "version": number,
            "created": _timestamp(),
            "complete_replays": list(result.complete_replays),
            "confirmed": segments,
            "conflicts": [
                {
                    "key": _key_json(conflict.key),
                    "offset": conflict.offset,
                    "values": [_b64encode(value) for value in conflict.values],
                    "sources": [
                        _source_ref_json(source, self) for source in conflict.sources
                    ],
                }
                for conflict in result.conflicts
            ],
            "gaps": [
                {"key": _key_json(gap.key), "offset": gap.offset, "length": gap.length}
                for gap in result.gaps
            ],
            "ignored": [dataclasses.asdict(item) for item in result.ignored],
        }
        self._write_json(self.root / "versions" / ("%08d.json" % number), data)

    def version(self, number: Optional[int] = None) -> Reconciliation:
        """Load a stored version (latest by default)."""

        if number is None:
            number = self.latest_version
        path = self.root / "versions" / ("%08d.json" % number)
        if not path.exists():
            raise ArchiveError("unknown archive version %r" % number)
        data = json.loads(path.read_text())
        confirmed = []
        for item in data.get("confirmed", []):
            confirmed.append(
                ConfirmedSegment(
                    key=_key_from_json(item["key"]),
                    offset=item["offset"],
                    data=self._read_object(item["blob"]),
                    sources=tuple(_source_ref_from_json(s, self) for s in item.get("sources", [])),
                    complete_replays=tuple(item.get("complete_replays", ())),
                )
            )
        conflicts = []
        for item in data.get("conflicts", []):
            conflicts.append(
                Conflict(
                    key=_key_from_json(item["key"]),
                    offset=item["offset"],
                    values=tuple(_b64decode(value) for value in item["values"]),
                    sources=tuple(_source_ref_from_json(s, self) for s in item.get("sources", [])),
                )
            )
        gaps = [
            Gap(_key_from_json(item["key"]), item["offset"], item.get("length"))
            for item in data.get("gaps", [])
        ]
        ignored = [
            Ignored(item["replay_id"], item.get("seq"), item.get("uid"), item["reason"])
            for item in data.get("ignored", [])
        ]
        return Reconciliation(
            confirmed=tuple(confirmed),
            conflicts=tuple(conflicts),
            gaps=tuple(gaps),
            ignored=tuple(ignored),
        )

    def query(
        self,
        key: Key,
        offset: int,
        length: int,
        version: Optional[int] = None,
    ) -> bytes:
        """Query confirmed bytes from *version* (latest by default).

        Only the object slices covering the requested range are read, so a
        sparse query against a version holding large attachment blobs does not
        pull unrelated bytes into memory.
        """

        if offset < 0 or length < 0:
            raise ValueError("offset and length must not be negative")
        if length == 0:
            return b""
        if version is None:
            version = self.latest_version
        data = self._version_metadata(version)
        end = offset + length
        segments = [
            item
            for item in data.get("confirmed", [])
            if _key_from_json(item["key"]) == key
        ]
        for gap in data.get("gaps", []):
            if _key_from_json(gap["key"]) != key:
                continue
            gap_end = (
                None if gap.get("length") is None else gap["offset"] + gap["length"]
            )
            if gap_end is None or (gap["offset"] < end and gap_end > offset):
                raise GapError("range %d..%d is not covered" % (offset, end))
        for conflict in data.get("conflicts", []):
            if _key_from_json(conflict["key"]) != key:
                continue
            conflict_len = len(_b64decode(conflict["values"][0]))
            if conflict["offset"] < end and conflict["offset"] + conflict_len > offset:
                raise ConflictError("range %d..%d contains conflicting bytes" % (offset, end))

        out = bytearray()
        cursor = offset
        for item in sorted(segments, key=lambda segment: segment["offset"]):
            segment_start = item["offset"]
            segment_end = segment_start + item["length"]
            if segment_end <= cursor:
                continue
            if segment_start > cursor:
                raise UnconfirmedError("unconfirmed hole at offset %d" % cursor)
            take_start = max(cursor, segment_start)
            take_end = min(end, segment_end)
            if take_end > take_start:
                out.extend(
                    self._read_object_slice(
                        item["blob"],
                        take_start - segment_start,
                        take_end - take_start,
                    )
                )
                cursor = take_end
            if cursor >= end:
                break
        if len(out) != length:
            raise UnconfirmedError(
                "only %d of %d requested bytes are confirmed" % (len(out), length)
            )
        return bytes(out)

    def _version_metadata(self, number: int) -> Mapping[str, Any]:
        path = self.root / "versions" / ("%08d.json" % number)
        if not path.exists():
            raise ArchiveError("unknown archive version %r" % number)
        return json.loads(path.read_text())

    def _read_object_slice(self, digest: str, offset: int, length: int) -> bytes:
        path = self.root / "objects" / digest
        if not path.exists():
            raise ArchiveError("missing archive object %r" % digest)
        with path.open("rb") as handle:
            handle.seek(offset)
            return handle.read(length)

    def _write_object(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / "objects" / digest
        if not path.exists():
            _atomic_write(path, data)
        return digest

    def _read_object(self, digest: str) -> bytes:
        path = self.root / "objects" / digest
        if not path.exists():
            raise ArchiveError("missing archive object %r" % digest)
        return path.read_bytes()

    def _write_json(self, path: Path, data: Any) -> None:
        _atomic_write(path, json.dumps(data, indent=2, sort_keys=True).encode("utf-8"))


def _decode_field_name(key: str) -> bytes:
    return _b64decode(key)


def _decode_field(value: Mapping[str, Any]) -> Any:
    if value.get("kind") == "bytes":
        return _b64decode(value["value"])
    return value.get("value")


def _timestamp() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


@dataclasses.dataclass(frozen=True)
class SparseFetchResult:
    """The result of :func:`sparse_fetch`."""

    key: Key
    data: bytes
    offsets: Tuple[int, ...]
    read_bytes: int
    peak_bytes: int
    replays: Tuple[str, ...] = ()
    verified: bool = False


def _split_ranges(ranges: Sequence[Tuple[int, int]], chunk_size: int) -> Iterator[Tuple[int, int]]:
    for offset, length in ranges:
        if offset < 0 or length < 0:
            raise ValueError("range offsets and lengths must not be negative")
        done = 0
        while done < length:
            take = min(chunk_size, length - done)
            yield offset + done, take
            done += take


def _find_literal(
    fetch_result: Mapping[int, Mapping[bytes, Any]], uid: int, part: bytes, offset: int
) -> Optional[bytes]:
    data = fetch_result.get(uid)
    if data is None:
        return None
    for field, value in data.items():
        body = _part_and_range(field)
        if body is None:
            continue
        candidate_part, candidate_offset, _ = body
        if candidate_part == part and candidate_offset == offset and isinstance(value, bytes):
            return value
    return None


def sparse_fetch(
    client: Any,
    uid: int,
    part: Any,
    ranges: Sequence[Tuple[int, int]],
    *,
    chunk_size: int = 1 << 20,
    max_peak: int = 64 << 20,
    verify: Any = None,
    mailbox: str = "",
    uidvalidity: Optional[int] = None,
    replays: Sequence[str] = (),
) -> SparseFetchResult:
    """Fetch only *ranges* of a message part.

    Each request is split into chunks no larger than *chunk_size* and is
    issued as ``BODY[part]<offset.count>``.  The implementation refuses to
    assemble a result larger than *max_peak* and rejects a response whose
    literal is larger than the requested chunk, which catches accidental
    full-attachment fetches.

    *verify* may be the original message as ``bytes``, a path to it, or a
    callable ``(offset, length) -> bytes``.  Only the requested ranges are
    read from a path.
    """

    part = _normalise_part(part)
    if any(token in part for token in (b"<", b">")) or not part.startswith(b"BODY"):
        raise ValueError("part must be a body section, e.g. 'BODY[]'")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if max_peak <= 0:
        raise ValueError("max_peak must be positive")
    if not ranges:
        return SparseFetchResult(Key(mailbox, uidvalidity, uid, part), b"", (), 0, 0, replays)

    requested = sum(length for _, length in ranges)
    if requested > max_peak:
        raise MemoryLimitError(
            "requested %d bytes exceeds the %d byte peak limit" % (requested, max_peak)
        )

    verify_reader = _make_verify_reader(verify)
    out = bytearray()
    read_bytes = 0
    peak = 0
    verified = verify_reader is not None
    for offset, length in _split_ranges(ranges, chunk_size):
        selector = part.decode("ascii") + "<%d.%d>" % (offset, length)
        response = client.fetch([uid], [selector])
        literal = _find_literal(response, uid, part, offset)
        if literal is None:
            raise GapError("server did not return %s for UID %s" % (selector, uid))
        if len(literal) > length:
            raise ReadAmplificationError(
                "requested %d bytes at %d but response contained %d"
                % (length, offset, len(literal))
            )
        read_bytes += len(literal)
        if verify_reader is not None:
            expected = verify_reader(offset, len(literal))
            if expected != literal:
                raise ConflictError(
                    "fetched bytes differ from the original message at offset %d" % offset
                )
        out.extend(literal)
        peak = max(peak, len(out), len(literal) + len(out))
        if len(out) > max_peak:
            raise MemoryLimitError(
                "assembling %d bytes would exceed the %d byte peak limit"
                % (len(out), max_peak)
            )
    key = Key(mailbox, uidvalidity, uid, part)
    return SparseFetchResult(
        key=key,
        data=bytes(out),
        offsets=tuple(offset for offset, _ in ranges),
        read_bytes=read_bytes,
        peak_bytes=peak,
        replays=tuple(replays),
        verified=verified,
    )


def _make_verify_reader(verify: Any):
    if verify is None:
        return None
    if callable(verify):
        return verify
    if isinstance(verify, (bytes, bytearray, memoryview)):
        data = bytes(verify)
        return lambda offset, length: data[offset : offset + length]
    path = Path(verify)
    if not path.exists():
        raise ArchiveError("original message not found: %s" % path)

    def read(offset: int, length: int) -> bytes:
        with path.open("rb") as handle:
            handle.seek(offset)
            return handle.read(length)

    return read
