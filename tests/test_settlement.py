"""Behavioral tests for the purpose-aware settlement ledger.

Every narrative scenario from GSB1109-PERSONAL-62438 is encoded here and runs
against the in-process :class:`tests.settlement_fake.FakeRedis`, so the whole
acceptance/claim/seal state machine is verifiable without a Redis server.
The RQ wiring (real Job/Queue promotion) is covered in
``tests/test_purpose_dependency.py``.
"""

from __future__ import annotations

from threading import Barrier, Thread

import pytest

from rq.settlement import (
    AcceptanceMode,
    BlankToken,
    BlockReason,
    InvalidSignCredentialError,
    OutcomeState,
    PurposeRequirement,
    ReportSpec,
    SealDecision,
    SealResult,
    SettlementLedger,
    TokenScope,
    solve_seal,
)
from tests.settlement_fake import FakeRedis

BLANK = AcceptanceMode.TERMINAL_FAILURE_BLANK
STRICT = AcceptanceMode.SUCCESS_SIGN


def requirement(
    original_id: str,
    purpose: str,
    acceptance: AcceptanceMode = BLANK,
    *,
    token: bool = False,
    rq_job_id: str | None = None,
) -> PurposeRequirement:
    return PurposeRequirement(
        original_id=original_id,
        purpose=purpose,
        acceptance=acceptance,
        requires_blank_token=token,
        rq_job_id=rq_job_id,
    )


def make_ledger(namespace: str) -> tuple[FakeRedis, SettlementLedger]:
    fake = FakeRedis()
    return fake, SettlementLedger(fake, namespace=namespace)


# ---------------------------------------------------------------------------
# Scenario 1: Jia/Yi batch timeline with A/B/C and an expired B RQ job
# ---------------------------------------------------------------------------


class TestJiaYiTimeline:
    def test_jia_blocked_on_a_and_yi_blocked_on_c_strict_sign(self):
        _, ledger = make_ledger('batch-one')
        jia = ReportSpec(
            'jia',
            order=1,
            requirements=(requirement('A', 'jia-a'), requirement('B', 'jia-b')),
        )
        yi = ReportSpec(
            'yi',
            order=2,
            requirements=(requirement('C', 'yi-c', STRICT), requirement('A', 'yi-a')),
        )
        ledger.register_report(jia)
        ledger.register_report(yi)

        # B's confirmed terminal-failure sign exists; its RQ job later expires
        # in Redis (covered in the wiring tests) but the fixed sign remains.
        ledger.record_terminal_failure(
            'B', 'SUP-B-TERM-FAIL-001', sign_id='SIGN-B-TF-1', version=1
        )
        assert ledger.signs_for('B')[0].sign_id == 'SIGN-B-TF-1'

        # C's data fetch returned normally in RQ, but the real warehouse sign
        # has not arrived; record the RQ sequence as an observation only.
        ledger.record_rq_event('fetch-C', 'rq.finished', report_id='yi', status='finished')

        jia_check = ledger.check_report('jia')
        assert jia_check.ready is False
        assert {b.original_id for b in jia_check.blocked} == {'A'}
        assert jia_check.blocked[0].reason == BlockReason.MISSING_TERMINAL_FAILURE.value
        assert ledger.get_claim('jia') is None
        assert ledger.report_state('jia') == 'deferred'

        yi_check = ledger.check_report('yi')
        assert yi_check.ready is False
        blocked = {(b.original_id, b.purpose): b.reason for b in yi_check.blocked}
        assert blocked[('C', 'yi-c')] == BlockReason.MISSING_WAREHOUSE_SIGN.value
        assert blocked[('A', 'yi-a')] == BlockReason.MISSING_TERMINAL_FAILURE.value
        assert ledger.get_claim('yi') is None

    def test_only_yi_advances_when_c_sign_arrives_with_a_failure_receipt(self):
        _, ledger = make_ledger('batch-one-c-sign')
        jia = ReportSpec(
            'jia',
            order=1,
            requirements=(requirement('A', 'jia-a'), requirement('B', 'jia-b')),
        )
        yi = ReportSpec(
            'yi',
            order=2,
            requirements=(requirement('C', 'yi-c', STRICT), requirement('A', 'yi-a')),
        )
        ledger.register_report(jia)
        ledger.register_report(yi)
        ledger.record_terminal_failure('B', 'SUP-B-1', sign_id='SIGN-B-TF-1')

        # Earlier verification pass: A is truly terminal-failed but its exact
        # supervisor credential is not in the ledger yet; C's fetch returned
        # normally in RQ but its real warehouse sign is missing.
        ledger.record_rq_event('fetch-C', 'rq.finished', report_id='yi', status='finished')
        early_jia = ledger.check_report('jia')
        assert not early_jia.ready
        assert [b.original_id for b in early_jia.blocked] == ['A']
        early_yi = ledger.check_report('yi')
        assert not early_yi.ready
        assert {b.original_id for b in early_yi.blocked} == {'C', 'A'}

        # A's failure receipt and C's genuine warehouse-entry sign arrive.
        ledger.record_terminal_failure(
            'A',
            {'receipt_no': 'SUP-A-TERM-002', 'state': 'terminal_failure', 'confirmed': True},
            sign_id='SIGN-A-TF-1',
            version=1,
        )
        ledger.record_warehouse_sign('C', 'WH-C-ENTRY-003', sign_id='SIGN-C-WH-1', version=1)

        # The C-sign arrival triggers evaluation of Yi (the report using C);
        # only Yi moves out of deferred at this step.
        result = ledger.check_report('yi')
        assert result.ready is True
        receipt = result.receipt
        assert receipt is not None
        assert receipt.decision_id is None
        usage_by_original = {u.original_id: u for u in receipt.usages}
        assert usage_by_original['A'].sign_id == 'SIGN-A-TF-1'
        assert usage_by_original['A'].sign_version == 1
        assert usage_by_original['A'].via == 'terminal_failure_blank'
        assert usage_by_original['C'].sign_id == 'SIGN-C-WH-1'
        assert usage_by_original['C'].sign_version == 1
        assert usage_by_original['C'].via == 'warehouse_success'

        # Jia was not evaluated by the C event and remains unclaimed.
        assert ledger.get_claim('jia') is None
        assert ledger.report_state('jia') == 'deferred'

        # The Yi timeline contains the blocked checks, the RQ fetch sequence,
        # the registered signs and the single claim with pinned versions.
        kinds = [event['kind'] for event in ledger.history('yi')]
        assert 'check.blocked' in kinds
        assert 'rq.event' in kinds
        assert 'sign.registered' in kinds
        assert kinds[-1] == 'report.claimed'
        claimed = [e for e in ledger.history('yi') if e['kind'] == 'report.claimed']
        assert len(claimed) == 1
        assert {s['sign_id'] for s in claimed[0]['signs']} == {'SIGN-A-TF-1', 'SIGN-C-WH-1'}

        # Re-checking Yi is idempotent: same receipt, no second claim event.
        again = ledger.check_report('yi')
        assert again.already_claimed is True
        assert again.receipt.receipt_id == receipt.receipt_id
        assert len([e for e in ledger.history('yi') if e['kind'] == 'report.claimed']) == 1


class TestOtherBatches:
    def test_jia_claims_when_a_success_signed_and_b_terminal_failure_queryable(self):
        _, ledger = make_ledger('batch-two')
        jia = ReportSpec('jia', order=1, requirements=(requirement('A', 'a'), requirement('B', 'b')))
        ledger.register_report(jia)
        ledger.record_warehouse_sign('A', 'WH-A-OK-1', sign_id='A-WH-1', version=1)
        ledger.record_terminal_failure('B', 'SUP-B-TF-9', sign_id='B-TF-1', version=1)

        result = ledger.check_report('jia')
        assert result.ready is True
        receipt = result.receipt
        assert {u.original_id: u.via for u in receipt.usages} == {
            'A': 'warehouse_success',
            'B': 'terminal_failure_blank',
        }
        assert ledger.reconcile().ok

    def test_jia_still_pending_when_b_failure_sign_missing(self):
        _, ledger = make_ledger('batch-three')
        jia = ReportSpec('jia', order=1, requirements=(requirement('A', 'a'), requirement('B', 'b')))
        ledger.register_report(jia)
        ledger.record_terminal_failure('A', 'SUP-A-TF', sign_id='A-TF-1')

        # B's RQ job expired and the terminal-failure sign is missing;
        # non-terminal observations must not substitute for it.
        ledger.record_non_terminal_outcome('B', OutcomeState.RETRYING, detail={'attempt': 3})
        ledger.record_non_terminal_outcome('B', OutcomeState.UNKNOWN)

        result = ledger.check_report('jia')
        assert result.ready is False
        assert [(b.original_id, b.reason) for b in result.blocked] == [
            ('B', BlockReason.MISSING_TERMINAL_FAILURE.value)
        ]
        blocked = result.blocked[0]
        assert set(blocked.observed_states) == {'retrying', 'unknown'}
        assert ledger.signs_for('B') == []
        assert ledger.get_claim('jia') is None


class TestDualPurposeSameReport:
    def test_strict_purpose_blocks_even_when_blank_purpose_allows_failure(self):
        _, ledger = make_ledger('dual-purpose')
        report = ReportSpec(
            'dual',
            order=1,
            requirements=(
                requirement('A', 'blank_col', BLANK),
                requirement('A', 'strict_col', STRICT),
            ),
        )
        ledger.register_report(report)
        ledger.record_terminal_failure('A', 'SUP-A-TERM', sign_id='A-TF-1', version=1)

        evaluation = ledger.evaluate(report)
        assert evaluation.ready is False
        assert len(evaluation.blocked) == 1
        stuck = evaluation.blocked[0]
        assert (stuck.original_id, stuck.purpose) == ('A', 'strict_col')
        assert stuck.reason == BlockReason.MISSING_WAREHOUSE_SIGN.value
        # The permissive use is satisfied by the failure sign.
        assert {(u.purpose, u.via): u.sign_id for u in evaluation.usages} == {
            ('blank_col', 'terminal_failure_blank'): 'A-TF-1'
        }

        result = ledger.check_report('dual')
        assert result.ready is False
        history = ledger.history('dual')
        blocked_events = [e for e in history if e['kind'] == 'check.blocked']
        assert blocked_events[-1]['blocked'][0]['purpose'] == 'strict_col'
        assert ledger.get_claim('dual') is None

        # When the genuine success sign arrives, the report is released and
        # the receipt records both column uses with the pinned sign versions.
        ledger.record_warehouse_sign('A', 'WH-A-LATE', sign_id='A-WH-2', version=2)
        claimed = ledger.check_report('dual')
        assert claimed.ready is True
        purposes = {u.purpose: u for u in claimed.receipt.usages}
        assert purposes['strict_col'].sign_id == 'A-WH-2'
        assert purposes['strict_col'].kind == 'warehouse_success'
        assert purposes['blank_col'].sign_id == 'A-WH-2'


class TestSamePrerequisiteDifferentReportRequirements:
    def test_same_original_strict_for_one_report_blank_for_another(self):
        _, ledger = make_ledger('cross-report')
        strict_report = ReportSpec(
            'strict-report', order=1, requirements=(requirement('A', 'strict_col', STRICT),)
        )
        blank_report = ReportSpec(
            'blank-report', order=2, requirements=(requirement('A', 'blank_col', BLANK),)
        )
        ledger.register_report(strict_report)
        ledger.register_report(blank_report)

        # A is genuinely terminal-failed with the supervisor credential.
        ledger.record_terminal_failure('A', 'SUP-A-TERM', sign_id='A-TF-1', version=1)

        blank_result = ledger.check_report('blank-report')
        assert blank_result.ready is True
        assert blank_result.receipt.usages[0].via == 'terminal_failure_blank'

        strict_result = ledger.check_report('strict-report')
        assert strict_result.ready is False
        assert strict_result.blocked[0].reason == BlockReason.MISSING_WAREHOUSE_SIGN.value
        assert strict_result.blocked[0].purpose == 'strict_col'
        assert ledger.get_claim('strict-report') is None

        # The strict report is released only by the real warehouse sign,
        # which also upgrades the blank report's later evaluation route.
        ledger.record_warehouse_sign('A', 'WH-A', sign_id='A-WH-2', version=2)
        assert ledger.check_report('strict-report').ready is True


class TestNonTerminalStatesRejected:
    @pytest.mark.parametrize(
        'state',
        [
            OutcomeState.STOPPED,
            OutcomeState.CANCELED,
            OutcomeState.RETRYING,
            OutcomeState.UNKNOWN,
        ],
    )
    def test_non_terminal_observations_never_count_as_failure(self, state):
        _, ledger = make_ledger('non-terminal')
        ledger.record_non_terminal_outcome('X', state, detail={'note': 'not terminal'})
        assert ledger.signs_for('X') == []
        spec = ReportSpec('r', 1, (requirement('X', 'p'),))
        ledger.register_report(spec)
        result = ledger.check_report('r')
        assert result.ready is False
        assert result.blocked[0].reason == BlockReason.MISSING_TERMINAL_FAILURE.value

    def test_credential_with_non_terminal_state_is_rejected(self):
        _, ledger = make_ledger('bad-credential')
        with pytest.raises(InvalidSignCredentialError):
            ledger.record_terminal_failure(
                'X',
                {'receipt_no': 'x', 'state': 'canceled', 'confirmed': True},
                sign_id='X-BAD',
            )
        with pytest.raises(InvalidSignCredentialError):
            ledger.record_terminal_failure(
                'X', 'SUP-X', sign_id='X-BAD2', detail={'confirmed': False}
            )
        assert ledger.signs_for('X') == []

    def test_same_sign_id_is_immutable_and_original_evidence_is_not_rerun(self):
        _, ledger = make_ledger('idempotent-sign')
        sign = ledger.record_terminal_failure('A', 'CRED-1', sign_id='S1', version=1)
        again = ledger.register_sign(sign)
        assert again == sign
        assert len(ledger.signs_for('A')) == 1


# ---------------------------------------------------------------------------
# Concurrency: two processes checking the same report
# ---------------------------------------------------------------------------


class TestConcurrentClaim:
    def test_eight_concurrent_checks_produce_one_claim(self):
        fake = FakeRedis()
        ledger = SettlementLedger(fake, namespace='race')
        spec = ReportSpec('race-report', order=1, requirements=(requirement('A', 'p'), requirement('B', 'q')))
        ledger.register_report(spec)
        ledger.record_terminal_failure('A', 'CA', sign_id='A1')
        ledger.record_terminal_failure('B', 'CB', sign_id='B1')

        barrier = Barrier(8)
        results: list = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                # A fresh ledger instance sharing the same Redis台账 models a
                # second process.
                worker_ledger = SettlementLedger(fake, namespace='race')
                barrier.wait(timeout=10)
                results.append(worker_ledger.check_report('race-report'))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert errors == []
        assert len(results) == 8
        receipt_ids = {r.receipt.receipt_id for r in results if r.receipt is not None}
        assert len(receipt_ids) == 1
        assert sum(1 for r in results if r.already_claimed) == 7
        claimed_events = [e for e in ledger.history('race-report') if e['kind'] == 'report.claimed']
        assert len(claimed_events) == 1
        stored = ledger.get_claim('race-report')
        assert stored is not None
        assert {u.sign_id for u in stored.usages} == {'A1', 'B1'}
        assert stored.receipt_id == next(iter(receipt_ids))


# ---------------------------------------------------------------------------
# Audit histories: receipt-first, conclusion-first, missing-evidence-reopen
# ---------------------------------------------------------------------------


class TestAuditHistories:
    def test_qualification_receipt_before_task_conclusion(self):
        _, ledger = make_ledger('history-receipt-first')
        spec = ReportSpec(
            'h1',
            order=1,
            requirements=(requirement('A', 'p'),),
            job_id='rq-h1',
            queue='default',
        )
        ledger.register_report(spec)
        ledger.record_terminal_failure('A', 'CA', sign_id='A1')
        result = ledger.check_report('h1', promote=False)
        assert result.ready
        ledger.record_rq_event('rq-h1', 'rq.ready_to_enqueue', report_id='h1', status='ready_to_enqueue')
        ledger.record_rq_event('rq-h1', 'rq.enqueued', report_id='h1', status='queued')
        ledger.record_rq_event('rq-h1', 'rq.started', report_id='h1', status='started')
        ledger.record_rq_event('rq-h1', 'rq.finished', report_id='h1', status='finished')

        timeline = ledger.history('h1')
        kinds = [e['kind'] for e in timeline]
        claim_index = kinds.index('report.claimed')
        finish_index = next(i for i, e in enumerate(timeline) if e.get('stage') == 'rq.finished')
        assert claim_index < finish_index
        rq_seq = ledger.rq_sequence('rq-h1')
        assert [e['stage'] for e in rq_seq] == [
            'rq.ready_to_enqueue',
            'rq.enqueued',
            'rq.started',
            'rq.finished',
        ]
        assert len([e for e in timeline if e['kind'] == 'report.claimed']) == 1

    def test_task_conclusion_before_sign_still_waits_for_real_sign(self):
        _, ledger = make_ledger('history-conclusion-first')
        spec = ReportSpec('h2', order=1, requirements=(requirement('C', 'c', STRICT),))
        ledger.register_report(spec)
        # The RQ fetch job concludes first (normal return), but no warehouse sign.
        ledger.record_rq_event('fetch-C', 'rq.finished', report_id='h2', status='finished')
        blocked = ledger.check_report('h2')
        assert not blocked.ready
        assert blocked.blocked[0].reason == BlockReason.MISSING_WAREHOUSE_SIGN.value

        ledger.record_warehouse_sign('C', 'WH-C', sign_id='C-WH-1', version=1)
        claimed = ledger.check_report('h2')
        assert claimed.ready
        timeline = ledger.history('h2')
        finished_seq = next(e['seq'] for e in timeline if e.get('stage') == 'rq.finished')
        claim_event = next(e for e in timeline if e['kind'] == 'report.claimed')
        assert finished_seq < claim_event['seq']
        assert claim_event['signs'][0]['sign_id'] == 'C-WH-1'

    def test_missing_evidence_then_reopen_records_both_attempts(self):
        _, ledger = make_ledger('history-reopen')
        spec = ReportSpec('h3', order=1, requirements=(requirement('A', 'p'), requirement('B', 'q')))
        ledger.register_report(spec)

        first = ledger.check_report('h3')
        assert not first.ready
        assert {b.original_id for b in first.blocked} == {'A', 'B'}

        ledger.record_terminal_failure('A', 'CA', sign_id='A1')
        reopened = ledger.check_report('h3')
        assert not reopened.ready
        assert [b.original_id for b in reopened.blocked] == ['B']

        ledger.record_terminal_failure('B', 'CB', sign_id='B1')
        final = ledger.check_report('h3')
        assert final.ready

        timeline = ledger.history('h3')
        blocked_events = [e for e in timeline if e['kind'] == 'check.blocked']
        claimed_events = [e for e in timeline if e['kind'] == 'report.claimed']
        assert len(blocked_events) == 2
        assert [sorted(b['original_id'] for b in e['blocked']) for e in blocked_events] == [['A', 'B'], ['B']]
        assert len(claimed_events) == 1
        assert blocked_events[-1]['seq'] < claimed_events[0]['seq']
        assert {s['sign_id'] for s in claimed_events[0]['signs']} == {'A1', 'B1'}
        assert ledger.reconcile().ok


# ---------------------------------------------------------------------------
# Seal-batch blank tokens: the two allocation puzzles
# ---------------------------------------------------------------------------


def _puzzle_ledger(variant: int) -> tuple[FakeRedis, SettlementLedger, str]:
    namespace = f'seal-puzzle-{variant}'
    fake = FakeRedis()
    ledger = SettlementLedger(fake, namespace=namespace)
    batch_id = f'shift-{variant}'
    ledger.register_batch(batch_id)

    ledger.record_warehouse_sign('R', 'WH-R-OK', sign_id='R-WH-1', version=1)
    ledger.record_terminal_failure('A', 'SUP-A-TERMINAL', sign_id='A-TF-1', version=1)

    if variant == 1:
        yi_other = requirement('R', 'yi-other', STRICT)
    else:
        # Variant 2: Yi has no successful receipt for its other column.
        yi_other = requirement('YEXTRA', 'yi-other', STRICT)

    jia = ReportSpec(
        'jia',
        order=1,
        batch_id=batch_id,
        requirements=(
            requirement('A', 'p', BLANK, token=True),
            requirement('A', 'q', BLANK, token=True),
            requirement('R', 'jia-other', STRICT),
        ),
    )
    yi = ReportSpec(
        'yi',
        order=2,
        batch_id=batch_id,
        requirements=(requirement('A', 'p', BLANK, token=True), yi_other),
    )
    bing = ReportSpec(
        'bing',
        order=3,
        batch_id=batch_id,
        requirements=(
            requirement('A', 'q', BLANK, token=True),
            requirement('R', 'bing-other', STRICT),
        ),
    )
    for spec in (jia, yi, bing):
        ledger.register_report(spec)

    token1 = BlankToken(
        'T1',
        (TokenScope('A', 'jia', 'p'), TokenScope('A', 'yi', 'p')),
        shift=batch_id,
        issued_by='team-lead',
        credential='LEAD-T1',
        batch_id=batch_id,
    )
    token2 = BlankToken(
        'T2',
        (TokenScope('A', 'jia', 'q'), TokenScope('A', 'bing', 'q')),
        shift=batch_id,
        issued_by='team-lead',
        credential='LEAD-T2',
        batch_id=batch_id,
    )
    ledger.register_token(token1)
    ledger.register_token(token2)
    return fake, ledger, batch_id


class TestSealPuzzleOptimization:
    def test_solver_prefers_two_reports_yi_bing_over_jia_alone(self):
        _, ledger, batch_id = _puzzle_ledger(variant=1)
        tokens = ledger.list_tokens(batch_id)
        candidates = ledger.list_reports(batch_id=batch_id)
        plan = solve_seal(candidates, tokens)
        assert [r.report_id for r in plan.selected] == ['yi', 'bing']
        assignments = {
            slot.token.token_id: (report.report_id, slot.requirement.purpose)
            for report in plan.selected
            for slot in plan.assignment_for(report.report_id)
        }
        assert assignments == {'T1': ('yi', 'p'), 'T2': ('bing', 'q')}

    def test_seal_one_releases_yi_and_bing_with_separate_tokens(self):
        _, ledger, batch_id = _puzzle_ledger(variant=1)
        result = ledger.seal_batch(batch_id)
        assert result.created is True
        decision: SealDecision = result.decision
        assert decision.selected == ('yi', 'bing')
        assignment_map = {use.token_id: (use.report_id, use.purpose, use.original_id) for use in decision.assignments}
        assert assignment_map == {
            'T1': ('yi', 'p', 'A'),
            'T2': ('bing', 'q', 'A'),
        }

        # Jia looked individually feasible but stays pending.
        assert ledger.get_claim('jia') is None
        assert ledger.report_state('jia') == 'deferred'
        assert ledger.get_claim('yi') is not None
        assert ledger.get_claim('bing') is not None

        # Token ledger reflects the one-to-one核给.
        assert ledger.token_state('T1')['status'] == 'assigned'
        assert ledger.token_state('T1')['assigned_report'] == 'yi'
        assert ledger.token_state('T1')['assigned_purpose'] == 'p'
        assert ledger.token_state('T2')['assigned_report'] == 'bing'
        assert ledger.token_state('T2')['assigned_purpose'] == 'q'

        # Every selected receipt records all uses and the exact signs.
        yi_receipt = ledger.get_claim('yi')
        assert yi_receipt.decision_id == decision.decision_id
        assert {u.sign_id for u in yi_receipt.usages} == {'A-TF-1', 'R-WH-1'}
        assert {(t.token_id, t.purpose) for t in yi_receipt.token_uses} == {('T1', 'p')}
        bing_receipt = ledger.get_claim('bing')
        assert {(t.token_id, t.purpose) for t in bing_receipt.token_uses} == {('T2', 'q')}

        report = ledger.reconcile(batch_id)
        assert report.ok, report.issues
        assert report.decisions == 1
        assert report.claims == 2
        assert report.tokens_assigned == 2

    def test_repeated_seal_notification_reads_back_decision(self):
        _, ledger, batch_id = _puzzle_ledger(variant=1)
        first = ledger.seal_batch(batch_id)
        second = ledger.seal_batch(batch_id)
        third = ledger.seal_batch(batch_id)
        assert first.created is True
        assert second.created is False
        assert third.created is False
        assert second.decision.decision_id == first.decision.decision_id
        assert third.decision.decision_id == first.decision.decision_id

        sealed_events = [e for e in ledger.batch_history(batch_id) if e['kind'] == 'batch.sealed']
        assert len(sealed_events) == 1
        for report_id in ('yi', 'bing'):
            claimed = [e for e in ledger.history(report_id) if e['kind'] == 'report.claimed']
            assert len(claimed) == 1
        # Token account unchanged and reconcile stays clean.
        assert ledger.reconcile(batch_id).ok

    def test_concurrent_sealers_commit_one_decision(self):
        fake, ledger, batch_id = _puzzle_ledger(variant=1)
        barrier = Barrier(2)
        outcomes: list[SealResult] = []
        errors: list[BaseException] = []

        def seal() -> None:
            try:
                concurrent_ledger = SettlementLedger(fake, namespace='seal-puzzle-1')
                barrier.wait(timeout=10)
                outcomes.append(concurrent_ledger.seal_batch(batch_id))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [Thread(target=seal), Thread(target=seal)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert errors == []
        assert len(outcomes) == 2
        assert sum(1 for outcome in outcomes if outcome.created) == 1
        decision_ids = {outcome.decision.decision_id for outcome in outcomes}
        assert len(decision_ids) == 1
        assert len([e for e in ledger.batch_history(batch_id) if e['kind'] == 'batch.sealed']) == 1
        assert ledger.reconcile(batch_id).ok
        assert ledger.get_claim('jia') is None

    def test_variant_two_tie_goes_to_earliest_order_jia(self):
        _, ledger, batch_id = _puzzle_ledger(variant=2)
        result = ledger.seal_batch(batch_id)
        assert result.created is True
        decision = result.decision
        # Yi lacks its success receipt and is not a candidate.  Jia and Bing
        # each could be the sole selection (count 1); work order order picks Jia.
        assert decision.selected == ('jia',)
        assignment_map = {use.token_id: (use.report_id, use.purpose) for use in decision.assignments}
        assert assignment_map == {'T1': ('jia', 'p'), 'T2': ('jia', 'q')}

        assert ledger.get_claim('jia') is not None
        assert ledger.get_claim('yi') is None
        assert ledger.get_claim('bing') is None
        # Bing must not squeeze into the already jointly allocated result.
        assert ledger._token_assignment('bing', 'q') is None
        assert ledger.token_state('T2')['assigned_report'] == 'jia'
        assert ledger.token_state('T1')['assigned_report'] == 'jia'

        assert ledger.reconcile(batch_id).ok
        repeat = ledger.seal_batch(batch_id)
        assert repeat.created is False
        assert repeat.decision.decision_id == decision.decision_id
        assert ledger.reconcile(batch_id).ok


class TestSealEdgeCases:
    def test_seal_without_feasible_group_does_not_persist_decision(self):
        _, ledger = make_ledger('seal-empty')
        batch_id = 'empty-batch'
        ledger.register_batch(batch_id)
        ledger.record_terminal_failure('A', 'CA', sign_id='A1')
        spec = ReportSpec(
            'only',
            order=1,
            batch_id=batch_id,
            requirements=(requirement('A', 'p', BLANK, token=True),),
        )
        ledger.register_report(spec)
        # No tokens registered.
        result = ledger.seal_batch(batch_id)
        assert result.created is False
        assert result.decision is None
        assert ledger.get_decision(batch_id) is None
        assert ledger.get_claim('only') is None
        # Adding a token later allows a fresh seal rather than a stale empty decision.
        ledger.register_token(
            BlankToken('T1', (TokenScope('A', 'only', 'p'),), batch_id=batch_id)
        )
        second = ledger.seal_batch(batch_id)
        assert second.created is True
        assert second.decision.selected == ('only',)

    def test_unregistered_token_id_raises(self):
        _, ledger = make_ledger('seal-missing-token')
        batch_id = 'b'
        ledger.register_batch(batch_id)
        with pytest.raises(Exception):
            ledger.seal_batch(batch_id, token_ids=['GHOST'])
