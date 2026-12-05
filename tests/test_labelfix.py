# vim:ts=4 sw=4 expandtab softtabstop=4
# -*- coding: utf-8 -*-
import unittest

from unidecode import unidecode

from labelfix import (
    IGNORE,
    REPLACE,
    Duplicate,
    Infeasible,
    Permission,
    Signature,
    solve,
    recheck,
)


class TestShortExample(unittest.TestCase):
    """The batch from the approval note: `ß🙂A` and `ss?A`."""

    LABELS = (u'ß\U0001F642A', u'ss?A')

    def permissions(self):
        return (
            # Label 0: the emoji may stay or become another out-of-table
            # character; both ports read it identically either way.
            Permission(0, 1, (u'\U0001F642', u'\U0001F643')),
            # Label 0: ß may become S ...
            Permission(0, 0, (u'ß', u'S')),
            # Label 1: `?` may stay or become `_`.
            Permission(1, 2, (u'?', u'_')),
        )

    def test_ports_read_the_originals(self):
        self.assertEqual(unidecode(self.LABELS[0], errors='ignore'), 'ssA')
        self.assertEqual(unidecode(self.LABELS[0], errors='replace'), 'ss?A')
        self.assertEqual(unidecode(self.LABELS[1], errors='ignore'), 'ss?A')
        self.assertEqual(unidecode(self.LABELS[1], errors='replace'), 'ss?A')

    def test_all_signatures_in_force_is_infeasible(self):
        # ... but the no-placeholder port has signed [0, 2) == 'ss', and the
        # placeholder port has signed the whole `ss?A` of label 1.
        signatures = (
            Signature(0, IGNORE, 0, 2, 'ss'),
            Signature(1, REPLACE, 0, 4, 'ss?A'),
        )
        with self.assertRaises(Infeasible) as caught:
            solve(self.LABELS, self.permissions(), signatures)

        report = caught.exception.report
        # Every signed position is jointly involved ...
        self.assertEqual(set(report.signatures), set(signatures))
        # ... together with the duplicate business code on the replace port.
        self.assertIn(Duplicate(0, 1, REPLACE, 'ss?A'), report.duplicates)
        # ... and the permissions that could have mattered.
        self.assertIn(Permission(0, 0, (u'ß', u'S')), report.permissions)
        self.assertIn(Permission(1, 2, (u'?', u'_')), report.permissions)

        # The signed positions re-check against the original entry points.
        self.assertEqual(recheck(self.LABELS, signatures[0]), 'ss')
        self.assertEqual(recheck(self.LABELS, signatures[1]), 'ss?A')

    def test_released_full_string_signature_needs_one_change(self):
        # Releasing label 1's full-string signature: changing its `?` to `_`
        # is enough, and label 0 keeps its signed positions on both ports.
        signatures = (Signature(0, IGNORE, 0, 2, 'ss'),)
        solution = solve(self.LABELS, self.permissions(), signatures)

        self.assertEqual(solution.changes, 1)
        first, second = solution.labels
        self.assertEqual(first.text, u'ß\U0001F642A')
        self.assertEqual(first.changed, ())
        self.assertEqual(second.text, u'ss_A')
        self.assertEqual(second.changed, (2,))

        # No duplicate business code on either port.
        for port in (IGNORE, REPLACE):
            codes = [label.outputs[port] for label in solution.labels]
            self.assertEqual(len(set(codes)), 2, port)
        self.assertEqual(first.outputs[IGNORE], 'ssA')
        self.assertEqual(first.outputs[REPLACE], 'ss?A')
        self.assertEqual(second.outputs[IGNORE], 'ss_A')
        self.assertEqual(second.outputs[REPLACE], 'ss_A')

    def test_byte_positions_and_output_correspondence(self):
        solution = solve(self.LABELS, self.permissions(),
                         (Signature(0, IGNORE, 0, 2, 'ss'),))
        first = solution.labels[0]
        # Original UTF-8 byte offsets: ß (2 bytes), 🙂 (4 bytes), A (1 byte).
        self.assertEqual([m.byte_offset for m in first.charmap], [0, 2, 6])
        self.assertEqual([m.ignore_span for m in first.charmap],
                         [(0, 2), (2, 2), (2, 3)])
        self.assertEqual([m.replace_span for m in first.charmap],
                         [(0, 2), (2, 3), (3, 4)])


class TestExpansionVersusTwoSources(unittest.TestCase):
    """`ß` plus two independent `s`: one character's expansion and two
    source characters producing the same substring are different places."""

    def test_offset_map_keeps_spans_apart(self):
        solution = solve((u'ßss',))
        charmap = solution.labels[0].charmap
        # The `ss` at [0, 2) is the expansion of ß alone; the `ss` at
        # [2, 4) comes from the two source characters.
        self.assertEqual([m.ignore_span for m in charmap],
                         [(0, 2), (2, 3), (3, 4)])

    def test_signed_window_binds_exact_source_characters(self):
        # The two real `s` characters are signed at [2, 4).  Changing ß to
        # `æ` (another two-letter expansion) keeps the signed window in
        # place and breaks the tie with `ssss`.
        labels = (u'ßss', u'ssss')
        permissions = (Permission(0, 0, (u'ß', u'æ')),)
        signatures = (Signature(0, IGNORE, 2, 4, 'ss'),)
        solution = solve(labels, permissions, signatures)

        self.assertEqual(solution.changes, 1)
        label = solution.labels[0]
        self.assertEqual(label.changed, (0,))
        self.assertEqual(label.text, u'æss')
        self.assertEqual(label.outputs[IGNORE], 'aess')
        self.assertEqual(label.outputs[IGNORE][2:4], 'ss')
        self.assertNotEqual(label.outputs[IGNORE],
                            solution.labels[1].outputs[IGNORE])

    def test_shrinking_expansion_breaks_the_signed_window(self):
        # The same signed window [2, 4) cannot survive ß -> S: the
        # expansion shrinks to one letter and the two source characters no
        # longer sit at the signed positions.  No other correction is
        # approved, so the batch is infeasible and the report names the
        # signed position and the duplicate code.
        labels = (u'ßss', u'ssss')
        permissions = (Permission(0, 0, (u'ß', u'S')),)
        signatures = (Signature(0, IGNORE, 2, 4, 'ss'),)
        with self.assertRaises(Infeasible) as caught:
            solve(labels, permissions, signatures)
        report = caught.exception.report
        self.assertIn(signatures[0], report.signatures)
        self.assertIn(permissions[0], report.permissions)

    def test_expansion_is_not_mistaken_for_sources(self):
        # Sign the expansion itself: [0, 2) == 'ss' is satisfied by ß
        # alone, and changing ß would break it even though the two source
        # characters still produce `ss` right after.  The cheapest legal
        # correction touches one independent `s`, never ß.
        labels = (u'ßss', u'ssss')
        permissions = (
            Permission(0, 0, (u'ß', u'S')),
            Permission(0, 1, (u's', u't')),
        )
        signatures = (Signature(0, IGNORE, 0, 2, 'ss'),)
        solution = solve(labels, permissions, signatures)

        self.assertEqual(solution.changes, 1)
        label = solution.labels[0]
        self.assertEqual(label.changed, (1,))
        self.assertEqual(label.text, u'ßts')
        self.assertEqual(label.outputs[IGNORE], 'ssts')
        self.assertEqual(label.outputs[IGNORE][:2], 'ss')
        self.assertNotEqual(label.outputs[IGNORE],
                            solution.labels[1].outputs[IGNORE])


class TestLongVolume(unittest.TestCase):
    def test_sparse_correction_on_long_labels(self):
        padding = u'北京' * 2000
        labels = (padding + u'ß' + padding, padding + 'ss' + padding)
        permissions = (Permission(0, len(padding), (u'ß', u'S')),)
        signatures = (Signature(0, IGNORE, 0, 9, 'Bei Jing '),)

        solution = solve(labels, permissions, signatures)
        self.assertEqual(solution.changes, 1)
        label = solution.labels[0]
        self.assertEqual(label.changed, (len(padding),))
        self.assertEqual(label.outputs[IGNORE][:9], 'Bei Jing ')
        for port in (IGNORE, REPLACE):
            self.assertNotEqual(solution.labels[0].outputs[port],
                                solution.labels[1].outputs[port], port)

    def test_candidates_do_not_retransliterate_unchanged_text(self):
        import labelfix

        padding = u'北京' * 500
        labels = (padding + u'ß\U0001F642' + padding,
                  padding + u'ss?' + padding)
        permissions = (
            Permission(0, len(padding), (u'ß', u'S')),
            Permission(0, len(padding) + 1, (u'\U0001F642', u'\U0001F643')),
        )
        signatures = (Signature(0, IGNORE, 0, 9, 'Bei Jing '),)

        calls = []
        real = labelfix.unidecode

        def counting(string, errors='ignore', replace_str='?'):
            calls.append(string)
            return real(string, errors=errors, replace_str=replace_str)

        labelfix.unidecode = counting
        try:
            solution = solve(labels, permissions, signatures)
        finally:
            labelfix.unidecode = real

        self.assertEqual(solution.changes, 1)
        # Only single characters are ever transliterated, each distinct
        # character at most once per port -- never the whole label again
        # for a new candidate.
        self.assertTrue(all(len(c) == 1 for c in calls))
        self.assertLessEqual(len(calls), 2 * len(set(calls)))
        self.assertLessEqual(len(set(calls)), 10)


if __name__ == '__main__':
    unittest.main()
