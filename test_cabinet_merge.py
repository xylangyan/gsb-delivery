#!/usr/bin/python

"""Tests for localized trie relocation and draft merging."""

import unittest
from unittest import mock

import pygtrie


class MoveSubtreeTest(unittest.TestCase):

    def test_move_preserves_parent_value_and_sibling(self):
        trie = pygtrie.StringTrie()
        trie['A'] = 'A own value'
        trie['A/b'] = 'cabinet b'
        trie['A/b/child'] = 'b child'
        trie['A/bc'] = 'different cabinet bc'

        moved = trie.move_subtree('A/b', 'Z')

        self.assertIs(moved, trie._get_node('Z')[0])
        self.assertEqual('A own value', trie['A'])
        self.assertEqual('cabinet b', trie['Z'])
        self.assertEqual('b child', trie['Z/child'])
        self.assertEqual('different cabinet bc', trie['A/bc'])
        self.assertEqual(0, trie.has_node('A/b'))
        self.assertFalse(trie.has_subtrie('A/b'))
        self.assertTrue(trie.has_subtrie('A'))
        self.assertEqual(['A', 'A/bc', 'Z', 'Z/child'],
                         sorted(trie.keys()))

    def test_dotted_sibling_is_not_inside_moved_prefix(self):
        trie = pygtrie.StringTrie()
        trie['A/b'] = 'b'
        trie['A/bc'] = 'bc'

        trie.move_subtree('A/b', 'Z')

        self.assertEqual('bc', trie['A/bc'])
        self.assertEqual('b', trie['Z'])

    def test_destination_conflict_is_specific_and_non_mutating(self):
        trie = pygtrie.StringTrie({
            'A/b': 'source',
            'Z': 'occupant',
        })
        before = dict(trie.items())

        with self.assertRaises(pygtrie.MergeConflict) as caught:
            trie.move_subtree('A/b', 'Z')

        conflict = caught.exception
        self.assertEqual('Z', conflict.key)
        self.assertIn(('source', 'A/b'), conflict.occupants)
        self.assertIn(('destination', 'Z'), conflict.occupants)
        self.assertEqual(before, dict(trie.items()))

        trie.move_subtree('A/b', 'Z', replace=True)
        self.assertEqual('source', trie['Z'])
        self.assertEqual(0, trie.has_node('A/b'))

    def test_cannot_move_into_descendant_or_ancestor(self):
        trie = pygtrie.StringTrie({
            'A/b': 'b',
            'A/b/c': 'c',
        })
        with self.assertRaises(ValueError):
            trie.move_subtree('A/b', 'A/b/c/d')
        with self.assertRaises(ValueError):
            trie.move_subtree('A/b', 'A')

        tuple_trie = pygtrie.Trie({('A', 'b'): 'b'})
        with self.assertRaises(ValueError):
            tuple_trie.move_subtree(('A', 'b'), ())
        with self.assertRaises(ValueError):
            tuple_trie.move_subtree((), ('Z',))

    def test_copy_subtree_is_deep_and_scoped(self):
        trie = pygtrie.StringTrie({
            'A/b': 'b',
            'A/b/child': 'child',
            'A/bc': 'bc',
        })

        copied = trie.copy_subtree('A/b', 'B')
        self.assertEqual('b', copied.value)
        self.assertEqual('b', trie['B'])
        self.assertEqual('child', trie['B/child'])

        trie['A/b/child'] = 'changed original'
        trie['A/b'] = 'changed root'
        self.assertEqual('child', trie['B/child'])
        self.assertEqual('b', trie['B'])
        self.assertEqual('bc', trie['A/bc'])


class TrieMergeTest(unittest.TestCase):

    def test_conflict_policy_collect_and_overwrite(self):
        first = pygtrie.StringTrie({'a': 1, 'shared': 'first'})
        second = pygtrie.StringTrie({'b': 2, 'shared': 'second'})

        conflicts = first.merge(second, on_conflict='collect')
        self.assertEqual([('shared', 'first', 'second')], conflicts)
        self.assertEqual('first', first['shared'])
        self.assertEqual(2, first['b'])

        first.merge(second, on_conflict='overwrite')
        self.assertEqual('second', first['shared'])

        with self.assertRaises(pygtrie.MergeConflict):
            pygtrie.StringTrie({'shared': 'first'}).merge(
                pygtrie.StringTrie({'shared': 'second'}))

    def test_value_merge_callback(self):
        first = pygtrie.StringTrie({'n': 1})
        second = pygtrie.StringTrie({'n': 2})
        first.merge(second, value_merge=lambda key, old, new: old + new)
        self.assertEqual(3, first['n'])


class CabinetDraftMergeTest(unittest.TestCase):

    def make_scenario(self, large_noise=0):
        base = pygtrie.StringTrie()
        base['A'] = 'A own value'
        base['A/b'] = 'cabinet-b'
        base['A/b/child1'] = 'child-one'
        base['A/b/child1/keep'] = 'signed-original'
        base['A/b/child1/keep/note'] = 'retained-note'
        base['A/b/child1/move-grand'] = 'moving-grand'
        base['A/b/child2/other-grand'] = 'other-grand'
        base['A/bc'] = 'cabinet-bc'
        for index in range(large_noise):
            base['A/bc/noise/%06d' % index] = index
        base['unrelated/large/tree'] = 'untouched'

        move_branch = base.copy()
        move_branch.move_subtree('A/b', 'Z')

        edit_branch = base.copy()
        edit_branch['A/b/child1/keep'] = 'retained-confirmed'
        edit_branch['A/b/child1/move-grand'] = 'edited-moving-grand'
        edit_branch['A/b/child2/other-grand'] = 'edited-other-grand'

        foreign_branch = pygtrie.StringTrie()
        foreign_branch['Z'] = 'not-the-same-cabinet'
        foreign_branch['Z/foreign-content'] = 'wrong attachment'

        return base, move_branch, edit_branch, foreign_branch

    def test_strict_merge_reports_foreign_destination_conflict(self):
        base, move, edit, foreign = self.make_scenario()
        with self.assertRaises(pygtrie.MergeConflict) as caught:
            pygtrie.merge_cabinet_drafts(
                base, move, edit, foreign,
                retained=['A/b/child1/keep'])

        conflict = caught.exception
        self.assertEqual('Z', conflict.key)
        self.assertEqual(
            (('move', 'A/b'), ('foreign', 'Z')), conflict.occupants)

    def test_collected_merge_preserves_all_required_locations(self):
        base, move, edit, foreign = self.make_scenario()
        merged = pygtrie.merge_cabinet_drafts(
            base, move, edit, foreign,
            retained=['A/b/child1/keep'],
            cabinet_id='CAB-B',
            on_conflict='collect')

        self.assertIsInstance(merged, pygtrie.StringTrie)
        self.assertEqual('A own value', merged['A'])
        self.assertEqual('cabinet-bc', merged['A/bc'])
        self.assertEqual('untouched', merged['unrelated/large/tree'])

        self.assertEqual('cabinet-b', merged['Z'])
        self.assertEqual('child-one', merged['Z/child1'])
        self.assertEqual('edited-moving-grand',
                         merged['Z/child1/move-grand'])
        self.assertEqual('edited-other-grand',
                         merged['Z/child2/other-grand'])
        self.assertFalse(merged.has_key('Z/child1/keep'))
        self.assertFalse(merged.has_subtrie('Z/child1/keep'))

        self.assertEqual('retained-confirmed',
                         merged['A/b/child1/keep'])
        self.assertEqual('retained-note',
                         merged['A/b/child1/keep/note'])
        self.assertTrue(merged.has_subtrie('A/b/child1/keep'))
        self.assertTrue(merged.has_subtrie('A/b'))
        self.assertFalse(merged.has_key('A/b'))

        self.assertEqual(['child-one', 'edited-moving-grand'],
                         sorted(merged.values(prefix='Z/child1')))
        self.assertEqual(
            ['A/b/child1/keep', 'A/b/child1/keep/note'],
            sorted(merged.keys(prefix='A/b/child1/keep')))

        report = merged.merge_report
        self.assertEqual('CAB-B', report.relocations[0]['cabinet_id'])
        self.assertEqual(['A/b/child1/keep'], report.retained)
        self.assertEqual(1, len(report.conflicts))
        self.assertEqual('Z', report.conflicts[0].key)
        self.assertEqual(
            (('move', 'CAB-B'), ('foreign', 'Z')),
            report.conflicts[0].occupants)
        self.assertIn('edit', report.branches)
        self.assertEqual(2, report.branches['edit']['confirmed_keys'])

    def test_custom_separator_preserves_path_boundaries(self):
        base = pygtrie.StringTrie(separator='.')
        base['A'] = 'A own value'
        base['A.b'] = 'cabinet b'
        base['A.b.child.keep'] = 'retained'
        base['A.b.child.move'] = 'moving'
        base['A.bc'] = 'different cabinet'

        move_branch = base.copy()
        self.assertEqual('.', move_branch._separator)
        move_branch.move_subtree('A.b', 'Z')

        edit_branch = base.copy()
        edit_branch['A.b.child.move'] = 'edited moving'

        merged = pygtrie.merge_cabinet_drafts(
            base, move_branch, edit_branch,
            source_prefix='A.b', destination_prefix='Z',
            retained=['A.b.child.keep'], on_conflict='collect')

        self.assertEqual('.', merged._separator)
        self.assertEqual('A own value', merged['A'])
        self.assertEqual('different cabinet', merged['A.bc'])
        self.assertEqual('cabinet b', merged['Z'])
        self.assertEqual('edited moving', merged['Z.child.move'])
        self.assertEqual('retained', merged['A.b.child.keep'])
        self.assertFalse(merged.has_key('Z.child.keep'))

    def test_input_branches_are_not_modified(self):
        base, move, edit, foreign = self.make_scenario()
        snapshots = {
            'base': dict(base.items()),
            'move': dict(move.items()),
            'edit': dict(edit.items()),
            'foreign': dict(foreign.items()),
        }

        pygtrie.merge_cabinet_drafts(
            base, move, edit, foreign,
            retained=['A/b/child1/keep'],
            on_conflict='collect')

        self.assertEqual(snapshots['base'], dict(base.items()))
        self.assertEqual(snapshots['move'], dict(move.items()))
        self.assertEqual(snapshots['edit'], dict(edit.items()))
        self.assertEqual(snapshots['foreign'], dict(foreign.items()))

        self.assertEqual('signed-original', base['A/b/child1/keep'])
        self.assertEqual('signed-original', move['Z/child1/keep'])
        self.assertEqual('not-the-same-cabinet', foreign['Z'])

    def test_merge_traverses_only_changed_prefixes(self):
        base, move, edit, foreign = self.make_scenario(large_noise=3000)
        original_iterate = pygtrie._Node.iterate
        traversed_prefixes = []

        def counting_iterate(self, path, shallow, iteritems):
            traversed_prefixes.append(tuple(path))
            return original_iterate(self, path, shallow, iteritems)

        with mock.patch.object(pygtrie._Node, 'iterate', counting_iterate):
            merged = pygtrie.merge_cabinet_drafts(
                base, move, edit, foreign,
                retained=['A/b/child1/keep'],
                on_conflict='collect')

        self.assertEqual(2999, merged['A/bc/noise/002999'])
        for prefix in traversed_prefixes:
            self.assertTrue(
                prefix == ('Z',) or
                prefix[:2] == ('A', 'b'),
                'unexpected traversal prefix %r' % (prefix,))


if __name__ == '__main__':
    unittest.main()
