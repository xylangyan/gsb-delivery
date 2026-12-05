# -*- coding: utf-8 -*-
"""Correction-approval solver for a batch of UTF-8 labels.

A label directory has two intake ports that both derive ASCII from the same
UTF-8 label:

* the ``ignore`` port drops characters missing from the Unidecode tables
  (``unidecode(label, errors='ignore')``),
* the ``replace`` port substitutes a placeholder for them
  (``unidecode(label, errors='replace')``).

A *correction approval* allows, for individual original characters, a small
set of replacement options (possibly including keeping the original).  It may
also *sign* narrow substrings of either port's output: a signed substring
must still appear at the same half-open ASCII positions ``[start, end)`` of
the corrected label's output on that port.

Only one corrected version of each original label is submitted.  Positions
not pinned by a signature are free, but the labels of one batch must not
collide: no two labels may produce the same business code (full output) on
either port.

`solve` returns a batch of corrected labels with the minimum total number of
changed original characters, together with the correspondence between
original byte positions and the two actual outputs.  When no legal corrected
version exists it raises `Infeasible` carrying a `ConflictReport` that names
the jointly involved signed positions, original-character permissions and
duplicate codes; every entry can be re-checked with the original
transliteration entry point at the corresponding errors level (see
`recheck`).

Performance notes: labels may be long, signatures only inspect narrow
windows and corrections are sparse.  Transliteration results are cached per
(character, port), signatures are verified against a window of the affected
output only, and unchanged text is never re-transliterated for a new
candidate.
"""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import combinations, product
from typing import Dict, List, Optional, Sequence, Tuple

from unidecode import unidecode

IGNORE = 'ignore'
REPLACE = 'replace'
PORTS = (IGNORE, REPLACE)


@dataclass(frozen=True)
class Signature:
    """A signed substring of one port's output of one label.

    ``text`` must appear at the half-open ASCII positions ``[start, end)``
    of ``unidecode(corrected_label, errors=port)``.
    """
    label: int
    port: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Permission:
    """Replacement approval for one original character.

    ``options`` lists the allowed replacements for the character at
    ``index`` of ``labels[label]``; include the original character to allow
    keeping it.  Characters without a permission must be kept as-is.
    """
    label: int
    index: int
    options: Tuple[str, ...]


@dataclass(frozen=True)
class Duplicate:
    """Two labels of the batch colliding on one port (same business code)."""
    label_a: int
    label_b: int
    port: str
    code: str


@dataclass(frozen=True)
class CharMap:
    """Correspondence of one original character to the two actual outputs."""
    index: int
    char: str
    byte_offset: int
    ignore_span: Tuple[int, int]
    replace_span: Tuple[int, int]


@dataclass(frozen=True)
class CorrectedLabel:
    original: str
    text: str
    changed: Tuple[int, ...]
    outputs: Dict[str, str]
    charmap: Tuple[CharMap, ...]


@dataclass(frozen=True)
class Solution:
    labels: Tuple[CorrectedLabel, ...]
    changes: int


@dataclass(frozen=True)
class ConflictReport:
    """Constraints jointly involved in the absence of a legal correction.

    Every entry refers to the original labels and can be re-verified with
    ``unidecode(label, errors=port)`` at the corresponding level.
    """
    signatures: Tuple[Signature, ...]
    permissions: Tuple[Permission, ...]
    duplicates: Tuple[Duplicate, ...]


class Infeasible(ValueError):
    """Raised when no combination of approved corrections is legal."""

    def __init__(self, report: ConflictReport) -> None:
        super(Infeasible, self).__init__(
            'no legal corrected version: %d signed position(s), '
            '%d permission(s), %d duplicate code(s) involved' % (
                len(report.signatures), len(report.permissions),
                len(report.duplicates)))
        self.report = report


class _Transliterator:
    """Per-(character, port) transliteration cache."""

    def __init__(self, replace_str: str = '?') -> None:
        self.replace_str = replace_str
        self._cache: Dict[Tuple[str, str], str] = {}
        self.calls = 0

    def char(self, char: str, port: str) -> str:
        key = (char, port)
        try:
            return self._cache[key]
        except KeyError:
            self.calls += 1
            out = unidecode(char, errors=port, replace_str=self.replace_str)
            self._cache[key] = out
            return out


class _PortCtx:
    """Per-candidate change context of one label on one port."""

    __slots__ = ('idxs', 'pieces', 'delta_prefix')

    def __init__(self, idxs: List[int], pieces: List[str],
                 deltas: List[int]) -> None:
        self.idxs = idxs
        self.pieces = pieces
        prefix = [0]
        for delta in deltas:
            prefix.append(prefix[-1] + delta)
        self.delta_prefix = prefix


class _LabelModel:
    """Precomputed per-character outputs and offsets of one original label."""

    def __init__(self, text: str, transliterator: _Transliterator) -> None:
        self.text = text
        self.n = len(text)

        offsets = [0]
        for char in text:
            offsets.append(offsets[-1] + len(char.encode('utf-8')))
        self.byte_offsets = offsets

        self.pieces: Dict[str, List[str]] = {}
        self.prefix: Dict[str, List[int]] = {}
        self.output: Dict[str, str] = {}
        for port in PORTS:
            pieces = [transliterator.char(char, port) for char in text]
            prefix = [0]
            for piece in pieces:
                prefix.append(prefix[-1] + len(piece))
            self.pieces[port] = pieces
            self.prefix[port] = prefix
            self.output[port] = ''.join(pieces)

    def context(self, port: str, changes: Dict[int, str],
                transliterator: _Transliterator) -> _PortCtx:
        idxs = sorted(changes)
        pieces = [transliterator.char(changes[i], port) for i in idxs]
        deltas = [len(p) - len(self.pieces[port][i])
                  for i, p in zip(idxs, pieces)]
        return _PortCtx(idxs, pieces, deltas)

    def _adj(self, port: str, ctx: Optional[_PortCtx], i: int) -> int:
        """Output offset of original position ``i`` under a candidate."""
        base = self.prefix[port][i]
        if ctx is None:
            return base
        return base + ctx.delta_prefix[bisect_left(ctx.idxs, i)]

    def _piece(self, port: str, ctx: Optional[_PortCtx], i: int) -> str:
        if ctx is not None:
            j = bisect_left(ctx.idxs, i)
            if j < len(ctx.idxs) and ctx.idxs[j] == i:
                return ctx.pieces[j]
        return self.pieces[port][i]

    def find_char(self, port: str, ctx: Optional[_PortCtx], pos: int) -> int:
        """Index of the original character whose output span covers ``pos``.

        A one-character expansion (e.g. ``ß`` -> ``ss``) and two source
        characters producing the same substring are kept apart: the span is
        located by exact offsets, never by substring search.
        """
        pref = self.prefix[port]
        i = max(0, bisect_right(pref, pos) - 1)
        while i > 0 and self._adj(port, ctx, i) > pos:
            i -= 1
        while i < self.n and self._adj(port, ctx, i + 1) <= pos:
            i += 1
        return i

    def source_span(self, port: str, start: int, end: int,
                    ctx: Optional[_PortCtx] = None) -> Tuple[int, int]:
        """Half-open range of original character indices covering a window."""
        if start >= end:
            i = self.find_char(port, ctx, start)
            return (i, i)
        first = self.find_char(port, ctx, start)
        last = self.find_char(port, ctx, end - 1)
        return (first, last + 1)

    def window(self, port: str, ctx: Optional[_PortCtx],
               start: int, end: int) -> Optional[str]:
        """Output slice ``[start, end)`` under a candidate.

        Only the characters whose spans intersect the window are touched;
        the unchanged rest of the label is never re-transliterated.
        """
        if start < 0 or end < start or end > self._adj(port, ctx, self.n):
            return None
        i0 = self.find_char(port, ctx, start)
        origin = self._adj(port, ctx, i0)
        out = []
        pos = origin
        j = i0
        while pos < end:
            piece = self._piece(port, ctx, j)
            out.append(piece)
            pos += len(piece)
            j += 1
        text = ''.join(out)
        return text[start - origin:start - origin + (end - start)]

    def output_with(self, port: str, ctx: Optional[_PortCtx]) -> str:
        if ctx is None:
            return self.output[port]
        return ''.join(
            self._piece(port, ctx, i) for i in range(self.n))


def _validate(labels: Sequence[str], permissions: Sequence[Permission],
              signatures: Sequence[Signature]) -> None:
    for sig in signatures:
        if sig.port not in PORTS:
            raise ValueError('unknown port %r' % (sig.port,))
        if not 0 <= sig.label < len(labels):
            raise ValueError('signature refers to unknown label %d' % sig.label)
        if sig.start < 0 or sig.end < sig.start:
            raise ValueError('bad signed window [%d, %d)' % (sig.start, sig.end))
    for perm in permissions:
        if not 0 <= perm.label < len(labels):
            raise ValueError('permission refers to unknown label %d' % perm.label)
        if not 0 <= perm.index < len(labels[perm.label]):
            raise ValueError('permission index %d out of range for label %d'
                             % (perm.index, perm.label))
        if not perm.options:
            raise ValueError('permission for label %d index %d has no options'
                             % (perm.label, perm.index))


def solve(labels: Sequence[str],
          permissions: Sequence[Permission] = (),
          signatures: Sequence[Signature] = (),
          replace_str: str = '?') -> Solution:
    """Return a minimum-change legal correction of the batch.

    Raises `Infeasible` with a `ConflictReport` when no combination of the
    approved options satisfies every signature without duplicating a
    business code on either port.
    """
    labels = tuple(labels)
    _validate(labels, permissions, signatures)

    transliterator = _Transliterator(replace_str)
    models = [_LabelModel(text, transliterator) for text in labels]

    forced: Dict[Tuple[int, int], Tuple[str, ...]] = {}
    optional: Dict[Tuple[int, int], Tuple[str, ...]] = {}
    for perm in permissions:
        key = (perm.label, perm.index)
        original = labels[perm.label][perm.index]
        if original in perm.options:
            alts = tuple(o for o in perm.options if o != original)
            if alts:
                optional[key] = alts
        else:
            forced[key] = tuple(perm.options)

    # Base results for signatures on labels no candidate ever changes.
    base_sig_ok: Dict[Signature, bool] = {}

    def signature_ok(sig: Signature, ctxs: Dict[int, Dict[str, _PortCtx]],
                     cache: Dict[Signature, bool]) -> bool:
        model = models[sig.label]
        if sig.label not in ctxs:
            if sig not in cache:
                cache[sig] = model.window(sig.port, None, sig.start,
                                          sig.end) == sig.text
            return cache[sig]
        ctx = ctxs[sig.label][sig.port]
        return model.window(sig.port, ctx, sig.start, sig.end) == sig.text

    optional_keys = sorted(optional)
    forced_keys = sorted(forced)

    best_count: Optional[int] = None
    best_sigs: List[Signature] = []
    best_dups: List[Duplicate] = []

    def evaluate(candidate: Dict[Tuple[int, int], str]):
        by_label: Dict[int, Dict[int, str]] = {}
        for (label, index), repl in candidate.items():
            by_label.setdefault(label, {})[index] = repl
        ctxs = {
            label: {port: models[label].context(port, ch, transliterator)
                    for port in PORTS}
            for label, ch in by_label.items()
        }
        violated = [sig for sig in signatures
                    if not signature_ok(sig, ctxs, base_sig_ok)]
        dups = []
        for port in PORTS:
            seen: Dict[str, int] = {}
            for li, model in enumerate(models):
                ctx = ctxs.get(li, {}).get(port)
                out = model.output_with(port, ctx)
                if out in seen:
                    dups.append(Duplicate(seen[out], li, port, out))
                else:
                    seen[out] = li
        return violated, dups, ctxs

    def build_solution(candidate, ctxs) -> Solution:
        corrected = []
        total = 0
        for li, model in enumerate(models):
            changes = {index: repl for (label, index), repl
                       in candidate.items() if label == li}
            changed = tuple(sorted(changes))
            total += len(changed)
            chars = [changes.get(i, c) for i, c in enumerate(model.text)]
            text = ''.join(chars)
            label_ctxs = ctxs.get(li, {})
            outputs = {port: model.output_with(port, label_ctxs.get(port))
                       for port in PORTS}
            charmap = tuple(
                CharMap(
                    index=i,
                    char=chars[i],
                    byte_offset=model.byte_offsets[i],
                    ignore_span=(model._adj(IGNORE, label_ctxs.get(IGNORE), i),
                                 model._adj(IGNORE, label_ctxs.get(IGNORE), i)
                                 + len(model._piece(IGNORE,
                                                    label_ctxs.get(IGNORE), i))),
                    replace_span=(model._adj(REPLACE, label_ctxs.get(REPLACE), i),
                                  model._adj(REPLACE, label_ctxs.get(REPLACE), i)
                                  + len(model._piece(REPLACE,
                                                     label_ctxs.get(REPLACE), i))),
                )
                for i in range(model.n))
            corrected.append(CorrectedLabel(
                original=model.text, text=text, changed=changed,
                outputs=outputs, charmap=charmap))
        return Solution(labels=tuple(corrected), changes=total)

    forced_product = list(product(*(forced[key] for key in forced_keys))) \
        if forced_keys else [()]

    for extra in range(len(optional_keys) + 1):
        for combo in combinations(optional_keys, extra):
            alt_pool = product(*(optional[key] for key in combo))
            for alts in alt_pool:
                for forced_choice in forced_product:
                    candidate = dict(zip(forced_keys, forced_choice))
                    candidate.update(zip(combo, alts))
                    violated, dups, ctxs = evaluate(candidate)
                    count = len(violated) + len(dups)
                    if count == 0:
                        return build_solution(candidate, ctxs)
                    if best_count is None or count < best_count:
                        best_count = count
                        best_sigs = list(violated)
                        best_dups = list(dups)
                    elif count == best_count:
                        for sig in violated:
                            if sig not in best_sigs:
                                best_sigs.append(sig)
                        for dup in dups:
                            if dup not in best_dups:
                                best_dups.append(dup)

    # No legal corrected version: name the jointly involved constraints.
    involved = {}
    for sig in best_sigs:
        model = models[sig.label]
        _, last = model.source_span(sig.port, sig.start, sig.end)
        for perm in permissions:
            # A permission touches the signed window when its character
            # feeds the window or sits before it and could shift it.
            if perm.label == sig.label and perm.index < max(last, 1):
                involved[(perm.label, perm.index)] = perm
    for dup in best_dups:
        for perm in permissions:
            if perm.label in (dup.label_a, dup.label_b):
                involved[(perm.label, perm.index)] = perm
    report = ConflictReport(
        signatures=tuple(best_sigs),
        permissions=tuple(involved[key] for key in sorted(involved)),
        duplicates=tuple(best_dups))
    raise Infeasible(report)


def recheck(labels: Sequence[str], signature: Signature,
            replace_str: str = '?') -> str:
    """Re-verify a signed position with the original transliteration entry.

    Returns the actual slice of ``unidecode(labels[signature.label],
    errors=signature.port)`` at the signed half-open positions.
    """
    out = unidecode(labels[signature.label], errors=signature.port,
                    replace_str=replace_str)
    return out[signature.start:signature.end]
