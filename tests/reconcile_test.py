import pytest

from pyrsistent import (
    reconciliation_ledger, MountChange, MeasurementChange, ReconciliationError,
    EntityConflict, MeasurementRecord)


def manuscript():
    # Two specimens share a display name; only the stable entity id keeps them apart.
    ledger = reconciliation_ledger()
    return ledger.commit(
        'main', 'init', 'curator', 'open manuscript',
        mounts={
            'sp-1': MountChange(kind='add', path=('drawer', 0), name='Ammonite alpha'),
            'sp-2': MountChange(kind='add', path=('drawer', 1), name='Ammonite alpha'),
        },
        measurements={
            'sp-1': MeasurementChange(name='length', value=10, source_commit='init', author='curator'),
            'sp-2': MeasurementChange(name='length', value=20, source_commit='init', author='curator'),
        })


def test_identity_safe_merge_keeps_provenance():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)

    # Alice detaches the drawer mount and re-attaches on the archive path.
    ledger = ledger.commit(
        'alice', 'a1', 'alice', 'move specimen',
        mounts={'sp-1': MountChange(kind='move', old_path=('drawer', 0),
                                    path=('archive', 'sp-1'), name='Ammonite alpha')})

    # Bob edits the measurement through his still-valid drawer reference.
    ledger = ledger.commit(
        'bob', 'b1', 'bob', 'remeasure',
        measurements={'sp-1': MeasurementChange(name='length', value=12,
                                                source_commit='b1', author='bob')})

    report = ledger.reconcile('alice', 'bob')
    sp1 = report.entities['sp-1']
    sp2 = report.entities['sp-2']

    assert sp1.entity_id == 'sp-1'
    assert sp1.mounts == {('archive', 'sp-1')}
    assert ('drawer', 0) not in sp1.mounts
    record = sp1.measurements['length']
    assert record == MeasurementRecord(name='length', value=12,
                                       source_commit='b1', author='bob')
    # The same-named neighbour must never receive bob's measurement.
    assert sp2.measurements['length'].value == 20
    assert sp2.mounts == {('drawer', 1)}
    assert report.conflicts == {}
    assert (report.base, report.left, report.right) == (base_head, 'a1', 'b1')


def test_tombstone_against_independent_fact_is_conflicted_and_retained():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)

    ledger = ledger.commit(
        'alice', 'a-kill', 'alice', 'withdraw specimen', tombstones=['sp-1'])
    ledger = ledger.commit(
        'bob', 'b-edit', 'bob', 'corrected value pending review',
        measurements={'sp-1': MeasurementChange(name='length', value=13,
                                                source_commit='b-edit', author='bob')})

    report = ledger.reconcile('alice', 'bob')
    assert set(report.conflicts) == {'sp-1'}
    conflict = report.conflicts['sp-1']
    assert isinstance(conflict, EntityConflict)
    assert 'withdrawn' in conflict.reason
    # Both sides' actual work stays inspectable.
    assert conflict.left.alive is False
    assert conflict.right.measurements['length'].value == 13

    sp1 = report.entities['sp-1']
    assert sp1.disputed is True
    assert sp1.alive is True
    assert sp1.measurements['length'].source_commit == 'b-edit'


def test_agreed_tombstone_withdraws_entity_but_keeps_audit_state():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)
    ledger = ledger.commit('alice', 'a-kill', 'alice', tombstones=['sp-1'])
    ledger = ledger.commit('bob', 'b-kill', 'bob', tombstones=['sp-1'])

    report = ledger.reconcile('alice', 'bob')
    assert report.conflicts == {}
    assert report.entities['sp-1'].alive is False
    # The withdrawn entity is still queryable with its history.
    assert ledger.entity_at('a-kill', 'sp-1').alive is False
    assert ledger.entity_at(base_head, 'sp-1').alive is True


def test_mount_removal_only_touches_that_mount_and_keeps_independent_reference():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)
    ledger = ledger.commit(
        'alice', 'a-detach', 'alice', 'detach one mount only',
        mounts={'sp-1': MountChange(kind='remove', old_path=('drawer', 0))})
    # Bob independently adds a second valid reference to the same entity.
    ledger = ledger.commit(
        'bob', 'b-attach', 'bob',
        mounts={'sp-1': MountChange(kind='add', path=('lab', 'bench'),
                                    name='Ammonite alpha')})

    report = ledger.reconcile('alice', 'bob')
    sp1 = report.entities['sp-1']
    assert ('drawer', 0) not in sp1.mounts
    assert sp1.mounts == {('lab', 'bench')}
    assert report.conflicts == {}


def test_dual_measurement_edits_conflict_with_both_values_retained():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)
    ledger = ledger.commit(
        'alice', 'a-m', 'alice',
        measurements={'sp-1': MeasurementChange(name='length', value=11,
                                                source_commit='a-m', author='alice')})
    ledger = ledger.commit(
        'bob', 'b-m', 'bob',
        measurements={'sp-1': MeasurementChange(name='length', value=12,
                                                source_commit='b-m', author='bob')})

    report = ledger.reconcile('alice', 'bob')
    conflict = report.conflicts['sp-1']
    assert 'edited on both branches' in conflict.reason
    assert conflict.left.value == 11 and conflict.right.value == 12
    assert conflict.left.source_commit == 'a-m'
    assert conflict.right.source_commit == 'b-m'


def test_snapshots_are_immutable_and_branch_history_is_isolated():
    ledger = manuscript()
    before = ledger
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)
    ledger = ledger.commit(
        'alice', 'a-detach', 'alice',
        mounts={'sp-1': MountChange(kind='remove', old_path=('drawer', 0))})

    # The earlier manuscript reopens unchanged.
    assert before.entity_at(base_head, 'sp-1').mounts == {('drawer', 0)}
    # Directory changes on alice never rewrite bob's history.
    assert ledger.entity_at(ledger.heads['bob'], 'sp-1').mounts == {('drawer', 0)}

    history = ledger.history('sp-1')
    assert [c.author for c in history] == ['curator', 'alice']
    assert history[0].id == 'init'


def test_accept_records_reconciliation_as_a_new_revision():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)
    ledger = ledger.commit(
        'bob', 'b1', 'bob',
        measurements={'sp-1': MeasurementChange(name='length', value=12,
                                                source_commit='b1', author='bob')})
    report = ledger.reconcile('alice', 'bob')
    accepted = ledger.accept('main', report, 'merge-1', 'curator', 'accept merge')

    assert accepted.heads['main'] == 'merge-1'
    state = accepted.entity_at('merge-1', 'sp-1')
    assert state.measurements['length'].value == 12
    assert state.measurements['length'].source_commit == 'b1'
    # The pre-merge manuscript remains a valid, reopenable product.
    assert ledger.entity_at(base_head, 'sp-1').measurements['length'].value == 10


def test_accept_onto_moved_branch_replays_to_reconciled_state():
    ledger = manuscript()
    base_head = ledger.heads['main']
    ledger = ledger.branch('alice', base_head).branch('bob', base_head)
    # Alice moves the specimen; bob remeasures. Then alice adds another commit.
    ledger = ledger.commit(
        'alice', 'a1', 'alice',
        mounts={'sp-1': MountChange(kind='move', old_path=('drawer', 0),
                                    path=('archive', 'sp-1'), name='Ammonite alpha')})
    ledger = ledger.commit(
        'bob', 'b1', 'bob',
        measurements={'sp-1': MeasurementChange(name='length', value=12,
                                                source_commit='b1', author='bob')})
    ledger = ledger.commit(
        'alice', 'a2', 'alice', 'note',
        measurements={'sp-1': MeasurementChange(name='weight', value=5,
                                                source_commit='a2', author='alice')})

    report = ledger.reconcile('alice', 'bob')
    accepted = ledger.accept('alice', report, 'merge-on-alice', 'curator')
    head = accepted.heads['alice']
    for entity_id, expected in report.entities.items():
        assert accepted.entity_at(head, entity_id) == expected


def test_long_branch_footprint_is_bounded_and_structure_is_shared():
    ledger = reconciliation_ledger()
    size = 300
    ledger = ledger.commit(
        'main', 'bulk', 'curator',
        mounts={'sp-{0}'.format(i): MountChange(kind='add', path=('drawer', i),
                                                name='shared name')
                for i in range(size)},
        measurements={'sp-{0}'.format(i): MeasurementChange(
            name='length', value=i, source_commit='bulk', author='curator')
            for i in range(size)})
    bulk = ledger
    ledger = ledger.branch('long', 'main')
    for i in range(25):
        eid = 'sp-{0}'.format(i)
        ledger = ledger.commit(
            'long', 'touch-{0}'.format(i), 'alice',
            measurements={eid: MeasurementChange(name='length', value=i + 1000,
                                                 source_commit='touch-{0}'.format(i),
                                                 author='alice')})

    for i in range(25):
        diff = ledger.diffs['touch-{0}'.format(i)]
        assert len(diff.measurements) == 1 and len(diff.mounts) == 0
    assert bulk.entities_at('bulk')['sp-299'].measurements['length'].value == 299
    assert ledger.entities_at(ledger.heads['long'])['sp-299'].measurements['length'].value == 299
    assert ledger.entities_at(ledger.heads['long'])['sp-0'].measurements['length'].value == 1000

    # The large original manuscript node is shared by identity: long branches
    # only add small one-identity diffs instead of copying the old manuscript.
    assert ledger.diffs['bulk'] is bulk.diffs['bulk']
    assert all(ledger.commits[cid] is bulk.commits[cid] for cid in bulk.commits)
    assert len(ledger.diffs['bulk'].mounts) == size


def test_validation_errors():
    ledger = reconciliation_ledger()
    with pytest.raises(ReconciliationError):
        ledger.commit('nope', 'x', 'a')
    with pytest.raises(ReconciliationError):
        ledger.entity_at('ghost', 'sp-1')
    with pytest.raises(ReconciliationError):
        ledger.branch('main')
    duplicate = ledger.commit('main', 'c1', 'a')
    with pytest.raises(ReconciliationError):
        duplicate.commit('main', 'c1', 'a')
