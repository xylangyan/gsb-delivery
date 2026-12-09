"""Consolidation, publish gating, conflicts and version history tests."""
import copy

import pytest

from pypyr.receiving import PublishBlocked, SpecError
from pypyr.receiving.evaluation import (STATE_DONE,
                                        STATE_PENDING,
                                        STATE_SKIPPED)


def receipts_for_publish(engine):
    """Write a complete, agreeing receipt set for the fixture work order."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6}, source='intake-A')
    engine.receive(receipt_id='A-check-1', work_order='WO-42',
                   step='check', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6}, source='intake-A')
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': 6}, source='intake-B')


def test_completion_settles_step_attempt_does_not(engine):
    """Only a completion receipt produces a done state."""
    engine.receive(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1', 'qty': 6})
    engine.attempt(receipt_id='B-check-a1', work_order='WO-42', step='check',
                   branch='B', revision=1)

    readiness = engine.readiness('WO-42')
    assert readiness.steps['check'].state == STATE_DONE
    assert not readiness.publishable
    assert readiness.missing_receipts == {
        'A': [{'step': 'receive', 'state': 'missing'}],
        'B': [{'step': 'check', 'state': 'missing'}],
    }


def test_outage_without_receipt_is_pending_not_done(engine):
    """An interrupted run with no settlement record stays pending."""
    engine.attempt(receipt_id='A-receive-a1', work_order='WO-42',
                   step='receive', branch='A', revision=1)

    readiness = engine.readiness('WO-42')
    assert readiness.steps['receive'].state == STATE_PENDING
    assert readiness.steps['receive'].attempt_count == 1
    assert not readiness.publishable


def test_skip_leaves_step_not_done(engine):
    """A deliberate skip is visible but does not settle the step."""
    engine.skip(receipt_id='A-receive-skip', work_order='WO-42',
                step='receive', branch='A', revision=1)

    readiness = engine.readiness('WO-42')
    assert readiness.steps['receive'].state == STATE_SKIPPED
    assert {'step': 'receive', 'state': 'skipped'} in \
        readiness.missing_receipts['A']


def test_two_branch_consolidation_publishes_on_agreement(engine):
    """Both approved branches agree on typed values; the ledger publishes."""
    receipts_for_publish(engine)
    account = engine.publish('WO-42', revision=1)

    assert account.fields == {'lot': 'L-1', 'qty': 6}
    assert account.consolidated_branches == ['A', 'B']
    assert account.branch_receipts == {
        'A': {'receive': 'A-receive-1', 'check': 'A-check-1'},
        'B': {'check': 'B-check-1'},
    }


def test_publish_blocked_when_branch_lacks_receipt(engine):
    """A missing necessary receipt keeps the whole ledger unpublished."""
    engine.receive(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='B-check-1', work_order='WO-42', step='check',
                   branch='B', revision=1, fields={'lot': 'L-1', 'qty': 6})

    readiness = engine.readiness('WO-42')
    assert not readiness.publishable
    assert readiness.missing_receipts['A'] == [
        {'step': 'receive', 'state': 'missing'}]

    with pytest.raises(PublishBlocked) as err:
        engine.publish('WO-42', revision=1)
    assert err.value.readiness is not None
    assert engine.accounts('WO-42') == []


def test_typed_json_conflict_blocks_publish(engine):
    """A string '6' does not agree with the number 6."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='A-check-1', work_order='WO-42',
                   step='check', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': '6'})

    readiness = engine.readiness('WO-42')
    assert not readiness.publishable
    conflict = readiness.conflicts['qty']
    assert [value.branch for value in conflict.values] == ['A', 'B']
    assert [value.value for value in conflict.values] == [6, '6']
    assert conflict.previous is None


def test_boolean_and_number_do_not_agree(engine):
    """True is not JSON-equal to 1."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 1})
    engine.receive(receipt_id='A-check-1', work_order='WO-42',
                   step='check', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 1})
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': True})

    assert not engine.readiness('WO-42').publishable


def test_missing_field_and_null_are_distinguishable(engine):
    """Missing is reported as missing; explicit null is reported as null."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1'})
    engine.receive(receipt_id='A-check-1', work_order='WO-42',
                   step='check', branch='A', revision=1,
                   fields={'lot': 'L-1'})
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': None})

    readiness = engine.readiness('WO-42')
    assert readiness.missing_fields == {'qty': ['A']}
    assert readiness.null_fields == {'qty': ['B']}
    assert 'qty' not in readiness.conflicts


def test_nullable_field_allows_explicit_null(engine):
    """An approved nullable field may carry null and still publish."""
    engine.define_work_order(
        'WO-NULL',
        {
            'branches': {
                'A': {'required_receipts': ['r'], 'fields': ['note'],
                      'nullable_fields': ['note']},
            },
            'required_fields': ['note'],
        })
    engine.receive(receipt_id='A-r', work_order='WO-NULL', step='r',
                   branch='A', revision=1, fields={'note': None})

    account = engine.publish('WO-NULL', revision=1)
    assert account.fields == {'note': None}
    assert account.field_sources['note'].presence == 'null'


def test_two_nulls_agree(engine):
    """Two explicit nulls are the same JSON value and agree."""
    engine.define_work_order(
        'WO-NULL',
        {
            'branches': {
                'A': {'required_receipts': ['r'], 'fields': ['note'],
                      'nullable_fields': ['note']},
                'B': {'required_receipts': ['r'], 'fields': ['note'],
                      'nullable_fields': ['note']},
            },
            'required_fields': ['note'],
        })
    engine.receive(receipt_id='A-r', work_order='WO-NULL', step='r',
                   branch='A', revision=1, fields={'note': None})
    engine.receive(receipt_id='B-r', work_order='WO-NULL', step='r',
                   branch='B', revision=1, fields={'note': None})

    assert engine.publish('WO-NULL', revision=1).fields == {'note': None}


def test_conflict_surfaces_previous_formal_value(engine):
    """A conflict can be compared against the old published revision."""
    receipts_for_publish(engine)
    v1 = engine.publish('WO-42', revision=1)
    engine.receive(receipt_id='A-receive-2', work_order='WO-42',
                   step='receive', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.receive(receipt_id='A-check-2', work_order='WO-42',
                   step='check', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.receive(receipt_id='B-check-2', work_order='WO-42',
                   step='check', branch='B', revision=2,
                   fields={'lot': 'L-1', 'qty': 8})

    readiness = engine.readiness('WO-42', revision=2, previous_account=v1)
    conflict = readiness.conflicts['qty']
    assert conflict.previous.value == 6
    assert conflict.previous.branch == 'A'
    assert conflict.previous.receipt_id == 'A-receive-1'
    assert [value.value for value in conflict.values] == [7, 8]


def test_withdrawn_group_does_not_disturb_independent_group(engine):
    """Withdrawal retires only its own group; the independent group stays."""
    receipts_for_publish(engine)
    assert engine.readiness('WO-42').publishable

    engine.withdraw_group('WO-42', 'GB', revision=1, receipt_id='WD-GB-1')
    readiness = engine.readiness('WO-42')
    assert readiness.withdrawn_groups == ['GB']
    assert readiness.steps['receive'].branches == ['A']
    assert readiness.steps['check'].branches == ['A']

    account = engine.publish('WO-42', revision=1)
    assert account.consolidated_branches == ['A']
    assert 'B' not in account.branch_receipts


def test_withdrawal_leaves_independent_group_done(engine):
    """The independent group's receipts keep their real done state."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='A-check-1', work_order='WO-42',
                   step='check', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})

    engine.withdraw_group('WO-42', 'GB', revision=1)
    readiness = engine.readiness('WO-42')
    assert readiness.steps['check'].state == STATE_DONE
    assert readiness.publishable


def test_reused_receipt_cannot_settle_two_branches(engine):
    """One formal receipt id used on two branches does not settle both."""
    shared = dict(receipt_id='shared-check', work_order='WO-42',
                  step='check', branch='A', revision=1,
                  fields={'lot': 'L-1', 'qty': 6})
    engine.receive(shared)
    # B tries to claim A's receipt as its own.
    engine.store._by_id[shared['receipt_id']].branch = 'A'
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})

    readiness = engine.readiness('WO-42')
    assert not readiness.publishable
    assert 'B' in readiness.missing_receipts


def test_unapproved_branch_never_publishes(engine):
    """Evidence from a branch outside the spec is surfaced, not counted."""
    receipts_for_publish(engine)
    engine.receive(receipt_id='X-check-1', work_order='WO-42', step='check',
                   branch='X', revision=1, fields={'lot': 'L-1', 'qty': 6})

    readiness = engine.readiness('WO-42')
    assert readiness.unapproved_branches == ['X']
    account = engine.publish('WO-42', revision=1)
    assert 'X' not in account.consolidated_branches


def test_unapproved_branch_never_blocks_publish(engine):
    """An unapproved branch cannot veto an approved consolidation."""
    receipts_for_publish(engine)
    engine.receive(receipt_id='X-check-1', work_order='WO-42', step='check',
                   branch='X', revision=1, fields={'lot': 'L-9', 'qty': 1})

    assert engine.readiness('WO-42').publishable


def test_account_is_not_written_until_gates_pass(engine):
    """Nothing publishes, and nothing is recorded, while a gate is open."""
    engine.receive(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1', 'qty': 6})

    with pytest.raises(PublishBlocked):
        engine.publish('WO-42', revision=1)

    assert engine.accounts('WO-42') == []


def test_revision_view_is_historical_and_versioned(engine):
    """A later revision does not rewrite the earlier revision's view."""
    receipts_for_publish(engine)
    engine.publish('WO-42', revision=1)

    engine.withdraw_group('WO-42', 'GB', revision=2, receipt_id='WD-GB-2',
                          source='control')
    engine.receive(receipt_id='A-receive-2', work_order='WO-42',
                   step='receive', branch='A', revision=2,
                   fields={'lot': 'L-2', 'qty': 9}, source='intake-A-v2')
    engine.receive(receipt_id='A-check-2', work_order='WO-42',
                   step='check', branch='A', revision=2,
                   fields={'lot': 'L-2', 'qty': 9}, source='intake-A-v2')

    v1 = engine.revision('WO-42', 1)
    assert v1.fields['lot'].value == 'L-1'
    assert v1.fields['qty'].value == 6
    assert v1.steps['check'].state == STATE_DONE
    assert v1.compliance == [
        {'step': 'receive', 'state': 'done', 'attempts': 0,
         'swallowed_attempts': 0},
        {'step': 'check', 'state': 'done', 'attempts': 0,
         'swallowed_attempts': 0},
    ]
    assert v1.sources == ['intake-A', 'intake-B']

    v2 = engine.revision('WO-42', 2)
    assert v2.fields['lot'].value == 'L-2'
    assert {'withdrawn_group': 'GB'} in v2.compliance
    assert v2.sources == ['control', 'intake-A-v2']


def test_revision_view_shows_skips_and_swallowed_failures(engine):
    """Historic compliance includes skip and swallowed-failure evidence."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.attempt(receipt_id='A-check-a1', work_order='WO-42',
                   step='check', branch='A', revision=1, swallowed=True)
    engine.skip(receipt_id='A-check-skip', work_order='WO-42', step='check',
                branch='A', revision=1)

    view = engine.revision('WO-42', 1)
    check_entry = [entry for entry in view.compliance
                   if entry.get('step') == 'check'][0]
    assert check_entry['state'] == STATE_SKIPPED
    assert check_entry['attempts'] == 1
    assert check_entry['swallowed_attempts'] == 1


def test_revision_view_tracks_sources_of_withdrawals(engine):
    """Withdrawal provenance is visible in the revision view."""
    receipts_for_publish(engine)
    engine.withdraw_group('WO-42', 'GB', revision=1, receipt_id='WD-GB-1',
                          source='control-desk')

    view = engine.revision('WO-42', 1)
    assert 'control-desk' in view.sources
    assert 'intake-A' in view.sources
    assert 'intake-B' in view.sources


def test_closure_names_changed_fields_and_affected_ledgers(engine):
    """A re-publish only names the fields and ledgers it really changes."""
    receipts_for_publish(engine)
    v1 = engine.publish('WO-42', revision=1)
    engine.reference_ledger('duty-book-9', 'WO-42', revision=-1)
    engine.reference_ledger('unrelated-book', 'WO-OTHER', revision=-1)

    engine.withdraw_group('WO-42', 'GB', revision=2, receipt_id='WD-GB-2')
    engine.receive(receipt_id='A-receive-2', work_order='WO-42',
                   step='receive', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.receive(receipt_id='A-check-2', work_order='WO-42',
                   step='check', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.publish('WO-42', revision=2)

    closure = engine.closure('WO-42', 2, previous_revision=1,
                             previous_account=v1)
    assert closure['changed_fields'] == ['qty']
    assert closure['affected_ledgers'] == ['duty-book-9']


def test_closure_does_not_touch_pinned_ledgers(engine):
    """A ledger pinned to another revision is outside the closure."""
    receipts_for_publish(engine)
    engine.publish('WO-42', revision=1)
    engine.reference_ledger('pinned', 'WO-42', revision=1)

    engine.withdraw_group('WO-42', 'GB', revision=2, receipt_id='WD-GB-2')
    engine.receive(receipt_id='A-receive-2', work_order='WO-42',
                   step='receive', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.receive(receipt_id='A-check-2', work_order='WO-42',
                   step='check', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.publish('WO-42', revision=2)

    closure = engine.closure('WO-42', 2,
                             previous_revision=1)
    assert 'pinned' not in closure['affected_ledgers']


def test_spec_validation_rejects_bad_shapes():
    """Malformed specs fail at definition time, not at consolidation."""
    from pypyr.receiving import WorkOrderSpec

    with pytest.raises(SpecError, match='unknown branches'):
        WorkOrderSpec.from_dict({
            'work_orders': {
                'W': {
                    'branches': {'A': {}},
                    'withdrawal_groups': {'G': ['B']},
                }
            }
        })

    with pytest.raises(SpecError, match='nullable'):
        WorkOrderSpec.from_dict({
            'work_orders': {
                'W': {
                    'branches': {
                        'A': {'fields': [], 'nullable_fields': ['x']},
                    },
                }
            }
        })

    with pytest.raises(SpecError, match='more than one'):
        WorkOrderSpec.from_dict({
            'work_orders': {
                'W': {
                    'branches': {'A': {}, 'B': {}},
                    'withdrawal_groups': {'G1': ['A'], 'G2': ['A']},
                }
            }
        })


def test_account_roundtrips_through_json(engine):
    """A published ledger is a JSON-safe, restorable record."""
    receipts_for_publish(engine)
    account = engine.publish('WO-42', revision=1)

    persisted = engine.account_for('WO-42', 1)
    assert persisted == _json_roundtrip(account.to_json())
    assert persisted['fields'] == copy.deepcopy(account.fields)


def _json_roundtrip(payload):
    """Round trip through JSON text exactly as the journal does."""
    import json
    return json.loads(json.dumps(payload, sort_keys=True))


def test_backfill_reports_closure_and_affected_ledgers(engine):
    """Backfill only touches the consolidated ledger and its real referees."""
    engine.receive(receipt_id='A-check-1', work_order='WO-42', step='check',
                   branch='A', revision=1, fields={'lot': 'L-1', 'qty': 6})
    engine.reference_ledger('book-follows', 'WO-42', revision=-1)
    engine.reference_ledger('unrelated', 'WO-OTHER', revision=-1)

    with pytest.raises(PublishBlocked):
        engine.backfill('WO-42', 1)

    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})

    closure = engine.backfill('WO-42', 1)
    assert closure['changed_fields'] == ['lot', 'qty']
    assert closure['affected_ledgers'] == ['book-follows']

    # Repeating a completed revision writes no second ledger record.
    before = len(engine.accounts('WO-42'))
    engine.backfill('WO-42', 1)
    assert len(engine.accounts('WO-42')) == before


def test_required_field_must_be_approved_by_every_live_branch(engine):
    """A branch that does not approve a required field blocks publish."""
    engine.define_work_order(
        'WO-REQ',
        {
            'branches': {
                'A': {'required_receipts': ['r'], 'fields': ['lot']},
                'B': {'required_receipts': ['r'], 'fields': []},
            },
            'required_fields': ['lot'],
        })
    engine.receive(receipt_id='A-r', work_order='WO-REQ', step='r',
                   branch='A', revision=1, fields={'lot': 'L-1'})
    engine.receive(receipt_id='B-r', work_order='WO-REQ', step='r',
                   branch='B', revision=1)

    readiness = engine.readiness('WO-REQ')
    assert readiness.missing_fields == {'lot': ['B']}
    assert not readiness.publishable


def test_backfill_after_withdrawal_names_only_live_branches(engine):
    """A withdrawal changes the closure to the live group only."""
    receipts_for_publish(engine)
    v1 = engine.publish('WO-42', revision=1)
    engine.withdraw_group('WO-42', 'GB', revision=2)
    engine.receive(receipt_id='A-receive-2', work_order='WO-42',
                   step='receive', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='A-check-2', work_order='WO-42',
                   step='check', branch='A', revision=2,
                   fields={'lot': 'L-1', 'qty': 6})

    closure = engine.backfill('WO-42', 2, previous_account=v1)
    assert closure['affected_branches'] == ['A']


def test_skip_after_completion_leaves_step_not_done(engine):
    """A deliberate skip written after completion retires the completion."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.skip(receipt_id='A-receive-skip', work_order='WO-42',
                step='receive', branch='A', revision=1)

    readiness = engine.readiness('WO-42')
    assert readiness.steps['receive'].state == STATE_SKIPPED
    assert not readiness.steps['receive'].is_done
    assert not readiness.publishable


def test_same_branch_disagreeing_receipts_conflict(engine):
    """One branch's own receipts must agree on a shared field."""
    engine.receive(receipt_id='A-receive-1', work_order='WO-42',
                   step='receive', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 6})
    engine.receive(receipt_id='A-check-1', work_order='WO-42',
                   step='check', branch='A', revision=1,
                   fields={'lot': 'L-1', 'qty': 7})
    engine.receive(receipt_id='B-check-1', work_order='WO-42',
                   step='check', branch='B', revision=1,
                   fields={'lot': 'L-1', 'qty': 7})

    readiness = engine.readiness('WO-42')
    conflict = readiness.conflicts['qty']
    assert [value.branch for value in conflict.values] == ['A', 'A', 'B']
    assert [value.value for value in conflict.values] == [6, 7, 7]
    assert not readiness.publishable
