"""intake step wrappers unit tests."""
import pytest

from pypyr.context import Context
from pypyr.errors import (IntakeConflictError,
                          KeyInContextHasNoValueError,
                          KeyNotInContextError)
from pypyr.intake import LEDGER_KEY, get_ledger
from pypyr.steps import intakeappend, intakeaudit, intakemerge, intakerevoke
from pypyr.steps import intakeset


# region validation
@pytest.mark.parametrize('step,key', [
    (intakeappend, 'intakeAppend'),
    (intakeset, 'intakeSet'),
    (intakemerge, 'intakeMerge'),
    (intakerevoke, 'intakeRevoke'),
    (intakeaudit, 'intakeAudit')])
def test_step_requires_input(step, key):
    """Each intake step needs its own context key."""
    with pytest.raises(KeyNotInContextError):
        step.run_step(Context())


def test_append_requires_source_key_and_addme():
    """intakeAppend validates source, key and addMe presence and value."""
    with pytest.raises(KeyNotInContextError):
        intakeappend.run_step(Context({'intakeAppend': {'key': 'review',
                                                        'addMe': 'f'}}))
    with pytest.raises(KeyNotInContextError):
        intakeappend.run_step(Context(
            {'intakeAppend': {'source': 'S1', 'key': 'review'}}))
    with pytest.raises(KeyInContextHasNoValueError):
        intakeappend.run_step(Context(
            {'intakeAppend': {'source': 'S1', 'key': '', 'addMe': 'f'}}))


def test_set_requires_source_key_and_value():
    """intakeSet validates source and key; value may be explicitly None."""
    with pytest.raises(KeyNotInContextError):
        intakeset.run_step(Context({'intakeSet': {'key': 'review',
                                                  'value': 1}}))
    with pytest.raises(KeyNotInContextError):
        intakeset.run_step(Context({'intakeSet': {'source': 'S1',
                                                  'value': 1}}))
    with pytest.raises(KeyInContextHasNoValueError):
        intakeset.run_step(Context({'intakeSet': {'source': 'S1',
                                                  'key': '',
                                                  'value': 1}}))


def test_merge_requires_source_and_mapping():
    """intakeMerge validates source and a truthy merge mapping."""
    with pytest.raises(KeyNotInContextError):
        intakemerge.run_step(
            Context({'intakeMerge': {'merge': {'a': 1}}}))
    with pytest.raises(KeyNotInContextError):
        intakemerge.run_step(
            Context({'intakeMerge': {'source': 'S1'}}))
    with pytest.raises(KeyInContextHasNoValueError):
        intakemerge.run_step(
            Context({'intakeMerge': {'source': 'S1', 'merge': {}}}))
# endregion


# region intakeappend
def test_intakeappend_formats_key_and_records_pipeline():
    """The formatted key and explicit pipeline land in the ledger."""
    context = Context({'bucket': 'review',
                       'intakeAppend': {
                           'source': 'SRC-1',
                           'key': '{bucket}',
                           'addMe': 'f',
                           'pipeline': 'child.register'}})

    intakeappend.run_step(context)

    assert context['review'] == ['f']
    entry = get_ledger(context)[0]
    assert entry['source'] == 'SRC-1'
    assert entry['key'] == 'review'
    assert entry['pipeline'] == 'child.register'


def test_intakeappend_unpack():
    """unpack extends the list with each item."""
    context = Context({'review': ['seed'],
                       'intakeAppend': {
                           'source': 'SRC-1',
                           'key': 'review',
                           'addMe': ['f', 'g'],
                           'unpack': True}})

    intakeappend.run_step(context)

    assert context['review'] == ['seed', 'f', 'g']
# endregion


# region intakeset
def test_intakeset_binds_and_allows_none_value():
    """intakeSet binds a value, including an explicit None."""
    context = Context({'intakeSet': {
        'source': 'SRC-1', 'key': 'review', 'value': None}})

    intakeset.run_step(context)

    assert context['review'] is None
    assert get_ledger(context)[0]['kind'] == 'bind'
# endregion


# region intakemerge
def test_intakemerge_tracks_merge_with_substitution():
    """Keys and values are formatted and each change is audited."""
    context = Context({'bucket': 'review',
                       'tags': ['a'],
                       'intakeMerge': {
                           'source': 'SRC-1',
                           'merge': {
                               'tags': ['b'],
                               '{bucket}': 'f'}}})

    intakemerge.run_step(context)

    assert context['tags'] == ['a', 'b']
    assert context['review'] == 'f'
    entries = get_ledger(context)
    assert {e['key'] for e in entries} == {'tags', 'review'}
    assert all(e['source'] == 'SRC-1' for e in entries)
# endregion


# region intakerevoke
def test_intakerevoke_writes_report_and_raises_on_conflict():
    """Default behaviour raises and still exposes the partial report."""
    context = Context({'review': ['old']})
    intakeset.run_step(_with(
        context, 'intakeSet',
        {'source': 'SRC-1', 'key': 'review', 'value': ['new']}))
    context['review'] = ['rebound']
    context['intakeRevoke'] = {'source': 'SRC-1'}

    with pytest.raises(IntakeConflictError):
        intakerevoke.run_step(context)

    result = context['intakeRevokeResult']
    assert result['source'] == 'SRC-1'
    assert result['conflicts'][0]['reason'] == 'binding-replaced'
    assert context['review'] == ['rebound']


def test_intakerevoke_swallows_conflict_when_configured():
    """raiseOnConflict False keeps the report and does not raise."""
    context = Context({'review': ['old']})
    intakeset.run_step(_with(
        context, 'intakeSet',
        {'source': 'SRC-1', 'key': 'review', 'value': ['new']}))
    context['review'] = ['rebound']
    context['intakeRevoke'] = {'source': 'SRC-1',
                               'raiseOnConflict': False,
                               'resultKey': 'report'}

    intakerevoke.run_step(context)

    assert context['report']['conflicts']
    assert 'intakeRevokeResult' not in context


def test_intakerevoke_clean_run():
    """A clean revocation restores the prior binding with no conflict."""
    context = Context({'review': ['old']})
    intakeset.run_step(_with(
        context, 'intakeSet',
        {'source': 'SRC-1', 'key': 'review', 'value': ['new']}))
    context['intakeRevoke'] = {'source': 'SRC-1'}

    intakerevoke.run_step(context)

    assert context['review'] == ['old']
    assert context['intakeRevokeResult']['conflicts'] == []
# endregion


# region intakeaudit
def test_intakeaudit_returns_filtered_view_and_sources():
    """Audit writes a deep-copied entry list and the distinct sources."""
    context = Context()
    intakeappend.run_step(_with(
        context, 'intakeAppend',
        {'source': 'SRC-1', 'key': 'review', 'addMe': 'f'}))
    intakeappend.run_step(_with(
        context, 'intakeAppend',
        {'source': 'SRC-2', 'key': 'archive', 'addMe': 'f2'}))
    context['intakeAudit'] = {'source': 'SRC-1'}

    intakeaudit.run_step(context)

    assert [e['source'] for e in context['intakeAuditResult']] == ['SRC-1']
    assert context['intakeAuditSources'] == ['SRC-1', 'SRC-2']
    # the audit view is a copy, not the live ledger
    context['intakeAuditResult'][0]['path'].append('x')
    assert get_ledger(context)[0]['path'] == ['review']


def test_intakeaudit_defaults_include_all_sources():
    """Omitting source returns every ledger entry."""
    context = Context()
    intakeset.run_step(_with(
        context, 'intakeSet',
        {'source': 'SRC-1', 'key': 'review', 'value': 1}))
    context['intakeAudit'] = {}

    intakeaudit.run_step(context)

    assert len(context['intakeAuditResult']) == 1
    assert context['intakeAuditSources'] == ['SRC-1']
    assert LEDGER_KEY in context
# endregion


def _with(context, key, value):
    """Attach a step input mapping onto a context in-place."""
    context[key] = value
    return context
