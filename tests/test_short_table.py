import numpy as np
import pytest

from kneed import KneeLocator
from kneed.short_table import (
    AUTO_EXPECTED,
    ShortTableError,
    Station,
    exhaustive_short_table,
    select_short_table,
    select_short_table_from_points,
    verify_short_table,
)


SMALL_X = list(range(8))
SMALL_Y = [0, 9, 11, 16, 17, 18, 20, 29]


def _knee(x, y, S, positions=None):
    if positions is not None:
        x = [x[i] for i in positions]
        y = [y[i] for i in positions]
    locator = KneeLocator(
        x,
        y,
        S=S,
        curve="concave",
        direction="increasing",
        interp_method="interp1d",
        online=False,
    )
    return None if locator.knee is None else locator.knee


def _custom_plateau():
    x = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
    y = [0, 3, 4, 4, 4, 5, 9, 10, 11, 20]
    return x, y


def test_small_acceptance_case_is_seven_points_lexicographically_first():
    result = select_short_table(SMALL_X, SMALL_Y, [0.4, 1.15], cross_check=True)
    assert result.status == "ok"
    assert result.minimum_points == 7
    assert result.selected_ids == (0, 1, 2, 3, 4, 5, 7)
    assert [station.passed for station in result.stations] == [True, True]
    assert result.stations[0].actual_id == 1
    assert result.stations[1].actual_id == 3
    assert result.search["subsets_enumerated"] is False


def test_small_no_six_point_table_exists():
    result = select_short_table(SMALL_X, SMALL_Y, [0.4, 1.15], capacity=6)
    assert result.status == "capacity_exceeded"
    assert result.solvable is True
    assert result.fits_capacity is False
    assert result.minimum_points == 7
    assert result.selected_ids == (0, 1, 2, 3, 4, 5, 7)
    assert all(station.passed for station in result.stations)


def test_naive_union_would_drift_and_is_not_returned():
    first_only = [0, 1, 2, 7]
    second_only = [0, 2, 3, 6, 7]
    union = sorted(set(first_only) | set(second_only))
    assert _knee(SMALL_X, SMALL_Y, 0.4, union) == 3
    assert _knee(SMALL_X, SMALL_Y, 1.15, union) == 3
    result = select_short_table(SMALL_X, SMALL_Y, [0.4, 1.15])
    assert result.selected_ids != tuple(union)


def test_small_tie_order_keeps_first_original_numbering():
    # Several seven-point subsets pass; the lexicographically first is chosen.
    variants = [
        (0, 1, 2, 3, 4, 5, 7),
        (0, 1, 2, 3, 4, 6, 7),
        (0, 1, 2, 3, 5, 6, 7),
    ]
    for variant in variants:
        assert _knee(SMALL_X, SMALL_Y, 0.4, variant) == 1
        assert _knee(SMALL_X, SMALL_Y, 1.15, variant) == 3
    result = select_short_table(SMALL_X, SMALL_Y, [0.4, 1.15])
    assert result.selected_ids == variants[0]


def test_empty_result_is_preserved_not_replaced_by_nearest_point():
    # A perfectly linear table has no knee anywhere; every non-decreasing
    # subset also has no knee.  The shortest valid table is the two endpoints.
    x = list(range(10))
    y = list(range(10))
    for S in (0.0, 0.4, 1.15):
        assert _knee(x, y, S) is None
    result = select_short_table(x, y, [0.4, 1.15])
    assert result.status == "ok"
    assert result.minimum_points == 2
    assert result.selected_ids == (0, 9)
    assert all(station.expected_id is None for station in result.stations)
    assert all(station.actual_id is None for station in result.stations)


def test_explicit_empty_expectation_on_curved_table():
    x, y = _custom_plateau()
    result = select_short_table(
        x, y, [Station(0.25, None), Station(1.0)]
    )
    assert all(
        station.expected_id is None or station.expectation_source == "full_table"
        for station in result.stations
    )


def test_explicit_expected_knee_is_reproduced():
    x, y = _custom_plateau()
    full = KneeLocator(
        x, y, S=1.0, curve="concave", direction="increasing", interp_method="interp1d"
    )
    expected = full.knee
    result = select_short_table(
        x, y, [{"S": 1.0, "expected": expected}], candidates=[1, 2, 3, 4, 5, 6, 7, 8]
    )
    assert result.solvable
    assert tuple(result.selected_ids)[-1] == 9
    assert result.stations[0].expected_id == expected
    assert result.stations[0].actual_id == expected


def test_dp_matches_exhaustive_on_random_small_tables():
    rng = np.random.default_rng(12345)
    for _ in range(120):
        n = int(rng.integers(4, 11))
        x = np.cumsum(rng.integers(1, 8, n)).astype(float)
        y = np.sort(rng.integers(0, 12, n)).astype(float)
        if y[-1] == y[0]:
            y[-1] += 1
        internal = list(range(1, n - 1))
        rng.shuffle(internal)
        anchors = sorted([0, n - 1] + internal[: int(rng.integers(0, 4) + 1)])
        remaining = [i for i in range(n) if i not in anchors]
        if remaining:
            candidates = sorted(
                rng.choice(remaining, int(rng.integers(0, len(remaining) + 1)), replace=False)
            )
        else:
            candidates = []
        stations = [
            float(rng.choice([0.0, 0.2, 0.4, 0.7, 1.15, 2.0]))
            for _ in range(int(rng.integers(1, 4)))
        ]
        result = select_short_table(
            x, y, stations, anchors=anchors, candidates=candidates
        )
        brute = exhaustive_short_table(
            x, y, stations, anchors=anchors, candidates=candidates
        )
        if brute[0] is None:
            assert not result.solvable
        else:
            assert result.solvable
            assert result.minimum_points == brute[0]
            assert result.selected_ids == brute[1]


def test_verify_short_table_rechecks_library_output():
    comparisons = verify_short_table(SMALL_X, SMALL_Y, [0, 1, 2, 3, 4, 5, 7], [0.4, 1.15])
    assert [comparison.actual_id for comparison in comparisons] == [1, 3]
    assert all(comparison.passed for comparison in comparisons)


def test_invalid_input_is_rejected():
    with pytest.raises(ShortTableError):
        select_short_table([0, 2, 1], [0, 1, 2], [1.0])
    with pytest.raises(ShortTableError):
        select_short_table([0, 1, 2], [0, 2, 1], [1.0])
    with pytest.raises(ShortTableError):
        select_short_table([0, 1, 2], [1, 1, 1], [1.0])
    with pytest.raises(ShortTableError):
        select_short_table([0, 1], [0, 1], [1.0], capacity=-1)
    with pytest.raises(ShortTableError):
        select_short_table([0, 1, 2], [0, 1, 2], [])


def test_expected_target_must_be_selectable():
    x, y = _custom_plateau()
    # Point 2 is forbidden by an explicit candidate list, so an expectation on
    # it can never be reproduced.
    result = select_short_table(
        x, y, [{"S": 0.4, "expected": 2}], candidates=[1, 4, 6]
    )
    assert result.status == "unsatisfiable"
    assert result.solvable is False


def test_large_table_does_not_enumerate_subsets():
    n = 3000
    x = np.arange(n, dtype=float)
    y = 200 * np.log1p(x / 10)
    for center in range(200, 3000, 200):
        y += 0.8 * np.exp(-((x - center) / 3) ** 2)
    y = np.maximum.accumulate(y)

    targets = {
        S: int(KneeLocator(x, y, S=S, curve="concave", direction="increasing").knee)
        for S in (0.001, 0.8)
    }
    assert targets[0.001] != targets[0.8]

    candidates = sorted(set(range(380, 400)) | set(range(500, 520)))
    candidates = sorted(set(candidates) | set(targets.values()))[:36]
    anchors = sorted(set(range(n)) - set(candidates))

    result = select_short_table(
        x, y, [0.001, 0.8], anchors=anchors, candidates=candidates, capacity=100
    )
    assert result.solvable
    assert result.search["subsets_enumerated"] is False
    assert result.search["candidate_points"] == 36
    assert set(result.selected_ids) >= set(anchors)
    assert all(station.passed for station in result.stations)
    assert result.status == "capacity_exceeded"


def test_point_record_entry_point():
    values = [0, 9, 11, 16, 17, 18, 20, 29]
    points = [
        {
            "x": index,
            "y": value,
            "id": index,
            "role": "anchor" if index in (0, 7) else "candidate",
        }
        for index, value in enumerate(values)
    ]
    result = select_short_table_from_points(points, [0.4, 1.15], capacity=6)
    assert result.status == "capacity_exceeded"
    assert result.minimum_points == 7
    assert result.selected_ids == (0, 1, 2, 3, 4, 5, 7)
