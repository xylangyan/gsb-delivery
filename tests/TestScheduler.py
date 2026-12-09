# -*- coding: utf-8 -*-
"""Unit tests for the scheduling service built on parsedatetime."""
import random
import unittest
from datetime import date

from scheduler import ANCHOR, CLAMPED, SchedulingService, parse_date
from scheduler import calendar_rules as rules


class testArithmetic(unittest.TestCase):

    def test_add_months_clamped(self):
        self.assertEqual(rules.add_months_clamped(2019, 1, 31, 1),
                         (2019, 2, 28))
        self.assertEqual(rules.add_months_clamped(2020, 1, 31, 1),
                         (2020, 2, 29))   # leap year
        self.assertEqual(rules.add_months_clamped(2019, 3, 31, 1),
                         (2019, 4, 30))
        self.assertEqual(rules.add_months_clamped(2019, 1, 31, 14),
                         (2020, 3, 31))
        self.assertEqual(rules.add_months_clamped(2019, 12, 15, 2),
                         (2020, 2, 15))

    def test_ordinal_matches_datetime(self):
        rng = random.Random(7)
        for _ in range(500):
            year = rng.randint(1900, 2100)
            month = rng.randint(1, 12)
            day = rng.randint(1, rules.month_length(year, month))
            ym = rules.ym_of(year, month)
            self.assertEqual(rules.ordinal_of_ym(ym, day),
                             date(year, month, day).toordinal())

    def test_fast_check_matches_naive_generator(self):
        rng = random.Random(1109)
        for _ in range(3000):
            start_year = rng.randint(1990, 2020)
            start_month = rng.randint(1, 12)
            start_day = rng.randint(1, rules.month_length(start_year,
                                                          start_month))
            segments = [date(start_year, start_month, start_day)]
            for _ in range(rng.randint(0, 2)):
                last = segments[-1]
                bump_year = last.year + rng.randint(1, 5)
                bump_month = rng.randint(1, 12)
                bump_day = rng.randint(1, rules.month_length(bump_year,
                                                             bump_month))
                segments.append(date(bump_year, bump_month, bump_day))
            seg_ords = tuple(sorted(d.toordinal() for d in segments))
            interval = rng.randint(1, 48)
            convention = rng.choice(rules.CONVENTIONS)
            limit = seg_ords[0] + rng.randint(1, 45) * 366
            naive = set(rules.iter_due_ordinals(seg_ords, interval,
                                                convention, limit))
            for _ in range(6):
                target = rng.randint(seg_ords[0] - 30, limit + 30)
                self.assertEqual(
                    rules.is_due_on(seg_ords, interval, convention, target),
                    target in naive,
                    'mismatch: %s interval=%d segments=%r target=%s'
                    % (convention, interval, segments,
                       date.fromordinal(target)))


class testConventions(unittest.TestCase):

    def setUp(self):
        self.svc = SchedulingService()

    def test_clamped_rolls_from_actual_month_end(self):
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2019, 6, 1))
        self.assertEqual(self.svc.due_dates('p'), [
            date(2019, 1, 31), date(2019, 2, 28), date(2019, 3, 28),
            date(2019, 4, 28), date(2019, 5, 28),
        ])

    def test_anchor_rolls_from_segment_start(self):
        self.svc.add_plan('p', date(2019, 1, 31), 1, ANCHOR,
                          end=date(2019, 6, 1))
        self.assertEqual(self.svc.due_dates('p'), [
            date(2019, 1, 31), date(2019, 2, 28), date(2019, 3, 31),
            date(2019, 4, 30), date(2019, 5, 31),
        ])

    def test_leap_year_february(self):
        self.svc.add_plan('c', date(2020, 1, 31), 1, CLAMPED,
                          end=date(2020, 4, 1))
        self.svc.add_plan('a', date(2020, 1, 31), 1, ANCHOR,
                          end=date(2020, 4, 1))
        self.assertEqual(self.svc.due_dates('c'), [
            date(2020, 1, 31), date(2020, 2, 29), date(2020, 3, 29)])
        self.assertEqual(self.svc.due_dates('a'), [
            date(2020, 1, 31), date(2020, 2, 29), date(2020, 3, 31)])

    def test_later_segment_same_day_earlier_segment_differs(self):
        # After a restart both conventions agree (后段同日); before the
        # restart they differ (前段不同).
        self.svc.add_plan('u', date(2019, 1, 31), 1, convention=None,
                          end=date(2020, 1, 1))
        self.svc.apply_restart('r1', 'u', date(2019, 6, 15))
        early = self.svc.query(date(2019, 3, 31))
        self.assertEqual((early.min_due, early.max_due), (0, 1))
        early_clamped = self.svc.query(date(2019, 3, 28))
        self.assertEqual((early_clamped.min_due, early_clamped.max_due),
                         (0, 1))
        late = self.svc.query(date(2019, 8, 15))
        self.assertEqual((late.min_due, late.max_due), (1, 1))


class testReceipts(unittest.TestCase):

    def setUp(self):
        self.svc = SchedulingService()

    def test_named_slip_pins_convention(self):
        self.svc.add_plan('u', date(2019, 1, 31), 1, convention=None,
                          end=date(2020, 1, 1))
        # 2019-03-31 is a due date only under the ANCHOR convention.
        self.svc.add_receipt('slip-1', date(2019, 3, 31), plan_id='u')
        self.assertEqual(self.svc.feasible_conventions('u'), [ANCHOR])
        result = self.svc.query(date(2019, 3, 31))
        self.assertEqual((result.min_due, result.max_due), (1, 1))
        named = [e for e in result.evidence if e['kind'] == 'named']
        self.assertEqual(len(named), 1)
        self.assertEqual(named[0]['receipt'], 'slip-1')
        self.assertEqual(named[0]['plan'], 'u')
        self.assertTrue(named[0]['basis'])
        clamped_day = self.svc.query(date(2019, 3, 28))
        self.assertEqual((clamped_day.min_due, clamped_day.max_due), (0, 0))

    def test_missing_slip_evidence(self):
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2019, 6, 1))
        result = self.svc.query(date(2019, 2, 28))
        missing = [e for e in result.evidence if e['kind'] == 'missing']
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]['plan'], 'p')
        self.assertIn('no named slip', missing[0]['basis'])

    def test_registered_but_missing_paper_slip(self):
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2019, 6, 1))
        self.svc.add_receipt('ghost', date(2019, 2, 28), plan_id='p',
                             slip_present=False)
        result = self.svc.query(date(2019, 2, 28))
        kinds = [e['kind'] for e in result.evidence]
        self.assertIn('missing_slip', kinds)
        # the missing slip settles nothing: the period is still missing
        self.assertIn('missing', kinds)

    def test_named_slip_mismatch_conflict(self):
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2019, 6, 1))
        # 2019-03-31 is not a CLAMPED due date for this plan.
        self.svc.add_receipt('bad', date(2019, 3, 31), plan_id='p')
        result = self.svc.query(date(2019, 3, 31))
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual(conflict['kind'], 'named_mismatch')
        self.assertEqual(conflict['receipts'], ['bad'])
        self.assertEqual(conflict['plans'], ['p'])

    def test_anonymous_contention_over_one_real_period(self):
        # Two same-day anonymous slips each match the plan on their own,
        # but together they contend for the same real period.
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2019, 6, 1))
        self.svc.add_receipt('anon-1', date(2019, 2, 28))
        self.svc.add_receipt('anon-2', date(2019, 2, 28))
        result = self.svc.query(date(2019, 2, 28))
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual(conflict['kind'], 'contention')
        self.assertEqual(sorted(conflict['receipts']), ['anon-1', 'anon-2'])
        self.assertEqual(conflict['plans'], ['p'])
        # each slip alone would be attributable
        solo = SchedulingService()
        solo.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                      end=date(2019, 6, 1))
        solo.add_receipt('anon-1', date(2019, 2, 28))
        solo_result = solo.query(date(2019, 2, 28))
        self.assertEqual(solo_result.conflicts, [])
        attributions = [s['attribution']
                        for c in solo_result.components
                        for s in c['solutions']]
        self.assertEqual(attributions, [{'anon-1': 'p'}])

    def test_anonymous_attributions_enumerated(self):
        svc = SchedulingService()
        svc.add_plan('a', date(2019, 1, 31), 1, CLAMPED, end=date(2019, 6, 1))
        svc.add_plan('b', date(2019, 2, 28), 1, ANCHOR, end=date(2019, 6, 1))
        svc.add_receipt('anon-1', date(2019, 2, 28))
        svc.add_receipt('anon-2', date(2019, 2, 28))
        result = svc.query(date(2019, 2, 28))
        self.assertEqual(result.conflicts, [])
        self.assertEqual((result.min_due, result.max_due), (2, 2))
        attributions = sorted(
            tuple(sorted(s['attribution'].items()))
            for c in result.components for s in c['solutions'])
        self.assertEqual(attributions, [
            (('anon-1', 'a'), ('anon-2', 'b')),
            (('anon-1', 'b'), ('anon-2', 'a')),
        ])

    def test_unattributable_anonymous_slip(self):
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2019, 6, 1))
        self.svc.add_receipt('anon-x', date(2019, 4, 15))
        result = self.svc.query(date(2019, 4, 15))
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual(conflict['kind'], 'unattributable')
        self.assertEqual(conflict['receipts'], ['anon-x'])

    def test_anonymous_slip_disambiguates_convention(self):
        # unknown-convention plan; an anonymous slip that only fits one
        # convention pins the attribution and the due range.
        self.svc.add_plan('u', date(2019, 1, 31), 1, convention=None,
                          end=date(2020, 1, 1))
        self.svc.add_receipt('anon-1', date(2019, 3, 31))
        result = self.svc.query(date(2019, 3, 31))
        self.assertEqual(result.conflicts, [])
        self.assertEqual((result.min_due, result.max_due), (1, 1))
        solutions = [s for c in result.components for s in c['solutions']]
        self.assertEqual(len(solutions), 1)
        self.assertEqual(solutions[0]['conventions'], {'u': ANCHOR})
        self.assertEqual(solutions[0]['attribution'], {'anon-1': 'u'})


class testLateRestarts(unittest.TestCase):

    def setUp(self):
        self.svc = SchedulingService()
        self.svc.add_plan('p', date(2019, 1, 31), 1, CLAMPED,
                          end=date(2020, 6, 1))

    def test_late_restart_never_rewrites_issued_result(self):
        issued = self.svc.query(date(2019, 3, 28))
        self.assertEqual((issued.min_due, issued.max_due), (1, 1))
        self.assertEqual(self.svc.issued_status(issued.issue_id), 'current')
        # a late restart order arrives, effective before the query date
        self.svc.apply_restart('restart-late', 'p', date(2019, 3, 15))
        # the published result is unchanged and still queryable
        archived = self.svc.get_issued(issued.issue_id)
        self.assertIs(archived, issued)
        self.assertEqual((archived.min_due, archived.max_due), (1, 1))
        self.assertEqual(self.svc.issued_status(issued.issue_id),
                         'superseded')
        self.assertEqual(self.svc.affected_issued(),
                         {'restart-late': [issued.issue_id]})
        # a fresh query reflects the corrected schedule
        fresh = self.svc.query(date(2019, 3, 28))
        self.assertEqual((fresh.min_due, fresh.max_due), (0, 0))
        self.assertEqual(self.svc.due_dates('p')[:3],
                         [date(2019, 1, 31), date(2019, 2, 28),
                          date(2019, 3, 15)])
        # and the old issuance is still intact afterwards
        self.assertEqual((self.svc.get_issued(issued.issue_id).min_due,
                          self.svc.get_issued(issued.issue_id).max_due),
                         (1, 1))

    def test_restart_after_query_date_does_not_supersede(self):
        issued = self.svc.query(date(2019, 2, 28))
        self.svc.apply_restart('restart-future', 'p', date(2019, 5, 1))
        self.assertEqual(self.svc.issued_status(issued.issue_id), 'current')
        self.assertEqual(self.svc.affected_issued(), {'restart-future': []})

    def test_restart_validation(self):
        with self.assertRaises(ValueError):
            self.svc.apply_restart('bad-1', 'p', date(2018, 12, 1))
        with self.assertRaises(ValueError):
            self.svc.apply_restart('bad-2', 'p', date(2021, 1, 1))
        with self.assertRaises(ValueError):
            self.svc.apply_restart('bad-3', 'nope', date(2019, 3, 1))


class testParsing(unittest.TestCase):

    def test_string_dates_go_through_parsedatetime(self):
        svc = SchedulingService()
        svc.add_plan('p', 'January 31, 2019', 1, CLAMPED, end='2019-06-01')
        svc.add_receipt('s1', '2019-02-28', plan_id='p')
        result = svc.query('28 Feb 2019')
        self.assertEqual((result.min_due, result.max_due), (1, 1))
        named = [e for e in result.evidence if e['kind'] == 'named']
        self.assertEqual(len(named), 1)

    def test_parse_date_rejects_garbage(self):
        with self.assertRaises(ValueError):
            parse_date('not a date at all zzz')
        with self.assertRaises(TypeError):
            parse_date(12345)


if __name__ == '__main__':
    unittest.main()
