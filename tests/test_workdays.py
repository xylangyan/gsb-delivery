#  holidays
#  --------
#  A fast, efficient Python library for generating country, province and state
#  specific sets of holidays on the fly. It aims to make determining whether a
#  specific date is a holiday as fast and flexible as possible.
#
#  Authors: Vacanza Team and individual contributors (see CONTRIBUTORS file)
#           dr-prodigy <dr.prodigy.github@gmail.com> (c) 2017-2023
#           ryanss <ryanssdev@icloud.com> (c) 2014-2017
#  Website: https://github.com/vacanza/holidays
#  License: MIT (see LICENSE file)

from datetime import date
import pickle
import sys
from time import perf_counter
from unittest import TestCase

from holidays import country_holidays, workday_calendar
from holidays.countries.china import China
from holidays.countries.taiwan import Taiwan
from holidays.workdays import (
    DateInterval,
    WorkdayCalendar,
    WorkdayReceipt,
    WorkdayReconciler,
)


class TestWorkdayCalendar(TestCase):
    def setUp(self):
        self.holidays = China(years=range(2024, 2026))
        self.calendar = workday_calendar(self.holidays)

    def _brute_force(
        self,
        calendar: WorkdayCalendar,
        start: date,
        workdays: int,
        *,
        end: date | None = None,
        working_endpoint: bool = False,
    ) -> list[date]:
        end = end or calendar.end
        dates = []
        day = start
        while day <= end:
            count = calendar.count(start, day)
            if count == workdays and (not working_endpoint or calendar.is_working_day(day)):
                dates.append(day)
            day = date.fromordinal(day.toordinal() + 1)
        return dates

    def test_working_day_status_and_explanations(self):
        self.assertTrue(self.calendar.is_working_day("2024-02-04"))
        self.assertFalse(self.calendar.is_working_day("2024-02-17"))

        evidence = self.calendar.explain("2024-02-04")
        self.assertTrue(evidence.weekend)
        self.assertTrue(evidence.weekend_workday)
        self.assertEqual(evidence.source, "CN")

        overridden = self.calendar.with_override("2024-02-04", working=False)
        self.assertFalse(overridden.is_working_day("2024-02-04"))
        self.assertEqual(overridden.explain("2024-02-04").override, False)

    def test_count_and_navigation(self):
        self.assertEqual(self.calendar.count("2024-02-04", "2024-02-17"), 6)
        self.assertEqual(self.calendar.count("2024-02-17", "2024-02-04"), 6)
        self.assertEqual(self.calendar.next_working_day("2024-02-04"), date(2024, 2, 5))
        self.assertEqual(self.calendar.previous_working_day("2024-02-18"), date(2024, 2, 9))

    def test_zero_result_is_a_plateau(self):
        result = self.calendar.find_end_dates("2024-02-04", 0)
        self.assertTrue(result.is_empty)

        result = self.calendar.find_end_dates("2024-02-04", 0, end="2024-02-04")
        self.assertEqual(result.intervals, ())

        result = self.calendar.find_end_dates("2024-12-28", 0)
        self.assertEqual(result.intervals, (DateInterval(date(2024, 12, 28), date(2024, 12, 29)),))
        self.assertTrue(result.is_ambiguous)
        self.assertEqual(result.dates, (date(2024, 12, 28), date(2024, 12, 29)))

    def test_find_end_dates_matches_brute_force(self):
        for start in (
            "2024-01-01",
            "2024-02-04",
            "2024-02-10",
            "2024-04-30",
            "2024-10-01",
        ):
            for workdays in (0, 1, 2, 5, 10, 20):
                expected = self._brute_force(self.calendar, date.fromisoformat(start), workdays)
                result = self.calendar.find_end_dates(start, workdays)
                self.assertEqual(result.dates, tuple(expected), (start, workdays))

        expected = self._brute_force(self.calendar, date(2024, 2, 4), 10, working_endpoint=True)
        self.assertEqual(
            self.calendar.find_end_dates("2024-02-04", 10, working_endpoint=True).dates,
            tuple(expected),
        )

    def test_end_bound_and_errors(self):
        result = self.calendar.find_end_dates("2024-12-28", 0, end="2024-12-29")
        self.assertEqual(result.dates, (date(2024, 12, 28), date(2024, 12, 29)))

        with self.assertRaises(ValueError):
            self.calendar.find_end_dates("2023-12-31", 0)
        with self.assertRaises(ValueError):
            self.calendar.find_end_dates("2024-01-01", -1)
        with self.assertRaises(TypeError):
            self.calendar.find_end_dates("2024-01-01", 1.5)
        with self.assertRaises(ValueError):
            DateInterval(date(2024, 1, 2), date(2024, 1, 1))

    def test_result_replay(self):
        result = self.calendar.find_end_dates("2024-12-28", 0)
        self.assertEqual(result.replay().intervals, result.intervals)
        self.assertTrue(result.verify())

        changed = self.calendar.with_override("2024-12-28", working=True)
        self.assertEqual(result.replay().intervals, result.intervals)
        self.assertTrue(result.verify())
        self.assertNotEqual(
            changed.find_end_dates("2024-12-28", 0).intervals,
            result.intervals,
        )

    def test_snapshot_pickles_for_replay(self):
        snapshot = self.calendar.snapshot()
        clone = pickle.loads(pickle.dumps(snapshot))
        self.assertEqual(clone.digest, snapshot.digest)
        self.assertEqual(
            clone.replay().find_end_dates("2024-12-28", 0).intervals,
            snapshot.query("2024-12-28", 0).intervals,
        )

    def test_snapshot_query_and_batch_override(self):
        snapshot = self.calendar.snapshot()
        self.assertEqual(
            snapshot.query("2024-02-04", 1).dates,
            self.calendar.find_end_dates("2024-02-04", 1).dates,
        )
        self.assertEqual(
            snapshot.with_overrides({"2024-02-04": False}).digest,
            snapshot.with_override("2024-02-04", working=False).digest,
        )

    def test_variable_weekend_entity(self):
        calendar = workday_calendar(Taiwan(years=range(1998, 2001)))
        self.assertTrue(calendar.is_weekend("1998-01-10"))
        self.assertTrue(calendar.is_weekend("1998-01-24"))
        self.assertFalse(calendar.is_weekend("1998-01-17"))
        replay = calendar.snapshot().replay()
        self.assertTrue(replay.is_weekend("1998-01-10"))
        self.assertFalse(replay.is_weekend("1998-01-17"))

    def test_snapshot_is_independent_and_replayable(self):
        snapshot = self.calendar.snapshot()
        self.assertEqual(
            snapshot.query("2024-02-04", 1).dates,
            self.calendar.find_end_dates("2024-02-04", 1).dates,
        )
        replay = snapshot.replay()
        self.assertEqual(
            replay.count("2024-01-01", "2024-12-31"),
            self.calendar.count("2024-01-01", "2024-12-31"),
        )

        with_override = snapshot.with_override("2024-02-04", working=False)
        self.assertNotEqual(snapshot.digest, with_override.digest)
        self.assertEqual(
            snapshot.with_overrides({"2024-02-04": False}).digest,
            with_override.digest,
        )
        self.assertTrue(snapshot.replay().is_working_day("2024-02-04"))
        self.assertFalse(with_override.replay().is_working_day("2024-02-04"))

    def test_receipts_report_support_and_conflicts(self):
        supported = WorkdayReceipt.working_on("2024-02-04")
        verification = supported.verify(self.calendar)
        self.assertTrue(verification)
        self.assertEqual(verification.supporting_dates, (date(2024, 2, 4),))

        conflicting = WorkdayReceipt.working_on("2024-02-17")
        verification = conflicting.verify(self.calendar)
        self.assertFalse(verification)
        self.assertEqual(verification.conflicting_dates, (date(2024, 2, 17),))

        span = WorkdayReceipt.observed_span("2024-02-04", "2024-02-17", 6)
        verification = span.verify(self.calendar)
        self.assertTrue(verification)
        self.assertEqual(verification.actual_workdays, 6)

        span = WorkdayReceipt.observed_span("2024-02-04", "2024-02-17", 7)
        verification = span.verify(self.calendar)
        self.assertFalse(verification)
        self.assertTrue(verification.conflicting_dates)

    def test_receipt_validation(self):
        with self.assertRaises(ValueError):
            WorkdayReceipt()
        with self.assertRaises(ValueError):
            WorkdayReceipt(date="2024-01-01")
        with self.assertRaises(ValueError):
            WorkdayReceipt(date="2024-01-01", working=True, start="2024-01-01")
        with self.assertRaises(ValueError):
            WorkdayReceipt.observed_span("2024-01-02", "2024-01-01", 1)
        with self.assertRaises(ValueError):
            WorkdayReceipt.observed_span("2024-01-01", "2024-01-02", -1)


class TestWorkdayReconciler(TestCase):
    def setUp(self):
        self.cn = workday_calendar(China(years=range(2024, 2026)))
        self.other = self.cn.with_override("2024-02-04", working=False)
        self.reconciler = WorkdayReconciler(
            [self.cn, self.other],
            labels=["national", "market"],
        )

    def test_requires_one_to_one_labels(self):
        with self.assertRaises(ValueError):
            WorkdayReconciler([self.cn], labels=["a", "b"])
        with self.assertRaises(ValueError):
            WorkdayReconciler([])
        with self.assertRaises(ValueError):
            WorkdayReconciler([self.cn, self.other], labels=["a", "a"])
        with self.assertRaises(ValueError):
            WorkdayReconciler(
                [
                    workday_calendar(China, start="2024-01-01", end="2024-12-31"),
                    workday_calendar(China, start="2025-01-01", end="2025-12-31"),
                ]
            )
        with self.assertRaises(ValueError):
            self.reconciler.only_working("unknown", "2024-01-01", "2024-12-31")

    def test_joint_intersection(self):
        result = self.reconciler.find_end_dates("2024-02-04", 2, end="2024-02-20")
        self.assertEqual(set(result.per_calendar), {"national", "market"})
        self.assertFalse(result.agreed_intervals)
        self.assertTrue(result.conflicting_intervals)
        self.assertEqual(result.signable_dates, ())
        self.assertEqual(
            result.only_working("national", "2024-02-04", "2024-02-10").__len__(),
            1,
        )

    def test_joint_any_mode(self):
        result = self.reconciler.find_end_dates("2024-02-04", 2, end="2024-02-20", mode="any")
        self.assertEqual(result.intervals, (DateInterval(date(2024, 2, 5), date(2024, 2, 6)),))
        self.assertEqual(result.count, 2)
        self.assertEqual(result.replay().intervals, result.intervals)
        self.assertTrue(result.verify())
        with self.assertRaises(ValueError):
            self.reconciler.find_end_dates("2024-02-04", 2, mode="none")

    def test_dates_only_one_location_works(self):
        intervals = self.reconciler.only_working("national", "2024-02-04", "2024-02-18")
        self.assertEqual(intervals, (DateInterval(date(2024, 2, 4), date(2024, 2, 4)),))
        self.assertEqual(self.reconciler.only_working("market", "2024-02-04", "2024-02-18"), ())

    def test_agreement_only_final_dates(self):
        self.assertEqual(
            self.reconciler.agreement("2024-02-04", "2024-02-04"),
            (),
        )
        self.assertEqual(
            self.reconciler.agreement("2024-02-05", "2024-02-09"),
            (DateInterval(date(2024, 2, 5), date(2024, 2, 9)),),
        )
        self.assertEqual(
            self.reconciler.any_working("2024-02-04", "2024-02-09"),
            (DateInterval(date(2024, 2, 4), date(2024, 2, 9)),),
        )

    def test_working_endpoint_replay(self):
        result = self.reconciler.find_end_dates(
            "2024-02-04", 2, end="2024-02-20", working_endpoint=True
        )
        self.assertEqual(result.replay().intervals, result.intervals)
        self.assertTrue(result.verify())

    def test_receipts_across_calendars(self):
        receipts = [
            WorkdayReceipt.working_on("2024-02-04"),
            WorkdayReceipt.working_on("2024-02-17"),
        ]
        verifications = self.reconciler.verify_receipts(receipts)
        self.assertEqual(set(verifications), {"national", "market"})


class TestWorkdayLongRange(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calendar = workday_calendar(country_holidays("CN", years=range(1901, 2101)))

    def test_short_range_parity(self):
        native = workday_calendar(China(years=range(1999, 2003)))
        for start, workdays in (
            ("2001-01-01", 0),
            ("2001-01-20", 3),
            ("2001-12-29", 2),
            ("2002-01-01", 0),
            ("2002-12-29", 0),
        ):
            self.assertEqual(
                native.find_end_dates(start, workdays, end="2002-12-31").dates,
                self.calendar.find_end_dates(start, workdays, end="2002-12-31").dates,
            )

    def test_memory_budget(self):
        self.assertLess(sys.getsizeof(self.calendar.snapshot().bits), 64 * 1024 * 1024)

    def test_override_matches_rebuilt_calendar(self):
        overrides = {"2001-12-29": False, "2024-02-04": False}
        rebuilt = workday_calendar(
            China(years=range(1901, 2101)),
            overrides=overrides,
        )
        incremental = self.calendar.with_overrides(overrides)
        for start, workdays in (
            ("2001-12-20", 0),
            ("2001-12-20", 3),
            ("2024-02-04", 1),
            ("1901-01-01", 1000),
        ):
            self.assertEqual(
                incremental.find_end_dates(start, workdays).intervals,
                rebuilt.find_end_dates(start, workdays).intervals,
            )

    def test_override_is_faster_than_full_rebuild(self):
        start = perf_counter()
        for _ in range(10):
            workday_calendar(country_holidays("CN", years=range(1901, 2101)))
        rebuild = perf_counter() - start

        start = perf_counter()
        adjusted = self.calendar.with_override("2024-02-04", working=False)
        adjusted.find_end_dates("2001-12-29", 2)
        incremental = perf_counter() - start

        self.assertLess(incremental, rebuild * 0.3)

    def test_full_range_query_is_fast(self):
        start = perf_counter()
        result = self.calendar.find_end_dates("1901-01-01", 1000)
        elapsed = perf_counter() - start
        self.assertLess(elapsed, 0.1)
        self.assertTrue(result.intervals)
