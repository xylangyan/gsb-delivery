"""
    ulid.reconcile
    ~~~~~~~~~~~~~~

    Cross-station reconciliation of ULID label printings.

    A *batch* compares the labels printed by two stations (甲 and 乙).  Every
    batch specification gives, for each of the 26 ULID print positions, the
    permitted ASCII glyph set, together with a half-open ``[lower, upper)``
    interval that is compared on the **raw original bytes** of the label.

    Membership in a batch window is decided on the original bytes before any
    Crockford alias canonicalization.  The existing
    :mod:`ulid.base32` decoder remains the sole authority for turning an
    accepted label into its real 128-bit ULID value, so glyphs such as
    ``0``/``O`` or ``1``/``I``/``L``/``l``/``i`` share one real number while
    a raw byte outside the determined ASCII boundary is excluded even when its
    aliased value would land inside the numeric window.

    The large-scroll counts are computed with fixed-state dynamic programs
    over the 26 positions rather than by enumerating the ``4 ** 24``
    printings or the ``2 ** 24`` shared real numbers, which keeps the working
    set far below the 128 MiB budget.
"""
from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import math
import sys
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

if __package__ in (None, ''):
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from ulid import base32
else:
    from . import base32

__all__ = [
    'POSITION_COUNT',
    'ReconcileError',
    'Sheet',
    'LookupResult',
    'Reconciliation',
    'decode_real',
    'digit_vector',
    'make_sheet',
    'count_admissible',
    'count_shared_real_numbers',
    'count_original_pairs',
    'is_admissible_label',
    'earliest_printing',
    'reconcile',
    'compare_sheets',
    'compare_batches',
    'reconcile_batches',
    'cross_check_stations',
    'ReconcileReport',
    'generate_report',
    'lookup',
    'short_jia_sheet',
    'short_yi_sheet',
    'short_yi_m_sheet',
    'long_jia_sheet',
    'long_yi_sheet',
    'long_excluded_sheet',
    'short_scroll',
    'short_alt_scroll',
    'long_scroll',
    'long_excluded_evidence',
    'build_report',
    'report_to_json',
    'main',
]

#: A ULID label always has 26 print positions.
POSITION_COUNT = 26

_CMP_LESS = -1
_CMP_EQUAL = 0
_CMP_GREATER = 1
_UNBOUND = 9

BytesLike = Union[str, bytes, bytearray]
Region = Tuple[int, int]


class ReconcileError(ValueError):
    """Raised when a batch/sheet specification is invalid."""


def _as_bytes(endpoint: BytesLike, name: str) -> bytes:
    if isinstance(endpoint, str):
        try:
            return endpoint.encode('ascii')
        except UnicodeEncodeError as exc:
            raise ReconcileError('{} must be ASCII: {!r}'.format(name, endpoint)) from exc
    return bytes(endpoint)


def _cmp(byte: int, bound_byte: int) -> int:
    if byte < bound_byte:
        return _CMP_LESS
    if byte > bound_byte:
        return _CMP_GREATER
    return _CMP_EQUAL


def _advance_status(status: int, bound_byte: Optional[int], byte: int) -> int:
    if status == _UNBOUND:
        return _UNBOUND
    if status != _CMP_EQUAL:
        return status
    if bound_byte is None:
        return _CMP_EQUAL
    return _cmp(byte, bound_byte)


@dataclasses.dataclass(frozen=True)
class Sheet:
    """
    One station's signed sheet (签单): a 26-position glyph table and an
    optional half-open raw-byte interval over a contiguous position region.

    :param name: Human-readable sheet/station name used in reports.
    :param alphabets: Exactly 26 tuples of ASCII byte values; entry ``i`` is
        the permitted glyph bytes at print position ``i``.
    :param lower: Inclusive raw-byte lower endpoint of the interval.
    :param upper: Exclusive raw-byte upper endpoint of the interval.
    :param region_start: First position covered by the interval (inclusive).
    :param region_end: Last position covered by the interval (exclusive).
    """

    name: str
    alphabets: Tuple[Tuple[int, ...], ...]
    lower: Optional[bytes] = None
    upper: Optional[bytes] = None
    region_start: int = 0
    region_end: int = POSITION_COUNT
    declared_table: Optional[Tuple[str, ...]] = None

    def __post_init__(self) -> None:
        if len(self.alphabets) != POSITION_COUNT:
            raise ReconcileError(
                'Sheet {!r} needs {} position alphabets, got {}'.format(
                    self.name, POSITION_COUNT, len(self.alphabets)))
        for position, alphabet in enumerate(self.alphabets):
            if not alphabet:
                raise ReconcileError('Sheet {!r} position {} has no glyphs'.format(self.name, position))
            for byte in alphabet:
                if not 0 <= byte <= 127:
                    raise ReconcileError(
                        'Sheet {!r} position {} has non-ASCII byte {!r}'.format(
                            self.name, position, byte))
                if base32.DECODING[byte] > 31:
                    raise ReconcileError(
                        'Sheet {!r} position {} glyph {!r} is not accepted by the '
                        'existing ULID decoder'.format(self.name, position, chr(byte)))
        if not 0 <= self.region_start < self.region_end <= POSITION_COUNT:
            raise ReconcileError('Sheet {!r} has invalid region {}'.format(
                self.name, (self.region_start, self.region_end)))
        region_length = self.region_end - self.region_start
        for bound_name, bound in (('lower', self.lower), ('upper', self.upper)):
            if bound is not None and len(bound) != region_length:
                raise ReconcileError(
                    'Sheet {!r} {} endpoint length {} does not match region length {}'.format(
                        self.name, bound_name, len(bound), region_length))
        if self.lower is not None and self.upper is not None and self.lower >= self.upper:
            raise ReconcileError('Sheet {!r} interval is empty or reversed'.format(self.name))
        if any(base32.DECODING[byte] > 7 for byte in self.alphabets[0]):
            raise ReconcileError(
                'Sheet {!r} first position glyph decodes above 7 and would overflow ULID'.format(
                    self.name))

    @property
    def region(self) -> Region:
        return self.region_start, self.region_end

    @property
    def table(self) -> Tuple[str, ...]:
        """The 26 permitted-glyph strings in ascending raw-byte order."""
        return tuple(''.join(chr(byte) for byte in alphabet) for alphabet in self.alphabets)

    @property
    def declared(self) -> Tuple[str, ...]:
        """The 26 glyph strings exactly as supplied in the batch specification."""
        return self.declared_table if self.declared_table is not None else self.table

    def initial_state(self) -> Tuple[int, int]:
        return (
            _CMP_EQUAL if self.lower is not None else _UNBOUND,
            _CMP_EQUAL if self.upper is not None else _UNBOUND,
        )

    def advance(self, state: Tuple[int, int], position: int, byte: int) -> Tuple[int, int]:
        lower_status, upper_status = state
        if self.region_start <= position < self.region_end:
            offset = position - self.region_start
            lower_byte = self.lower[offset] if self.lower is not None else None
            upper_byte = self.upper[offset] if self.upper is not None else None
            lower_status = _advance_status(lower_status, lower_byte, byte)
            upper_status = _advance_status(upper_status, upper_byte, byte)
        return lower_status, upper_status

    def accepted(self, state: Tuple[int, int]) -> bool:
        lower_status, upper_status = state
        lower_ok = self.lower is None or lower_status in (_CMP_EQUAL, _CMP_GREATER)
        upper_ok = self.upper is None or upper_status == _CMP_LESS
        return lower_ok and upper_ok

    def digit_classes(self, position: int) -> Dict[int, Tuple[int, ...]]:
        """Map each Crockford digit value at ``position`` to its glyph bytes."""
        classes: Dict[int, List[int]] = {}
        for byte in self.alphabets[position]:
            digit = base32.DECODING[byte]
            classes.setdefault(digit, []).append(byte)
        return {digit: tuple(sorted(bytes_)) for digit, bytes_ in classes.items()}

    def with_range(self, lower: Optional[BytesLike], upper: Optional[BytesLike],
                   region: Optional[Region] = None, name: Optional[str] = None) -> 'Sheet':
        """Return a copy of this sheet's glyph table under another interval."""
        start, end = region if region is not None else self.region
        return make_sheet(
            name=name or self.name,
            table=self.table,
            lower=lower,
            upper=upper,
            region=(start, end),
        )


def make_sheet(name: str, table: Sequence[str], lower: BytesLike = None,
               upper: BytesLike = None, region: Region = None) -> Sheet:
    """
    Build a :class:`Sheet` from the prompt-style specification.

    :param table: 26 strings; each string lists the permitted ASCII glyphs at
        that print position (a one-character string is a fixed position).
    :param lower: Inclusive interval endpoint over ``region`` (ASCII str/bytes).
    :param upper: Exclusive interval endpoint over ``region``.
    :param region: ``(start, end)`` positions covered by the interval.  When
        omitted and an endpoint is 26 bytes long the whole label is covered;
        otherwise the region defaults to the final position (the tail slot).
    """
    if len(table) != POSITION_COUNT:
        raise ReconcileError('glyph table must have 26 entries, got {}'.format(len(table)))
    alphabets = tuple(
        tuple(sorted({ord(char) for char in slot}))
        for slot in table
    )
    lower_bytes = _as_bytes(lower, 'lower') if lower is not None else None
    upper_bytes = _as_bytes(upper, 'upper') if upper is not None else None
    if region is None:
        if lower_bytes is not None and len(lower_bytes) == POSITION_COUNT:
            region = (0, POSITION_COUNT)
        elif upper_bytes is not None and len(upper_bytes) == POSITION_COUNT:
            region = (0, POSITION_COUNT)
        else:
            region = (POSITION_COUNT - 1, POSITION_COUNT)
    start, end = region
    return Sheet(
        name=name,
        alphabets=alphabets,
        lower=lower_bytes,
        upper=upper_bytes,
        region_start=start,
        region_end=end,
        declared_table=tuple(table),
    )


def decode_real(label: str) -> int:
    """Decode a 26-character label with the existing library into its real ULID integer."""
    return int.from_bytes(base32.decode_ulid(label), byteorder='big')


def digit_vector(real: int) -> Tuple[int, ...]:
    """Return the canonical 26 Crockford digit values of a real ULID integer."""
    canonical = base32.encode_ulid(int(real).to_bytes(16, byteorder='big'))
    return tuple(base32.DECODING[ord(char)] for char in canonical)


def is_admissible_label(sheet: Sheet, label: str) -> bool:
    """Return whether ``label`` uses the sheet glyphs and lies in its raw-byte interval."""
    if len(label) != POSITION_COUNT:
        return False
    try:
        raw = label.encode('ascii')
    except UnicodeEncodeError:
        return False
    state = sheet.initial_state()
    for position, byte in enumerate(raw):
        if byte not in sheet.alphabets[position]:
            return False
        state = sheet.advance(state, position, byte)
    return sheet.accepted(state)


def count_admissible(sheet: Sheet) -> int:
    """Count every original printing admitted by a sheet (big-int exact)."""
    dp: Dict[Tuple[int, int], int] = {sheet.initial_state(): 1}
    for position in range(POSITION_COUNT):
        next_dp: Dict[Tuple[int, int], int] = {}
        for state, ways in dp.items():
            for byte in sheet.alphabets[position]:
                next_state = sheet.advance(state, position, byte)
                next_dp[next_state] = next_dp.get(next_state, 0) + ways
        dp = next_dp
    return sum(ways for state, ways in dp.items() if sheet.accepted(state))


def _digit_transitions(sheet: Sheet, position: int, state: Tuple[int, int],
                       glyph_bytes: Tuple[int, ...]) -> Dict[Tuple[int, int], int]:
    transitions: Dict[Tuple[int, int], int] = {}
    for byte in glyph_bytes:
        next_state = sheet.advance(state, position, byte)
        transitions[next_state] = transitions.get(next_state, 0) + 1
    return transitions


def count_original_pairs(left: Sheet, right: Sheet) -> int:
    """
    Count ``(left printing, right printing)`` pairs sharing a real number.

    A synchronized position DP chooses the common Crockford digit at every
    position and multiplies the per-side alias-glyph and interval choices.
    The state space is the small raw-byte interval automaton, so no label or
    real-value enumeration is required.
    """
    dp: Dict[Tuple[Tuple[int, int], Tuple[int, int]], int] = {
        (left.initial_state(), right.initial_state()): 1
    }
    for position in range(POSITION_COUNT):
        left_classes = left.digit_classes(position)
        right_classes = right.digit_classes(position)
        common_digits = sorted(set(left_classes) & set(right_classes))
        next_dp: Dict[Tuple[Tuple[int, int], Tuple[int, int]], int] = {}
        for (left_state, right_state), weight in dp.items():
            for digit in common_digits:
                left_transitions = _digit_transitions(
                    left, position, left_state, left_classes[digit])
                right_transitions = _digit_transitions(
                    right, position, right_state, right_classes[digit])
                for next_left, left_choices in left_transitions.items():
                    for next_right, right_choices in right_transitions.items():
                        key = (next_left, next_right)
                        contribution = weight * left_choices * right_choices
                        next_dp[key] = next_dp.get(key, 0) + contribution
        dp = next_dp
    return sum(
        weight
        for (left_state, right_state), weight in dp.items()
        if left.accepted(left_state) and right.accepted(right_state)
    )


def count_shared_real_numbers(left: Sheet, right: Sheet) -> int:
    """
    Count distinct real ULID values attainable by both sheets.

    This is a Boolean variant of :func:`count_original_pairs`: for each common
    digit prefix it tracks the set of interval-automaton states reachable by
    some glyph assignment, counting each digit vector (and therefore each real
    number) exactly once.
    """
    initial_left = frozenset((left.initial_state(),))
    initial_right = frozenset((right.initial_state(),))
    dp: Dict[Tuple[frozenset, frozenset], int] = {
        (initial_left, initial_right): 1
    }
    for position in range(POSITION_COUNT):
        left_classes = left.digit_classes(position)
        right_classes = right.digit_classes(position)
        common_digits = sorted(set(left_classes) & set(right_classes))
        next_dp: Dict[Tuple[frozenset, frozenset], int] = {}
        for (left_states, right_states), prefix_count in dp.items():
            for digit in common_digits:
                next_left_states = set()
                for state in left_states:
                    for byte in left_classes[digit]:
                        next_left_states.add(left.advance(state, position, byte))
                next_right_states = set()
                for state in right_states:
                    for byte in right_classes[digit]:
                        next_right_states.add(right.advance(state, position, byte))
                key = (frozenset(next_left_states), frozenset(next_right_states))
                next_dp[key] = next_dp.get(key, 0) + prefix_count
        dp = next_dp
    return sum(
        prefix_count
        for (left_states, right_states), prefix_count in dp.items()
        if any(left.accepted(state) for state in left_states)
        and any(right.accepted(state) for state in right_states)
    )


def earliest_printing(sheet: Sheet, real: int) -> Optional[str]:
    """
    Return the byte-order-earliest admissible original printing of ``real``.

    The target real fixes the 26 Crockford digit values via the library's
    canonical encoder; at every position the smallest ASCII glyph in the
    sheet's permitted alias class is chosen greedily, with a memoized
    interval-completion feasibility check.
    """
    digits = digit_vector(real)
    return _earliest_for_digits(sheet, digits)


def _earliest_for_digits(sheet: Sheet, digits: Sequence[int]) -> Optional[str]:
    @lru_cache(maxsize=None)
    def feasible(position: int, state: Tuple[int, int]) -> bool:
        if position == POSITION_COUNT:
            return sheet.accepted(state)
        classes = sheet.digit_classes(position)
        glyph_bytes = classes.get(digits[position])
        if not glyph_bytes:
            return False
        for byte in glyph_bytes:
            if feasible(position + 1, sheet.advance(state, position, byte)):
                return True
        return False

    initial_state = sheet.initial_state()
    if not feasible(0, initial_state):
        return None

    chosen: List[str] = []
    state = initial_state
    for position in range(POSITION_COUNT):
        glyph_bytes = sheet.digit_classes(position).get(digits[position])
        if not glyph_bytes:
            return None
        for byte in glyph_bytes:
            next_state = sheet.advance(state, position, byte)
            if feasible(position + 1, next_state):
                chosen.append(chr(byte))
                state = next_state
                break
        else:
            return None
    return ''.join(chosen)


def _enumerate_index(sheet: Sheet, limit: int) -> Dict[int, List[str]]:
    product_size = math.prod(len(alphabet) for alphabet in sheet.alphabets)
    if product_size > limit:
        raise ReconcileError(
            'Sheet {!r} Cartesian product has {} printings, above enumeration limit {}'.format(
                sheet.name, product_size, limit))
    index: Dict[int, List[str]] = {}
    for combo in itertools.product(*sheet.alphabets):
        label = ''.join(chr(byte) for byte in combo)
        if not is_admissible_label(sheet, label):
            continue
        real = decode_real(label)
        index.setdefault(real, []).append(label)
    for printings in index.values():
        printings.sort()
    return index


@dataclasses.dataclass(frozen=True)
class LookupResult:
    """Result of looking up one specified actual tail/label across both sheets."""

    query: str
    query_kind: str
    real: int
    left_first: Optional[str]
    right_first: Optional[str]
    left_first_region: Optional[str]
    right_first_region: Optional[str]
    left_query_admissible: bool
    right_query_admissible: bool


@dataclasses.dataclass
class Reconciliation:
    """The computed comparison of two station sheets."""

    left: Sheet
    right: Sheet
    shared_real_count: int
    original_pair_count: int
    left_printing_count: int
    right_printing_count: int
    strategy: str
    left_index: Optional[Dict[int, List[str]]] = None
    right_index: Optional[Dict[int, List[str]]] = None

    def shared_reals(self) -> List[int]:
        """Sorted shared real numbers; only materialized for enumerated batches."""
        if self.left_index is None or self.right_index is None:
            raise ReconcileError(
                'Shared real list is not materialized for the combinatorial strategy; '
                'use earliest_pair(real) for a targeted lookup')
        return sorted(set(self.left_index) & set(self.right_index))

    def earliest_pair(self, real: int) -> Tuple[Optional[str], Optional[str]]:
        """Byte-order-earliest printing of ``real`` on each side."""
        return earliest_printing(self.left, real), earliest_printing(self.right, real)

    def lookup(self, query: Union[str, bytes], region: Region = None) -> LookupResult:
        """
        Resolve a specified actual tail or full label to each side's first printing.

        A 26-character query is treated as a complete original label.  Otherwise
        the query is the substring over the batch interval region (the tail):
        the fixed positions are filled from the sheets' singleton glyph tables.
        """
        if isinstance(query, bytes):
            query_text = query.decode('ascii')
        else:
            query_text = query
        if not isinstance(query_text, str) or not query_text:
            raise ReconcileError('lookup query must be a non-empty ASCII string')

        query_region = region or self.left.region
        start, end = query_region
        region_length = end - start

        if len(query_text) == POSITION_COUNT:
            full_label = query_text
            query_kind = 'label'
        elif len(query_text) == region_length:
            characters: List[str] = ['?'] * POSITION_COUNT
            for position in range(POSITION_COUNT):
                if start <= position < end:
                    characters[position] = query_text[position - start]
                else:
                    alphabet = self.left.alphabets[position]
                    if len(alphabet) != 1:
                        raise ReconcileError(
                            'Cannot fill fixed position {} for tail query; provide a full 26-char label'.format(
                                position))
                    characters[position] = chr(alphabet[0])
            full_label = ''.join(characters)
            query_kind = 'tail'
        else:
            raise ReconcileError(
                'lookup query length {} is neither 26 (full label) nor {} (region tail)'.format(
                    len(query_text), region_length))

        real = decode_real(full_label)
        left_first, right_first = self.earliest_pair(real)
        return LookupResult(
            query=full_label,
            query_kind=query_kind,
            real=real,
            left_first=left_first,
            right_first=right_first,
            left_first_region=_region_slice(left_first, query_region),
            right_first_region=_region_slice(right_first, query_region),
            left_query_admissible=is_admissible_label(self.left, full_label),
            right_query_admissible=is_admissible_label(self.right, full_label),
        )

    def detail_for_reals(self, reals: Sequence[int]) -> List[Dict[str, Any]]:
        """Build report rows for explicitly requested shared real numbers."""
        rows = []
        for real in reals:
            left_first, right_first = self.earliest_pair(real)
            left_prints = self.left_index.get(real) if self.left_index else None
            right_prints = self.right_index.get(real) if self.right_index else None
            rows.append({
                'real': real,
                'left_first': left_first,
                'right_first': right_first,
                'left_printing_count': len(left_prints) if left_prints is not None else None,
                'right_printing_count': len(right_prints) if right_prints is not None else None,
                'pair_count': (
                    len(left_prints) * len(right_prints)
                    if left_prints is not None and right_prints is not None else None
                ),
            })
        return rows


def _region_slice(label: Optional[str], region: Region) -> Optional[str]:
    if label is None:
        return None
    start, end = region
    return label[start:end]


def reconcile(left: Sheet, right: Sheet, enumerate_limit: int = 200_000) -> Reconciliation:
    """
    Reconcile two station sheets.

    Small Cartesian products are enumerated exactly (which also materializes
    every shared real and its sorted printings).  Large products use the
    memory-bounded position DPs for the aggregate counts and answer targeted
    lookups with :meth:`Reconciliation.lookup`.
    """
    left_total = count_admissible(left)
    right_total = count_admissible(right)
    left_product = math.prod(len(alphabet) for alphabet in left.alphabets)
    right_product = math.prod(len(alphabet) for alphabet in right.alphabets)

    if max(left_product, right_product) <= enumerate_limit:
        left_index = _enumerate_index(left, enumerate_limit)
        right_index = _enumerate_index(right, enumerate_limit)
        shared = set(left_index) & set(right_index)
        shared_count = len(shared)
        pair_count = sum(len(left_index[real]) * len(right_index[real]) for real in shared)
        strategy = 'enumeration'
    else:
        left_index = None
        right_index = None
        shared_count = count_shared_real_numbers(left, right)
        pair_count = count_original_pairs(left, right)
        strategy = 'position-dp'

    return Reconciliation(
        left=left,
        right=right,
        shared_real_count=shared_count,
        original_pair_count=pair_count,
        left_printing_count=left_total,
        right_printing_count=right_total,
        strategy=strategy,
        left_index=left_index,
        right_index=right_index,
    )


def lookup(batch: Reconciliation, query: Union[str, bytes], region: Region = None) -> LookupResult:
    """Module-level convenience wrapper for :meth:`Reconciliation.lookup`."""
    return batch.lookup(query, region)


# Common operation aliases for callers that describe the same workflow with
# different vocabulary (compare / cross-check / reconcile batches).
compare_sheets = reconcile
compare_batches = reconcile
reconcile_batches = reconcile
cross_check_stations = reconcile
ReconcileReport = Reconciliation


# ---------------------------------------------------------------------------
# Canonical scenarios from the GSB1109-PERSONAL-62511 brief
# ---------------------------------------------------------------------------

def short_jia_sheet() -> Sheet:
    """短卷甲站：前 25 位固定 0，尾字 0,1,I,O，尾范围 [0,P)。"""
    return make_sheet(
        '甲-短卷',
        ['0'] * 25 + ['01IO'],
        lower='0',
        upper='P',
        region=(25, 26),
    )


def short_yi_sheet() -> Sheet:
    """短卷乙站：前 25 位固定 0，尾字 0,1,L,o，尾范围 [1,p)。"""
    return make_sheet(
        '乙-短卷',
        ['0'] * 25 + ['01Lo'],
        lower='1',
        upper='p',
        region=(25, 26),
    )


def short_yi_m_sheet() -> Sheet:
    """乙站另一份签单：同字表，右界为 M，尾范围 [1,M)。"""
    return make_sheet(
        '乙-短卷-右界M',
        ['0'] * 25 + ['01Lo'],
        lower='1',
        upper='M',
        region=(25, 26),
    )


def long_jia_sheet() -> Sheet:
    """长卷甲站：前缀 01 固定，后 24 位每位可印 0,O,1,I，边界覆盖全部合法原字串。"""
    return make_sheet(
        '甲-长卷',
        ['0', '1'] + ['0O1I'] * 24,
        lower='0' * 24,
        upper='P' * 24,
        region=(2, 26),
    )


def long_yi_sheet() -> Sheet:
    """长卷乙站：与甲站相同的前缀、字表与覆盖边界。"""
    return make_sheet(
        '乙-长卷',
        ['0', '1'] + ['0O1I'] * 24,
        lower='0' * 24,
        upper='P' * 24,
        region=(2, 26),
    )


def long_excluded_sheet() -> Sheet:
    """
    另一张长卷：前缀仍为 01，24 个变动位只使用高 ASCII 别名 i/l/o
    （分别映到 1/1/0），其全部原字串都在已确定的长卷 ASCII 右界 ``P*24``
    之外，却仍映到窗内的同一批实号。
    """
    return make_sheet(
        '乙-另一份长卷-界外',
        ['0', '1'] + ['ilo'] * 24,
        lower='P' * 24,
        upper='z' * 24,
        region=(2, 26),
    )


def short_scroll() -> Reconciliation:
    return reconcile(short_jia_sheet(), short_yi_sheet())


def short_alt_scroll() -> Reconciliation:
    return reconcile(short_jia_sheet(), short_yi_m_sheet())


def long_scroll() -> Reconciliation:
    return reconcile(long_jia_sheet(), long_yi_sheet())


def long_excluded_evidence() -> Dict[str, Any]:
    """
    Quantify why the extra long scroll is excluded by the determined right
    boundary even though its aliased real numbers overlap the long window.
    """
    main = long_jia_sheet()
    extra = long_excluded_sheet()
    under_main_window = extra.with_range(main.lower, main.upper, main.region, name=extra.name)
    admitted_under_window = count_admissible(under_main_window)
    extra_own = count_admissible(extra)
    overlap_reconciliation = reconcile(main, extra)
    first_varied_position = main.region_start
    main_right_byte = main.upper[0]
    extra_min_byte = min(extra.alphabets[first_varied_position])
    extra_max_byte = max(extra.alphabets[first_varied_position])
    return {
        'determined_window': {
            'region': list(main.region),
            'lower_ascii': main.lower.decode('ascii'),
            'upper_ascii': main.upper.decode('ascii'),
            'lower_hex': main.lower.hex(),
            'upper_hex': main.upper.hex(),
        },
        'excluded_sheet': {
            'name': extra.name,
            'alphabet_table': list(extra.table),
            'declared_alphabet_table': list(extra.declared),
            'own_range': {
                'lower_ascii': extra.lower.decode('ascii'),
                'upper_ascii': extra.upper.decode('ascii'),
            },
            'admissible_printing_count_under_own_range': extra_own,
            'admissible_printing_count_under_determined_window': admitted_under_window,
            'first_varied_position': first_varied_position,
            'main_right_boundary_byte': main_right_byte,
            'excluded_glyph_byte_range': [extra_min_byte, extra_max_byte],
            'raw_strings_beyond_right_bound': extra_min_byte >= main_right_byte,
            'alias_real_overlap_with_main_shared_set': (
                count_shared_real_numbers(main, extra) == 2 ** 24
            ),
            'pair_count_when_naively_reconciled_by_own_range':
                overlap_reconciliation.original_pair_count,
            'counted_in_long_batch': False,
        },
    }


def _sheet_report(sheet: Sheet, reconciliation: Reconciliation, side: str) -> Dict[str, Any]:
    count = (reconciliation.left_printing_count if side == 'left'
             else reconciliation.right_printing_count)
    return {
        'name': sheet.name,
        'alphabet_table': list(sheet.table),
        'declared_alphabet_table': list(sheet.declared),
        'region': list(sheet.region),
        'range': {
            'lower_ascii': sheet.lower.decode('ascii') if sheet.lower is not None else None,
            'upper_ascii': sheet.upper.decode('ascii') if sheet.upper is not None else None,
            'lower_hex': sheet.lower.hex() if sheet.lower is not None else None,
            'upper_hex': sheet.upper.hex() if sheet.upper is not None else None,
            'comparison': 'raw ASCII bytes, half-open [lower, upper)',
        },
        'admissible_original_printing_count': count,
        'decoder': 'ulid.base32 (Crockford aliases accepted by the existing library)',
    }


def build_report(specified_long_tail: str = '0O1I' * 6) -> Dict[str, Any]:
    """
    Build the full bounded evidence report for every brief scenario.

    All headline numbers are computed from the specifications by the engine;
    the only parameter is one specified actual long tail used for the
    same first-print lookup offered for the short scroll.
    """
    short = short_scroll()
    short_alt = short_alt_scroll()
    long_batch = long_scroll()
    excluded = long_excluded_evidence()

    short_rows = short.detail_for_reals(short.shared_reals())
    short_alt_rows = short_alt.detail_for_reals(short_alt.shared_reals())

    long_lookup = long_batch.lookup(specified_long_tail)

    return {
        'task': 'GSB1109-PERSONAL-62511',
        'report_contract': 'ulid-reconciliation-report/v1',
        'summary': {
            'short_shared_real_count': short.shared_real_count,
            'short_original_pair_count': short.original_pair_count,
            'short_alt_m_shared_real_count': short_alt.shared_real_count,
            'short_alt_m_original_pair_count': short_alt.original_pair_count,
            'long_shared_real_count': long_batch.shared_real_count,
            'long_original_pair_count': long_batch.original_pair_count,
            'long_lookup_real': long_lookup.real,
        },
        'scenarios': {
            'short': {
                'title': '短卷：甲尾 [0,P) × 乙尾 [1,p)',
                'strategy': short.strategy,
                'left': _sheet_report(short.left, short, 'left'),
                'right': _sheet_report(short.right, short, 'right'),
                'shared_real_count': short.shared_real_count,
                'original_pair_count': short.original_pair_count,
                'shared_reals': short_rows,
            },
            'short_yi_right_bound_m': {
                'title': '短卷：乙另一份签单右界 M',
                'strategy': short_alt.strategy,
                'left': _sheet_report(short_alt.left, short_alt, 'left'),
                'right': _sheet_report(short_alt.right, short_alt, 'right'),
                'shared_real_count': short_alt.shared_real_count,
                'original_pair_count': short_alt.original_pair_count,
                'shared_reals': short_alt_rows,
                'yi_earliest_tail_for_remaining_real':
                    short_alt_rows[0]['right_first'][25:] if short_alt_rows else None,
            },
            'long': {
                'title': '长卷：双方前缀 01，后 24 位 {0,O,1,I}',
                'strategy': long_batch.strategy,
                'left': _sheet_report(long_batch.left, long_batch, 'left'),
                'right': _sheet_report(long_batch.right, long_batch, 'right'),
                'shared_real_count': long_batch.shared_real_count,
                'original_pair_count': long_batch.original_pair_count,
                'memory_bound': 'counts use 26-position fixed-state DPs; no 2**24 key table',
                'specified_tail_lookup': {
                    'query_tail': specified_long_tail,
                    'query_label': long_lookup.query,
                    'query_kind': long_lookup.query_kind,
                    'real': long_lookup.real,
                    'left_first_label': long_lookup.left_first,
                    'right_first_label': long_lookup.right_first,
                    'left_first_tail': long_lookup.left_first_region,
                    'right_first_tail': long_lookup.right_first_region,
                    'left_query_admissible': long_lookup.left_query_admissible,
                    'right_query_admissible': long_lookup.right_query_admissible,
                },
            },
            'long_excluded_scroll': excluded,
        },
    }


def report_to_json(report: Dict[str, Any], indent: Optional[int] = 2) -> str:
    return json.dumps(report, ensure_ascii=False, indent=indent, sort_keys=False)


generate_report = build_report


def _load_spec_report(path: str) -> Dict[str, Any]:
    with open(path, 'r', encoding='utf-8') as handle:
        spec = json.load(handle)
    sheets = [
        make_sheet(
            name=item['name'],
            table=item['table'],
            lower=item.get('lower'),
            upper=item.get('upper'),
            region=tuple(item['region']) if item.get('region') else None,
        )
        for item in spec['sheets']
    ]
    pairs = spec.get('pairs') or [(0, 1)]
    results = []
    for left_index, right_index in pairs:
        batch = reconcile(sheets[left_index], sheets[right_index])
        entry: Dict[str, Any] = {
            'left': sheets[left_index].name,
            'right': sheets[right_index].name,
            'strategy': batch.strategy,
            'left_admissible_count': batch.left_printing_count,
            'right_admissible_count': batch.right_printing_count,
            'shared_real_count': batch.shared_real_count,
            'original_pair_count': batch.original_pair_count,
        }
        if batch.left_index is not None:
            entry['shared_reals'] = batch.detail_for_reals(batch.shared_reals())
        results.append(entry)
    return {'spec': path, 'results': results}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m ulid.reconcile',
        description='Reconcile ULID label printings across two stations.',
    )
    subparsers = parser.add_subparsers(dest='command')

    demo = subparsers.add_parser('demo', help='Run all brief scenarios and emit the report.')
    demo.add_argument('--output', '-o', help='Write JSON report to this path instead of stdout.')
    demo.add_argument('--tail', default='0O1I' * 6, help='Specified long tail for the lookup.')

    run = subparsers.add_parser('run', help='Reconcile sheets from a JSON specification.')
    run.add_argument('spec', help='Path to a batch specification JSON file.')
    run.add_argument('--output', '-o', help='Write JSON result to this path instead of stdout.')

    lookup = subparsers.add_parser('lookup', help='Look up first prints for one tail/label.')
    lookup.add_argument('--scenario', choices=('short', 'long'), default='long')
    lookup.add_argument('--query', '-q', required=True, help='Actual tail or full 26-char label.')

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    command = args.command or 'demo'

    if command == 'demo':
        default_tail = '0O1I' * 6
        report = build_report(specified_long_tail=getattr(args, 'tail', default_tail))
        text = report_to_json(report)
        output_path = getattr(args, 'output', None)
        if output_path:
            with open(output_path, 'w', encoding='utf-8') as handle:
                handle.write(text + '\n')
        else:
            print(text)
        return 0

    if command == 'run':
        result = _load_spec_report(args.spec)
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            with open(args.output, 'w', encoding='utf-8') as handle:
                handle.write(text + '\n')
        else:
            print(text)
        return 0

    if command == 'lookup':
        batch = short_scroll() if args.scenario == 'short' else long_scroll()
        result = batch.lookup(args.query)
        print(json.dumps(dataclasses.asdict(result), ensure_ascii=False, indent=2))
        return 0

    parser.error('unknown command: {}'.format(command))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
