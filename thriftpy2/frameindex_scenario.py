"""Deterministic local fixture for the GSB1109 frame-index task.

Builds the exact collection described in the handoff prompt with thriftpy2:

1. ``F1`` -- THeader frame carrying key ``site=A`` (plus ``device``),
   outer sequence id ``7`` and a ``zlib`` transform, wrapping a Compact
   ``appendCapture`` message whose message sequence id is also ``7``.
2. ``F2`` -- an ordinary framed Binary ``markSwitch`` frame (no Header
   context of any kind).
3. ``F3`` -- a THeader frame for the *other* site ``B`` (outer sequence
   ``21``, no transform, Binary inner protocol).

The primary roll contains the three frames with the middle two regions
damaged in place (lengths preserved); a corrected roll volume holds the good
``F1 + F2`` slice at a non-zero real byte range.  The module also builds the
same-level conflicting-evidence scenario used to exercise
``pending_verification``.

The assembler only *writes* fixtures; the indexer itself never re-encodes
evidence bytes.
"""

from __future__ import annotations

import copy
import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import thriftpy2
from thriftpy2.protocol.binary import TBinaryProtocol
from thriftpy2.protocol.compact import TCompactProtocol
from thriftpy2.thrift import TMessageType
from thriftpy2.transport.header import (
    THeaderSubprotocolID,
    THeaderTransformID,
    THeaderTransport,
)
from thriftpy2.transport.memory import TMemoryBuffer

from .frameindex import HANDOFF_SCHEMA, parse_wire_frame

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IDL_PATH = REPO_ROOT / "tests" / "fixtures" / "frame_collection.thrift"
FIXTURE_DIR = REPO_ROOT / "fixtures" / "frame_collection"

VOL_PRIMARY = "VOL_PRIMARY"
VOL_CORRECT = "VOL_CORRECT"
VOL_PEER_A = "VOL_PEER_A"
VOL_PEER_B = "VOL_PEER_B"

FRAGMENT_PREFIX_LEN = 64
FRAGMENT_SUFFIX = b"GSB1109-corrected-roll-trailer\x00"


@dataclass
class CollectionScenario:
    idl_path: Path
    idl_module: Any
    f1_header_compact_a: bytes
    f2_framed_binary: bytes
    f3_header_b: bytes
    primary_roll: bytes
    corrected_roll: bytes
    fragment_start: int
    fragment_end: int
    handoff: dict[str, Any]
    handoff_withdrawn: dict[str, Any]
    conflict_handoff: dict[str, Any]
    conflict_volumes: dict[str, bytes]
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def good_middle(self) -> bytes:
        return self.f1_header_compact_a + self.f2_framed_binary


def load_scenario_idl(idl_path: str | Path | None = None) -> tuple[Path, Any]:
    path = Path(idl_path) if idl_path else DEFAULT_IDL_PATH
    module = thriftpy2.load(str(path), module_name="gsb_frame_collection_fixture_thrift")
    return path, module


def _write_message(protocol_cls: type, method: str, seqid: int,
                   args_struct: Any) -> bytes:
    buffer = TMemoryBuffer()
    protocol = protocol_cls(buffer)
    protocol.write_message_begin(method, TMessageType.CALL, seqid)
    protocol.write_struct(args_struct)
    protocol.write_message_end()
    return buffer.getvalue()


def build_framed(protocol_cls: type, method: str, seqid: int,
                 args_struct: Any) -> bytes:
    payload = _write_message(protocol_cls, method, seqid, args_struct)
    return struct.pack("!i", len(payload)) + payload


def build_header_frame(*, idl_module: Any, headers: dict[bytes, bytes],
                       outer_seq: int, transform_zlib: bool,
                       inner_protocol: int, method: str, msg_seqid: int,
                       args_struct: Any) -> bytes:
    underlying = TMemoryBuffer()
    transport = THeaderTransport(underlying, default_protocol=inner_protocol)
    from thriftpy2.protocol.header import THeaderProtocol

    protocol = THeaderProtocol(transport, default_protocol=inner_protocol)
    for key, value in headers.items():
        transport.set_header(key, value)
    if transform_zlib:
        transport.add_transform(THeaderTransformID.ZLIB)
    protocol.write_message_begin(method, TMessageType.CALL, msg_seqid)
    protocol.write_struct(args_struct)
    protocol.write_message_end()
    transport.flush()
    return underlying.getvalue()


def _corrupt_middle(f1: bytes, f2: bytes) -> tuple[bytes, bytes, dict[str, Any]]:
    """Damage F1's compressed trailer and F2's version word in place.

    Lengths stay identical so the signed boundary offsets remain the frame
    edges; the damaged bytes make each primary slot fail on its own.
    """
    wire1 = parse_wire_frame(f1)
    assert wire1.payload_range is not None
    p1 = bytearray(f1)
    payload_start, payload_end = wire1.payload_range
    # Zero the zlib Adler-32 trailer -> deterministic checksum failure while
    # the Header section (outer seq / keys / transform id) stays intact.
    p1[payload_end - 4:payload_end] = b"\x00\x00\x00\x00"
    bad_f1 = bytes(p1)

    p2 = bytearray(f2)
    p2[4:8] = b"\x00\x00\x00\x00"  # overwrite TBinary version marker
    bad_f2 = bytes(p2)

    damage = {
        "f1_zlib_trailer_range": [payload_end - 4, payload_end],
        "f2_binary_version_range": [4, 8],
    }
    return bad_f1, bad_f2, damage


def _signed(boundary_id: str, seq: int, offset: int, detail: str) -> dict[str, Any]:
    return {"id": boundary_id, "offset": offset,
            "signature": f"gsb1109-sig:{boundary_id}:{seq}",
            "confirm_seq": seq, "signed_by": "handoff-clerk",
            "detail": detail}


def build_collection_scenario(
    idl_path: str | Path | None = None,
    *,
    write_files: bool = False,
    output_dir: str | Path | None = None,
) -> CollectionScenario:
    path, idl = load_scenario_idl(idl_path)

    record_a = idl.CaptureRecord(
        site="A", sequence=7,
        command_note="header outer seq 7; compact message seq 7; zlib",
        tags=["zlib", "compact", "site-A"])
    f1 = build_header_frame(
        idl_module=idl,
        headers={b"site": b"A", b"device": b"D-07"},
        outer_seq=7, transform_zlib=True,
        inner_protocol=THeaderSubprotocolID.COMPACT,
        method="appendCapture", msg_seqid=7,
        args_struct=idl.CollectionIndexService.appendCapture_args(
            record=record_a))

    switch = idl.SwitchEvent(
        site="A", from_volume=VOL_PRIMARY, to_volume=VOL_CORRECT,
        overlap_offset=0)
    f2 = build_framed(
        TBinaryProtocol, "markSwitch", 8,
        idl.CollectionIndexService.markSwitch_args(event=switch))

    notice_b = idl.SiteNotice(
        site="B", outer_sequence=21, role="relay")
    f3 = build_header_frame(
        idl_module=idl,
        headers={b"site": b"B", b"device": b"D-09"},
        outer_seq=21, transform_zlib=False,
        inner_protocol=THeaderSubprotocolID.BINARY,
        method="announceSite", msg_seqid=21,
        args_struct=idl.CollectionIndexService.announceSite_args(
            notice=notice_b))

    bad_f1, bad_f2, damage = _corrupt_middle(f1, f2)
    primary_roll = bad_f1 + bad_f2 + f3

    prefix = (b"GSB1109-CORRECTED-ROLL|"
              b"volume=VOL_CORRECT|kind=corrected-dump|")
    prefix = prefix + b"\x00" * (FRAGMENT_PREFIX_LEN - len(prefix))
    assert len(prefix) == FRAGMENT_PREFIX_LEN
    good_middle = f1 + f2
    fragment_start = FRAGMENT_PREFIX_LEN
    fragment_end = fragment_start + len(good_middle)
    corrected_roll = prefix + good_middle + FRAGMENT_SUFFIX

    b0 = 0
    b1 = len(f1)
    b2 = len(f1) + len(f2)
    b3 = len(primary_roll)

    handoff: dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "description": "GSB1109 collection: Header(A,outer=7,zlib,Compact,msg=7) "
                      "+ framed Binary + Header(B,outer=21)",
        "anchor_volume": VOL_PRIMARY,
        "idl": path.name,
        "volumes": [
            {"id": VOL_PRIMARY, "path": "primary-roll.bin",
             "confirmation_order": 1, "role": "primary-roll"},
            {"id": VOL_CORRECT, "path": "corrected-roll.bin",
             "confirmation_order": 2, "role": "corrected-roll"},
        ],
        "boundaries": [
            _signed("B0", 1, b0, "start of F1 Header/Compact-zlib"),
            _signed("B1", 2, b1, "F1/F2 boundary, after the compressed payload"),
            _signed("B2", 3, b2, "F2/F3 boundary before Header site B"),
            _signed("B3", 4, b3, "end of roll"),
        ],
        "fragments": [
            {"id": "CF_MID", "volume_id": VOL_CORRECT,
             "source_start": fragment_start, "source_end": fragment_end,
             "from_boundary": "B0", "to_boundary": "B2",
             "internal_boundary": "B1",
             "confirmation_order": 2, "role": "correction",
             "covers_frames": ["F0001", "F0002"],
             "note": "Corrected slice whose real range covers the middle "
                     "two frames; replaces the damaged F1/F2 bytes only."},
        ],
    }
    handoff_withdrawn = copy.deepcopy(handoff)
    handoff_withdrawn["id"] = "handoff-withdrawn"
    handoff_withdrawn["revoked_fragments"] = ["CF_MID"]
    handoff_withdrawn["description"] = (
        handoff["description"] + " | correction evidence withdrawn")

    conflict = build_conflict_scenario(idl=idl)

    scenario = CollectionScenario(
        idl_path=path, idl_module=idl,
        f1_header_compact_a=f1, f2_framed_binary=f2, f3_header_b=f3,
        primary_roll=primary_roll, corrected_roll=corrected_roll,
        fragment_start=fragment_start, fragment_end=fragment_end,
        handoff=handoff, handoff_withdrawn=handoff_withdrawn,
        conflict_handoff=conflict["handoff"],
        conflict_volumes=conflict["volumes"],
        notes={"damage": damage,
               "boundary_offsets": {"B0": b0, "B1": b1, "B2": b2, "B3": b3},
               "fragment_local": {"start": fragment_start,
                                  "end": fragment_end}})

    if write_files:
        write_scenario_files(scenario, output_dir or FIXTURE_DIR)
    return scenario


def build_conflict_scenario(idl_path: str | Path | None = None,
                            idl: Any = None) -> dict[str, Any]:
    """Two same-order rolls disagree on the overlapping middle frame."""
    if idl is None:
        _, idl = load_scenario_idl(idl_path)

    def capture(seq: int, note: str, tags: list[str]) -> bytes:
        record = idl.CaptureRecord(site="A", sequence=seq,
                                   command_note=note, tags=tags)
        return build_framed(
            TBinaryProtocol, "appendCapture", seq,
            idl.CollectionIndexService.appendCapture_args(record=record))

    g0 = capture(1, "independent-before", ["before"])
    contest_a = capture(2, "peer-alpha-bytes", ["alpha"])
    contest_b = capture(2, "peer-beta-bytes", ["beta"])
    g2 = capture(3, "independent-after", ["after"])

    roll_a = g0 + contest_a + g2
    roll_b = g0 + contest_b + g2

    b0, b1, b2, b3 = 0, len(g0), len(g0) + len(contest_a), len(roll_a)
    peer_start = len(g0)
    peer_end = len(g0) + len(contest_b)

    handoff = {
        "schema": HANDOFF_SCHEMA,
        "description": "Two same-confirmation-order rolls overlap on F2; "
                       "bytes differ -> F0002 pending, F0001/F0003 readable",
        "anchor_volume": VOL_PEER_A,
        "idl": DEFAULT_IDL_PATH.name,
        "volumes": [
            {"id": VOL_PEER_A, "path": "conflict-roll-a.bin",
             "confirmation_order": 1, "role": "primary-roll"},
            {"id": VOL_PEER_B, "path": "conflict-roll-b.bin",
             "confirmation_order": 1, "role": "peer-roll"},
        ],
        "boundaries": [
            _signed("CB0", 1, b0, "start"),
            _signed("CB1", 2, b1, "F1/F2"),
            _signed("CB2", 3, b2, "F2/F3 overlap end"),
            _signed("CB3", 4, b3, "end"),
        ],
        "fragments": [
            {"id": "PEER_MID", "volume_id": VOL_PEER_B,
             "source_start": peer_start, "source_end": peer_end,
             "from_boundary": "CB1", "to_boundary": "CB2",
             "confirmation_order": 1, "role": "peer-roll",
             "note": "Same-level overlapping dump with different bytes."},
        ],
    }
    volumes = {VOL_PEER_A: roll_a, VOL_PEER_B: roll_b}
    return {"handoff": handoff, "volumes": volumes,
            "frames": {"g0": g0, "contest_a": contest_a,
                       "contest_b": contest_b, "g2": g2}}


def write_scenario_files(scenario: CollectionScenario,
                         output_dir: str | Path) -> Path:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "frame_collection.thrift").write_text(
        scenario.idl_path.read_text(encoding="utf-8"), encoding="utf-8")
    (out / "primary-roll.bin").write_bytes(scenario.primary_roll)
    (out / "corrected-roll.bin").write_bytes(scenario.corrected_roll)
    (out / "conflict-roll-a.bin").write_bytes(
        scenario.conflict_volumes[VOL_PEER_A])
    (out / "conflict-roll-b.bin").write_bytes(
        scenario.conflict_volumes[VOL_PEER_B])
    (out / "handoff.json").write_text(
        json.dumps(scenario.handoff, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    (out / "handoff-withdrawn.json").write_text(
        json.dumps(scenario.handoff_withdrawn, ensure_ascii=False, indent=2)
        + "\n", encoding="utf-8")
    (out / "conflict-handoff.json").write_text(
        json.dumps(scenario.conflict_handoff, ensure_ascii=False, indent=2)
        + "\n", encoding="utf-8")
    return out
