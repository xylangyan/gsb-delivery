"""
Domain model for the RES handover reconstruction.

A :class:`VolumeTemplate` describes the original volume as a sequence of
records.  Every record keeps its signed header (keyword, element count and
resfo type) as fact, while each physical Fortran data block either is
present as factual bytes or is lost (:class:`Hole`).  Mirror sheets
(:class:`MirrorSheet`) supply candidate blocks for identified holes; the
same sheet id always denotes the same material across periods and records.

The physical block layout (1000 elements per group, 105 for character
types, 4-byte record markers) is taken from resfo itself so that completed
volumes are readable by a standard ``resfo.read``.
"""

from __future__ import annotations

import hashlib
import io
import struct
from dataclasses import dataclass, replace
from typing import Union

import resfo
from resfo._unformatted.common import group_len, item_size
from resfo._unformatted.write import write_array_like
from resfo.types import ArrayValue

_HEADER = struct.Struct(">i8si4si")


@dataclass(frozen=True)
class BlockRef:
    """Identifies one physical Fortran data block of one record."""

    record: int
    block: int


@dataclass(frozen=True)
class Hole:
    """A lost data block; only its byte size is known (from the signed header)."""

    size: int


class MissingBlockError(Exception):
    """Raised when a volume is rendered while a hole is still uncovered."""


@dataclass(frozen=True)
class RecordSpec:
    """One record of the original volume: signed header plus data blocks."""

    keyword: str
    type_str: bytes
    length: int
    blocks: tuple[Union[bytes, Hole], ...]

    def header_bytes(self) -> bytes:
        return _HEADER.pack(
            16, self.keyword.encode("ascii"), self.length, self.type_str, 16
        )


def block_markers_ok(data: bytes) -> bool:
    """
    The naive acceptance criterion: a complete Fortran data block whose
    leading and trailing record markers both equal the payload size.

    Matching markers are necessary but never sufficient for accepting a
    replacement block; provenance (a sheet declaring coverage of the exact
    hole) is always required in addition.
    """
    if len(data) < 8:
        return False
    head = int.from_bytes(data[:4], byteorder="big", signed=True)
    tail = int.from_bytes(data[-4:], byteorder="big", signed=True)
    return head == tail == len(data) - 8


def make_record(keyword: str, array: ArrayValue) -> RecordSpec:
    """
    Build a fully factual RecordSpec, serialized by resfo's own writer and
    split into physical Fortran data blocks using resfo's grouping rules.
    """
    buffer = io.BytesIO()
    write_array_like(buffer, keyword, array)
    raw = buffer.getvalue()
    start, kw, length, type_str, end = _HEADER.unpack(raw[: _HEADER.size])
    if start != 16 or end != 16 or kw.decode("ascii") != keyword:
        raise ValueError(f"resfo writer produced an unexpected header for {keyword}")
    blocks = []
    position = _HEADER.size
    remaining = length
    per_group = group_len(type_str)
    size = item_size(type_str)
    assert size is not None
    while remaining > 0:
        count = min(per_group, remaining)
        block_size = 8 + count * size
        blocks.append(raw[position : position + block_size])
        position += block_size
        remaining -= count
    if position != len(raw):
        raise ValueError(f"record {keyword} did not split cleanly into blocks")
    return RecordSpec(keyword, type_str, length, tuple(blocks))


def lose_block(spec: RecordSpec, block_index: int) -> RecordSpec:
    """Return a copy of the record with one data block replaced by a Hole."""
    blocks = list(spec.blocks)
    blocks[block_index] = Hole(size=len(blocks[block_index]))
    return replace(spec, blocks=tuple(blocks))


@dataclass(frozen=True)
class VolumeTemplate:
    """The original volume: factual bytes plus identified holes."""

    records: tuple[RecordSpec, ...]

    def holes(self) -> dict[BlockRef, Hole]:
        return {
            BlockRef(i, j): part
            for i, spec in enumerate(self.records)
            for j, part in enumerate(spec.blocks)
            if isinstance(part, Hole)
        }

    def block_at(self, ref: BlockRef) -> Union[bytes, Hole]:
        return self.records[ref.record].blocks[ref.block]

    def render_record(self, index: int, assignment: dict[BlockRef, bytes]) -> bytes:
        spec = self.records[index]
        out = bytearray(spec.header_bytes())
        for j, part in enumerate(spec.blocks):
            if isinstance(part, Hole):
                ref = BlockRef(record=index, block=j)
                if ref not in assignment:
                    raise MissingBlockError(f"no candidate block for {ref}")
                data = assignment[ref]
                if len(data) != part.size or not block_markers_ok(data):
                    raise MissingBlockError(f"candidate block for {ref} does not fit")
                out += data
            else:
                out += part
        return bytes(out)

    def render(self, assignment: dict[BlockRef, bytes]) -> bytes:
        return b"".join(
            self.render_record(i, assignment) for i in range(len(self.records))
        )

    def factual_fingerprint(self) -> str:
        """
        Fingerprint of everything that is fact: signed headers and factual
        blocks, with holes zeroed.  Solving must never change this.
        """
        digest = hashlib.sha256()
        for spec in self.records:
            digest.update(spec.header_bytes())
            for part in spec.blocks:
                digest.update(part if isinstance(part, bytes) else b"\x00" * part.size)
        return digest.hexdigest()


@dataclass(frozen=True)
class CandidateBlock:
    """One complete Fortran data block offered for one identified target."""

    target: BlockRef
    data: bytes


@dataclass(frozen=True)
class MirrorSheet:
    """
    A supply sheet with its optional id.  The id fixes which complete
    Fortran data blocks of which original records the sheet is responsible
    for; one id is one consistent set of material across periods/records.
    """

    sheet_id: str
    blocks: tuple[CandidateBlock, ...]


@dataclass(frozen=True)
class Receipt:
    """
    A field verified by the handover agent for one period: either the
    activity state ("active") or the reading ("value") of one cell.
    """

    period: int
    cell: int
    field: str
    value: Union[bool, float]
