"""intake.py unit tests for source-scoped tracking and revocation."""
import pytest

from pypyr.context import Context
from pypyr.errors import IntakeConflictError
from pypyr.intake import (LEDGER_KEY,
                          get_ledger,
                          get_sources,
                          revoke,
                          track_append,
                          track_merge,
                          track_set)


# region track_append
def test_track_append_creates_list_and_audit_entry():
    """A missing key is created and the binding is owned by the source."""
    context = Context({'bucket': 'review'})

    entry = track_append(context, 'SRC-1', '{bucket}', 'f',
                         pipeline='child.register')

    assert context['review'] == ['f']
    assert entry['source'] == 'SRC-1'
    assert entry['key'] == 'review'
    assert entry['path'] == ['review']
    assert entry['pipeline'] == 'child.register'
    assert entry['op'] == 'append'
    assert entry['created'] is True
    assert entry['items'] == ['f']
    assert entry['snapshot'] == []
    assert entry['status'] == 'active'


def test_track_append_extends_existing_live_list():
    """Appends mutate the existing list object and remember its prior state."""
    existing = ['seed']
    context = Context({'review': existing})

    entry = track_append(context, 'SRC-1', 'review', 'f')

    assert context['review'] is existing
    assert existing == ['seed', 'f']
    assert entry['created'] is False
    assert entry['snapshot'] == ['seed']
    assert entry['items'] == ['f']


def test_track_append_unpack_records_each_item():
    """Unpack mode extends with each item under one ledger entry."""
    context = Context({'review': []})

    entry = track_append(context, 'SRC-1', 'review', ['f', 'g'],
                         unpack=True)

    assert context['review'] == ['f', 'g']
    assert entry['op'] == 'extend'
    assert entry['items'] == ['f', 'g']


def test_track_append_aliases_share_one_live_list():
    """Two keys pointing at one list stay aliases of the same object."""
    shared = []
    context = Context({'review': shared, 'archive': shared,
                       'bucket': 'review'})

    track_append(context, 'SRC-1', '{bucket}', 'f')

    assert context['review'] is context['archive'] is shared
    assert shared == ['f']
# endregion


# region headline alias scenario
def test_revoke_only_takes_back_this_run_paths_keeping_later_write():
    """Parallel check's f2 survives; failed run only removes its own f.

    Mirrors the worked example: review and archive start as aliases of one
    path table. SRC-1 appends f through the '{bucket}' key while bucket is
    review. A parallel check registers f2 on archive, then moves bucket to
    next. When SRC-1 fails, revocation must remove only f, leaving f2 and the
    shared live list binding intact.
    """
    shared = []
    context = Context({'review': shared,
                       'archive': shared,
                       'bucket': 'review'})

    track_append(context, 'SRC-1', '{bucket}', 'f',
                 pipeline='child.register')

    # an independent parallel check writes elsewhere in the same table
    track_append(context, 'SRC-2', 'archive', 'f2',
                 pipeline='child.parallel')
    # and the alias variable is rebound afterwards
    context['bucket'] = 'next'

    result = revoke(context, 'SRC-1')

    assert result['conflicts'] == []
    assert len(result['revoked']) == 1
    # the later f2 stays, and the naive 'undo current context' would wrongly
    # have touched 'next' instead.
    assert context['review'] == ['f2']
    assert context['archive'] == ['f2']
    assert context['review'] is context['archive'] is shared
    assert 'next' not in context
    assert context['bucket'] == 'next'

    audit = get_ledger(context, 'SRC-1')
    assert audit[0]['status'] == 'revoked'
    assert get_ledger(context, 'SRC-2')[0]['status'] == 'active'


def test_revoke_does_not_remove_whole_alias_entry():
    """Removing the whole archive entry would lose the parallel f2."""
    shared = []
    context = Context({'review': shared, 'archive': shared})

    track_append(context, 'SRC-1', 'review', 'f')
    track_append(context, 'SRC-2', 'archive', 'f2')

    revoke(context, 'SRC-1')

    # the key must still exist with the other source's item
    assert context['archive'] == ['f2']
    assert context['review'] == ['f2']


def test_revoke_conflict_when_list_was_replaced():
    """A swapped list is a conflict, not a silent clobber."""
    context = Context({'review': ['f']})
    track_append(context, 'SRC-1', 'review', 'f')

    context['review'] = ['brand-new-list']

    with pytest.raises(IntakeConflictError) as err:
        revoke(context, 'SRC-1')

    assert err.value.source == 'SRC-1'
    assert err.value.conflicts[0]['reason'] == 'binding-replaced'
    assert context['review'] == ['brand-new-list']
    assert get_ledger(context, 'SRC-1')[0]['status'] == 'conflict'


def test_revoke_conflict_when_registered_items_moved():
    """Content inserted before the registered slice is a content conflict."""
    context = Context({'review': []})
    track_append(context, 'SRC-1', 'review', 'f')

    context['review'].insert(0, 'early')

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['revoked'] == []
    assert result['conflicts'][0]['reason'] == 'list-content-changed'
    assert context['review'] == ['early', 'f']
# endregion


# region track_set / binding replacement
def test_track_set_records_previous_binding_and_restores_on_revoke():
    """Revoking a set restores the prior binding if nobody else changed it."""
    context = Context({'review': ['old']})

    entry = track_set(context, 'SRC-1', 'review', ['new'])

    assert context['review'] == ['new']
    assert entry['created'] is False
    assert entry['beforeType'] == 'list'

    revoke(context, 'SRC-1')

    assert context['review'] == ['old']


def test_track_set_created_key_is_deleted_on_revoke():
    """A binding that created the key removes the key on revocation."""
    context = Context()
    track_set(context, 'SRC-1', 'review', ['new'])

    revoke(context, 'SRC-1')

    assert 'review' not in context


def test_revoke_binding_leaves_later_independent_rebinding():
    """A real list swap rolls back without dragging archive onto the new list.

    Scenario two from the spec: SRC-1 really replaced review with a new list,
    breaking the alias. Afterwards archive independently holds committed
    content on the original list. Revoking SRC-1 restores review to its prior
    binding only; it must not migrate the later-committed archive onto SRC-1's
    list, and the previous binding stays visible in the audit trail.
    """
    old_list = ['old']
    new_list = ['from-src-1']
    context = Context({'review': old_list, 'archive': old_list})

    track_set(context, 'SRC-1', 'review', new_list,
              pipeline='child.swap')
    assert context['review'] is new_list
    assert context['archive'] is old_list

    # later independent work on archive, after review was swapped out
    track_append(context, 'SRC-2', 'archive', 'committed')
    assert context['archive'] == ['old', 'committed']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'] == []
    # review rolls back to its own prior binding; archive is never migrated
    assert context['review'] is old_list
    assert context['archive'] is old_list
    assert context['archive'] == ['old', 'committed']
    assert 'committed' not in new_list

    # the previous binding remains inspectable from the prior run's ledger
    entry = get_ledger(context, 'SRC-1')[0]
    assert entry['status'] == 'revoked'
    assert entry['beforeType'] == 'list'
    assert entry['beforeRepr'] == "['old']"


def test_revoke_binding_conflict_after_second_rebind():
    """A second rebind to yet another object blocks the rollback."""
    context = Context({'review': ['old']})
    track_set(context, 'SRC-1', 'review', ['first'])

    context['review'] = ['second']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'binding-replaced'
    assert context['review'] == ['second']


def test_revoke_is_idempotent_when_no_active_entries():
    """A second revocation has nothing to do and raises nothing."""
    context = Context()
    track_set(context, 'SRC-1', 'review', ['x'])
    first = revoke(context, 'SRC-1')
    second = revoke(context, 'SRC-1')

    assert first['revoked'] and second['revoked'] == []
    assert second['conflicts'] == []
# endregion


# region track_merge
def test_track_merge_overwrites_plain_key_and_lists_extend():
    """Merge mirrors context.merge semantics but records each change."""
    context = Context({'name': 'old', 'tags': ['a'], 'keep': 1})

    entries = track_merge(context, 'SRC-1', {
        'name': 'new',
        'tags': ['b', 'c'],
        'added': '{name}'})

    assert context['name'] == 'new'
    assert context['tags'] == ['a', 'b', 'c']
    assert context['added'] == 'new'
    assert context['keep'] == 1
    assert len(entries) == 3
    assert {e['op'] for e in entries} == {'merge'}


def test_track_merge_recurses_nested_mappings_with_formatted_keys():
    """Nested mappings recurse and the formatted leaf key is audited."""
    context = Context({'bucket': 'review',
                       'tables': {'review': ['seed']}})

    entries = track_merge(context, 'SRC-1', {
        'tables': {'{bucket}': ['f']}})

    assert context['tables']['review'] == ['seed', 'f']
    assert entries[0]['path'] == ['tables', 'review']
    assert entries[0]['kind'] == 'append'


def test_revoke_merge_restores_overwritten_values_and_list_slice():
    """Revoking a merge puts plain values and list slices back as they were."""
    context = Context({'name': 'old', 'tags': ['a']})

    track_merge(context, 'SRC-1', {'name': 'new', 'tags': ['b']})
    revoke(context, 'SRC-1')

    assert context['name'] == 'old'
    assert context['tags'] == ['a']


def test_revoke_merge_conflict_when_nested_container_swapped():
    """If another run replaced the nested mapping, rollback is a conflict."""
    context = Context({'tables': {'review': ['old']}})
    track_merge(context, 'SRC-1', {'tables': {'review': ['f']}})

    context['tables'] = {'review': ['replaced']}

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'binding-replaced'
    assert context['tables'] == {'review': ['replaced']}


def test_builtin_contextmerge_remains_untracked_and_unchanged():
    """The built-in merge keeps working without touching the intake ledger."""
    context = Context({'k': ['a'], 'contextMerge': {'k': ['b']}})

    import pypyr.steps.contextmerge as contextmerge
    contextmerge.run_step(context)

    assert context['k'] == ['a', 'b']
    assert LEDGER_KEY not in context
# endregion


# region audit and source isolation
def test_get_ledger_filters_by_source_and_strips_live_refs():
    """The audit view is a deep copy and never exposes live beforeVal refs."""
    context = Context()
    track_append(context, 'SRC-1', 'review', 'f')
    track_append(context, 'SRC-2', 'review', 'f2')

    view_one = get_ledger(context, 'SRC-1')
    view_all = get_ledger(context)

    assert [e['source'] for e in view_one] == ['SRC-1']
    assert [e['source'] for e in view_all] == ['SRC-1', 'SRC-2']
    assert all('beforeVal' not in e for e in view_all)
    # mutating the view cannot corrupt the ledger
    view_all[0]['path'].append('hacked')
    assert get_ledger(context)[0]['path'] == ['review']


def test_get_sources_returns_distinct_ids_in_first_seen_order():
    """Sources are listed once, in ledger order."""
    context = Context()
    track_append(context, 'SRC-2', 'review', 'f2')
    track_append(context, 'SRC-1', 'review', 'f')
    track_append(context, 'SRC-2', 'archive', 'f3')

    assert get_sources(context) == ['SRC-2', 'SRC-1']


def test_revoke_one_source_keeps_other_source_entries_active():
    """Cross-source revocation never touches another source's registration."""
    context = Context({'review': []})
    track_append(context, 'SRC-1', 'review', 'f')
    track_append(context, 'SRC-2', 'review', 'f2')

    revoke(context, 'SRC-1')

    assert context['review'] == ['f2']
    statuses = {e['source']: e['status'] for e in get_ledger(context)}
    assert statuses == {'SRC-1': 'revoked', 'SRC-2': 'active'}


def test_conflict_error_carries_partial_revocation():
    """Entries revoked before the first conflict are still rolled back."""
    context = Context({'review': [], 'archive': ['old']})
    track_append(context, 'SRC-1', 'review', 'f')
    track_set(context, 'SRC-1', 'archive', ['new'])

    context['archive'] = ['rebound']

    with pytest.raises(IntakeConflictError) as err:
        revoke(context, 'SRC-1')

    assert len(err.value.revoked) == 1
    assert len(err.value.conflicts) == 1
    # the append was still undone before the bind conflicted
    assert context['review'] == []
    assert context['archive'] == ['rebound']
# endregion


# region edge branches for full revocation coverage
def test_audit_repr_is_truncated_for_oversized_values():
    """A long value repr is bounded and marked with an ellipsis."""
    context = Context()
    track_append(context, 'SRC-1', 'review', 'x' * 200)

    entry = get_ledger(context)[0]
    assert entry['afterRepr'].endswith('...')
    assert len(entry['afterRepr']) <= 120


def test_track_append_created_list_is_deleted_when_fully_revoked():
    """A list this run created disappears again once emptied."""
    context = Context()
    track_append(context, 'SRC-1', 'review', 'f')

    revoke(context, 'SRC-1')

    assert 'review' not in context


def test_track_merge_creates_new_mapping_and_new_list_keys():
    """Missing merge targets are installed as fresh tracked bindings."""
    context = Context()

    entries = track_merge(context, 'SRC-1', {
        'newMap': {'leaf': 1},
        'newList': ['a']})

    assert context['newMap'] == {'leaf': 1}
    assert context['newList'] == ['a']
    assert {e['kind'] for e in entries} == {'bind'}

    revoke(context, 'SRC-1')
    assert 'newMap' not in context
    assert 'newList' not in context


def test_revoke_append_conflict_when_nested_container_removed():
    """Removing an intermediate mapping blocks the nested rollback."""
    context = Context({'tables': {'review': ['seed']}})
    track_merge(context, 'SRC-1', {'tables': {'review': ['f']}})

    del context['tables']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'binding-replaced'
    assert result['conflicts'][0]['path'] == ['tables', 'review']


def test_revoke_append_conflict_when_target_key_removed():
    """A deleted target key cannot have its append undone."""
    context = Context({'review': ['seed']})
    track_append(context, 'SRC-1', 'review', 'f')

    del context['review']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'binding-removed'


def test_revoke_append_conflict_when_prefix_content_mutated():
    """Changing an item predating the registration is a content conflict."""
    context = Context({'review': ['seed']})
    track_append(context, 'SRC-1', 'review', 'f')

    context['review'][0] = 'changed'

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'list-content-changed'
    assert context['review'] == ['changed', 'f']


def test_revoke_created_binding_silent_when_key_already_removed():
    """A created binding removed by someone else revokes without conflict."""
    context = Context()
    track_set(context, 'SRC-1', 'review', ['new'])
    del context['review']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['revoked'] and result['conflicts'] == []


def test_revoke_existing_binding_conflict_when_key_removed():
    """Removing a binding that overwrote a prior value is a conflict."""
    context = Context({'review': ['old']})
    track_set(context, 'SRC-1', 'review', ['new'])
    del context['review']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'binding-removed'


def test_revoke_nested_binding_conflict_when_parent_replaced():
    """A swapped intermediate mapping leaves the nested binding conflicted."""
    context = Context()
    track_merge(context, 'SRC-1', {'tables': {'review': {'leaf': 1}}})
    context['tables'] = 'not-a-mapping'

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['reason'] == 'binding-replaced'


def test_revoke_nested_leaf_binding_conflict_when_parent_removed():
    """Removing the parent of a nested leaf binding is a binding conflict."""
    context = Context({'tables': {'review': {'leaf': 1}}})
    track_merge(context, 'SRC-1', {'tables': {'review': 'rebound'}})
    del context['tables']

    result = revoke(context, 'SRC-1', raise_on_conflict=False)

    assert result['conflicts'][0]['path'] == ['tables', 'review']
    assert result['conflicts'][0]['reason'] == 'binding-replaced'
# endregion
