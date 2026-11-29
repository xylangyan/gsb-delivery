# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.

"""A tiny random-access archive made of fixed-size blocks.

The archive is the cold storage used by :mod:`ddsketch.window`.  It only
exposes fixed-size block reads and writes; higher level records (metadata,
ledgers, tree nodes) are layered on top of that primitive.

Records may span several blocks.  Blocks are allocated by bumping a persisted
``next_ref`` counter, so a record's blocks are contiguous and can be read back
without any extra allocation state.  Writes are performed with ``os.pwrite`` so
that a process which exits right after publishing leaves a complete artifact
behind.
"""
from __future__ import annotations

import json
import os
import struct
from fractions import Fraction
from typing import Any
from typing import Dict
from typing import cast


DEFAULT_BLOCK_SIZE = 1024
MAGIC = b"DDSWIN01"

_HEADER = struct.Struct(">8sQQ")
_CHUNK_HEADER = struct.Struct(">II")
_CHUNK_OVERHEAD = _CHUNK_HEADER.size


def encode_fraction(value):
    # type: (Fraction) -> list
    """Encode a :class:`fractions.Fraction` losslessly as JSON friendly data."""
    return [str(value.numerator), str(value.denominator)]


def decode_fraction(encoded):
    # type: (Any) -> Fraction
    """Decode data produced by :func:`encode_fraction`."""
    if isinstance(encoded, Fraction):
        return encoded
    if isinstance(encoded, int):
        return Fraction(encoded)
    if isinstance(encoded, str):
        return Fraction(encoded)
    numerator, denominator = encoded
    return Fraction(int(numerator), int(denominator))


def to_fraction(value):
    # type: (Any) -> Fraction
    """Convert a decimal-ish input to an exact fraction.

    Floats are interpreted as the decimal literal they print as (``0.10``
    becomes ``1/10``), which is what the investigation window means by a
    "decimal weight".  Strings, ints, ``Decimal`` values and ``Fraction``
    values are converted exactly.
    """
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise TypeError("a boolean is not a valid weight")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("weight must be finite, got %r" % (value,))
        return Fraction(repr(value))
    if isinstance(value, str):
        return Fraction(value)
    try:
        from decimal import Decimal

        if isinstance(value, Decimal):
            return Fraction(value)
    except ImportError:  # pragma: no cover - decimal always available
        pass
    return Fraction(value)


class WindowArchive(object):
    """A fixed-size block random access file.

    Args:
        path: filesystem path of the archive.
        block_size: size of a block in bytes.
        create: when true an existing archive is truncated and re-created.
    """

    def __init__(self, path, block_size=DEFAULT_BLOCK_SIZE, create=False):
        # type: (str, int, bool) -> None
        if block_size < 64:
            raise ValueError("block_size must be at least 64 bytes")
        self.path = path
        self.block_size = block_size
        self.read_blocks = 0
        self.write_blocks = 0

        exists = os.path.exists(path) and os.path.getsize(path) >= block_size
        if not create and not exists:
            raise IOError("window archive %r does not exist" % (path,))
        if create:
            self._fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
            self.next_ref = 1
            self._write_header(0, 0)
            self.save_metadata(self._empty_metadata())
            self.fresh = True
        else:
            self._fd = os.open(path, os.O_RDWR)
            magic, metadata_ref, next_ref = self._read_header()
            if magic != MAGIC:
                os.close(self._fd)
                self._fd = -1
                raise ValueError("%r is not a DDSketch window archive" % (path,))
            self.next_ref = max(next_ref, 1)
            self.fresh = False

    @property
    def block_reads(self):
        # type: () -> int
        return self.read_blocks

    @property
    def block_writes(self):
        # type: () -> int
        return self.write_blocks

    def reset_counters(self):
        # type: () -> None
        self.read_blocks = 0
        self.write_blocks = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self):
        # type: () -> None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def _pad(self, data):
        # type: (bytes) -> bytes
        if len(data) > self.block_size:
            raise ValueError("a block payload cannot exceed the block size")
        return data + b"\x00" * (self.block_size - len(data))

    def read_block(self, index):
        # type: (int) -> bytes
        """Read exactly one fixed-size block."""
        if index < 0:
            raise ValueError("block index must be non-negative")
        data = os.pread(self._fd, self.block_size, index * self.block_size)
        self.read_blocks += 1
        if len(data) < self.block_size:
            data = data + b"\x00" * (self.block_size - len(data))
        return data

    def write_block(self, index, data):
        # type: (int, bytes) -> None
        """Write exactly one fixed-size block."""
        if index < 0:
            raise ValueError("block index must be non-negative")
        payload = self._pad(data)
        os.pwrite(self._fd, payload, index * self.block_size)
        self.write_blocks += 1

    def _write_header(self, metadata_ref, next_ref):
        # type: (int, int) -> None
        header = _HEADER.pack(MAGIC, metadata_ref, next_ref)
        self.write_block(0, header)

    def _read_header(self):
        # type: () -> tuple
        data = self.read_block(0)
        magic, metadata_ref, next_ref = _HEADER.unpack(data[: _HEADER.size])
        return magic, metadata_ref, next_ref

    def _empty_metadata(self):
        # type: () -> Dict[str, Any]
        return {
            "format": 2,
            "block_size": self.block_size,
            "relative_accuracy": 0.1,
            "offset": 0.0,
            "capacity": 3,
            "directory": 0,
            "root_positive": 0,
            "root_negative": 0,
            "zero": encode_fraction(Fraction(0)),
        }

    def _allocate(self, count):
        # type: (int) -> int
        start = self.next_ref
        self.next_ref += count
        return start

    def write_record(self, payload):
        # type: (bytes) -> int
        """Write an opaque record and return its block reference."""
        capacity = self.block_size - _CHUNK_OVERHEAD
        chunks = [
            payload[index : index + capacity]
            for index in range(0, len(payload), capacity)
        ]
        if not chunks:
            chunks = [b""]
        start = self._allocate(len(chunks))
        for offset, chunk in enumerate(chunks):
            ref = start + offset
            next_ref = ref + 1 if offset + 1 < len(chunks) else 0
            self.write_block(ref, _CHUNK_HEADER.pack(next_ref, len(chunk)) + chunk)
        return start

    def read_record(self, ref):
        # type: (int) -> bytes
        """Read a record previously written with :meth:`write_record`."""
        if not ref:
            return b""
        parts = []
        seen = set()
        while ref:
            if ref in seen:
                raise ValueError("corrupted archive: cyclic record chain")
            seen.add(ref)
            block = self.read_block(ref)
            next_ref, length = _CHUNK_HEADER.unpack(block[: _CHUNK_OVERHEAD])
            if length > self.block_size - _CHUNK_OVERHEAD:
                raise ValueError("corrupted archive: invalid record chunk length")
            parts.append(block[_CHUNK_OVERHEAD : _CHUNK_OVERHEAD + length])
            ref = next_ref
        return b"".join(parts)

    def load_metadata(self):
        # type: () -> Dict[str, Any]
        """Read the metadata record referenced from block zero."""
        magic, metadata_ref, next_ref = self._read_header()
        if magic != MAGIC:
            raise ValueError("%r is not a DDSketch window archive" % (self.path,))
        self.next_ref = max(next_ref, 1)
        payload = self.read_record(metadata_ref)
        if not payload:
            return self._empty_metadata()
        return cast(Dict[str, Any], json.loads(payload.decode("utf-8")))

    def save_metadata(self, metadata):
        # type: (Dict[str, Any]) -> None
        """Persist metadata and publish it through block zero."""
        payload = json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        metadata_ref = self.write_record(payload)
        self._write_header(metadata_ref, self.next_ref)
