"""Per-frame indexer for local Thrift capture rolls.

The collection station stores three wire families side by side:

* framed Binary (4 byte big-endian length prefix + ``TBinaryProtocol``),
* framed Compact (length prefix + ``TCompactProtocol``),
* THeader frames (``0x0FFF`` magic, flags, *outer* sequence id, a length
  word in 4-byte units, varint protocol/transform/key-value section and an
  optionally transformed payload).

This module builds a read-only frame index over *evidence*: original roll
volumes, signed frame boundaries from a handoff sheet and backup fragments
with their real byte ranges.  It never re-encodes identified protocols to
substitute bytes -- thriftpy2 is used only to decode the exact evidence
bytes (after the Header transform, when one is declared).

Evidence rules implemented here
-------------------------------
* The signed boundary chain is the only skeleton walked.  Indexing advances
  from one signed boundary to the next; a bad body is never scanned for a
  header-like sequence.
* A backup/correction fragment is adopted only when its whole declared range
  is compatible with the signed boundary chain and its bytes parse into
  exactly the frames it claims to cover.
* At one frame slot the highest confirmation order wins.  If two candidates
  of the same order supply different bytes on the overlap, the frame is
  marked ``pending_verification`` and the independent frames around it stay
  readable.
* Withdrawal of an evidence fragment falls back to the remaining evidence;
  slots whose bytes cannot be decoded are reported as ``gap`` while later
  signed boundaries still locate independent frames.

The query entry point is :class:`FrameIndex` (``get`` / ``query`` /
``locate``); every location report carries the real ``ByteRange`` in the
source volume, including the on-wire compressed payload range which differs
from the decompressed logical message length.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import struct
import sys
import zlib
from pathlib import Path
from typing import Any, Iterable, Mapping

import thriftpy2
from thriftpy2.protocol.binary import TBinaryProtocol
from thriftpy2.protocol.compact import TCompactProtocol
from thriftpy2.thrift import TType
from thriftpy2.transport.memory import TMemoryBuffer

HANDOFF_SCHEMA = "gsb-thrift-frame-handoff/1"
MANIFEST_SCHEMA = "gsb-thrift-frame-index-manifest/1"

STATUS_OK = "ok"
STATUS_PENDING = "pending_verification"
STATUS_GAP = "gap"

PROTO_HEADER = "header"
PROTO_FRAMED_BINARY = "framed-binary"
PROTO_FRAMED_COMPACT = "framed-compact"
INNER_BINARY = "binary"
INNER_COMPACT = "compact"

HEADER_MAGIC = 0x0FFF
HEADER_MAGIC_BYTES = b"\x0f\xff"
# TBinaryProtocol writes VERSION_1 | message_type as the first i32, so the
# low 16 bits carry the message type and must be masked off.
BINARY_VERSION_1 = 0x80010000
BINARY_VERSION_MASK = 0xFFFF0000
COMPACT_PROTOCOL_ID = 0x82
COMPACT_VERSION = 0x01
COMPACT_VERSION_MASK = 0x1F

TRANSFORM_NAMES = {1: "zlib"}
HEADER_PROTOCOL_BINARY = 0
HEADER_PROTOCOL_COMPACT = 2

_IDL_COUNTER = 0


class FrameIndexError(Exception):
    """Base class for frame index problems."""


class HandoffError(FrameIndexError):
    """The handoff sheet or its evidence references are invalid."""


class WireParseError(FrameIndexError):
    """A frame body cannot be parsed at its signed boundary."""


# ---------------------------------------------------------------------------
# Range / evidence model
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ByteRange:
    """A half-open byte range ``[start, end)`` inside one original volume."""

    volume_id: str
    start: int
    end: int

    def __post_init__(self) -> None:
        if not isinstance(self.volume_id, str) or not self.volume_id:
            raise HandoffError("ByteRange requires a volume_id")
        if not (0 <= self.start <= self.end):
            raise HandoffError(
                f"invalid byte range {self.start!r}..{self.end!r}")

    @property
    def length(self) -> int:
        return self.end - self.start

    def to_dict(self) -> dict[str, Any]:
        return {"volume_id": self.volume_id,
                "start": self.start, "end": self.end,
                "length": self.length}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ByteRange":
        return cls(volume_id=data["volume_id"], start=int(data["start"]),
                   end=int(data["end"]))

    def read(self, volumes: Mapping[str, bytes]) -> bytes:
        try:
            blob = volumes[self.volume_id]
        except KeyError as exc:
            raise HandoffError(
                f"volume {self.volume_id!r} is not available") from exc
        return blob[self.start:self.end]


@dataclasses.dataclass
class EvidenceRef:
    """One piece of evidence that supplies (or contests) a frame slot."""

    evidence_id: str
    volume_id: str
    start: int
    end: int
    order: int
    role: str
    sha256: str | None = None

    @property
    def range(self) -> ByteRange:
        return ByteRange(self.volume_id, self.start, self.end)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceRef":
        return cls(
            evidence_id=data["evidence_id"], volume_id=data["volume_id"],
            start=int(data["start"]), end=int(data["end"]),
            order=int(data["order"]), role=data["role"],
            sha256=data.get("sha256"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Low level, range-recording wire parser
# ---------------------------------------------------------------------------


def _read_varint_at(data: bytes, pos: int) -> tuple[int, int]:
    """Read an unsigned LEB128 varint; return (value, new_pos)."""
    result = 0
    shift = 0
    start = pos
    while True:
        if pos >= len(data):
            raise WireParseError(
                f"truncated varint at offset {pos} (started {start})")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 70:
            raise WireParseError("varint is too long")


def _read_string_at(data: bytes, pos: int) -> tuple[bytes, int, tuple[int, int]]:
    """Read a varint-length-prefixed string.

    Returns ``(value, new_pos, encoded_range)`` where encoded_range covers
    the length varint and the string bytes.
    """
    length, after_len = _read_varint_at(data, pos)
    value_start = after_len
    value_end = value_start + length
    if value_end > len(data):
        raise WireParseError(
            f"string of length {length} exceeds frame at offset {pos}")
    return data[value_start:value_end], value_end, (pos, value_end)


@dataclasses.dataclass
class TransformWire:
    transform_id: int
    name: str
    id_range: tuple[int, int]


@dataclasses.dataclass
class HeaderKeyWire:
    key: bytes
    value: bytes
    key_bytes_range: tuple[int, int]
    value_bytes_range: tuple[int, int]
    encoded_range: tuple[int, int]


@dataclasses.dataclass
class WireFrame:
    """Parsed frame with every offset relative to the full slot bytes
    (the 4 byte length prefix is included, so offsets map directly onto a
    source volume once the slot's base offset is added)."""

    kind: str
    declared_length: int
    length_matches: bool
    length_prefix_range: tuple[int, int] = (0, 4)
    message_range: tuple[int, int] = (4, 0)
    # header only
    magic: int | None = None
    flags: int | None = None
    outer_seq: int | None = None
    seq_range: tuple[int, int] | None = None
    header_length_words: int | None = None
    section_range: tuple[int, int] | None = None
    protocol_id: int | None = None
    protocol_range: tuple[int, int] | None = None
    transforms: list[TransformWire] = dataclasses.field(default_factory=list)
    keys: list[HeaderKeyWire] = dataclasses.field(default_factory=list)
    payload_range: tuple[int, int] | None = None
    payload: bytes = b""
    decompressed: bytes | None = None
    transform_error: str | None = None


def _parse_header(frame: bytes, declared_length: int,
                  length_matches: bool) -> WireFrame:
    if len(frame) < 14:
        raise WireParseError("header frame is shorter than the fixed header")
    magic = struct.unpack_from("!H", frame, 4)[0]
    if magic != HEADER_MAGIC:
        raise WireParseError(f"bad header magic 0x{magic:04X}")
    flags = struct.unpack_from("!H", frame, 6)[0]
    outer_seq = struct.unpack_from("!i", frame, 8)[0]
    header_words = struct.unpack_from("!H", frame, 12)[0]
    section_start = 14
    section_end = section_start + header_words * 4
    if section_end > len(frame):
        raise WireParseError(
            f"header section ends at {section_end} beyond frame "
            f"length {len(frame)}")

    pos = section_start
    protocol_id, pos = _read_varint_at(frame, pos)
    protocol_range = (section_start, pos)

    transform_count, pos = _read_varint_at(frame, pos)
    transforms: list[TransformWire] = []
    for _ in range(transform_count):
        id_start = pos
        transform_id, pos = _read_varint_at(frame, pos)
        transforms.append(TransformWire(
            transform_id=transform_id,
            name=TRANSFORM_NAMES.get(transform_id, f"transform-{transform_id}"),
            id_range=(id_start, pos)))

    keys: list[HeaderKeyWire] = []
    while pos < section_end:
        info_type, type_end = _read_varint_at(frame, pos)
        if info_type != 0x01:  # TInfoHeaderType.KEY_VALUE; padding is 0
            break
        count, pos = _read_varint_at(frame, type_end)
        for _ in range(count):
            key, pos, key_encoded = _read_string_at(frame, pos)
            key_bytes_start = key_encoded[0] + _varint_size(
                frame, key_encoded[0])
            key_bytes_range = (key_bytes_start, key_bytes_start + len(key))
            value, pos, value_encoded = _read_string_at(frame, pos)
            value_bytes_start = value_encoded[0] + _varint_size(
                frame, value_encoded[0])
            value_bytes_range = (
                value_bytes_start, value_bytes_start + len(value))
            keys.append(HeaderKeyWire(
                key=key, value=value,
                key_bytes_range=key_bytes_range,
                value_bytes_range=value_bytes_range,
                encoded_range=(key_encoded[0], value_encoded[1])))

    payload_range = (section_end, len(frame))
    payload = frame[section_end:]

    result = WireFrame(
        kind=PROTO_HEADER, declared_length=declared_length,
        length_matches=length_matches,
        message_range=payload_range, magic=magic, flags=flags,
        outer_seq=outer_seq, seq_range=(8, 12),
        header_length_words=header_words,
        section_range=(section_start, section_end),
        protocol_id=protocol_id, protocol_range=protocol_range,
        transforms=transforms, keys=keys, payload_range=payload_range,
        payload=payload)

    # Apply transforms in reverse wire order (the writer compresses in wire
    # order, so reading unwinds it).  A failure is recorded but does not hide
    # the header provenance already extracted.
    decompressed = payload
    try:
        for transform in reversed(transforms):
            if transform.transform_id == 1:
                decompressed = zlib.decompress(decompressed)
            else:
                raise WireParseError(
                    f"unknown header transform id {transform.transform_id}")
        result.decompressed = decompressed
    except (zlib.error, WireParseError, ValueError) as exc:
        result.transform_error = f"{type(exc).__name__}: {exc}"
        result.decompressed = None
    return result


def _varint_size(data: bytes, pos: int) -> int:
    size = 0
    while pos + size < len(data):
        size += 1
        if not data[pos + size - 1] & 0x80:
            return size
    return size


def parse_wire_frame(frame: bytes) -> WireFrame:
    """Identify and structurally parse one complete on-wire frame.

    ``frame`` includes the 4 byte length prefix.  Raises
    :class:`WireParseError` when no known framing can be parsed.
    """
    if len(frame) < 4:
        raise WireParseError("frame is shorter than the 4 byte length prefix")
    declared_length = struct.unpack_from("!i", frame, 0)[0]
    if declared_length < 0:
        raise WireParseError(f"negative frame length {declared_length}")
    length_matches = declared_length + 4 == len(frame)
    body = frame[4:]
    if len(body) < 4:
        raise WireParseError("frame body is shorter than 4 bytes")

    if body[:2] == HEADER_MAGIC_BYTES:
        return _parse_header(frame, declared_length, length_matches)

    if (body[0] == COMPACT_PROTOCOL_ID
            and (body[1] & COMPACT_VERSION_MASK) == COMPACT_VERSION):
        return WireFrame(
            kind=PROTO_FRAMED_COMPACT, declared_length=declared_length,
            length_matches=length_matches, message_range=(4, len(frame)),
            payload=body)

    binary_word = struct.unpack_from("!I", body, 0)[0]
    if binary_word & BINARY_VERSION_MASK == BINARY_VERSION_1:
        return WireFrame(
            kind=PROTO_FRAMED_BINARY, declared_length=declared_length,
            length_matches=length_matches, message_range=(4, len(frame)),
            payload=body)

    raise WireParseError(
        "no recognized Thrift frame marker at body start "
        f"{body[:4].hex()}")


def iter_fragment_frames(fragment: bytes) -> list[tuple[int, int, bytes, WireFrame]]:
    """Strictly walk a backup fragment that is a concatenation of frames.

    Unlike body scanning, the walk follows the declared length prefixes of
    the fragment's own frames and requires the whole range to be consumed.
    Returns ``(local_start, local_end, frame_bytes, parsed)``.
    """
    out: list[tuple[int, int, bytes, WireFrame]] = []
    cursor = 0
    while cursor < len(fragment):
        if len(fragment) - cursor < 4:
            raise WireParseError(
                f"fragment trailing {len(fragment) - cursor} bytes without "
                "a length prefix")
        declared = struct.unpack_from("!i", fragment, cursor)[0]
        if declared < 0:
            raise WireParseError("fragment frame has negative length")
        end = cursor + 4 + declared
        if end > len(fragment):
            raise WireParseError(
                f"fragment frame at {cursor} declares {declared} bytes but "
                f"fragment only has {len(fragment) - cursor - 4} available")
        frame_bytes = fragment[cursor:end]
        parsed = parse_wire_frame(frame_bytes)
        out.append((cursor, end, frame_bytes, parsed))
        cursor = end
    return out


# ---------------------------------------------------------------------------
# thriftpy2 decoding (read only)
# ---------------------------------------------------------------------------


def _plain_value(value: Any) -> Any:
    """Convert decoded thriftpy2 values into JSON-safe plain data."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, bytes):
        return {"$bytes_hex": value.hex()}
    if hasattr(value, "thrift_spec") and hasattr(value, "__dict__"):
        result: dict[str, Any] = {}
        for spec in value.thrift_spec.values():
            name = spec[1]
            result[name] = _plain_value(getattr(value, name, None))
        return result
    if isinstance(value, Mapping):
        return {str(_plain_value(k)): _plain_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain_value(v) for v in value]
    return repr(value)


def load_idl_module(idl: Any) -> Any:
    if idl is None:
        return None
    if not isinstance(idl, (str, Path)):
        return idl  # already a loaded thriftpy2 module
    path = Path(idl)
    if not path.exists():
        raise HandoffError(f"IDL file not found: {path}")
    global _IDL_COUNTER
    _IDL_COUNTER += 1
    module_name = f"_gsb_frame_index_idl_{_IDL_COUNTER}_thrift"
    return thriftpy2.load(str(path), module_name=module_name)


def _resolve_args_class(idl_module: Any, method: str) -> type | None:
    if idl_module is None:
        return None
    direct = getattr(idl_module, f"{method}_args", None)
    if direct is not None:
        return direct
    # thriftpy2 attaches the generated *_args / *_result payload classes to
    # the service class that declares the method.
    for attr_name in dir(idl_module):
        attr = getattr(idl_module, attr_name, None)
        services = getattr(attr, "thrift_services", None)
        if services and method in services:
            args_cls = getattr(attr, f"{method}_args", None)
            if args_cls is not None:
                return args_cls
    return None


def decode_message(payload: bytes, protocol: str, idl_module: Any) -> dict[str, Any]:
    """Decode one complete protocol message with thriftpy2.

    Returns a JSON-safe ``MessageRecord`` dict.  Raises
    :class:`WireParseError` on any decode failure.
    """
    try:
        if protocol == INNER_COMPACT:
            proto = TCompactProtocol(TMemoryBuffer(payload))
        elif protocol == INNER_BINARY:
            proto = TBinaryProtocol(TMemoryBuffer(payload))
        else:
            raise WireParseError(f"unknown inner protocol {protocol!r}")
        name, message_type, seqid = proto.read_message_begin()
        args_cls = _resolve_args_class(idl_module, name)
        if args_cls is not None:
            args = args_cls()
            proto.read_struct(args)
            proto.read_message_end()
            fields = _plain_value(args)
        else:
            proto.skip(TType.STRUCT)
            proto.read_message_end()
            fields = {}
        consumed = getattr(proto.trans, "_pos", None)
        return {
            "method": name,
            "message_type": int(message_type),
            "seqid": int(seqid),
            "fields": fields,
            "idl_loaded": idl_module is not None,
            "decoded_bytes": len(payload),
            "consumed_bytes": consumed,
        }
    except Exception as exc:  # thriftpy2 raises several exception types
        raise WireParseError(
            f"{type(exc).__name__}: {exc}") from exc


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class FrameRecord:
    frame_id: str
    slot: int
    from_boundary: str
    to_boundary: str
    status: str
    reason: str | None = None
    protocol: str | None = None
    inner_protocol: str | None = None
    adopted: EvidenceRef | None = None
    evidence: list[EvidenceRef] = dataclasses.field(default_factory=list)
    corroborating: list[EvidenceRef] = dataclasses.field(default_factory=list)
    conflicts: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    gate_notes: list[str] = dataclasses.field(default_factory=list)
    frame_range: ByteRange | None = None
    ranges: dict[str, ByteRange] = dataclasses.field(default_factory=dict)
    header: dict[str, Any] | None = None
    message: dict[str, Any] | None = None
    sha256: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "slot": self.slot,
            "from_boundary": self.from_boundary,
            "to_boundary": self.to_boundary,
            "status": self.status,
            "reason": self.reason,
            "protocol": self.protocol,
            "inner_protocol": self.inner_protocol,
            "adopted": self.adopted.to_dict() if self.adopted else None,
            "evidence": [ref.to_dict() for ref in self.evidence],
            "corroborating": [ref.to_dict() for ref in self.corroborating],
            "conflicts": self.conflicts,
            "gate_notes": self.gate_notes,
            "frame_range": self.frame_range.to_dict() if self.frame_range else None,
            "ranges": {k: r.to_dict() for k, r in self.ranges.items()},
            "header": self.header,
            "message": self.message,
            "sha256": self.sha256,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FrameRecord":
        return cls(
            frame_id=data["frame_id"], slot=int(data["slot"]),
            from_boundary=data["from_boundary"], to_boundary=data["to_boundary"],
            status=data["status"], reason=data.get("reason"),
            protocol=data.get("protocol"),
            inner_protocol=data.get("inner_protocol"),
            adopted=EvidenceRef.from_dict(data["adopted"])
            if data.get("adopted") else None,
            evidence=[EvidenceRef.from_dict(d) for d in data.get("evidence", [])],
            corroborating=[EvidenceRef.from_dict(d)
                           for d in data.get("corroborating", [])],
            conflicts=list(data.get("conflicts", [])),
            gate_notes=list(data.get("gate_notes", [])),
            frame_range=ByteRange.from_dict(data["frame_range"])
            if data.get("frame_range") else None,
            ranges={k: ByteRange.from_dict(v)
                    for k, v in data.get("ranges", {}).items()},
            header=data.get("header"), message=data.get("message"),
            sha256=data.get("sha256"), error=data.get("error"))

    def location(self) -> dict[str, Any]:
        """Query entry answer: the real source byte ranges for this frame."""
        return {
            "frame_id": self.frame_id,
            "status": self.status,
            "reason": self.reason,
            "protocol": self.protocol,
            "inner_protocol": self.inner_protocol,
            "boundaries": {"from": self.from_boundary, "to": self.to_boundary},
            "frame_range": self.frame_range.to_dict() if self.frame_range else None,
            "ranges": {k: r.to_dict() for k, r in self.ranges.items()},
            "header": self.header,
            "message": self.message,
            "adopted_evidence": self.adopted.to_dict() if self.adopted else None,
            "evidence": [ref.to_dict() for ref in self.evidence],
            "corroborating": [ref.to_dict() for ref in self.corroborating],
            "conflicts": self.conflicts,
            "sha256": self.sha256,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Handoff loading
# ---------------------------------------------------------------------------


def load_handoff(path: str | Path) -> tuple[dict[str, Any], dict[str, bytes], Path]:
    """Load a handoff JSON sheet and the volume files it references."""
    handoff_path = Path(path)
    base_dir = handoff_path.parent
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    volumes: dict[str, bytes] = {}
    for volume in handoff.get("volumes", []):
        volume_id = volume["id"]
        raw_path = volume.get("path")
        if raw_path:
            volume_path = Path(raw_path)
            if not volume_path.is_absolute():
                volume_path = base_dir / volume_path
            volumes[volume_id] = volume_path.read_bytes()
        elif volume.get("data_hex"):
            volumes[volume_id] = bytes.fromhex(volume["data_hex"])
    return handoff, volumes, base_dir


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------


class _Choice:
    __slots__ = ("evidence_id", "volume_id", "start", "end", "order",
                 "role", "data", "sha")

    def __init__(self, evidence_id: str, volume_id: str, start: int, end: int,
                 order: int, role: str, data: bytes) -> None:
        self.evidence_id = evidence_id
        self.volume_id = volume_id
        self.start = start
        self.end = end
        self.order = order
        self.role = role
        self.data = data
        self.sha = sha256_hex(data)

    def ref(self) -> EvidenceRef:
        return EvidenceRef(self.evidence_id, self.volume_id, self.start,
                           self.end, self.order, self.role, self.sha)


def _boundary_index(boundaries: list[Mapping[str, Any]],
                    boundary_id: str) -> int:
    for index, boundary in enumerate(boundaries):
        if boundary["id"] == boundary_id:
            return index
    raise HandoffError(f"handoff references unknown boundary {boundary_id!r}")


def _validate_boundaries(handoff: Mapping[str, Any]) -> list[dict[str, Any]]:
    boundaries = list(handoff.get("boundaries", []))
    if len(boundaries) < 2:
        raise HandoffError("handoff needs at least two signed boundaries")
    seen: set[str] = set()
    last_offset = -1
    for boundary in boundaries:
        bid = boundary.get("id")
        if not bid or bid in seen:
            raise HandoffError(f"boundary ids must be unique and present: {boundary!r}")
        seen.add(bid)
        offset = int(boundary["offset"])
        if offset < 0 or offset < last_offset:
            raise HandoffError(
                f"boundary {bid!r} offsets must be strictly increasing")
        last_offset = offset
        if not boundary.get("signature"):
            raise HandoffError(
                f"boundary {bid!r} is not signed (missing 'signature')")
    return boundaries


def _volume_orders(handoff: Mapping[str, Any]) -> dict[str, int]:
    return {v["id"]: int(v.get("confirmation_order", 1))
            for v in handoff.get("volumes", [])}


def _build_fragment_choices(
    handoff: Mapping[str, Any],
    boundaries: list[Mapping[str, Any]],
    volumes: Mapping[str, bytes],
    revoked: frozenset[str],
    slot_count: int,
    slot_notes: dict[int, list[str]],
    gates: list[dict[str, Any]],
) -> dict[int, list[_Choice]]:
    choices_by_slot: dict[int, list[_Choice]] = {i: [] for i in range(slot_count)}
    orders = _volume_orders(handoff)

    for fragment in handoff.get("fragments", []):
        fid = fragment["id"]
        gate: dict[str, Any] = {"fragment_id": fid, "adopted": False,
                                "checks": [], "frame_count": 0}
        is_revoked = fid in revoked or bool(fragment.get("revoked"))

        def check(name: str, ok: bool, detail: str = "") -> bool:
            gate["checks"].append({"name": name, "ok": bool(ok),
                                   "detail": detail})
            return ok

        volume_id = fragment["volume_id"]
        if not check("volume-present", volume_id in volumes,
                     f"volume {volume_id!r}"):
            gates.append(gate)
            continue
        blob = volumes[volume_id]
        source_start = int(fragment["source_start"])
        source_end = int(fragment["source_end"])
        range_ok = 0 <= source_start < source_end <= len(blob)
        if not check("range-within-volume", range_ok,
                     f"[{source_start},{source_end}) of {len(blob)}"):
            gates.append(gate)
            continue
        fragment_bytes = blob[source_start:source_end]

        bi = _boundary_index(boundaries, fragment["from_boundary"])
        bj = _boundary_index(boundaries, fragment["to_boundary"])
        span_slots = bj - bi
        boundaries_signed = all(
            boundaries[k].get("signature") for k in range(bi, bj + 1))
        if not check("boundary-span-ordered", span_slots > 0,
                     f"{fragment['from_boundary']}->{fragment['to_boundary']} "
                     f"covers {span_slots} slot(s)"):
            gates.append(gate)
            continue
        if not check("boundaries-signed", boundaries_signed):
            gates.append(gate)
            continue

        if is_revoked:
            check("not-revoked", False, "evidence withdrawn")
            gates.append(gate)
            for slot in range(bi, bj):
                slot_notes.setdefault(slot, []).append(
                    f"fragment {fid} withdrawn")
            continue

        try:
            walked = iter_fragment_frames(fragment_bytes)
        except WireParseError as exc:
            check("fragment-frames-valid", False, str(exc))
            gates.append(gate)
            for slot in range(bi, bj):
                slot_notes.setdefault(slot, []).append(
                    f"fragment {fid} rejected: {exc}")
            continue

        gate["frame_count"] = len(walked)
        count_ok = len(walked) == span_slots
        if not check("frame-count-matches-boundaries", count_ok,
                     f"fragment has {len(walked)} frames, span needs "
                     f"{span_slots}"):
            gates.append(gate)
            for slot in range(bi, bj):
                slot_notes.setdefault(slot, []).append(
                    f"fragment {fid} rejected: frame count "
                    f"{len(walked)} != {span_slots}")
            continue
        if not all(parsed.kind for _, _, _, parsed in walked):
            check("protocols-identified", False)
            gates.append(gate)
            continue
        check("fragment-frames-valid", True,
              "; ".join(sorted({p.kind for _, _, _, p in walked})))

        # Compatibility with the signed primary evidence over the whole
        # range: every covered slot must exist inside the anchor volume and
        # sit between signed boundaries.
        anchor_id = handoff["anchor_volume"]
        anchor = volumes.get(anchor_id, b"")
        compat_ok = True
        for offset_index, slot in enumerate(range(bi, bj)):
            lo = int(boundaries[slot]["offset"])
            hi = int(boundaries[slot + 1]["offset"])
            if not (0 <= lo < hi <= len(anchor)):
                compat_ok = False
                check("anchor-coverage", False,
                      f"slot {slot} range [{lo},{hi}) outside anchor "
                      f"volume ({len(anchor)} bytes)")
                break
        check("whole-range-compatible-evidence", compat_ok,
              "all covered signed slots present in anchor roll")
        if not compat_ok:
            gates.append(gate)
            for slot in range(bi, bj):
                slot_notes.setdefault(slot, []).append(
                    f"fragment {fid} rejected: no compatible evidence for "
                    "the whole range")
            continue

        gate["adopted"] = True
        gates.append(gate)
        order = int(fragment.get("confirmation_order",
                                 orders.get(volume_id, 2)))
        role = fragment.get("role", "backup-fragment")
        for offset_index, (local_start, local_end, frame_bytes, _parsed) in \
                enumerate(walked):
            slot = bi + offset_index
            choice = _Choice(
                evidence_id=fid, volume_id=volume_id,
                start=source_start + local_start,
                end=source_start + local_end,
                order=order, role=role, data=frame_bytes)
            choices_by_slot[slot].append(choice)
    return choices_by_slot


def _header_to_dict(wire: WireFrame, volume_id: str, base: int) -> dict[str, Any]:
    def vr(pair: tuple[int, int]) -> ByteRange:
        return ByteRange(volume_id, base + pair[0], base + pair[1])

    keys = []
    for key in wire.keys:
        keys.append({
            "key": key.key.decode("utf-8", errors="replace"),
            "key_hex": key.key.hex(),
            "value": key.value.decode("utf-8", errors="replace"),
            "value_hex": key.value.hex(),
            "key_bytes_range": vr(key.key_bytes_range).to_dict(),
            "value_bytes_range": vr(key.value_bytes_range).to_dict(),
            "encoded_range": vr(key.encoded_range).to_dict(),
        })
    return {
        "magic": f"0x{wire.magic:04X}" if wire.magic is not None else None,
        "flags": wire.flags,
        "outer_seq": wire.outer_seq,
        "outer_seq_range": vr(wire.seq_range).to_dict() if wire.seq_range else None,
        "header_length_words": wire.header_length_words,
        "header_section_range": vr(wire.section_range).to_dict()
        if wire.section_range else None,
        "protocol_id": wire.protocol_id,
        "inner_protocol": INNER_COMPACT
        if wire.protocol_id == HEADER_PROTOCOL_COMPACT else INNER_BINARY,
        "protocol_id_range": vr(wire.protocol_range).to_dict()
        if wire.protocol_range else None,
        "transforms": [
            {"id": t.transform_id, "name": t.name,
             "id_range": vr(t.id_range).to_dict()}
            for t in wire.transforms],
        "keys": keys,
        "wire_payload_range": vr(wire.payload_range).to_dict()
        if wire.payload_range else None,
        "transform_error": wire.transform_error,
    }


def _build_ranges(wire: WireFrame, volume_id: str, base: int) -> dict[str, ByteRange]:
    ranges: dict[str, ByteRange] = {
        "length_prefix": ByteRange(volume_id, base, base + 4),
        "message": ByteRange(volume_id, base + wire.message_range[0],
                             base + wire.message_range[1]),
    }
    if wire.kind == PROTO_HEADER:
        if wire.seq_range:
            ranges["outer_seq"] = ByteRange(
                volume_id, base + wire.seq_range[0], base + wire.seq_range[1])
        if wire.section_range:
            ranges["header_section"] = ByteRange(
                volume_id, base + wire.section_range[0],
                base + wire.section_range[1])
        if wire.payload_range:
            ranges["wire_payload"] = ByteRange(
                volume_id, base + wire.payload_range[0],
                base + wire.payload_range[1])
        for index, key in enumerate(wire.keys):
            ranges[f"header_key:{key.key.decode('utf-8', 'replace')}"
                   f"#{index}"] = ByteRange(
                volume_id, base + key.value_bytes_range[0],
                base + key.value_bytes_range[1])
        for transform in wire.transforms:
            ranges[f"transform:{transform.name}"] = ByteRange(
                volume_id, base + transform.id_range[0],
                base + transform.id_range[1])
    return ranges


def build_index(
    handoff: Mapping[str, Any] | str | Path,
    volumes: Mapping[str, bytes] | None = None,
    idl: Any = None,
    revoked: Iterable[str] | None = None,
) -> "FrameIndex":
    """Build a :class:`FrameIndex` from a handoff sheet and evidence bytes.

    ``handoff`` is either a parsed dict or a path to ``handoff.json``.
    When it is a path and ``volumes`` is omitted, referenced volume files
    are loaded from the sheet's directory.  ``idl`` is a loaded thriftpy2
    module, an ``.thrift`` path, or ``None`` (message begin is still read).
    """
    base_dir: Path | None = None
    if isinstance(handoff, (str, Path)):
        handoff_dict, file_volumes, base_dir = load_handoff(handoff)
        if volumes is None:
            volumes = file_volumes
        handoff = handoff_dict
    handoff = dict(handoff)
    if volumes is None:
        volumes = {}
    volumes = dict(volumes)

    boundaries = _validate_boundaries(handoff)
    anchor_id = handoff.get("anchor_volume")
    if not anchor_id or anchor_id not in volumes:
        raise HandoffError(
            f"anchor_volume {anchor_id!r} missing from available volumes")
    anchor = volumes[anchor_id]

    revoked_set = frozenset(revoked or ()) | frozenset(
        handoff.get("revoked_fragments", []))
    slot_count = len(boundaries) - 1
    slot_notes: dict[int, list[str]] = {}
    gates: list[dict[str, Any]] = []
    choices_by_slot = _build_fragment_choices(
        handoff, boundaries, volumes, revoked_set, slot_count,
        slot_notes, gates)

    idl_source: Any = idl
    if idl_source is None and handoff.get("idl"):
        idl_ref = Path(str(handoff["idl"]))
        if not idl_ref.is_absolute() and base_dir is not None:
            sheet_relative = base_dir / idl_ref
            if sheet_relative.exists():
                idl_ref = sheet_relative
        idl_source = idl_ref
    idl_module = load_idl_module(idl_source)

    records: list[FrameRecord] = []
    for slot in range(slot_count):
        frame_id = f"F{slot + 1:04d}"
        lo = int(boundaries[slot]["offset"])
        hi = int(boundaries[slot + 1]["offset"])
        if not (0 <= lo < hi <= len(anchor)):
            raise HandoffError(
                f"signed slot {frame_id} range [{lo},{hi}) outside anchor "
                f"volume {anchor_id!r} ({len(anchor)} bytes)")
        anchor_choice = _Choice(
            evidence_id=f"anchor:{anchor_id}", volume_id=anchor_id,
            start=lo, end=hi,
            order=_volume_orders(handoff).get(anchor_id, 1),
            role="primary-roll", data=anchor[lo:hi])
        choices = [anchor_choice] + choices_by_slot.get(slot, [])
        notes = list(slot_notes.get(slot, []))

        record = _resolve_slot(
            frame_id=frame_id, slot=slot,
            from_boundary=boundaries[slot]["id"],
            to_boundary=boundaries[slot + 1]["id"],
            choices=choices, notes=notes, volumes=volumes,
            idl_module=idl_module)
        records.append(record)

    return FrameIndex(handoff=handoff, volumes=volumes, records=records,
                      idl_module=idl_module, gates=gates,
                      base_dir=base_dir)


def _resolve_slot(frame_id: str, slot: int, from_boundary: str,
                  to_boundary: str, choices: list[_Choice],
                  notes: list[str], volumes: Mapping[str, bytes],
                  idl_module: Any) -> FrameRecord:
    all_refs = [c.ref() for c in choices]
    max_order = max(c.order for c in choices)
    top = [c for c in choices if c.order == max_order]
    distinct_shas = {c.sha for c in top}

    if len(distinct_shas) > 1:
        conflicts = []
        for choice in top:
            conflicts.append({
                "evidence_id": choice.evidence_id,
                "range": choice.ref().range.to_dict(),
                "order": choice.order, "role": choice.role,
                "sha256": choice.sha,
            })
        return FrameRecord(
            frame_id=frame_id, slot=slot, from_boundary=from_boundary,
            to_boundary=to_boundary, status=STATUS_PENDING,
            reason="same_level_conflicting_bytes",
            evidence=all_refs, conflicts=conflicts, gate_notes=notes,
            error=("same confirmation order evidences disagree on the "
                   "overlapping bytes; frame held for verification"))

    adopted = top[0]
    corroborating = [c.ref() for c in top if c is not adopted and c.sha == adopted.sha]
    # equal-byte lower-order evidence is corroboration too
    for choice in choices:
        if choice is not adopted and choice.sha == adopted.sha:
            ref = choice.ref()
            if ref not in corroborating:
                corroborating.append(ref)

    record = FrameRecord(
        frame_id=frame_id, slot=slot, from_boundary=from_boundary,
        to_boundary=to_boundary, status=STATUS_GAP,
        adopted=adopted.ref(), evidence=all_refs,
        corroborating=corroborating, gate_notes=notes,
        frame_range=adopted.ref().range, sha256=adopted.sha)

    try:
        wire = parse_wire_frame(adopted.data)
    except WireParseError as exc:
        record.reason = "frame_unparseable"
        record.error = str(exc)
        return record

    record.protocol = wire.kind
    record.ranges = _build_ranges(wire, adopted.volume_id, adopted.start)
    if not wire.length_matches:
        notes = notes + [
            f"length prefix declares {wire.declared_length} but slot has "
            f"{len(adopted.data) - 4} body bytes"]
        record.gate_notes = notes

    if wire.kind == PROTO_HEADER:
        record.inner_protocol = (
            INNER_COMPACT
            if wire.protocol_id == HEADER_PROTOCOL_COMPACT
            else INNER_BINARY)
        record.header = _header_to_dict(
            wire, adopted.volume_id, adopted.start)
        if wire.transform_error:
            record.reason = "transform_failed"
            record.error = wire.transform_error
            return record
        message_bytes = wire.decompressed or b""
    else:
        record.inner_protocol = (
            INNER_COMPACT if wire.kind == PROTO_FRAMED_COMPACT
            else INNER_BINARY)
        message_bytes = wire.payload

    try:
        message = decode_message(message_bytes, record.inner_protocol,
                                  idl_module)
    except WireParseError as exc:
        record.reason = "message_decode_failed"
        record.error = str(exc)
        return record

    carrier = record.ranges.get("wire_payload") or record.ranges.get("message")
    message["carrier_range"] = carrier.to_dict() if carrier else None
    message["wire_bytes"] = len(message_bytes)
    if wire.kind == PROTO_HEADER:
        message["decompressed_bytes"] = len(message_bytes)
        message["compressed_payload_range"] = (
            record.header.get("wire_payload_range") if record.header else None)
        message["compressed_bytes"] = wire.payload_range[1] - wire.payload_range[0] \
            if wire.payload_range else None
    record.message = message
    record.status = STATUS_OK
    return record


# ---------------------------------------------------------------------------
# The index / query entry point
# ---------------------------------------------------------------------------


class FrameIndex:
    """Queryable per-frame index over handoff evidence."""

    def __init__(self, handoff: Mapping[str, Any],
                 volumes: Mapping[str, bytes],
                 records: list[FrameRecord],
                 idl_module: Any = None,
                 gates: list[dict[str, Any]] | None = None,
                 base_dir: Path | None = None) -> None:
        self.handoff = dict(handoff)
        self.volumes = dict(volumes)
        self.records = records
        self.idl_module = idl_module
        self.gates = gates or []
        self.base_dir = base_dir

    # -- basic access -------------------------------------------------------

    @property
    def frames(self) -> list[FrameRecord]:
        return list(self.records)

    @property
    def ok_frames(self) -> list[FrameRecord]:
        return [r for r in self.records if r.status == STATUS_OK]

    @property
    def pending_frames(self) -> list[FrameRecord]:
        return [r for r in self.records if r.status == STATUS_PENDING]

    @property
    def gap_frames(self) -> list[FrameRecord]:
        return [r for r in self.records if r.status == STATUS_GAP]

    def get(self, frame_id: str) -> FrameRecord:
        for record in self.records:
            if record.frame_id == frame_id:
                return record
        raise KeyError(f"no frame {frame_id!r} in index")

    def query(self, frame_id: str | None = None,
              method: str | None = None,
              site: str | None = None,
              outer_seq: int | None = None,
              message_seq: int | None = None,
              status: str | None = None,
              protocol: str | None = None) -> list[FrameRecord]:
        """Filter frames.  Header ``site`` matches the ``site`` key value."""
        result: list[FrameRecord] = []
        for record in self.records:
            if frame_id is not None and record.frame_id != frame_id:
                continue
            if status is not None and record.status != status:
                continue
            if protocol is not None and record.protocol != protocol:
                continue
            if method is not None and not (
                    record.message and record.message.get("method") == method):
                continue
            if message_seq is not None and not (
                    record.message and record.message.get("seqid") == message_seq):
                continue
            if outer_seq is not None and not (
                    record.header and record.header.get("outer_seq") == outer_seq):
                continue
            if site is not None:
                header_site = None
                if record.header:
                    for key in record.header.get("keys", []):
                        if key["key"] == "site":
                            header_site = key["value"]
                field_site = None
                if record.message:
                    for value in record.message.get("fields", {}).values():
                        if isinstance(value, dict) and "site" in value:
                            field_site = value.get("site")
                if site not in (header_site, field_site):
                    continue
            result.append(record)
        return result

    def locate(self, frame_id: str) -> dict[str, Any]:
        """Return the real original byte ranges and decoded state for a frame."""
        return self.get(frame_id).location()

    # -- evidence re-acquisition (old index replay) -------------------------

    def raw_frame_bytes(self, frame_id: str) -> bytes:
        """Return the exact adopted original bytes for a frame.

        The bytes are read back from the evidence volume through the stored
        :class:`ByteRange`; no re-encoding is involved.
        """
        record = self.get(frame_id)
        if record.adopted is None:
            raise FrameIndexError(
                f"frame {frame_id} has no adopted evidence "
                f"(status={record.status})")
        return record.adopted.range.read(self.volumes)

    def replay_message(self, frame_id: str, idl: Any = None) -> dict[str, Any]:
        """Re-decode the message at ``frame_id`` from its original bytes.

        This is the "old index re-obtains the original bytes and the message
        as it was" path: the stored range points at immutable evidence and
        thriftpy2 decodes those exact bytes again.
        """
        record = self.get(frame_id)
        if record.status != STATUS_OK:
            raise FrameIndexError(
                f"frame {frame_id} is {record.status} ({record.reason}); "
                "cannot replay a decoded message")
        module = self.idl_module
        if idl is not None:
            module = load_idl_module(idl)
        raw = self.raw_frame_bytes(frame_id)
        wire = parse_wire_frame(raw)
        if wire.kind == PROTO_HEADER:
            protocol = (INNER_COMPACT
                        if wire.protocol_id == HEADER_PROTOCOL_COMPACT
                        else INNER_BINARY)
            payload = wire.decompressed
            if payload is None:
                raise FrameIndexError(
                    f"frame {frame_id} transform failed: {wire.transform_error}")
        else:
            protocol = record.inner_protocol or INNER_BINARY
            payload = wire.payload
        return decode_message(payload, protocol, module)

    # -- persistence ---------------------------------------------------------

    def to_manifest(self) -> dict[str, Any]:
        volumes_meta = []
        for volume_id, blob in self.volumes.items():
            meta = {"id": volume_id, "size": len(blob),
                    "sha256": sha256_hex(blob)}
            for volume in self.handoff.get("volumes", []):
                if volume["id"] == volume_id and volume.get("path"):
                    meta["path"] = volume["path"]
                    break
            volumes_meta.append(meta)
        return {
            "schema": MANIFEST_SCHEMA,
            "handoff": self.handoff,
            "volumes": volumes_meta,
            "idl": self.handoff.get("idl"),
            "gates": self.gates,
            "records": [record.to_dict() for record in self.records],
        }

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.write_text(
            json.dumps(self.to_manifest(), ensure_ascii=False, indent=2,
                       sort_keys=False) + "\n",
            encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: str | Path,
             volumes: Mapping[str, bytes] | None = None,
             idl: Any = None) -> "FrameIndex":
        manifest_path = Path(path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base_dir = manifest_path.parent
        if volumes is None:
            volumes = {}
            for meta in manifest.get("volumes", []):
                raw_path = meta.get("path")
                if raw_path:
                    volume_path = Path(raw_path)
                    if not volume_path.is_absolute():
                        volume_path = base_dir / volume_path
                    volumes[meta["id"]] = volume_path.read_bytes()
                elif meta.get("data_hex"):
                    volumes[meta["id"]] = bytes.fromhex(meta["data_hex"])
        handoff = manifest["handoff"]
        idl_module = load_idl_module(idl) if idl is not None else None
        if idl_module is None and manifest.get("idl"):
            idl_path = Path(manifest["idl"])
            if not idl_path.is_absolute():
                idl_path = base_dir / idl_path
            if idl_path.exists():
                idl_module = load_idl_module(idl_path)
        records = [FrameRecord.from_dict(d) for d in manifest["records"]]
        return cls(handoff=handoff, volumes=volumes, records=records,
                   idl_module=idl_module, gates=manifest.get("gates", []),
                   base_dir=base_dir)

    def summary(self) -> dict[str, Any]:
        return {
            "schema": MANIFEST_SCHEMA,
            "frame_count": len(self.records),
            "ok": len(self.ok_frames),
            "pending_verification": len(self.pending_frames),
            "gap": len(self.gap_frames),
            "gates": self.gates,
            "frames": [
                {"frame_id": r.frame_id, "status": r.status,
                 "reason": r.reason, "protocol": r.protocol,
                 "inner_protocol": r.inner_protocol,
                 "method": (r.message or {}).get("method"),
                 "seqid": (r.message or {}).get("seqid"),
                 "outer_seq": (r.header or {}).get("outer_seq"),
                 "frame_range": r.frame_range.to_dict()
                 if r.frame_range else None}
                for r in self.records],
        }


def build_and_save(handoff_path: str | Path, out_path: str | Path,
                   idl: str | Path | None = None) -> FrameIndex:
    index = build_index(handoff_path, idl=idl)
    index.save(out_path)
    return index


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_index_for_cli(args: argparse.Namespace) -> FrameIndex:
    if args.index:
        return FrameIndex.load(args.index, idl=args.idl)
    if not args.handoff:
        raise SystemExit("one of --index or --handoff is required")
    return build_index(args.handoff, idl=args.idl)


def _add_query_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--frame")
    parser.add_argument("--method")
    parser.add_argument("--site")
    parser.add_argument("--outer-seq", type=int)
    parser.add_argument("--msg-seq", type=int)
    parser.add_argument("--status", choices=[STATUS_OK, STATUS_PENDING, STATUS_GAP])
    parser.add_argument("--protocol")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m thriftpy2.frameindex",
        description="Index local Thrift framed Binary/Compact/Header rolls "
                    "with evidence provenance and real byte ranges.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_index = sub.add_parser("index", help="build an index manifest from a handoff")
    p_index.add_argument("--handoff", required=True)
    p_index.add_argument("--idl")
    p_index.add_argument("--out", required=True)

    p_list = sub.add_parser("list", help="list frame statuses")
    p_list.add_argument("--index")
    p_list.add_argument("--handoff")
    p_list.add_argument("--idl")

    p_query = sub.add_parser("query", help="return a frame's real byte ranges")
    p_query.add_argument("--index")
    p_query.add_argument("--handoff")
    p_query.add_argument("--idl")
    _add_query_filters(p_query)
    p_query.add_argument("--json", action="store_true",
                         help="print full JSON location report (default)")

    args = parser.parse_args(argv)

    if args.command == "index":
        index = build_index(args.handoff, idl=args.idl)
        out = index.save(args.out)
        print(f"wrote {out}")
        print(json.dumps(index.summary(), ensure_ascii=False, indent=2))
        return 0

    index = _load_index_for_cli(args)
    if args.command == "list":
        print(json.dumps(index.summary(), ensure_ascii=False, indent=2))
        return 0

    records = index.query(
        frame_id=args.frame, method=args.method, site=args.site,
        outer_seq=args.outer_seq, message_seq=args.msg_seq,
        status=args.status, protocol=args.protocol)
    if not records:
        print("no matching frames", file=sys.stderr)
        return 2
    report = [record.location() for record in records]
    print(json.dumps(report if len(report) > 1 else report[0],
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
