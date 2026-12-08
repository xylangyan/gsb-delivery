# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2020 Datadog, Inc.

"""Tests for merging summaries that use different mapping offsets."""

import pytest

from ddsketch import DDSketch
from ddsketch import LogCollapsingHighestDenseDDSketch
from ddsketch import LogCollapsingLowestDenseDDSketch
from ddsketch.columns import ColumnMerger
from ddsketch.columns import IncompatibleStationsError
from ddsketch.columns import merge_column
from ddsketch.ddsketch import BaseDDSketch
from ddsketch.mapping import LogarithmicMapping
from ddsketch.store import CollapsingHighestDenseStore
from ddsketch.store import CollapsingLowestDenseStore
from ddsketch.store import DenseStore


QUANTILES = [0, 0.1, 0.25, 0.5, 0.75, 0.9, 1]


def _quantiles(sketch):
    return [sketch.get_quantile_value(q) for q in QUANTILES]


def _sketch(offset, values, store_factory=DenseStore, store_kwargs=None):
    store_kwargs = store_kwargs or {}
    sketch = BaseDDSketch(
        LogarithmicMapping(0.01, offset=offset),
        store_factory(**store_kwargs),
        store_factory(**store_kwargs),
        0.0,
    )
    for value in values:
        sketch.add(value)
    return sketch


def test_merge_shifts_keys_from_other_offset():
    target = _sketch(0, [1.0, 2.0, 3.0])
    other = _sketch(5, [10.0, 20.0, 30.0])
    target.merge(other)

    ground = _sketch(0, [1.0, 2.0, 3.0, 10.0, 20.0, 30.0])
    assert target.count == ground.count
    assert target.sum == pytest.approx(ground.sum)
    assert _quantiles(target) == pytest.approx(_quantiles(ground))


def test_merge_shifts_fractional_offsets_by_whole_keys():
    target = _sketch(0.5, [1.0, 2.0, 3.0])
    other = _sketch(5.5, [10.0, 20.0])
    target.merge(other)

    ground = _sketch(0.5, [1.0, 2.0, 3.0, 10.0, 20.0])
    assert _quantiles(target) == pytest.approx(_quantiles(ground))


def test_merge_rejects_fractional_offset_shift():
    target = _sketch(0.5, [1.0])
    other = _sketch(3.7, [10.0])

    with pytest.raises(ValueError):
        target.merge(other)


@pytest.mark.parametrize("offset_a,offset_b", [(0, 0), (0, 7), (-3, 100)])
def test_merge_against_add_all(offset_a, offset_b):
    values_a = [1.0, 1.5, 2.0, 100.0, -4.0]
    values_b = [0.5, 3.0, 10.0, -1.0]
    target = _sketch(offset_a, values_a)
    target.merge(_sketch(offset_b, values_b))

    ground = _sketch(offset_a, values_a + values_b)
    assert target.count == ground.count
    assert _quantiles(target) == pytest.approx(_quantiles(ground))


@pytest.mark.parametrize(
    "store_factory,store_kwargs",
    [
        (CollapsingLowestDenseStore, {"bin_limit": 10}),
        (CollapsingHighestDenseStore, {"bin_limit": 10}),
    ],
)
def test_merge_collapsing_with_same_limit_and_different_offsets(
    store_factory, store_kwargs
):
    values_a = list(range(-40, 40))
    values_b = list(range(-20, 60))
    target = _sketch(0, values_a, store_factory, store_kwargs)
    other = _sketch(3, values_b, store_factory, store_kwargs)
    target.merge(other)

    ground = _sketch(0, values_a + values_b, store_factory, store_kwargs)
    assert target.count == ground.count
    assert _quantiles(target) == pytest.approx(_quantiles(ground))


def test_merge_rejects_different_bin_limits():
    target = LogCollapsingLowestDenseDDSketch(0.01, 10)
    target.add(1.0)
    other = LogCollapsingLowestDenseDDSketch(0.01, 5)
    other.add(100.0)

    with pytest.raises(ValueError):
        target.merge(other)


def test_merge_rejects_different_collapsing_directions():
    target = LogCollapsingLowestDenseDDSketch(0.01, 10)
    target.add(1.0)
    other = LogCollapsingHighestDenseDDSketch(0.01, 10)
    other.add(100.0)

    with pytest.raises(ValueError):
        target.merge(other)


def test_merge_rejects_collapsing_into_plain():
    target = DDSketch(0.01)
    target.add(1.0)
    other = LogCollapsingLowestDenseDDSketch(0.01, 10)
    other.add(100.0)

    with pytest.raises(ValueError):
        target.merge(other)


def test_merge_into_empty_with_different_offset():
    target = _sketch(0, [])
    other = _sketch(5, [10.0, 100.0])
    target.merge(other)

    ground = _sketch(0, [10.0, 100.0])
    assert target.count == ground.count
    assert _quantiles(target) == pytest.approx(_quantiles(ground))


def test_merge_column_offset_diverse_stations():
    stations = {
        "north": _sketch(0, [1.0, 2.0, 3.0]),
        "south": _sketch(7, [10.0, 20.0]),
        "west": _sketch(-12.0, [-1.0, -2.0, 0.0]),
    }
    merged = merge_column("latency", stations)

    ground = _sketch(0, [1.0, 2.0, 3.0, 10.0, 20.0, -1.0, -2.0, 0.0])
    assert merged.count == ground.count
    assert merged.sum == pytest.approx(ground.sum)
    assert _quantiles(merged) == pytest.approx(_quantiles(ground))


def test_merge_column_reports_incompatible_stations():
    stations = {
        "a": LogCollapsingLowestDenseDDSketch(0.01, 10),
        "b": LogCollapsingLowestDenseDDSketch(0.01, 5),
    }
    stations["a"].add(1.0)
    stations["b"].add(100.0)

    with pytest.raises(IncompatibleStationsError) as excinfo:
        merge_column("column", stations)
    assert excinfo.value.column == "column"
    assert {excinfo.value.station_a, excinfo.value.station_b} == {"a", "b"}


def test_merge_column_reports_different_accuracy():
    stations = {"a": DDSketch(0.01), "b": DDSketch(0.05)}
    stations["a"].add(1.0)
    stations["b"].add(2.0)

    with pytest.raises(IncompatibleStationsError) as excinfo:
        merge_column("column", stations)
    assert excinfo.value.reason == "different relative accuracy (gamma)"


def test_merge_column_empty():
    assert merge_column("column", {}) is None


def test_column_merger_incremental_matches_batch():
    stations = {
        "a": _sketch(0, [1.0, 2.0, 3.0]),
        "b": _sketch(7, [10.0, 20.0]),
        "c": _sketch(-5, [-1.0, 0.5]),
    }
    merger = ColumnMerger("column")
    for name in sorted(stations):
        merger.add(name, stations[name])

    batch = merge_column("column", stations)
    assert merger.sketch.count == batch.count
    assert _quantiles(merger.sketch) == pytest.approx(_quantiles(batch))


def test_column_merger_replacing_station_rebuilds():
    merger = ColumnMerger("column")
    merger.add("a", _sketch(0, [1.0, 2.0]))
    merger.add("b", _sketch(3, [10.0]))
    merger.add("a", _sketch(0, [5.0, 6.0, 7.0]))

    ground = _sketch(0, [5.0, 6.0, 7.0, 10.0])
    assert merger.sketch.count == ground.count
    assert _quantiles(merger.sketch) == pytest.approx(_quantiles(ground))


def test_column_merger_reports_incompatible_station():
    merger = ColumnMerger("column")
    merger.add("a", LogCollapsingLowestDenseDDSketch(0.01, 10))

    with pytest.raises(IncompatibleStationsError):
        merger.add("b", LogCollapsingLowestDenseDDSketch(0.01, 5))
