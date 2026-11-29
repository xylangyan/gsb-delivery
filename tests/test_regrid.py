# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2020 Datadog, Inc.

"""Tests for cross-offset DDSketch rebinning (ddsketch.regrid)"""

from ddsketch.ddsketch import BaseDDSketch
from ddsketch.mapping import LogarithmicMapping
from ddsketch.regrid import NEGATIVE
from ddsketch.regrid import POSITIVE
from ddsketch.regrid import SourceSketch
from ddsketch.regrid import regrid_sources
from ddsketch.store import CollapsingLowestDenseStore
from ddsketch.store import DenseStore


REL_ACC = 0.1
TARGET_OFFSET = 0
QUANTILES = [0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 1.0]


def _new_sketch(offset):
    # type: (float) -> BaseDDSketch
    return BaseDDSketch(
        mapping=LogarithmicMapping(REL_ACC, offset=offset),
        store=DenseStore(),
        negative_store=DenseStore(),
        zero_count=0.0,
    )


def _non_zero_bins(store):
    # type: (DenseStore) -> dict
    return {
        index + store.offset: weight
        for index, weight in enumerate(store.bins)
        if weight > 0
    }


def _sketch_bins(sketch):
    # type: (BaseDDSketch) -> tuple
    return (
        _non_zero_bins(sketch._store),
        _non_zero_bins(sketch._negative_store),
        sketch._zero_count,
    )


def _quantiles(sketch):
    # type: (BaseDDSketch) -> list
    return [sketch.get_quantile_value(q) for q in QUANTILES]


def test_integer_offset_regrid_matches_direct_ingestion():
    """An integer-shift source bucket lands in exactly one target bucket."""
    observations = [(0.75, 1.0), (-0.75, 1.0), (0.0, 1.0)]

    source = _new_sketch(offset=4.0)
    for value, weight in observations:
        source.add(value, weight)

    direct_target = _new_sketch(offset=TARGET_OFFSET)
    for value, weight in observations:
        direct_target.add(value, weight)

    result = regrid_sources(
        [SourceSketch("station-4", source)],
        LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET),
    )

    assert result.verified is True
    assert result.unresolved == []
    assert _sketch_bins(result.target) == _sketch_bins(direct_target)
    assert _quantiles(result.target) == _quantiles(direct_target)
    assert result.target.count == direct_target.count
    assert result.zero_counts == {"station-4": 1.0}

    # Each source bucket is traced to the single target bucket it became.
    assert sorted(
        (c.side, c.source_key, c.target_key, c.weight)
        for c in result.contributions
    ) == sorted(
        [
            (POSITIVE, 3, -1, 1.0),
            (NEGATIVE, 3, -1, 1.0),
        ]
    )


def test_fractional_offset_bucket_is_ambiguous_and_evidence_is_emitted():
    """0.75 and 0.90 share one source bucket but split across target buckets."""
    sketch_75 = _new_sketch(offset=0.5)
    sketch_75.add(0.75)
    sketch_90 = _new_sketch(offset=0.5)
    sketch_90.add(0.90)

    # Both small volumes give the exact same source positive bucket counts.
    assert _non_zero_bins(sketch_75._store) == {0: 1.0}
    assert _non_zero_bins(sketch_90._store) == _non_zero_bins(sketch_75._store)

    target_75 = _new_sketch(offset=TARGET_OFFSET)
    target_75.add(0.75)
    target_90 = _new_sketch(offset=TARGET_OFFSET)
    target_90.add(0.90)
    assert _non_zero_bins(target_75._store) == {-1: 1.0}
    assert _non_zero_bins(target_90._store) == {0: 1.0}

    target_mapping = LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET)
    for station_id, source_sketch in (
        ("station-75", sketch_75),
        ("station-90", sketch_90),
    ):
        result = regrid_sources(
            [SourceSketch(station_id, source_sketch)], target_mapping
        )
        assert result.verified is False
        assert len(result.unresolved) == 1
        evidence = result.unresolved[0]
        assert evidence.station_id == station_id
        assert evidence.side == POSITIVE
        assert evidence.source_key == 0
        assert evidence.weight == 1.0
        assert evidence.target_keys == (-1, 0)
        low_value, high_value = evidence.value_range
        assert low_value < 0.75 <= high_value
        assert low_value < 0.90 <= high_value
        # The ambiguous count is withheld: nothing positive is signed off.
        assert result.target_counts(POSITIVE) == {}
        # The source volume itself stays readable and is not mutated.
        assert source_sketch.get_quantile_value(0.5) == source_sketch._mapping.value(0)


def test_unverified_batch_keeps_signed_summary_and_remains_readable():
    """Resolvable pos/neg/zero data stays readable; only the split bin is held."""
    signed_summary = _new_sketch(offset=TARGET_OFFSET)
    signed_summary.add(3.0)
    signed_summary.add(-3.0)
    signed_summary.add(0.0)
    signed_bins = _sketch_bins(signed_summary)
    signed_quantiles = _quantiles(signed_summary)

    # An offset-0 volume is always resolvable; the 0.5 volume is not.
    resolvable = _new_sketch(offset=0.0)
    resolvable.add(2.0, 2.0)
    resolvable.add(-2.0)
    resolvable.add(0.0)
    ambiguous = _new_sketch(offset=0.5)
    ambiguous.add(0.75)

    result = regrid_sources(
        [
            SourceSketch("station-resolved", resolvable),
            SourceSketch("station-ambiguous", ambiguous),
        ],
        LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET),
    )

    # The previously signed summary is untouched and fully readable.
    assert _sketch_bins(signed_summary) == signed_bins
    assert _quantiles(signed_summary) == signed_quantiles

    # The batch cannot be handed off, but resolved positive/negative/zero
    # counts are still readable on the produced target sketch.
    assert result.verified is False
    assert [u.station_id for u in result.unresolved] == ["station-ambiguous"]
    assert result.target._zero_count == 1.0
    assert result.target_counts(NEGATIVE) != {}
    assert result.target_counts(POSITIVE) == {
        resolvable._mapping.key(2.0): 2.0
    }
    assert None not in [result.target.get_quantile_value(q) for q in QUANTILES]


def test_batch_counts_are_recomputable_from_contributions():
    """A multi-station verified batch can be rebuilt from the original buckets."""
    batches = [
        ("station-a", 4.0, [(0.75, 1.0), (-0.75, 1.0), (0.0, 1.0)]),
        ("station-b", 1.0, [(0.9, 3.0), (-5.0, 2.0), (0.0, 4.0)]),
        ("station-c", 0.0, [(12.0, 0.5), (-0.2, 1.5)]),
    ]

    sources = []
    direct_target = _new_sketch(offset=TARGET_OFFSET)
    source_total = 0.0
    for station_id, offset, observations in batches:
        sketch = _new_sketch(offset=offset)
        for value, weight in observations:
            sketch.add(value, weight)
            direct_target.add(value, weight)
            source_total += weight
        sources.append(SourceSketch(station_id, sketch))

    result = regrid_sources(
        sources, LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET)
    )

    assert result.verified is True
    assert _sketch_bins(result.target) == _sketch_bins(direct_target)
    assert _quantiles(result.target) == _quantiles(direct_target)

    # Recompute every target bucket using only the contribution provenance.
    rebuilt_positive = {}
    rebuilt_negative = {}
    for contribution in result.contributions:
        rebuilt = (
            rebuilt_positive if contribution.side == POSITIVE else rebuilt_negative
        )
        rebuilt[contribution.target_key] = (
            rebuilt.get(contribution.target_key, 0.0) + contribution.weight
        )
    assert rebuilt_positive == result.target_counts(POSITIVE)
    assert rebuilt_negative == result.target_counts(NEGATIVE)
    assert sum(result.zero_counts.values()) == result.target._zero_count

    # Weight is conserved across merged buckets, withheld buckets and zeros.
    withheld = sum(item.weight for item in result.unresolved)
    assert result.target.count + withheld == source_total

    # Every contribution points back at a real bucket of the named station.
    stations = {source.station_id: source.sketch for source in sources}
    for contribution in result.contributions:
        source_store = (
            stations[contribution.station_id]._store
            if contribution.side == POSITIVE
            else stations[contribution.station_id]._negative_store
        )
        assert (
            source_store.bins[contribution.source_key - source_store.offset]
            == contribution.weight
        )


def test_summary_stats_remain_pending():
    """Buckets cannot reconstruct sum/min/max; only count is available."""
    source = _new_sketch(offset=4.0)
    source.add(0.75)
    source.add(-0.75)

    result = regrid_sources(
        [SourceSketch("station-4", source)],
        LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET),
    )

    assert result.pending_stats == ("sum", "min", "max")
    assert result.target.sum == 0.0
    assert result.target._min == float("+inf")
    assert result.target._max == float("-inf")
    assert result.target.count == 2


def test_zero_counts_are_recognized_per_station():
    first = _new_sketch(offset=2.0)
    first.add(0.0, 3.0)
    second = _new_sketch(offset=0.5)
    second.add(0.0, 2.0)

    result = regrid_sources(
        [SourceSketch("station-a", first), SourceSketch("station-b", second)],
        LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET),
    )

    assert result.verified is True
    assert result.zero_counts == {"station-a": 3.0, "station-b": 2.0}
    assert result.target._zero_count == 5.0
    assert result.contributions == []


def test_collapsing_store_is_rejected():
    sketch = BaseDDSketch(
        mapping=LogarithmicMapping(REL_ACC, offset=0.0),
        store=CollapsingLowestDenseStore(128),
        negative_store=CollapsingLowestDenseStore(128),
        zero_count=0.0,
    )
    sketch.add(1.0)

    try:
        regrid_sources(
            [SourceSketch("station-folded", sketch)],
            LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET),
        )
    except ValueError as error:
        assert "uncollapsed" in str(error)
    else:
        raise AssertionError("expected ValueError for collapsing store")


def test_different_accuracy_is_rejected():
    source = BaseDDSketch(
        mapping=LogarithmicMapping(0.05, offset=4.0),
        store=DenseStore(),
        negative_store=DenseStore(),
        zero_count=0.0,
    )
    source.add(1.0)

    try:
        regrid_sources(
            [SourceSketch("station-wrong-acc", source)],
            LogarithmicMapping(REL_ACC, offset=TARGET_OFFSET),
        )
    except ValueError as error:
        assert "gamma" in str(error)
    else:
        raise AssertionError("expected ValueError for mismatched gamma")


def test_interval_math_matches_value_boundaries():
    """The lattice key range agrees with the explicit gamma-powered interval."""
    from ddsketch.regrid import _target_key_range

    mapping = LogarithmicMapping(REL_ACC, offset=0.5)
    gamma = mapping.gamma
    source_key = 0
    low_key, high_key = _target_key_range(mapping, source_key, 0.5, 0)
    assert (low_key, high_key) == (-1, 0)

    interval_low = gamma ** (source_key - 0.5 - 1)
    interval_high = gamma ** (source_key - 0.5)
    target_mapping = LogarithmicMapping(REL_ACC, offset=0.0)
    assert target_mapping.key(interval_low * (1 + 1e-12)) == low_key
    assert target_mapping.key(interval_high) == high_key
