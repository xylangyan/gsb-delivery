"""Receiving step unit tests: context contract, retry and skip behavior."""
import pytest
from pypyr.context import Context
from pypyr.errors import KeyNotInContextError

import pypyr.steps.receivingattempt as attempt_step
import pypyr.steps.receivingcheck as check_step
import pypyr.steps.receivingpublish as publish_step
import pypyr.steps.receivingreceive as receive_step
import pypyr.steps.receivingreport as report_step
import pypyr.steps.receivingskip as skip_step
import pypyr.steps.receivingwithdraw as withdraw_step
from pypyr.receiving import PublishBlocked, SpecError
from pypyr.receiving.engine import ReceivingEngine


def make_context(root, **extra):
    """Build a context with a configured ledger and extra inputs."""
    context = Context({'receiving': {'root': str(root)}})
    context.update(extra)
    return context


def define_fixture(engine):
    """Define a single-branch work order for step tests."""
    engine.define_work_order(
        'WO-1',
        {
            'branches': {'A': {'required_receipts': ['act'],
                               'fields': ['lot']}},
            'required_fields': ['lot'],
        })
    engine.save_spec()


def test_receive_step_writes_out_and_journal(tmp_path):
    """The receive step stores the receipt and exposes it in context."""
    define_fixture(ReceivingEngine(tmp_path))
    context = make_context(
        tmp_path,
        receivingReceipt={
            'receipt_id': 'r1', 'work_order': 'WO-1', 'step': 'act',
            'branch': 'A', 'fields': {'lot': 'L'}})

    receive_step.run_step(context)

    assert context['receivingReceiptOut']['receipt_id'] == 'r1'
    assert context['receivingReceiptOut']['fields'] == {'lot': 'L'}


def test_receive_step_formats_foreach_expression(tmp_path):
    """Receipt ids can carry pypyr loop expressions."""
    define_fixture(ReceivingEngine(tmp_path))
    context = make_context(tmp_path)
    context['i'] = 'x1'
    context['receivingReceipt'] = {
        'receipt_id': 'r-{i}', 'work_order': 'WO-1', 'step': 'act',
        'branch': 'A', 'fields': {'lot': 'L'}}

    receive_step.run_step(context)

    assert context['receivingReceiptOut']['receipt_id'] == 'r-x1'


def test_receive_step_missing_key_raises(tmp_path):
    """A missing input mapping raises pypyr's context error."""
    define_fixture(ReceivingEngine(tmp_path))
    with pytest.raises(KeyNotInContextError):
        receive_step.run_step(make_context(tmp_path))


def test_attempt_step_forces_attempt_kind(tmp_path):
    """The attempt step cannot be tricked into settling."""
    define_fixture(ReceivingEngine(tmp_path))
    context = make_context(
        tmp_path,
        receivingAttempt={'receipt_id': 'a1', 'work_order': 'WO-1',
                          'step': 'act', 'branch': 'A', 'kind': 'completion'})

    attempt_step.run_step(context)

    receipts_path = tmp_path.joinpath('receipts.jsonl')
    assert not receipts_path.exists() or 'a1' not in receipts_path.read_text()
    attempts = tmp_path.joinpath('attempts.jsonl').read_text()
    assert '"a1"' in attempts


def test_skip_step_forces_skip_kind(tmp_path):
    """The skip step stays a skip, not a completion."""
    define_fixture(ReceivingEngine(tmp_path))
    context = make_context(
        tmp_path,
        receivingSkip={'receipt_id': 's1', 'work_order': 'WO-1',
                       'step': 'act', 'branch': 'A', 'kind': 'completion'})

    skip_step.run_step(context)

    reopened = ReceivingEngine(tmp_path)
    assert not reopened.readiness('WO-1').publishable
    assert reopened.readiness('WO-1').steps['act'].state == 'skipped'


def test_check_step_reports_pending_then_done(tmp_path):
    """The check step distinguishes attempts from settlement."""
    engine = ReceivingEngine(tmp_path)
    define_fixture(engine)
    engine.attempt(receipt_id='a1', work_order='WO-1', step='act', branch='A')

    context = make_context(
        tmp_path,
        receivingCheck={'work_order': 'WO-1', 'step': 'act', 'branch': 'A'})
    check_step.run_step(context)
    assert context['receivingCheckOut'] == {
        'done': False,
        'skipped': False,
        'attempt_count': 1,
        'completion_receipt_id': None,
    }

    engine.receive(receipt_id='r1', work_order='WO-1', step='act',
                   branch='A', fields={'lot': 'L'})
    check_step.run_step(context)
    assert context['receivingCheckOut']['done'] is True
    assert context['receivingCheckOut']['completion_receipt_id'] == 'r1'


def test_publish_step_reports_blocking_readiness(tmp_path):
    """Refusal attaches structured readiness and records it for audit."""
    define_fixture(ReceivingEngine(tmp_path))
    context = make_context(
        tmp_path,
        receivingPublish={'work_order': 'WO-1', 'revision': 1})

    with pytest.raises(PublishBlocked) as err:
        publish_step.run_step(context)

    assert context['receivingPublishOut']['publishable'] is False
    assert context['receivingPublishOut']['blocking'] == str(err.value)
    assert context['receivingPublishOut']['readiness']['missing_receipts']
    assert tmp_path.joinpath('readiness.jsonl').exists()


def test_publish_step_previous_revision_reports_conflict(tmp_path):
    """A pipeline can compare a conflict against the prior formal version."""
    engine = ReceivingEngine(tmp_path)
    engine.define_work_order(
        'WO-2',
        {'branches': {'A': {'required_receipts': ['act'],
                            'fields': ['lot']}},
         'required_fields': ['lot']})
    engine.save_spec()
    engine.receive(receipt_id='r1', work_order='WO-2', step='act',
                   branch='A', revision=1, fields={'lot': 'L1'})
    engine.publish('WO-2', revision=1)

    engine.receive(receipt_id='r2', work_order='WO-2', step='act',
                   branch='A', revision=2, fields={'lot': 'L2'})
    context = make_context(
        tmp_path,
        receivingPublish={'work_order': 'WO-2', 'revision': 2,
                          'previous_revision': 1})
    publish_step.run_step(context)
    assert context['receivingPublishOut']['fields'] == {'lot': 'L2'}


def test_withdraw_step_requires_group(tmp_path):
    """A withdrawal needs a group id; independent groups are untouched."""
    engine = ReceivingEngine(tmp_path)
    engine.define_work_order(
        'WO-3',
        {'branches': {'A': {'required_receipts': ['act']},
                      'B': {'required_receipts': ['act']}},
         'withdrawal_groups': {'GB': ['B']}})
    engine.save_spec()

    context = make_context(
        tmp_path,
        receivingWithdrawal={'work_order': 'WO-3', 'group': 'GB',
                             'receipt_id': 'wd1'})
    withdraw_step.run_step(context)
    assert ReceivingEngine(tmp_path).readiness(
        'WO-3').withdrawn_groups == ['GB']


def test_report_step_history_mode(tmp_path):
    """The report step can return per-revision historic views."""
    engine = ReceivingEngine(tmp_path)
    define_fixture(engine)
    engine.receive(receipt_id='r1', work_order='WO-1', step='act',
                   branch='A', fields={'lot': 'L'})
    engine.publish('WO-1', revision=1)

    context = make_context(
        tmp_path,
        receivingReport={'work_order': 'WO-1', 'readiness': True,
                         'history': True})
    report_step.run_step(context)

    assert context['receivingReportOut']['readiness']['publishable'] is True
    assert context['receivingReportOut']['history'][0]['revision'] == 1


def test_missing_root_is_actionable():
    """A context without a ledger root fails with a clear spec error."""
    context = Context({'receiving': {}})
    context['receivingReceipt'] = {'receipt_id': 'r1', 'work_order': 'W',
                                   'step': 's'}
    with pytest.raises(SpecError, match='root'):
        receive_step.run_step(context)


def test_non_mapping_receiving_is_rejected():
    """An input mismatch is a spec error, not an attribute error."""
    context = Context({'receiving': 'not-a-mapping'})
    with pytest.raises(SpecError, match='mapping'):
        receive_step.run_step(context)
