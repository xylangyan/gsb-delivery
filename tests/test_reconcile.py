"""Tests for the offline meter-reading reconciliation module."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

import pytest

from pyluach import dates
from pyluach.reconcile import (
    BucketRange,
    InfeasibleError,
    Reading,
    Reconciler,
    SegmentReading,
    Sunset,
)


@pytest.fixture
def tz():
    return ZoneInfo('Asia/Jerusalem')


def sunset(day, tz, hour=17):
    return Sunset(
        day, datetime(day.year, day.month, day.day, hour, 0, tzinfo=tz),
        f'ledger {day.isoformat()}',
    )


def sunsets(tz, first, count=3):
    return [sunset(first + timedelta(days=offset), tz)
            for offset in range(count)]


def heb(day):
    return dates.GregorianDate(*day.timetuple()[:3]).to_heb()


def example(tz, uniform=False, segments=()):
    reading = Reading(
        'M-1', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
        datetime(2026, 6, 2, 2, 0, tzinfo=tz), 20,
        uniform=uniform, note='meter card',
    )
    return Reconciler(
        tz, [reading], segments=segments,
        sunsets=sunsets(tz, date(2026, 5, 31)),
    )


def qc_segments(tz):
    return [
        SegmentReading('QC-pre', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
                       datetime(2026, 6, 1, 17, 0, tzinfo=tz), 9),
        SegmentReading('QC-evening', datetime(2026, 6, 1, 17, 0, tzinfo=tz),
                       datetime(2026, 6, 2, 0, 0, tzinfo=tz), 8),
        SegmentReading('QC-after', datetime(2026, 6, 2, 0, 0, tzinfo=tz),
                       datetime(2026, 6, 2, 2, 0, tzinfo=tz), 3),
    ]


class TestNoUniformAssumption:
    def test_ranges_cover_zero_to_total(self, tz):
        rec = example(tz)
        day = date(2026, 6, 1)
        result = rec.ranges(
            civil_dates=[day, day + timedelta(days=1)],
            hebrew_dates=[heb(day), heb(day + timedelta(days=1))],
        )
        assert len(result) == 4
        for item in result:
            assert isinstance(item, BucketRange)
            assert item.minimum == 0
            assert item.maximum == 20
            assert not item.exact
            assert 'no uniform split' in item.reason

    def test_sunset_split_ranges(self, tz):
        rec = example(tz)
        before = rec.span_bucket(
            datetime(2026, 6, 1, 16, 0, tzinfo=tz),
            datetime(2026, 6, 1, 17, 0, tzinfo=tz), 'before sunset',
        )
        after = rec.span_bucket(
            datetime(2026, 6, 1, 17, 0, tzinfo=tz),
            datetime(2026, 6, 2, 2, 0, tzinfo=tz), 'after sunset',
        )
        ranges = rec.ranges(
            civil_dates=[date(2026, 6, 1), date(2026, 6, 2)],
            buckets=[before, after],
        )
        assert [(item.minimum, item.maximum) for item in ranges] == [
            (0, 20), (0, 20), (0, 20), (0, 20),
        ]

    def test_ranges_tighten_with_all_buckets(self, tz):
        rec = example(tz)
        ranges = rec.ranges(
            civil_dates=[date(2026, 6, 1), date(2026, 6, 2)],
        )
        assert [(item.minimum, item.maximum) for item in ranges] == [
            (0, 20), (0, 20),
        ]

    def test_uniform_reading_is_determined(self, tz):
        rec = example(tz, uniform=True)
        ranges = rec.ranges(civil_dates=[date(2026, 6, 1)])
        item = ranges[0]
        assert item.exact
        assert item.minimum == item.maximum
        assert item.minimum == Fraction(16, 1)

    def test_uniform_splits_by_elapsed_time(self, tz):
        rec = example(tz, uniform=True)
        result = rec.allocate(
            civil_dates=[date(2026, 6, 1), date(2026, 6, 2)])
        assert result.civil()[date(2026, 6, 1)] == Fraction(16, 1)
        assert result.civil()[date(2026, 6, 2)] == Fraction(4, 1)


class TestProposedReports:
    def test_simultaneous_civil_and_hebrew_sums(self, tz):
        rec = example(tz)
        day1, day2 = date(2026, 6, 1), date(2026, 6, 2)
        checked = rec.check_reports(
            {day1: 17, day2: 3}, {heb(day1): 17, heb(day2): 3},
        )
        assert checked.status == 'feasible'
        assert checked.civil_status == 'feasible'
        assert checked.hebrew_status == 'feasible'

    def test_incompatible_sums_report_touched_readings(self, tz):
        rec = example(tz)
        day1, day2 = date(2026, 6, 1), date(2026, 6, 2)
        checked = rec.check_reports(
            {day1: 17, day2: 3}, {heb(day1): 3, heb(day2): 3},
        )
        assert checked.status == 'infeasible'
        assert checked.civil_status == 'feasible'
        assert checked.hebrew_status == 'infeasible'
        assert checked.conflicting_sums
        assert {item.source for item in checked.touched} == {'M-1'}
        assert checked.touched[0].amount == 20

    def test_quality_control_segment_makes_example_exact(self, tz):
        rec = example(tz, segments=qc_segments(tz))
        day1, day2 = date(2026, 6, 1), date(2026, 6, 2)
        before = rec.span_bucket(
            datetime(2026, 6, 1, 16, 0, tzinfo=tz),
            datetime(2026, 6, 1, 17, 0, tzinfo=tz), 'before sunset',
        )
        ranges = rec.ranges(civil_dates=[day1, day2], buckets=[before])
        assert [(item.minimum, item.maximum) for item in ranges] == [
            (17, 17), (3, 3), (9, 9),
        ]
        checked = rec.check_reports(
            {day1: 17, day2: 3}, {heb(day1): 9, heb(day2): 11},
        )
        assert checked.status == 'feasible'
        allocation = rec.allocate(
            civil_totals={day1: 17, day2: 3},
            hebrew_totals={heb(day1): 9, heb(day2): 11},
        )
        assert allocation.civil() == {day1: 17, day2: 3}
        assert allocation.hebrew() == {heb(day1): 9, heb(day2): 11}
        assert all(item.determined for item in allocation.totals)

    def test_conflicting_proposals_keep_sane_ranges(self, tz):
        evening_start = datetime(2026, 6, 1, 17, 0, tzinfo=tz)
        midnight = datetime(2026, 6, 2, 0, 0, tzinfo=tz)
        rec = example(tz, segments=[
            SegmentReading('QC-evening', evening_start, midnight, 8),
            SegmentReading('QC-after', midnight,
                           datetime(2026, 6, 2, 2, 0, tzinfo=tz), 3),
        ])
        day1, day2 = date(2026, 6, 1), date(2026, 6, 2)
        checked = rec.check_reports(
            {day1: 17, day2: 3}, {heb(day1): 17, heb(day2): 3},
        )
        assert checked.status == 'infeasible'
        for item in checked.ranges:
            assert item.maximum is not None
            assert item.minimum <= item.maximum

    def test_conflicting_segments_are_touched(self, tz):
        segments = [
            SegmentReading('QC-a', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
                           datetime(2026, 6, 1, 17, 0, tzinfo=tz), 9),
            SegmentReading('QC-b', datetime(2026, 6, 1, 17, 0, tzinfo=tz),
                           datetime(2026, 6, 2, 0, 0, tzinfo=tz), 9),
            SegmentReading('QC-c', datetime(2026, 6, 2, 0, 0, tzinfo=tz),
                           datetime(2026, 6, 2, 2, 0, tzinfo=tz), 3),
        ]
        rec = example(tz, segments=segments)
        checked = rec.check_reports({date(2026, 6, 1): 17})
        assert checked.status == 'infeasible'
        assert {'M-1', 'QC-a', 'QC-b'} <= {
            item.source for item in checked.touched
        }


class TestDaylightSaving:
    def test_fall_back_uses_real_elapsed_time(self):
        tz = ZoneInfo('America/New_York')
        reading = Reading(
            'DST', datetime(2026, 10, 31, 22, 0, tzinfo=tz),
            datetime(2026, 11, 1, 3, 0, tzinfo=tz), 20, uniform=True,
        )
        rec = Reconciler(
            tz, [reading], sunsets=sunsets(tz, date(2026, 10, 30), 4),
        )
        oct31, nov1 = date(2026, 10, 31), date(2026, 11, 1)
        ranges = rec.ranges(civil_dates=[oct31, nov1])
        assert ranges[0].minimum == Fraction(20, 3)
        assert ranges[1].minimum == Fraction(40, 3)
        allocation = rec.allocate(civil_dates=[oct31, nov1])
        assert allocation.civil()[oct31] == Fraction(20, 3)
        assert allocation.civil()[nov1] == Fraction(40, 3)

    def test_post_midnight_fall_back_reading(self):
        tz = ZoneInfo('America/New_York')
        start = datetime(2026, 11, 1, 0, 30, tzinfo=tz, fold=0)
        reading = Reading('DST-midnight', start,
                          datetime(2026, 11, 1, 2, 30, tzinfo=tz), 30)
        rec = Reconciler(
            tz, [reading], sunsets=sunsets(tz, date(2026, 10, 31)),
        )
        bucket = rec.civil_bucket(date(2026, 11, 1))
        elapsed = (bucket.end.astimezone(ZoneInfo('UTC'))
                   - bucket.start.astimezone(ZoneInfo('UTC')))
        assert elapsed == timedelta(hours=25)
        ranges = rec.ranges(civil_dates=[date(2026, 11, 1)])
        assert (ranges[0].minimum, ranges[0].maximum) == (30, 30)

    def test_local_wall_clock_would_be_short(self):
        tz = ZoneInfo('America/New_York')
        start = datetime(2026, 11, 1, 0, 0, tzinfo=tz)
        end = datetime(2026, 11, 1, 3, 0, tzinfo=tz)
        reading = Reading('DST', start, end, 20, uniform=True)
        rec = Reconciler(
            tz, [reading], sunsets=sunsets(tz, date(2026, 10, 30), 4),
        )
        before = rec.span_bucket(start, datetime(2026, 11, 1, 2, 0,
                                                 tzinfo=tz), 'before')
        after = rec.span_bucket(datetime(2026, 11, 1, 2, 0, tzinfo=tz),
                                end, 'after')
        ranges = rec.ranges(buckets=[before, after])
        assert [(item.minimum, item.maximum) for item in ranges] == [
            (15, 15), (5, 5),
        ]


class TestMissingSunset:
    def test_missing_receipt_marks_hebrew_unavailable(self, tz):
        missing = [
            sunset(date(2026, 5, 31), tz), sunset(date(2026, 6, 1), tz),
            Sunset(date(2026, 6, 2), None, 'no receipt'),
        ]
        reading = Reading(
            'M-1', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
            datetime(2026, 6, 2, 2, 0, tzinfo=tz), 20,
        )
        rec = Reconciler(tz, [reading], sunsets=missing)
        bucket = rec.hebrew_bucket(heb(date(2026, 6, 2)))
        assert not bucket.available
        assert bucket.start is None and bucket.end is None
        assert 'missing boundary' in bucket.reason
        assert '2026-06-02' in bucket.reason
        ranges = rec.ranges(hebrew_dates=[heb(date(2026, 6, 2))])
        assert not ranges[0].available
        assert ranges[0].minimum is None
        assert ranges[0].maximum is None

    def test_civil_table_still_feasible(self, tz):
        missing = [
            sunset(date(2026, 5, 31), tz), sunset(date(2026, 6, 1), tz),
            Sunset(date(2026, 6, 2), None, 'no receipt'),
        ]
        reading = Reading(
            'M-1', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
            datetime(2026, 6, 2, 2, 0, tzinfo=tz), 20,
        )
        rec = Reconciler(tz, [reading], sunsets=missing)
        checked = rec.check_reports(
            {date(2026, 6, 1): 17, date(2026, 6, 2): 3},
            {heb(date(2026, 6, 2)): 3},
        )
        assert checked.status == 'indeterminate'
        assert checked.civil_status == 'feasible'
        assert checked.hebrew_status == 'indeterminate'
        assert checked.missing_boundaries
        assert '2026-06-02' in checked.missing_boundaries[0]

    def test_does_not_reuse_previous_boundary(self, tz):
        only_previous = [sunset(date(2026, 5, 31), tz),
                         sunset(date(2026, 6, 1), tz)]
        reading = Reading(
            'M-1', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
            datetime(2026, 6, 2, 2, 0, tzinfo=tz), 20,
        )
        rec = Reconciler(tz, [reading], sunsets=only_previous)
        bucket = rec.hebrew_bucket(heb(date(2026, 6, 2)))
        assert not bucket.available
        assert 'missing boundary' in bucket.reason
        assert bucket.start is None

    def test_civil_allocation_survives_missing_sunset(self, tz):
        reading = Reading(
            'M-1', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
            datetime(2026, 6, 2, 2, 0, tzinfo=tz), 20,
        )
        rec = Reconciler(tz, [reading], sunsets=[])
        day = date(2026, 6, 1)
        allocation = rec.allocate(civil_dates=[day])
        assert allocation.civil()[day] == 20
        assert not allocation.hebrew_totals


class TestAllocation:
    def test_one_shared_allocation_for_both_tables(self, tz):
        rec = example(tz, segments=qc_segments(tz))
        day1, day2 = date(2026, 6, 1), date(2026, 6, 2)
        allocation = rec.allocate(
            civil_totals={day1: 17, day2: 3},
            hebrew_totals={heb(day1): 9, heb(day2): 11},
        )
        assert sum(item.amount for item in allocation.segments) \
            == Fraction(20, 1)
        assert allocation.civil() == {day1: 17, day2: 3}
        assert allocation.hebrew() == {heb(day1): 9, heb(day2): 11}

    def test_allocation_evidence_names_sources(self, tz):
        rec = example(tz, segments=qc_segments(tz))
        allocation = rec.allocate(
            civil_dates=[date(2026, 6, 1), date(2026, 6, 2)],
        )
        item = allocation.civil_totals[date(2026, 6, 1)]
        assert any('M-1' in text for text in item.evidence)
        assert any('QC-pre' in text for text in item.evidence)

    def test_undetermined_is_marked(self, tz):
        rec = example(tz)
        allocation = rec.allocate(civil_dates=[date(2026, 6, 1)])
        item = allocation.civil_totals[date(2026, 6, 1)]
        assert not item.determined
        assert item.minimum == 0
        assert item.maximum == 20

    def test_infeasible_raises_with_certificate(self, tz):
        rec = example(tz)
        with pytest.raises(InfeasibleError) as error:
            rec.allocate(hebrew_totals={
                heb(date(2026, 6, 1)): 11,
                heb(date(2026, 6, 2)): 11,
            })
        assert error.value.result.status == 'infeasible'
        assert error.value.result.conflicting_sums


class TestValidation:
    def test_overlapping_readings_rejected(self, tz):
        first = Reading(
            'A', datetime(2026, 6, 1, 10, 0, tzinfo=tz),
            datetime(2026, 6, 1, 12, 0, tzinfo=tz), 5,
        )
        second = Reading(
            'B', datetime(2026, 6, 1, 11, 0, tzinfo=tz),
            datetime(2026, 6, 1, 13, 0, tzinfo=tz), 5,
        )
        with pytest.raises(ValueError):
            Reconciler(tz, [first, second])

    def test_segment_outside_reading_rejected(self, tz):
        segment = SegmentReading(
            'QC', datetime(2026, 6, 2, 3, 0, tzinfo=tz),
            datetime(2026, 6, 2, 4, 0, tzinfo=tz), 1,
        )
        with pytest.raises(ValueError):
            Reconciler(tz, [example(tz).readings[0]], segments=[segment])

    def test_negative_total_rejected(self, tz):
        with pytest.raises(ValueError):
            Reading('A', datetime(2026, 6, 1, 10, 0, tzinfo=tz),
                    datetime(2026, 6, 1, 12, 0, tzinfo=tz), -1)

    def test_ambiguous_naive_local_time_rejected(self):
        tz = ZoneInfo('America/New_York')
        with pytest.raises(ValueError):
            Reconciler(tz, [Reading(
                'A', datetime(2026, 11, 1, 0, 30),
                datetime(2026, 11, 1, 1, 30), 5,
            )])

    def test_decimal_amounts_are_exact(self, tz):
        reading = Reading(
            'A', datetime(2026, 6, 1, 10, 0, tzinfo=tz),
            datetime(2026, 6, 1, 12, 0, tzinfo=tz), Decimal('2.5'),
        )
        assert reading.total == Fraction(5, 2)

    def test_sunset_must_be_on_its_date(self, tz):
        wrong = Sunset(
            date(2026, 6, 1), datetime(2026, 6, 2, 17, 0, tzinfo=tz),
            'typo',
        )
        with pytest.raises(ValueError):
            Reconciler(tz, [example(tz).readings[0]], sunsets=[wrong])
