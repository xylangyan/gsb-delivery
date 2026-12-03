#!/usr/bin/env python
# vim: set et sw=4 sts=4 fileencoding=utf-8:

from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )
str = type('')


import io
import json
import warnings

import pytest

from compoundfiles import CompoundFileReader
from compoundfiles.migration import (
    ArchiveSet, Conflict, EntryRef, MigrationError, MigrationPlanner, Plan,
    Receipt, SourceArchive, Ticket, normalize_component, normalize_path,
    path_text, planner_from_registry,
    )
from tests.migration_helpers import build_cfb


@pytest.fixture(scope='module')
def two_cafes(tmp_path_factory):
    path = tmp_path_factory.mktemp('cfb') / 'two-cafes.dat'
    path.write_bytes(build_cfb(
        [
            ('Café', 'storage', 0),
            ('report', 'stream', 1),
            ('notes', 'stream', 1),
            ('Café', 'storage', 0),
            ('report', 'stream', 4),
            ('notes', 'stream', 4),
            ],
        {2: b'report-A', 3: b'notes-A',
         5: b'report-B', 6: b'notes-B'}))
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        yield path


@pytest.fixture
def archives(two_cafes):
    archive = SourceArchive(
        CompoundFileReader(str(two_cafes)), 'vol')
    yield ArchiveSet([archive])
    archive.close()


A_STORAGE, A_REPORT, A_NOTES = 1, 2, 3
B_STORAGE, B_REPORT, B_NOTES = 4, 5, 6


def ref(entry, volume='vol'):
    return EntryRef(volume, entry)


def plan(archives, tickets=(), receipts=()):
    return MigrationPlanner(archives, tickets, receipts).plan()


def targets(plan):
    return {
        row.entry_index: path_text(row.target_path)
        for row in plan.manifest
        }


def test_normalisation_is_nfc_and_casefold():
    # Both spellings of the storage fold to the same normalised component.
    assert normalize_component('Café') == normalize_component('Café')
    assert normalize_component('CAFÉ') == 'café'
    assert normalize_path(('Café', 'REPORT')) == ('café', 'report')
    assert normalize_component(normalize_component('Café')) == (
        normalize_component('Café'))


def test_frozen_lookup_keeps_both_siblings_distinct(archives):
    # The frozen reader's latin-1/lower() lookups resolve each spelling to
    # its own directory entry number.
    assert archives.resolve_path('vol', 'Café/report') == ref(A_REPORT)
    assert archives.resolve_path('vol', 'Café/report') == ref(B_REPORT)


def test_no_tickets_collides(archives):
    result = plan(archives)
    assert not result.ok
    kinds = [conflict.kind for conflict in result.conflicts]
    assert kinds == ['path_collision', 'path_collision']
    paths = {path_text(conflict.path) for conflict in result.conflicts}
    assert paths == {'café/report', 'café/notes'}
    # Both colliding groups are named in full, including the storage that
    # was never given an approval.
    groups = {frozenset(conflict.entries) for conflict in result.conflicts}
    assert frozenset((ref(A_REPORT), ref(B_REPORT))) in groups
    assert frozenset((ref(A_NOTES), ref(B_NOTES))) in groups


def test_rename_second_storage(archives):
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=3),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(12, ref(B_NOTES), 'notes-s', None, fee=2),
        ])
    assert result.ok
    assert result.total_cost == 3
    assert result.approvals == (10,)
    assert targets(result) == {
        A_REPORT: 'café/report',
        A_NOTES: 'café/notes',
        B_REPORT: 'annex/report',
        B_NOTES: 'annex/notes',
        }


def test_rename_fee_five_switches_to_two_suffixes(archives):
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=5),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(12, ref(B_NOTES), 'notes-s', None, fee=2),
        ])
    assert result.ok
    assert result.total_cost == 4
    assert result.approvals == (11, 12)
    assert targets(result) == {
        A_REPORT: 'café/report',
        A_NOTES: 'café/notes',
        B_REPORT: 'café/report-s',
        B_NOTES: 'café/notes-s',
        }


def test_pinned_notes_blocks_whole_storage_rename(archives):
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=5),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(12, ref(B_NOTES), 'notes-s', None, fee=2),
        ], [Receipt(1, ref(B_NOTES))])
    assert not result.ok
    pins = [conflict for conflict in result.conflicts
            if conflict.kind == 'protected_path'
            and conflict.entries == (ref(B_NOTES),)]
    assert pins
    assert pins[0].constraints == ('receipt:1',)


def test_pinned_notes_plus_two_stream_renames_is_enough(archives):
    # Revoke the first group's notes receipt, and approve renaming that notes
    # plus the second group's report.  All four source streams remain
    # extractable.
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=5),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(13, ref(A_NOTES), 'notes-a', None, fee=2),
        ], [Receipt(1, ref(B_NOTES))])
    assert result.ok
    assert result.total_cost == 4
    assert result.approvals == (11, 13)
    assert targets(result) == {
        A_REPORT: 'café/report',
        A_NOTES: 'café/notes-a',
        B_REPORT: 'café/report-s',
        B_NOTES: 'café/notes',
        }


def test_rename_of_first_notes_without_pin_does_not_help(archives):
    # With only the first notes renamed, the second group's report and notes
    # still collide with the first group and the pinned notes.
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=3),
        Ticket(13, ref(A_NOTES), 'notes-a', None, fee=2),
        ], [Receipt(1, ref(B_NOTES))])
    assert not result.ok


def test_two_receipts_on_first_group_make_it_unsolvable(archives):
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=5),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(13, ref(A_NOTES), 'notes-a', None, fee=2),
        ], [
        Receipt(1, ref(B_NOTES)),
        Receipt(2, ref(A_REPORT)),
        Receipt(3, ref(A_NOTES)),
        ])
    assert not result.ok
    # The first group's signed notes and the second group's signed notes
    # prove the contradiction: both receipts pin the same destination path.
    entries = set()
    constraints = set()
    for conflict in result.conflicts:
        entries.update(conflict.entries)
        constraints.update(conflict.constraints)
    assert ref(A_NOTES) in entries
    assert ref(B_NOTES) in entries
    assert 'receipt:1' in constraints
    assert 'receipt:3' in constraints
    assert any(conflict.kind == 'path_collision'
               for conflict in result.conflicts)


def test_signed_directory_protects_its_own_destination(archives):
    # Signing the whole second storage (not its notes alone) keeps its
    # subtree at the original destination; merging is forbidden.
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=3),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(12, ref(B_NOTES), 'notes-s', None, fee=2),
        ], [Receipt(1, ref(B_STORAGE))])
    assert not result.ok


def test_equal_fee_prefers_lexicographically_earliest_approvals(archives):
    # Approval 20 (rename storage) and approvals 21/22 (two stream suffixes)
    # both cost 4.  The sorted list (20,) is lexicographically earlier than
    # (21, 22), so the rename wins.
    result = plan(archives, [
        Ticket(20, ref(B_STORAGE), 'Annex', None, fee=4),
        Ticket(21, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(22, ref(B_NOTES), 'notes-s', None, fee=2),
        ])
    assert result.ok
    assert result.total_cost == 4
    assert result.approvals == (20,)
    assert targets(result)[B_REPORT] == 'annex/report'


def test_manifest_keeps_entry_numbers_and_bytes(archives):
    result = plan(archives, [
        Ticket(10, ref(B_STORAGE), 'Annex', None, fee=3),
        Ticket(11, ref(B_REPORT), 'report-s', None, fee=2),
        Ticket(12, ref(B_NOTES), 'notes-s', None, fee=2),
        ])
    assert result.ok
    rows = {(row.volume, row.entry_index): row for row in result.manifest}
    assert set(rows) == {('vol', entry)
                         for entry in (A_REPORT, A_NOTES, B_REPORT, B_NOTES)}
    assert rows[('vol', B_REPORT)].original_path == ('Cafe\u0301', 'report')
    assert rows[('vol', A_REPORT)].original_path == ('Caf\u00e9', 'report')
    # Equal bytes would still be separate identities; here they differ.
    assert result.extract('vol', B_REPORT) == b'report-B'
    assert result.extract('vol', A_REPORT) == b'report-A'


def test_verify_rereads_by_entry_number(archives):
    result = plan(archives, [Ticket(10, ref(B_STORAGE), 'Annex', None, 3)])
    assert result.ok
    digests = result.verify()
    import hashlib
    assert digests[('vol', B_NOTES)] == hashlib.sha256(
        b'notes-B').hexdigest()


def test_parent_cycle_is_reported_with_original_chain(tmp_path):
    path = tmp_path / 'cycle.dat'
    path.write_bytes(build_cfb(
        [('A', 'storage', 0), ('B', 'storage', 1),
         ('x', 'stream', 1), ('y', 'stream', 2)],
        {3: b'xx', 4: b'yy'}))
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        archive = SourceArchive(CompoundFileReader(str(path)), 'v')
    archives = ArchiveSet([archive])
    try:
        # The no-move alternative exists, so a cycle alone is not
        # unsatisfiable; but an explicit cross-move into a descendant must
        # still never be selected as a valid plan when it is the only
        # approval.  Sign the moved subtree so no-change fails.
        # B/x is pinned to b/x.  That is only reachable by moving A under B,
        # but B is already a child of A, so the only satisfying placement
        # closes a parent cycle.
        result = plan(archives, [
            Ticket(1, ref(1, 'v'), None, ref(2, 'v'), fee=4),
            ], [Receipt(1, ref(3, 'v'), ('b', 'x'))])
        assert not result.ok
        assert any(conflict.kind == 'parent_cycle'
                   for conflict in result.conflicts)
        chain = [path_text(archive.entries[entry.entry].original_path)
                 for conflict in result.conflicts
                 if conflict.kind == 'parent_cycle'
                 for entry in conflict.chain]
        assert 'A' in chain and 'A/B' in chain
    finally:
        archive.close()


def test_cross_storage_reparent_keeps_tree_acyclic(tmp_path):
    path = tmp_path / 'reparent.dat'
    path.write_bytes(build_cfb(
        [('One', 'storage', 0), ('Two', 'storage', 0),
         ('left', 'stream', 1), ('right', 'stream', 2)],
        {3: b'L', 4: b'R'}))
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        archive = SourceArchive(CompoundFileReader(str(path)), 'v')
    archives = ArchiveSet([archive])
    try:
        result = plan(archives, [
            Ticket(1, ref(3, 'v'), None, ref(2, 'v'), fee=1),
            ], [Receipt(1, ref(3, 'v'), ('two', 'left'))])
        assert result.ok
        assert result.total_cost == 1
        assert result.approvals == (1,)
        assert targets(result)[3] == 'two/left'
        assert targets(result)[4] == 'two/right'
    finally:
        archive.close()


def test_registry_loader_and_json(tmp_path, two_cafes):
    registry = {
        'volumes': [{'id': 'vol', 'path': str(two_cafes)}],
        'tickets': [
            {'approval': 10, 'target': {'volume': 'vol', 'entry': B_STORAGE},
             'new_name': 'Annex', 'fee': 3},
            ],
        'receipts': [],
        }
    path = tmp_path / 'registry.json'
    path.write_text(json.dumps(registry))
    planner = planner_from_registry(json.loads(path.read_text()))
    try:
        result = planner.plan()
        data = result.as_dict()
        assert data['status'] == 'ok'
        assert data['total_cost'] == 3
        assert data['executed_approvals'] == [10]
        row = [row for row in data['manifest']
               if row['entry_index'] == B_REPORT][0]
        assert row['target_name'] == 'report'
        assert row['target_parent'] == 'annex'
        assert row['original_path'] == 'Cafe\u0301/report'
    finally:
        planner.archives.close()


def test_unknown_parent_is_rejected(archives):
    with pytest.raises(MigrationError):
        MigrationPlanner(archives, [
            Ticket(1, ref(B_STORAGE), None, (ref(B_REPORT)), fee=1)])
