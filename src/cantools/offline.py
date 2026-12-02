"""Offline, channel-aware reading of already recorded CAN logs.

Regular database merging collapses several DBC files into one lookup
table, optionally behind a frame id mask. Frames whose masked ids
collide then share a single message definition, so sensor signals get
shifted between channels. This module keeps every approved dictionary
separate instead and selects a dictionary from the facts carried by
each recorded frame:

* the physical channel,
* the original, unmasked frame id,
* the standard/extended frame flag, and
* the time segment in which the frame was recorded.

The frame id mask is never used for decoding. It is only applied when
frames are summarized into device families for reports. When the
channel is missing, every dictionary that can read the frame is
reported; if two of them yield different values, the frame is marked as
pending review instead of silently preferring one based on dictionary
load order.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from . import database as database_module
from .database.errors import DecodeError

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from .database.can.database import Database
    from .database.can.message import Message

# Every frame id is masked with the full 29-bit extended id space when
# no report mask is configured, i.e. the family equals the frame id.
DEFAULT_FRAME_ID_MASK = 0x1fffffff


@dataclass(frozen=True)
class ChannelDictionary:
    """An approved dictionary and the scope in which it may be used.

    :param database: The parsed dictionary.
    :param source: Origin of the dictionary, e.g. its file name or an
                   approved version label. Reported with every decoded
                   value.
    :param channel: Physical channel the dictionary applies to, or
                    ``None`` for a channel-independent dictionary.
    :param start: First relative timestamp (inclusive) of the approved
                  segment, or ``None`` if it starts with the log.
    :param end: First relative timestamp (exclusive) after the approved
                segment, or ``None`` if it ends with the log.
    """

    database: Database
    source: str
    channel: str | None = None
    start: float | None = None
    end: float | None = None

    def covers(self, timestamp: float | None) -> bool:
        if self.start is not None or self.end is not None:
            if timestamp is None:
                # A frame without a timestamp cannot be placed inside a
                # time-scoped segment.
                return False
            if self.start is not None and timestamp < self.start:
                return False
            if self.end is not None and timestamp >= self.end:
                return False

        return True

    def accepts_channel(self, channel: str | None) -> bool:
        # A frame without a channel label may be read by any dictionary.
        return channel is None or self.channel is None or self.channel == channel


@dataclass(frozen=True)
class OfflineLogEntry:
    """One raw frame of the synthetic offline log."""

    sequence: int
    timestamp: float | None
    channel: str | None
    frame_id: int
    is_extended_frame: bool
    data: bytes
    raw_line: str


@dataclass(frozen=True)
class Interpretation:
    """One readable explanation of a recorded frame.

    :param message_name: Name of the dictionary message that matched.
    :param field: Name of the decoded signal.
    :param value: Decoded (scaled) signal value.
    :param dictionary_source: Origin of the dictionary used.
    """

    message_name: str
    field: str
    value: object
    dictionary_source: str


@dataclass(frozen=True)
class OfflineDecodedFrame:
    """Decoding result for one recorded frame.

    The original frame number, channel, frame id, extended flag and
    payload are preserved untouched. ``family`` is the report-only device
    family derived from the frame id mask and is never used to select a
    dictionary.
    """

    sequence: int
    timestamp: float | None
    channel: str | None
    frame_id: int
    is_extended_frame: bool
    data: bytes
    family: int
    interpretations: list[Interpretation] = field(default_factory=list)
    pending: bool = False
    undecodable: bool = False


class OfflineLogParseError(ValueError):
    """Raised when a synthetic offline log line cannot be parsed."""


class OfflineLogParser:
    """Parser for the local synthetic offline log format.

    One frame per line, fields separated by whitespace::

        <frame number> <timestamp|-> <channel|-> <std|ext> <frame id> <data bytes...>

    Example::

        1 0.000 canA std 121 03
        2 0.010 - ext 122 03 ff

    The frame number counts every frame in the log, including frames
    that no approved dictionary can read. ``-`` stands for a missing
    timestamp or physical channel. The frame id is hexadecimal and the
    remaining tokens are the payload as hexadecimal bytes.
    """

    def parse_line(self, line: str) -> OfflineLogEntry | None:
        text = line.strip()
        if not text or text.startswith('#'):
            return None

        parts = text.split()
        if len(parts) < 5:
            raise OfflineLogParseError(
                f"Expected at least 5 fields (frame number, timestamp, "
                f"channel, frame format, frame id), got: {line!r}")

        number_text, timestamp_text, channel_text, format_text, frame_id_text, *data_text = parts

        try:
            sequence = int(number_text)
        except ValueError as exc:
            raise OfflineLogParseError(
                f"Invalid frame number {number_text!r} in {line!r}") from exc

        timestamp = None if timestamp_text == '-' else float(timestamp_text)
        channel = None if channel_text == '-' else channel_text

        frame_format = format_text.lower()
        if frame_format in ('std', 'standard'):
            is_extended_frame = False
        elif frame_format in ('ext', 'extended'):
            is_extended_frame = True
        else:
            raise OfflineLogParseError(
                f"Frame format must be 'std' or 'ext', got {format_text!r} "
                f"in {line!r}")

        try:
            frame_id = int(frame_id_text, 16)
        except ValueError as exc:
            raise OfflineLogParseError(
                f"Invalid hexadecimal frame id {frame_id_text!r} in "
                f"{line!r}") from exc

        try:
            data = bytes(int(byte, 16) for byte in data_text)
        except ValueError as exc:
            raise OfflineLogParseError(
                f"Invalid hexadecimal payload {data_text!r} in {line!r}") from exc

        return OfflineLogEntry(
            sequence=sequence,
            timestamp=timestamp,
            channel=channel,
            frame_id=frame_id,
            is_extended_frame=is_extended_frame,
            data=data,
            raw_line=line.rstrip('\r\n'))

    def parse_stream(self, stream: Iterable[str]) -> Iterator[OfflineLogEntry]:
        for line in stream:
            entry = self.parse_line(line)
            if entry is not None:
                yield entry

    def parse_file(self, path: str | os.PathLike[str]) -> list[OfflineLogEntry]:
        with open(path, encoding='utf-8') as fin:
            return list(self.parse_stream(fin))


class OfflineDictionaryRegistry:
    """Approved dictionaries kept separately, scoped by channel and time."""

    def __init__(self, frame_id_mask: int = DEFAULT_FRAME_ID_MASK) -> None:
        self.frame_id_mask = frame_id_mask
        self._dictionaries: list[ChannelDictionary] = []

    @property
    def dictionaries(self) -> list[ChannelDictionary]:
        return list(self._dictionaries)

    def add_database(self,
                     database: Database,
                     source: str,
                     channel: str | None = None,
                     start: float | None = None,
                     end: float | None = None) -> None:
        """Register an already parsed, approved dictionary."""

        self._dictionaries.append(ChannelDictionary(
            database=database,
            source=source,
            channel=channel,
            start=start,
            end=end))

    def add_dbc_string(self,
                       string: str,
                       source: str,
                       channel: str | None = None,
                       start: float | None = None,
                       end: float | None = None,
                       strict: bool = True) -> None:
        """Register an approved dictionary given as a DBC string."""

        database = cast('Database', database_module.load_string(
            string, 'dbc', strict=strict))
        self.add_database(database, source, channel, start, end)

    def add_dbc_file(self,
                     path: str | os.PathLike[str],
                     channel: str | None = None,
                     start: float | None = None,
                     end: float | None = None,
                     encoding: str = 'cp1252') -> None:
        """Register an approved dictionary loaded from a local DBC file."""

        database = cast('Database',
                        database_module.load_file(path, encoding=encoding))
        self.add_database(database,
                          source=os.path.basename(os.fspath(path)),
                          channel=channel,
                          start=start,
                          end=end)

    def family(self, frame_id: int) -> int:
        """Device family used in reports. Never used for decoding."""

        return frame_id & self.frame_id_mask

    def candidates(self, entry: OfflineLogEntry) -> list[ChannelDictionary]:
        """Dictionaries whose channel and time scope fit the frame."""

        return [
            approved
            for approved in self._dictionaries
            if approved.accepts_channel(entry.channel)
            and approved.covers(entry.timestamp)]


class OfflineLogReader:
    """Decodes synthetic offline logs against an approved registry."""

    def __init__(self,
                 registry: OfflineDictionaryRegistry,
                 decode_choices: bool = True) -> None:
        self.registry = registry
        self.decode_choices = decode_choices

    def _lookup_message(self,
                        approved: ChannelDictionary,
                        entry: OfflineLogEntry) -> Message | None:
        try:
            message = approved.database.get_message_by_frame_id(
                entry.frame_id,
                force_extended_id=entry.is_extended_frame)
        except KeyError:
            return None

        # get_message_by_frame_id() shares one lookup table for both
        # frame formats, so verify the recorded format explicitly. A
        # standard frame must never borrow an extended dictionary.
        if message.is_extended_frame != entry.is_extended_frame:
            return None

        return message

    def decode_entry(self, entry: OfflineLogEntry) -> OfflineDecodedFrame:
        interpretations: list[Interpretation] = []
        value_signatures: set[tuple[tuple[str, str], ...]] = set()

        for approved in self.registry.candidates(entry):
            message = self._lookup_message(approved, entry)
            if message is None:
                continue

            try:
                decoded = message.decode(
                    entry.data,
                    decode_choices=self.decode_choices)
            except DecodeError:
                continue

            if not isinstance(decoded, dict):
                # Container messages return a list and are not part of
                # the offline log format; leave them unread here.
                continue

            # repr() keeps the signature hashable when decoded choices
            # produce NamedSignalValue instances, which define __eq__
            # without __hash__.
            signature = tuple(
                sorted((name, repr(value))
                       for name, value in decoded.items()))
            value_signatures.add(signature)
            for field_name, value in decoded.items():
                interpretations.append(Interpretation(
                    message_name=message.name,
                    field=field_name,
                    value=value,
                    dictionary_source=approved.source))

        return OfflineDecodedFrame(
            sequence=entry.sequence,
            timestamp=entry.timestamp,
            channel=entry.channel,
            frame_id=entry.frame_id,
            is_extended_frame=entry.is_extended_frame,
            data=entry.data,
            family=self.registry.family(entry.frame_id),
            interpretations=interpretations,
            # Different decoded values stay open for review; load order
            # is never used to pick a winner.
            pending=len(value_signatures) > 1,
            undecodable=not interpretations)

    def read_stream(self, stream: Iterable[str]) -> list[OfflineDecodedFrame]:
        parser = OfflineLogParser()
        return [self.decode_entry(entry)
                for entry in parser.parse_stream(stream)]

    def read_file(self, path: str | os.PathLike[str]) -> list[OfflineDecodedFrame]:
        parser = OfflineLogParser()
        return [self.decode_entry(entry)
                for entry in parser.parse_file(path)]

    def family_summary(self,
                       frames: Iterable[OfflineDecodedFrame]) -> dict[int, int]:
        """Count frames per device family (masked frame id)."""

        summary: dict[int, int] = {}
        for frame in frames:
            summary[frame.family] = summary.get(frame.family, 0) + 1

        return dict(sorted(summary.items()))
