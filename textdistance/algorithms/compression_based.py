from __future__ import annotations

# built-in
import codecs
import math
from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby, permutations
from typing import Any, Iterable, Mapping, Sequence, TypeVar

# app
from .base import Base as _Base


try:
    # built-in
    import lzma
except ImportError:
    lzma = None  # type: ignore[assignment]


__all__ = [
    'ArithNCD', 'LZMANCD', 'BZ2NCD', 'RLENCD', 'BWTRLENCD', 'ZLIBNCD',
    'SqrtNCD', 'EntropyNCD',

    'bz2_ncd', 'lzma_ncd', 'arith_ncd', 'rle_ncd', 'bwtrle_ncd', 'zlib_ncd',
    'sqrt_ncd', 'entropy_ncd',

    'MergePlan', 'Fragment', 'MergedRun', 'Run',
]
T = TypeVar('T')


class _NCDBase(_Base):
    """Normalized compression distance (NCD)

    https://articles.orsinium.dev/other/ncd/
    https://en.wikipedia.org/wiki/Normalized_compression_distance#Normalized_compression_distance
    """
    qval = 1

    def __init__(self, qval: int = 1) -> None:
        self.qval = qval

    def maximum(self, *sequences) -> int:
        return 1

    def _get_size(self, data: str) -> float:
        return len(self._compress(data))

    def _compress(self, data: str) -> Any:
        raise NotImplementedError

    def __call__(self, *sequences) -> float:
        if not sequences:
            return 0
        sequences = self._get_sequences(*sequences)

        concat_len = float('Inf')
        empty = type(sequences[0])()
        for mutation in permutations(sequences):
            if isinstance(empty, (str, bytes)):
                data = empty.join(mutation)
            else:
                data = sum(mutation, empty)
            concat_len = min(concat_len, self._get_size(data))  # type: ignore[arg-type]

        compressed_lens = [self._get_size(s) for s in sequences]
        max_len = max(compressed_lens)
        if max_len == 0:
            return 0
        return (concat_len - min(compressed_lens) * (len(sequences) - 1)) / max_len


class _BinaryNCDBase(_NCDBase):

    def __init__(self) -> None:
        pass

    def __call__(self, *sequences) -> float:
        if not sequences:
            return 0
        if isinstance(sequences[0], str):
            sequences = tuple(s.encode('utf-8') for s in sequences)
        return super().__call__(*sequences)


class ArithNCD(_NCDBase):
    """Arithmetic coding

    https://github.com/gw-c/arith
    http://www.drdobbs.com/cpp/data-compression-with-arithmetic-encodin/240169251
    https://en.wikipedia.org/wiki/Arithmetic_coding
    """

    def __init__(self, base: int = 2, terminator: str | None = None, qval: int = 1) -> None:
        self.base = base
        self.terminator = terminator
        self.qval = qval

    def _make_probs(self, *sequences) -> dict[str, tuple[Fraction, Fraction]]:
        """
        https://github.com/gw-c/arith/blob/master/arith.py
        """
        sequences = self._get_counters(*sequences)
        counts = self._sum_counters(*sequences)
        if self.terminator is not None:
            counts[self.terminator] = 1
        total_letters = sum(counts.values())

        prob_pairs = {}
        cumulative_count = 0
        for char, current_count in counts.most_common():
            prob_pairs[char] = (
                Fraction(cumulative_count, total_letters),
                Fraction(current_count, total_letters),
            )
            cumulative_count += current_count
        assert cumulative_count == total_letters
        return prob_pairs

    def _get_range(
        self,
        data: str,
        probs: dict[str, tuple[Fraction, Fraction]],
    ) -> tuple[Fraction, Fraction]:
        if self.terminator is not None:
            if self.terminator in data:
                data = data.replace(self.terminator, '')
            data += self.terminator

        start = Fraction(0, 1)
        width = Fraction(1, 1)
        for char in data:
            prob_start, prob_width = probs[char]
            start += prob_start * width
            width *= prob_width
        return start, start + width

    def _compress(self, data: str) -> Fraction:
        probs = self._make_probs(data)
        start, end = self._get_range(data=data, probs=probs)
        output_fraction = Fraction(0, 1)
        output_denominator = 1
        while not (start <= output_fraction < end):
            output_numerator = 1 + ((start.numerator * output_denominator) // start.denominator)
            output_fraction = Fraction(output_numerator, output_denominator)
            output_denominator *= 2
        return output_fraction

    def _get_size(self, data: str) -> int:
        numerator = self._compress(data).numerator
        if numerator == 0:
            return 0
        return math.ceil(math.log(numerator, self.base))


class RLENCD(_NCDBase):
    """Run-length encoding

    https://en.wikipedia.org/wiki/Run-length_encoding
    """

    def _compress(self, data: Sequence) -> str:
        new_data = []
        for k, g in groupby(data):
            n = len(list(g))
            if n > 2:
                new_data.append(str(n) + k)
            elif n == 1:
                new_data.append(k)
            else:
                new_data.append(2 * k)
        return ''.join(new_data)

    @staticmethod
    def _run_size(count: int) -> int:
        """Compressed length of a single run: one char for 1, two for 2, else digits + char."""
        return 1 if count == 1 else len(str(count)) + 1

    def merge_plan(
        self,
        occurrences: Mapping[int, Sequence[tuple[str, int]]],
        *,
        lines: Sequence[Sequence[int]] | None = None,
        before: Iterable[tuple[int, int]] = (),
        first: int | None = None,
    ) -> MergePlan | None:
        """Find the cheapest legal merge of RLE fragments.

        Every fragment is an original occurrence (id plus a sequence of
        ``(ascii_char, positive_count)`` runs).  ``lines`` groups occurrence
        ids into arrival lines: within a line the earlier instance must appear
        earlier in the merged result.  ``before`` adds explicit
        ``(earlier, later)`` pairs and ``first`` forces a leading occurrence.
        With ``lines=None`` every fragment is its own line, so only explicit
        constraints apply.

        The search works on run counts only, never expanding characters, and
        returns the minimum-size legal merge (lexicographically first by
        occurrence sequence on ties).  Contradictory ordering requests are
        reported in ``conflicts`` with ``order`` left as ``None``.
        """
        if self.qval != 1:
            raise ValueError('merge_plan requires qval=1')

        fragments: dict[int, _Fragment] = {}
        for occurrence, runs in occurrences.items():
            if not isinstance(occurrence, int) or isinstance(occurrence, bool):
                raise TypeError('occurrence ids must be integers')
            if occurrence in fragments:
                raise ValueError(f'duplicate occurrence id: {occurrence!r}')
            normalized: list[tuple[str, int]] = []
            for run in runs:
                char, count = run
                if not isinstance(char, str) or len(char) != 1 or ord(char) >= 128:
                    raise ValueError(f'run characters must be single ASCII chars, got {char!r}')
                if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                    raise ValueError(f'run counts must be positive integers, got {count!r}')
                if normalized and normalized[-1][0] == char:
                    normalized[-1] = (char, normalized[-1][1] + count)
                else:
                    normalized.append((char, count))
            fragments[occurrence] = _Fragment(occurrence, tuple(normalized))

        if not fragments:
            return MergePlan(order=(), fragments=(), fragment_sizes=(), compressed_size=0,
                             distance=0.0, runs=(), conflicts=())

        if lines is None:
            lines = [(occurrence,) for occurrence in fragments]
        else:
            lines = [tuple(line) for line in lines]
            seen: set[int] = set()
            for line in lines:
                for occurrence in line:
                    if occurrence not in fragments:
                        raise ValueError(f'unknown occurrence id: {occurrence!r}')
                    if occurrence in seen:
                        raise ValueError(f'occurrence listed more than once: {occurrence!r}')
                    seen.add(occurrence)
            if seen != set(fragments):
                missing = sorted(set(fragments) - seen)
                raise ValueError(f'occurrences not assigned to a line: {missing!r}')

        prerequisites = {occurrence: set() for occurrence in fragments}
        constraints: list[OrderConflict] = []
        for line_index, line in enumerate(lines):
            for earlier, later in zip(line, line[1:]):
                prerequisites[later].add(earlier)
                constraints.append(OrderConflict(earlier, later, f'line {line_index}'))
        for earlier, later in before:
            if earlier not in fragments or later not in fragments:
                raise ValueError(f'unknown occurrence in before constraint: {(earlier, later)!r}')
            prerequisites[later].add(earlier)
            constraints.append(OrderConflict(earlier, later, 'before'))
        if first is not None:
            if first not in fragments:
                raise ValueError(f'unknown occurrence in first constraint: {first!r}')
            for occurrence in sorted(fragments):
                if occurrence != first:
                    prerequisites[occurrence].add(first)
                    constraints.append(OrderConflict(first, occurrence, 'first'))

        conflicts = _find_conflicts(constraints)
        if conflicts:
            ordered_input = sorted(fragments.values(), key=lambda fragment: fragment.occurrence)
            return MergePlan(
                order=None,
                fragments=tuple(Fragment(f.occurrence, tuple(Run(c, n) for c, n in f.runs))
                                for f in ordered_input),
                fragment_sizes=tuple(fragment.standalone for fragment in ordered_input),
                compressed_size=None,
                distance=None,
                runs=(),
                conflicts=conflicts,
            )

        counts = tuple(len(line) for line in lines)
        grid = [dict() for _ in range(sum(counts) + 1)]
        grid[0][((0,) * len(lines), None)] = {0: (0, ())}

        for placed_total in range(sum(counts)):
            for (positions, open_char), frontier in grid[placed_total].items():
                placed = set()
                for line_index, position in enumerate(positions):
                    placed.update(lines[line_index][:position])
                candidates = []
                for line_index, line in enumerate(lines):
                    if positions[line_index] == len(line):
                        continue
                    occurrence = line[positions[line_index]]
                    if prerequisites[occurrence] <= placed:
                        candidates.append((line_index, fragments[occurrence]))
                for line_index, fragment in candidates:
                    for open_len, (cost, sequence) in frontier.items():
                        if not fragment.runs:
                            new_cost, new_len, new_char = cost, open_len, open_char
                        else:
                            joining = open_char == fragment.first_char
                            if joining:
                                new_cost = cost + fragment.rest
                                new_cost += self._run_size(open_len + fragment.first_len)
                                new_cost -= self._run_size(open_len)
                            else:
                                new_cost = cost + fragment.standalone
                            if fragment.single:
                                new_len = open_len + fragment.first_len if joining else fragment.first_len
                            else:
                                new_len = fragment.last_len
                            new_char = fragment.last_char
                        new_positions = list(positions)
                        new_positions[line_index] += 1
                        new_sequence = sequence + (fragment.occurrence,)
                        target = grid[placed_total + 1].setdefault(
                            (tuple(new_positions), new_char), {})
                        current = target.get(new_len)
                        if current is None or (new_cost, new_sequence) < current:
                            target[new_len] = (new_cost, new_sequence)

        best = None
        for frontier in grid[-1].values():
            for candidate in frontier.values():
                if best is None or candidate < best:
                    best = candidate
        if best is None:
            return None

        compressed_size, order = best
        ordered = tuple(fragments[occurrence] for occurrence in order)
        fragment_sizes = tuple(fragment.standalone for fragment in ordered)
        max_size = max(fragment_sizes)
        distance = 0.0
        if max_size:
            distance = (compressed_size - min(fragment_sizes) * (len(ordered) - 1)) / max_size
        return MergePlan(
            order=order,
            fragments=tuple(Fragment(f.occurrence, tuple(Run(c, n) for c, n in f.runs)) for f in ordered),
            fragment_sizes=fragment_sizes,
            compressed_size=compressed_size,
            distance=distance,
            runs=_merged_runs(ordered),
            conflicts=(),
        )


class _Fragment:
    __slots__ = (
        'occurrence', 'runs', 'sizes', 'standalone',
        'first_char', 'first_len', 'last_char', 'last_len', 'single', 'rest',
    )

    def __init__(self, occurrence: int, runs: tuple[tuple[str, int], ...]) -> None:
        self.occurrence = occurrence
        self.runs = runs
        self.sizes = tuple(RLENCD._run_size(count) for _, count in runs)
        self.standalone = sum(self.sizes)
        if runs:
            self.first_char, self.first_len = runs[0]
            self.last_char, self.last_len = runs[-1]
            self.single = len(runs) == 1
        else:
            self.first_char = self.last_char = None
            self.first_len = self.last_len = 0
            self.single = False
        self.rest = self.standalone - (RLENCD._run_size(self.first_len) if runs else 0)


def _find_conflicts(constraints: list[OrderConflict]) -> tuple[OrderConflict, ...]:
    adjacency: dict[int, list[int]] = {}
    for constraint in constraints:
        adjacency.setdefault(constraint.earlier, []).append(constraint.later)
    conflicts: list[OrderConflict] = []
    seen: set[tuple[int, int]] = set()
    for constraint in constraints:
        if (constraint.earlier, constraint.later) in seen:
            continue
        stack = [constraint.later]
        visited: set[int] = set()
        while stack:
            node = stack.pop()
            if node == constraint.earlier:
                seen.add((constraint.earlier, constraint.later))
                conflicts.append(constraint)
                break
            if node in visited:
                continue
            visited.add(node)
            stack.extend(adjacency.get(node, ()))
    return tuple(sorted(conflicts, key=lambda conflict: (conflict.earlier, conflict.later)))


def _merged_runs(ordered: tuple[_Fragment, ...]) -> tuple[MergedRun, ...]:
    runs: list[MergedRun] = []
    for fragment in ordered:
        for char, count in fragment.runs:
            if runs and runs[-1].char == char:
                previous = runs[-1]
                runs[-1] = MergedRun(char, previous.count + count, previous.fragments + (fragment.occurrence,))
            else:
                runs.append(MergedRun(char, count, (fragment.occurrence,)))
    return tuple(runs)


@dataclass(frozen=True)
class Run:
    """One maximal run of a single ASCII character."""

    char: str
    count: int


@dataclass(frozen=True)
class Fragment:
    """An original occurrence: an id plus its ordered runs."""

    occurrence: int
    runs: tuple[Run, ...]


@dataclass(frozen=True)
class MergedRun:
    """A run of the merged text and the occurrence ids that crossed it."""

    char: str
    count: int
    fragments: tuple[int, ...]


@dataclass(frozen=True)
class OrderConflict:
    """An ordering request that contradicts another one."""

    earlier: int
    later: int
    reason: str


@dataclass(frozen=True)
class MergePlan:
    """A cheapest legal merge, with compact sizes and run provenance.

    When constraints contradict each other, ``order``, ``compressed_size`` and
    ``distance`` are ``None`` and ``conflicts`` lists the offending requests.
    """

    order: tuple[int, ...] | None
    fragments: tuple[Fragment, ...]
    fragment_sizes: tuple[int, ...]
    compressed_size: int | None
    distance: float | None
    runs: tuple[MergedRun, ...]
    conflicts: tuple[OrderConflict, ...]


class BWTRLENCD(RLENCD):
    """
    https://en.wikipedia.org/wiki/Burrows%E2%80%93Wheeler_transform
    https://en.wikipedia.org/wiki/Run-length_encoding
    """

    def __init__(self, terminator: str = '\0') -> None:
        self.terminator: Any = terminator

    def _compress(self, data: str) -> str:
        if not data:
            data = self.terminator
        elif self.terminator not in data:
            data += self.terminator
            modified = sorted(data[i:] + data[:i] for i in range(len(data)))
            empty = type(data)()
            data = empty.join(subdata[-1] for subdata in modified)
        return super()._compress(data)


# -- NORMAL COMPRESSORS -- #


class SqrtNCD(_NCDBase):
    """Square Root based NCD

    Size of compressed data equals to sum of square roots of counts of every
    element in the input sequence.
    """

    def __init__(self, qval: int = 1) -> None:
        self.qval = qval

    def _compress(self, data: Sequence[T]) -> dict[T, float]:
        return {element: math.sqrt(count) for element, count in Counter(data).items()}

    def _get_size(self, data: Sequence) -> float:
        return sum(self._compress(data).values())


class EntropyNCD(_NCDBase):
    """Entropy based NCD

    Get Entropy of input sequence as a size of compressed data.

    https://en.wikipedia.org/wiki/Entropy_(information_theory)
    https://en.wikipedia.org/wiki/Entropy_encoding
    """

    def __init__(self, qval: int = 1, coef: int = 1, base: int = 2) -> None:
        self.qval = qval
        self.coef = coef
        self.base = base

    def _compress(self, data: Sequence) -> float:
        total_count = len(data)
        entropy = 0.0
        for element_count in Counter(data).values():
            p = element_count / total_count
            entropy -= p * math.log(p, self.base)
        assert entropy >= 0
        return entropy

        # # redundancy:
        # unique_count = len(counter)
        # absolute_entropy = math.log(unique_count, 2) / unique_count
        # return absolute_entropy - entropy / unique_count

    def _get_size(self, data: Sequence) -> float:
        return self.coef + self._compress(data)


# -- BINARY COMPRESSORS -- #


class BZ2NCD(_BinaryNCDBase):
    """
    https://en.wikipedia.org/wiki/Bzip2
    """

    def _compress(self, data: str | bytes) -> bytes:
        return codecs.encode(data, 'bz2_codec')[15:]


class LZMANCD(_BinaryNCDBase):
    """
    https://en.wikipedia.org/wiki/LZMA
    """

    def _compress(self, data: bytes) -> bytes:
        if not lzma:
            raise ImportError('Please, install the PylibLZMA module')
        return lzma.compress(data)[14:]


class ZLIBNCD(_BinaryNCDBase):
    """
    https://en.wikipedia.org/wiki/Zlib
    """

    def _compress(self, data: str | bytes) -> bytes:
        return codecs.encode(data, 'zlib_codec')[2:]


arith_ncd = ArithNCD()
bwtrle_ncd = BWTRLENCD()
bz2_ncd = BZ2NCD()
lzma_ncd = LZMANCD()
rle_ncd = RLENCD()
zlib_ncd = ZLIBNCD()
sqrt_ncd = SqrtNCD()
entropy_ncd = EntropyNCD()
