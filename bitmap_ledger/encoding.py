"""
On-disk encoding of bitmap chunks.

A chunk file is a self-describing container.  Every file -- including old
archives written by earlier versions of this software -- carries its actual
bit endianness and its logical length, so the logical bitmap can always be
reconstructed exactly regardless of the host machine's defaults.

Container layout (all integers unsigned LEB128 unless noted)::

    magic        4 bytes  b'BLC1'
    flags        1 byte   bit 0: endian (0 = little, 1 = big)
                          bits 1-2: encoding (0 = dense, 1 = sparse)
    length       LEB128   logical length in bits
    payload      dense  : ceil(length / 8) raw bytes (pad bits always zero)
                 sparse : 1 byte start value, LEB128 run count,
                          LEB128 run lengths (run values alternate)

The sparse payload's run lengths always sum to exactly the logical length,
so tail storage padding never participates in any computation: the logical
length is the single source of truth.
"""
from __future__ import annotations

from bitarray import bitarray
from bitarray.util import intervals

MAGIC = b"BLC1"

DENSE = 0
SPARSE = 1


def uleb128_encode(value: int) -> bytes:
    if value < 0:
        raise ValueError("uleb128 cannot encode negative values")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def uleb128_decode(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("uleb128 value too large")


def _clean(ba: bitarray) -> bitarray:
    """Return a copy whose storage padding bits are guaranteed zero."""
    out = bitarray(endian=ba.endian)
    out.extend(ba)  # fresh, zero-initialised buffer
    return out


def encode_dense(ba: bitarray) -> bytes:
    clean = _clean(ba)
    flags = 1 if ba.endian == "big" else 0  # encoding = dense = 0
    return (
        MAGIC
        + bytes([flags])
        + uleb128_encode(len(ba))
        + clean.tobytes()
    )


def encode_sparse(ba: bitarray) -> bytes:
    runs = list(intervals(ba))
    flags = (1 if ba.endian == "big" else 0) | (SPARSE << 1)
    payload = bytearray()
    payload.append(runs[0][0] if runs else 0)
    payload += uleb128_encode(len(runs))
    for value, start, stop in runs:
        payload += uleb128_encode(stop - start)
    return MAGIC + bytes([flags]) + uleb128_encode(len(ba)) + bytes(payload)


def choose_encoding(ba: bitarray) -> int:
    """Pick the smaller on-disk representation for this chunk."""
    if len(ba) == 0:
        return DENSE
    return SPARSE if len(encode_sparse(ba)) < len(encode_dense(ba)) else DENSE


def encode_chunk(ba: bitarray, encoding: int | None = None) -> bytes:
    if encoding is None:
        encoding = choose_encoding(ba)
    if encoding == DENSE:
        return encode_dense(ba)
    if encoding == SPARSE:
        return encode_sparse(ba)
    raise ValueError("unknown encoding: %r" % encoding)


def decode_chunk(data: bytes) -> bitarray:
    if data[:4] != MAGIC:
        raise ValueError("bad chunk magic; not a bitmap ledger chunk")
    flags = data[4]
    endian = "big" if flags & 1 else "little"
    encoding = (flags >> 1) & 0x3
    length, pos = uleb128_decode(data, 5)

    ba = bitarray(endian=endian)
    if encoding == DENSE:
        nbytes = (length + 7) // 8
        raw = data[pos:pos + nbytes]
        if len(raw) != nbytes:
            raise ValueError("truncated dense chunk payload")
        ba.frombytes(raw)
        del ba[length:]  # trim storage padding back to the logical size
    elif encoding == SPARSE:
        start_value = data[pos]
        pos += 1
        nruns, pos = uleb128_decode(data, pos)
        total = 0
        for _ in range(nruns):
            run_len, pos = uleb128_decode(data, pos)
            ba.extend(bitarray(run_len, endian=endian))
            if run_len:
                ba[-run_len:] = start_value
            start_value ^= 1
            total += run_len
        if total != length:
            raise ValueError("sparse runs (%d) != logical length (%d)"
                             % (total, length))
    else:
        raise ValueError("unknown chunk encoding: %d" % encoding)

    if len(ba) != length:
        raise ValueError("decoded length %d != declared length %d"
                         % (len(ba), length))
    return ba
