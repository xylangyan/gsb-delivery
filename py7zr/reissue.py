"""Local manifest re-issue support for 7z archives.

The archival workflow behind this module is narrow and deliberately conservative:

* An existing ``.7z`` archive is accepted only when py7zr can open it, the
  header database is stored as a *plain* (uncompressed, unencrypted)
  ``kHeader`` block in the file, member names are inline and unencrypted,
  and every time property that is touched lives as a raw TLV inside the
  ``FilesInfo`` section.
* Only the three Windows ``FILETIME`` properties -- creation (``kCTime``),
  last access (``kATime``) and last write (``kMTime``) -- are rewritten.
* Every compressed packed stream (the archived *正文*/payload bands) is
  copied byte-for-byte.  The new header may have a different length, so the
  signature header's ``NextHeaderSize``/``NextHeaderCRC`` and the
  ``StartHeaderCRC`` are recomputed; ``NextHeaderOffset`` and every
  ``MainStreamsInfo`` value stay unchanged.

A re-issue is published atomically: the complete new archive is built in a
temporary file next to the destination, re-parsed and cross-checked, and
only then renamed into place.  Any missing evidence or unsupported header
raises :class:`ReissueError` before the destination is touched.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import pathlib
import struct
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any, BinaryIO

from py7zr.archiveinfo import (
    PROPERTY,
    SignatureHeader,
    StreamsInfo,
    calculate_crc32,
    read_boolean,
    read_uint64,
    read_utf16,
    write_uint64,
)
from py7zr.exceptions import ArchiveError, Bad7zFile

TIME_CREATION = "creation"
TIME_ACCESS = "access"
TIME_WRITE = "write"
TIME_KINDS: tuple[str, ...] = (TIME_CREATION, TIME_ACCESS, TIME_WRITE)

_KIND_PROPERTY_ID: dict[str, int] = {
    TIME_CREATION: PROPERTY.CREATION_TIME[0],
    TIME_ACCESS: PROPERTY.LAST_ACCESS_TIME[0],
    TIME_WRITE: PROPERTY.LAST_WRITE_TIME[0],
}
_PROPERTY_ID_KIND: dict[int, str] = {value: key for key, value in _KIND_PROPERTY_ID.items()}

_KIND_ALIASES: dict[str, str] = {
    "creation": TIME_CREATION,
    "ctime": TIME_CREATION,
    "creationtime": TIME_CREATION,
    "create": TIME_CREATION,
    "c": TIME_CREATION,
    "access": TIME_ACCESS,
    "atime": TIME_ACCESS,
    "accesstime": TIME_ACCESS,
    "lastaccesstime": TIME_ACCESS,
    "last_access_time": TIME_ACCESS,
    "a": TIME_ACCESS,
    "write": TIME_WRITE,
    "writetime": TIME_WRITE,
    "mtime": TIME_WRITE,
    "lastwritetime": TIME_WRITE,
    "last_write_time": TIME_WRITE,
    "modified": TIME_WRITE,
    "modification": TIME_WRITE,
    "w": TIME_WRITE,
}

_REMOVE_ALL_TOKENS = {"remove_all", "remove-all", "removeall", "all", "*", "remove"}


class ReissueError(ArchiveError):
    """Base class for local manifest re-issue failures."""


class UnsupportedReissue(ReissueError):
    """The archive header does not fit the byte-preserving re-issue contract."""


class TimeEditError(ReissueError):
    """A requested time edit is ambiguous, out of range or missing evidence."""


class _RemoveSentinel:
    """Marker requesting that a member's time value be explicitly removed."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "REMOVE"

    def __bool__(self) -> bool:
        return False


REMOVE = _RemoveSentinel()
"""Sentinel for removing one member's FILETIME value (presence becomes false)."""


class _RemoveAllSentinel:
    """Marker requesting that every member of one time kind be removed."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "REMOVE_ALL"


REMOVE_ALL = _RemoveAllSentinel()
"""Kind specification that removes every value of a time kind."""


@dataclasses.dataclass(frozen=True)
class TimeState:
    """Presence and raw 64-bit ``FILETIME`` value for one member/kind."""

    present: bool
    value: int | None

    def to_dict(self) -> dict[str, Any]:
        return {"present": self.present, "value": self.value}


@dataclasses.dataclass(frozen=True)
class MemberTimeEvidence:
    """The three time evidences of one archive member, in archive order."""

    index: int
    name: str
    creation: TimeState
    access: TimeState
    write: TimeState

    def state(self, kind: str) -> TimeState:
        return getattr(self, canonical_kind(kind))

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "creation": self.creation.to_dict(),
            "access": self.access.to_dict(),
            "write": self.write.to_dict(),
        }


@dataclasses.dataclass(frozen=True)
class TimeEvidence:
    """Full time evidence read from a 7z header."""

    source: str | None
    num_files: int
    header_offset: int
    header_size: int
    header_crc: int
    plain_header: bool
    members: tuple[MemberTimeEvidence, ...]

    def states(self, kind: str) -> list[int | None]:
        canonical = canonical_kind(kind)
        return [member.state(canonical).value if member.state(canonical).present else None for member in self.members]

    def presence(self, kind: str) -> list[bool]:
        canonical = canonical_kind(kind)
        return [member.state(canonical).present for member in self.members]

    def names(self) -> list[str]:
        return [member.name for member in self.members]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "num_files": self.num_files,
            "header_offset": self.header_offset,
            "header_size": self.header_size,
            "header_crc": self.header_crc,
            "plain_header": self.plain_header,
            "members": [member.to_dict() for member in self.members],
        }


@dataclasses.dataclass(frozen=True)
class ReissueResult:
    """Outcome of a successful atomic re-issue."""

    source: str
    destination: str
    num_files: int
    header_offset: int
    old_header_size: int
    new_header_size: int
    old_header_crc: int
    new_header_crc: int
    payload_bytes: int
    payload_sha256: str
    payload_identical: bool
    changed_kinds: tuple[str, ...]
    edit_summary: tuple[str, ...]
    evidence: TimeEvidence

    def to_dict(self) -> dict[str, Any]:
        result = dataclasses.asdict(self)
        result["evidence"] = self.evidence.to_dict()
        return result


def canonical_kind(kind: str) -> str:
    """Normalize a time-kind alias (``mtime``/``lastwritetime``/...) to canonical."""
    if not isinstance(kind, str):
        raise TimeEditError(f"time kind must be a string, got {type(kind)!r}")
    canonical = _KIND_ALIASES.get(kind.lower())
    if canonical is None:
        raise TimeEditError(f"unknown time kind {kind!r}; expected one of {', '.join(TIME_KINDS)}")
    return canonical


def _coerce_raw_value(value: Any) -> int | None:
    if value is REMOVE or isinstance(value, _RemoveSentinel):
        return None
    if value is None:
        return None
    if isinstance(value, bool):
        raise TimeEditError("FILETIME value must be an unsigned 64-bit integer, not bool")
    if isinstance(value, int):
        raw = value
    else:
        try:
            raw = int(value)
        except (TypeError, ValueError) as exc:
            raise TimeEditError(f"FILETIME value must be an integer, got {value!r}") from exc
    if raw < 0 or raw > 0xFFFFFFFFFFFFFFFF:
        raise TimeEditError(f"FILETIME value {raw} is outside the unsigned 64-bit range")
    return raw


def _encode_uint64(value: int) -> bytes:
    buffer = io.BytesIO()
    write_uint64(buffer, value)
    return buffer.getvalue()


def decode_time_property(payload: bytes, num_files: int) -> list[int | None]:
    """Decode a ``kCTime``/``kATime``/``kMTime`` property payload.

    Returns one raw ``FILETIME`` integer (or ``None`` when the member's bit is
    clear) per member, in archive order.
    """
    buffer = io.BytesIO(payload)
    defined = read_boolean(buffer, num_files, checkall=True)
    external = buffer.read(1)
    if external != b"\x00":
        raise UnsupportedReissue("external time property data is not supported")
    states: list[int | None] = []
    for is_defined in defined:
        if not is_defined:
            states.append(None)
            continue
        raw = buffer.read(8)
        if len(raw) != 8:
            raise Bad7zFile("truncated FILETIME value in time property")
        states.append(struct.unpack("<Q", raw)[0])
    if buffer.tell() != len(payload):
        raise Bad7zFile(f"time property payload length mismatch: consumed {buffer.tell()} of {len(payload)}")
    return states


def encode_time_property(kind: str, states: Sequence[int | None]) -> bytes:
    """Encode one time property as a complete TLV (id + size + payload).

    The presence bitmap is MSB-first with one bit per member and therefore
    naturally crosses byte boundaries for member counts above eight.
    """
    canonical = canonical_kind(kind)
    values = list(states)
    num_files = len(values)
    defined = [value is not None for value in values]
    payload = bytearray()
    if all(defined):
        payload.append(0x01)
        payload.append(0x00)
        for value in values:
            payload.extend(struct.pack("<Q", int(value)))
    else:
        payload.append(0x00)
        bitmap = bytearray((num_files + 7) // 8)
        for index, is_defined in enumerate(defined):
            if is_defined:
                bitmap[index // 8] |= 1 << (7 - index % 8)
        payload.extend(bitmap)
        payload.append(0x00)
        for value in values:
            if value is not None:
                payload.extend(struct.pack("<Q", int(value)))
    property_id = _KIND_PROPERTY_ID[canonical]
    return bytes([property_id]) + _encode_uint64(len(payload)) + bytes(payload)


def _skip_tlv_sequence(buffer: BinaryIO) -> None:
    """Skip a property sequence (id + uint64 size + data) terminated by END."""
    while True:
        property_id = buffer.read(1)
        if not property_id:
            raise Bad7zFile("truncated header while skipping property sequence")
        if property_id == PROPERTY.END:
            return
        size = read_uint64(buffer)
        buffer.seek(size, os.SEEK_CUR)


def _read_signature_and_header(fp: BinaryIO) -> tuple[SignatureHeader, bytes, int]:
    fp.seek(0)
    signature = SignatureHeader.retrieve(fp)
    header_offset = 32 + signature.nextheaderofs
    try:
        file_size = os.fstat(fp.fileno()).st_size
        if signature.nextheadersize > file_size - header_offset:
            raise Bad7zFile("next header size exceeds the archive size")
    except (AttributeError, OSError):
        pass
    fp.seek(header_offset)
    header_blob = fp.read(signature.nextheadersize)
    if len(header_blob) != signature.nextheadersize:
        raise Bad7zFile("truncated archive header")
    if calculate_crc32(header_blob) != signature.nextheadercrc:
        raise Bad7zFile("invalid header CRC; refusing to re-issue from damaged evidence")
    return signature, header_blob, header_offset


def parse_header_evidence(header_blob: bytes) -> tuple[int, dict[str, list[int | None]], list[str]]:
    """Parse a plain header blob and return member count, time states and names."""
    if not header_blob or header_blob[0] != PROPERTY.HEADER[0]:
        raise UnsupportedReissue(
            "the next header is not a plain kHeader block; compressed or encrypted "
            "(encoded) headers keep the time properties outside the raw header and "
            "are outside the supported local re-issue subset"
        )
    buffer = io.BytesIO(header_blob)
    buffer.read(1)
    num_files: int | None = None
    time_states: dict[str, list[int | None]] = {}
    names: list[str] = []
    while True:
        pid_byte = buffer.read(1)
        if not pid_byte:
            raise Bad7zFile("truncated header while reading top-level blocks")
        pid = pid_byte[0]
        if pid == PROPERTY.END[0]:
            break
        if pid == PROPERTY.MAIN_STREAMS_INFO[0]:
            StreamsInfo.retrieve(buffer)
        elif pid == PROPERTY.FILES_INFO[0]:
            num_files = read_uint64(buffer)
            names = [""] * num_files
            while True:
                property_byte = buffer.read(1)
                if not property_byte:
                    raise Bad7zFile("truncated FilesInfo property stream")
                property_id = property_byte[0]
                if property_id == PROPERTY.END[0]:
                    break
                size = read_uint64(buffer)
                payload = buffer.read(size)
                if len(payload) != size:
                    raise Bad7zFile("truncated FilesInfo property payload")
                if property_id == PROPERTY.NAME[0]:
                    if payload[:1] != b"\x00":
                        raise UnsupportedReissue("external name data is not supported")
                    name_buffer = io.BytesIO(payload[1:])
                    names = [read_utf16(name_buffer) for _ in range(num_files)]
                elif property_id in _PROPERTY_ID_KIND:
                    kind = _PROPERTY_ID_KIND[property_id]
                    time_states[kind] = decode_time_property(payload, num_files)
        elif pid == PROPERTY.ARCHIVE_PROPERTIES[0]:
            _skip_tlv_sequence(buffer)
        elif pid == PROPERTY.ADDITIONAL_STREAMS_INFO[0]:
            StreamsInfo.retrieve(buffer)
        else:
            raise UnsupportedReissue(f"top-level header block id 0x{pid:02x} cannot be preserved safely")
    if num_files is None:
        raise UnsupportedReissue("header contains no FilesInfo section")
    return num_files, time_states, names


def rewrite_header_bytes(
    header_blob: bytes,
    final_states: Mapping[str, Sequence[int | None]],
    active_kinds: Sequence[str],
) -> bytes:
    """Rebuild a plain header, replacing only the managed time properties.

    Every non-time ``FilesInfo`` TLV and every other top-level block is copied
    verbatim, so name/attribute encodings and ``MainStreamsInfo`` offsets are
    untouched.  Time blocks are re-encoded with the correct sparse bitmap
    sizing and appended in canonical creation/access/write order.
    """
    if not header_blob or header_blob[0] != PROPERTY.HEADER[0]:
        raise UnsupportedReissue("refusing to rewrite a non-plain header")
    active = tuple(dict.fromkeys(canonical_kind(kind) for kind in active_kinds))
    states: dict[str, list[int | None]] = {}
    num_files: int | None = None
    for kind in active:
        if kind not in final_states:
            raise TimeEditError(f"active time kind {kind!r} has no final state")
        values = [_coerce_raw_value(value) for value in final_states[kind]]
        states[kind] = values

    buffer = io.BytesIO(header_blob)
    output = bytearray(header_blob[:1])
    lead_byte = buffer.read(1)
    if lead_byte != PROPERTY.HEADER:
        raise UnsupportedReissue("refusing to rewrite a non-plain header")
    files_info_seen = False
    while True:
        block_offset = buffer.tell()
        pid_byte = buffer.read(1)
        if not pid_byte:
            raise Bad7zFile("truncated header during rewrite")
        pid = pid_byte[0]
        if pid == PROPERTY.END[0]:
            output.append(PROPERTY.END[0])
            break
        if pid == PROPERTY.MAIN_STREAMS_INFO[0] or pid == PROPERTY.ADDITIONAL_STREAMS_INFO[0]:
            StreamsInfo.retrieve(buffer)
            output.extend(header_blob[block_offset : buffer.tell()])
            continue
        if pid == PROPERTY.ARCHIVE_PROPERTIES[0]:
            _skip_tlv_sequence(buffer)
            output.extend(header_blob[block_offset : buffer.tell()])
            continue
        if pid != PROPERTY.FILES_INFO[0]:
            raise UnsupportedReissue(f"top-level header block id 0x{pid:02x} cannot be preserved safely")
        files_info_seen = True
        num_files = read_uint64(buffer)
        for kind, values in states.items():
            if len(values) != num_files:
                raise TimeEditError(f"time kind {kind!r} has {len(values)} values but header has {num_files} members")
        block = bytearray([PROPERTY.FILES_INFO[0]])
        block.extend(_encode_uint64(num_files))
        while True:
            property_offset = buffer.tell()
            property_byte = buffer.read(1)
            if not property_byte:
                raise Bad7zFile("truncated FilesInfo during rewrite")
            property_id = property_byte[0]
            if property_id == PROPERTY.END[0]:
                break
            size = read_uint64(buffer)
            payload = buffer.read(size)
            if len(payload) != size:
                raise Bad7zFile("truncated property during rewrite")
            property_end = buffer.tell()
            if property_id in _PROPERTY_ID_KIND:
                original_kind = _PROPERTY_ID_KIND[property_id]
                decode_time_property(payload, num_files)
                if original_kind in states:
                    continue
            block.extend(header_blob[property_offset:property_end])
        for kind in TIME_KINDS:
            if kind in states:
                block.extend(encode_time_property(kind, states[kind]))
        block.append(PROPERTY.END[0])
        output.extend(block)
    if not files_info_seen or num_files is None:
        raise UnsupportedReissue("header contains no FilesInfo section")
    return bytes(output)


def _source_label(source: Any) -> str | None:
    if isinstance(source, (str, os.PathLike)):
        return os.fspath(source)
    name = getattr(source, "name", None)
    return name if isinstance(name, str) else None


@contextlib.contextmanager
def _open_binary_source(source: Any) -> Any:
    if isinstance(source, (str, os.PathLike)):
        with open(os.fspath(source), "rb") as handle:
            yield handle
    elif hasattr(source, "read") and hasattr(source, "seek"):
        source.seek(0)
        yield source
    else:
        raise TypeError(f"unsupported source type: {type(source)!r}")


def inspect_time_evidence(source: Any) -> TimeEvidence:
    """Read every member's creation/access/write presence and raw FILETIME.

    This is the new verification surface: unlike the human-readable ``list()``
    view, it exposes the exact unsigned 64-bit integers stored in the header
    and a per-kind presence flag for every member.
    """
    with _open_binary_source(source) as handle:
        signature, header_blob, header_offset = _read_signature_and_header(handle)
        num_files, time_states, names = parse_header_evidence(header_blob)
    members: list[MemberTimeEvidence] = []
    for index in range(num_files):

        def state(kind: str) -> TimeState:
            values = time_states.get(kind)
            if values is None:
                return TimeState(False, None)
            value = values[index]
            return TimeState(value is not None, value)

        members.append(
            MemberTimeEvidence(
                index=index,
                name=names[index] if index < len(names) and names[index] else f"member-{index + 1}",
                creation=state(TIME_CREATION),
                access=state(TIME_ACCESS),
                write=state(TIME_WRITE),
            )
        )
    return TimeEvidence(
        source=_source_label(source),
        num_files=num_files,
        header_offset=header_offset,
        header_size=signature.nextheadersize,
        header_crc=signature.nextheadercrc,
        plain_header=header_blob[:1] == PROPERTY.HEADER,
        members=tuple(members),
    )


read_time_evidence = inspect_time_evidence


def evidence_from_sevenzip(archive: Any) -> TimeEvidence:
    """Build :class:`TimeEvidence` from an open :class:`py7zr.SevenZipFile`."""
    files_info = getattr(getattr(archive, "header", None), "files_info", None)
    if files_info is None:
        raise UnsupportedReissue("archive has no FilesInfo")
    raw_files = files_info.files
    names = archive.namelist()
    members: list[MemberTimeEvidence] = []
    for index, file_info in enumerate(raw_files):

        def state(key: str) -> TimeState:
            value = file_info.get(key)
            if value is None:
                return TimeState(False, None)
            return TimeState(True, int(value))

        name = names[index] if index < len(names) else file_info.get("filename", f"member-{index + 1}")
        members.append(
            MemberTimeEvidence(
                index=index,
                name=name,
                creation=state("creationtime"),
                access=state("lastaccesstime"),
                write=state("lastwritetime"),
            )
        )
    signature = getattr(archive, "sig_header", None)
    return TimeEvidence(
        source=getattr(archive, "filename", None),
        num_files=len(raw_files),
        header_offset=32 + getattr(signature, "nextheaderofs", 0),
        header_size=getattr(signature, "nextheadersize", 0),
        header_crc=getattr(signature, "nextheadercrc", 0),
        plain_header=True,
        members=tuple(members),
    )


def _resolve_member_selector(selector: Any, evidence: TimeEvidence) -> int:
    if isinstance(selector, bool):
        raise TimeEditError("member selector must be an integer index or a name")
    if isinstance(selector, int):
        index = selector
    elif isinstance(selector, str):
        matching = [member.index for member in evidence.members if member.name == selector]
        if matching:
            return matching[0]
        if selector.isdigit():
            index = int(selector) - 1
        else:
            raise TimeEditError(f"member {selector!r} not found; known names: {evidence.names()[:10]}")
    else:
        raise TimeEditError(f"unsupported member selector {selector!r}")
    if index < 0 or index >= evidence.num_files:
        raise TimeEditError(f"member index {index} out of range for {evidence.num_files} members")
    return index


def _is_remove_all_spec(spec: Any) -> bool:
    return (
        spec is REMOVE_ALL
        or isinstance(spec, _RemoveAllSentinel)
        or (isinstance(spec, str) and spec.lower() in _REMOVE_ALL_TOKENS)
    )


def _apply_kind_spec(
    kind: str,
    spec: Any,
    evidence: TimeEvidence,
    final: dict[str, list[int | None]],
    active: set[str],
    summary: list[str],
) -> None:
    canonical = canonical_kind(kind)
    num_files = evidence.num_files
    if spec is None:
        return
    if _is_remove_all_spec(spec):
        final[canonical] = [None] * num_files
        active.add(canonical)
        summary.append(f"{canonical}:remove-all")
        return
    if isinstance(spec, Mapping):
        state = final.setdefault(canonical, [None] * num_files)
        active.add(canonical)
        changed = 0
        for selector, value in spec.items():
            index = _resolve_member_selector(selector, evidence)
            state[index] = _coerce_raw_value(value)
            changed += 1
        summary.append(f"{canonical}:{changed}-member(s)")
        return
    if isinstance(spec, Sequence) and not isinstance(spec, (str, bytes, bytearray)):
        if len(spec) != num_files:
            raise TimeEditError(
                f"{canonical} full value sequence has {len(spec)} entries but archive has {num_files} members"
            )
        final[canonical] = [_coerce_raw_value(value) for value in spec]
        active.add(canonical)
        summary.append(f"{canonical}:full-sequence")
        return
    raise TimeEditError(
        f"unsupported {canonical} edit spec {spec!r}; pass an int/REMOVE mapping, a full "
        "sequence aligned to members, or REMOVE_ALL"
    )


def apply_time_edits(
    evidence: TimeEvidence,
    edits: Any = None,
    *,
    creation: Any = None,
    access: Any = None,
    write: Any = None,
    remove_kinds: Sequence[str] = (),
) -> tuple[dict[str, list[int | None]], set[str], tuple[str, ...]]:
    """Compute the final per-kind FILETIME states from evidence and edit specs.

    The returned ``final`` mapping covers every kind present in the source or
    touched by an edit; ``active`` is the set of kinds that must be emitted in
    the new header.
    """
    final: dict[str, list[int | None]] = {}
    active: set[str] = set()
    summary: list[str] = []
    for kind in TIME_KINDS:
        states = evidence.states(kind)
        if any(value is not None for value in states) or _kind_property_present(evidence, kind):
            final[kind] = states
            active.add(kind)

    if isinstance(edits, Mapping) and edits and all(_looks_like_kind(key) for key in edits):
        for key, spec in edits.items():
            _apply_kind_spec(key, spec, evidence, final, active, summary)
    elif isinstance(edits, Mapping):
        for selector, kind_edits in edits.items():
            index = _resolve_member_selector(selector, evidence)
            if not isinstance(kind_edits, Mapping):
                raise TimeEditError(f"member edit for {selector!r} must map time kinds to values")
            for kind, value in kind_edits.items():
                canonical = canonical_kind(kind)
                state = final.setdefault(canonical, [None] * evidence.num_files)
                active.add(canonical)
                state[index] = _coerce_raw_value(value)
                summary.append(f"{canonical}#{index}:set")
    elif edits is not None:
        raise TimeEditError(f"unsupported edits specification: {type(edits)!r}")

    _apply_kind_spec(TIME_CREATION, creation, evidence, final, active, summary)
    _apply_kind_spec(TIME_ACCESS, access, evidence, final, active, summary)
    _apply_kind_spec(TIME_WRITE, write, evidence, final, active, summary)
    for kind in remove_kinds:
        _apply_kind_spec(kind, REMOVE_ALL, evidence, final, active, summary)

    return final, active, tuple(summary)


def _kind_property_present(evidence: TimeEvidence, kind: str) -> bool:
    canonical = canonical_kind(kind)
    return any(member.state(canonical).present for member in evidence.members)


def _looks_like_kind(key: Any) -> bool:
    return isinstance(key, str) and key.lower() in _KIND_ALIASES


def _hash_payload_region(path: pathlib.Path, offset: int, length: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as handle:
        handle.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(1 << 20, remaining))
            if not chunk:
                raise Bad7zFile("unexpected end while hashing payload region")
            digest.update(chunk)
            total += len(chunk)
            remaining -= len(chunk)
    return digest.hexdigest(), total


def _independent_payload_range(path: pathlib.Path) -> tuple[int, int]:
    """Parse the 32-byte signature with struct only (no py7zr helpers)."""
    with open(path, "rb") as handle:
        signature = handle.read(32)
    if len(signature) < 32 or signature[:6] != b"7z\xbc\xaf\x27\x1c":
        raise Bad7zFile(f"{path} is not a 7z archive")
    next_header_offset = struct.unpack("<Q", signature[12:20])[0]
    return 32 + next_header_offset, next_header_offset


def _verify_published(
    temp_path: pathlib.Path,
    source_path: pathlib.Path | None,
    final_states: Mapping[str, Sequence[int | None]],
    active_kinds: Sequence[str],
    expected_names: list[str],
    *,
    check_decompression: bool,
) -> TimeEvidence:
    evidence = inspect_time_evidence(temp_path)
    for kind in active_kinds:
        canonical = canonical_kind(kind)
        expected = [_coerce_raw_value(value) for value in final_states[canonical]]
        actual = evidence.states(canonical)
        if actual != expected:
            raise ReissueError(f"published header time mismatch for {canonical}: expected {expected}, got {actual}")
    if expected_names and evidence.names() != expected_names:
        raise ReissueError("published archive member order/names differ from source")
    if source_path is not None:
        src_header_offset, src_body_len = _independent_payload_range(source_path)
        dst_header_offset, dst_body_len = _independent_payload_range(temp_path)
        if src_header_offset != dst_header_offset or src_body_len != dst_body_len:
            raise ReissueError("payload region offset/length changed during re-issue")
        src_hash, src_total = _hash_payload_region(source_path, 32, src_body_len)
        dst_hash, dst_total = _hash_payload_region(temp_path, 32, dst_body_len)
        if src_hash != dst_hash or src_total != dst_total:
            raise ReissueError("compressed payload bytes differ after re-issue")
    if check_decompression:
        from py7zr.py7zr import SevenZipFile

        with SevenZipFile(temp_path, "r") as archive:
            bad = archive.testzip()
            if bad is not None:
                raise ReissueError(f"published archive fails integrity check at {bad!r}")
    return evidence


def write_time_manifest(
    source: Any,
    destination: str | os.PathLike[str],
    time_states: Mapping[str, Sequence[int | None]],
    active_kinds: Sequence[str] | None = None,
    *,
    verify: bool = True,
    check_decompression: bool = False,
) -> ReissueResult:
    """Write a new archive whose time manifest equals ``time_states``.

    All compressed payload bytes are preserved; only the header time properties
    are rebuilt.  The output is built next to ``destination`` and atomically
    renamed after verification.
    """
    destination_path = pathlib.Path(os.fspath(destination))
    source_path = pathlib.Path(os.fspath(source)) if isinstance(source, (str, os.PathLike)) else None
    with _open_binary_source(source) as source_fp:
        signature, header_blob, header_offset = _read_signature_and_header(source_fp)
        num_files, original_states, names = parse_header_evidence(header_blob)

        final_states: dict[str, list[int | None]] = {}
        for kind, values in time_states.items():
            canonical = canonical_kind(kind)
            coerced = [_coerce_raw_value(value) for value in values]
            if len(coerced) != num_files:
                raise TimeEditError(f"{canonical} state has {len(coerced)} entries but archive has {num_files} members")
            final_states[canonical] = coerced
        if active_kinds is None:
            active = tuple(final_states.keys())
        else:
            active = tuple(dict.fromkeys(canonical_kind(kind) for kind in active_kinds))
        for kind, values in original_states.items():
            if kind not in final_states:
                final_states[kind] = list(values)
                active = (*active, kind) if kind not in active else active

        new_header = rewrite_header_bytes(header_blob, final_states, active)
        new_header_crc = calculate_crc32(new_header)
        old_header_size = signature.nextheadersize
        old_header_crc = signature.nextheadercrc
        body_length = signature.nextheaderofs

        destination_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=".py7zr-reissue-", suffix=".7z.tmp", dir=str(destination_path.parent))
        os.close(fd)
        temporary_path = pathlib.Path(temporary_name)
        payload_hash = ""
        payload_bytes = 0
        try:
            with open(temporary_path, "wb") as output_fp:
                signature.nextheadersize = len(new_header)
                signature.nextheadercrc = new_header_crc
                signature.calccrc(len(new_header), new_header_crc)
                signature.write(output_fp)

                source_fp.seek(32)
                hasher = hashlib.sha256()
                remaining = body_length
                while remaining > 0:
                    chunk = source_fp.read(min(1 << 20, remaining))
                    if not chunk:
                        raise Bad7zFile("truncated payload region while copying")
                    output_fp.write(chunk)
                    hasher.update(chunk)
                    payload_bytes += len(chunk)
                    remaining -= len(chunk)
                payload_hash = hasher.hexdigest()

                output_fp.write(new_header)

                source_fp.seek(header_offset + old_header_size)
                while True:
                    chunk = source_fp.read(1 << 20)
                    if not chunk:
                        break
                    output_fp.write(chunk)
                output_fp.flush()
                os.fsync(output_fp.fileno())

            evidence = None
            payload_identical = True
            if verify:
                evidence = _verify_published(
                    temporary_path,
                    source_path,
                    final_states,
                    active,
                    names,
                    check_decompression=check_decompression,
                )
                dst_offset, dst_body_len = _independent_payload_range(temporary_path)
                dst_hash, dst_total = _hash_payload_region(temporary_path, 32, dst_body_len)
                payload_identical = dst_hash == payload_hash and dst_body_len == body_length and dst_total == payload_bytes

            os.replace(temporary_path, destination_path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                temporary_path.unlink()
            raise

    if evidence is None:
        evidence = inspect_time_evidence(destination_path)

    changed = tuple(kind for kind in TIME_KINDS if kind in active)
    return ReissueResult(
        source=_source_label(source) or str(source_path or ""),
        destination=str(destination_path),
        num_files=num_files,
        header_offset=header_offset,
        old_header_size=old_header_size,
        new_header_size=len(new_header),
        old_header_crc=old_header_crc,
        new_header_crc=new_header_crc,
        payload_bytes=payload_bytes,
        payload_sha256=payload_hash,
        payload_identical=payload_identical,
        changed_kinds=changed,
        edit_summary=(),
        evidence=evidence,
    )


_KWARG_KIND_ALIASES: dict[str, str] = {
    "creation": TIME_CREATION,
    "ctime": TIME_CREATION,
    "ctimes": TIME_CREATION,
    "creationtime": TIME_CREATION,
    "creation_times": TIME_CREATION,
    "create_time": TIME_CREATION,
    "access": TIME_ACCESS,
    "atime": TIME_ACCESS,
    "atimes": TIME_ACCESS,
    "accesstime": TIME_ACCESS,
    "access_times": TIME_ACCESS,
    "last_access_time": TIME_ACCESS,
    "write": TIME_WRITE,
    "wtime": TIME_WRITE,
    "wtimes": TIME_WRITE,
    "mtime": TIME_WRITE,
    "mtimes": TIME_WRITE,
    "writetime": TIME_WRITE,
    "write_times": TIME_WRITE,
    "last_write_time": TIME_WRITE,
    "modification": TIME_WRITE,
}


def reissue_timestamps(
    source: Any,
    destination: str | os.PathLike[str],
    edits: Any = None,
    *,
    creation: Any = None,
    access: Any = None,
    write: Any = None,
    remove_kinds: Sequence[str] = (),
    verify: bool = True,
    check_decompression: bool = False,
    **kind_kwargs: Any,
) -> ReissueResult:
    """Re-issue a 7z archive with approved FILETIME manifest corrections.

    *source* is an existing plain-header 7z archive; *destination* is the new
    archive path.  Time edits may be supplied as:

    * a member-keyed mapping ``{0: {"write": 133...}}`` (index is 0-based, or
      a member name / 1-based ordinal string);
    * a kind-keyed mapping ``{"write": {9: new_raw}, "access": REMOVE_ALL}``;
    * separate ``creation=``/``access=``/``write=`` specs (``ctime``/
      ``atime``/``mtime`` and plural forms are accepted aliases), each a
      ``{index: raw_or_REMOVE}`` mapping, a length-``N`` full sequence, or
      :data:`REMOVE_ALL`;
    * :data:`REMOVE` inside a value to clear one member's presence.

    The compressed payload is never recompressed.  On any unsupported or
    inconsistent header the function raises and no destination file is
    published.
    """
    for alias, value in kind_kwargs.items():
        canonical = _KWARG_KIND_ALIASES.get(alias.lower())
        if canonical is None:
            raise TimeEditError(f"unexpected keyword argument {alias!r}")
        if canonical == TIME_CREATION and creation is None:
            creation = value
        elif canonical == TIME_ACCESS and access is None:
            access = value
        elif canonical == TIME_WRITE and write is None:
            write = value

    evidence = inspect_time_evidence(source)
    if not evidence.plain_header:
        raise UnsupportedReissue("only plain in-header time properties are supported")

    from py7zr.py7zr import SevenZipFile

    with SevenZipFile(source, "r") as archive:
        open_names = archive.namelist()
    if open_names and open_names != evidence.names():
        raise ReissueError("py7zr member listing disagrees with raw header names")

    final_states, active_kinds, summary = apply_time_edits(
        evidence,
        edits,
        creation=creation,
        access=access,
        write=write,
        remove_kinds=remove_kinds,
    )
    result = write_time_manifest(
        source,
        destination,
        final_states,
        active_kinds=active_kinds,
        verify=verify,
        check_decompression=check_decompression,
    )
    return dataclasses.replace(result, edit_summary=summary)


reissue = reissue_timestamps
reissue_times = reissue_timestamps
reissue_archive = reissue_timestamps
rewrite_timestamps = reissue_timestamps
update_timestamps = reissue_timestamps
patch_timestamps = reissue_timestamps
resubmit_timestamps = reissue_timestamps
local_reissue = reissue_timestamps
repack_manifest = reissue_timestamps

inspect_times = inspect_time_evidence
get_time_evidence = inspect_time_evidence
read_file_times = inspect_time_evidence
time_report = inspect_time_evidence


def _json_selector_key(key: Any) -> Any:
    if isinstance(key, str) and key.lstrip("-").isdigit():
        return int(key)
    return key


def normalize_json_spec(value: Any) -> Any:
    """Convert JSON-decoded edit data into the Python edit-spec vocabulary.

    Digit-string mapping keys become 0-based integer selectors; the strings
    ``"REMOVE"`` and ``"REMOVE_ALL"`` become the corresponding sentinels.
    """
    if isinstance(value, str):
        if value == "REMOVE":
            return REMOVE
        if value == "REMOVE_ALL":
            return REMOVE_ALL
        return value
    if isinstance(value, Mapping):
        return {_json_selector_key(key): normalize_json_spec(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [normalize_json_spec(item) for item in value]
    return value


def load_edit_spec(payload: str | bytes | Mapping[str, Any]) -> dict[str, Any]:
    """Load an edit specification from a JSON string/bytes or a mapping."""
    if isinstance(payload, Mapping):
        data = dict(payload)
    else:
        data = json.loads(payload)
    return normalize_json_spec(data)


def reissue_from_json_spec(
    source: Any,
    destination: str | os.PathLike[str],
    spec: str | bytes | Mapping[str, Any],
    *,
    verify: bool = True,
    check_decompression: bool = False,
) -> ReissueResult:
    """Run :func:`reissue_timestamps` from a JSON edit specification.

    The spec may contain ``edits``, ``creation``, ``access``, ``write`` and
    ``remove_kinds`` keys with the same semantics as the Python parameters.
    """
    normalized = load_edit_spec(spec)
    if not isinstance(normalized, Mapping):
        raise TimeEditError("JSON edit specification must be an object")
    return reissue_timestamps(
        source,
        destination,
        edits=normalized.get("edits"),
        creation=normalized.get("creation"),
        access=normalized.get("access"),
        write=normalized.get("write"),
        remove_kinds=normalized.get("remove_kinds", ()) or (),
        verify=verify,
        check_decompression=check_decompression,
    )
