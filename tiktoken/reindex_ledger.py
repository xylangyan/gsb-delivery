"""Reindex ledger for errata-applied ASCII batches.

A batch is stored as an ordered list of byte slices: ordinary ASCII raw pieces
(``raw`` segments) and single-byte repeat segments (``repeat`` segments, which
may cover billions of bytes).  An errata sheet gives half-open deletion
intervals in original coordinates and insertion slices anchored at original
coordinates; every edit is applied simultaneously against the original.

The ledger is built against the *ordinary* tokenization (``encode_ordinary``)
of a registered :class:`tiktoken.Encoding` (pattern plus mergeable rank table,
no special tokens).  It answers:

* whether an old token still exists after the errata and which new index it
  moved to;
* which original bytes (or which inserted slice) a new token locates;
* how many old tokens are retained, and the compact equal-step index groups
  describing the remapping.

The hot path for long single-byte repeats never expands the run and never
enumerates its tokens: a uniform run is described by an arithmetic tile plan
and queries resolve indices with division.  Short materialized chunks are
tokenized with the registered tiktoken engine itself, so the compressed path
is always cross-checked against ``encode_ordinary`` on small inputs.

Retention rule (from the task specification): an old token is retained only
when a new token has the same token rank *and* covers exactly the same ordered
group of original bytes (same original half-open interval).  Bytes belonging
to insertion slices keep their own errata provenance and never impersonate
original bytes.
"""

from __future__ import annotations

import base64
import bisect
import heapq
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

try:  # tiktoken itself uses ``regex`` for its Python fallback pattern compiler
    import regex as _regex
except ImportError:  # pragma: no cover - environment dependent
    import re as _regex


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

_MAX_RANK = 1 << 62
_MATERIALIZE_LIMIT = 2_000_000
_REPEAT_EXACT_LIMIT = 4_096
_JUNCTION_GUARD_MULT = 8
_JUNCTION_GUARD_MIN = 512


def _compile_pattern(pat_str: str):
    return _regex.compile(pat_str)


def _b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def parse_rank_key(key: Any) -> bytes:
    """Parse a rank-table key from a JSON manifest.

    Keys are base64 of the token bytes (the same encoding used by tiktoken
    BPE files).  An ``ascii:`` prefix is accepted as a convenience.
    """
    if isinstance(key, bytes):
        return key
    if not isinstance(key, str):
        raise TypeError(f"rank key must be a string/bytes, got {type(key)!r}")
    if key.startswith("ascii:"):
        return key[len("ascii:"):].encode("ascii")
    return base64.b64decode(key, validate=True)


def parse_byte_value(value: Any) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        if len(value) == 1:
            return ord(value)
        return int(value, 0)
    raise TypeError(f"cannot interpret byte value {value!r}")


# ---------------------------------------------------------------------------
# Batch / errata model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Segment:
    """One warehouse slice.

    ``kind="raw"`` stores concrete ASCII bytes in ``data``.
    ``kind="repeat"`` stores ``count`` copies of the single byte ``byte``.
    """

    kind: str
    data: bytes = b""
    byte: int = 0
    count: int = 0

    @staticmethod
    def raw(data: str | bytes) -> "Segment":
        if isinstance(data, str):
            data = data.encode("ascii")
        return Segment(kind="raw", data=data)

    @staticmethod
    def repeat(byte: int | str, count: int) -> "Segment":
        value = parse_byte_value(byte)
        if not 0 <= value <= 255:
            raise ValueError(f"repeat byte must be in 0..255, got {value}")
        if count < 0:
            raise ValueError(f"repeat count must be non-negative, got {count}")
        return Segment(kind="repeat", byte=value, count=int(count))

    @property
    def length(self) -> int:
        if self.kind == "raw":
            return len(self.data)
        if self.kind == "repeat":
            return self.count
        raise ValueError(f"unknown segment kind {self.kind!r}")

    def slice_bytes(self, lo: int, hi: int) -> bytes:
        """Materialize local half-open range ``[lo, hi)``."""
        if not 0 <= lo <= hi <= self.length:
            raise IndexError(f"segment slice [{lo},{hi}) out of range for length {self.length}")
        if self.kind == "raw":
            return self.data[lo:hi]
        return bytes([self.byte]) * (hi - lo)

    def clipped(self, lo: int, hi: int) -> "Segment":
        """Return a segment covering local ``[lo, hi)`` without expanding a run."""
        if self.kind == "raw":
            return Segment(kind="raw", data=self.data[lo:hi])
        return Segment(kind="repeat", byte=self.byte, count=hi - lo)

    def all_same_byte(self) -> int | None:
        """Return the byte if every byte in this segment is identical, else None."""
        if self.kind == "repeat":
            return self.byte
        if not self.data:
            return None
        first = self.data[0]
        return first if all(b == first for b in self.data) else None


class Batch:
    """An ordered batch of :class:`Segment` pieces with original coordinates."""

    def __init__(self, segments: Sequence[Segment]):
        self.segments: list[Segment] = list(segments)
        self.starts: list[int] = []
        offset = 0
        for segment in self.segments:
            self.starts.append(offset)
            offset += segment.length
        self.length = offset

    @classmethod
    def from_manifest(cls, manifest: dict[str, Any]) -> "Batch":
        source = manifest.get("batch", manifest)
        segments: list[Segment] = []
        for item in source.get("segments", []):
            kind = item.get("type", item.get("kind", "raw"))
            if kind == "raw":
                if "data_b64" in item:
                    data = base64.b64decode(item["data_b64"])
                elif "text" in item:
                    data = item["text"].encode("ascii")
                elif "data" in item:
                    data = item["data"].encode("ascii") if isinstance(item["data"], str) else bytes(item["data"])
                else:
                    raise ValueError("raw segment needs 'text', 'data' or 'data_b64'")
                segments.append(Segment.raw(data))
            elif kind == "repeat":
                segments.append(Segment.repeat(item.get("byte", item.get("value")), item["count"]))
            else:
                raise ValueError(f"unknown segment type {kind!r}")
        return cls(segments)

    def segment_index(self, coordinate: int) -> int:
        """Index of the segment containing original coordinate ``coordinate``."""
        if not 0 <= coordinate <= self.length:
            raise IndexError(f"coordinate {coordinate} out of batch length {self.length}")
        idx = bisect.bisect_right(self.starts, coordinate) - 1
        return max(idx, 0)

    def materialize(self, lo: int = 0, hi: int | None = None) -> bytes:
        """Expand only the requested original range (used by small/verify paths)."""
        if hi is None:
            hi = self.length
        if not 0 <= lo <= hi <= self.length:
            raise IndexError(f"range [{lo},{hi}) out of batch length {self.length}")
        out = bytearray()
        first = self.segment_index(lo)
        last = self.segment_index(max(lo, hi - 1)) if hi > lo else first
        for idx in range(first, last + 1):
            seg = self.segments[idx]
            seg_start = self.starts[idx]
            local_lo = max(lo, seg_start) - seg_start
            local_hi = min(hi, seg_start + seg.length) - seg_start
            if local_hi > local_lo:
                out.extend(seg.slice_bytes(local_lo, local_hi))
        return bytes(out)

    def expanded(self) -> bytes:
        """Fully expand the batch.  Only for short materials / cross-checks."""
        return self.materialize(0, self.length)

    def pieces_in_interval(self, lo: int, hi: int) -> list[tuple[Segment, int]]:
        """Clipped segments covering original interval ``[lo, hi)``.

        Returns ``(clipped_segment, original_start_coordinate)`` pairs.  Repeat
        segments stay compressed.
        """
        if hi <= lo:
            return []
        result: list[tuple[Segment, int]] = []
        first = self.segment_index(lo)
        last = self.segment_index(hi - 1)
        for idx in range(first, last + 1):
            seg = self.segments[idx]
            seg_start = self.starts[idx]
            seg_end = seg_start + seg.length
            clip_lo = max(lo, seg_start)
            clip_hi = min(hi, seg_end)
            if clip_hi <= clip_lo:
                continue
            local_lo = clip_lo - seg_start
            local_hi = clip_hi - seg_start
            result.append((seg.clipped(local_lo, local_hi), clip_lo))
        return result


@dataclass(frozen=True)
class Deletion:
    start: int
    end: int

    def __post_init__(self) -> None:
        if not (0 <= self.start < self.end):
            raise ValueError(f"deletion interval must be half-open with start<end, got [{self.start},{self.end})")


@dataclass(frozen=True)
class Insertion:
    position: int
    data: bytes
    ins_id: int = -1

    def __post_init__(self) -> None:
        if not isinstance(self.data, (bytes, bytearray)):
            raise TypeError("insertion data must be bytes")
        object.__setattr__(self, "data", bytes(self.data))
        if not self.data:
            raise ValueError("insertion slice must be non-empty")
        if self.position < 0:
            raise ValueError(f"insertion position must be non-negative, got {self.position}")


class Errata:
    """Validated, normalized errata applied simultaneously to original coords."""

    def __init__(self, deletions: Sequence[Deletion | tuple[int, int]],
                 insertions: Sequence[Insertion | dict[str, Any] | tuple[int, bytes]]):
        raw_deletions = [d if isinstance(d, Deletion) else Deletion(int(d[0]), int(d[1]))
                          for d in deletions]
        raw_deletions.sort(key=lambda d: (d.start, d.end))
        merged: list[Deletion] = []
        for deletion in raw_deletions:
            if merged and deletion.start <= merged[-1].end:
                if deletion.end > merged[-1].end:
                    merged[-1] = Deletion(merged[-1].start, deletion.end)
            else:
                merged.append(deletion)
        self.deletions: list[Deletion] = merged

        raw_insertions: list[Insertion] = []
        for item in insertions:
            if isinstance(item, Insertion):
                ins = item
            elif isinstance(item, dict):
                data = item.get("data_b64")
                payload = base64.b64decode(data) if data else item.get("text", item.get("data", b""))
                if isinstance(payload, str):
                    payload = payload.encode("ascii")
                ins = Insertion(int(item["position"]), bytes(payload))
            else:
                ins = Insertion(int(item[0]), bytes(item[1]))
            raw_insertions.append(ins)
        raw_insertions.sort(key=lambda ins: (ins.position, len(raw_insertions)))
        self.insertions: list[Insertion] = []
        for ins_id, ins in enumerate(raw_insertions):
            self.insertions.append(Insertion(ins.position, ins.data, ins_id))

    @classmethod
    def from_manifest(cls, manifest: dict[str, Any]) -> "Errata":
        errata = manifest.get("errata", manifest)
        deletions = [Deletion(int(d["start"]), int(d["end"])) for d in errata.get("deletions", [])]
        insertions = []
        for item in errata.get("insertions", []):
            if "data_b64" in item:
                payload = base64.b64decode(item["data_b64"])
            else:
                payload = item.get("text", item.get("data", b""))
                if isinstance(payload, str):
                    payload = payload.encode("ascii")
            insertions.append(Insertion(int(item["position"]), bytes(payload)))
        return cls(deletions, insertions)

    def validate_length(self, original_length: int) -> None:
        for deletion in self.deletions:
            if deletion.end > original_length:
                raise ValueError(
                    f"deletion [{deletion.start},{deletion.end}) exceeds batch length {original_length}"
                )
        for ins in self.insertions:
            if ins.position > original_length:
                raise ValueError(
                    f"insertion at position {ins.position} exceeds batch length {original_length}"
                )

    def deleted_boolean_ranges(self) -> list[tuple[int, int]]:
        return [(d.start, d.end) for d in self.deletions]

    def is_deleted(self, coordinate: int) -> bool:
        idx = bisect.bisect_right(self._del_starts(), coordinate) - 1
        return idx >= 0 and coordinate < self.deletions[idx].end

    def _del_starts(self) -> list[int]:
        return [d.start for d in self.deletions]

    def deletion_at(self, coordinate: int) -> Deletion | None:
        idx = bisect.bisect_right(self._del_starts(), coordinate) - 1
        if idx >= 0 and coordinate < self.deletions[idx].end:
            return self.deletions[idx]
        return None


# ---------------------------------------------------------------------------
# Encoding specification
# ---------------------------------------------------------------------------

@dataclass
class EncodingSpec:
    """Serializable description of the registered tiktoken Encoding."""

    pat_str: str
    ranks: dict[bytes, int]
    name: str = "batch-encoding"

    @classmethod
    def from_manifest(cls, manifest: dict[str, Any]) -> "EncodingSpec":
        enc_manifest = manifest.get("encoding", {})
        if "encoding_name" in enc_manifest or "name" in enc_manifest and "ranks" not in enc_manifest:
            return cls._from_registered_name(enc_manifest.get("encoding_name", enc_manifest.get("name")))
        pat_str = enc_manifest["pat_str"]
        ranks = {parse_rank_key(key): int(rank) for key, rank in enc_manifest["ranks"].items()}
        return cls(pat_str=pat_str, ranks=ranks, name=enc_manifest.get("name", "batch-encoding"))

    @staticmethod
    def _from_registered_name(name: str) -> "EncodingSpec":
        import tiktoken

        enc = tiktoken.get_encoding(name)
        return EncodingSpec(pat_str=enc._pat_str, ranks=dict(enc._mergeable_ranks), name=name)

    def build(self):
        import tiktoken

        return tiktoken.Encoding(
            name=self.name,
            pat_str=self.pat_str,
            mergeable_ranks=dict(self.ranks),
            special_tokens={},
        )


def sample_encoding():
    """The task's small sample encoding.

    The rank table contains all 256 single-byte tokens (rank equals byte
    value) and exactly one approved multi-byte token, ``aa`` (rank 256).
    The pattern coalesces ASCII letters and ASCII whitespace into maximal
    runs, with a catch-all for every other byte.
    """
    import tiktoken

    ranks = {bytes([value]): value for value in range(256)}
    ranks[b"aa"] = 256
    pat_str = r"[A-Za-z]+|[ \t\r\n\v\f]+|[^A-Za-z \t\r\n\v\f]+"
    return tiktoken.Encoding(
        name="gsb-sample-aa",
        pat_str=pat_str,
        mergeable_ranks=ranks,
        special_tokens={},
    )


def sample_batch() -> Batch:
    """The worked sample original: twelve ``a`` bytes followed by ``b``."""
    return Batch([Segment.repeat(ord("a"), 12), Segment.raw(b"b")])


def sample_errata() -> Errata:
    """Delete the leftmost ``a`` (original byte 0); insert ``a`` before byte 6."""
    return Errata([Deletion(0, 1)], [Insertion(6, b"a")])


# ---------------------------------------------------------------------------
# Provenance and token records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceRef:
    """One provenance segment of a token's bytes.

    For original bytes ``kind="orig"`` and ``[start, end)`` is the original
    coordinate interval.  For inserted bytes ``kind="insert"``, ``ins_id`` is
    the errata insertion id and ``[off_lo, off_hi)`` is the slice offset.
    """

    kind: str
    start: int = -1
    end: int = -1
    ins_id: int = -1
    off_lo: int = -1
    off_hi: int = -1

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "orig":
            return {"type": "orig", "start": self.start, "end": self.end}
        return {
            "type": "insert",
            "insertion": self.ins_id,
            "offset": [self.off_lo, self.off_hi],
        }


@dataclass
class Run:
    """A contiguous run of stream bytes with one linear provenance mapping."""

    start: int
    end: int
    content: Segment
    source_kind: str  # "orig" | "insert"
    source_lo: int = 0          # original coordinate at stream ``start`` (orig)
    ins_id: int = -1
    ins_off_base: int = 0       # insertion offset at stream ``start``

    @property
    def length(self) -> int:
        return self.end - self.start

    def source_ref(self, stream_pos: int, length: int = 1) -> SourceRef:
        if self.source_kind == "orig":
            origin = self.source_lo + (stream_pos - self.start)
            return SourceRef("orig", start=origin, end=origin + length)
        offset = self.ins_off_base + (stream_pos - self.start)
        return SourceRef(
            "insert",
            ins_id=self.ins_id,
            off_lo=offset,
            off_hi=offset + length,
        )


def build_new_runs(batch: Batch, errata: Errata) -> list[Run]:
    """Build the edited stream as ordered provenance runs (no byte expansion).

    The sweep is over edit intervals and batch segments only: deletion
    complements give surviving original intervals, and insertion anchors split
    those intervals so inserted slices keep their own provenance position.
    """
    errata.validate_length(batch.length)
    total = batch.length

    survivors: list[tuple[int, int]] = []
    cursor = 0
    for deletion in errata.deletions:
        if deletion.start > cursor:
            survivors.append((cursor, deletion.start))
        cursor = max(cursor, deletion.end)
    if cursor < total:
        survivors.append((cursor, total))

    insertions_at: dict[int, list[Insertion]] = {}
    for ins in errata.insertions:
        insertions_at.setdefault(ins.position, []).append(ins)
    anchor_positions = sorted(insertions_at)

    items: list[tuple[int, int, Any]] = []
    for lo, hi in survivors:
        inner_anchors = [pos for pos in anchor_positions if lo < pos < hi]
        prev = lo
        for pos in inner_anchors:
            items.append((prev, 1, ("orig", prev, pos)))
            prev = pos
        items.append((prev, 1, ("orig", prev, hi)))
    for pos, insertion_list in insertions_at.items():
        items.append((pos, 0, ("ins", pos, insertion_list)))
    # At the same coordinate, insertions precede the original byte at that coord.
    items.sort(key=lambda item: (item[0], item[1]))

    runs: list[Run] = []
    stream_pos = 0
    for _, _, payload in items:
        kind = payload[0]
        if kind == "orig":
            _, lo, hi = payload
            for clipped, original_start in batch.pieces_in_interval(lo, hi):
                length = clipped.length
                runs.append(Run(
                    start=stream_pos,
                    end=stream_pos + length,
                    content=clipped,
                    source_kind="orig",
                    source_lo=original_start,
                ))
                stream_pos += length
        else:
            _, pos, insertion_list = payload
            for ins in insertion_list:
                data = ins.data
                runs.append(Run(
                    start=stream_pos,
                    end=stream_pos + len(data),
                    content=Segment.raw(data),
                    source_kind="insert",
                    ins_id=ins.ins_id,
                    ins_off_base=0,
                ))
                stream_pos += len(data)
    return runs


def build_old_runs(batch: Batch) -> list[Run]:
    runs: list[Run] = []
    for idx, segment in enumerate(batch.segments):
        start = batch.starts[idx]
        runs.append(
            Run(
                start=start,
                end=start + segment.length,
                content=segment,
                source_kind="orig",
                source_lo=start,
            )
        )
    return runs


def clip_runs(runs: Sequence[Run], cs: int, ce: int) -> list[Run]:
    """Clip runs to global stream span ``[cs, ce)``, preserving provenance."""
    if ce <= cs:
        return []
    starts = [run.start for run in runs]
    first = bisect.bisect_right(starts, cs) - 1
    first = max(first, 0)
    last = bisect.bisect_left(starts, ce) - 1
    result: list[Run] = []
    for idx in range(first, last + 1):
        run = runs[idx]
        if run.end <= cs or run.start >= ce:
            continue
        new_start = max(run.start, cs)
        new_end = min(run.end, ce)
        shift = new_start - run.start
        content = run.content.clipped(shift, shift + (new_end - new_start))
        result.append(
            Run(
                start=new_start,
                end=new_end,
                content=content,
                source_kind=run.source_kind,
                source_lo=run.source_lo + (shift if run.source_kind == "orig" else 0),
                ins_id=run.ins_id,
                ins_off_base=run.ins_off_base + (shift if run.source_kind == "insert" else 0),
            )
        )
    return result


def refs_for_span(pieces: Sequence[Run], ts: int, te: int) -> tuple[SourceRef, ...]:
    """Compressed provenance refs for a token stream interval ``[ts, te)``.

    Adjacent refs of the same provenance kind that are coordinate-contiguous
    (including across warehouse segment boundaries) are merged.
    """
    refs: list[SourceRef] = []
    for run in pieces:
        if run.end <= ts or run.start >= te:
            continue
        a = max(ts, run.start)
        b = min(te, run.end)
        if b <= a:
            continue
        ref = run.source_ref(a, b - a)
        if refs and _refs_mergeable(refs[-1], ref):
            refs[-1] = _merge_refs(refs[-1], ref)
        else:
            refs.append(ref)
    return tuple(refs)


def _refs_mergeable(prev: SourceRef, nxt: SourceRef) -> bool:
    if prev.kind != nxt.kind:
        return False
    if prev.kind == "orig":
        return prev.end == nxt.start
    return prev.ins_id == nxt.ins_id and prev.off_hi == nxt.off_lo


def _merge_refs(prev: SourceRef, nxt: SourceRef) -> SourceRef:
    if prev.kind == "orig":
        return SourceRef("orig", start=prev.start, end=nxt.end)
    return SourceRef("insert", ins_id=prev.ins_id, off_lo=prev.off_lo, off_hi=nxt.off_hi)


# ---------------------------------------------------------------------------
# Compressed BPE for uniform runs (exact mirror of tiktoken's heap BPE)
# ---------------------------------------------------------------------------

class _HeapState:
    __slots__ = ("prev", "end", "next_end", "next_rank", "cur_rank")

    def __init__(self) -> None:
        self.prev = -1
        self.end = 0
        self.next_end = 0
        self.next_rank = _MAX_RANK
        self.cur_rank = _MAX_RANK


def bpe_uniform_lengths(byte: int, count: int, ranks: dict[bytes, int]) -> list[int]:
    """Exact token-length sequence of ``byte**count`` under tiktoken's BPE.

    Mirrors ``_byte_pair_merge_large`` in ``src/lib.rs`` (smallest rank first,
    leftmost start on ties).  Only used for bounded calibration/tail windows.
    """
    n = count
    if n == 1:
        return [1]
    piece = bytes([byte]) * n
    state = [_HeapState() for _ in range(n)]
    state[0].end = 1
    state[0].next_end = 2
    heap: list[tuple[int, int]] = []
    for i in range(n - 1):
        rank = ranks.get(piece[i:i + 2])
        if rank is not None:
            heapq.heappush(heap, (rank, i))
            state[i].next_rank = rank
        state[i + 1].prev = i
        state[i + 1].end = i + 2
        state[i + 1].next_end = i + 3

    def potential(start: int, next_end_item: int) -> None:
        state[start].next_end = next_end_item
        state[start].next_rank = _MAX_RANK
        if next_end_item <= n:
            rank = ranks.get(piece[start:next_end_item])
            if rank is not None:
                heapq.heappush(heap, (rank, start))
                state[start].next_rank = rank

    while heap:
        rank, start = heapq.heappop(heap)
        if rank == _MAX_RANK:
            break
        if rank != state[start].next_rank:
            continue
        left_start = start
        right_start = state[left_start].end
        right_end = state[left_start].next_end
        right_next_end = state[right_start].next_end
        state[left_start].cur_rank = state[left_start].next_rank
        state[left_start].end = right_end
        potential(left_start, right_next_end)
        if right_end < len(state):
            state[right_end].prev = left_start
        if left_start > 0:
            potential(state[left_start].prev, right_end)
        state[right_start].next_rank = _MAX_RANK

    lengths: list[int] = []
    i = 0
    while i < n:
        lengths.append(state[i].end - i)
        i = state[i].end
    return lengths


def uniform_tile_lengths(byte: int, count: int, ranks: dict[bytes, int]) -> list[tuple[int, int]]:
    """Compact exact tile plan for a uniform run.

    Returns ``[(token_byte_length, token_count), ...]`` in stream order; each
    tile is the registered token ``bytes([byte])**length``.

    The greedy leftmost BPE sweep reduces a homogeneous run to a stable
    repeating interior block (the first token of a sufficiently long
    calibration run gives that block).  Only the bounded right closure can
    deviate (a final registered tile may absorb the residual), so long runs
    keep an arithmetic L-star grid up to an L-star-aligned cut and reduce the
    short right zone with the exact BPE mirror.  Nothing here iterates over
    the billion interior tokens.
    """
    uniform_ranks = {
        len(token_bytes): rank
        for token_bytes, rank in ranks.items()
        if token_bytes and all(value == byte for value in token_bytes)
    }
    # The engine's per-match fast path emits the whole chunk as one token when
    # the exact run bytes are themselves a registered token.
    if count in uniform_ranks:
        return [(count, 1)]
    max_length = max(uniform_ranks)

    if count <= _REPEAT_EXACT_LIMIT:
        lengths = bpe_uniform_lengths(byte, count, ranks)
        return _compress_lengths(lengths)

    zone = max(_JUNCTION_GUARD_MIN, _JUNCTION_GUARD_MULT * max_length + 64)
    calibration_len = min(count, max(512, _JUNCTION_GUARD_MULT * max_length + 64))
    calibration_seq = bpe_uniform_lengths(byte, calibration_len, ranks)
    block = calibration_seq[0] if calibration_seq else 1
    if block not in uniform_ranks:
        block = max(uniform_ranks)

    right_zone_len = min(count, zone + block)
    cut = (count - right_zone_len) // block * block
    tiles: list[tuple[int, int]] = []
    if cut > 0:
        tiles.append((block, cut // block))
    remainder = count - cut
    if remainder > 0:
        tiles.extend(_compress_lengths(bpe_uniform_lengths(byte, remainder, ranks)))
    return tiles


def _compress_lengths(lengths: Sequence[int]) -> list[tuple[int, int]]:
    tiles: list[tuple[int, int]] = []
    for length in lengths:
        if tiles and tiles[-1][0] == length:
            tiles[-1] = (length, tiles[-1][1] + 1)
        else:
            tiles.append((length, 1))
    return tiles


# ---------------------------------------------------------------------------
# Token plan
# ---------------------------------------------------------------------------

@dataclass
class TokenGroup:
    """A compact run of consecutive tokens sharing rank and fixed length.

    Token ``t`` (0-based within the group) has global index ``idx0 + t`` and
    stream interval ``[s0 + t*tlen, s0 + (t+1)*tlen)``.
    """

    rank: int
    tlen: int
    count: int
    s0: int
    idx0: int = -1
    # Arithmetic linear provenance for the whole tile group:
    tile_src_kind: str | None = None       # "orig" | "insert"
    tile_orig_at_s0: int = -1
    tile_ins_id: int = -1
    tile_ins_off_at_s0: int = -1
    # Explicit per-token provenance (only for count == 1 junction tokens).
    sources: tuple[SourceRef, ...] | None = None

    @property
    def byte_end(self) -> int:
        return self.s0 + self.tlen * self.count


@dataclass
class TokenRec:
    index: int
    rank: int
    token_bytes: bytes
    start: int
    end: int
    sources: tuple[SourceRef, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "rank": self.rank,
            "token_b64": _b64_encode(self.token_bytes),
            "token_ascii": self.token_bytes.decode("ascii", errors="replace")
            if all(32 <= b < 127 for b in self.token_bytes)
            else None,
            "stream_start": self.start,
            "stream_end": self.end,
            "sources": [ref.to_dict() for ref in self.sources],
        }


class TokenPlan:
    def __init__(self, groups: Sequence[TokenGroup], rank_bytes: dict[int, bytes]):
        self.groups: list[TokenGroup] = list(groups)
        self.rank_bytes = rank_bytes
        idx = 0
        for group in self.groups:
            group.idx0 = idx
            idx += group.count
        self.total_tokens = idx

    def group_for_index(self, index: int) -> TokenGroup:
        if not 0 <= index < self.total_tokens:
            raise IndexError(f"token index {index} out of range [0, {self.total_tokens})")
        starts = [group.idx0 for group in self.groups]
        pos = bisect.bisect_right(starts, index) - 1
        return self.groups[pos]

    def token_at(self, index: int) -> TokenRec:
        group = self.group_for_index(index)
        within = index - group.idx0
        start = group.s0 + within * group.tlen
        end = start + group.tlen
        token_bytes = self.rank_bytes.get(group.rank)
        if token_bytes is None:
            raise KeyError(f"rank {group.rank} not in mergeable rank table")
        if group.sources is not None:
            sources = group.sources
        elif group.tile_src_kind == "orig":
            origin = group.tile_orig_at_s0 + within * group.tlen
            sources = (SourceRef("orig", start=origin, end=origin + group.tlen),)
        elif group.tile_src_kind == "insert":
            offset = group.tile_ins_off_at_s0 + within * group.tlen
            sources = (SourceRef("insert", ins_id=group.tile_ins_id,
                                 off_lo=offset, off_hi=offset + group.tlen),)
        else:
            sources = ()
        return TokenRec(index, group.rank, token_bytes, start, end, sources)

    def token_index_at_byte(self, offset: int) -> int:
        """Index of the token whose stream span contains ``offset``."""
        if not self.groups:
            raise IndexError("empty token plan")
        starts = [group.s0 for group in self.groups]
        pos = bisect.bisect_right(starts, offset) - 1
        group = self.groups[max(pos, 0)]
        within = (offset - group.s0) // group.tlen
        return group.idx0 + min(max(within, 0), group.count - 1)

    def all_tokens(self) -> list[TokenRec]:
        return [self.token_at(i) for i in range(self.total_tokens)]


# ---------------------------------------------------------------------------
# Regex chunking over run streams (skeleton for huge repeats)
# ---------------------------------------------------------------------------

def find_chunk_spans(runs: Sequence[Run], pat_str: str, total_length: int,
                     full_limit: int = _MATERIALIZE_LIMIT) -> list[tuple[int, int]]:
    """Return regex-match spans ``[start, end)`` in stream coordinates.

    For modest streams the exact pattern is run over the expanded ASCII bytes.
    For huge streams a one-character skeleton keeps each repeat run compressed;
    maximal class patterns map a skeleton match back to the whole run span.
    """
    pattern = _compile_pattern(pat_str)
    if total_length <= full_limit:
        data = b"".join(run.content.slice_bytes(0, run.content.length) for run in runs)
        if len(data) != total_length:  # pragma: no cover - defensive
            data = b"".join(run.content.data if run.content.kind == "raw"
                            else bytes([run.content.byte]) * run.length for run in runs)
        text = data.decode("latin-1")
        return [(match.start(), match.end()) for match in pattern.finditer(text)]

    skeleton_chars: list[str] = []
    anchor: list[tuple[str, int, int]] = []  # ("lit", run_idx, byte_off) | ("rep", run_idx, 0)
    for run_idx, run in enumerate(runs):
        uniform = run.content.all_same_byte()
        if run.content.kind == "repeat" or (run.content.kind == "raw" and uniform is not None
                                            and len(run.content.data) > 1):
            # A long uniform literal behaves like a repeat for boundary purposes;
            # but keep one representative only for actual repeat segments and
            # very long uniform raw pieces.
            if run.content.kind == "repeat" or run.length > full_limit:
                skeleton_chars.append(chr(uniform if uniform is not None else run.content.byte))
                anchor.append(("rep", run_idx, 0))
                continue
        if run.content.kind == "raw":
            for off, value in enumerate(run.content.data):
                skeleton_chars.append(chr(value))
                anchor.append(("lit", run_idx, off))
        else:
            skeleton_chars.append(chr(run.content.byte))
            anchor.append(("rep", run_idx, 0))
    text = "".join(skeleton_chars)
    spans: list[tuple[int, int]] = []
    for match in pattern.finditer(text):
        ms, me = match.start(), match.end()
        cs = 0 if ms == 0 else _skeleton_boundary(anchor, ms, runs, is_start=True)
        ce = total_length if me == len(skeleton_chars) else _skeleton_boundary(anchor, me, runs, is_start=False)
        if ce < cs:  # pragma: no cover - defensive
            cs, ce = min(cs, ce), max(cs, ce)
        spans.append((cs, ce))
    return spans


def _skeleton_boundary(anchor: Sequence[tuple[str, int, int]], skel_pos: int,
                      runs: Sequence[Run], *, is_start: bool) -> int:
    kind, run_idx, off = anchor[skel_pos]
    run = runs[run_idx]
    if kind == "lit":
        return run.start + off
    # Representative byte stands for the whole uniform run.  A boundary at the
    # representative maps to the run's first byte for a start, and to the run's
    # first byte (boundary before it) for an end as well.
    return run.start


# ---------------------------------------------------------------------------
# Chunk planning
# ---------------------------------------------------------------------------

class ChunkPlanner:
    def __init__(self, enc: Any):
        self.enc = enc
        self.ranks: dict[bytes, int] = dict(enc._mergeable_ranks)
        self.rank_bytes: dict[int, bytes] = {rank: token_bytes for token_bytes, rank in self.ranks.items()}
        self.max_token_len = max((len(tb) for tb in self.ranks), default=1)
        self.core_bpe = enc._core_bpe

    def engine_slices(self, data: bytes) -> list[bytes]:
        ids = self.core_bpe.encode_single_piece(data)
        return self.enc.decode_tokens_bytes(ids)

    def plan_stream(self, runs: Sequence[Run], pat_str: str) -> TokenPlan:
        total = sum(run.length for run in runs)
        spans = find_chunk_spans(runs, pat_str, total)
        groups: list[TokenGroup] = []
        for cs, ce in spans:
            pieces = clip_runs(runs, cs, ce)
            if not pieces:
                continue
            groups.extend(self.plan_chunk(pieces))
        return TokenPlan(groups, self.rank_bytes)

    def plan_chunk(self, pieces: list[Run]) -> list[TokenGroup]:
        length = sum(piece.length for piece in pieces)
        if len(pieces) == 1 and pieces[0].content.kind == "repeat":
            return self._group_for_uniform_tile(
                pieces[0].start, pieces[0],
                uniform_tile_lengths(pieces[0].content.byte, pieces[0].length, self.ranks),
            )
        uniform_byte = _all_pieces_same_byte(pieces)
        if uniform_byte is not None and length > _MATERIALIZE_LIMIT:
            return self._plan_uniform_chunk(pieces, uniform_byte, length)
        if length <= _MATERIALIZE_LIMIT:
            return self._plan_materialized(pieces)
        return self._plan_huge_mixed(pieces, length)

    # -- materialized exact path -------------------------------------------

    def _plan_materialized(self, pieces: Sequence[Run]) -> list[TokenGroup]:
        data = b"".join(piece.content.slice_bytes(0, piece.content.length) for piece in pieces)
        slices = self.engine_slices(data)
        cs = pieces[0].start
        tokens: list[tuple[int, int, int, tuple[SourceRef, ...]]] = []
        cursor = cs
        for token_bytes in slices:
            tlen = len(token_bytes)
            ts, te = cursor, cursor + tlen
            rank = self.ranks[token_bytes]
            tokens.append((rank, tlen, ts, refs_for_span(pieces, ts, te)))
            cursor = te

        groups: list[TokenGroup] = []
        idx = 0
        while idx < len(tokens):
            rank, tlen, ts, refs = tokens[idx]
            if len(refs) == 1 and refs[0].kind in ("orig", "insert"):
                run_len = 1
                while idx + run_len < len(tokens):
                    next_rank, next_tlen, _, next_refs = tokens[idx + run_len]
                    if next_rank != rank or next_tlen != tlen or len(next_refs) != 1:
                        break
                    if not _linear_ref_continues(refs[0], run_len * tlen, next_refs[0], tlen):
                        break
                    run_len += 1
                group = TokenGroup(rank=rank, tlen=tlen, count=run_len, s0=ts)
                _attach_tile_source(group, refs[0])
                groups.append(group)
                idx += run_len
                continue
            groups.append(TokenGroup(rank=rank, tlen=tlen, count=1, s0=ts, sources=refs))
            idx += 1
        return groups

    # -- uniform chunk with junction provenance splitting -------------------

    def _plan_uniform_chunk(self, pieces: Sequence[Run], byte: int, length: int) -> list[TokenGroup]:
        tiles = uniform_tile_lengths(byte, length, self.ranks)
        return self._emit_tile_grid(pieces, pieces[0].start, tiles, byte)

    def _group_for_uniform_tile(self, s0: int, run: Run,
                                tiles: Sequence[tuple[int, int]]) -> TokenGroup:
        groups: list[TokenGroup] = []
        cursor = s0
        for tlen, count in tiles:
            group = TokenGroup(rank=self.ranks[bytes([run.content.byte]) * tlen],
                               tlen=tlen, count=count, s0=cursor)
            _attach_run_source(group, run, cursor)
            groups.append(group)
            cursor += tlen * count
        return groups

    def _emit_tile_grid(self, pieces: Sequence[Run], cs: int,
                        tiles: Sequence[tuple[int, int]], byte: int) -> list[TokenGroup]:
        """Emit tile groups, splitting tiles that cross run/junction boundaries."""
        groups: list[TokenGroup] = []
        cursor = cs
        piece_cursor = 0
        for tlen, count in tiles:
            rank = self.ranks[bytes([byte]) * tlen]
            tile_start = cursor
            remaining = count
            token_offset = 0
            while remaining > 0:
                token_stream_start = tile_start + token_offset * tlen
                token_stream_end = token_stream_start + tlen
                # Find the piece containing the token start.
                while piece_cursor < len(pieces) - 1 and pieces[piece_cursor].end <= token_stream_start:
                    piece_cursor += 1
                piece = pieces[piece_cursor]
                crosses = token_stream_start < piece.start or token_stream_end > piece.end
                if not crosses and token_stream_end <= piece.end:
                    # Count how many consecutive tiles stay inside this piece.
                    inside = min(remaining, (piece.end - token_stream_start) // tlen)
                    if inside > 0:
                        group = TokenGroup(rank=rank, tlen=tlen, count=inside,
                                           s0=token_stream_start)
                        _attach_run_source(group, piece, token_stream_start)
                        groups.append(group)
                        token_offset += inside
                        remaining -= inside
                        continue
                # Junction-crossing (or boundary) token: explicit provenance.
                refs = refs_for_span(pieces, token_stream_start, token_stream_end)
                groups.append(TokenGroup(rank=rank, tlen=tlen, count=1,
                                          s0=token_stream_start, sources=refs))
                token_offset += 1
                remaining -= 1
            cursor += tlen * count
        return groups

    # -- huge mixed chunk with a dominant uniform core ---------------------

    def _plan_huge_mixed(self, pieces: Sequence[Run], length: int) -> list[TokenGroup]:
        core_idx = None
        core_length = 0
        for idx, run in enumerate(pieces):
            uniform_byte = run.content.all_same_byte()
            run_len = run.length
            if run.content.kind == "repeat" and run_len > _REPEAT_EXACT_LIMIT and run_len > core_length:
                core_idx = idx
                core_length = run_len
                core_byte = run.content.byte
            elif uniform_byte is not None and run_len > _MATERIALIZE_LIMIT and run_len > core_length:
                core_idx = idx
                core_length = run_len
                core_byte = uniform_byte
        if core_idx is None:
            # No compressible core: the bytes are already stored materialized;
            # use the exact engine path (correctness over compression).
            return self._plan_materialized(pieces)

        core_run = pieces[core_idx]
        core_byte = core_run.content.all_same_byte() or core_run.content.byte
        left_pieces = pieces[:core_idx]
        right_pieces = pieces[core_idx + 1:]
        guard = max(_JUNCTION_GUARD_MIN, _JUNCTION_GUARD_MULT * self.max_token_len + 64)

        # Junction independence self-check; if cross-boundary merges are
        # possible, fall back to exact materialization of the whole chunk.
        if left_pieces and not self._junction_independent(left_pieces, core_byte, core_run.start, guard, side="left"):
            return self._plan_materialized(pieces)
        if right_pieces and not self._junction_independent(right_pieces, core_byte, core_run.end, guard, side="right"):
            return self._plan_materialized(pieces)

        groups: list[TokenGroup] = []
        if left_pieces:
            groups.extend(self._plan_materialized(left_pieces))
        core_tiles = uniform_tile_lengths(core_byte, core_length, self.ranks)
        core_groups = self._emit_tile_grid([core_run], core_run.start, core_tiles, core_byte)
        groups.extend(core_groups)
        if right_pieces:
            groups.extend(self._plan_materialized(right_pieces))
        return groups

    def _junction_independent(self, edge_pieces: Sequence[Run], core_byte: int,
                              junction_stream_pos: int, guard: int, *, side: str) -> bool:
        """Check ``engine(edge + c*J) == engine(edge) + engine(c*J)`` locally."""
        edge_data = b"".join(piece.content.slice_bytes(0, piece.content.length) for piece in edge_pieces)
        probe = min(guard, 4096)
        core_part = bytes([core_byte]) * probe
        try:
            if side == "left":
                combined = edge_data + core_part
                separate = self.engine_slices(edge_data) + self.engine_slices(core_part)
            else:
                combined = core_part + edge_data
                separate = self.engine_slices(core_part) + self.engine_slices(edge_data)
        except Exception:  # pragma: no cover - defensive
            return False
        return self.engine_slices(combined) == separate


def _linear_ref_continues(first_ref: SourceRef, expected_offset: int,
                          next_ref: SourceRef, tlen: int) -> bool:
    """Whether ``next_ref`` is the next tile in the same linear provenance run."""
    if next_ref.kind != first_ref.kind or (next_ref.end - next_ref.start) != tlen:
        return False
    if first_ref.kind == "orig":
        return next_ref.start == first_ref.start + expected_offset
    return (next_ref.ins_id == first_ref.ins_id
            and next_ref.off_lo == first_ref.off_lo + expected_offset)


def _attach_tile_source(group: TokenGroup, ref: SourceRef) -> None:
    if ref.kind == "orig":
        group.tile_src_kind = "orig"
        group.tile_orig_at_s0 = ref.start
    else:
        group.tile_src_kind = "insert"
        group.tile_ins_id = ref.ins_id
        group.tile_ins_off_at_s0 = ref.off_lo


def _attach_run_source(group: TokenGroup, run: Run, stream_start: int) -> None:
    if run.source_kind == "orig":
        group.tile_src_kind = "orig"
        group.tile_orig_at_s0 = run.source_lo + (stream_start - run.start)
    else:
        group.tile_src_kind = "insert"
        group.tile_ins_id = run.ins_id
        group.tile_ins_off_at_s0 = run.ins_off_base + (stream_start - run.start)


def _all_pieces_same_byte(pieces: Sequence[Run]) -> int | None:
    byte: int | None = None
    for run in pieces:
        uniform = run.content.all_same_byte()
        if uniform is None:
            return None
        if byte is None:
            byte = uniform
        elif byte != uniform:
            return None
    return byte


# ---------------------------------------------------------------------------
# Mapping groups and the ledger
# ---------------------------------------------------------------------------

@dataclass
class MappingGroup:
    kind: str                 # "retained" | "lost"
    old_start: int            # half-open old token index range
    old_end: int
    new_start: int | None = None
    new_end: int | None = None
    step: int = 1
    cause: str | None = None  # "deletion" | "realignment" for lost groups

    @property
    def count(self) -> int:
        return self.old_end - self.old_start

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "cause": self.cause,
            "old_start": self.old_start,
            "old_end": self.old_end,
            "new_start": self.new_start,
            "new_end": self.new_end,
            "step": self.step if self.kind == "retained" else None,
            "count": self.count,
        }


@dataclass
class _TileRun:
    byte_start: int
    byte_end: int
    tlen: int
    idx0: int
    rank: int


@dataclass
class _MatchRange:
    old_lo: int
    old_hi: int
    new_lo: int
    new_hi: int


def _merge_adjacent_groups(groups: Sequence[MappingGroup]) -> list[MappingGroup]:
    """Merge neighbouring groups that share kind/cause and a unit index step."""
    merged: list[MappingGroup] = []
    for group in groups:
        if not merged:
            merged.append(group)
            continue
        previous = merged[-1]
        if (previous.kind == group.kind and previous.cause == group.cause
                and previous.old_end == group.old_start):
            if group.kind == "retained" and previous.new_end == group.new_start \
                    and previous.new_start is not None and group.new_start is not None \
                    and group.step == 1 and previous.step == 1:
                merged[-1] = MappingGroup(
                    "retained", previous.old_start, group.old_end,
                    new_start=previous.new_start, new_end=group.new_end, step=1,
                )
                continue
            if group.kind == "lost":
                merged[-1] = MappingGroup(
                    "lost", previous.old_start, group.old_end, cause=previous.cause,
                )
                continue
        merged.append(group)
    return list(merged)


class ReindexLedger:
    """Builds the compact reindex ledger for one batch + errata + encoding."""

    def __init__(self, batch: Batch, errata: Errata, encoding: Any,
                 issued_old_ids: Sequence[int] | None = None):
        self.batch = batch
        self.errata = errata
        self.encoding = encoding
        self.planner = ChunkPlanner(encoding)
        self.pat_str = encoding._pat_str

        self.old_runs = build_old_runs(batch)
        self.new_runs = build_new_runs(batch, errata)
        self.old_plan = self.planner.plan_stream(self.old_runs, self.pat_str)
        self.new_plan = self.planner.plan_stream(self.new_runs, self.pat_str)

        if issued_old_ids is not None:
            issued = list(issued_old_ids)
            computed = [self.old_plan.token_at(k).rank for k in range(self.old_plan.total_tokens)]
            if issued != computed:
                mismatch = next((i for i, (a, b) in enumerate(zip(issued, computed)) if a != b),
                                min(len(issued), len(computed)))
                raise ValueError(
                    f"issued old token indices disagree with the registered encoding at "
                    f"position {mismatch}: issued length {len(issued)}, computed {len(computed)}"
                )
        self.issued_old_ids = list(issued_old_ids) if issued_old_ids is not None else None

        self.matches = self._join()
        self.mapping_groups = self._build_mapping_groups()
        self._group_starts = [group.old_start for group in self.mapping_groups]
        self._match_new_starts = [match.new_lo for match in self.matches]
        self.mixed_tokens = self._collect_mixed_tokens()

    # -- construction -------------------------------------------------------

    @classmethod
    def from_manifest(cls, manifest: dict[str, Any]) -> "ReindexLedger":
        spec = EncodingSpec.from_manifest(manifest)
        encoding = spec.build()
        batch = Batch.from_manifest(manifest)
        errata = Errata.from_manifest(manifest)
        issued = manifest.get("issued_old_tokens") or manifest.get("issued", {}).get("old_tokens")
        return cls(batch, errata, encoding, issued_old_ids=issued)

    @classmethod
    def from_json_file(cls, path: str) -> "ReindexLedger":
        with open(path, "r", encoding="utf-8") as handle:
            return cls.from_manifest(json.load(handle))

    def _old_tile_runs(self) -> list[_TileRun]:
        return [
            _TileRun(group.s0, group.byte_end, group.tlen, group.idx0, group.rank)
            for group in self.old_plan.groups
        ]

    def _new_pure_tile_runs(self) -> list[_TileRun]:
        runs: list[_TileRun] = []
        for group in self.new_plan.groups:
            if group.tile_src_kind == "orig":
                runs.append(_TileRun(
                    group.tile_orig_at_s0,
                    group.tile_orig_at_s0 + group.tlen * group.count,
                    group.tlen, group.idx0, group.rank,
                ))
            elif group.sources is not None and group.count == 1 and len(group.sources) == 1:
                ref = group.sources[0]
                if ref.kind == "orig" and ref.end - ref.start == group.tlen:
                    runs.append(_TileRun(ref.start, ref.end, group.tlen, group.idx0, group.rank))
        runs.sort(key=lambda tile: tile.byte_start)
        return runs

    def _join(self) -> list[_MatchRange]:
        old_tiles = self._old_tile_runs()
        new_tiles = self._new_pure_tile_runs()
        matches: list[_MatchRange] = []
        i = j = 0
        while i < len(old_tiles) and j < len(new_tiles):
            old = old_tiles[i]
            new = new_tiles[j]
            if old.byte_end <= new.byte_start:
                i += 1
                continue
            if new.byte_end <= old.byte_start:
                j += 1
                continue
            self._match_overlap(old, new, matches)
            if old.byte_end < new.byte_end:
                i += 1
            elif new.byte_end < old.byte_end:
                j += 1
            else:
                i += 1
                j += 1
        matches.sort(key=lambda match: match.old_lo)
        return matches

    @staticmethod
    def _match_overlap(old: _TileRun, new: _TileRun, matches: list[_MatchRange]) -> None:
        if old.tlen != new.tlen or old.rank != new.rank:
            return
        length = old.tlen
        # Exact interval equality needs coincident token-start grids.
        if (old.byte_start - new.byte_start) % length != 0:
            return
        overlap_lo = max(old.byte_start, new.byte_start)
        overlap_hi = min(old.byte_end, new.byte_end)
        residue = new.byte_start % length
        first_start = overlap_lo + (residue - overlap_lo % length) % length
        if first_start + length > overlap_hi:
            return
        count = (overlap_hi - length - first_start) // length + 1
        old_lo = old.idx0 + (first_start - old.byte_start) // length
        new_lo = new.idx0 + (first_start - new.byte_start) // length
        matches.append(_MatchRange(old_lo, old_lo + count, new_lo, new_lo + count))

    def _deletion_token_ranges(self) -> list[tuple[int, int]]:
        ranges: list[tuple[int, int]] = []
        for deletion in self.errata.deletions:
            first = self.old_plan.token_index_at_byte(deletion.start)
            last = self.old_plan.token_index_at_byte(deletion.end - 1)
            ranges.append((first, last + 1))
        ranges.sort()
        merged: list[tuple[int, int]] = []
        for lo, hi in ranges:
            if merged and lo <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        return merged

    def _build_mapping_groups(self) -> list[MappingGroup]:
        total_old = self.old_plan.total_tokens
        labeled: list[tuple[int, int, str, int | None]] = []
        for match in self.matches:
            labeled.append((match.old_lo, match.old_hi, "retained", match.new_lo))
        for lo, hi in self._deletion_token_ranges():
            labeled.append((lo, hi, "deleted", None))
        labeled.sort(key=lambda item: (item[0], item[1]))

        groups: list[MappingGroup] = []
        match_by_old = {(match.old_lo, match.old_hi): match for match in self.matches}
        cursor = 0
        for lo, hi, kind, new_lo in labeled:
            if lo < cursor:
                # Overlap between a label and an already covered range; keep the
                # earlier label (matches and deletion ranges are disjoint by
                # construction, so this is defensive only).
                if hi <= cursor:
                    continue
                lo = cursor
            if lo > cursor:
                groups.append(MappingGroup("lost", cursor, lo, cause="realignment"))
            if kind == "retained":
                match = match_by_old[(lo, hi)]
                groups.append(MappingGroup(
                    "retained", lo, hi,
                    new_start=match.new_lo, new_end=match.new_lo + (hi - lo), step=1,
                ))
            else:
                groups.append(MappingGroup("lost", lo, hi, cause="deletion"))
            cursor = max(cursor, hi)
        if cursor < total_old:
            groups.append(MappingGroup("lost", cursor, total_old, cause="realignment"))
        return _merge_adjacent_groups(groups)

    def _collect_mixed_tokens(self) -> list[TokenRec]:
        mixed: list[TokenRec] = []
        for group in self.new_plan.groups:
            if group.count != 1 or group.sources is None:
                continue
            refs = group.sources
            kinds = {ref.kind for ref in refs}
            orig_refs = [ref for ref in refs if ref.kind == "orig"]
            if ("insert" in kinds and "orig" in kinds) or len(orig_refs) > 1:
                mixed.append(self.new_plan.token_at(group.idx0))
        return mixed

    # -- public queries -----------------------------------------------------

    def old_token(self, index: int) -> TokenRec:
        return self.old_plan.token_at(index)

    def new_token(self, index: int) -> TokenRec:
        return self.new_plan.token_at(index)

    def group_for_old(self, old_index: int) -> MappingGroup:
        if not 0 <= old_index < self.old_plan.total_tokens:
            raise IndexError(f"old token index {old_index} out of range")
        pos = bisect.bisect_right(self._group_starts, old_index) - 1
        return self.mapping_groups[pos]

    def old_status(self, old_index: int) -> dict[str, Any]:
        rec = self.old_plan.token_at(old_index)
        group = self.group_for_old(old_index)
        result: dict[str, Any] = {
            "old_index": old_index,
            "rank": rec.rank,
            "token_b64": _b64_encode(rec.token_bytes),
            "token_ascii": rec.to_dict()["token_ascii"],
            "original_span": [rec.start, rec.end],
            "group": group.to_dict(),
            "cause": group.cause,
        }
        if group.kind == "retained":
            new_index = group.new_start + (old_index - group.old_start)
            new_rec = self.new_plan.token_at(new_index)
            result.update({
                "retained": True,
                "new_index": new_index,
                "new_span": [new_rec.start, new_rec.end],
                "new_sources": [ref.to_dict() for ref in new_rec.sources],
            })
        else:
            result.update({
                "retained": False,
                "new_index": None,
            })
        return result

    def new_location(self, new_index: int) -> dict[str, Any]:
        rec = self.new_plan.token_at(new_index)
        retained_old = None
        pos = bisect.bisect_right(self._match_new_starts, new_index) - 1
        if pos >= 0:
            match = self.matches[pos]
            if match.new_lo <= new_index < match.new_hi:
                retained_old = match.old_lo + (new_index - match.new_lo)
        return {
            "new_index": new_index,
            "rank": rec.rank,
            "token_b64": _b64_encode(rec.token_bytes),
            "token_ascii": rec.to_dict()["token_ascii"],
            "new_span": [rec.start, rec.end],
            "sources": [ref.to_dict() for ref in rec.sources],
            "retained_old": retained_old,
        }

    def retained_count(self) -> int:
        return sum(group.count for group in self.mapping_groups if group.kind == "retained")

    def retained_groups(self) -> list[MappingGroup]:
        return [group for group in self.mapping_groups if group.kind == "retained"]

    def mapping_groups_list(self) -> list[MappingGroup]:
        return list(self.mapping_groups)

    def mixed_provenance(self) -> list[TokenRec]:
        return list(self.mixed_tokens)

    def report(self, queries: dict[str, Iterable[int]] | None = None) -> dict[str, Any]:
        report: dict[str, Any] = {
            "encoding": {
                "name": getattr(self.encoding, "name", None),
                "pat_str": self.pat_str,
                "rank_table_size": len(self.planner.ranks),
            },
            "batch": {
                "segments": [
                    {"type": seg.kind,
                    "length": seg.length,
                    "byte": seg.byte if seg.kind == "repeat" else None,
                    "data_b64": _b64_encode(seg.data) if seg.kind == "raw" else None}
                    for seg in self.batch.segments
                ],
                "original_length": self.batch.length,
            },
            "errata": {
                "deletions": [{"start": d.start, "end": d.end} for d in self.errata.deletions],
                "insertions": [
                    {"id": ins.ins_id, "position": ins.position, "data_b64": _b64_encode(ins.data)}
                    for ins in self.errata.insertions
                ],
                "new_length": self.new_runs[-1].end if self.new_runs else 0,
            },
            "counts": {
                "old_tokens": self.old_plan.total_tokens,
                "new_tokens": self.new_plan.total_tokens,
                "retained": self.retained_count(),
                "mixed_tokens": len(self.mixed_tokens),
            },
            "mapping_groups": [group.to_dict() for group in self.mapping_groups],
            "retained_groups": [group.to_dict() for group in self.retained_groups()],
            "mixed_tokens": [rec.to_dict() for rec in self.mixed_tokens],
        }
        if queries:
            old_queries = list(queries.get("old", ()))
            new_queries = list(queries.get("new", ()))
            report["queries"] = {
                "old": [self.old_status(k) for k in old_queries],
                "new": [self.new_location(j) for j in new_queries],
            }
        return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

Ledger = ReindexLedger


def build_ledger(batch: Batch, errata: Errata, encoding: Any,
                 issued_old_ids: Sequence[int] | None = None) -> ReindexLedger:
    """Convenience factory for :class:`ReindexLedger`."""
    return ReindexLedger(batch, errata, encoding, issued_old_ids=issued_old_ids)


def _build_sample_manifest() -> dict[str, Any]:
    ranks = {_b64_encode(bytes([value])): value for value in range(256)}
    ranks[_b64_encode(b"aa")] = 256
    return {
        "encoding": {
            "name": "gsb-sample-aa",
            "pat_str": r"[A-Za-z]+|[ \t\r\n\v\f]+|[^A-Za-z \t\r\n\v\f]+",
            "ranks": ranks,
        },
        "batch": {"segments": [
            {"type": "repeat", "byte": "a", "count": 12},
            {"type": "raw", "text": "b"},
        ]},
        "errata": {
            "deletions": [{"start": 0, "end": 1}],
            "insertions": [{"position": 6, "text": "a"}],
        },
        "queries": {"old": [0, 1, 2, 3, 4, 5, 6], "new": [0, 1, 2, 3, 4, 5, 6]},
    }


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="reindex_ledger",
        description="Build and query the errata reindex ledger for a tiktoken-tokenized ASCII batch.",
    )
    parser.add_argument("task", nargs="?", help="path to a task manifest JSON (or '-' for stdin)")
    parser.add_argument("--sample", action="store_true", help="run the built-in aa sample scenario")
    parser.add_argument("--old", type=int, action="append", default=[], help="query an old token index")
    parser.add_argument("--new", type=int, action="append", default=[], help="query a new token index")
    parser.add_argument("--count-retained", action="store_true", help="print retained token count")
    parser.add_argument("--groups", action="store_true", help="include compact mapping groups")
    parser.add_argument("--mixed", action="store_true", help="include mixed-provenance tokens")
    parser.add_argument("--out", help="write the JSON report to this file instead of stdout")
    args = parser.parse_args(argv)

    if args.sample:
        manifest = _build_sample_manifest()
    else:
        if not args.task:
            parser.error("a task manifest path or --sample is required")
        if args.task == "-":
            manifest = json.loads(_read_stdin())
        else:
            with open(args.task, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)

    ledger = ReindexLedger.from_manifest(manifest)
    queries = {"old": list(args.old), "new": list(args.new)}
    if manifest.get("queries"):
        queries.setdefault("old", []).extend(manifest["queries"].get("old", []))
        queries.setdefault("new", []).extend(manifest["queries"].get("new", []))

    report = ledger.report(queries=queries if (args.old or args.new or manifest.get("queries")) else None)
    if args.count_retained:
        report["retained_count"] = ledger.retained_count()
    if not args.groups and not manifest.get("include_groups", False):
        report.pop("mapping_groups", None)
        report.pop("retained_groups", None)
    if not args.mixed and not manifest.get("include_mixed", False):
        report.pop("mixed_tokens", None)

    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    else:
        print(text)
    return 0


def _read_stdin() -> str:
    import sys

    return sys.stdin.read()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
