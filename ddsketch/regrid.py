# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2020 Datadog, Inc.

"""Rebinning of DDSketch buckets across mappings that share the same relative
accuracy (i.e. the same gamma) but use different index offsets.

Night-shift volumes from some stations only carry the DDSketch buckets and the
mapping they were built with. The accounting machine needs a summary indexed by
its own (target) bucket keys. Because a source bucket only bounds the magnitude
of its values to an interval, its count can be moved onto a single target
bucket only when that interval cannot straddle a target bucket boundary. If it
can, the count has no splitting basis and the whole source bucket is held back:
the batch stays unverifiable and the offending station/side/bucket is reported.

Only uncollapsed logarithmic mappings and real weighted counts are in scope.
The original value sum/min/max are not part of the volume, so they are never
reconstructed here and remain pending verification.
"""
from __future__ import division

import math

from .ddsketch import BaseDDSketch
from .mapping import LogarithmicMapping
from .store import DenseStore


POSITIVE = "positive"
NEGATIVE = "negative"

# Summary statistics that cannot be derived from buckets alone. They are kept
# at their default (unverified) values on every target sketch produced here.
PENDING_STATS = ("sum", "min", "max")


class SourceSketch(object):
    """A station volume: a sketch plus the identifier of the station it came from.

    Args:
        station_id: an identifier used in the verification evidence
        sketch: a DDSketch built with an uncollapsed logarithmic mapping
    """

    def __init__(self, station_id, sketch):
        # type: (object, BaseDDSketch) -> None
        self.station_id = station_id
        self.sketch = sketch


class Contribution(object):
    """A weighted count moved from one source bucket into one target bucket.

    Every non-zero target bucket count can be recomputed by summing the
    contributions pointing at it.
    """

    def __init__(self, station_id, side, source_key, target_key, weight):
        # type: (object, str, int, int, float) -> None
        self.station_id = station_id
        self.side = side
        self.source_key = source_key
        self.target_key = target_key
        self.weight = weight

    def __repr__(self):
        # type: () -> str
        return (
            "Contribution(station_id=%r, side=%r, source_key=%r, "
            "target_key=%r, weight=%r)"
        ) % (
            self.station_id,
            self.side,
            self.source_key,
            self.target_key,
            self.weight,
        )


class UnresolvedBin(object):
    """Evidence that a source bucket cannot be rebucketed without guessing.

    The bucket's value interval may land in more than one target bucket, so its
    weighted count is not merged and the batch cannot be signed off.
    """

    def __init__(
        self,
        station_id,
        side,
        source_key,
        weight,
        target_keys,
        value_range,
    ):
        # type: (object, str, int, float, tuple, tuple) -> None
        self.station_id = station_id
        self.side = side
        self.source_key = source_key
        self.weight = weight
        self.target_keys = target_keys
        self.value_range = value_range

    def __repr__(self):
        # type: () -> str
        return (
            "UnresolvedBin(station_id=%r, side=%r, source_key=%r, weight=%r, "
            "target_keys=%r, value_range=%r)"
        ) % (
            self.station_id,
            self.side,
            self.source_key,
            self.weight,
            self.target_keys,
            self.value_range,
        )


class RegridResult(object):
    """The outcome of rebinning a batch of station volumes onto one mapping.

    Attributes:
        verified: True only if every counted source bucket mapped to exactly
            one target bucket.
        target: the sketch built on the target mapping; it holds every count
            that could be placed deterministically (unresolved buckets are
            withheld) plus all zero counts. Its sum/min/max stay at their
            default values and must be treated as pending verification.
        contributions: every weighted count merged into the target, with the
            station and source bucket it came from.
        unresolved: the source buckets that lack a splitting basis, if any.
        zero_counts: the zero count contributed by each station. Zero counts
            are always verifiable and are merged independently.
        pending_stats: the summary statistics that remain unverifiable.
    """

    def __init__(
        self,
        verified,
        target,
        contributions,
        unresolved,
        zero_counts,
        pending_stats,
    ):
        # type: (bool, BaseDDSketch, list, list, dict, tuple) -> None
        self.verified = verified
        self.target = target
        self.contributions = contributions
        self.unresolved = unresolved
        self.zero_counts = zero_counts
        self.pending_stats = pending_stats

    def target_counts(self, side):
        # type: (str) -> dict
        """Return the non-zero target bucket counts for the given side."""
        store = self.target._store if side == POSITIVE else self.target._negative_store
        return {
            index + store.offset: weight
            for index, weight in enumerate(store.bins)
            if weight > 0
        }


def _target_key_range(mapping, source_key, source_offset, target_offset):
    # type: (LogarithmicMapping, int, float, int) -> tuple
    """Return the (inclusive) target bucket keys a source bucket may land in.

    A bucket with key k covers magnitudes in (gamma**(k - o_s - 1),
    gamma**(k - o_s)]. Target bucket j (integer offset o_t) covers
    (gamma**(j - o_t - 1), gamma**(j - o_t)], so the candidate keys are the
    integers j with j - o_t - 1 < k - o_s <= j - o_t, i.e.
    k - o_s + o_t - 1 < j <= k - o_s + o_t. The arithmetic is done on the
    integer bucket lattice (never by exponentiating and re-logging) so that
    boundaries shared by both mappings are detected exactly.
    """
    upper_exponent = source_key - source_offset + target_offset
    low_key = math.floor(upper_exponent - 1) + 1
    high_key = math.ceil(upper_exponent)
    return low_key, high_key


def _check_compatible(sketch, target_mapping):
    # type: (BaseDDSketch, LogarithmicMapping) -> None
    if type(sketch._mapping) is not LogarithmicMapping:
        raise ValueError(
            "only uncollapsed logarithmic mappings are supported, got %r"
            % type(sketch._mapping).__name__
        )
    for side, store in (
        (POSITIVE, sketch._store),
        (NEGATIVE, sketch._negative_store),
    ):
        if type(store) is not DenseStore:
            raise ValueError(
                "only uncollapsed dense stores are supported, %s store is %r"
                % (side, type(store).__name__)
            )
    if sketch._mapping.gamma != target_mapping.gamma:
        raise ValueError(
            "cannot regrid sketches with different relative accuracies: "
            "source gamma %r != target gamma %r"
            % (sketch._mapping.gamma, target_mapping.gamma)
        )


def regrid_sources(sources, target_mapping):
    # type: (list, LogarithmicMapping) -> RegridResult
    """Rebin station sketches onto a common target mapping.

    Args:
        sources: SourceSketch instances sharing target_mapping's gamma but
            potentially using different index offsets.
        target_mapping: the logarithmic mapping the output sketch must use.

    Returns:
        RegridResult. The batch is verified only when each counted source
        bucket is contained in exactly one target bucket; any bucket that may
        split across target buckets is withheld and reported in `unresolved`.
        The decision depends solely on the buckets and the mappings, so the
        whole batch can be recomputed from the original volumes.
    """
    if type(target_mapping) is not LogarithmicMapping:
        raise ValueError(
            "target mapping must be a LogarithmicMapping, got %r"
            % type(target_mapping).__name__
        )
    target_offset = target_mapping._offset
    if not float(target_offset).is_integer():
        raise ValueError(
            "non-integer target offset %r is not supported" % target_offset
        )
    target_offset = int(target_offset)

    target = BaseDDSketch(
        mapping=target_mapping,
        store=DenseStore(),
        negative_store=DenseStore(),
        zero_count=0.0,
    )
    contributions = []
    unresolved = []
    zero_counts = {}

    for source in sources:
        sketch = source.sketch
        _check_compatible(sketch, target_mapping)
        source_mapping = sketch._mapping
        source_offset = source_mapping._offset

        for side, store in (
            (POSITIVE, sketch._store),
            (NEGATIVE, sketch._negative_store),
        ):
            target_store = target._store if side == POSITIVE else target._negative_store
            for bin_index, weight in enumerate(store.bins):
                if weight <= 0:
                    continue
                source_key = bin_index + store.offset
                low_key, high_key = _target_key_range(
                    source_mapping,
                    source_key,
                    source_offset,
                    target_offset,
                )
                if high_key > low_key:
                    low_value = source_mapping.gamma ** (
                        source_key - source_offset - 1
                    )
                    high_value = source_mapping.gamma ** (
                        source_key - source_offset
                    )
                    unresolved.append(
                        UnresolvedBin(
                            station_id=source.station_id,
                            side=side,
                            source_key=source_key,
                            weight=weight,
                            target_keys=tuple(range(low_key, high_key + 1)),
                            value_range=(low_value, high_value),
                        )
                    )
                    continue

                target_key = low_key
                target_store.add(target_key, weight)
                contributions.append(
                    Contribution(
                        station_id=source.station_id,
                        side=side,
                        source_key=source_key,
                        target_key=target_key,
                        weight=weight,
                    )
                )

        if sketch._zero_count > 0:
            target._zero_count += sketch._zero_count
            zero_counts[source.station_id] = sketch._zero_count

    target._count = (
        target._negative_store.count
        + target._zero_count
        + target._store.count
    )
    # sum/min/max cannot be recovered from the buckets and stay unverified.
    return RegridResult(
        verified=not unresolved,
        target=target,
        contributions=contributions,
        unresolved=unresolved,
        zero_counts=zero_counts,
        pending_stats=PENDING_STATS,
    )
