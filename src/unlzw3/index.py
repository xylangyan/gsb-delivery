"""
Read-only marker index for Unix compress (.Z / LZW) archives.

The original cataloguing rule runs over the *whole* decompressed byte stream:
starting at the beginning, whenever one or more complete marker patterns match
at the current position the longest one is recorded and the whole match is
skipped; otherwise the scan advances by one byte.  Ties between identical byte
patterns are broken by marker-table order.

This module reproduces that exact scan in one streaming pass over the
compressed codes.  The decompressed stream itself is never retained:

* only a rolling window of the last ``max_marker_length`` (<= 32) emitted
  bytes is kept;
* the LZW phrase table is kept as shared prefix/suffix arrays (one entry per
  table slot; a CLEAR code only resets the high-water mark, never the scan);
* one manifest entry per output-producing top-level code records its bit
  position, width and decompressed output range;
* matches are stored as one compact start-coordinate array per marker.

A range query therefore only does binary searches over the retained arrays and
never re-decompresses the archive or re-runs the greedy scan, so decisions
inherited from before the query window are preserved exactly.
"""

from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "CodeOrigin",
    "MarkerHit",
    "MarkerIndex",
    "QueryResult",
    "build_marker_index",
]


@dataclass(frozen=True)
class CodeOrigin:
    """A top-level compressed code that contributed bytes to a match.

    ``bit_pos`` / ``width`` locate the code inside the compressed bit stream,
    measured from the first bit after the three-byte .Z header.  ``out_start``
    / ``out_end`` are the half-open range, within that code's own emitted
    fragment, of the bytes actually used by the match.
    """

    bit_pos: int
    width: int
    out_start: int
    out_end: int


@dataclass(frozen=True)
class MarkerHit:
    """A marker accepted by the whole-volume greedy scan."""

    start: int
    end: int
    marker_index: int
    name: str
    origins: tuple


@dataclass(frozen=True)
class QueryResult:
    """Outcome of a half-open range query.

    ``counts`` maps marker name to the number of accepted matches whose start
    coordinate lies in the queried window (markers with zero hits are
    omitted).  ``earliest`` is the first such match, or ``None`` when empty.
    """

    counts: dict
    earliest: object


class MarkerIndex:
    """Read-only index of marker matches inside one .Z archive.

    Instances are produced by :func:`build_marker_index`; the constructor
    arguments are the compact retained arrays and are not a stable API.
    """

    def __init__(self, markers, total_length, hit_starts, code_starts,
                 code_bit_pos, code_widths, coord_code):
        self._markers = tuple((name, bytes(pattern)) for name, pattern in markers)
        self._total_length = total_length
        # One sorted start-coordinate array per marker.
        self._hit_starts = hit_starts
        # Manifest of every output-producing top-level code, in stream order.
        # Fragments are contiguous, so code i's end is code i+1's start (or the
        # total length for the final code) -- no separate end array is kept.
        self._code_starts = code_starts
        self._code_bit_pos = code_bit_pos
        self._code_widths = code_widths
        # Typecode used for coordinate arrays ("I" for 32-bit, "Q" for 64-bit).
        self._coord_code = coord_code

    @property
    def marker_names(self):
        return tuple(name for name, _ in self._markers)

    @property
    def total_decompressed_length(self):
        return self._total_length

    @property
    def code_count(self):
        """Number of output-producing top-level codes in the archive."""
        return len(self._code_starts)

    def _code_end(self, idx):
        if idx + 1 < len(self._code_starts):
            return self._code_starts[idx + 1]
        return self._total_length

    def _origins_for(self, start, end):
        """Reconstruct compressed-code provenance for decompressed [start, end)."""
        first = bisect_right(self._code_starts, start) - 1
        origins = []
        idx = first
        while idx < len(self._code_starts) and self._code_starts[idx] < end:
            code_start = self._code_starts[idx]
            code_end = self._code_end(idx)
            origins.append(
                CodeOrigin(
                    self._code_bit_pos[idx],
                    self._code_widths[idx],
                    max(start, code_start) - code_start,
                    min(end, code_end) - code_start,
                )
            )
            idx += 1
        return tuple(origins)

    def _make_hit(self, marker_index, start):
        pattern = self._markers[marker_index][1]
        end = start + len(pattern)
        return MarkerHit(
            start,
            end,
            marker_index,
            self._markers[marker_index][0],
            self._origins_for(start, end),
        )

    def all_hits(self):
        """Every match recorded by the whole-volume scan, in start order."""
        merged = []
        for marker_index, starts in enumerate(self._hit_starts):
            for start in starts:
                merged.append((start, marker_index))
        merged.sort()
        return [self._make_hit(marker_index, start) for start, marker_index in merged]

    def query(self, lo, hi=None):
        """Return the matches the whole-volume scan accepts inside [lo, hi).

        Only matches whose *start* coordinate falls in the half-open window are
        counted.  A match that starts inside the window but extends past ``hi``
        is still counted, because it is complete somewhere in the volume as a
        whole.  The greedy scan is never re-run, so matches accepted before
        ``lo`` keep their effect on every later decision.
        """
        if hi is None:
            hi = self._total_length
        if lo < 0 or hi < lo:
            raise ValueError("invalid query range")

        counts = {}
        earliest_start = -1
        earliest_marker = -1
        for marker_index, starts in enumerate(self._hit_starts):
            left = bisect_left(starts, lo)
            right = bisect_left(starts, hi, lo=left)
            count = right - left
            if count:
                name = self._markers[marker_index][0]
                counts[name] = counts.get(name, 0) + count
                candidate = starts[left]
                if earliest_start < 0 or candidate < earliest_start:
                    earliest_start = candidate
                    earliest_marker = marker_index

        earliest = None
        if earliest_start >= 0:
            earliest = self._make_hit(earliest_marker, earliest_start)
        return QueryResult(counts, earliest)


def _read_header(ba):
    if len(ba) < 3:
        raise ValueError("Invalid Input: Length of input too short for processing")
    if ba[0] != 0x1F or ba[1] != 0x9D:
        raise ValueError("Invalid Header Flags Byte: Incorrect magic bytes")
    flags = ba[2]
    if flags & 0x60:
        raise ValueError("Invalid Header Flags Byte: Flag byte contains invalid data")
    max_bits = flags & 0x1F
    if max_bits < 9 or max_bits > 16:
        raise ValueError("Invalid Header Flags Byte: Max code size bits out of range")
    if max_bits == 9:
        max_bits = 10  # 9 doesn't really mean 9
    return bool(flags & 0x80), max_bits


def build_marker_index(data, markers):
    """Build a :class:`MarkerIndex` for compressed ``data`` and a marker table.

    ``data`` is .Z bytes (or a :class:`pathlib.Path`); ``markers`` is an
    ordered sequence of ``(name, pattern)`` pairs, at most 16 entries, each
    pattern 1..32 bytes.  Different names may share a pattern; the first one
    in the table wins every tie.  The decompressed byte stream is never
    retained.
    """
    if isinstance(data, Path):
        ba = bytearray(data.read_bytes())
    else:
        try:
            ba = bytearray(data)
        except ValueError:
            raise TypeError("Unable to convert input data to bytearray")

    if not markers:
        raise ValueError("at least one marker is required")
    if len(markers) > 16:
        raise ValueError("at most 16 markers are supported")
    marker_table = [(name, bytes(pattern)) for name, pattern in markers]
    for _, pattern in marker_table:
        if not 1 <= len(pattern) <= 32:
            raise ValueError("marker patterns must be 1 to 32 bytes long")
    max_marker_len = max(len(pattern) for _, pattern in marker_table)

    block_mode, max_bits = _read_header(ba)
    inlen = len(ba)
    # Coordinates stay in 32 bits for everything but multi-gigabyte volumes.
    coord_code = "I" if inlen < (1 << 28) else "Q"
    if inlen == 3:
        empty = [array(coord_code) for _ in marker_table]
        return MarkerIndex(marker_table, 0, empty, array(coord_code),
                           array(coord_code), array("B"), coord_code)
    if inlen == 4:
        raise ValueError("Invalid Data: Stream ended in the middle of a code")

    # ---- LZW state, mirroring unlzw.unlzw -------------------------------
    bits = 9
    mask = 0x1FF
    end = 256 if block_mode else 255

    # Shared phrase descriptions.  Codes 0..255 are single-byte literals;
    # higher codes point at a prefix phrase plus one suffix byte.  A CLEAR
    # code only resets `end` (the high-water mark); the arrays themselves are
    # kept so a freshly created entry can safely reuse any lower index.  This
    # mirrors unlzw.unlzw, whose fixed arrays are likewise left in place.
    table_size = 1 << max_bits
    phrase_prefix = array("i", [-1]) * table_size
    phrase_suffix = array("i", range(table_size))

    # ---- Retained index arrays ------------------------------------------
    hit_starts = [array(coord_code) for _ in marker_table]
    code_starts = array(coord_code)
    code_bit_pos = array(coord_code)
    code_widths = array("B")

    # ---- Rolling-window greedy scan -------------------------------------
    # Only the last max_marker_len decompressed bytes are retained, so neither
    # the full decompressed string nor a per-byte state table is ever stored.
    window = bytearray()
    total = 0          # decompressed bytes emitted so far
    cursor = 0         # next scan position to settle by the greedy rule

    def window_base():
        return total - len(window)

    def settle(allow_partial):
        # Settle scan positions whose longest possible marker is fully visible.
        nonlocal cursor
        while True:
            visible = total - cursor
            if visible <= 0:
                return
            if not allow_partial and visible < max_marker_len:
                return
            best_index = -1
            best_len = 0
            base = window_base()
            for marker_index, (_, pattern) in enumerate(marker_table):
                length = len(pattern)
                if length <= visible and length > best_len:
                    rel = cursor - base
                    if window[rel:rel + length] == pattern:
                        best_index = marker_index
                        best_len = length
            # Strictly greater length keeps the first table entry on ties.
            if best_index >= 0:
                hit_starts[best_index].append(cursor)
                cursor += best_len
            else:
                cursor += 1

    def feed(fragment, bit_pos, width):
        nonlocal total
        code_out_start = total
        for byte in fragment:
            if len(window) == max_marker_len:
                del window[0]
            window.append(byte)
            total += 1
            settle(allow_partial=False)
        code_starts.append(code_out_start)
        code_bit_pos.append(bit_pos)
        code_widths.append(width)

    # First code: a literal read before the main loop, exactly as in unlzw.
    buf = ba[3] + (ba[4] << 8)
    final = prev = buf & mask
    buf >>= bits
    left = 16 - bits
    if prev > 255:
        raise ValueError("Invalid Data: First code must be a literal")
    feed([final], 0, bits)

    mark = 3   # start of compressed data, for bit-boundary flushes
    nxt = 5    # compressed bytes consumed so far
    while nxt < inlen:
        # Bump code width before the table overflows the current mask.
        if end >= mask and bits < max_bits:
            rem = (nxt - mark) % bits
            if rem:
                rem = bits - rem
                if rem >= inlen - nxt:
                    break
                nxt += rem
            buf = 0
            left = 0
            mark = nxt
            bits += 1
            mask = (mask << 1) + 1

        # Invariant: bytes [3, nxt) are loaded and `left` valid bits sit in
        # buf, so the next code starts at this bit position in the stream.
        this_bit_pos = (nxt - 3) * 8 - left

        buf += ba[nxt] << left
        nxt += 1
        left += 8
        if left < bits:
            if nxt == inlen:
                raise ValueError("Invalid Data: Stream ended in the middle of a code")
            buf += ba[nxt] << left
            nxt += 1
            left += 8
        code = buf & mask
        buf >>= bits
        left -= bits

        # CLEAR resets the LZW high-water mark and code width only; the phrase
        # arrays stay in place and the greedy scan is never touched.
        if code == 256 and block_mode:
            rem = (nxt - mark) % bits
            if rem:
                rem = bits - rem
                if rem > inlen - nxt:
                    break
                nxt += rem
            buf = 0
            left = 0
            mark = nxt
            bits = 9
            mask = 0x1FF
            end = 255
            continue

        temp = code
        stack = []
        if code > end:
            # KwKwK: reuse the previous phrase plus its first byte.
            if code != end + 1 or prev > end:
                raise ValueError("Invalid Data: Invalid code detected")
            stack.append(final)
            code = prev

        while code >= 256:
            stack.append(phrase_suffix[code])
            code = phrase_prefix[code]
        stack.append(code)
        final = code

        if end < mask:
            end += 1
            phrase_prefix[end] = prev
            phrase_suffix[end] = final

        prev = temp
        feed(stack[::-1], this_bit_pos, bits)

    # Settle the final up-to-(max_marker_len - 1) trailing bytes.
    settle(allow_partial=True)

    return MarkerIndex(
        marker_table,
        total,
        hit_starts,
        code_starts,
        code_bit_pos,
        code_widths,
        coord_code,
    )
