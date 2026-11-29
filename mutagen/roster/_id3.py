# Copyright (C) 2026  Mutagen contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Byte preserving access to the ``TXXX:ROSTER`` frame.

Only plain ID3v2.3 tags without an extended header and without the
whole-tag unsynchronisation flag are handled.  Rewriting replaces the
single ``TXXX:ROSTER`` frame and consumes or restores trailing zero
padding so that the tag size, the bytes following the tag and therefore
the offset of the first audio frame never change.
"""

import json
import os
import stat
import struct
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Tuple

from mutagen._util import MutagenError


ROSTER_DESC = "ROSTER"
ROSTER_FRAME_ID = b"TXXX"


class RosterError(MutagenError):
    """Base error for roster operations."""


class RosterFormatError(RosterError):
    """The file or roster value does not follow the supported format."""


class RosterConflictError(RosterError):
    """A value cannot be represented without changing the tag layout."""


@dataclass(frozen=True)
class RawFrame:
    frame_id: bytes
    flags: int
    data: bytes
    raw: bytes
    offset: int


@dataclass(frozen=True)
class RosterTagInfo:
    path: str
    version: Tuple[int, int, int]
    flags: int
    tag_size: int
    padding: int
    frames: Tuple[RawFrame, ...]
    roster_frame: Optional[RawFrame]
    roster_text: Optional[str]
    tpe1_text: Optional[str]
    tpe1_groups: Tuple[str, ...]
    audio_offset: int
    audio_size: int
    total_size: int


def _syncsafe_to_int(data: bytes) -> int:
    if len(data) != 4:
        raise RosterFormatError("ID3 size is not four bytes")
    if any(byte & 0x80 for byte in data):
        raise RosterFormatError("ID3 size is not syncsafe")
    return ((data[0] & 0x7F) << 21) | ((data[1] & 0x7F) << 14) | \
        ((data[2] & 0x7F) << 7) | (data[3] & 0x7F)


def _decode_txxx(data: bytes) -> Tuple[str, List[str]]:
    """Return ``(description, values)`` for a TXXX frame payload."""

    if not data:
        raise RosterFormatError("empty TXXX frame")
    encoding = data[0]
    body = data[1:]
    if encoding == 0:
        terminator = b"\x00"
        codec = "latin-1"
        pair = 1
    elif encoding == 3:
        terminator = b"\x00"
        codec = "utf-8"
        pair = 1
    elif encoding in (1, 2):
        terminator = b"\x00\x00"
        codec = "utf-16" if encoding == 1 else "utf-16-be"
        pair = 2
    else:
        raise RosterFormatError("unsupported TXXX encoding %r" % encoding)

    if pair == 1:
        end = body.find(terminator)
        if end < 0:
            raise RosterFormatError("unterminated TXXX description")
        desc_raw = body[:end]
        rest = body[end + 1:]
    else:
        end = -1
        for offset in range(0, len(body) - 1, 2):
            if body[offset:offset + 2] == terminator:
                end = offset
                break
        if end < 0:
            raise RosterFormatError("unterminated TXXX description")
        desc_raw = body[:end]
        rest = body[end + 2:]

    try:
        desc = desc_raw.decode(codec, "strict")
    except UnicodeDecodeError as exc:
        raise RosterFormatError("invalid TXXX description: %s" % exc)

    values = []
    while rest:
        if pair == 1:
            end = rest.find(terminator)
            if end < 0:
                chunk = rest
                rest = b""
            else:
                chunk = rest[:end]
                rest = rest[end + 1:]
        else:
            end = -1
            for offset in range(0, len(rest) - 1, 2):
                if rest[offset:offset + 2] == terminator:
                    end = offset
                    break
            if end < 0:
                chunk = rest
                rest = b""
            else:
                chunk = rest[:end]
                rest = rest[end + 2:]
        if not chunk and not rest:
            break
        try:
            values.append(chunk.decode(codec, "strict"))
        except UnicodeDecodeError as exc:
            raise RosterFormatError("invalid TXXX value: %s" % exc)

    return desc, values


def _build_txxx(value: str) -> bytes:
    """Build an uncompressed Latin-1 TXXX:ROSTER frame."""

    try:
        encoded = value.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise RosterFormatError(
            "ROSTER value cannot be stored as Latin-1: %s" % exc)
    payload = b"\x00" + ROSTER_DESC.encode("latin-1") + b"\x00" + \
        encoded + b"\x00"
    header = ROSTER_FRAME_ID + struct.pack(">LH", len(payload), 0)
    return header + payload


def _parse_frames(data: bytes, tag_end: int) -> Tuple[List[RawFrame], int]:
    frames = []
    offset = 10
    while offset + 10 <= tag_end:
        header = data[offset:offset + 10]
        if header[:1] == b"\x00":
            break
        frame_id = header[:4]
        if not (frame_id.isalnum() and frame_id.isupper()):
            raise RosterFormatError(
                "invalid frame id %r at offset %d" % (frame_id, offset))
        size = struct.unpack(">L", header[4:8])[0]
        flags = struct.unpack(">H", header[8:10])[0]
        end = offset + 10 + size
        if end > tag_end:
            raise RosterFormatError(
                "frame %r extends past the ID3 tag" %
                frame_id.decode("ascii", "replace"))
        frames.append(RawFrame(
            frame_id=frame_id,
            flags=flags,
            data=data[offset + 10:end],
            raw=data[offset:end],
            offset=offset,
        ))
        offset = end

    padding = data[offset:tag_end]
    if padding and any(padding):
        raise RosterFormatError("non-zero bytes in ID3 padding")
    return frames, tag_end - offset


def _read_tpe1(path: str) -> Optional[str]:
    # Imported lazily to keep this module usable while mutagen.id3 imports
    # its own helpers.
    from mutagen.id3 import ID3

    try:
        tags = ID3(path, translate=False, load_v1=False)
    except Exception as exc:
        raise RosterFormatError("cannot read ID3 tag: %s" % exc)
    if tags.version[:2] != (2, 3):
        raise RosterFormatError(
            "only ID3v2.3 is supported, found %s" % (tags.version,))
    frames = tags.getall("TPE1")
    if not frames:
        return None
    text = frames[0].text
    return text[0] if text else None


def inspect_audio(path: str) -> RosterTagInfo:
    """Read the roster relevant parts of an ID3v2.3 MP3."""

    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise RosterError("cannot read %r: %s" % (path, exc))

    if len(data) < 10 or data[:3] != b"ID3":
        raise RosterFormatError("%r has no ID3v2 tag" % path)

    major, revision, flags = data[3], data[4], data[5]
    if major != 3:
        raise RosterFormatError(
            "only ID3v2.3 is supported, found ID3v2.%d.%d" %
            (major, revision))
    if flags & 0x80:
        raise RosterFormatError("whole-tag unsynchronisation is unsupported")
    if flags & 0x40:
        raise RosterFormatError("extended ID3 headers are unsupported")

    tag_size = _syncsafe_to_int(data[6:10]) + 10
    if tag_size > len(data):
        raise RosterFormatError("truncated ID3 tag")

    frames, padding = _parse_frames(data, tag_size)
    roster_frame = None
    roster_text = None
    roster_count = 0
    for frame in frames:
        if frame.frame_id != ROSTER_FRAME_ID:
            continue
        # A malformed unrelated TXXX frame must not make the file
        # unreadable; only the ROSTER description matters here.
        try:
            desc, values = _decode_txxx(frame.data)
        except RosterFormatError:
            continue
        if desc != ROSTER_DESC:
            continue
        roster_count += 1
        roster_frame = frame
        if roster_count > 1:
            raise RosterFormatError("multiple TXXX:ROSTER frames")
        if frame.flags & 0xE0:
            raise RosterFormatError(
                "compressed, encrypted or grouped ROSTER frames are "
                "unsupported")
        if frame.data[:1] != b"\x00":
            raise RosterFormatError("ROSTER must use Latin-1")
        if len(values) != 1:
            raise RosterFormatError(
                "ROSTER must contain exactly one text value")
        roster_text = values[0]

    # Reopen through Mutagen as well, so the public roster value is always
    # the one Mutagen's TXXX:ROSTER view reports.  The raw parse above is
    # what guarantees byte-preserving rewrites.
    if roster_frame is not None:
        roster_text = read_roster_value(path)

    tpe1_text = _read_tpe1(path)
    groups = tuple(tpe1_text.split("/")) if tpe1_text is not None else ()

    return RosterTagInfo(
        path=path,
        version=(2, major, revision),
        flags=flags,
        tag_size=tag_size,
        padding=padding,
        frames=tuple(frames),
        roster_frame=roster_frame,
        roster_text=roster_text,
        tpe1_text=tpe1_text,
        tpe1_groups=groups,
        audio_offset=tag_size,
        audio_size=len(data) - tag_size,
        total_size=len(data),
    )


def read_roster_value(path: str) -> str:
    """Reopen a file with Mutagen and return its unique ROSTER text value."""

    from mutagen.id3 import ID3

    try:
        tags = ID3(path, translate=False, load_v1=False)
    except Exception as exc:
        raise RosterFormatError("cannot read ID3 tag: %s" % exc)
    if tags.version[:2] != (2, 3):
        raise RosterFormatError(
            "only ID3v2.3 is supported, found %s" % (tags.version,))
    frames = tags.getall("TXXX:ROSTER")
    if len(frames) != 1:
        raise RosterFormatError(
            "%r must contain exactly one TXXX:ROSTER frame" % path)
    frame = frames[0]
    if len(frame.text) != 1:
        raise RosterFormatError(
            "TXXX:ROSTER must contain exactly one text value")
    if frame.encoding != 0:
        raise RosterFormatError("TXXX:ROSTER must use Latin-1")
    return frame.text[0]


def read_tpe1_groups(path: str) -> List[str]:
    """Return the old registration tool's grouping for a file.

    The legacy rule takes the first text value of the ID3v2.3 TPE1 frame
    and splits it on the half-width ``/`` character.
    """

    info = inspect_audio(path)
    return list(info.tpe1_groups)


def serialize_names(names: List[str]) -> str:
    """Serialize a roster list as a compact JSON string array."""

    if not isinstance(names, (list, tuple)):
        raise RosterFormatError("roster value must be a list of names")
    for name in names:
        if not isinstance(name, str):
            raise RosterFormatError("roster names must be strings")
    try:
        value = json.dumps(
            list(names), ensure_ascii=False, separators=(",", ":"))
        value.encode("latin-1")
    except (TypeError, UnicodeEncodeError) as exc:
        raise RosterFormatError(
            "roster names cannot be stored as Latin-1: %s" % exc)
    return value


def parse_names(value: str) -> List[str]:
    """Parse a non-alias roster value."""

    try:
        names = json.loads(value)
    except ValueError as exc:
        raise RosterFormatError("invalid JSON roster value: %s" % exc)
    if not isinstance(names, list):
        raise RosterFormatError("roster value must be a JSON string array")
    if any(not isinstance(name, str) for name in names):
        raise RosterFormatError("roster value must contain only strings")
    return names


def resolve_roster_value(value: str, lookup) -> List[str]:
    """Resolve an alias or an inline JSON roster list.

    ``lookup`` is called with an alias including its leading ``@`` and
    must return a list of names.
    """

    if value.startswith("@"):
        result = lookup(value)
        if not isinstance(result, list) or \
                any(not isinstance(name, str) for name in result):
            raise RosterFormatError(
                "alias %r does not resolve to a list of names" % value)
        return list(result)
    return parse_names(value)


def _tag_prefix(data: bytes) -> bytes:
    return data[:10]


def rewrite_roster_value(path: str, value: str) -> RosterTagInfo:
    """Atomically replace the ROSTER value without moving the audio.

    Every other frame's raw bytes and relative order are preserved.  The
    difference in ROSTER frame size is taken from, or returned to, the
    trailing zero padding so the total tag size is unchanged.  If the file
    has no ROSTER frame yet, one is appended before the padding.
    """

    info = inspect_audio(path)
    new_frame = _build_txxx(value)
    old_frame = info.roster_frame

    if old_frame is None:
        delta = len(new_frame)
    else:
        delta = len(new_frame) - len(old_frame.raw)
    new_padding = info.padding - delta
    if new_padding < 0:
        raise RosterConflictError(
            "ROSTER value %r needs %d more bytes, only %d bytes of padding "
            "are available" % (value, -new_padding, info.padding))

    with open(path, "rb") as handle:
        data = handle.read()

    pieces = []
    replaced = False
    for frame in info.frames:
        if old_frame is not None and frame.offset == old_frame.offset:
            pieces.append(new_frame)
            replaced = True
        else:
            pieces.append(frame.raw)
    if old_frame is None:
        pieces.append(new_frame)
    body = b"".join(pieces) + b"\x00" * new_padding
    tag = _tag_prefix(data) + body
    if len(tag) != info.tag_size:
        raise RosterError(
            "internal error: tag size changed from %d to %d" %
            (info.tag_size, len(tag)))
    new_data = tag + data[info.audio_offset:]

    _atomic_write(path, new_data, info)
    return inspect_audio(path)


def _atomic_write(path: str, data: bytes, info: RosterTagInfo) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    fd, temp_path = tempfile.mkstemp(
        prefix=".mutagen-roster-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            mode = None
        if mode is not None:
            os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def check_preserved(before: RosterTagInfo, after: RosterTagInfo) -> None:
    """Check the invariants promised by :func:`rewrite_roster_value`."""

    if before.tpe1_text != after.tpe1_text:
        raise RosterError("TPE1 changed during roster rewrite")
    if before.audio_offset != after.audio_offset:
        raise RosterError("audio offset changed during roster rewrite")
    if before.audio_size != after.audio_size:
        raise RosterError("audio size changed during roster rewrite")
    before_frames = [
        (frame.frame_id, frame.flags, frame.data)
        for frame in before.frames
        if frame is not before.roster_frame
    ]
    after_frames = [
        (frame.frame_id, frame.flags, frame.data)
        for frame in after.frames
        if frame is not after.roster_frame
    ]
    if before_frames != after_frames:
        raise RosterError("non-ROSTER frames changed during roster rewrite")
