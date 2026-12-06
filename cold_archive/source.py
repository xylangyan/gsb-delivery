"""The one-time source read window and the cold-end overlap cache.

The local volume is read through a window that touches the backing bytes
exactly once per archive attempt (``read_passes == 1``).  Every member body is
then served from the retained window bytes, the bounded overlap cache, or a
reference to an earlier member's original range -- never by re-reading the
source.  Bytes streamed for a tile are CRC/length checked against the signed
slice before they reach :func:`stream_zip`.
"""

from __future__ import annotations

import zlib
from collections import OrderedDict
from typing import Dict, Iterator, List, Optional, Tuple

from .model import PlannedMember, SignedSlice, VolumeVersion, crc32_bytes
from .errors import SourceAlreadyRead, SliceCrcMismatch


class OneTimeSource:
    """A source volume with a single read window."""

    def __init__(self, volume: VolumeVersion):
        self.volume = volume
        self._buffer: Optional[bytes] = None
        self.read_passes = 0

    def read_once(self) -> bytes:
        """Consume the one-time read window.  Calling twice is an error."""
        if self._buffer is not None:
            raise SourceAlreadyRead(
                f"source volume {self.volume.volume_id}/{self.volume.version} "
                "read window already consumed"
            )
        self.read_passes += 1
        self._buffer = self.volume.data
        return self._buffer

    def range_bytes(self, start: int, end: int) -> bytes:
        if self._buffer is None:
            raise RuntimeError("OneTimeSource.read_once() must be called first")
        return self._buffer[start:end]


class BoundedOverlapCache:
    """LRU byte cache with a finite retained-overlap budget (in bytes)."""

    def __init__(self, capacity_bytes: int):
        self.capacity_bytes = capacity_bytes
        self._entries: "OrderedDict[Tuple[int, int], bytes]" = OrderedDict()
        self.peak_occupancy = 0
        self.events: List[str] = []
        self.member_marks: List[Tuple[str, int]] = []

    def mark_member(self, member_name: str) -> None:
        self.member_marks.append((member_name, self.occupancy))

    @property
    def occupancy(self) -> int:
        return sum(len(data) for data in self._entries.values())

    def serve(self, key: Tuple[int, int], data: bytes) -> Tuple[bytes, bool]:
        """Return ``(data, hit)``, retaining ``data`` under the byte budget."""
        if key in self._entries:
            self._entries.move_to_end(key)
            self.events.append(f"overlap-cache-hit {key[0]}:{key[1]} ({len(data)}B)")
            return self._entries[key], True

        self._entries[key] = data
        self._entries.move_to_end(key)
        while self.occupancy > self.capacity_bytes and len(self._entries) > 1:
            evicted_key, evicted = self._entries.popitem(last=False)
            self.events.append(
                f"overlap-cache-evict {evicted_key[0]}:{evicted_key[1]} ({len(evicted)}B)"
            )
        if self.occupancy <= self.capacity_bytes:
            self.peak_occupancy = max(self.peak_occupancy, self.occupancy)
            self.events.append(
                f"overlap-cache-fill {key[0]}:{key[1]} ({len(data)}B) "
                f"occupancy={self.occupancy}/{self.capacity_bytes}"
            )
            return data, False

        # A single slice larger than the budget is served but not retained.
        del self._entries[key]
        self.events.append(f"overlap-cache-skip-oversize {key[0]}:{key[1]} ({len(data)}B)")
        return data, False


class MemberRangeRegistry:
    """Records the original streamed range of each emitted member.

    A later member that cites the same tail segment references the earlier
    member's recorded original bytes instead of selecting/signing new slices.
    """

    def __init__(self) -> None:
        self._ranges: Dict[str, Tuple[int, int, bytes]] = {}

    def record(self, name: str, start: int, end: int, body: bytes) -> None:
        self._ranges[name] = (start, end, body)

    def get(self, name: str) -> Tuple[int, int, bytes]:
        if name not in self._ranges:
            raise KeyError(f"referenced member {name!r} has no recorded original range")
        return self._ranges[name]

    def has(self, name: str) -> bool:
        return name in self._ranges


def _check_tile_bytes(tile: SignedSlice, actual: bytes, member_name: str) -> None:
    if len(actual) != tile.length or crc32_bytes(actual) != tile.crc32:
        raise SliceCrcMismatch(
            f"member {member_name!r} slice {tile.proof_id} range "
            f"[{tile.start},{tile.end}): expected length={tile.length} crc32="
            f"{tile.crc32:08x}, but the one-time read produced length={len(actual)} "
            f"crc32={crc32_bytes(actual):08x}; refusing to certify the body"
        )


def member_body_chunks(
    member: PlannedMember,
    source: OneTimeSource,
    cache: BoundedOverlapCache,
    registry: MemberRangeRegistry,
) -> Iterator[bytes]:
    """Yield a member's body chunks after per-slice CRC/length verification.

    The metadata (length + CRC32) used for the STORE ZIP local header comes
    from the verified signed tiling and is known before this generator is
    iterated; the actual one-time-read bytes are checked here, slice by slice.
    """
    if member.via_reference is not None:
        ref_start, ref_end, original = registry.get(member.via_reference)
        if (ref_start, ref_end) != member.interval:
            raise SliceCrcMismatch(
                f"member {member.name!r} references {member.via_reference!r} range "
                f"[{ref_start},{ref_end}) but declares {member.interval}"
            )
        member.reference_hits += 1
        # The reference reuses the prior member's original range; still verify
        # it against this member's own signed tiling.
        cursor = 0
        for tile in member.tiles:
            tile_bytes = original[cursor:cursor + tile.length]
            _check_tile_bytes(tile, tile_bytes, member.name)
            cursor += tile.length
        registry.record(member.name, member.request.start, member.request.end, original)
        cache.mark_member(member.name)
        yield original
        return

    collected = bytearray()
    for tile in member.tiles:
        actual, hit = cache.serve(
            (tile.start, tile.end), source.range_bytes(tile.start, tile.end)
        )
        _check_tile_bytes(tile, actual, member.name)
        if hit:
            member.cache_hits += 1
        else:
            member.cache_misses += 1
        collected.extend(actual)
        yield actual

    registry.record(member.name, member.request.start, member.request.end, bytes(collected))
    cache.mark_member(member.name)
