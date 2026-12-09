"""Shared helpers for the receiving steps.

Every receiving step delegates to one ReceivingEngine built from
context['receiving'], so pypyr's `run`, `skip`, `while`, `foreach`, `retry`,
`swallow` and control-of-flow decorators govern when and how often a step
runs. The ledger only enforces stable identity and duplicity of formal
receipts.

Context['receiving'] shape:
    root: ledger root directory. Mandatory.
    work_orders: optional spec mapping. A mapping here is used for this run
        and saved to {root}/work_orders.json for later runs.
"""
import logging

from pypyr.receiving.engine import ReceivingEngine
from pypyr.receiving.errors import PublishBlocked, SpecError
from pypyr.receiving.evaluation import Account, FieldValue, revision_view

logger = logging.getLogger(__name__)

ENGINE_KEY = 'receiving'


def get_engine(context, caller):
    """Return a ReceivingEngine configured from context['receiving']."""
    context.assert_key_has_value(key=ENGINE_KEY, caller=caller)
    receiving = context[ENGINE_KEY]
    if not isinstance(receiving, dict):
        raise SpecError('context["receiving"] must be a mapping.')

    root = receiving.get('root')
    if not root:
        raise SpecError('context["receiving"]["root"] must be set.')

    work_orders = receiving.get('work_orders')
    engine = ReceivingEngine(root=root, spec=work_orders)
    if work_orders and not engine.spec_path.exists():
        engine.save_spec()
    return engine


def get_payload(context, key, caller):
    """Return the formatted receipt payload mapping at context[key].

    Formatting is applied here, not in the `in` decorator, so pipeline
    expressions such as `{i}` from foreach and `{retryCounter}` resolve with
    pypyr's own substitution rules.
    """
    context.assert_key_has_value(key=key, caller=caller)
    payload = context.get_formatted(key)
    if not isinstance(payload, dict):
        raise SpecError(f'context[{key!r}] must be a mapping.')
    return payload


def run_receive(context, caller):
    """Record a formal completion receipt by stable identity."""
    engine = get_engine(context, caller)
    payload = get_payload(context, 'receivingReceipt', caller)
    receipt = engine.receive(payload)
    context['receivingReceiptOut'] = receipt.to_json()
    return receipt


def run_attempt(context, caller):
    """Record a try that must not settle a step."""
    engine = get_engine(context, caller)
    payload = dict(get_payload(context, 'receivingAttempt', caller))
    payload['kind'] = 'attempt'
    receipt = engine.receive(payload)
    context['receivingAttemptOut'] = receipt.to_json()
    return receipt


def run_skip(context, caller):
    """Record a deliberate skip. The step stays not done."""
    engine = get_engine(context, caller)
    payload = dict(get_payload(context, 'receivingSkip', caller))
    payload['kind'] = 'skip'
    receipt = engine.receive(payload)
    context['receivingSkipOut'] = receipt.to_json()
    return receipt


def run_withdraw(context, caller):
    """Retire one approved branch group."""
    engine = get_engine(context, caller)
    payload = get_payload(context, 'receivingWithdrawal', caller)
    return engine.withdraw_group(
        work_order=payload['work_order'],
        group_id=payload['group'],
        receipt_id=payload.get('receipt_id'),
        revision=payload.get('revision', 1),
        actor=payload.get('actor'),
        source=payload.get('source'))


def _previous_account(engine, work_order, previous_revision):
    """Rebuild a previous Account from its published version."""
    payload = engine.account_for(work_order, previous_revision)
    if payload is None:
        return None
    return Account(
        work_order=payload['work_order'],
        revision=payload['revision'],
        fields=payload['fields'],
        field_sources={
            field: FieldValue(field=source['field'],
                              branch=source['branch'],
                              receipt_id=source['receipt_id'],
                              presence=source['presence'],
                              value=source['value'])
            for field, source in payload['field_sources'].items()
        },
        branch_receipts=payload['branch_receipts'],
        consolidated_branches=payload.get('consolidated_branches'))


def run_check(context, caller):
    """Report whether a stable step already has a live completion receipt.

    Writes context['receivingCheckOut']:
        done: bool. True only for a live completion receipt.
        skipped: bool. True for a deliberate skip with no newer completion.
        attempt_count: recorded attempts for the identity.
    """
    engine = get_engine(context, caller)
    payload = get_payload(context, 'receivingCheck', caller)
    evidence = engine.store.evidence(payload['work_order'], payload['step'],
                                     payload.get('branch', 'main'),
                                     payload.get('revision', 1))
    context['receivingCheckOut'] = {
        'done': evidence.is_done,
        'skipped': evidence.is_skipped,
        'attempt_count': evidence.attempt_count,
        'completion_receipt_id': (
            evidence.effective_completion().receipt_id
            if evidence.is_done else None),
    }
    return context['receivingCheckOut']


def run_publish(context, caller):
    """Consolidate and publish one work order revision.

    Raises PublishBlocked with full readiness attached when gates fail, so a
    pypyr failure handler or `swallow` can react like any other step error.
    """
    engine = get_engine(context, caller)
    payload = get_payload(context, 'receivingPublish', caller)
    work_order = payload['work_order']
    revision = payload.get('revision')
    previous = None
    previous_revision = payload.get('previous_revision')
    if previous_revision is not None:
        previous = _previous_account(engine, work_order, previous_revision)

    try:
        account = engine.publish(work_order,
                                 revision=revision,
                                 previous_account=previous)
    except PublishBlocked as err:
        engine.record_readiness(err.readiness)
        context['receivingPublishOut'] = {
            'publishable': False,
            'blocking': str(err),
            'readiness': err.readiness.to_json(),
        }
        raise

    context['receivingPublishOut'] = account.to_json()
    return account


def run_report(context, caller):
    """Write readiness and/or the full historic revision views to context."""
    engine = get_engine(context, caller)
    payload = get_payload(context, 'receivingReport', caller)
    work_order = payload['work_order']

    report = {}
    if payload.get('readiness', True):
        readiness = engine.readiness(work_order,
                                     revision=payload.get('revision'))
        engine.record_readiness(readiness)
        report['readiness'] = readiness.to_json()

    if payload.get('history'):
        work_order_def = engine.work_order_def(work_order)
        report['history'] = [
            revision_view(work_order_def, engine.store, revision).to_json()
            for revision in engine.revisions(work_order)
        ]

    context['receivingReportOut'] = report
    return report
