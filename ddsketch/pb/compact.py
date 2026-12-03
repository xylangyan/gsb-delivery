# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2020 Datadog, Inc.

"""Size-minimal DDSketch protobuf encoding with sparse/contiguous bin splitting.

The protobuf ``Store`` message allows bins to be encoded sparsely
(``binCounts``), contiguously (``contiguousBinCounts`` plus
``contiguousBinIndexOffset``), or conjointly: a bin present in both encodings
has its counts summed by readers that follow the protocol.

The frozen legacy reader in this repository (``StoreProto.from_proto``) only
consumes the contiguous encoding and silently ignores ``binCounts``. This
module builds the smallest possible serialized ``DDSketch`` message such that:

* a protocol-faithful reader reconstructs every input bin exactly, by summing
  the sparse and contiguous weights of each index;
* the frozen legacy reader, recomputing ranks from the weights it can actually
  see (contiguous weights plus the zero count), returns the signed-off bin for
  every authorized quantile;
* the serialized size does not exceed the granted byte budget.

An input bin of integer weight ``w`` may be split into two non-negative
integers: a contiguous part and a sparse part. Weight never moves between bin
indexes and values are never re-approximated. Only the given bins are
materialized: contiguous candidates are bounded by the byte budget, so buckets
separated by millions of empty indexes never cause a zero-filled allocation,
and a protobuf message is built only for the single winning candidate.
"""

import math
from dataclasses import dataclass
from typing import Dict
from typing import Optional
from typing import Tuple
from typing import TYPE_CHECKING

from ddsketch.pb.proto import DDSketchProto
from ddsketch.pb.proto import KeyMappingProto
from ddsketch.pb.proto import pb

if TYPE_CHECKING:
    from typing import List  # noqa: F401
    from typing import Sequence  # noqa: F401

    from ddsketch.mapping import KeyMapping  # noqa: F401


POSITIVE = 1
NEGATIVE = -1


class IncompatibleSignaturesError(ValueError):
    """No contiguous split can make the legacy reader honor every signature."""


class ByteBudgetExceededError(ValueError):
    """The signatures are satisfiable, but the smallest encoding is too large.

    Args:
        min_required_bytes: smallest serialized size satisfying all signatures,
            ignoring the granted budget.
        max_bytes: the granted maximum serialized size.
    """

    def __init__(self, min_required_bytes, max_bytes):
        super(ByteBudgetExceededError, self).__init__(
            "signatures require at least %d serialized bytes but the budget is %d"
            % (min_required_bytes, max_bytes)
        )
        self.min_required_bytes = min_required_bytes
        self.max_bytes = max_bytes


@dataclass(frozen=True)
class QuantileSignature:
    """One authorized legacy quantile reading.

    Args:
        quantile: the quantile, between 0 and 1 included.
        side: ``POSITIVE`` or ``NEGATIVE``.
        bin_index: the bin the legacy reader must return.
    """

    quantile: float
    side: int
    bin_index: int


@dataclass(frozen=True)
class BinDestination:
    """Where the weight of one input bin ends up in the serialized store."""

    side: int
    key: int
    total_weight: int
    contiguous_weight: int
    sparse_weight: int


@dataclass(frozen=True)
class SignatureCheck:
    """The legacy reader's verdict for one signed-off quantile."""

    quantile: float
    side: int
    expected_bin: int
    expected_value: float
    legacy_value: Optional[float]
    matches: bool


@dataclass(frozen=True)
class CompactedSketch:
    """The deliverable: one protobuf plus the full audit trail."""

    proto: pb.DDSketch
    serialized: bytes
    size_bytes: int
    byte_breakdown: Dict[str, int]
    destinations: Tuple[BinDestination, ...]
    signature_checks: Tuple[SignatureCheck, ...]

    def destination(self, side, key):
        # type: (int, int) -> BinDestination
        for candidate in self.destinations:
            if candidate.side == side and candidate.key == key:
                return candidate
        raise KeyError((side, key))


@dataclass(frozen=True)
class _Interval:
    """A candidate contiguous interval of one store."""

    lo: int
    hi: int
    inside: Tuple[int, ...]
    full_weight: int
    prefix_capacity: Dict[int, int]

    @property
    def length(self):
        return self.hi - self.lo + 1


@dataclass(frozen=True)
class _Assignment:
    """The chosen contiguous counts of one interval plus its exact cost.

    ``contiguous_counts`` is sparse: only data-bearing keys map to their
    contiguous weight. The packed zero slots are materialized solely when the
    winning in-budget protobuf is serialized.
    """

    interval: Optional[_Interval]
    contiguous_counts: Dict[int, int]
    sparse_bins: Dict[int, int]
    old_total: int
    store_cost: int
    split_bins: int


def _varint_size(value):
    # type: (int) -> int
    size = 1
    while value > 0x7F:
        value >>= 7
        size += 1
    return size


def _zigzag_sint32(value):
    # type: (int) -> int
    return (value << 1) ^ (value >> 31)


def _sparse_entry_cost(key):
    # type: (int) -> int
    """Serialized size of one ``binCounts`` map entry."""
    key_size = _varint_size(_zigzag_sint32(key))
    # Entry message: sint32 key (tag byte + varint) and double value
    # (tag byte + 8 bytes), wrapped with its own tag and length.
    entry_payload = 1 + key_size + 1 + 8
    return 1 + _varint_size(entry_payload) + entry_payload


def _contiguous_cost(lo, length):
    # type: (int, int) -> int
    """Serialized size of the contiguous fields of a Store."""
    packed_payload = 8 * length
    size = 1 + _varint_size(packed_payload) + packed_payload
    # A zero offset is the proto3 default and is omitted on the wire.
    if lo != 0:
        size += 1 + _varint_size(_zigzag_sint32(lo))
    return size


def _message_field_size(field_number, payload_size):
    # type: (int, int) -> int
    if payload_size == 0:
        return 0
    return 1 + _varint_size(payload_size) + payload_size


def _validate_bins(bins, name):
    # type: (Dict[int, int], str) -> Tuple[int, ...]
    for key, weight in bins.items():
        if isinstance(weight, bool) or not isinstance(weight, int) or weight < 0:
            raise ValueError(
                "%s bin %r must carry a non-negative integer weight, got %r"
                % (name, key, weight)
            )
    return tuple(sorted(key for key, weight in bins.items() if weight > 0))


def _enumerate_intervals(bins, signatures, side, max_doubles):
    # type: (Dict[int, int], Sequence[QuantileSignature], int, int) -> List[Optional[_Interval]]
    """All cost-relevant contiguous intervals for one store.

    An interval is fully described by its lowest and highest covered input
    bins: extending an endpoint past an input bin only adds paid zero slots.
    The empty interval (everything sparse) is included when the side carries
    no signature itself.
    """
    keys = _validate_bins(bins, "store")
    intervals = []  # type: List[Optional[_Interval]]
    if not any(signature.side == side for signature in signatures):
        intervals.append(None)

    for start in range(len(keys)):
        lo = keys[start]
        inside = []
        cumulative = 0
        prefix_capacity = {}  # type: Dict[int, int]
        for end in range(start, len(keys)):
            hi = keys[end]
            length = hi - lo + 1
            if max_doubles is not None and length > max_doubles:
                break
            inside.append(hi)
            cumulative += bins[hi]
            prefix_capacity[hi] = cumulative
            intervals.append(
                _Interval(
                    lo=lo,
                    hi=hi,
                    inside=tuple(inside),
                    full_weight=cumulative,
                    prefix_capacity=dict(prefix_capacity),
                )
            )
    return intervals


def _half_plane_lines(signatures, negative_interval, positive_interval, zero_count):
    # type: (Sequence[QuantileSignature], Optional[_Interval], Optional[_Interval], int) -> Optional[List[Tuple[float, float]]]
    """Real-valued edges of the feasibility polygon on (S, n).

    ``S`` is the legacy-visible total weight and ``n`` the negative
    contiguous total. Every frozen-reader rank condition (region membership,
    cumulative weight reached at the signed bin, strict prefix before it)
    relaxes to a line ``n = slope * S + intercept``; the integer optimum can
    only lie on one of these edges or on a cost step line.
    """
    lines = []  # type: List[Tuple[float, float]]

    for signature in signatures:
        quantile = signature.quantile
        if signature.side == POSITIVE:
            if positive_interval is None:
                return None
            if signature.bin_index not in positive_interval.prefix_capacity:
                return None
            prefix_before = 0
            for key in positive_interval.inside:
                if key >= signature.bin_index:
                    break
                prefix_before = positive_interval.prefix_capacity[key]
            capacity = positive_interval.prefix_capacity[signature.bin_index]
            # Region: n <= q * (S - 1) - z.
            lines.append((quantile, -quantile - zero_count))
            # Reached at the signed bin: n >= q * (S - 1) - z - C_b.
            lines.append((quantile, -quantile - zero_count - capacity))
            # Strict prefix: n <= q * (S - 1) - z - C_(b-1).
            lines.append((quantile, -quantile - zero_count - prefix_before))
        else:
            if negative_interval is None:
                return None
            if signature.bin_index not in negative_interval.prefix_capacity:
                return None
            prefix_before = 0
            for key in negative_interval.inside:
                if key >= signature.bin_index:
                    break
                prefix_before = negative_interval.prefix_capacity[key]
            capacity = negative_interval.prefix_capacity[signature.bin_index]
            # Region: n >= q * (S - 1) + 1.
            lines.append((quantile, 1.0 - quantile))
            # Reached at the signed bin: n <= C_b + q * (S - 1).
            lines.append((quantile, capacity - quantile))
            # Strict prefix: n >= C_(b-1) + q * (S - 1) + 1.
            lines.append((quantile, 1.0 - quantile + prefix_before))
    return lines


def _event_s_values(edge_lines, step_lines, s_max):
    # type: (Sequence[Tuple[float, float]], Sequence[Tuple[float, float]], int) -> List[int]
    """Integer S values where feasibility or the cost structure can change.

    Between two consecutive events, every constraint edge and every cost step
    keeps the same integer relationship, so one representative suffices.
    """
    unique_lines = list(dict.fromkeys(edge_lines + list(step_lines)))
    events = [1.0, float(s_max)]  # type: List[float]
    for index, first in enumerate(unique_lines):
        for second in unique_lines[index + 1:]:
            slope_delta = first[0] - second[0]
            if slope_delta == 0:
                continue
            events.append((second[1] - first[1]) / slope_delta)

    integers = set()  # type: set
    for event in events:
        if not math.isfinite(event):
            continue
        floor_value = math.floor(event)
        for candidate in (floor_value - 1, floor_value, floor_value + 1):
            if 1 <= candidate <= s_max:
                integers.add(candidate)
    integers.add(s_max)
    return sorted(integers)


def _feasible_n_window(signatures, intervals, s_value, zero_count, neg_full, pos_full):
    # type: (Sequence[QuantileSignature], Tuple[Optional[_Interval], Optional[_Interval]], int, int, int, int) -> Optional[Tuple[int, int]]
    """Exact integer window of feasible negative totals at a fixed S."""
    negative_interval, positive_interval = intervals
    low = 0
    high = min(neg_full, s_value - zero_count)
    if high < 0 or s_value - zero_count - pos_full > high:
        return None
    low = max(low, s_value - zero_count - pos_full)

    for signature in signatures:
        rank = signature.quantile * (s_value - 1)
        if signature.side == POSITIVE:
            prefix_before = 0
            for key in positive_interval.inside:
                if key >= signature.bin_index:
                    break
                prefix_before = positive_interval.prefix_capacity[key]
            capacity = positive_interval.prefix_capacity[signature.bin_index]
            side_rank_base = rank - zero_count
            # Region and strict prefix are upper bounds on n.
            high = min(high, math.floor(side_rank_base))
            high = min(high, math.floor(side_rank_base - prefix_before))
            # Reaching the signed bin needs a strictly larger cumulative count.
            low = max(low, math.floor(side_rank_base - capacity) + 1)
        else:
            prefix_before = 0
            for key in negative_interval.inside:
                if key >= signature.bin_index:
                    break
                prefix_before = negative_interval.prefix_capacity[key]
            capacity = negative_interval.prefix_capacity[signature.bin_index]
            # Region and strict prefix are lower bounds on n.
            low = max(low, math.floor(rank) + 1)
            low = max(low, math.floor(prefix_before + rank) + 1)
            # key_at_rank(lower=False) cumulative bound.
            high = min(high, math.floor(capacity + rank))
    if low > high or low < 0:
        return None
    return low, high


def _side_counts(
    side,
    interval,
    bins,
    signatures,
    s_value,
    neg_total,
    pos_total,
    zero_count,
):
    # type: (int, Optional[_Interval], Dict[int, int], Sequence[QuantileSignature], int, int, int, int) -> Optional[Dict[int, int]]
    """Allocate contiguous counts mirroring the frozen rank lookup exactly.

    Only data-bearing keys appear in the returned mapping; empty slots inside
    the interval are implied zeroes materialized at serialization time.
    """
    if interval is None:
        if any(signature.side == side for signature in signatures):
            return None
        return {}

    own_total = neg_total if side == NEGATIVE else pos_total
    if own_total > interval.full_weight or own_total < 0:
        return None

    requirements = {}  # type: Dict[int, int]
    for signature in signatures:
        if signature.side != side:
            continue
        if not interval.lo <= signature.bin_index <= interval.hi:
            return None
        # Identical float arithmetic to BaseDDSketch.get_quantile_value.
        rank = signature.quantile * (s_value - 1)
        if side == NEGATIVE:
            if rank >= neg_total:
                return None
            threshold = math.ceil(neg_total - rank)
        else:
            if rank < neg_total + zero_count:
                return None
            side_rank = rank - neg_total - zero_count
            threshold = math.floor(side_rank) + 1
        if threshold < 1:
            threshold = 1
        previous = requirements.get(signature.bin_index, 0)
        requirements[signature.bin_index] = max(previous, threshold)

    # Feasibility: every required cumulative weight must fit in the prefix up
    # to its signed bin, and the chosen total cannot exceed interval capacity.
    for signed_key, required in requirements.items():
        if required > interval.prefix_capacity[signed_key]:
            return None
    if own_total > interval.full_weight:
        return None

    # Construct left to right, filling whole bins whenever a signed cumulative
    # target still needs weight. This never strands weight in an early bin
    # while a later signed bin is short.
    allocated = dict((key, 0) for key in interval.inside)
    reached = 0
    cursor = 0
    for signed_key in sorted(requirements):
        target = requirements[signed_key]
        while reached < target:
            key = interval.inside[cursor]
            if key > signed_key:
                return None
            spare = bins[key] - allocated[key]
            placed = min(spare, target - reached)
            allocated[key] += placed
            reached += placed
            if allocated[key] == bins[key]:
                cursor += 1

    remaining = own_total - reached
    if remaining < 0:
        return None
    for key in interval.inside:
        if remaining == 0:
            break
        spare = bins[key] - allocated[key]
        placed = min(spare, remaining)
        allocated[key] += placed
        remaining -= placed
    if remaining != 0 or sum(allocated.values()) != own_total:
        return None
    return dict((key, weight) for key, weight in allocated.items() if weight > 0)


def _build_assignment(interval, contiguous_counts, bins):
    # type: (Optional[_Interval], Dict[int, int], Dict[int, int]) -> _Assignment
    if interval is None:
        sparse = dict((key, bins[key]) for key in sorted(bins) if bins[key] > 0)
        return _Assignment(
            interval=None,
            contiguous_counts={},
            sparse_bins=sparse,
            old_total=0,
            store_cost=sum(_sparse_entry_cost(key) for key in sparse),
            split_bins=0,
        )

    sparse = {}
    split_bins = 0
    inside = set(interval.inside)
    for key in interval.inside:
        sparse_weight = bins[key] - contiguous_counts.get(key, 0)
        if sparse_weight > 0:
            sparse[key] = sparse_weight
            split_bins += 1
    for key in sorted(bins):
        if key not in inside and bins[key] > 0:
            sparse[key] = bins[key]

    cost = _contiguous_cost(interval.lo, interval.length)
    cost += sum(_sparse_entry_cost(key) for key in sparse)
    return _Assignment(
        interval=interval,
        contiguous_counts=dict(contiguous_counts),
        sparse_bins=sparse,
        old_total=sum(contiguous_counts.values()),
        store_cost=cost,
        split_bins=split_bins,
    )


def _decode_fieldwise(store_proto):
    # type: (pb.Store) -> Dict[int, float]
    """Protocol-faithful decode: sparse and contiguous weights summed."""
    merged = {}  # type: Dict[int, float]
    for key, count in store_proto.binCounts.items():
        merged[key] = merged.get(key, 0.0) + count
    offset = store_proto.contiguousBinIndexOffset
    for index, count in enumerate(store_proto.contiguousBinCounts):
        key = offset + index
        merged[key] = merged.get(key, 0.0) + count
    return dict((key, count) for key, count in merged.items() if count != 0.0)


def _audit_legacy(serialized, mapping, signatures):
    # type: (bytes, KeyMapping, Sequence[QuantileSignature]) -> Tuple[SignatureCheck, ...]
    legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(serialized))
    checks = []
    for signature in signatures:
        legacy_value = legacy.get_quantile_value(signature.quantile)
        if signature.side == NEGATIVE:
            expected_value = -mapping.value(signature.bin_index)
            # The proto round-trip can shift the mapping by one ULP, so the
            # pass/fail verdict is computed with the legacy sketch's own
            # mapping: the read quantile must land in the signed bin.
            legacy_expected = -legacy._mapping.value(signature.bin_index)
        else:
            expected_value = mapping.value(signature.bin_index)
            legacy_expected = legacy._mapping.value(signature.bin_index)
        checks.append(
            SignatureCheck(
                quantile=signature.quantile,
                side=signature.side,
                expected_bin=signature.bin_index,
                expected_value=expected_value,
                legacy_value=legacy_value,
                matches=legacy_value == legacy_expected,
            )
        )
    return tuple(checks)


def compact_ddsketch(
    mapping,
    positive_bins,
    negative_bins,
    zero_count,
    signatures,
    max_bytes,
):
    # type: (KeyMapping, Dict[int, int], Dict[int, int], int, Sequence[QuantileSignature], int) -> CompactedSketch
    """Build the smallest valid DDSketch protobuf for one delivery.

    Args:
        mapping: the index mapping shared by both sides.
        positive_bins: verified positive-side bin indexes to integer weights.
        negative_bins: verified negative-side bin indexes to integer weights.
        zero_count: verified integer weight of the zero bin.
        signatures: the authorized quantile readings the legacy reader must
            reproduce from the weights it can see.
        max_bytes: maximum allowed size of the serialized protobuf.

    Returns:
        CompactedSketch with the serialized protobuf, per-bin destinations and
        the legacy-reader audit.

    Raises:
        IncompatibleSignaturesError: no interval split can satisfy the
            signatures, regardless of byte budget.
        ByteBudgetExceededError: signatures are satisfiable but every valid
            encoding exceeds ``max_bytes``.
    """
    positive_bins = dict(positive_bins)
    negative_bins = dict(negative_bins)
    _validate_bins(positive_bins, "positive")
    _validate_bins(negative_bins, "negative")
    if isinstance(zero_count, bool) or not isinstance(zero_count, int) or zero_count < 0:
        raise ValueError("zero_count must be a non-negative integer, got %r" % zero_count)
    if not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer, got %r" % max_bytes)
    for signature in signatures:
        if signature.side not in (POSITIVE, NEGATIVE):
            raise ValueError("unknown signature side %r" % signature.side)
        if not 0.0 <= signature.quantile <= 1.0:
            raise ValueError("quantile must be within [0, 1], got %r" % signature.quantile)

    mapping_cost = KeyMappingProto.to_proto(mapping).ByteSize()
    # zeroCount is a proto3 double field: a tag byte plus eight fixed bytes.
    zero_cost = 9 if zero_count > 0 else 0
    fixed_cost = _message_field_size(1, mapping_cost) + zero_cost

    total_weight = (
        sum(positive_bins.values()) + sum(negative_bins.values()) + zero_count
    )
    if total_weight == 0 and not signatures:
        empty_positive = _build_assignment(None, {}, positive_bins)
        empty_negative = _build_assignment(None, {}, negative_bins)
        return _build_compacted(
            mapping,
            positive_bins,
            negative_bins,
            zero_count,
            empty_positive,
            empty_negative,
            signatures,
            max_bytes,
        )

    best, min_size = _search(
        mapping,
        positive_bins,
        negative_bins,
        zero_count,
        signatures,
        max_bytes,
        fixed_cost,
        max_bytes // 8,
    )
    if best is not None:
        return _build_compacted(
            mapping,
            positive_bins,
            negative_bins,
            zero_count,
            best[1],
            best[2],
            signatures,
            max_bytes,
        )

    # No in-budget encoding works. Re-run without the interval length cap to
    # decide whether the signatures are inherently incompatible or only the
    # physical byte budget blocks delivery. No protobuf is built here, so a
    # million-bin gap never allocates a packed zero array.
    _, unconstrained_min_size = _search(
        mapping,
        positive_bins,
        negative_bins,
        zero_count,
        signatures,
        max_bytes,
        fixed_cost,
        None,
    )
    if unconstrained_min_size is None:
        raise IncompatibleSignaturesError(
            "the signed-off quantiles are incompatible with the given bins"
        )
    raise ByteBudgetExceededError(unconstrained_min_size, max_bytes)


def _search(
    mapping,
    positive_bins,
    negative_bins,
    zero_count,
    signatures,
    max_bytes,
    fixed_cost,
    max_doubles,
):
    # type: (...) -> Tuple[Optional[Tuple[Tuple[int, int, int, int], _Assignment, _Assignment]], Optional[int]]
    positive_intervals = _enumerate_intervals(
        positive_bins, signatures, POSITIVE, max_doubles
    )
    negative_intervals = _enumerate_intervals(
        negative_bins, signatures, NEGATIVE, max_doubles
    )

    best = None  # type: Optional[Tuple[Tuple[int, int, int, int], _Assignment, _Assignment]]
    min_size = None

    for negative_interval in negative_intervals:
        for positive_interval in positive_intervals:
            edge_lines = _half_plane_lines(
                signatures, negative_interval, positive_interval, zero_count
            )
            if edge_lines is None:
                continue

            neg_full = 0 if negative_interval is None else negative_interval.full_weight
            pos_full = 0 if positive_interval is None else positive_interval.full_weight
            s_max = neg_full + pos_full + zero_count
            if s_max <= 0:
                continue

            # Cost step lines: a sparse entry vanishes when the contiguous
            # total crosses a negative prefix capacity (n = c) or a positive
            # one (p = c, i.e. n = S - z - c). The n = 0 and p = 0 domain
            # edges are included so polygon vertices on those boundaries are
            # enumerated as well.
            step_lines = [(0.0, 0.0), (1.0, float(-zero_count))]  # type: List[Tuple[float, float]]
            step_lines.append((0.0, float(neg_full)))
            step_lines.append((1.0, float(-zero_count - pos_full)))
            if negative_interval is not None:
                step_lines.extend(
                    (0.0, float(capacity))
                    for capacity in negative_interval.prefix_capacity.values()
                )
            if positive_interval is not None:
                step_lines.extend(
                    (1.0, float(-zero_count - capacity))
                    for capacity in positive_interval.prefix_capacity.values()
                )

            s_values = _event_s_values(edge_lines, step_lines, s_max)
            for s_value in s_values:
                interval_bounds = _feasible_n_window(
                    signatures,
                    (negative_interval, positive_interval),
                    s_value,
                    zero_count,
                    neg_full,
                    pos_full,
                )
                if interval_bounds is None:
                    continue
                n_low, n_high = interval_bounds

                trial_n = set([n_low, n_high])
                if negative_interval is not None:
                    trial_n.update(
                        capacity
                        for capacity in negative_interval.prefix_capacity.values()
                        if n_low <= capacity <= n_high
                    )
                if positive_interval is not None:
                    trial_n.update(
                        s_value - zero_count - capacity
                        for capacity in positive_interval.prefix_capacity.values()
                        if n_low <= s_value - zero_count - capacity <= n_high
                    )

                for neg_total in sorted(trial_n):
                    pos_total = s_value - zero_count - neg_total
                    neg_counts = _side_counts(
                        NEGATIVE,
                        negative_interval,
                        negative_bins,
                        signatures,
                        s_value,
                        neg_total,
                        pos_total,
                        zero_count,
                    )
                    if neg_counts is None:
                        continue
                    pos_counts = _side_counts(
                        POSITIVE,
                        positive_interval,
                        positive_bins,
                        signatures,
                        s_value,
                        neg_total,
                        pos_total,
                        zero_count,
                    )
                    if pos_counts is None:
                        continue

                    neg_assignment = _build_assignment(
                        negative_interval, neg_counts, negative_bins
                    )
                    pos_assignment = _build_assignment(
                        positive_interval, pos_counts, positive_bins
                    )
                    estimated = (
                        fixed_cost
                        + _message_field_size(2, pos_assignment.store_cost)
                        + _message_field_size(3, neg_assignment.store_cost)
                    )
                    if min_size is None or estimated < min_size:
                        min_size = estimated
                    if estimated > max_bytes:
                        continue

                    pos_length = (
                        0 if positive_interval is None else positive_interval.length
                    )
                    neg_length = (
                        0 if negative_interval is None else negative_interval.length
                    )
                    key = (
                        estimated,
                        pos_length,
                        neg_length,
                        pos_assignment.split_bins + neg_assignment.split_bins,
                    )
                    if best is None or key < best[0]:
                        best = (key, pos_assignment, neg_assignment)

    return best, min_size


def _store_proto(assignment):
    # type: (_Assignment) -> pb.Store
    store = pb.Store()
    if assignment.interval is not None:
        interval = assignment.interval
        packed = [0.0] * interval.length
        for key, count in assignment.contiguous_counts.items():
            packed[key - interval.lo] = float(count)
        store.contiguousBinCounts.extend(packed)
        store.contiguousBinIndexOffset = interval.lo
    for key in sorted(assignment.sparse_bins):
        store.binCounts[key] = float(assignment.sparse_bins[key])
    return store


def _build_compacted(
    mapping,
    positive_bins,
    negative_bins,
    zero_count,
    positive_assignment,
    negative_assignment,
    signatures,
    max_bytes,
):
    # type: (...) -> CompactedSketch
    positive_proto = _store_proto(positive_assignment)
    negative_proto = _store_proto(negative_assignment)
    sketch_proto = pb.DDSketch(
        mapping=KeyMappingProto.to_proto(mapping),
        positiveValues=positive_proto,
        negativeValues=negative_proto,
        zeroCount=float(zero_count),
    )
    serialized = sketch_proto.SerializeToString()
    if len(serialized) > max_bytes:
        raise ByteBudgetExceededError(len(serialized), max_bytes)

    decoded_positive = _decode_fieldwise(sketch_proto.positiveValues)
    decoded_negative = _decode_fieldwise(sketch_proto.negativeValues)
    expected_positive = dict(
        (key, float(weight)) for key, weight in positive_bins.items() if weight > 0
    )
    expected_negative = dict(
        (key, float(weight)) for key, weight in negative_bins.items() if weight > 0
    )
    if decoded_positive != expected_positive or decoded_negative != expected_negative:
        raise AssertionError("sparse/contiguous split does not reconstruct the input bins")
    if sketch_proto.zeroCount != float(zero_count):
        raise AssertionError("zero count mismatch in serialized protobuf")

    checks = _audit_legacy(serialized, mapping, signatures)
    if any(not check.matches for check in checks):
        raise AssertionError("legacy reader disagrees with an authorized signature")

    destinations = tuple(
        _assignment_destinations(POSITIVE, positive_assignment, positive_bins)
        + _assignment_destinations(NEGATIVE, negative_assignment, negative_bins)
    )
    breakdown = {
        "mapping_bytes": _message_field_size(1, sketch_proto.mapping.ByteSize()),
        "positive_store_bytes": _message_field_size(
            2, sketch_proto.positiveValues.ByteSize()
        ),
        "negative_store_bytes": _message_field_size(
            3, sketch_proto.negativeValues.ByteSize()
        ),
        "zero_count_bytes": 9 if zero_count > 0 else 0,
    }
    return CompactedSketch(
        proto=sketch_proto,
        serialized=serialized,
        size_bytes=len(serialized),
        byte_breakdown=breakdown,
        destinations=destinations,
        signature_checks=checks,
    )


def _assignment_destinations(side, assignment, bins):
    # type: (int, _Assignment, Dict[int, int]) -> List[BinDestination]
    contiguous = {}
    if assignment.interval is not None:
        for key, count in assignment.contiguous_counts.items():
            if count > 0:
                contiguous[key] = count
    destinations = []
    for key in sorted(bins):
        weight = bins[key]
        if weight == 0:
            continue
        contiguous_weight = contiguous.get(key, 0)
        sparse_weight = assignment.sparse_bins.get(key, 0)
        if contiguous_weight + sparse_weight != weight:
            raise AssertionError("bin %r weight was not conserved" % key)
        destinations.append(
            BinDestination(
                side=side,
                key=key,
                total_weight=weight,
                contiguous_weight=contiguous_weight,
                sparse_weight=sparse_weight,
            )
        )
    return destinations
