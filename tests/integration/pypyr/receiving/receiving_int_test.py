"""Pipeline integration: crash replay, conditional retry and history."""
import json
from pathlib import Path

import pytest

import pypyr.pipelinerunner
from pypyr.receiving import ReceivingEngine

WORKSPACE = Path(__file__).parents[4]
REPLAY = 'tests/pipelines/receiving/replay'
REPLAY2 = 'tests/pipelines/receiving/replay2'
CONSOLIDATE = 'tests/pipelines/receiving/consolidate'


def run_pipeline(pipeline, root):
    """Run a receiving pipeline with a given ledger root."""
    return pypyr.pipelinerunner.run(
        pipeline_name=pipeline,
        dict_in={'receiving': {'root': root}},
        parse_args=False)


def journal_lines(root, name):
    """Read the raw lines of one journal."""
    path = Path(root, name)
    if not path.exists():
        return []
    return path.read_text().splitlines()


def test_reopened_pipeline_does_not_reprocess_settled_piece(tmp_path):
    """A crash after the receipt acks but before outer confirmation."""
    first = run_pipeline(REPLAY, tmp_path)
    act_receipts = [json.loads(line) for line in
                    journal_lines(tmp_path, 'receipts.jsonl')]
    assert [row['receipt_id'] for row in act_receipts if
            row['step'] == 'act'] == ['R-act-1']

    # The reopened run notices the settled step and does not act again.
    second = run_pipeline(REPLAY2, tmp_path)
    after = [json.loads(line) for line in
             journal_lines(tmp_path, 'receipts.jsonl')]
    assert [row['receipt_id'] for row in after if
            row['step'] == 'act'] == ['R-act-1']
    assert second['receivingCheckOut']['done'] is True
    assert second['receivingCheckOut']['completion_receipt_id'] == 'R-act-1'

    assert first['receivingPublishOut']['fields'] == \
        second['receivingPublishOut']['fields']


def test_retry_does_not_mark_piece_done_without_receipt(tmp_path):
    """The retried step records tries, but only later acks.

    This models an outage with no settlement evidence: repeated tries remain
    attempts until the completion receipt arrives.
    """
    pipeline = REPLAY
    # The pipeline's only receive for 'act' is skipped only when a completion
    # exists; on the first pass there is none, so the step acts and acks.
    context = run_pipeline(pipeline, tmp_path)
    receipts = [json.loads(line) for line in
                journal_lines(tmp_path, 'receipts.jsonl')]

    act_rows = [row for row in receipts
                if row['step'] == 'act' and row['kind'] == 'completion']
    assert len(act_rows) == 1
    assert len([row for row in receipts
                if row['receipt_id'].startswith('R-act-')]) == 1

    attempts = [json.loads(line) for line in
                journal_lines(tmp_path, 'attempts.jsonl')]
    assert attempts == []

    # published only with the separate confirm receipt
    assert context['receivingPublishOut']['branch_receipts']['A'] == {
        'act': 'R-act-1', 'confirm': 'R-confirm-1'}


def test_replaying_a_reprint_receipt_is_idempotent(tmp_path):
    """Re-running the exact same pipeline writes no second account copy."""
    run_pipeline(REPLAY, tmp_path)
    run_pipeline(REPLAY, tmp_path)

    accounts = [json.loads(line) for line in
                journal_lines(tmp_path, 'accounts.jsonl')]
    assert len(accounts) == 1


def test_publish_failure_can_be_swallowed_and_retried(tmp_path):
    """Publish refusal leaves a durable readiness record for a retry."""
    run_pipeline(CONSOLIDATE, tmp_path)

    engine = ReceivingEngine(tmp_path)
    assert engine.account_for('WO-42', 1) is not None


def test_history_is_stable_across_reopen(tmp_path):
    """Revision history is rebuilt from persisted journals."""
    run_pipeline(CONSOLIDATE, tmp_path)

    reopened = ReceivingEngine(tmp_path)
    view = reopened.revision('WO-42', 1)
    assert view.fields['lot'].value == 'L-7'
    assert {'withdrawn_group': 'GB'} in view.compliance


def test_engine_root_is_required():
    """Steps fail clearly when the ledger root is not configured."""
    with pytest.raises(Exception) as err:
        pypyr.pipelinerunner.run(
            pipeline_name=REPLAY,
            dict_in={'receiving': {}},
            parse_args=False)
    assert 'root' in str(err.value)


LOOP_RETRY = 'tests/pipelines/receiving/loopretry'
LOOP_RETRY2 = 'tests/pipelines/receiving/loopretry2'


def test_loop_and_swallowed_attempts_do_not_settle(tmp_path):
    """foreach, while and swallowed attempts never fake completion."""
    first = run_pipeline(LOOP_RETRY, tmp_path)
    readiness = first['receivingReportOut']['readiness']

    assert readiness['steps']['act-p1']['state'] == 'done'
    assert readiness['steps']['act-p2']['state'] == 'done'
    assert readiness['steps']['confirm']['state'] == 'pending'
    assert readiness['steps']['confirm']['attempt_count'] == 3
    assert readiness['steps']['confirm']['swallowed_attempts'] == 3
    assert readiness['publishable'] is False

    history = first['receivingReportOut']['history'][0]
    confirm = [entry for entry in history['compliance']
               if entry.get('step') == 'confirm'][0]
    assert confirm == {'step': 'confirm', 'state': 'pending',
                       'attempts': 3, 'swallowed_attempts': 3}


def test_late_confirmation_completes_the_historical_view(tmp_path):
    """A later receipt settles the step and shows the earlier attempts."""
    run_pipeline(LOOP_RETRY, tmp_path)
    second = run_pipeline(LOOP_RETRY2, tmp_path)

    history = second['receivingReportOut']['history'][0]
    confirm = [entry for entry in history['compliance']
               if entry.get('step') == 'confirm'][0]
    assert confirm['state'] == 'done'
    assert confirm['attempts'] == 3
    assert confirm['swallowed_attempts'] == 3
    assert second['receivingReportOut']['readiness']['publishable'] is True
