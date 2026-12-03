import json

import pytest

from dataflows import (Views, SourceContract, PhysicalRecord, views,
                       from_package, Flow, dump_to_path,
                       ViewError, BufferOverflowError,
                       ReleasedCheckpointError)


class CountingSource:

    def __init__(self, records):
        self.records = list(records)
        self.reads = 0
        self.index = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self.index >= len(self.records):
            raise StopIteration
        item = self.records[self.index]
        self.index += 1
        self.reads += 1
        if isinstance(item, Exception):
            raise item
        return item


def make_views(a_records, b_records, capacity=None, contract=None, physical_start=2):
    scheduler = Views(capacity=capacity, contract=contract)
    sources = {}
    for resource, records in (('a', a_records), ('b', b_records)):
        sources[resource] = CountingSource(records)
        scheduler.add_resource(resource, sources[resource], headers=['col', 'col'],
                               physical_start=physical_start)
    return scheduler, sources


def test_duplicate_titles_are_distinct_positions_and_scoped_per_resource():
    scheduler, sources = make_views(
        [['1', 'text'], ['2', 'more text']],
        [['1', '10'], ['2', '20'], ['3', 'CODE-9']],
    )
    audit = scheduler.view('audit', resource='a', positions=[1, 2])
    warehouse = scheduler.view('warehouse', resource='b', positions=[1, 2])

    assert [field['position'] for field in audit.fields] == [1, 2]
    assert [field['position'] for field in warehouse.fields] == [1, 2]
    assert [field['title'] for field in audit.fields] == ['col', 'col']
    assert [field['title'] for field in warehouse.fields] == ['col', 'col']
    assert audit.fields[0]['name'] != audit.fields[1]['name']
    # Same title in another resource does not reuse resource a's registration.
    assert scheduler.registry.get('a', 2) is not scheduler.registry.get('b', 2)
    assert audit.read() == [
        {'col (1)': '1', 'col (2)': 'text'},
        {'col (1)': '2', 'col (2)': 'more text'},
    ]
    assert warehouse.read() == [
        {'col (1)': '1', 'col (2)': '10'},
        {'col (1)': '2', 'col (2)': '20'},
        {'col (1)': '3', 'col (2)': 'CODE-9'},
    ]
    assert sources['a'].reads == 2
    assert sources['b'].reads == 3


def test_interleaved_preview_does_not_change_last_string_or_registration():
    scheduler, sources = make_views(
        [['1', 'text']],
        [['1', '10'], ['2', '20'], ['3', 'CODE-9']],
    )
    audit = scheduler.view('audit', resource='a')
    warehouse = scheduler.view('warehouse', resource='b')

    first = audit.read_one()
    assert first.physical_row == 2
    warehouse_first = warehouse.read_one()
    assert warehouse_first.physical_row == 2
    rest = warehouse.read()
    assert rest[-1]['col (2)'] == 'CODE-9'

    # Returning to a's same-title position still reads position 2, not b's.
    assert audit.read() == []
    audit_first = audit.fields
    assert audit_first[1]['position'] == 2
    assert scheduler.registry.get('a', 2) is not scheduler.registry.get('b', 2)


def test_skipped_bad_record_keeps_physical_row_numbers():
    def bad():
        yield PhysicalRecord('a', 2, 1, values=['1', 'ok'])
        raise ValueError('bad row')

    scheduler = Views()
    scheduler.add_resource('a', bad(), headers=['col', 'col'])
    view = scheduler.view('audit', resource='a', positions=[1, 2], on_error='skip')
    rows = view.read()
    assert [row['col (1)'] for row in rows] == ['1']
    assert rows[0].physical_row == 2

    # An injected empty record still advances the data index; the next record
    # keeps the source's physical row number.
    scheduler2 = Views()
    scheduler2.add_resource(
        'a',
        [PhysicalRecord('a', 2, 1, values=['1', 'x']),
         PhysicalRecord('a', 3, 2, values=[]),
         PhysicalRecord('a', 4, 3, values=['3', 'z'])],
        headers=['col', 'col'],
    )
    view2 = scheduler2.view('audit', resource='a', positions=[1, 2], on_error='skip')
    rows2 = view2.read()
    assert [row['col (1)'] for row in rows2] == ['1', '3']
    assert [row.physical_row for row in rows2] == [2, 4]


def test_revision_applies_only_to_new_views_and_can_disable_inference():
    contract = SourceContract(
        revision=1,
        inference={'a': False, 'b': [2]},
    )
    scheduler, sources = make_views(
        [['1', 'text']],
        [['1', '10'], ['2', '20'], ['3', 'CODE-9']],
        contract=contract,
    )
    old = scheduler.view('old', resource='b', positions=[1, 2])
    assert old.revision == 1
    assert old.fields[1]['position'] == 2

    revised = scheduler.revise(
        revision=2,
        inference={'a': False, 'b': False},
        fields={'b': {2: {'type': 'string', 'checked': 'header-sample'}}},
    )
    assert revised.revision == 2
    new = scheduler.view('new', resource='b', positions=[1, 2], revision=2,
                         contract=revised, strict_types=True)
    assert new.revision == 2
    assert new.fields[1]['position'] == 2
    assert new.fields[1]['type'] == 'string'

    # The old view's contract is not retroactively rewritten.
    assert old.contract.to_dict() == contract.to_dict()
    assert all(field['position'] in (1, 2) for field in old.fields)


def test_checkpoint_resume_only_from_unreleased_position(tmp_path):
    scheduler, sources = make_views(
        [['1', 'a'], ['2', 'b'], ['3', 'c']],
        [],
    )
    view = scheduler.view('audit', resource='a', positions=[1, 2])
    first = view.read_one()
    checkpoint = view.checkpoint(file=str(tmp_path / 'audit.json'))
    assert checkpoint.next_index == 2

    # A checkpoint at row 2 is valid even after row 1 is released.
    view.release(first)
    assert not view.checkpoint().released
    stale = view.checkpoint()
    stale.next_index = 1
    stale.released_index = 1
    with pytest.raises(ReleasedCheckpointError):
        scheduler.resume(stale)
    with pytest.raises(ReleasedCheckpointError):
        view.resume(stale)

    resumed = scheduler.resume(checkpoint)
    assert resumed.read() == [
        {'col (1)': '2', 'col (2)': 'b'},
        {'col (1)': '3', 'col (2)': 'c'},
    ]


def test_capacity_reports_stuck_view_and_rows_without_pulling():
    scheduler, sources = make_views(
        [['1', 'a1'], ['2', 'a2'], ['3', 'a3'], ['4', 'a4']],
        [],
        capacity=3,
    )
    first = scheduler.view('first', resource='a', positions=[1, 2])
    second = scheduler.view('second', resource='a', positions=[1, 2])

    row = first.read_one()
    assert row.physical_row == 2
    assert second.read(3)
    # first delivered a1 and paused; second needs a4, which would exceed 3.
    with pytest.raises(BufferOverflowError) as excinfo:
        second.read_one()
    report = excinfo.value.report
    assert report.view == 'second'
    assert 'first' in report.stuck_views
    assert report.stuck_rows == ['a1 (physical 2)']
    assert report.buffered_range == ['a1', 'a3']
    assert report.stuck_row_numbers == [1]
    assert sources['a'].reads == 3

    first.release(row)
    assert second.read_one().physical_row == 5
    assert sources['a'].reads == 4


def test_from_package_preserves_duplicate_titles(tmp_path):
    with open(tmp_path / 'a.csv', 'w') as f:
        f.write('col,col\n1,text\n2,more text\n')
    with open(tmp_path / 'b.csv', 'w') as f:
        f.write('col,col\n1,10\n2,20\n3,CODE-9\n')
    descriptor = {
        'profile': 'data-package',
        'resources': [
            {'name': 'a', 'path': 'a.csv', 'profile': 'tabular-data-resource',
             'schema': {'fields': [
                 {'name': 'col', 'type': 'string'},
                 {'name': 'col', 'type': 'string'},
             ]}},
            {'name': 'b', 'path': 'b.csv', 'profile': 'tabular-data-resource',
             'schema': {'fields': [
                 {'name': 'col', 'type': 'string'},
                 {'name': 'col', 'type': 'string'},
             ]}},
        ],
    }
    with open(tmp_path / 'datapackage.json', 'w') as f:
        json.dump(descriptor, f)

    scheduler = from_package(
        str(tmp_path / 'datapackage.json'),
        contract=SourceContract(inference={'a': [1], 'b': [1, 2]})
    )
    audit = scheduler.view('audit', resource='a', positions=[1, 2], strict_types=True)
    warehouse = scheduler.view('warehouse', resource='b', positions=[1, 2],
                               strict_types=True)
    assert [field['position'] for field in audit.fields] == [1, 2]
    assert [field['position'] for field in warehouse.fields] == [1, 2]
    assert audit.read() == [{'col (1)': 1, 'col (2)': 'text'},
                            {'col (1)': 2, 'col (2)': 'more text'}]
    assert warehouse.read()[-1]['col (2)'] == 'CODE-9'


def test_inference_is_bounded_by_contract_and_revision():
    scheduler = Views(contract=SourceContract(inference={'b': [2]}, sample_size=2))
    scheduler.add_resource('b', [['1', '10'], ['2', '20'], ['3', 'CODE-9']],
                           headers=['col', 'col'])
    view = scheduler.view('v', resource='b', positions=[1, 2], strict_types=True)
    assert view.fields[1]['type'] == 'integer'
    assert scheduler.registry.get('b', 2).checked == 'header-sample:2'

    revised = scheduler.revise(revision=2, inference={'b': False},
                               fields={'b': {2: {'type': 'string'}}})
    newer = scheduler.view('v2', resource='b', positions=[1, 2], revision=2,
                           contract=revised, strict_types=True)
    assert newer.fields[1]['type'] == 'string'
    assert view.fields[1]['type'] == 'integer'
    assert view.read() == [{'col (1)': '1', 'col (2)': 10},
                           {'col (1)': '2', 'col (2)': 20},
                           {'col (1)': '3', 'col (2)': 'CODE-9'}]


def test_skip_batch_then_release_only_own_unread_does_not_drop_other_view():
    scheduler, sources = make_views(
        [['1', 'a1'], ['2', 'a2'], ['3', 'a3'], ['4', 'a4']],
        [],
        capacity=3,
    )
    skipper = scheduler.view('skipper', resource='a', positions=[1, 2], skip=[1, 2])
    other = scheduler.view('other', resource='a', positions=[1, 2])

    assert skipper.read(1) == [
        {'col (1)': '3', 'col (2)': 'a3'},
    ]
    # Releasing skipped rows must not cause `other` to drop unread rows.
    skipper.release_all()
    assert other.read() == [
        {'col (1)': '1', 'col (2)': 'a1'},
        {'col (1)': '2', 'col (2)': 'a2'},
        {'col (1)': '3', 'col (2)': 'a3'},
        {'col (1)': '4', 'col (2)': 'a4'},
    ]
