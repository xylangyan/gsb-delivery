#!/usr/bin/python

"""Tests for versioned routing tables (routing.py)."""

import collections
import unittest

import pygtrie
import routing


class RoutingArchiveTest(unittest.TestCase):

    REGISTRATIONS = (
        (10, 'NW/2/x/q'),
        (11, 'NW/2/y'),
        (12, 'NW/20/y'),
        (13, 'NW/2/x/q'),
    )

    def _archive(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {
            'NW': 'A',
            'NW/2': 'B',
            'NW/2/x': 'X1',
            'NW/20': 'Z',
        })
        archive.set_registrations(self.REGISTRATIONS)
        archive.new_version('v2', 'v1', [
            ('set_prefix', 'NW/2', 'C'),
            ('set', 'NW/2/x', 'X2'),
        ])
        archive.new_version('v3', 'v2', [('delete', 'NW/2')])
        return archive

    def test_example_versions(self):
        archive = self._archive()
        self.assertEqual(
            collections.OrderedDict([
                (('X1', 'X2'), routing.ChangeGroup(2, 10)),
                (('B', 'C'), routing.ChangeGroup(1, 11)),
            ]),
            archive.changes('v1', 'v2'))
        self.assertEqual(
            collections.OrderedDict([
                (('C', 'A'), routing.ChangeGroup(1, 11)),
            ]),
            archive.changes('v2', 'v3'))
        self.assertEqual(
            collections.OrderedDict([
                (('X1', 'X2'), routing.ChangeGroup(2, 10)),
                (('B', 'A'), routing.ChangeGroup(1, 11)),
            ]),
            archive.changes('v1', 'v3'))

    def test_pending_side(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A'})
        archive.add_version('v2', {'XX': 'W'})
        archive.set_registrations([(1, 'NW/y'), (2, 'NW/y'), (3, 'NW/z')])
        self.assertEqual(
            {(None, 'A'): routing.ChangeGroup(3, 1)},
            dict(archive.changes('v2', 'v1')))

    def test_rule_identity_keeps_path(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW/2/x': 'X', 'NW/20/x': 'X'})
        archive.set_registrations([(1, 'NW/2/x/q'), (2, 'NW/20/x/q')])
        archive.new_version('v2', 'v1', [('delete', 'NW/20/x')])
        archive.new_version('v3', 'v1', [('delete', 'NW/2/x')])
        self.assertEqual(
            {('X', None): routing.ChangeGroup(1, 1),
             (None, 'X'): routing.ChangeGroup(1, 2)},
            dict(archive.changes('v2', 'v3')))
        self.assertEqual(('NW/2/x', 'X'),
                         tuple(archive.rule('v1', 'NW/2/x/q')))
        self.assertEqual(('NW/20/x', 'X'),
                         tuple(archive.rule('v1', 'NW/20/x/q')))

    def test_items_paths_share_directory(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        archive.set_registrations(
            [(i, 'NW/2/leaf') for i in range(1, 500)] +
            [(500, 'NW/2/other'), (501, 'NW/2/deeper/x')])
        archive.new_version('v2', 'v1', [('set', 'NW/2', 'C')])
        self.assertEqual(
            {('B', 'C'): routing.ChangeGroup(501, 1)},
            dict(archive.changes('v1', 'v2')))

    def test_deeper_rule_masks_outer_change(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        archive.add_version('v2', {'NW': 'W', 'NW/2': 'B'})
        archive.set_registrations([
            (1, 'NW/2/x'), (2, 'NW/2/x'), (3, 'NW/2/x'),
            (4, 'NW/2/y'), (5, 'NW/1/z'),
        ])
        self.assertEqual(
            {('A', 'W'): routing.ChangeGroup(1, 5)},
            dict(archive.changes('v1', 'v2')))

    def test_outer_and_inner_changes_are_split(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        archive.add_version('v2', {'NW': 'W', 'NW/2': 'C'})
        archive.set_registrations([
            (1, 'NW/2/x'), (2, 'NW/2/x'), (3, 'NW/2/y'), (4, 'NW/1/z')])
        self.assertEqual(
            {('A', 'W'): routing.ChangeGroup(1, 4),
             ('B', 'C'): routing.ChangeGroup(3, 1)},
            dict(archive.changes('v1', 'v2')))

    def test_slice_set_clears_entire_subtrie(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {
            'NW': 'A', 'NW/2': 'B', 'NW/2/x': 'X1', 'NW/20': 'Z'})
        archive.set_registrations(self.REGISTRATIONS)
        archive.new_version('v2', 'v1', [('set_prefix', 'NW/2', 'C')])
        self.assertEqual(
            {('X1', 'C'): routing.ChangeGroup(2, 10),
             ('B', 'C'): routing.ChangeGroup(1, 11)},
            dict(archive.changes('v1', 'v2')))

    def test_slice_delete_removes_key_too(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        archive.set_registrations([(1, 'NW/2/x'), (2, 'NW/2/y')])
        archive.new_version('v2', 'v1', [('delete_prefix', 'NW/2')])
        self.assertEqual(
            {('B', 'A'): routing.ChangeGroup(2, 1)},
            dict(archive.changes('v1', 'v2')))

    def test_point_delete_keeps_children(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B', 'NW/2/x': 'X'})
        archive.set_registrations([(1, 'NW/2/q'), (2, 'NW/2/x/q')])
        archive.new_version('v2', 'v1', [('delete', 'NW/2')])
        self.assertEqual(
            {('B', 'A'): routing.ChangeGroup(1, 1)},
            dict(archive.changes('v1', 'v2')))

    def test_item_rules_from_either_version(self):
        archive = self._archive()
        self.assertEqual(
            routing.ItemRules(
                'NW/2/x/q',
                routing.Rule('NW/2/x', 'X1'),
                routing.Rule('NW/2/x', 'X2')),
            archive.item_rules(10, 'v1', 'v2'))
        self.assertEqual(
            routing.ItemRules(
                'NW/20/y',
                routing.Rule('NW/20', 'Z'),
                routing.Rule('NW/20', 'Z')),
            archive.item_rules(12, 'v1', 'v2'))
        self.assertTrue(archive.item_rules(10, 'v1', 'v2').changed)
        self.assertFalse(archive.item_rules(12, 'v1', 'v2').changed)

    def test_rules_for_path(self):
        archive = self._archive()
        self.assertEqual(
            routing.ItemRules(
                'NW/2/x', routing.Rule('NW/2/x', 'X1'), routing.Rule('NW/2/x', 'X2')),
            archive.rules_for_path('NW/2/x', 'v1', 'v2'))

    def test_explicit_registrations_override_index(self):
        archive = self._archive()
        self.assertEqual(
            {('X1', 'X2'): routing.ChangeGroup(1, 99)},
            dict(archive.changes('v1', 'v2', [(99, 'NW/2/x/q')])))

    def test_pending_slips_never_grouped_as_unchanged(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A'})
        archive.add_version('v2', {'NW': 'A'})
        archive.set_registrations([(1, 'XX/y'), (2, 'XX/y')])
        self.assertEqual({}, dict(archive.changes('v1', 'v2')))

    def test_minimum_across_excluded_subtrees(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        archive.add_version('v2', {'NW': 'W', 'NW/2': 'B'})
        archive.set_registrations([
            (7, 'NW/2/leaf'),
            (8, 'NW/2/leaf'),
            (3, 'NW/1/y'),
            (4, 'NW/1/y'),
        ])
        self.assertEqual(
            {('A', 'W'): routing.ChangeGroup(2, 3)},
            dict(archive.changes('v1', 'v2')))

    def test_versions_are_snapshots(self):
        archive = routing.RoutingArchive()
        source = pygtrie.StringTrie()
        source['NW'] = 'A'
        archive.add_version('v1', source)
        source['NW'] = 'B'
        source['NW/2'] = 'Q'
        archive.set_registrations([(1, 'NW/x')])
        archive.new_version('v2', 'v1', [('set', 'NW', 'B')])
        self.assertEqual(routing.ChangeGroup(1, 1),
                         archive.changes('v1', 'v2')[('A', 'B')])
        self.assertEqual('A', archive.rule('v1', 'NW/x').receipt)
        self.assertEqual('B', archive.rule('v2', 'NW/x').receipt)

    def test_tuple_keys_accepted(self):
        archive = routing.RoutingArchive()
        table = pygtrie.Trie()
        table[('NW', '2')] = 'B'
        archive.add_version('v1', table)
        archive.set_registrations([(1, ('NW', '2', 'x'))])
        self.assertEqual(routing.Rule('NW/2', 'B'), archive.rule('v1', ('NW', '2', 'x')))

    def test_point_set_changes_only_key(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2/x': 'X1', 'NW/2/x/q': 'Q'})
        archive.set_registrations([(1, 'NW/2/x/q'), (2, 'NW/2/x/r')])
        archive.new_version('v2', 'v1', [('set', 'NW/2/x', 'X2')])
        self.assertEqual(
            {('X1', 'X2'): routing.ChangeGroup(1, 2)},
            dict(archive.changes('v1', 'v2')))

    def test_conflicting_item_numbers_rejected(self):
        archive = routing.RoutingArchive()
        with self.assertRaises(ValueError):
            archive.add_registration(1, 'NW/a')
            archive.add_registration(1, 'NW/b')
        archive.add_registration(2, 'NW/a')
        archive.add_registration(2, 'NW/a')

    def test_empty_registrations(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A'})
        archive.add_version('v2', {'NW': 'B'})
        self.assertEqual({}, dict(archive.changes('v1', 'v2')))

    def test_changes_table_keeps_rule_paths(self):
        archive = self._archive()
        self.assertEqual([
            {'old_receipt': 'X1', 'new_receipt': 'X2',
             'old_rule': routing.Rule('NW/2/x', 'X1'),
             'new_rule': routing.Rule('NW/2/x', 'X2'),
             'count': 2, 'min_item_id': 10},
            {'old_receipt': 'B', 'new_receipt': 'C',
             'old_rule': routing.Rule('NW/2', 'B'),
             'new_rule': routing.Rule('NW/2', 'C'),
             'count': 1, 'min_item_id': 11},
        ], archive.changes_table('v1', 'v2'))


class TrieSemanticsTest(unittest.TestCase):
    """Guards the documented pygtrie mutation semantics routing relies on."""

    def test_slice_assignment_clears_descendants(self):
        trie = pygtrie.StringTrie()
        trie['NW'] = 'A'
        trie['NW/2'] = 'B'
        trie['NW/2/x'] = 'X1'
        trie['NW/20'] = 'Z'
        trie['NW/2':] = 'C'
        self.assertEqual(['NW', 'NW/2', 'NW/20'], sorted(trie.keys()))

    def test_slice_deletion_clears_key_too(self):
        trie = pygtrie.StringTrie()
        trie['NW'] = 'A'
        trie['NW/2'] = 'B'
        del trie['NW/2':]
        self.assertEqual(['NW'], sorted(trie.keys()))

    def test_point_deletion_keeps_descendants(self):
        trie = pygtrie.StringTrie()
        trie['NW'] = 'A'
        trie['NW/2'] = 'B'
        trie['NW/2/x'] = 'X'
        del trie['NW/2']
        self.assertEqual(['NW', 'NW/2/x'], sorted(trie.keys()))


if __name__ == '__main__':
    unittest.main()


class LargeRegisterTest(unittest.TestCase):

    def test_repeated_directory_counted_in_one_block(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        archive.set_registrations(
            [(i, 'NW/2/leaf') for i in range(200000)] +
            [(200000, 'NW/2/other')])
        archive.new_version('v2', 'v1', [('set', 'NW/2', 'C')])
        self.assertEqual(
            {('B', 'C'): routing.ChangeGroup(200001, 0)},
            dict(archive.changes('v1', 'v2')))

    def test_unchanged_slices_survive_outer_changes(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2/x': 'X'})
        archive.add_version('v2', {'NW': 'W', 'NW/2/x': 'X'})
        registrations = []
        for item in range(100000):
            registrations.append((item, 'NW/2/x/deep'))
        for item in range(100000, 200000):
            registrations.append((item, 'NW/1/leaf'))
        archive.set_registrations(registrations)
        self.assertEqual(
            {('A', 'W'): routing.ChangeGroup(200000, 0)},
            dict(archive.changes('v1', 'v2')))
    def test_minimum_under_many_nested_blocks(self):
        archive = routing.RoutingArchive()
        archive.add_version('v1', {'NW': 'A', 'NW/2': 'B'})
        registrations = []
        for item in range(100000):
            registrations.append((item, 'NW/2/%d/sub' % (item % 500)))
        archive.set_registrations(registrations)
        archive.new_version('v2', 'v1', [
            ('set', 'NW/2/%d' % k, 'block%d' % k) for k in range(500)])
        groups = archive.changes('v1', 'v2')
        self.assertEqual(500, len(groups))
        self.assertEqual(100000, sum(group.count for group in groups.values()))
        self.assertEqual(0, min(group.min_item_id for group in groups.values()))
