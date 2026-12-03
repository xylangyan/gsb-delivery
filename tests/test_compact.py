# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2020 Datadog, Inc.

import itertools
import random

import pytest

from ddsketch.mapping import LogarithmicMapping
from ddsketch.pb.compact import ByteBudgetExceededError
from ddsketch.pb.compact import IncompatibleSignaturesError
from ddsketch.pb.compact import NEGATIVE
from ddsketch.pb.compact import POSITIVE
from ddsketch.pb.compact import QuantileSignature
from ddsketch.pb.compact import compact_ddsketch
from ddsketch.pb.proto import DDSketchProto
from ddsketch.pb.proto import KeyMappingProto
from ddsketch.pb.proto import pb


@pytest.fixture
def mapping():
    return LogarithmicMapping(0.01)


def _legacy_reads(serialized, quantiles):
    legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(serialized))
    return [legacy.get_quantile_value(quantile) for quantile in quantiles]


def _fieldwise_decode(store):
    merged = {}
    for key, count in store.binCounts.items():
        merged[key] = merged.get(key, 0.0) + count
    offset = store.contiguousBinIndexOffset
    for index, count in enumerate(store.contiguousBinCounts):
        key = offset + index
        merged[key] = merged.get(key, 0.0) + count
    return {key: count for key, count in merged.items() if count != 0.0}


def test_prompt_scenario_a_min_quantile_only(mapping):
    bins = {0: 1, 2: 2, 100: 1}
    result = compact_ddsketch(
        mapping, bins, {}, 0, [QuantileSignature(0.0, POSITIVE, 0)], 4096
    )

    assert len(result.serialized) == result.size_bytes
    by_key = {destination.key: destination for destination in result.destinations}
    assert by_key[0].contiguous_weight == 1
    assert by_key[2].sparse_weight == 2
    assert by_key[100].sparse_weight == 1
    assert all(check.matches for check in result.signature_checks)

    decoded = _fieldwise_decode(result.proto.positiveValues)
    assert decoded == {0: 1.0, 2: 2.0, 100: 1.0}


def test_prompt_scenario_b_median_signature_forces_split(mapping):
    bins = {0: 1, 2: 2, 100: 1}
    signatures = [
        QuantileSignature(0.0, POSITIVE, 0),
        QuantileSignature(0.5, POSITIVE, 2),
    ]
    result = compact_ddsketch(mapping, bins, {}, 0, signatures, 4096)

    by_key = {destination.key: destination for destination in result.destinations}
    assert by_key[0].contiguous_weight == 1
    assert by_key[2].contiguous_weight == 2
    assert by_key[2].sparse_weight == 0
    assert by_key[100].sparse_weight == 1

    legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(result.serialized))
    assert legacy.get_quantile_value(0.0) == legacy._mapping.value(0)
    assert legacy.get_quantile_value(0.5) == legacy._mapping.value(2)
    assert all(check.matches for check in result.signature_checks)


def test_prompt_scenario_c_max_quantile_blocked_by_byte_budget(mapping):
    bins = {0: 1, 2: 2, 100: 1}
    signatures = [
        QuantileSignature(0.0, POSITIVE, 0),
        QuantileSignature(0.5, POSITIVE, 2),
        QuantileSignature(1.0, POSITIVE, 100),
    ]
    with pytest.raises(ByteBudgetExceededError) as exc_info:
        compact_ddsketch(mapping, bins, {}, 0, signatures, 200)
    assert exc_info.value.max_bytes == 200
    assert exc_info.value.min_required_bytes > 200

    result = compact_ddsketch(mapping, bins, {}, 0, signatures, 100000)
    store = result.proto.positiveValues
    assert store.contiguousBinIndexOffset == 0
    assert len(store.contiguousBinCounts) == 101
    assert all(check.matches for check in result.signature_checks)


def test_missing_signed_bin_is_incompatible(mapping):
    bins = {0: 1, 2: 2, 100: 1}
    with pytest.raises(IncompatibleSignaturesError):
        compact_ddsketch(
            mapping, bins, {}, 0, [QuantileSignature(0.0, POSITIVE, 7)], 10 ** 9
        )


def test_two_sides_and_zero_bin(mapping):
    positive_bins = {1: 2, 5: 1}
    negative_bins = {3: 3}
    zero_count = 2
    signatures = [
        QuantileSignature(0.0, NEGATIVE, 3),
        QuantileSignature(1.0, POSITIVE, 5),
    ]
    result = compact_ddsketch(
        mapping, positive_bins, negative_bins, zero_count, signatures, 4096
    )

    assert result.proto.zeroCount == float(zero_count)
    assert _fieldwise_decode(result.proto.positiveValues) == {1: 2.0, 5: 1.0}
    assert _fieldwise_decode(result.proto.negativeValues) == {3: 3.0}

    legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(result.serialized))
    total_seen = (
        legacy._negative_store.count + legacy._zero_count + legacy._store.count
    )
    assert total_seen <= sum(positive_bins.values()) + sum(negative_bins.values()) + zero_count
    assert legacy.get_quantile_value(0.0) == -legacy._mapping.value(3)
    assert legacy.get_quantile_value(1.0) == legacy._mapping.value(5)
    assert all(check.matches for check in result.signature_checks)


def test_far_apart_buckets_stay_sparse_without_zero_fill(mapping):
    bins = {0: 1, 5_000_000: 1}
    result = compact_ddsketch(
        mapping, bins, {}, 0, [QuantileSignature(0.0, POSITIVE, 0)], 4096
    )
    store = result.proto.positiveValues
    assert len(store.contiguousBinCounts) == 1
    assert dict(store.binCounts) == {5_000_000: 1.0}
    assert result.size_bytes < 100


def test_far_apart_requirement_reports_byte_block_without_allocation(mapping):
    # Two signed bins a thousand indexes apart force one contiguous interval
    # of 1001 packed doubles (~8 kB), beyond the 200-byte budget. The planner
    # must never allocate those zero slots and must report a physical limit.
    bins = {0: 1, 1000: 1}
    with pytest.raises(ByteBudgetExceededError) as exc_info:
        compact_ddsketch(
            mapping,
            bins,
            {},
            0,
            [
                QuantileSignature(0.0, POSITIVE, 0),
                QuantileSignature(1.0, POSITIVE, 1000),
            ],
            200,
        )
    assert exc_info.value.min_required_bytes > 200


def _brute_force_min(mapping, positive_bins, negative_bins, zero_count, signatures):
    """Enumerate every legal split and return the true minimum serialized size."""

    def side_options(bins):
        keys = sorted(key for key, weight in bins.items() if weight > 0)
        options = [(None, {})]
        for start in range(len(keys)):
            for end in range(start, len(keys)):
                lo, hi = keys[start], keys[end]
                inside = keys[start : end + 1]
                choices = [range(weight + 1) for weight in (bins[key] for key in inside)]
                for contiguous_values in itertools.product(*choices):
                    contiguous = dict(zip(inside, contiguous_values))
                    options.append(((lo, hi), contiguous))
        return options

    best_size = None
    for (pos_interval, pos_contig) in side_options(positive_bins):
        for (neg_interval, neg_contig) in side_options(negative_bins):
            sketch = pb.DDSketch(
                mapping=KeyMappingProto.to_proto(mapping),
                zeroCount=float(zero_count),
            )
            for side_name, bins, interval, contig in (
                ("positive", positive_bins, pos_interval, pos_contig),
                ("negative", negative_bins, neg_interval, neg_contig),
            ):
                store = pb.Store()
                if interval is not None:
                    lo, hi = interval
                    store.contiguousBinIndexOffset = lo
                    store.contiguousBinCounts.extend(
                        float(contig.get(key, 0)) if key in contig else 0.0
                        for key in range(lo, hi + 1)
                    )
                for key, weight in bins.items():
                    sparse_weight = weight - contig.get(key, 0)
                    if sparse_weight > 0:
                        store.binCounts[key] = float(sparse_weight)
                if side_name == "positive":
                    sketch.positiveValues.CopyFrom(store)
                else:
                    sketch.negativeValues.CopyFrom(store)

            serialized = sketch.SerializeToString()
            legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(serialized))
            if all(
                legacy.get_quantile_value(signature.quantile)
                == (
                    -legacy._mapping.value(signature.bin_index)
                    if signature.side == NEGATIVE
                    else legacy._mapping.value(signature.bin_index)
                )
                for signature in signatures
            ):
                if best_size is None or len(serialized) < best_size:
                    best_size = len(serialized)
    return best_size


@pytest.mark.parametrize("seed", range(200))
def test_matches_exhaustive_brute_force(mapping, seed):
    rng = random.Random(seed)
    quantile_choices = [0.0, 0.25, 0.5, 0.75, 1.0]

    positive_bins = {}
    for key in range(rng.randint(1, 4)):
        positive_bins[key] = rng.randint(0, 3)
    negative_bins = {}
    for key in range(rng.randint(1, 3)):
        negative_bins[key + 1] = rng.randint(0, 3)
    positive_bins = {key: weight for key, weight in positive_bins.items() if weight > 0}
    negative_bins = {key: weight for key, weight in negative_bins.items() if weight > 0}
    zero_count = rng.randint(0, 2)

    signatures = []
    for _ in range(rng.randint(0, 3)):
        side = rng.choice([POSITIVE, NEGATIVE])
        side_bins = positive_bins if side == POSITIVE else negative_bins
        if not side_bins:
            continue
        signatures.append(
            QuantileSignature(
                rng.choice(quantile_choices),
                side,
                rng.choice(sorted(side_bins)),
            )
        )

    expected_size = _brute_force_min(
        mapping, positive_bins, negative_bins, zero_count, signatures
    )
    if expected_size is None:
        with pytest.raises(IncompatibleSignaturesError):
            compact_ddsketch(
                mapping, positive_bins, negative_bins, zero_count, signatures, 10 ** 9
            )
        return

    result = compact_ddsketch(
        mapping, positive_bins, negative_bins, zero_count, signatures, 10 ** 9
    )
    assert result.size_bytes == expected_size
    assert len(result.serialized) == expected_size
    assert _fieldwise_decode(result.proto.positiveValues) == {
        key: float(weight) for key, weight in positive_bins.items()
    }
    assert _fieldwise_decode(result.proto.negativeValues) == {
        key: float(weight) for key, weight in negative_bins.items()
    }
    for destination in result.destinations:
        assert destination.contiguous_weight >= 0
        assert destination.sparse_weight >= 0
        assert (
            destination.contiguous_weight + destination.sparse_weight
            == destination.total_weight
        )
    assert all(check.matches for check in result.signature_checks)


def test_budget_rejects_when_brute_force_needs_more(mapping):
    positive_bins = {0: 1, 2: 2, 100: 1}
    signatures = [
        QuantileSignature(0.0, POSITIVE, 0),
        QuantileSignature(0.5, POSITIVE, 2),
        QuantileSignature(1.0, POSITIVE, 100),
    ]
    expected_size = _brute_force_min(mapping, positive_bins, {}, 0, signatures)
    with pytest.raises(ByteBudgetExceededError) as exc_info:
        compact_ddsketch(mapping, positive_bins, {}, 0, signatures, expected_size - 1)
    assert exc_info.value.min_required_bytes == expected_size


@pytest.mark.parametrize("seed", range(40))
def test_brute_force_heavier_weights(mapping, seed):
    rng = random.Random(4000 + seed)
    quantile_choices = [0.0, 0.3, 0.5, 0.7, 1.0]
    positive_bins = {
        key: rng.randint(1, 4) for key in range(rng.randint(2, 3))
    }
    negative_bins = {
        key + 1: rng.randint(1, 4) for key in range(rng.randint(1, 2))
    }
    zero_count = rng.randint(0, 3)
    signatures = []
    for _ in range(rng.randint(1, 3)):
        side = rng.choice([POSITIVE, NEGATIVE])
        side_bins = positive_bins if side == POSITIVE else negative_bins
        signatures.append(
            QuantileSignature(
                rng.choice(quantile_choices),
                side,
                rng.choice(sorted(side_bins)),
            )
        )

    expected_size = _brute_force_min(
        mapping, positive_bins, negative_bins, zero_count, signatures
    )
    if expected_size is None:
        with pytest.raises(IncompatibleSignaturesError):
            compact_ddsketch(
                mapping, positive_bins, negative_bins, zero_count, signatures, 10 ** 9
            )
    else:
        result = compact_ddsketch(
            mapping, positive_bins, negative_bins, zero_count, signatures, 10 ** 9
        )
        assert result.size_bytes == expected_size
        assert all(check.matches for check in result.signature_checks)


def test_negative_index_offsets_match_brute_force(mapping):
    positive_bins = {-128: 2, -127: 1, 0: 3, 128: 1}
    negative_bins = {-5: 2, -3: 1}
    signatures = [
        QuantileSignature(0.0, NEGATIVE, -5),
        QuantileSignature(0.5, POSITIVE, 0),
        QuantileSignature(1.0, POSITIVE, 128),
    ]
    expected_size = _brute_force_min(
        mapping, positive_bins, negative_bins, 1, signatures
    )
    result = compact_ddsketch(
        mapping, positive_bins, negative_bins, 1, signatures, 10 ** 9
    )
    assert result.size_bytes == expected_size
    assert _fieldwise_decode(result.proto.positiveValues) == {
        key: float(weight) for key, weight in positive_bins.items()
    }
    assert _fieldwise_decode(result.proto.negativeValues) == {
        key: float(weight) for key, weight in negative_bins.items()
    }
    assert all(check.matches for check in result.signature_checks)


def test_rejects_non_integer_weights(mapping):
    with pytest.raises(ValueError):
        compact_ddsketch(mapping, {0: 1.5}, {}, 0, [], 4096)
    with pytest.raises(ValueError):
        compact_ddsketch(mapping, {0: -1}, {}, 0, [], 4096)
    with pytest.raises(ValueError):
        compact_ddsketch(mapping, {}, {}, 1.0, [], 4096)


def test_empty_input_without_signatures(mapping):
    result = compact_ddsketch(mapping, {}, {}, 0, [], 4096)
    assert result.size_bytes == len(result.serialized)
    assert _fieldwise_decode(result.proto.positiveValues) == {}
    assert _fieldwise_decode(result.proto.negativeValues) == {}
    assert result.destinations == ()
    legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(result.serialized))
    assert legacy.get_quantile_value(0.5) is None


def test_empty_input_with_signature_is_incompatible(mapping):
    with pytest.raises(IncompatibleSignaturesError):
        compact_ddsketch(mapping, {}, {}, 0, [QuantileSignature(0.5, POSITIVE, 0)], 4096)


def test_estimated_byte_cost_matches_real_protobuf(mapping):
    from ddsketch.pb.compact import (
        _build_assignment,
        _enumerate_intervals,
        _store_proto,
    )

    bins = {-7: 2, 0: 1, 3: 4, 128: 1, 100000: 3}
    signatures = [
        QuantileSignature(0.0, POSITIVE, 0),
        QuantileSignature(1.0, POSITIVE, 128),
    ]
    for interval in _enumerate_intervals(bins, signatures, POSITIVE, 10 ** 9):
        if interval is None:
            continue
        contiguous = {key: bins[key] for key in interval.inside}
        assignment = _build_assignment(interval, contiguous, bins)
        assert assignment.store_cost == _store_proto(assignment).ByteSize()

        # A partially split assignment must also match its real encoding.
        split = dict(contiguous)
        first_key = interval.inside[0]
        split[first_key] = max(0, bins[first_key] - 1)
        split_assignment = _build_assignment(interval, split, bins)
        assert split_assignment.store_cost == _store_proto(split_assignment).ByteSize()


def test_sparse_entry_cost_matches_encoding(mapping):
    from ddsketch.pb.compact import _sparse_entry_cost

    for key in (-2_000_000, -128, -1, 0, 1, 127, 128, 16_383, 2_000_000):
        store = pb.Store()
        store.binCounts[key] = 1.0
        assert store.ByteSize() == _sparse_entry_cost(key)


def test_contiguous_cost_matches_encoding(mapping):
    from ddsketch.pb.compact import _contiguous_cost

    for offset, length in ((0, 1), (-128, 3), (1000, 101), (-2_000_000, 7)):
        store = pb.Store()
        store.contiguousBinIndexOffset = offset
        store.contiguousBinCounts.extend([0.0] * length)
        assert store.ByteSize() == _contiguous_cost(offset, length)


def test_budget_boundary_is_exact(mapping):
    positive_bins = {0: 1, 2: 2, 100: 1}
    signatures = [
        QuantileSignature(0.0, POSITIVE, 0),
        QuantileSignature(0.5, POSITIVE, 2),
    ]
    expected_size = _brute_force_min(mapping, positive_bins, {}, 0, signatures)
    exact = compact_ddsketch(
        mapping, positive_bins, {}, 0, signatures, expected_size
    )
    assert exact.size_bytes == expected_size
    with pytest.raises(ByteBudgetExceededError):
        compact_ddsketch(mapping, positive_bins, {}, 0, signatures, expected_size - 1)


def test_heavy_weights_split_into_valid_integers(mapping):
    positive_bins = {0: 40, 3: 30, 9: 30}
    signatures = [
        QuantileSignature(0.0, POSITIVE, 0),
        QuantileSignature(0.5, POSITIVE, 3),
        QuantileSignature(1.0, POSITIVE, 9),
    ]
    result = compact_ddsketch(mapping, positive_bins, {}, 0, signatures, 10 ** 9)
    assert _fieldwise_decode(result.proto.positiveValues) == {
        0: 40.0,
        3: 30.0,
        9: 30.0,
    }
    by_key = {destination.key: destination for destination in result.destinations}
    # The median rank (49.5) must not be consumed entirely by bin 0.
    assert by_key[0].contiguous_weight <= 49
    for destination in result.destinations:
        assert isinstance(destination.contiguous_weight, int)
        assert isinstance(destination.sparse_weight, int)
        assert (
            destination.contiguous_weight + destination.sparse_weight
            == destination.total_weight
        )
    assert all(check.matches for check in result.signature_checks)


def test_negative_side_fractional_rank_lower_false(mapping):
    negative_bins = {0: 2, 4: 3}
    signatures = [
        QuantileSignature(0.3, NEGATIVE, 4),
        QuantileSignature(0.9, NEGATIVE, 0),
    ]
    result = compact_ddsketch(mapping, {}, negative_bins, 0, signatures, 10 ** 9)
    assert _fieldwise_decode(result.proto.negativeValues) == {0: 2.0, 4: 3.0}
    legacy = DDSketchProto.from_proto(pb.DDSketch.FromString(result.serialized))
    assert legacy.get_quantile_value(0.3) == -legacy._mapping.value(4)
    assert legacy.get_quantile_value(0.9) == -legacy._mapping.value(0)
    assert all(check.matches for check in result.signature_checks)


@pytest.mark.parametrize("seed", range(20))
def test_larger_inputs_stay_valid_and_fast(mapping, seed):
    rng = random.Random(10_000 + seed)
    positive_bins = {}
    cursor = 0
    for _ in range(rng.randint(4, 8)):
        cursor += rng.randint(0, 25)
        positive_bins[cursor] = rng.randint(1, 50)
    negative_bins = {}
    cursor = 0
    for _ in range(rng.randint(2, 5)):
        cursor += rng.randint(0, 25)
        negative_bins[cursor] = rng.randint(1, 50)
    zero_count = rng.randint(0, 10)

    # Derive guaranteed-satisfiable signatures from a full-weight reference
    # sketch read through the frozen legacy reader.
    reference = pb.DDSketch(
        mapping=KeyMappingProto.to_proto(mapping), zeroCount=float(zero_count)
    )
    pos_store = pb.Store()
    pos_store.contiguousBinIndexOffset = min(positive_bins)
    pos_store.contiguousBinCounts.extend(
        float(positive_bins.get(key, 0))
        for key in range(min(positive_bins), max(positive_bins) + 1)
    )
    neg_store = pb.Store()
    neg_store.contiguousBinIndexOffset = min(negative_bins)
    neg_store.contiguousBinCounts.extend(
        float(negative_bins.get(key, 0))
        for key in range(min(negative_bins), max(negative_bins) + 1)
    )
    reference.positiveValues.CopyFrom(pos_store)
    reference.negativeValues.CopyFrom(neg_store)
    legacy_reference = DDSketchProto.from_proto(reference)

    signatures = []
    for quantile in (0.0, 0.25, 0.5, 0.75, 1.0):
        value = legacy_reference.get_quantile_value(quantile)
        if value == 0 or value is None:
            continue
        if value > 0:
            signed_bin = next(
                key
                for key in positive_bins
                if legacy_reference._mapping.value(key) == value
            )
            signatures.append(QuantileSignature(quantile, POSITIVE, signed_bin))
        else:
            signed_bin = next(
                key
                for key in negative_bins
                if -legacy_reference._mapping.value(key) == value
            )
            signatures.append(QuantileSignature(quantile, NEGATIVE, signed_bin))

    result = compact_ddsketch(
        mapping, positive_bins, negative_bins, zero_count, signatures, 10 ** 9
    )
    assert len(result.serialized) <= 10 ** 9
    assert _fieldwise_decode(result.proto.positiveValues) == {
        key: float(weight) for key, weight in positive_bins.items()
    }
    assert _fieldwise_decode(result.proto.negativeValues) == {
        key: float(weight) for key, weight in negative_bins.items()
    }
    assert result.proto.zeroCount == float(zero_count)
    assert all(check.matches for check in result.signature_checks)
