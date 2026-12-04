"""Canonical code-table machinery for the sensor-page archive.

A table is described by:
  count:  count[len] is the number of code words of bit length ``len``
          (count[0] is unused, matching bitarray.util.canonical_decode).
  slots:  symbols in canonical order; its length equals sum(count).

A *skeleton* may leave unknown slots as None.  Unknown slots are filled
from a candidate pool, honouring "must differ" constraints between slots.
"""

from bitarray import frozenbitarray
from bitarray.util import canonical_decode

__all__ = [
    'code_lengths', 'code_words', 'code_dict',
    'TableSpec', 'complete_tables', 'native_reread', 'completion_count',
]


def code_lengths(count):
    """Return the code length of every canonical slot."""
    lengths = []
    for length, n in enumerate(count):
        if length:
            lengths.extend([length] * n)
    return lengths


def code_words(count):
    """Return the canonical code word (as bit string) of every slot."""
    words = []
    first = 0
    for length in range(1, len(count)):
        n = count[length]
        for offset in range(n):
            words.append(format(first + offset, '0%db' % length))
        first = (first + n) << 1
    return words


def code_dict(count, symbols):
    """Map each symbol to its canonical frozenbitarray code word."""
    return {sym: frozenbitarray(word)
            for sym, word in zip(symbols, code_words(count))}


class TableSpec:
    """One possible count list plus the slot knowledge for this batch.

    known:      mapping slot index -> fixed symbol.
    candidates: mapping slot index -> allowed symbols for empty slots.
                Slots absent from both maps are fully free (any pool symbol).
    distinct:   iterable of slot pairs (i, j) that must hold different
                symbols in every completed table.
    pool:       symbols that may occupy unknown slots.  When omitted the
                known symbols and all candidate symbols form the pool.
    """

    def __init__(self, count, known=None, candidates=None, distinct=None,
                 pool=None):
        self.count = tuple(count)
        self.nslots = sum(self.count[1:])
        self.known = dict(known or {})
        self.candidates = {k: tuple(v) for k, v in (candidates or {}).items()}
        self.distinct = tuple(tuple(pair) for pair in (distinct or ()))
        if pool is None:
            pool = set(self.known.values())
            for values in self.candidates.values():
                pool.update(values)
            pool = tuple(sorted(pool, key=repr))
        self.pool = tuple(pool)
        self._validate()

    def _validate(self):
        for slot in self.known:
            self._check_slot(slot)
        for slot in self.candidates:
            self._check_slot(slot)
            if not self.candidates[slot]:
                raise ValueError('slot %d has no candidates' % slot)
        for i, j in self.distinct:
            self._check_slot(i)
            self._check_slot(j)
            if i == j:
                raise ValueError('slot cannot differ from itself: %d' % i)
            if i in self.known and j in self.known and \
                    self.known[i] == self.known[j]:
                raise ValueError(
                    'distinct slots %d, %d pinned to same symbol %r'
                    % (i, j, self.known[i]))
        for slot, domain in enumerate(_slot_domains(self)):
            if not domain:
                raise ValueError('slot %d has no usable symbol' % slot)

    def _check_slot(self, slot):
        if not isinstance(slot, int) or not 0 <= slot < self.nslots:
            raise ValueError('slot %r out of range [0, %d)'
                             % (slot, self.nslots))

    def __repr__(self):
        return 'TableSpec(count=%r, nslots=%d)' % (list(self.count),
                                                   self.nslots)


def _slot_domains(spec):
    """Candidate symbol tuple for each slot; known slots have one value."""
    domains = []
    for slot in range(spec.nslots):
        if slot in spec.known:
            domains.append((spec.known[slot],))
        elif slot in spec.candidates:
            domains.append(tuple(dict.fromkeys(spec.candidates[slot])))
        else:
            domains.append(spec.pool)
    return domains


def complete_tables(spec):
    """Yield every distinct full symbol list consistent with the skeleton.

    Each yielded list can be handed straight to canonical_decode together
    with spec.count.  Results are deduplicated and ordered deterministically.
    """
    domains = _slot_domains(spec)
    assignment = [d[0] if len(d) == 1 else None for d in domains]
    free_slots = [s for s, d in enumerate(domains) if len(d) > 1]
    seen = set()

    if not free_slots:
        if _distinct_ok(assignment, spec.distinct):
            yield list(assignment)
        return

    def recurse(k):
        if k == len(free_slots):
            key = tuple(assignment)
            if key not in seen:
                seen.add(key)
                yield list(key)
            return
        slot = free_slots[k]
        tried = set()
        for symbol in domains[slot]:
            if symbol in tried:
                continue
            assignment[slot] = symbol
            if _distinct_ok(assignment, spec.distinct):
                yield from recurse(k + 1)
            tried.add(symbol)
        assignment[slot] = None

    yield from recurse(0)


def _distinct_ok(assignment, distinct):
    for i, j in distinct:
        if assignment[i] is not None and assignment[j] is not None and \
                assignment[i] == assignment[j]:
            return False
    return True


def completion_count(spec):
    """Number of slot-wise assignments (before distinctness pruning)."""
    total = 1
    for domain in _slot_domains(spec):
        total *= len(set(domain))
    return total


def native_reread(bits, count, limit=None):
    """Re-read a bit stream with bitarray's canonical_decode.

    The native decoder is fed slot indices as its symbol sequence, so the
    result is independent of any (still unknown) business symbols.

    ``limit`` optionally caps the number of effective bits; the underlying
    bitarray is never sliced, so a buffered page incurs no copy.  Returns
    (slot_indices, spans); spans gives the half-open bit interval
    [start, end) of every decoded symbol.  Raises ValueError when the
    stream cannot be decoded, a code crosses the limit, or the stream is
    not exhausted at a code boundary.
    """
    if limit is None:
        limit = len(bits)
    nslots = sum(count[1:])
    iterator = canonical_decode(bits, count, list(range(nslots)))
    indices = []
    spans = []
    lengths = code_lengths(count)
    start = 0
    while start < limit:
        try:
            slot = next(iterator)
        except StopIteration:
            raise ValueError('stream ended before %d effective bits' % limit)
        end = start + lengths[slot]
        if end > limit:
            raise ValueError('code at bit %d crosses effective limit %d'
                             % (start, limit))
        indices.append(slot)
        spans.append((start, end))
        start = end
    return indices, spans
