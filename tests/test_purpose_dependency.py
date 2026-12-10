"""Wiring tests for the explicit per-purpose acceptance mode on RQ's
existing ``Dependency`` entry point.

These tests run against :class:`tests.settlement_fake.FakeRedis` and exercise
the real ``rq.Queue`` / ``rq.Job`` / registry promotion code, so the new mode
is verified locally without a Redis server.  Real-Redis end-to-end execution
(including a worker) lives in ``tests/test_purpose_dependency_redis.py``.
"""

from __future__ import annotations

from rq import Queue
from rq.job import Dependency, Job, JobStatus
from rq.settlement import (
    AcceptanceMode,
    PurposeAcceptance,
    PurposeRequirement,
    ReportSpec,
    SettlementLedger,
    purpose_dependency,
)
from tests.settlement_fake import FakeRedis


def purpose_report_job():
    """Module-level report task (picklable by reference)."""
    return 'purpose-report-result'


def fetch_store_file():
    """Module-level store-file fetch task."""
    return 'store-file-fetched'


def _build_ledger(fake: FakeRedis, namespace: str = 'wiring', queue_name: str = 'settle'):
    ledger = SettlementLedger(fake, namespace=namespace)
    queue = Queue(queue_name, connection=fake)
    return ledger, queue


def _plan(namespace: str, report_id: str, job_id: str, queue_name: str, requirements) -> PurposeAcceptance:
    return PurposeAcceptance(
        namespace=namespace,
        report_id=report_id,
        queue=queue_name,
        job_id=job_id,
        requirements=tuple(requirements),
    )


class TestPurposeDependencyWiring:
    def test_enqueue_parks_purpose_job_in_deferred(self):
        fake = FakeRedis()
        ledger, queue = _build_ledger(fake)
        requirements = (
            PurposeRequirement('A', 'a', AcceptanceMode.TERMINAL_FAILURE_BLANK),
            PurposeRequirement('B', 'b', AcceptanceMode.TERMINAL_FAILURE_BLANK),
        )
        plan = _plan('wiring', 'jia', 'jia-rq', 'settle', requirements)
        ledger.register_report(ReportSpec('jia', 1, requirements, queue='settle', job_id='jia-rq'))

        job = queue.enqueue_call(
            purpose_report_job, job_id='jia-rq', depends_on=Dependency(acceptance=plan)
        )

        assert job.get_status(refresh=False) == JobStatus.DEFERRED
        assert queue.job_ids == []
        assert fake.zrange('rq:deferred:settle', 0, -1) == [b'jia-rq']

        fetched = Job.fetch('jia-rq', connection=fake)
        assert fetched.purpose_acceptance is not None
        assert fetched.purpose_acceptance['report_id'] == 'jia'
        assert len(fetched.purpose_acceptance['requirements']) == 2

    def test_claim_promotes_real_rq_job_once_and_receipt_pins_signs(self):
        fake = FakeRedis()
        ledger, queue = _build_ledger(fake)
        requirements = (
            PurposeRequirement('A', 'a', AcceptanceMode.TERMINAL_FAILURE_BLANK),
            PurposeRequirement('B', 'b', AcceptanceMode.TERMINAL_FAILURE_BLANK),
        )
        plan = _plan('wiring', 'jia', 'jia-rq', 'settle', requirements)
        ledger.register_report(ReportSpec('jia', 1, requirements, queue='settle', job_id='jia-rq'))
        queue.enqueue_call(purpose_report_job, job_id='jia-rq', depends_on=Dependency(acceptance=plan))

        assert Job.fetch('jia-rq', connection=fake).dependencies_are_met() is False

        ledger.record_terminal_failure('A', 'SUP-A', sign_id='A-TF-1')
        partial = ledger.check_report('jia')
        assert partial.ready is False
        assert [b.purpose for b in partial.blocked] == ['b']
        assert Job.fetch('jia-rq', connection=fake).get_status(refresh=False) == JobStatus.DEFERRED
        assert queue.job_ids == []

        ledger.record_terminal_failure('B', 'SUP-B', sign_id='B-TF-1')
        result = ledger.check_report('jia')
        assert result.ready is True
        assert result.already_claimed is False
        receipt = result.receipt
        assert {u.sign_id for u in receipt.usages} == {'A-TF-1', 'B-TF-1'}

        assert queue.job_ids == ['jia-rq']
        assert Job.fetch('jia-rq', connection=fake).get_status(refresh=False) == JobStatus.QUEUED
        assert fake.zrange('rq:deferred:settle', 0, -1) == []
        assert fake.zrange('rq:ready:settle', 0, -1) == []
        assert fake.lrange('rq:queue:settle', 0, -1) == [b'jia-rq']

        # A promoted (QUEUED) purpose job must not be re-staged by a stale
        # RQ dependency sweep; the purpose predicate fails closed once past
        # DEFERRED/READY_TO_ENQUEUE.
        assert Job.fetch('jia-rq', connection=fake).dependencies_are_met() is False

        # Repeated checks never push a second queue task.
        again = ledger.check_report('jia')
        assert again.already_claimed is True
        assert queue.job_ids == ['jia-rq']
        assert fake.lrange('rq:queue:settle', 0, -1).count(b'jia-rq') == 1

        report = ledger.reconcile()
        assert report.ok, report.issues

    def test_expired_rq_job_key_does_not_satisfy_purpose_acceptance(self):
        """B's Redis job actually expired (key deleted) and its terminal
        failure sign is missing: the purpose report must stay deferred even
        though classic RQ treats a deleted dependency as met."""
        fake = FakeRedis()
        ledger, queue = _build_ledger(fake, namespace='expired', queue_name='s2')

        fetch_b = queue.enqueue_call(fetch_store_file, job_id='B-fetch')
        assert fetch_b.key in fake._hashes
        fake.delete(fetch_b.key)  # simulate the expired job hash

        requirements = (
            PurposeRequirement('A', 'a', AcceptanceMode.TERMINAL_FAILURE_BLANK),
            PurposeRequirement('B', 'b', AcceptanceMode.TERMINAL_FAILURE_BLANK),
        )
        plan = _plan('expired', 'j2', 'j2', 's2', requirements)
        ledger.register_report(ReportSpec('j2', 1, requirements, queue='s2', job_id='j2'))
        queue.enqueue_call(
            purpose_report_job,
            job_id='j2',
            depends_on=Dependency(jobs=[fetch_b.id], acceptance=plan),
        )

        j2 = Job.fetch('j2', connection=fake)
        assert j2.get_status(refresh=False) == JobStatus.DEFERRED
        assert j2.dependencies_are_met() is False

        ledger.record_terminal_failure('A', 'SUP-A', sign_id='A1')
        assert Job.fetch('j2', connection=fake).dependencies_are_met() is False
        assert 'j2' not in queue.job_ids

        ledger.record_terminal_failure('B', 'SUP-B', sign_id='B1')
        result = ledger.check_report('j2')
        assert result.ready is True
        assert 'j2' in queue.job_ids
        assert Job.fetch('j2', connection=fake).get_status(refresh=False) == JobStatus.QUEUED

        # Ledger promotion clears the reverse RQ link to the expired fetch job;
        # a later dependency sweep finds no dependent and cannot duplicate.
        assert b'j2' not in fake.smembers(Job.dependents_key_for('B-fetch'))
        assert queue.enqueue_dependents(fetch_b) == {}
        assert fake.lrange('rq:queue:s2', 0, -1).count(b'j2') == 1

    def test_strict_success_purpose_does_not_accept_rq_job_finished(self):
        """C's fetch RQ job finishes normally but no warehouse sign exists:
        a STRICT purpose keeps the report deferred."""
        fake = FakeRedis()
        ledger, queue = _build_ledger(fake, namespace='strict', queue_name='s3')
        fetch_c = queue.enqueue_call(fetch_store_file, job_id='C-fetch')
        fetch_c.set_status(JobStatus.FINISHED)
        fetch_c.save()

        requirements = (PurposeRequirement('C', 'c', AcceptanceMode.SUCCESS_SIGN),)
        plan = _plan('strict', 'yi', 'yi-rq', 's3', requirements)
        ledger.register_report(ReportSpec('yi', 1, requirements, queue='s3', job_id='yi-rq'))
        queue.enqueue_call(
            purpose_report_job,
            job_id='yi-rq',
            depends_on=Dependency(jobs=[fetch_c.id], acceptance=plan),
        )

        assert Job.fetch('yi-rq', connection=fake).dependencies_are_met() is False
        result = ledger.check_report('yi')
        assert result.ready is False
        assert result.blocked[0].reason == 'missing_warehouse_sign'

        ledger.record_warehouse_sign('C', 'WH-C', sign_id='C-WH-1')
        assert ledger.check_report('yi').ready is True
        assert 'yi-rq' in queue.job_ids


class TestClassicDependencyStillWorks:

    def test_classic_dependency_promoted_by_enqueue_dependents(self):
        fake = FakeRedis()
        queue = Queue('default', connection=fake)

        parent = queue.enqueue_call(fetch_store_file, job_id='parent')
        child = queue.enqueue_call(
            purpose_report_job, job_id='child', depends_on=Dependency(jobs=[parent])
        )
        assert child.get_status(refresh=False) == JobStatus.DEFERRED
        assert queue.job_ids == ['parent']  # parent is queued, child is not

        parent.set_status(JobStatus.FINISHED)
        parent.save()

        moved = queue.enqueue_dependents(parent)
        assert moved == {'default': ['child']}
        assert queue.job_ids == ['parent', 'child']
        assert Job.fetch('child', connection=fake).get_status(refresh=False) == JobStatus.QUEUED

        # A second dependent sweep finds nothing to move / no duplicate push.
        queue.enqueue_dependents(parent)
        assert fake.lrange('rq:queue:default', 0, -1).count(b'child') == 1

    def test_classic_dependency_with_allow_failure(self):
        fake = FakeRedis()
        queue = Queue('default', connection=fake)
        parent = queue.enqueue_call(fetch_store_file, job_id='bad-parent')
        queue.enqueue_call(
            purpose_report_job,
            job_id='allow-child',
            depends_on=Dependency(jobs=[parent], allow_failure=True),
        )
        parent.set_status(JobStatus.FAILED)
        parent.save()
        queue.enqueue_dependents(parent)
        assert 'allow-child' in queue.job_ids


class TestEntryAliases:
    def test_purpose_dependency_factory_and_kwarg_alias(self):
        requirements = (PurposeRequirement('A', 'p', AcceptanceMode.TERMINAL_FAILURE_BLANK),)
        dependency = purpose_dependency(
            requirements, namespace='ns', report_id='r1', queue='q', job_id='r1-job'
        )
        assert isinstance(dependency, Dependency)
        assert dependency.dependencies == []
        assert dependency.acceptance.namespace == 'ns'
        assert dependency.acceptance.report_id == 'r1'

        via_kwarg = Dependency(purpose_acceptance=PurposeAcceptance(requirements=requirements))
        assert via_kwarg.acceptance is not None
        assert via_kwarg.acceptance.requirements[0].original_id == 'A'

    def test_ledger_aliases(self):
        from rq.acceptance import Ledger as AcceptanceLedger
        from rq.ledger import SettlementLedger as LedgerShim
        from rq.settlement import Ledger

        assert AcceptanceLedger is LedgerShim is Ledger is SettlementLedger

        fake = FakeRedis()
        ledger = Ledger(fake, namespace='alias')
        spec = ReportSpec('r', 1, (PurposeRequirement('A', 'p'),))
        ledger.register_report(spec)
        ledger.add_sign(ledger.record_terminal_failure('A', 'cred', sign_id='s1'))
        evaluation = ledger.evaluate_report('r')
        assert evaluation.ready is True
        assert ledger.audit_trail('r') == ledger.history('r')
