import pytest
from pandas import Timedelta, Timestamp

import adtk.calibration as calib

BASE = Timestamp("2026-11-30 10:00:00")


def t(minutes):
    return BASE + Timedelta(minutes=minutes)


EVENTS = {
    "A": [(t(0), t(26))],
    "B": [(t(0), t(10)), (t(14), t(24))],
    "C": [(t(-1), t(9)), (t(13), t(23))],
}
SHIFT = (t(0), t(26))
CALIBRATION = {
    "offsets": {
        "B": (Timedelta(0), Timedelta(minutes=2)),
        "C": (Timedelta(0), Timedelta(minutes=3)),
    },
    "offset_diffs": [
        ("C", "B", Timedelta(minutes=1), Timedelta(minutes=1))
    ],
}


def test_gap_13min_no_pairing():
    review = calib.review_paired_events(
        EVENTS, SHIFT, Timedelta(minutes=13), CALIBRATION
    )
    assert review.status == calib.STATUS_NO_FEASIBLE_START
    assert review.feasible_ranges == []
    assert review.confirmable_ranges == []


def test_gap_14min_feasible_but_not_confirmable():
    review = calib.review_paired_events(
        EVENTS, SHIFT, Timedelta(minutes=14), CALIBRATION
    )
    assert review.status == calib.STATUS_OK
    assert review.feasible_ranges == [(t(0), t(2))]
    assert review.confirmable_ranges == []


def test_gap_14min_fixed_offset_confirmable():
    calibration = {
        "offsets": {
            "B": (Timedelta(minutes=1), Timedelta(minutes=1)),
            "C": (Timedelta(0), Timedelta(minutes=3)),
        },
        "offset_diffs": [
            ("C", "B", Timedelta(minutes=1), Timedelta(minutes=1))
        ],
    }
    review = calib.review_paired_events(
        EVENTS, SHIFT, Timedelta(minutes=14), calibration
    )
    assert review.status == calib.STATUS_OK
    assert review.feasible_ranges == [(t(1), t(1))]
    assert review.confirmable_ranges == [(t(1), t(1))]

    certificate = review.witness(t(1))
    assert certificate["start"] == t(1)
    assert certificate["offsets"] == {
        "A": Timedelta(0),
        "B": Timedelta(minutes=1),
        "C": Timedelta(minutes=2),
    }
    first, second = certificate["segments"]
    assert first["start"] == t(1)
    assert first["end"] == t(11)
    assert first["events"] == {
        "A": [(t(0), t(26))],
        "B": [(t(0), t(10))],
        "C": [(t(-1), t(9))],
    }
    assert second["start"] == t(15)
    assert second["end"] == t(25)
    assert second["events"] == {
        "A": [(t(0), t(26))],
        "B": [(t(14), t(24))],
        "C": [(t(13), t(23))],
    }


def test_witness_of_infeasible_start():
    review = calib.review_paired_events(
        EVENTS, SHIFT, Timedelta(minutes=14), CALIBRATION
    )
    with pytest.raises(ValueError):
        review.witness(t(3))


def test_inconsistent_calibration_sheet():
    calibration = {
        "offsets": {
            "B": (Timedelta(0), Timedelta(minutes=2)),
            "C": (Timedelta(minutes=5), Timedelta(minutes=6)),
        },
        "offset_diffs": [
            ("C", "B", Timedelta(minutes=1), Timedelta(minutes=1))
        ],
    }
    review = calib.review_paired_events(
        EVENTS, SHIFT, Timedelta(minutes=14), calibration
    )
    assert review.status == calib.STATUS_CALIBRATION_INFEASIBLE
    assert review.feasible_ranges == []
    assert review.confirmable_ranges == []


def test_single_nanosecond_feasible_start():
    # A lone feasible instant must not be missed: coverage pins the start
    # to exactly one nanosecond.
    events = {"P": [(BASE, BASE + Timedelta(minutes=10))]}
    shift = (BASE, BASE + Timedelta(minutes=20))
    review = calib.review_paired_events(
        events, shift, Timedelta(0), {}, duration=Timedelta(minutes=10)
    )
    assert review.status == calib.STATUS_OK
    assert review.feasible_ranges == [(BASE, BASE)]
    assert review.confirmable_ranges == [(BASE, BASE)]
    certificate = review.witness(BASE)
    assert certificate["offsets"] == {"P": Timedelta(0)}


def test_nanosecond_wide_range():
    # A feasible range a few nanoseconds wide is reported exactly.
    events = {"P": [(BASE, BASE + Timedelta(minutes=10) + Timedelta(5))]}
    shift = (BASE, BASE + Timedelta(minutes=20) + Timedelta(5))
    review = calib.review_paired_events(
        events, shift, Timedelta(0), {}, duration=Timedelta(minutes=10)
    )
    assert review.feasible_ranges == [(BASE, BASE + Timedelta(5))]


def test_adjacent_intervals_are_joined():
    # Two adjacent intervals without gap jointly cover a segment.
    events = {
        "P": [
            (BASE, BASE + Timedelta(minutes=5)),
            (BASE + Timedelta(minutes=5), BASE + Timedelta(minutes=10)),
        ]
    }
    shift = (BASE, BASE + Timedelta(minutes=20))
    review = calib.review_paired_events(
        events, shift, Timedelta(0), {}, duration=Timedelta(minutes=10)
    )
    assert review.feasible_ranges == [(BASE, BASE)]
    certificate = review.witness(BASE)
    assert len(certificate["segments"][0]["events"]["P"]) == 2


def test_segment_outside_shift():
    events = {"P": [(BASE, BASE + Timedelta(minutes=30))]}
    shift = (BASE, BASE + Timedelta(minutes=5))
    review = calib.review_paired_events(
        events, shift, Timedelta(0), {}, duration=Timedelta(minutes=10)
    )
    assert review.status == calib.STATUS_NO_FEASIBLE_START
    assert review.feasible_ranges == []


def test_uncalibrated_probe_defaults_to_zero_offset():
    # Probe "Q" is absent from the sheet and treated as synchronized.
    events = {
        "P": [(BASE, BASE + Timedelta(minutes=10))],
        "Q": [(BASE, BASE + Timedelta(minutes=10))],
    }
    shift = (BASE, BASE + Timedelta(minutes=20))
    calibration = {
        "offsets": {"P": (Timedelta(minutes=1), Timedelta(minutes=1))}
    }
    review = calib.review_paired_events(
        events, shift, Timedelta(0), calibration
    )
    # P is shifted by 1 minute, Q is not: no start can be covered by both.
    assert review.status == calib.STATUS_NO_FEASIBLE_START
