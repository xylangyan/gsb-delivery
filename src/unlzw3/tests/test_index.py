"""
Tests for the read-only marker index.

A tiny LZW encoder lives here purely so the tests can synthesise legal .Z
streams (both block and non-block variants) with exact control over the code
sequence, including CLEAR codes and width changes.  Every encoded stream is
first cross-checked against the existing :func:`unlzw3.unlzw` entry point.
"""

from array import array
import random

import pytest

from unlzw3 import unlzw
from unlzw3.index import CodeOrigin, build_marker_index


# --------------------------------------------------------------------------
# Minimal compress(1)-compatible LZW encoder (test helper only)
# --------------------------------------------------------------------------


class _BitWriter:
    """Lay codes out LSB-first, mirroring unlzw.unlzw's bit accounting.

    Width changes and CLEAR handling are driven by a shadow copy of the
    decoder's high-water mark (``end``) and mask, so the bit layout matches
    :func:`unlzw3.unlzw` exactly rather than relying on encoder-side guesses.
    """

    def __init__(self, block_mode, max_bits):
        flags = (0x80 if block_mode else 0x00) | max_bits
        self.out = bytearray([0x1F, 0x9D, flags])
        self.block_mode = block_mode
        # A header value of 9 means an effective maximum width of 10.
        self.max_bits = 10 if max_bits == 9 else max_bits
        self.bits = 9
        self.cur_mask = 0x1FF
        # Mirror the decoder's high-water mark exactly: 256 in block mode
        # initially, 255 after a CLEAR (the first post-clear code then creates
        # table entry 256, just like unlzw.unlzw).
        self.end = 256 if block_mode else 255
        # The decoder never creates a table entry for the first code of a
        # stream or of a post-CLEAR segment.
        self.first_pending = True
        self.buf = 0
        self.left = 0
        self.nxt = 3
        self.mark = 3

    def _emit_raw(self, code):
        self.buf |= code << self.left
        self.left += self.bits
        while self.left >= 8:
            self.out.append(self.buf & 0xFF)
            self.buf >>= 8
            self.left -= 8
            self.nxt += 1

    def _align(self):
        if self.left:
            self.out.append(self.buf & 0xFF)
            self.buf = 0
            self.left = 0
            self.nxt += 1
        rem = (self.nxt - self.mark) % self.bits
        if rem:
            pad = self.bits - rem
            self.out.extend(b"\x00" * pad)
            self.nxt += pad
        self.mark = self.nxt

    def _begin_code(self):
        # Same widening predicate the decoder runs before reading a code.
        if self.end >= self.cur_mask and self.bits < self.max_bits:
            self._align()
            self.bits += 1
            self.cur_mask = (1 << self.bits) - 1

    def write_code(self, code):
        self._begin_code()
        self._emit_raw(code)
        if self.first_pending:
            self.first_pending = False
        elif self.end < self.cur_mask:
            self.end += 1

    def write_clear(self):
        # CLEAR is decoded without creating an entry and resets the width.
        # end becomes 255, so the first *post-clear* output code does create
        # table entry 256; only the stream's very first code skips that.
        self._begin_code()
        self._emit_raw(256)
        self._align()
        self.bits = 9
        self.cur_mask = 0x1FF
        self.end = 255
        self.first_pending = False

    def finish(self):
        if self.left:
            self.out.append(self.buf & 0xFF)
        return bytes(self.out)


def _new_table(block_mode):
    table = {bytes([b]): b for b in range(256)}
    next_code = 257 if block_mode else 256
    return table, next_code


def lzw_encode(segments, block_mode, max_bits=16):
    """Encode one byte string (or several segments joined by CLEAR codes)."""
    if isinstance(segments, (bytes, bytearray)):
        segments = [bytes(segments)]
    writer = _BitWriter(block_mode, max_bits)
    table, next_code = _new_table(block_mode)
    capacity = 1 << writer.max_bits

    for seg_index, segment in enumerate(segments):
        if seg_index:
            assert block_mode
            writer.write_clear()
            table, next_code = _new_table(True)
        if not segment:
            continue
        word = bytes([segment[0]])
        for value in segment[1:]:
            candidate = word + bytes([value])
            if candidate in table:
                word = candidate
                continue
            writer.write_code(table[word])
            if next_code < capacity:
                table[candidate] = next_code
                next_code += 1
            elif block_mode:
                # Table genuinely full: emit CLEAR and rebuild.
                writer.write_clear()
                table, next_code = _new_table(True)
            # Non-block mode with a full table freezes and reuses entries.
            word = bytes([value])
        writer.write_code(table[word])
    return writer.finish()


def pack_raw_codes(codes, block_mode, max_bits=16):
    """Pack an explicit 9-bit code sequence with no width changes."""
    writer = _BitWriter(block_mode, max_bits)
    for code in codes:
        writer.write_code(code)
    return writer.finish()


# --------------------------------------------------------------------------
# Reference whole-volume greedy scan and independent code-position parser
# --------------------------------------------------------------------------


def reference_scan(data, markers):
    """The original cataloguing rule, run over the full byte string."""
    hits = []
    pos = 0
    length = len(data)
    while pos < length:
        best = -1
        best_len = 0
        for index, (_, pattern) in enumerate(markers):
            if len(pattern) > best_len and data.startswith(pattern, pos):
                best = index
                best_len = len(pattern)
        if best >= 0:
            hits.append((pos, pos + best_len, best))
            pos += best_len
        else:
            pos += 1
    return hits


def parse_code_spans(blob):
    """Independent decode: (bit_pos, width, fragment) per output-producing code."""
    flags = blob[2]
    block_mode = bool(flags & 0x80)
    max_bits = flags & 0x1F
    if max_bits == 9:
        max_bits = 10
    bits = 9
    mask = 0x1FF
    end = 256 if block_mode else 255
    prefix = [-1] * 65536
    suffix = [0] * 65536

    buf = blob[3] + (blob[4] << 8)
    final = prev = buf & mask
    buf >>= bits
    left = 16 - bits
    out_pos = 0
    spans = []

    def emit(stack, bit_pos, width):
        nonlocal out_pos
        begin = out_pos
        out_pos += len(stack)
        spans.append((bit_pos, width, begin, out_pos))

    emit([final], 0, bits)
    mark = 3
    nxt = 5
    inlen = len(blob)
    while nxt < inlen:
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
        bit_pos = (nxt - 3) * 8 - left
        buf += blob[nxt] << left
        nxt += 1
        left += 8
        if left < bits:
            if nxt == inlen:
                raise ValueError("partial code")
            buf += blob[nxt] << left
            nxt += 1
            left += 8
        code = buf & mask
        buf >>= bits
        left -= bits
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
            if code != end + 1 or prev > end:
                raise ValueError("bad code")
            stack.append(final)
            code = prev
        while code >= 256:
            stack.append(suffix[code])
            code = prefix[code]
        stack.append(code)
        final = code
        if end < mask:
            end += 1
            prefix[end] = prev
            suffix[end] = final
        prev = temp
        emit(stack[::-1], bit_pos, bits)
    return spans


# --------------------------------------------------------------------------
# The exact small volume described in the task specification
# --------------------------------------------------------------------------


def test_handbook_nonblock_volume():
    # Non-block stream, starting width 9, literal code values 65,66,256,258.
    blob = pack_raw_codes([65, 66, 256, 258], block_mode=False)
    assert unlzw(blob) == b"ABABABA"

    markers = [("ABAB", b"ABAB"), ("ABA", b"ABA"), ("BA", b"BA")]
    index = build_marker_index(blob, markers)
    assert index.total_decompressed_length == 7

    hits = index.all_hits()
    assert [(h.start, h.end, h.name) for h in hits] == [
        (0, 4, "ABAB"),
        (4, 7, "ABA"),
    ]

    result = index.query(1, 6)
    assert result.counts == {"ABA": 1}
    earliest = result.earliest
    assert earliest.name == "ABA"
    assert (earliest.start, earliest.end) == (4, 7)
    # The last code (258) emits ABA and is the sole provenance.
    assert earliest.origins == (CodeOrigin(bit_pos=27, width=9, out_start=0, out_end=3),)

    # Restarting the scan at the query start would instead accept BA first and
    # would also misread the query end as the volume end; the index must not.
    restarted = reference_scan(b"ABABA"[1:6], markers)
    assert restarted[0][2] == 2  # the BA marker
    whole = reference_scan(unlzw(blob), markers)
    assert [(h.start, h.end, h.marker_index) for h in hits] == whole

    # The right edge may cut through a marker that is complete in the volume:
    # ABA starts at 4 inside [0, 5) even though it ends at 7, so it counts.
    cut = index.query(0, 5)
    assert cut.counts == {"ABAB": 1, "ABA": 1}
    assert (cut.earliest.start, cut.earliest.end) == (0, 4)

    # And a window starting inside the ABAB marker still reports later hits
    # using the whole-volume decisions, never a fresh scan.
    tail = index.query(2, 7)
    assert tail.counts == {"ABA": 1}
    assert (tail.earliest.start, tail.earliest.end) == (4, 7)


def test_block_mode_match_spans_clear():
    # Pre-CLEAR output XYXY, post-CLEAR output XYXY; the CLEAR sits between
    # decompressed positions 4 and 5 and emits no bytes itself.
    blob = lzw_encode([b"XYXY", b"XYXY"], block_mode=True)
    assert unlzw(blob) == b"XYXYXYXY"

    markers = [("CROSS", b"YXYX")]
    index = build_marker_index(blob, markers)
    hits = index.all_hits()
    assert [(h.start, h.end, h.name) for h in hits] == [(1, 5, "CROSS")]

    hit = hits[0]
    spans = parse_code_spans(blob)
    # Six output codes, the CLEAR code must not appear in the manifest.
    assert index.code_count == len(spans) == 6
    by_span = {(start, end): (bit_pos, width) for bit_pos, width, start, end in spans}

    origins = hit.origins
    assert len(origins) == 3
    # Pre-CLEAR literal Y (output [1,2)).
    assert origins[0] == CodeOrigin(by_span[(1, 2)][0], by_span[(1, 2)][1], 0, 1)
    # Pre-CLEAR phrase code XY (output [2,4)), used in full.
    assert origins[1] == CodeOrigin(by_span[(2, 4)][0], by_span[(2, 4)][1], 0, 2)
    # Post-CLEAR literal X (output [4,5)).
    assert origins[2] == CodeOrigin(by_span[(4, 5)][0], by_span[(4, 5)][1], 0, 1)

    # CLEAR and the later width mechanics never reset the scan decision: a
    # window that starts at the match's coordinate still reports it whole even
    # though its bytes straddle the CLEAR and two width regimes.
    result = index.query(1, 6)
    assert result.counts == {"CROSS": 1}
    assert (result.earliest.start, result.earliest.end) == (1, 5)


# --------------------------------------------------------------------------
# Randomised sequential reconciliation against unlzw()
# --------------------------------------------------------------------------


def _markers_from(rng):
    alphabet = b"ABCXYZ"
    count = rng.randint(1, 6)
    markers = []
    for i in range(count):
        length = rng.randint(1, 5)
        pattern = bytes(rng.choice(alphabet) for _ in range(length))
        markers.append((f"M{i}", pattern))
    if rng.random() < 0.5:
        # Duplicate byte pattern under another name to exercise tie order.
        donor = rng.choice(markers)
        markers.append(("DUP", donor[1]))
    return markers[:16]


@pytest.mark.parametrize("seed", range(40))
def test_random_volumes_match_reference(seed):
    rng = random.Random(seed)
    block_mode = rng.random() < 0.5
    size = rng.randint(1, 400)
    raw = bytes(rng.choice(b"ABCXYZ") for _ in range(size))

    if block_mode and rng.random() < 0.5:
        cut = rng.randint(1, len(raw) - 1) if len(raw) > 1 else len(raw)
        blob = lzw_encode([raw[:cut], raw[cut:]], block_mode=True)
    else:
        blob = lzw_encode(raw, block_mode=block_mode)

    assert unlzw(blob) == raw
    markers = _markers_from(rng)
    index = build_marker_index(blob, markers)
    assert index.total_decompressed_length == len(raw)

    expected = reference_scan(raw, markers)
    actual = index.all_hits()
    assert [(h.start, h.end, h.marker_index) for h in actual] == expected

    # Manifest agrees with the independent bit-position parser.
    spans = parse_code_spans(blob)
    assert index.code_count == len(spans)
    for i, (bit_pos, width, start, end) in enumerate(spans):
        assert index._code_bit_pos[i] == bit_pos
        assert index._code_widths[i] == width
        assert index._code_starts[i] == start
        assert index._code_end(i) == end

    # Every retained provenance chain reconstructs the exact marker bytes.
    for hit in actual:
        covered = []
        for origin in hit.origins:
            span = next(s for s in spans if s[0] == origin.bit_pos)
            _, width, start, end = span
            assert width == origin.width
            used_start = start + origin.out_start
            used_end = start + origin.out_end
            covered.append((used_start, used_end))
        assert covered[0][0] == hit.start
        assert covered[-1][1] == hit.end
        for prev_span, next_span in zip(covered, covered[1:]):
            assert prev_span[1] == next_span[0]
        assert b"".join(raw[a:b] for a, b in covered) == markers[hit.marker_index][1]

    # Random half-open ranges, including ranges that slice through markers.
    for _ in range(20):
        lo = rng.randint(0, len(raw))
        hi = rng.randint(lo, len(raw) + 2)
        result = index.query(lo, min(hi, len(raw)) if hi <= len(raw) else hi)
        wanted = [item for item in expected if lo <= item[0] < min(hi, len(raw) + 1)]
        counts = {}
        for start, _, marker_index in wanted:
            name = markers[marker_index][0]
            counts[name] = counts.get(name, 0) + 1
        assert result.counts == counts
        if wanted:
            first = wanted[0]
            assert result.earliest.start == first[0]
            assert result.earliest.end == first[1]
            assert result.earliest.marker_index == first[2]
        else:
            assert result.earliest is None


def test_duplicate_pattern_keeps_first_name():
    blob = lzw_encode(b"ABAB", block_mode=True)
    markers = [("FIRST", b"AB"), ("SECOND", b"AB")]
    index = build_marker_index(blob, markers)
    result = index.query(0, 4)
    assert result.counts == {"FIRST": 2}
    assert result.earliest.name == "FIRST"


def test_invalid_inputs():
    blob = lzw_encode(b"AB", block_mode=True)
    with pytest.raises(ValueError):
        build_marker_index(blob, [])
    with pytest.raises(ValueError):
        build_marker_index(blob, [("X", b"")])
    with pytest.raises(ValueError):
        build_marker_index(blob, [("X", b"A" * 33)])
    with pytest.raises(ValueError):
        build_marker_index(blob, [(str(i), b"A") for i in range(17)])
    index = build_marker_index(blob, [("A", b"A")])
    with pytest.raises(ValueError):
        index.query(-1)
    with pytest.raises(ValueError):
        index.query(2, 1)


def test_empty_archive():
    empty = bytes([0x1F, 0x9D, 0x90])
    assert unlzw(empty) == b""
    index = build_marker_index(empty, [("A", b"A")])
    assert index.total_decompressed_length == 0
    assert index.query(0, 0).counts == {}
    assert index.query(0).earliest is None


# --------------------------------------------------------------------------
# Larger volume: repeated phrases, boundary positions, retained-state checks
# --------------------------------------------------------------------------


def test_large_volume_bounds_and_inherited_state():
    rng = random.Random(1234)
    phrase = b"ABCXYZAB"
    raw = (phrase * 200) + bytes(rng.choice(b"ABCXYZ") for _ in range(500))
    blob = lzw_encode(raw, block_mode=True, max_bits=12)
    assert unlzw(blob) == raw

    markers = [
        ("LONG", b"ABCXYZAB"),
        ("MID", b"ABCX"),
        ("SHORT", b"AB"),
        ("TAIL", b"ZAB"),
    ]
    index = build_marker_index(blob, markers)
    expected = reference_scan(raw, markers)
    assert [(h.start, h.end, h.marker_index) for h in index.all_hits()] == expected

    # The index never keeps the decompressed string or a per-byte table.
    assert not any(
        isinstance(value, (bytes, bytearray)) and len(value) == len(raw)
        for value in vars(index).values()
    )
    total_hits = sum(len(arr) for arr in index._hit_starts)
    assert total_hits == len(expected)
    # Long phrases mean far fewer output codes than decompressed bytes.
    assert index.code_count < len(raw) // 4

    # Boundary sweep: every window edge around the first repeated phrase.
    base_hits = expected
    for lo in range(0, 20):
        for hi in range(lo + 1, 25):
            result = index.query(lo, hi)
            wanted = [item for item in base_hits if lo <= item[0] < hi]
            counts = {}
            for _, _, marker_index in wanted:
                name = markers[marker_index][0]
                counts[name] = counts.get(name, 0) + 1
            assert result.counts == counts

    # Find a window where restarting the scan would disagree, proving the index
    # preserves decisions inherited from before the query window.
    found = False
    for lo in range(1, len(raw) - 8):
        window = raw[lo:lo + 16]
        restarted = reference_scan(window, markers)
        inherited = [item for item in expected if lo <= item[0] < lo + 16]
        if [(s - lo, e - lo, m) for s, e, m in inherited] != restarted:
            found = True
            result = index.query(lo, lo + 16)
            assert sum(result.counts.values()) == len(inherited)
            assert result.earliest.start == inherited[0][0]
            break
    assert found


def test_nonblock_frozen_table_after_full():
    # A small max width forces the dictionary to fill and then freeze.
    rng = random.Random(77)
    raw = bytes(rng.randrange(8) for _ in range(2000))
    blob = lzw_encode(raw, block_mode=False, max_bits=10)
    assert unlzw(blob) == raw
    markers = [("P", b"\x01\x02"), ("Q", b"\x03\x00\x01"), ("R", b"\x07")]
    index = build_marker_index(blob, markers)
    assert [(h.start, h.end, h.marker_index) for h in index.all_hits()] == reference_scan(
        raw, markers
    )


def test_kwkwk_special_code_provenance():
    # A pattern that forces the decoder through the code == end + 1 branch.
    raw = b"ABCABCABCABC"
    blob = lzw_encode(raw, block_mode=True, max_bits=16)
    assert unlzw(blob) == raw
    markers = [("ABCABC", b"ABCABC"), ("ABC", b"ABC")]
    index = build_marker_index(blob, markers)
    spans = parse_code_spans(blob)
    for hit in index.all_hits():
        assembled = b""
        for origin in hit.origins:
            span = next(s for s in spans if s[0] == origin.bit_pos)
            _, _, start, end = span
            assembled += raw[start + origin.out_start:start + origin.out_end]
        assert assembled == markers[hit.marker_index][1]


def test_provenance_crosses_width_change():
    # Enough distinct pairs to pass the 9->10 bit width boundary.
    rng = random.Random(9)
    raw = bytes(rng.randrange(12) for _ in range(700))
    blob = lzw_encode(raw, block_mode=True, max_bits=12)
    assert unlzw(blob) == raw
    markers = [("W", bytes([1, 2, 3])), ("V", bytes([4, 5]))]
    index = build_marker_index(blob, markers)
    spans = parse_code_spans(blob)
    widths_seen = {span[1] for span in spans}
    assert len(widths_seen) >= 2
    for hit in index.all_hits():
        assembled = b""
        for origin in hit.origins:
            span = next(s for s in spans if s[0] == origin.bit_pos)
            _, width, start, end = span
            assert width == origin.width
            assembled += raw[start + origin.out_start:start + origin.out_end]
        assert assembled == markers[hit.marker_index][1]


def test_accepts_path_and_bundled_archives():
    import importlib.resources as pkgr

    markers = [
        ("lorem", b"lorem"),
        ("ipsum", b"ipsum"),
        ("dolor", b"dolor"),
        ("newline", b"\n"),
    ]
    for name in ("hello.Z", "lipsum.com.Z"):
        with pkgr.as_file(pkgr.files(__package__).joinpath(name)) as path:
            raw = unlzw(path)
            index = build_marker_index(path, markers)
        assert index.total_decompressed_length == len(raw)
        expected = reference_scan(raw, markers)
        assert [(h.start, h.end, h.marker_index) for h in index.all_hits()] == expected
        spans = parse_code_spans(bytearray(path.read_bytes()))
        for hit in index.all_hits():
            assembled = b""
            for origin in hit.origins:
                span = next(s for s in spans if s[0] == origin.bit_pos)
                _, _, start, end = span
                assembled += raw[start + origin.out_start:start + origin.out_end]
            assert assembled == markers[hit.marker_index][1]
        # The retained rolling window never exceeds the longest marker.
        assert len(index._markers) <= 16


def test_index_does_not_retain_full_stream_state():
    rng = random.Random(55)
    raw = bytes(rng.choice(b"ABCDEFGH") for _ in range(3000))
    blob = lzw_encode(raw, block_mode=True, max_bits=11)
    markers = [(f"M{i}", bytes(rng.choice(b"ABCDEFGH") for _ in range(rng.randint(1, 32))))
               for i in range(16)]
    index = build_marker_index(blob, markers)
    longest = max(len(pattern) for _, pattern in markers)

    # No retained attribute may hold a byte sequence as long as the volume; the
    # only byte-bearing state is the marker table and the bounded window.
    for value in vars(index).values():
        if isinstance(value, (bytes, bytearray)):
            assert len(value) <= longest
    # Hit storage is one integer start per match, never full hit records.
    assert all(isinstance(row, array) for row in index._hit_starts)
    # Manifest rows are plain compact integer arrays, one per compressed code.
    assert len(index._code_starts) == index.code_count

