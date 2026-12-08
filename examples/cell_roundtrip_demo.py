#!/usr/bin/env python
"""
End-to-end demonstration of physical cell-position tracing.

Run with the project virtualenv::

    .venv/bin/python examples/cell_roundtrip_demo.py

It walks the acceptance story from the original submission and the compact
error tree through to the re-rendered HTML, then exercises alias merging and
the version-pinned signed correction with a concurrent same-number insert.
"""

import tracemalloc

from formencode import Schema, ForEach, validators
from formencode.cellgrid import (
    CellTrace, CellLedger, Correction, InspectionForm,
    MEMORY_LIMIT_8_MIB,
)

TEMPLATE = """\
<form method="post" action="/inspect">
  <table>
    <tr>
      <td><input name="rows-0007.name" type="text"></td>
      <td><input name="rows-0007.score" type="text"></td>
    </tr>
    <tr>
      <td><input name="rows-0009.name" type="text"></td>
      <td><input name="rows-0009.score" type="text"></td>
    </tr>
  </table>
</form>
"""

SUBMISSION = {
    'rows-0007.name': 'Alpha',
    'rows-0007.score': '10',
    'rows-0009.name': 'Beta',
    'rows-0009.score': 'bad',
}


class RowSchema(Schema):
    name = validators.NotEmpty()
    score = validators.Int()


class InspectionSchema(Schema):
    rows = ForEach(RowSchema())


def main():
    outcome = InspectionForm(
        schema=InspectionSchema(), template=TEMPLATE
    ).submit(SUBMISSION)

    print('== original submission ==')
    for name in sorted(outcome.submission):
        print('  %s = %r' % (name, outcome.submission[name]))

    print('== compact error tree (what plain FormEncode sees) ==')
    print(' ', outcome.error_tree)

    compact_flat = outcome.invalid.unpack_errors(encode_variables=True)
    print('  compact flat errors:', compact_flat)
    assert compact_flat == {'rows-1.score': 'Please enter an integer value'}

    print('== traced original-cell errors ==')
    print(' ', dict(outcome.flat_errors))
    assert dict(outcome.flat_errors) == {
        'rows-0009.score': 'Please enter an integer value'}

    assert 'class="error"' in outcome.html
    score_tag_start = outcome.html.find('name="rows-0009.score"')
    score_tag_end = outcome.html.find('>', score_tag_start)
    score_tag = outcome.html[score_tag_start:score_tag_end]
    assert 'class="error"' in score_tag
    assert 'value="bad"' in score_tag
    for clean_name in ('rows-0007.name', 'rows-0007.score',
                       'rows-0009.name'):
        start = outcome.html.find('name="%s"' % clean_name)
        end = outcome.html.find('>', start)
        assert 'class="error"' not in outcome.html[start:end], clean_name
    print('== re-rendered output marks exactly rows-0009.score ==')

    report = CellTrace().resolve_aliases(
        {'cell-7': 'same', 'cell-0007': 'same'})
    alias_group = report.groups[0]
    assert alias_group.status == 'same_evidence'
    assert alias_group.target_names == ['cell-7']
    conflict = CellTrace().resolve_aliases(
        {'cell-7': 'A', 'cell-0007': 'B'}).groups[0]
    assert conflict.status == 'conflict'
    assert conflict.target_names == ['cell-7', 'cell-0007']
    print('== aliases: same evidence merges, conflict keeps two controls ==')

    ledger = CellLedger(secret='demo-secret')
    ledger.seed_from_submission(SUBMISSION)
    key = ('rows', 7)
    signed_version = ledger.get(key).identity
    correction = Correction(
        op='update', key=key, version=1, identity=signed_version,
        values={'rows-0007.score': '99'})
    ledger.sign(correction)
    assert ledger.apply(correction).applied

    concurrent = Correction(
        op='add', key=key, identity='another-page-entry', version=1,
        values={'rows-0007.name': 'Inserted elsewhere',
                'rows-0007.score': '5'})
    assert ledger.apply(concurrent).applied

    stale = Correction(
        op='update', key=key, version=1, identity=signed_version,
        values={'rows-0007.score': 'must-not-win'})
    stale_result = ledger.apply(stale)
    assert not stale_result.applied
    assert stale_result.reason == 'identity_conflict'
    current = ledger.get(key)
    assert current.identity == 'another-page-entry'
    assert current.values['rows-0007.score'] == '5'
    print('== signed correction stays on its revision; same-number insert '
          'untouched ==')

    huge = {'inspect-%d.name' % (1_000_000 + i): 'v' for i in range(10)}
    tracemalloc.start()
    trace = CellTrace(memory_limit=MEMORY_LIMIT_8_MIB)
    compact = trace.decode(huge)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(compact['inspect']) == 10
    assert peak < MEMORY_LIMIT_8_MIB
    print('== million-position grid with 10 items: peak %.1f KiB '
          '(limit 8 MiB) ==' % (peak / 1024))

    print('\nDEMO PASSED: real cells, original names, error positions, '
          'aliases, signed versions and sparse budgets all hold.')


if __name__ == '__main__':
    main()
