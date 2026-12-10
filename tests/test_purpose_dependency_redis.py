"""Real-Redis end-to-end tests for the purpose acceptance mode.

These mirror the FakeRedis-backed wiring tests but drive an actual Redis
server and a real ``SimpleWorker``.  They skip themselves when no Redis is
reachable (the rest of the RQ suite has the same requirement).
"""

from __future__ import annotations

import unittest
from threading import Barrier, Thread

from rq import Queue, SimpleWorker
from rq.job import Dependency, Job, JobStatus
from rq.settlement import (
    AcceptanceMode,
    BlankToken,
    PurposeAcceptance,
    PurposeRequirement,
    ReportSpec,
    SettlementLedger,
    TokenScope,
)
from tests import find_empty_redis_database

BLANK = AcceptanceMode.TERMINAL_FAILURE_BLANK
STRICT = AcceptanceMode.SUCCESS_SIGN


def settlement_report_task():
    return 'settlement-report-finished'


def store_fetch_task():
    return 'store-file-fetched'


class RedisPurposeDependencyTestCase(unittest.TestCase):
    connection = None

    @classmethod
    def setUpClass(cls):
        try:
            cls.connection = find_empty_redis_database()
            cls.connection.ping()
        except Exception:  # noqa: BLE001
            raise unittest.SkipTest('No Redis server available for purpose dependency integration tests')

    def setUp(self):
        self.connection.flushdb()

    def tearDown(self):
        self.connection.flushdb()

    @classmethod
    def tearDownClass(cls):
        if cls.connection is not None:
            cls.connection.close()

    def _ledger(self, namespace: str) -> SettlementLedger:
        return SettlementLedger(self.connection, namespace=namespace)

    def test_claim_promotes_job_and_worker_runs_report(self):
        queue = Queue('settle', connection=self.connection)
        ledger = self._ledger('e2e-basic')
        requirements = (
            PurposeRequirement('A', 'a', BLANK),
            PurposeRequirement('B', 'b', BLANK),
        )
        plan = PurposeAcceptance(
            namespace='e2e-basic', report_id='jia', queue='settle', job_id='jia', requirements=requirements
        )
        ledger.register_report(ReportSpec('jia', 1, requirements, queue='settle', job_id='jia'))
        queue.enqueue_call(
            settlement_report_task, job_id='jia', depends_on=Dependency(acceptance=plan)
        )

        self.assertEqual(Job.fetch('jia', connection=self.connection).get_status(), JobStatus.DEFERRED)
        self.assertEqual(queue.job_ids, [])

        ledger.record_terminal_failure('A', 'SUP-A', sign_id='A-TF-1')
        ledger.record_terminal_failure('B', 'SUP-B', sign_id='B-TF-1')
        result = ledger.check_report('jia')
        self.assertTrue(result.ready)
        self.assertEqual(queue.job_ids, ['jia'])
        self.assertEqual(Job.fetch('jia', connection=self.connection).get_status(), JobStatus.QUEUED)

        SimpleWorker([queue], connection=self.connection).work(burst=True)
        finished = Job.fetch('jia', connection=self.connection)
        self.assertEqual(finished.get_status(), JobStatus.FINISHED)
        self.assertEqual({u.sign_id for u in result.receipt.usages}, {'A-TF-1', 'B-TF-1'})
        self.assertTrue(ledger.reconcile().ok)

    def test_concurrent_checks_against_real_redis_have_one_claim(self):
        ledger = self._ledger('e2e-race')
        ledger.register_report(
            ReportSpec('race', 1, (PurposeRequirement('A', 'p', BLANK), PurposeRequirement('B', 'q', BLANK)))
        )
        ledger.record_terminal_failure('A', 'CA', sign_id='A1')
        ledger.record_terminal_failure('B', 'CB', sign_id='B1')

        barrier = Barrier(4)
        outcomes: list = []
        errors: list[BaseException] = []

        def check() -> None:
            try:
                worker_ledger = SettlementLedger(self.connection, namespace='e2e-race')
                barrier.wait(timeout=15)
                outcomes.append(worker_ledger.check_report('race'))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [Thread(target=check) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(errors, [])
        self.assertEqual(len({r.receipt.receipt_id for r in outcomes}), 1)
        self.assertEqual(len([e for e in ledger.history('race') if e['kind'] == 'report.claimed']), 1)

    def test_seal_batch_promotes_selected_jobs_and_worker_runs_them(self):
        queue = Queue('seal', connection=self.connection)
        ledger = self._ledger('e2e-seal')
        batch_id = 'shift-e2e'
        ledger.register_batch(batch_id)
        ledger.record_warehouse_sign('R', 'WH-R', sign_id='R-WH-1')
        ledger.record_terminal_failure('A', 'SUP-A', sign_id='A-TF-1')

        jia_reqs = (
            PurposeRequirement('A', 'p', BLANK, requires_blank_token=True),
            PurposeRequirement('A', 'q', BLANK, requires_blank_token=True),
            PurposeRequirement('R', 'jia-other', STRICT),
        )
        yi_reqs = (
            PurposeRequirement('A', 'p', BLANK, requires_blank_token=True),
            PurposeRequirement('R', 'yi-other', STRICT),
        )
        bing_reqs = (
            PurposeRequirement('A', 'q', BLANK, requires_blank_token=True),
            PurposeRequirement('R', 'bing-other', STRICT),
        )
        ledger.register_report(ReportSpec('jia', 1, jia_reqs, batch_id=batch_id, queue='seal', job_id='jia-rq'))
        ledger.register_report(ReportSpec('yi', 2, yi_reqs, batch_id=batch_id, queue='seal', job_id='yi-rq'))
        ledger.register_report(ReportSpec('bing', 3, bing_reqs, batch_id=batch_id, queue='seal', job_id='bing-rq'))
        ledger.register_token(
            BlankToken('T1', (TokenScope('A', 'jia', 'p'), TokenScope('A', 'yi', 'p')), batch_id=batch_id)
        )
        ledger.register_token(
            BlankToken('T2', (TokenScope('A', 'jia', 'q'), TokenScope('A', 'bing', 'q')), batch_id=batch_id)
        )

        for report_id, requirements in (('jia', jia_reqs), ('yi', yi_reqs), ('bing', bing_reqs)):
            plan = PurposeAcceptance(
                namespace='e2e-seal', report_id=report_id, queue='seal', job_id=f'{report_id}-rq',
                requirements=requirements,
            )
            queue.enqueue_call(
                settlement_report_task,
                job_id=f'{report_id}-rq',
                depends_on=Dependency(acceptance=plan),
            )

        result = ledger.seal_batch(batch_id)
        self.assertTrue(result.created)
        self.assertEqual(result.decision.selected, ('yi', 'bing'))
        self.assertEqual(set(queue.job_ids), {'yi-rq', 'bing-rq'})
        self.assertIsNone(ledger.get_claim('jia'))

        SimpleWorker([queue], connection=self.connection).work(burst=True)
        for job_id in ('yi-rq', 'bing-rq'):
            self.assertEqual(Job.fetch(job_id, connection=self.connection).get_status(), JobStatus.FINISHED)
        self.assertEqual(Job.fetch('jia-rq', connection=self.connection).get_status(), JobStatus.DEFERRED)

        repeat = ledger.seal_batch(batch_id)
        self.assertFalse(repeat.created)
        self.assertEqual(repeat.decision.decision_id, result.decision.decision_id)
        self.assertTrue(ledger.reconcile(batch_id).ok)
        self.assertEqual(set(queue.job_ids), {'yi-rq', 'bing-rq'})

    def test_concurrent_seal_on_real_redis_commits_one_decision(self):
        ledger = self._ledger('e2e-seal-race')
        batch_id = 'shift-race'
        ledger.register_batch(batch_id)
        ledger.record_terminal_failure('A', 'SUP-A', sign_id='A-TF-1')

        ledger.register_report(ReportSpec('jia', 1, (
            PurposeRequirement('A', 'p', BLANK, requires_blank_token=True),
            PurposeRequirement('A', 'q', BLANK, requires_blank_token=True),
        ), batch_id=batch_id))
        ledger.register_report(ReportSpec('yi', 2, (
            PurposeRequirement('A', 'p', BLANK, requires_blank_token=True),
        ), batch_id=batch_id))
        ledger.register_report(ReportSpec('bing', 3, (
            PurposeRequirement('A', 'q', BLANK, requires_blank_token=True),
        ), batch_id=batch_id))
        ledger.register_token(BlankToken(
            'T1', (TokenScope('A', 'jia', 'p'), TokenScope('A', 'yi', 'p')), batch_id=batch_id))
        ledger.register_token(BlankToken(
            'T2', (TokenScope('A', 'jia', 'q'), TokenScope('A', 'bing', 'q')), batch_id=batch_id))

        barrier = Barrier(2)
        outcomes: list = []
        errors: list[BaseException] = []

        def seal() -> None:
            try:
                worker_ledger = SettlementLedger(self.connection, namespace='e2e-seal-race')
                barrier.wait(timeout=15)
                outcomes.append(worker_ledger.seal_batch(batch_id))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [Thread(target=seal), Thread(target=seal)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sum(1 for outcome in outcomes if outcome.created), 1)
        self.assertEqual(len({o.decision.decision_id for o in outcomes}), 1)
        self.assertEqual(
            len([e for e in ledger.batch_history(batch_id) if e['kind'] == 'batch.sealed']), 1
        )
        self.assertTrue(ledger.reconcile(batch_id).ok)
