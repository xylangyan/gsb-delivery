"""Normalization-aware substring search over UTF-8 text.

This module finds occurrences of a search term inside a document while
ignoring differences between canonically or compatibility equivalent
representations. The document and the term are both conceptually converted
to a chosen normalization form (NFC, NFD, NFKC, or NFKD), and matching is
performed in that normalized space.

For every hit, the result reports:

- the half-open range of the hit in the normalized text (code point
  offsets), and
- every half-open byte range of the original UTF-8 document that genuinely
  contributes to the hit. Adjacent contributing ranges are coalesced;
  original bytes that fall between contributing ranges but do not
  contribute to the hit are excluded.

When a single contiguous slice of the original document normalizes to
exactly the hit, the hit is *extractable* and its byte range is reported.
Hits for which no such slice exists (for example one half of a ligature,
or a composed character built from non-adjacent original characters) still
report their contributing source ranges, but are flagged as not
independently extractable, so they remain distinguishable from both
extractable hits and misses.

Searching works incrementally: the document may be fed as arbitrary byte
chunks, even chunks that split a UTF-8 sequence. Confirmed hits are
identical for every chunking and match the hits obtained by processing the
whole document at once. Results whose position lies in the stable prefix
can be read while the tail is still incomplete; the unstable tail is
reported as pending. A single sequential pass over the document suffices,
and resident memory stays bounded by the unconfirmed boundary region, the
search term, and the output page size. Final results reference original
byte ranges only, so they can be re-verified against the original bytes
at any time.
"""

from collections import deque
from dataclasses import dataclass

from pyunormalize.normalization import (
    _NORMALIZATION_FORMS,
    _SB,
    _SL,
    _ccc,
    _cdecomp_table,
    _composition_table,
    _decompose_hangul_syllable,
    _compose_hangul_syllable,
    _kdecomp_table,
)

__all__ = ("Match", "Searcher", "find", "verify")


# --- Result type -------------------------------------------------------------

@dataclass(frozen=True)
class Match:
    """A single hit of a normalization-aware search.

    Attributes:
        norm_start (int): Start code point offset of the hit in the
            normalized text (inclusive).
        norm_end (int): End code point offset of the hit in the normalized
            text (exclusive).
        spans (tuple): Half-open ``(start, end)`` byte ranges of the
            original UTF-8 document that genuinely contribute to the hit,
            in ascending order. Adjacent contributing ranges are coalesced;
            non-contributing bytes in between are not part of the hit.
        extractable (tuple | None): A half-open ``(start, end)`` byte range
            of the original document that, taken on its own, normalizes to
            exactly the hit, or ``None`` when no such contiguous slice
            exists.
    """

    norm_start: int
    norm_end: int
    spans: tuple
    extractable: tuple | None = None

    @property
    def is_extractable(self):
        """Whether the hit can be lifted out as one contiguous slice whose
        own normalization equals the hit."""
        return self.extractable is not None


# --- UTF-8 decoding ------------------------------------------------------------

def _utf8_char_length(first_byte):
    """Return the sequence length implied by a UTF-8 lead byte."""
    if first_byte < 0x80:
        return 1
    if 0xC2 <= first_byte <= 0xDF:
        return 2
    if 0xE0 <= first_byte <= 0xEF:
        return 3
    if 0xF0 <= first_byte <= 0xF4:
        return 4
    raise UnicodeDecodeError(
        "utf-8", bytes([first_byte]), 0, 1, "invalid start byte"
    )


# --- Provenance-tracking normalization -----------------------------------------

def _merge_sources(left, right):
    """Merge two sorted tuples of source character indices."""
    return tuple(sorted(set(left) | set(right)))


def _reorder_tagged(items, ccc_table):
    """Canonically reorder ``[codepoint, source]`` pairs in place.

    This mirrors ``normalization._reorder`` but carries the source index of
    each code point along with it.
    """
    size = len(items)

    while size > 1:
        swap_pos = 0

        i = 1
        while i < size:
            curr = items[i][0]

            if curr not in ccc_table:
                i += 2
                continue

            prev = items[i - 1][0]

            if prev not in ccc_table or ccc_table[prev] <= ccc_table[curr]:
                i += 1
                continue

            items[i - 1], items[i] = items[i], items[i - 1]

            swap_pos = i
            i += 1

        size = swap_pos


def _compose_tagged(items, ccc_table, composite_by_cdecomp):
    """Compose tagged decomposed code points, merging source indices.

    This mirrors ``normalization._compose`` but each output code point
    carries the sorted tuple of original character indices that produced
    it.
    """
    out = []
    starter_index = None
    last_ccc = 0

    for cp, src in items:
        ccc = ccc_table.get(cp, 0)

        if starter_index is not None and (last_ccc == 0 or last_ccc < ccc):
            starter_cp, starter_srcs = out[starter_index]

            precomposed = composite_by_cdecomp.get((starter_cp, cp))

            if precomposed is None:
                precomposed = _compose_hangul_syllable(starter_cp, cp)

            if precomposed is not None:
                out[starter_index] = [
                    precomposed,
                    _merge_sources(starter_srcs, (src,)),
                ]
                continue

        out.append([cp, (src,)])

        if ccc == 0:
            starter_index = len(out) - 1
            last_ccc = 0
        else:
            last_ccc = ccc

    return out


def _decompose_char_cps(cp, decomp_table):
    """Return the full decomposition of one character as a tuple."""
    mapped = decomp_table.get(cp)

    if mapped is not None:
        return tuple(mapped)

    if _SB <= cp <= _SL:
        return _decompose_hangul_syllable(cp)

    return (cp,)


def _normalize_tagged(pending, decomp_table, ccc_table, composite_by_cdecomp):
    """Normalize a run of original characters, tracking provenance.

    ``pending`` is a list of ``(codepoint, source_index, ...)`` tuples that
    starts at a normalization-safe boundary. Returns a list of
    ``[codepoint, sources]`` pairs in normalized order.
    """
    items = []

    for cp, src, *_ in pending:
        items.extend([dcp, src] for dcp in _decompose_char_cps(cp, decomp_table))

    _reorder_tagged(items, ccc_table)

    if composite_by_cdecomp is None:
        return [[cp, (src,)] for cp, src in items]

    return _compose_tagged(items, ccc_table, composite_by_cdecomp)


# --- Streaming searcher --------------------------------------------------------

class Searcher:
    """Incrementally search a UTF-8 document under a normalization form.

    The document is fed as arbitrary byte chunks through :meth:`feed`;
    each call returns the next page of confirmed matches. Matches are
    confirmed as soon as the normalized text covering them can no longer
    change, so a stable prefix of results is available while the tail of
    the document is still incomplete (see :attr:`pending`). Feeding the
    same bytes in any chunking yields the same confirmed matches as
    processing the whole document at once. Call :meth:`finish` after the
    last chunk to flush the tail.

    Args:
        form (str): The normalization form to search in, one of "NFC",
            "NFD", "NFKC", or "NFKD".
        needle (str): The search term. It is normalized to `form` before
            matching, so equivalent spellings of the term find the same
            hits.
        page_size (int | None): Maximum number of matches returned by a
            single :meth:`feed` call. Additional confirmed matches stay
            buffered until a later call. ``None`` removes the limit.

    Resident memory stays bounded by the unconfirmed boundary region (an
    unfinished combining sequence), the length of the normalized search
    term, and the confirmed matches not yet collected.
    """

    def __init__(self, form, needle, *, page_size=64):
        try:
            normalize = _NORMALIZATION_FORMS[form]
        except KeyError:
            raise ValueError(
                f"Invalid normalization form {form!r} "
                f"(expected one of: {', '.join(_NORMALIZATION_FORMS)})."
            ) from None

        if not isinstance(needle, str):
            raise TypeError(
                f"needle must be str, not {type(needle).__name__!r}."
            )

        normalized_needle = normalize(needle)

        if not normalized_needle:
            raise ValueError("needle must not be empty.")

        if page_size is not None and page_size < 1:
            raise ValueError("page_size must be a positive integer or None.")

        self._form = form
        self._normalize = normalize
        self._needle = needle
        self._normalized_needle = normalized_needle
        self._page_size = page_size

        self._ccc_table = _ccc()
        if form in ("NFC", "NFD"):
            self._decomp_table = _cdecomp_table()
        else:
            self._decomp_table = _kdecomp_table()
        self._comp_table = (
            _composition_table() if form in ("NFC", "NFKC") else None
        )

        # Undecoded bytes held back (an incomplete UTF-8 sequence).
        self._recv = bytearray()
        self._byte_pos = 0

        # Original characters not yet finalized: (cp, src, byte_start, byte_end).
        self._pend = []
        self._char_count = 0

        # Finalized original characters still referenced by the search
        # window: (src, byte_start, byte_end, char). Indices are contiguous.
        self._orig = deque()

        # Final normalized code points not yet consumed by the search:
        # [codepoint, sources]. self._buf_start is the normalized offset of
        # the first entry.
        self._buf = []
        self._buf_start = 0
        self._cursor = 0

        # Confirmed matches not yet collected.
        self._out = deque()

        self._finished = False

    # -- Read-only state ---------------------------------------------------

    @property
    def form(self):
        """The normalization form searched in."""
        return self._form

    @property
    def needle(self):
        """The search term as passed to the constructor."""
        return self._needle

    @property
    def normalized_needle(self):
        """The search term after normalization to the search form."""
        return self._normalized_needle

    @property
    def pending(self):
        """Whether the tail of the document is still unstable.

        ``True`` while unprocessed bytes or an unfinished combining
        sequence remain, meaning hits at the tail are not yet confirmed.
        """
        return bool(self._recv) or bool(self._pend)

    @property
    def finished(self):
        """Whether :meth:`finish` has been called."""
        return self._finished

    # -- Feeding -------------------------------------------------------------

    def feed(self, data):
        """Feed the next chunk of the document and return confirmed matches.

        Args:
            data (bytes | str): The next chunk of the document. ``str``
                input is encoded as UTF-8. Chunks may split a UTF-8
                sequence at any point.

        Returns:
            list[Match]: Up to ``page_size`` newly confirmed matches, in
            document order. Call ``feed(b"")`` to collect further
            confirmed pages without providing more input.
        """
        if self._finished:
            raise RuntimeError("cannot feed a finished searcher.")

        if isinstance(data, str):
            data = data.encode("utf-8")

        buf = self._recv
        buf += data

        pos = 0
        size = len(buf)

        while pos < size:
            length = _utf8_char_length(buf[pos])

            if pos + length > size:
                break

            char = bytes(buf[pos : pos + length]).decode("utf-8")
            byte_start = self._byte_pos
            self._byte_pos = byte_start + length

            self._push_char(ord(char), byte_start, self._byte_pos)

            pos += length

        del buf[:pos]

        return self._collect()

    def finish(self):
        """Flush the tail of the document and return all remaining matches.

        Raises:
            UnicodeDecodeError: If the document ends with an incomplete
                UTF-8 sequence.

        Returns:
            list[Match]: Every confirmed match not yet collected.
        """
        if self._finished:
            raise RuntimeError("searcher is already finished.")

        if self._recv:
            # A remainder here is always an incomplete sequence.
            bytes(self._recv).decode("utf-8")

        self._finalize()
        self._finished = True

        return self._collect_all()

    # -- Internal: character stream -------------------------------------------

    def _push_char(self, cp, byte_start, byte_end):
        src = self._char_count
        self._char_count += 1

        first_cp = _decompose_char_cps(cp, self._decomp_table)[0]

        if self._pend and self._ccc_table.get(first_cp, 0) == 0:
            # The new character begins with a starter: everything before it
            # is final unless it can still compose with the pending tail.
            if not self._composable_with_pending(first_cp):
                self._finalize()

        self._pend.append((cp, src, byte_start, byte_end))

    def _composable_with_pending(self, first_cp):
        """Check whether a new starter can compose with the pending tail."""
        if self._comp_table is None:
            return False

        normalized = _normalize_tagged(
            self._pend, self._decomp_table, self._ccc_table, self._comp_table
        )

        starter_cp = None
        last_ccc = 0

        for cp, _sources in normalized:
            ccc = self._ccc_table.get(cp, 0)
            if ccc == 0:
                starter_cp = cp
                last_ccc = 0
            else:
                last_ccc = ccc

        if starter_cp is None or last_ccc != 0:
            return False

        if (starter_cp, first_cp) in self._comp_table:
            return True

        return _compose_hangul_syllable(starter_cp, first_cp) is not None

    def _finalize(self):
        """Finalize the pending characters into the normalized stream."""
        if not self._pend:
            return

        normalized = _normalize_tagged(
            self._pend, self._decomp_table, self._ccc_table, self._comp_table
        )

        for cp, src, byte_start, byte_end in self._pend:
            self._orig.append((src, byte_start, byte_end, chr(cp)))

        self._pend.clear()

        self._buf.extend(normalized)
        self._search()

    # -- Internal: searching ---------------------------------------------------

    def _search(self):
        needle = self._normalized_needle
        length = len(needle)

        text = "".join(chr(cp) for cp, _ in self._buf)

        # Positions before the cursor cannot start a new match; positions
        # before the buffer start were already dropped for the same reason.
        start = max(0, self._cursor - self._buf_start)

        while True:
            index = text.find(needle, start)

            if index < 0:
                break

            norm_start = self._buf_start + index
            norm_end = norm_start + length

            self._out.append(self._make_match(norm_start, norm_end))

            start = index + length
            self._cursor = norm_end

        # Drop normalized code points that no future match can cover: a
        # match must start at or after the cursor, and only the last
        # ``length - 1`` code points can still begin an incomplete match.
        keep_from = max(self._cursor, self._buf_start + len(text) - (length - 1))
        drop = keep_from - self._buf_start

        if drop > 0:
            del self._buf[:drop]
            self._buf_start = keep_from

        # Drop finalized original characters no remaining buffer entry
        # can reference.
        if self._buf:
            min_src = min(src for _, sources in self._buf for src in sources)
            while self._orig and self._orig[0][0] < min_src:
                self._orig.popleft()
        else:
            self._orig.clear()

    def _make_match(self, norm_start, norm_end):
        offset = norm_start - self._buf_start
        size = norm_end - norm_start

        sources = set()
        for _, srcs in self._buf[offset : offset + size]:
            sources.update(srcs)

        base = self._orig[0][0]

        byte_ranges = sorted(
            (self._orig[src - base][1], self._orig[src - base][2])
            for src in sources
        )

        merged = []
        for start, end in byte_ranges:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])

        spans = tuple((start, end) for start, end in merged)

        extractable = None

        if len(spans) == 1:
            # A single span means the contributing original characters are
            # contiguous: the slice is a candidate for independent
            # extraction. It qualifies only if normalizing it on its own
            # yields exactly the hit.
            low = min(sources)
            high = max(sources)
            text = "".join(
                self._orig[index - base][3] for index in range(low, high + 1)
            )

            if self._normalize(text) == self._normalized_needle:
                extractable = spans[0]

        return Match(norm_start, norm_end, spans, extractable)

    # -- Internal: output ------------------------------------------------------

    def _collect(self):
        page = []

        while self._out and (
            self._page_size is None or len(page) < self._page_size
        ):
            page.append(self._out.popleft())

        return page

    def _collect_all(self):
        matches = list(self._out)
        self._out.clear()
        return matches


# --- One-shot convenience API --------------------------------------------------

def find(form, needle, data):
    """Find all occurrences of `needle` in `data` under a normalization form.

    This is the one-shot equivalent of feeding the whole document to a
    :class:`Searcher` in a single chunk.

    Args:
        form (str): The normalization form to search in, one of "NFC",
            "NFD", "NFKC", or "NFKD".
        needle (str): The search term, normalized to `form` before
            matching.
        data (bytes | str): The document. ``str`` input is encoded as
            UTF-8; reported byte ranges always refer to the UTF-8 encoding.

    Returns:
        list[Match]: All matches, in document order.

    Examples:
        # A composed hit built from non-adjacent original characters:
        # the cedilla between "a" and the acute accent is not part of "á".
        >>> find("NFC", "\u00E1", "a\u0327\u0301".encode("utf-8"))
        [Match(norm_start=0, norm_end=1, spans=((0, 1), (3, 5)), extractable=None)]

        # Both halves of the ligature come from the same original
        # character, so neither half is independently extractable.
        >>> find("NFKC", "f", "\uFB00".encode("utf-8"))
        [Match(norm_start=0, norm_end=1, spans=((0, 3),), extractable=None), Match(norm_start=1, norm_end=2, spans=((0, 3),), extractable=None)]

        # A contiguous hit that can be lifted out on its own.
        >>> find("NFC", "\u00E1", "x\u00E1y".encode("utf-8"))
        [Match(norm_start=1, norm_end=2, spans=((1, 3),), extractable=(1, 3))]
    """
    searcher = Searcher(form, needle, page_size=None)
    matches = searcher.feed(data)
    matches.extend(searcher.finish())
    return matches


def verify(form, needle, data, matches):
    """Re-verify search results against the original bytes.

    Re-runs the search over `data` and compares the outcome with
    `matches`, so results obtained earlier (or from a reopened document)
    can be checked against the original bytes.

    Args:
        form (str): The normalization form the search was performed in.
        needle (str): The search term.
        data (bytes | str): The original document.
        matches (Iterable[Match]): The results to verify.

    Returns:
        bool: ``True`` if `matches` are exactly the matches of searching
        `data` for `needle` under `form`.
    """
    return find(form, needle, data) == list(matches)


if __name__ == "__main__":
    import doctest
    doctest.testmod(verbose=True)
