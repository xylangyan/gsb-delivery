# Copyright (C) 2026 Breezy Developers
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA

"""Segmented, run-length aware ledger auditing.

The helpers in this module answer questions that the plain
:mod:`patiencediff` matcher does not:

* How can a long ledger be compressed into ``(first line, line value,
  repeat count)`` runs without losing original line coordinates?
* How can matching pairs be split over several audit machines
  (contiguous segments of each ledger) so that the union of the
  segments is exactly the pair set produced for the whole ledgers?
* Which minimal set of approved handover points should be used when
  segments have a capacity limit and several plans need the same number
  of machines?

All coordinates are zero based indices into the original (uncompressed)
ledgers.  A "pair" is a non-empty ``(line_in_a, line_in_b)`` tuple.

Matching is performed directly on runs.  A ledger is never expanded into
one object per line, so the peak extra memory scales with the number of
runs and matching blocks rather than with the number of repeated lines.

Matching at a run boundary is always start aligned: when a run of ``m``
equal lines in one ledger matches a run of ``n`` equal lines in the
other, the emitted block starts at the two runs' actual first lines and
has ``min(m, n)`` lines.  The first emitted pair therefore carries the
exact first-line coordinates; it is never shifted by one.
"""

import difflib
import hashlib
import hmac
import json
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import (
    Dict,
    Hashable,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from ._patiencediff_py import (
    MaxRecursionDepth,
)

__all__ = [
    "AuditError",
    "AuditFailure",
    "AuditMismatch",
    "AuditResult",
    "LimitExceeded",
    "SignatureError",
    "Handover",
    "MatchBlock",
    "MatchResult",
    "MachinePlan",
    "Run",
    "Runs",
    "Segment",
    "SignedPlan",
    "SegmentedAuditor",
    "audit",
    "encode_runs",
    "first_mismatch",
    "match_lines",
    "match_runs",
    "plan_candidates",
    "plan_machines",
    "read_signed_plan",
    "split_blocks",
    "verify_plan",
]


class AuditError(Exception):
    """Base class for auditing errors."""


class AuditFailure(AuditError):
    """The matcher itself could not produce a matching result.

    This is deliberately distinct from a successful audit whose pair
    set is empty (see :attr:`AuditResult.empty`): "the matcher could
    not run" and "there truly are no matching lines" are different
    outcomes.
    """

    def __init__(self, message: str, *, limit: Optional[int] = None) -> None:
        """Store the failure and the recursion limit."""
        super().__init__(message)
        self.limit = limit


class AuditMismatch(AuditError):
    """Two coordinate streams disagree.

    ``first_line`` is the first original line in the first ledger where
    the streams differ (zero based), when known.
    """

    def __init__(
        self,
        message: str,
        *,
        first_line: Optional[int] = None,
        a_line: Optional[int] = None,
        b_line: Optional[int] = None,
    ) -> None:
        """Store the conflicting coordinates."""
        super().__init__(message)
        self.first_line = first_line
        self.a_line = a_line
        self.b_line = b_line


class LimitExceeded(AuditMismatch):
    """A required machine chunk is larger than the configured limit."""

    def __init__(
        self,
        message: str,
        *,
        limit: int,
        required: int,
        first_line: Optional[int] = None,
    ) -> None:
        """Store the limit, required size and offending line."""
        super().__init__(message, first_line=first_line)
        self.limit = limit
        self.required = required


class SignatureError(AuditError):
    """A stored, signed assignment does not match its signature."""


# ---------------------------------------------------------------------------
# Run-length encoded ledgers


@dataclass(frozen=True)
class Run:
    """A run of identical lines in the original ledger.

    ``first_line`` is the zero based index of the first line in the
    original, uncompressed ledger; ``value`` is the line value and
    ``count`` the number of consecutive identical lines.
    """

    first_line: int
    value: Hashable
    count: int

    def __post_init__(self) -> None:
        """Validate the run."""
        if self.count < 1:
            raise ValueError("run count must be positive")
        if self.first_line < 0:
            raise ValueError("run first_line must not be negative")

    @property
    def line(self) -> int:
        """Alias for :attr:`first_line`."""
        return self.first_line

    @property
    def last_line(self) -> int:
        """Index one past the last line of the run."""
        return self.first_line + self.count

    def line_number(self) -> int:
        """One based line number of the first line, for display."""
        return self.first_line + 1

    def as_tuple(self) -> Tuple[int, Hashable, int]:
        """Return ``(first_line, value, count)``."""
        return (self.first_line, self.value, self.count)


class Runs:
    """A validated run-length encoded ledger.

    ``runs`` must be contiguous, in original order, and start at line
    zero.  The object keeps only one :class:`Run` per repeated section,
    never a copy of every line.
    """

    __slots__ = ("_runs", "_starts", "_length")

    def __init__(self, runs: Sequence[Run]) -> None:
        """Validate and index the runs."""
        checked: List[Run] = []
        expected = 0
        for run in runs:
            if not isinstance(run, Run):
                raise TypeError("runs must be Run instances")
            if run.first_line != expected:
                raise ValueError(
                    "runs must be contiguous: expected first_line "
                    f"{expected}, got {run.first_line}"
                )
            checked.append(run)
            expected += run.count
        self._runs = checked
        self._starts = [run.first_line for run in checked]
        self._length = expected

    def __len__(self) -> int:
        """``len(self)`` is the number of original lines."""
        return self._length

    def __iter__(self) -> Iterator[Run]:
        """Iterate over the runs."""
        return iter(self._runs)

    def __getitem__(self, index: int) -> Run:
        """Return run by index."""
        return self._runs[index]

    def __eq__(self, other: object) -> bool:
        """Compare run sequences."""
        if not isinstance(other, Runs):
            return NotImplemented
        return self._runs == other._runs

    def __repr__(self) -> str:
        """Show the runs."""
        return f"Runs({self._runs!r})"

    @property
    def runs(self) -> List[Run]:
        """Return a copy of the run list."""
        return list(self._runs)

    @property
    def run_count(self) -> int:
        return len(self._runs)

    def run_index(self, line: int) -> int:
        """Return the index of the run containing ``line``."""
        if line < 0 or line >= self._length:
            raise IndexError(line)
        return bisect_right(self._starts, line) - 1

    def value_at(self, line: int) -> Hashable:
        """Return the line value at original line ``line``."""
        return self._runs[self.run_index(line)].value

    def run_start(self, line: int) -> int:
        """Return the first original line of the run containing ``line``."""
        return self._runs[self.run_index(line)].first_line

    def run_end(self, line: int) -> int:
        """Return one past the last line of the run containing ``line``."""
        run = self._runs[self.run_index(line)]
        return run.first_line + run.count

    def slice(self, lo: int, hi: int) -> "Runs":
        """Return the runs covering ``[lo, hi)``, rebased to start at 0.

        Rebasing keeps the result a valid ledger in its own right; it
        is used when a segment is handed to a single machine.
        """
        if lo < 0 or hi < lo or hi > self._length:
            raise IndexError((lo, hi))
        if lo == hi:
            return Runs([])
        pieces: List[Run] = []
        pos = lo
        index = self.run_index(lo)
        while pos < hi:
            run = self._runs[index]
            take = min(run.last_line, hi) - pos
            pieces.append(Run(pos - lo, run.value, take))
            pos += take
            index += 1
        return Runs(pieces)

    def first_difference(self, other: "Runs") -> Optional[int]:
        """Return the first original line where the ledgers differ.

        Returns ``None`` when the two ledgers are equal.  When one is
        a prefix of the other, the first line of the missing tail (the
        length of the shorter ledger) is returned.
        """
        a_runs = self._runs
        b_runs = other._runs
        ai = 0
        bi = 0
        a_off = 0
        b_off = 0
        line = 0
        while ai < len(a_runs) and bi < len(b_runs):
            a_run = a_runs[ai]
            b_run = b_runs[bi]
            if a_run.value != b_run.value:
                return line
            a_rem = a_run.count - a_off
            b_rem = b_run.count - b_off
            take = a_rem if a_rem < b_rem else b_rem
            line += take
            a_off += take
            b_off += take
            if a_off == a_run.count:
                ai += 1
                a_off = 0
            if b_off == b_run.count:
                bi += 1
                b_off = 0
        if ai == len(a_runs) and bi == len(b_runs):
            return None
        return line


def encode_runs(lines: Iterable[Hashable]) -> Runs:
    """Compress an iterable of lines into consecutive runs.

    Only the actual first line, line value and repeat count of each
    run are kept, so a million identical lines occupy one run.
    """
    runs: List[Run] = []
    next_line = 0
    value: Optional[Hashable] = None
    count = 0
    started = False
    for line in lines:
        if not started:
            value = line
            count = 1
            started = True
        elif line == value:
            count += 1
        else:
            assert value is not None
            runs.append(Run(next_line, value, count))
            next_line += count
            value = line
            count = 1
    if started:
        assert value is not None
        runs.append(Run(next_line, value, count))
    return Runs(runs)


def _ensure_runs(ledger: Union[Runs, Iterable[Hashable]]) -> Runs:
    if isinstance(ledger, Runs):
        return ledger
    return encode_runs(ledger)


def first_mismatch(
    a: Union[Runs, Iterable[Hashable]],
    b: Union[Runs, Iterable[Hashable]],
) -> Optional[int]:
    """Return the first original line where ``a`` and ``b`` differ.

    ``None`` means the ledgers are equal.  A missing tail reports the
    first missing line.
    """
    return _ensure_runs(a).first_difference(_ensure_runs(b))


# ---------------------------------------------------------------------------
# Run based matching


@dataclass(frozen=True)
class MatchBlock:
    """A contiguous run of matched lines: ``a[i:i+n] == b[j:j+n]``."""

    a: int
    b: int
    size: int

    def __post_init__(self) -> None:
        """Validate the block."""
        if self.size < 1:
            raise ValueError("match block size must be positive")
        if self.a < 0 or self.b < 0:
            raise ValueError("match block coordinates must not be negative")

    @property
    def a_end(self) -> int:
        return self.a + self.size

    @property
    def b_end(self) -> int:
        return self.b + self.size

    def pairs(self) -> Iterator[Tuple[int, int]]:
        """Yield the individual non-empty pairs of this block."""
        for offset in range(self.size):
            yield (self.a + offset, self.b + offset)

    def to_match(self) -> difflib.Match:
        """Return a :class:`difflib.Match` for this block."""
        return difflib.Match(self.a, self.b, self.size)


@dataclass
class MatchResult:
    """The full-ledger matching result.

    ``blocks`` is kept compressed; use :meth:`iter_pairs` to walk the
    individual pairs lazily.  This keeps memory bounded for a ledger
    with a very long repeated section, which collapses to a single
    block.
    """

    a_length: int
    b_length: int
    blocks: List[MatchBlock] = field(default_factory=list)

    @property
    def block_count(self) -> int:
        return len(self.blocks)

    @property
    def pair_count(self) -> int:
        return sum(block.size for block in self.blocks)

    @property
    def empty(self) -> bool:
        """True when the audit genuinely found no matching lines."""
        return not self.blocks

    @property
    def first_pair(self) -> Optional[Tuple[int, int]]:
        if not self.blocks:
            return None
        first = self.blocks[0]
        return (first.a, first.b)

    def iter_pairs(self) -> Iterator[Tuple[int, int]]:
        """Yield every non-empty pair with original coordinates."""
        for block in self.blocks:
            yield from block.pairs()

    def as_pairs(self) -> List[Tuple[int, int]]:
        """Materialise all pairs; intended for small ledgers only."""
        return list(self.iter_pairs())

    def matching_blocks(self) -> List[difflib.Match]:
        """Return difflib style blocks, including the sentinel."""
        result = [block.to_match() for block in self.blocks]
        result.append(difflib.Match(self.a_length, self.b_length, 0))
        return result


def _merge_blocks(blocks: List[MatchBlock]) -> List[MatchBlock]:
    """Merge adjacent blocks that stay contiguous on both sides."""
    merged: List[MatchBlock] = []
    for block in blocks:
        if merged:
            last = merged[-1]
            if (
                last.a_end == block.a
                and last.b_end == block.b
            ):
                merged[-1] = MatchBlock(
                    last.a, last.b, last.size + block.size
                )
                continue
        merged.append(block)
    return merged


def _iter_subruns(
    runs: Runs, lo: int, hi: int
) -> Iterator[Tuple[int, Hashable, int]]:
    """Yield ``(first_line, value, count)`` clipped to ``[lo, hi)``."""
    if lo >= hi:
        return
    index = runs.run_index(lo)
    pos = lo
    while pos < hi:
        run = runs[index]
        start = pos
        end = min(run.last_line, hi)
        yield (start, run.value, end - start)
        pos = end
        index += 1


def _unique_a_positions(
    runs: Runs, lo: int, hi: int
) -> Dict[Hashable, int]:
    """Map value to its only line position in ``[lo, hi)``.

    Values that occur more than once, or whose run is longer than one
    line, are not unique and are omitted.
    """
    unique: Dict[Hashable, Optional[int]] = {}
    for start, value, count in _iter_subruns(runs, lo, hi):
        if value in unique:
            unique[value] = None
        elif count == 1:
            unique[value] = start
        else:
            unique[value] = None
    return {value: line for value, line in unique.items() if line is not None}


def _unique_pairs(
    a: Runs,
    b: Runs,
    alo: int,
    blo: int,
    ahi: int,
    bhi: int,
) -> List[Tuple[int, int]]:
    """Line-level :func:`unique_lcs` evaluated on run intervals.

    This mirrors ``unique_lcs_py`` exactly but keeps only eligible
    runs (those representing a single, locally unique line), so the
    work is proportional to the number of runs rather than lines.
    """
    a_unique = _unique_a_positions(a, alo, ahi)
    b_unique: Dict[Hashable, Optional[int]] = {}
    for _start, value, count in _iter_subruns(b, blo, bhi):
        if value in b_unique:
            b_unique[value] = None
        elif count == 1:
            b_unique[value] = 0
        else:
            b_unique[value] = None

    btoa: List[Tuple[int, int]] = []
    for start, value, count in _iter_subruns(b, blo, bhi):
        if count != 1:
            continue
        if b_unique.get(value) is None:
            continue
        apos = a_unique.get(value)
        if apos is None:
            continue
        btoa.append((apos, start))

    # Patience sorting over the (a position, b position) units.  The
    # units are already ordered by b position and each represents one
    # line, so this matches the reference algorithm line for line.
    backpointers: List[Optional[int]] = [None] * len(btoa)
    stacks: List[int] = []
    lasts: List[int] = []
    k = 0
    for bpos, (apos, _bl) in enumerate(btoa):
        if stacks and stacks[-1] < apos:
            k = len(stacks)
        elif (
            stacks
            and stacks[k] < apos
            and (k == len(stacks) - 1 or stacks[k + 1] > apos)
        ):
            k += 1
        else:
            k = bisect_left(stacks, apos)
        if k > 0:
            backpointers[bpos] = lasts[k - 1]
        if k < len(stacks):
            stacks[k] = apos
            lasts[k] = bpos
        else:
            stacks.append(apos)
            lasts.append(bpos)
    if not lasts:
        return []
    result: List[Tuple[int, int]] = []
    m: Optional[int] = lasts[-1]
    while m is not None:
        result.append(btoa[m])
        m = backpointers[m]
    result.reverse()
    return result


def _common_prefix(
    a: Runs,
    b: Runs,
    alo: int,
    blo: int,
    ahi: int,
    bhi: int,
) -> int:
    total = 0
    while alo < ahi and blo < bhi:
        if a.value_at(alo) != b.value_at(blo):
            break
        take = min(
            a.run_end(alo) - alo,
            b.run_end(blo) - blo,
            ahi - alo,
            bhi - blo,
        )
        total += take
        alo += take
        blo += take
    return total


def _common_suffix(
    a: Runs,
    b: Runs,
    alo: int,
    blo: int,
    ahi: int,
    bhi: int,
) -> int:
    """Return the length of the matching suffix of ``[alo, ahi)``.

    Mirrors the reference end scan: it walks left while
    ``nahi > alo`` and ``nbhi > blo`` and the preceding lines are
    equal, then reports ``ahi - nahi``.  The span includes the last
    line, which the caller has already compared.
    """
    nahi = ahi - 1
    nbhi = bhi - 1
    while nahi > alo and nbhi > blo:
        if a.value_at(nahi - 1) != b.value_at(nbhi - 1):
            break
        a_take = nahi - max(alo, a.run_start(nahi - 1))
        b_take = nbhi - max(blo, b.run_start(nbhi - 1))
        take = min(a_take, b_take)
        nahi -= take
        nbhi -= take
    return ahi - nahi


class _RunRecursion:
    """Exact run-aware emulation of ``recurse_matches_py``."""

    def __init__(self, a: Runs, b: Runs, maxrecursion: int) -> None:
        self.a = a
        self.b = b
        self.maxrecursion = maxrecursion
        self.blocks: List[MatchBlock] = []
        self.pair_total = 0

    def append_block(self, apos: int, bpos: int, size: int) -> None:
        if size <= 0:
            return
        self.blocks.append(MatchBlock(apos, bpos, size))
        self.pair_total += size

    def recurse(
        self,
        alo: int,
        blo: int,
        ahi: int,
        bhi: int,
        maxrecursion: int,
    ) -> None:
        if maxrecursion < 0:
            raise AuditFailure(
                "matcher could not produce pairs: maximum recursion "
                "depth reached",
                limit=self.maxrecursion,
            )
        if alo == ahi or blo == bhi:
            return
        if alo > ahi or blo > bhi:
            # The reference can recurse on an empty or reversed range
            # (for example ``last_a + 1`` after no unique match); an
            # empty range yields nothing.
            return
        old_total = self.pair_total
        last_a = alo - 1
        last_b = blo - 1
        for apos, bpos in _unique_pairs(
            self.a, self.b, alo, blo, ahi, bhi
        ):
            if last_a + 1 != apos or last_b + 1 != bpos:
                self.recurse(
                    last_a + 1,
                    last_b + 1,
                    apos,
                    bpos,
                    maxrecursion - 1,
                )
            last_a = apos
            last_b = bpos
            self.append_block(apos, bpos, 1)
        if self.pair_total > old_total:
            self.recurse(
                last_a + 1,
                last_b + 1,
                ahi,
                bhi,
                maxrecursion - 1,
            )
        elif self.a.value_at(alo) == self.b.value_at(blo):
            size = _common_prefix(self.a, self.b, alo, blo, ahi, bhi)
            self.append_block(alo, blo, size)
            self.recurse(
                alo + size,
                blo + size,
                ahi,
                bhi,
                maxrecursion - 1,
            )
        elif self.a.value_at(ahi - 1) == self.b.value_at(bhi - 1):
            size = _common_suffix(self.a, self.b, alo, blo, ahi, bhi)
            self.recurse(
                last_a + 1,
                last_b + 1,
                ahi - size,
                bhi - size,
                maxrecursion - 1,
            )
            self.append_block(ahi - size, bhi - size, size)


def match_runs(
    a: Runs,
    b: Runs,
    maxrecursion: int = 10,
) -> MatchResult:
    """Match two run-length encoded ledgers exactly.

    The result is identical to running the patience matcher on the
    fully expanded ledgers, but the recursion, unique line detection
    and common prefix/suffix scans all operate on runs.  A long
    repeated section therefore costs a single run instead of one
    object per line.
    """
    recursion = _RunRecursion(a, b, maxrecursion)
    try:
        recursion.recurse(0, 0, len(a), len(b), maxrecursion)
    except MaxRecursionDepth as exc:  # defensive; mirrored below
        raise AuditFailure(
            "matcher could not produce pairs: maximum recursion depth "
            "reached",
            limit=maxrecursion,
        ) from exc
    return MatchResult(
        len(a), len(b), _merge_blocks(recursion.blocks)
    )


def match_lines(
    a: Union[Runs, Iterable[Hashable]],
    b: Union[Runs, Iterable[Hashable]],
    maxrecursion: int = 10,
) -> MatchResult:
    """Encode ``a`` and ``b`` as runs and match them."""
    return match_runs(
        _ensure_runs(a), _ensure_runs(b), maxrecursion=maxrecursion
    )


@dataclass
class AuditResult:
    """The outcome of auditing two ledgers in full."""

    a: Runs
    b: Runs
    matches: MatchResult

    @property
    def blocks(self) -> List[MatchBlock]:
        return self.matches.blocks

    @property
    def empty(self) -> bool:
        """True when there truly are no matching lines."""
        return self.matches.empty

    @property
    def pair_count(self) -> int:
        return self.matches.pair_count

    @property
    def first_pair(self) -> Optional[Tuple[int, int]]:
        return self.matches.first_pair

    def iter_pairs(self) -> Iterator[Tuple[int, int]]:
        return self.matches.iter_pairs()

    def as_pairs(self) -> List[Tuple[int, int]]:
        return self.matches.as_pairs()

    def matching_blocks(self) -> List[difflib.Match]:
        return self.matches.matching_blocks()


def audit(
    a: Union[Runs, Iterable[Hashable]],
    b: Union[Runs, Iterable[Hashable]],
    maxrecursion: int = 10,
) -> AuditResult:
    """Audit two ledgers and return their full matching result.

    A result with :attr:`AuditResult.empty` set is a valid outcome that
    means "no lines match".  If the matcher cannot run at all,
    :class:`AuditFailure` is raised instead.
    """
    a_runs = _ensure_runs(a)
    b_runs = _ensure_runs(b)
    return AuditResult(a_runs, b_runs, match_runs(a_runs, b_runs, maxrecursion))


reconcile = audit


# ---------------------------------------------------------------------------
# Segments and exact distribution


@dataclass(frozen=True, order=True)
class Handover:
    """An approved handover point between original lines.

    ``order`` is the approval sequence; a smaller value was approved
    earlier.  ``a_line`` and ``b_line`` are cut positions: the left
    segment ends just before them.
    """

    a_line: int
    b_line: int
    order: int = 0

    def __post_init__(self) -> None:
        """Validate the handover."""
        if self.a_line < 0 or self.b_line < 0:
            raise ValueError("handover coordinates must not be negative")


@dataclass(frozen=True)
class Segment:
    """A contiguous rectangle of two ledgers handled by one machine."""

    a_start: int
    a_end: int
    b_start: int
    b_end: int

    def __post_init__(self) -> None:
        """Validate the segment."""
        if self.a_start > self.a_end or self.b_start > self.b_end:
            raise ValueError("segment bounds must not be inverted")
        if self.a_start < 0 or self.b_start < 0:
            raise ValueError("segment bounds must not be negative")

    @property
    def a_length(self) -> int:
        return self.a_end - self.a_start

    @property
    def b_length(self) -> int:
        return self.b_end - self.b_start

    @property
    def weight(self) -> int:
        """The largest number of lines on either side of the segment."""
        return max(self.a_length, self.b_length)

    def contains(self, a_line: int, b_line: int) -> bool:
        return (
            self.a_start <= a_line < self.a_end
            and self.b_start <= b_line < self.b_end
        )

    def as_tuple(self) -> Tuple[int, int, int, int]:
        return (self.a_start, self.a_end, self.b_start, self.b_end)


def _check_segments(segments: Sequence[Segment], result: AuditResult) -> None:
    """Validate that segments tile both ledgers in the same order."""
    a_cursor = 0
    b_cursor = 0
    for segment in segments:
        if segment.a_start != a_cursor or segment.b_start != b_cursor:
            raise AuditMismatch(
                "segments are not contiguous",
                first_line=min(a_cursor, segment.a_start),
                a_line=segment.a_start,
                b_line=segment.b_start,
            )
        a_cursor = segment.a_end
        b_cursor = segment.b_end
    if a_cursor != result.matches.a_length:
        raise AuditMismatch(
            "segments do not cover the first ledger",
            first_line=a_cursor,
            a_line=a_cursor,
        )
    if b_cursor != result.matches.b_length:
        raise AuditMismatch(
            "segments do not cover the second ledger",
            first_line=a_cursor,
            b_line=b_cursor,
        )


def segments_from_handovers(
    handovers: Sequence[Handover],
    a_length: int,
    b_length: int,
) -> List[Segment]:
    """Build a contiguous tiling from approved handover points.

    Handover points are sorted by their first ledger position.  The
    second ledger positions must also be non-decreasing, otherwise
    the handovers are inconsistent and :class:`AuditMismatch` is
    raised at the offending original line.
    """
    points: List[Tuple[int, int]] = []
    last_a = 0
    last_b = 0
    for handover in sorted(handovers, key=lambda h: (h.a_line, h.b_line)):
        if handover.a_line < last_a or handover.b_line < last_b:
            raise AuditMismatch(
                "handover points are inconsistent",
                first_line=handover.a_line,
                a_line=handover.a_line,
                b_line=handover.b_line,
            )
        if handover.a_line > a_length or handover.b_line > b_length:
            raise AuditMismatch(
                "handover point is beyond the end of a ledger",
                first_line=handover.a_line,
                a_line=handover.a_line,
                b_line=handover.b_line,
            )
        if (handover.a_line, handover.b_line) == (last_a, last_b):
            continue
        points.append((handover.a_line, handover.b_line))
        last_a = handover.a_line
        last_b = handover.b_line
    if (a_length, b_length) != (last_a, last_b):
        points.append((a_length, b_length))
    segments: List[Segment] = []
    start_a = 0
    start_b = 0
    for end_a, end_b in points:
        segments.append(Segment(start_a, end_a, start_b, end_b))
        start_a = end_a
        start_b = end_b
    return segments


def split_blocks(
    blocks: Sequence[MatchBlock],
    segments: Sequence[Segment],
) -> List[List[MatchBlock]]:
    """Clip global blocks into each segment, preserving exactness.

    Each emitted block is the diagonal intersection of a global block
    with one segment rectangle, computed on both axes.  When handover
    points are approved matching anchors the diagonal never leaves the
    tiling, so every global pair lands in exactly one segment and the
    union is the whole-ledger result.  When a handover cuts the
    diagonal, some pairs would belong to no segment; the first such
    original line is reported as :class:`AuditMismatch`.
    """
    result: List[List[MatchBlock]] = [[] for _ in segments]
    if not segments:
        if any(block.size for block in blocks):
            raise AuditMismatch(
                "pairs exist but there are no segments",
                first_line=blocks[0].a,
            )
        return result
    segment_index = 0
    for block in blocks:
        delta = block.b - block.a
        a_pos = block.a
        while a_pos < block.a_end:
            while segment_index < len(segments) - 1:
                segment = segments[segment_index]
                if a_pos < segment.a_end:
                    break
                segment_index += 1
            segment = segments[segment_index]
            lo = max(
                a_pos,
                segment.a_start,
                segment.b_start - delta,
            )
            hi = min(
                block.a_end,
                segment.a_end,
                segment.b_end - delta,
            )
            if hi > lo:
                result[segment_index].append(
                    MatchBlock(lo, lo + delta, hi - lo)
                )
                a_pos = hi
            else:
                raise AuditMismatch(
                    "handover cuts through a matching block",
                    first_line=a_pos,
                    a_line=a_pos,
                    b_line=a_pos + delta,
                )
    return result


def distribute(
    result: AuditResult,
    segments: Sequence[Segment],
) -> List[List[MatchBlock]]:
    """Distribute a full result over ``segments`` exactly."""
    _check_segments(segments, result)
    return split_blocks(result.blocks, segments)


def verify_plan(
    plan: "MachinePlan",
    result: AuditResult,
) -> None:
    """Verify that a plan reproduces the whole-ledger pairs exactly.

    Raises :class:`AuditMismatch` at the first offending original line
    when any pair is missing or appears twice.
    """
    if not plan.chunks:
        if not result.empty:
            raise AuditMismatch(
                "plan has no machines but the audit has pairs",
                first_line=result.blocks[0].a,
            )
        return
    _check_segments(plan.chunks, result)
    split = split_blocks(result.blocks, plan.chunks)
    seen = 0
    for chunk_blocks, chunk in zip(split, plan.chunks):
        expected = 0
        previous_a = chunk.a_start
        previous_b = chunk.b_start
        for block in chunk_blocks:
            if block.a < previous_a or block.b < previous_b:
                raise AuditMismatch(
                    "pairs are not ordered inside a machine",
                    first_line=block.a,
                    a_line=block.a,
                    b_line=block.b,
                )
            if (
                block.a + block.size > chunk.a_end
                or block.b + block.size > chunk.b_end
            ):
                raise AuditMismatch(
                    "pair lies outside its machine",
                    first_line=block.a,
                    a_line=block.a,
                    b_line=block.b,
                )
            previous_a = block.a + block.size
            previous_b = block.b + block.size
            expected += block.size
        seen += expected
    if seen != result.pair_count:
        raise AuditMismatch(
            "machine plan does not cover every pair",
            first_line=_first_uncovered_line(plan),
        )
    # Reassembling the per-machine blocks must give the global blocks
    # back, in order, with no gaps.
    rebuilt: List[MatchBlock] = []
    for chunk_blocks in split:
        rebuilt.extend(chunk_blocks)
    rebuilt = _merge_blocks(rebuilt)
    if rebuilt != result.blocks:
        first = _first_block_difference(result.blocks, rebuilt)
        raise AuditMismatch(
            "machine plan does not reproduce the whole-ledger result",
            first_line=first,
        )


def _first_uncovered_line(plan: "MachinePlan") -> Optional[int]:
    if not plan.chunks:
        return 0
    return plan.chunks[-1].a_start


def _first_block_difference(
    expected: Sequence[MatchBlock], actual: Sequence[MatchBlock]
) -> Optional[int]:
    for left, right in zip(expected, actual):
        if left != right:
            return min(left.a, right.a)
    if len(expected) != len(actual):
        extra = expected[len(actual):] or actual[len(expected):]
        return extra[0].a if extra else None
    return None


# ---------------------------------------------------------------------------
# Minimal machine planning


@dataclass
class MachinePlan:
    """A minimal dispatch of audit segments to machines."""

    chunks: List[Segment] = field(default_factory=list)
    used_handovers: Tuple[int, ...] = ()
    candidate: Optional[int] = None

    @property
    def machine_count(self) -> int:
        return len(self.chunks)

    def to_dict(self) -> Dict[str, object]:
        return {
            "chunks": [chunk.as_tuple() for chunk in self.chunks],
            "used_handovers": list(self.used_handovers),
            "candidate": self.candidate,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "MachinePlan":
        chunks_data = data["chunks"]
        chunks = [
            Segment(*[int(value) for value in tuple(chunk)])
            for chunk in chunks_data  # type: ignore[union-attr]
        ]
        return cls(
            chunks=chunks,
            used_handovers=tuple(
                int(value)
                for value in data.get("used_handovers", [])  # type: ignore[union-attr]
            ),
            candidate=(
                None
                if data.get("candidate") is None
                else int(data["candidate"])  # type: ignore[arg-type]
            ),
        )


@dataclass(frozen=True)
class _CutPoint:
    a: int
    b: int
    order: Optional[int]


def _cut_points(
    segments: Sequence[Segment],
    handovers: Sequence[Handover],
    a_length: int,
    b_length: int,
) -> List[_CutPoint]:
    points: Dict[int, _CutPoint] = {}

    def add(point: _CutPoint) -> None:
        existing = points.get(point.a)
        if existing is None:
            points[point.a] = point
            return
        if existing.b != point.b:
            raise AuditMismatch(
                "cut points disagree on the second ledger position",
                first_line=point.a,
                a_line=point.a,
                b_line=point.b,
            )
        # Prefer a real handover (and its approval order) over a
        # mere segment boundary.
        if existing.order is None and point.order is not None:
            points[point.a] = point
        elif (
            existing.order is not None
            and point.order is not None
            and point.order < existing.order
        ):
            points[point.a] = point

    for segment in segments:
        add(_CutPoint(segment.a_start, segment.b_start, None))
        add(_CutPoint(segment.a_end, segment.b_end, None))
    add(_CutPoint(0, 0, None))
    add(_CutPoint(a_length, b_length, None))
    for handover in handovers:
        add(_CutPoint(handover.a_line, handover.b_line, handover.order))
    ordered = sorted(points.values(), key=lambda point: point.a)
    previous_b = -1
    for point in ordered:
        if point.b < previous_b:
            raise AuditMismatch(
                "cut points are not monotonic in the second ledger",
                first_line=point.a,
                a_line=point.a,
                b_line=point.b,
            )
        previous_b = point.b
    return ordered


def plan_machines(
    segments: Sequence[Segment],
    capacity: int,
    handovers: Sequence[Handover] = (),
) -> MachinePlan:
    """Choose the fewest machines covering all segments.

    Each machine handles one contiguous chunk of segments whose larger
    ledger span does not exceed ``capacity``.  Chunks may only be cut
    at segment boundaries or at an approved handover.  Among plans with
    the same number of machines, the plan whose used handovers were
    approved earliest (smallest approval orders in sequence) wins.

    Raises :class:`LimitExceeded` when even the nearest allowed cut
    would overflow the limit, carrying the first original line that
    cannot fit and the required size.
    """
    if capacity < 1:
        raise LimitExceeded(
            "machine capacity must be positive",
            limit=capacity,
            required=1,
            first_line=0,
        )
    if not segments:
        return MachinePlan(chunks=[], used_handovers=())
    points = _cut_points(
        segments,
        handovers,
        segments[-1].a_end,
        segments[-1].b_end,
    )
    count = len(points)
    infinite = (10 ** 18, ())
    best: List[Tuple[int, Tuple[int, ...]]] = [infinite] * count
    previous: List[Optional[int]] = [None] * count
    best[0] = (0, ())
    for i in range(count):
        if best[i] == infinite:
            continue
        start = points[i]
        moved = False
        for j in range(i + 1, count):
            end = points[j]
            weight = max(end.a - start.a, end.b - start.b)
            if weight > capacity:
                break
            moved = True
            orders = best[i][1]
            if end.order is not None:
                orders = orders + (end.order,)
            candidate = (best[i][0] + 1, orders)
            if candidate < best[j]:
                best[j] = candidate
                previous[j] = i
        if not moved and i != count - 1:
            end = points[i + 1]
            weight = max(end.a - start.a, end.b - start.b)
            raise LimitExceeded(
                "no allowed cut fits within the machine limit",
                limit=capacity,
                required=weight,
                first_line=start.a,
            )
    if best[count - 1] == infinite:
        raise LimitExceeded(
            "no feasible dispatch",
            limit=capacity,
            required=capacity + 1,
            first_line=points[-1].a,
        )
    # Walk the chosen predecessors back into chunks.
    chain: List[int] = []
    index: Optional[int] = count - 1
    while index is not None:
        chain.append(index)
        index = previous[index]
    chain.reverse()
    chunks: List[Segment] = []
    for left, right in zip(chain, chain[1:]):
        start = points[left]
        end = points[right]
        chunks.append(Segment(start.a, end.a, start.b, end.b))
    return MachinePlan(
        chunks=chunks,
        used_handovers=best[count - 1][1],
        candidate=None,
    )


def plan_candidates(
    candidates: Sequence[Sequence[Handover]],
    segments: Sequence[Segment],
    capacity: int,
) -> MachinePlan:
    """Pick the feasible candidate needing the fewest machines.

    Each candidate is a set of approved handovers.  It is expanded,
    together with the mandatory segment boundaries, into its own
    allowed cuts.  Candidates are indexed in approval order; among
    candidates with the same machine count the earlier one wins.  If
    no candidate is feasible, the error from the earliest candidate is
    raised.
    """
    chosen: Optional[MachinePlan] = None
    chosen_key: Optional[Tuple[int, int]] = None
    first_error: Optional[LimitExceeded] = None
    for order, candidate in enumerate(candidates):
        try:
            plan = plan_machines(segments, capacity, candidate)
        except LimitExceeded as exc:
            if first_error is None:
                first_error = exc
            continue
        key = (plan.machine_count, order)
        if chosen_key is None or key < chosen_key:
            plan.candidate = order
            chosen = plan
            chosen_key = key
    if chosen is None:
        if first_error is None:
            raise LimitExceeded(
                "no candidates were supplied",
                limit=capacity,
                required=capacity,
                first_line=segments[0].a_start if segments else 0,
            )
        raise first_error
    return chosen


# ---------------------------------------------------------------------------
# Signed, readable assignments


_PLAN_FORMAT_VERSION = 1


def _canonical_plan(plan: MachinePlan) -> bytes:
    payload = {
        "version": _PLAN_FORMAT_VERSION,
        "chunks": [chunk.as_tuple() for chunk in plan.chunks],
        "used_handovers": list(plan.used_handovers),
        "candidate": plan.candidate,
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _signature(payload: bytes, key: bytes) -> str:
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


@dataclass
class SignedPlan:
    """A machine plan together with a detachable signature.

    The serialised form is self contained, so an old assignment can be
    read back and verified without recomputing the audit that produced
    it.  Every assignment carries a SHA-256 digest; when a key is
    supplied an HMAC-SHA256 signature is used instead.
    """

    plan: MachinePlan
    signature: str = ""
    keyed: bool = False

    def to_bytes(self, key: Optional[bytes] = None) -> bytes:
        payload = _canonical_plan(self.plan)
        if key is not None:
            signature = _signature(payload, key)
            keyed = True
        else:
            signature = _digest(payload)
            keyed = False
        envelope = {
            "format": "patiencediff-machine-plan",
            "version": _PLAN_FORMAT_VERSION,
            "plan": json.loads(payload.decode("utf-8")),
            "signature": signature,
            "keyed": keyed,
        }
        return json.dumps(
            envelope, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        key: Optional[bytes] = None,
    ) -> "SignedPlan":
        try:
            envelope = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SignatureError(f"invalid signed plan: {exc}") from exc
        if not isinstance(envelope, dict):
            raise SignatureError("signed plan is not an object")
        if envelope.get("format") != "patiencediff-machine-plan":
            raise SignatureError("not a patiencediff machine plan")
        version = envelope.get("version")
        if version != _PLAN_FORMAT_VERSION:
            raise SignatureError(
                f"unsupported signed plan version: {version!r}"
            )
        raw_plan = envelope.get("plan")
        if not isinstance(raw_plan, dict):
            raise SignatureError("signed plan has no plan payload")
        signed = cls(
            plan=MachinePlan.from_dict(raw_plan),
            signature=str(envelope.get("signature", "")),
            keyed=bool(envelope.get("keyed", False)),
        )
        payload = _canonical_plan(signed.plan)
        if key is not None:
            expected = _signature(payload, key)
        elif signed.keyed:
            raise SignatureError(
                "this signed plan requires a key to read back"
            )
        else:
            expected = _digest(payload)
        if not hmac.compare_digest(expected, signed.signature):
            raise SignatureError("signed plan signature does not match")
        return signed

    def verify(self, key: Optional[bytes] = None) -> None:
        payload = _canonical_plan(self.plan)
        if key is not None:
            expected = _signature(payload, key)
        else:
            expected = _digest(payload)
        if not hmac.compare_digest(expected, self.signature):
            raise SignatureError("signed plan signature does not match")


def read_signed_plan(
    data: bytes,
    key: Optional[bytes] = None,
) -> MachinePlan:
    """Read a signed assignment back, verifying it when a key is given."""
    return SignedPlan.from_bytes(data, key).plan


# ---------------------------------------------------------------------------
# Stateful auditor


class SegmentedAuditor:
    """Audit two ledgers once, then adjust segments locally.

    The full run based match is computed in :meth:`__init__` and cached
    as compressed blocks.  Re-segmenting at new handover points only
    redistributes those cached pairs, so it never re-runs the matcher
    and can be much cheaper than a full recheck.
    """

    def __init__(
        self,
        a: Union[Runs, Iterable[Hashable]],
        b: Union[Runs, Iterable[Hashable]],
        maxrecursion: int = 10,
    ) -> None:
        """Audit the ledgers once and cache the result."""
        self._a = _ensure_runs(a)
        self._b = _ensure_runs(b)
        self._maxrecursion = maxrecursion
        self._result = audit(self._a, self._b, maxrecursion)

    @property
    def a(self) -> Runs:
        return self._a

    @property
    def b(self) -> Runs:
        return self._b

    @property
    def result(self) -> AuditResult:
        return self._result

    def full_recheck(self) -> AuditResult:
        """Re-run the whole-ledger audit from scratch."""
        return audit(self._a, self._b, self._maxrecursion)

    def distribute(
        self, handovers: Sequence[Handover]
    ) -> List[Tuple[Segment, List[MatchBlock]]]:
        """Return per-segment blocks for the given handovers."""
        segments = segments_from_handovers(
            handovers, len(self._a), len(self._b)
        )
        split = split_blocks(self._result.blocks, segments)
        return list(zip(segments, split))

    def redistribute(
        self, handovers: Sequence[Handover]
    ) -> List[Tuple[Segment, List[MatchBlock]]]:
        """Locally adjust segments without re-running the matcher."""
        return self.distribute(handovers)

    def plan(
        self,
        capacity: int,
        handovers: Sequence[Handover] = (),
    ) -> MachinePlan:
        """Plan machines over segments without re-running the matcher."""
        segments = segments_from_handovers(
            handovers, len(self._a), len(self._b)
        )
        plan = plan_machines(segments, capacity, handovers)
        verify_plan(plan, self._result)
        return plan

    def plan_candidates(
        self,
        candidates: Sequence[Sequence[Handover]],
        capacity: int,
    ) -> MachinePlan:
        """Plan machines over candidate handovers, locally."""
        segments = segments_from_handovers(
            (), len(self._a), len(self._b)
        )
        plan = plan_candidates(candidates, segments, capacity)
        verify_plan(plan, self._result)
        return plan
