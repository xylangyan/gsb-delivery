# -*- coding: utf-8 -*-
"""Scale test for the scheduling service.

Spec workload: 十万份跨十至四十年的计划 (100k plans spanning 10-40 years),
连续二十张更正落在少量有交叉的计划 (20 consecutive corrections landing on
a few overlapping plans).  Requirements:

- 实际读取量低于逐次全档回放的五分之一 -- actual schedule reads during the
  correction run must stay below 1/5 of replaying the whole archive per
  correction (20 x N plan reads);
- 新增峰值限 96 MiB -- peak additional memory during the run is capped at
  96 MiB.
"""
import random
import resource
import tracemalloc
import unittest
from datetime import date

from scheduler import ANCHOR, CLAMPED, SchedulingService
from scheduler import calendar_rules as rules

N_PLANS = 100000
N_CORRECTIONS = 20
PEAK_LIMIT = 96 * 2 ** 20  # 96 MiB


def _random_plan_args(rng, index):
    start_year = rng.randint(1986, 2016)
    start_month = rng.randint(1, 12)
    start_day = rng.randint(1, rules.month_length(start_year, start_month))
    span_years = rng.randint(10, 40)
    end_year = start_year + span_years
    end_day = min(start_day, rules.month_length(end_year, start_month))
    pick = rng.random()
    convention = CLAMPED if pick < 0.35 else ANCHOR if pick < 0.7 else None
    return ('plan-%d' % index,
            date(start_year, start_month, start_day),
            rng.randint(1, 12),
            convention,
            date(end_year, start_month, end_day))


class testCorrectionsAtScale(unittest.TestCase):

    def test_twenty_corrections_stay_incremental(self):
        rng = random.Random(20261209)
        svc = SchedulingService(horizon=date(2060, 12, 31))

        rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        tracemalloc.start()
        for index in range(N_PLANS):
            svc.add_plan(*_random_plan_args(rng, index))
        _, build_peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rss_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # the whole batch (plans + incremental indexes) fits in the budget
        self.assertLess(build_peak, PEAK_LIMIT,
                        'batch footprint %.1f MiB exceeds 96 MiB'
                        % (build_peak / 2 ** 20))

        # a few overlapping plans (有交叉) sharing many due dates
        overlap_ids = []
        for num in range(5):
            plan_id = 'overlap-%d' % num
            svc.add_plan(plan_id, date(2000, 1, 31), 1,
                         CLAMPED if num % 2 else ANCHOR,
                         end=date(2040, 1, 31))
            overlap_ids.append(plan_id)

        # sporadic paper receipts: anonymous slips on sparse dates (few or
        # no candidate plans, as befits 零星 evidence) plus named slips for
        # the overlapping plans
        sparse_dates = []
        probe = date(2025, 1, 1).toordinal()
        while len(sparse_dates) < 10:
            if not svc._due_pids_on(probe) and not svc._maybe_mask_on(probe):
                sparse_dates.append(date.fromordinal(probe))
            probe += 1
        for num, slip_date in enumerate(sparse_dates):
            svc.add_receipt('anon-%d' % num, slip_date)
        for num in range(5):
            svc.add_receipt('named-%d' % num,
                            date(2015 + num, 1, 31),
                            plan_id=overlap_ids[num])

        query_dates = [date(2020, 2, 29), date(2020, 3, 29),
                       date(2020, 3, 31)]
        for query_date in query_dates:  # prime the components
            svc.query(query_date)

        reads_before = svc.stats['plan_reads']
        tracemalloc.start()
        for step in range(N_CORRECTIONS):
            plan_id = overlap_ids[step % len(overlap_ids)]
            svc.apply_restart('fix-%02d' % step, plan_id,
                              date(2005 + step, 2, 15))
            for query_date in query_dates:
                svc.query(query_date)
        reads_used = svc.stats['plan_reads'] - reads_before
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        full_replay_reads = N_CORRECTIONS * N_PLANS
        self.assertLess(reads_used, full_replay_reads // 5,
                        'read volume %d is not below 1/5 of per-correction '
                        'full replay (%d)' % (reads_used, full_replay_reads))
        self.assertLess(peak, PEAK_LIMIT,
                        'peak additional memory %d exceeds 96 MiB' % peak)
        print('\n[perf] plans=%d corrections=%d reads=%d (full replay %d, '
              'limit %d)' % (N_PLANS, N_CORRECTIONS, reads_used,
                             full_replay_reads, full_replay_reads // 5))
        print('[perf] build peak %.1f MiB, correction peak %.2f MiB, '
              'rss delta %.1f MiB' % (build_peak / 2 ** 20, peak / 2 ** 20,
                                      (rss_after - rss_before) / 2 ** 20))

        # the incremental index stays consistent with a brute-force replay
        for query_date in query_dates:
            target = query_date.toordinal()
            brute = 0
            for pid, plan in enumerate(svc._plans):
                if plan.convention is None:
                    continue
                if svc._due_on(pid, target, plan.convention, count=False):
                    brute += 1
            self.assertEqual(brute, len(svc._due_pids_on(target)),
                             'index out of sync on %s' % query_date)

        # issued results from before the corrections are still queryable
        # and superseded ones are flagged, never rewritten
        statuses = [svc.issued_status(issue_id)
                    for issue_id in svc._issued]
        self.assertIn('superseded', statuses)
        affected = svc.affected_issued()
        self.assertEqual(len(affected), N_CORRECTIONS)
        self.assertTrue(any(affected.values()))


if __name__ == '__main__':
    unittest.main()
