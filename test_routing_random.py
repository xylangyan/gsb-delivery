#!/usr/bin/python

"""Randomised cross-check of RoutingArchive against per-item resolution."""

import collections
import random
import unittest

import pygtrie
import routing


def _naive_changes(old_trie, new_trie, registrations):
    del old_trie, new_trie
    return None


class RandomCrossCheckTest(unittest.TestCase):

    COMPONENTS = ('a', 'b', '2', '20', 'x', 'y', 'z', 'q', '1')

    def _random_path(self, rng, minimum=1, maximum=5):
        return '/'.join(rng.choice(self.COMPONENTS)
                        for _ in range(rng.randint(minimum, maximum)))

    def _random_table(self, rng):
        table = pygtrie.StringTrie()
        for _ in range(rng.randint(0, 12)):
            table[self._random_path(rng)] = rng.choice('ABCDWXYZ')
        return table

    @staticmethod
    def _apply_random_operations(rng, trie):
        for _ in range(rng.randint(0, 8)):
            kind = rng.choice(('set', 'set', 'delete', 'set_prefix',
                               'delete_prefix'))
            path = '/'.join(rng.choice(RandomCrossCheckTest.COMPONENTS)
                            for _ in range(rng.randint(1, 4)))
            value = rng.choice('ABCDWXYZ')
            try:
                if kind == 'set':
                    trie[path] = value
                elif kind == 'delete':
                    del trie[path]
                elif kind == 'set_prefix':
                    trie[path:] = value
                else:
                    del trie[path:]
            except KeyError:
                pass

    @staticmethod
    def _longest(trie, path):
        found = trie.longest_prefix(path)
        if not found:
            return (None, None)
        return found

    def test_random_against_naive(self):
        for seed in range(60):
            rng = random.Random(seed)
            old = self._random_table(rng)
            new = pygtrie.StringTrie()
            for key, value in old.iteritems():
                new[key] = value
            self._apply_random_operations(rng, new)
            registrations = [
                (item, self._random_path(rng, 2, 6))
                for item in range(1, rng.randint(2, 40))
            ]

            archive = routing.RoutingArchive()
            archive.add_version('old', old)
            archive.add_version('new', new)
            archive.set_registrations(registrations)

            expected_groups = collections.defaultdict(lambda: [0, None])
            for item, path in registrations:
                old_rule = self._longest(old, path)
                new_rule = self._longest(new, path)
                old_receipt = None if old_rule[0] is None else old_rule[1]
                new_receipt = None if new_rule[0] is None else new_rule[1]
                if old_receipt == new_receipt:
                    continue
                group = expected_groups[(old_receipt, new_receipt)]
                group[0] += 1
                if group[1] is None or item < group[1]:
                    group[1] = item

            actual = {
                key: (value.count, value.min_item_id)
                for key, value in archive.changes('old', 'new').items()
            }
            expected = {key: tuple(value) for key, value in expected_groups.items()}
            self.assertEqual(expected, actual,
                             'mismatch for seed %d: %r vs %r' % (seed, expected, actual))

            for item, path in registrations:
                rules = archive.item_rules(item, 'old', 'new')
                self.assertEqual(path, rules.path)
                self.assertEqual(self._longest(old, path),
                                 tuple(rules.old) if False else (rules.old.path, rules.old.receipt))
                self.assertEqual(self._longest(new, path),
                                 (rules.new.path, rules.new.receipt))


if __name__ == '__main__':
    unittest.main()
