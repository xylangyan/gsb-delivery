# coding: utf-8

# Copyright 2014-2025 Álvaro Justen <https://github.com/turicas/rows/>
#    This program is free software: you can redistribute it and/or modify it under the terms of the GNU Lesser General
#    Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option)
#    any later version.
#    This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
#    warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Lesser General Public License for more
#    details.
#    You should have received a copy of the GNU Lesser General Public License along with this program.  If not, see
#    <http://www.gnu.org/licenses/>.

from __future__ import unicode_literals

import time
import unittest

from rows.fields import BoolField, IntegerField, TextField, TypeDetector
from rows import type_audit as ta


FIELD_TYPES = (BoolField, IntegerField, TextField)


def native_detection(values, batch_size):
    """Return the (row-exit, batch-exit) selected types using the real TypeDetector."""

    row_detector = TypeDetector(["c"], field_types=list(FIELD_TYPES))
    batch_detector = TypeDetector(["c"], field_types=list(FIELD_TYPES))
    for value in values:
        row_detector.process_row([value])
    batch_detector.feed([[value] for value in values], batch_size=batch_size)
    return row_detector.fields["c"], batch_detector.fields["c"]


class TypeAuditTestCase(unittest.TestCase):
    def test_spec_column_single_feed_keeps_bool_but_row_exit_picks_integer(self):
        # First a bool True, then the integer 1, two physical shards, batch length 2.
        audit = ta.audit_column([True, 1], "c", field_types=FIELD_TYPES, batch_size=2)

        self.assertIs(audit.row_selected, IntegerField)
        self.assertIs(audit.batch_selected, BoolField)
        self.assertEqual(native_detection([True, 1], 2), (IntegerField, BoolField))

        # Row exit: BoolField is dropped only when the second source row (the integer) is read.
        row_elimination = ta.first_elimination_point(audit, BoolField, exit=ta.ROW_EXIT)
        self.assertEqual(row_elimination.row_number, 1)
        self.assertEqual(row_elimination.batch_number, None)
        self.assertEqual(row_elimination.value, 1)

        # Batch exit: True survives and is still located at its original position.
        self.assertTrue(audit.evidence[BoolField][ta.BATCH_EXIT].survives)
        kept = ta.first_kept_point(audit, BoolField, exit=ta.BATCH_EXIT)
        self.assertEqual((kept.row_number, kept.batch_number, kept.value), (0, 0, True))

    def test_independent_shards_merge_to_integer_unlike_single_feed(self):
        shards = [ta.ShardTemplate(True, 1, (0,)), ta.ShardTemplate(1, 1, (1,))]

        single_feed = ta.audit_column([True, 1], "c", field_types=FIELD_TYPES, batch_size=2)
        independent = ta.audit_independent_shards(shards, "c", field_types=FIELD_TYPES, batch_size=2)

        self.assertIs(single_feed.batch_selected, BoolField)
        self.assertIs(independent.batch_selected, IntegerField)

        # And it matches feeding each shard into its own detector, then intersecting survivors.
        per_shard = TypeDetector(["c"], field_types=list(FIELD_TYPES))
        per_shard.feed([[True]], batch_size=2)
        per_shard.feed([[1]], batch_size=2)
        self.assertIs(per_shard.fields["c"], IntegerField)

    def test_removing_first_row_makes_both_exits_integer(self):
        audit = ta.audit_column([1], "c", field_types=FIELD_TYPES, batch_size=2)
        self.assertIs(audit.row_selected, IntegerField)
        self.assertIs(audit.batch_selected, IntegerField)

    def test_prepending_null_repartitions_batches_and_invalidates_old_evidence(self):
        # With None first and batch length 2, the integer 1 moves into a later batch; both exits
        # now pick IntegerField even though the relative order of True and 1 is unchanged.
        audit = ta.audit_column([None, True, 1], "c", field_types=FIELD_TYPES, batch_size=2)
        self.assertIs(audit.row_selected, IntegerField)
        self.assertIs(audit.batch_selected, IntegerField)
        bool_batch = audit.evidence[BoolField][ta.BATCH_EXIT]
        self.assertFalse(bool_batch.survives)
        self.assertEqual((bool_batch.first_elimination.row_number, bool_batch.first_elimination.batch_number), (2, 1))

    def test_empty_column_uses_fallback_for_selection(self):
        audit = ta.audit_column([None, None], "c", field_types=FIELD_TYPES, batch_size=2)
        self.assertIs(audit.row_selected, TextField)
        self.assertIs(audit.batch_selected, TextField)
        # Row exit still tests the null (keeps candidates alive); batch exit filters nulls out.
        self.assertEqual(audit.evidence[BoolField][ta.ROW_EXIT].first_kept.row_number, 0)
        self.assertIsNone(audit.evidence[BoolField][ta.BATCH_EXIT].first_kept)

    def test_possible_types_and_evidence_cover_each_candidate(self):
        audit = ta.audit_column([True, 1], "c", field_types=FIELD_TYPES, batch_size=2)
        self.assertEqual(audit.possible_types, list(FIELD_TYPES))
        for field_type in FIELD_TYPES:
            self.assertEqual(set(audit.evidence[field_type].keys()), {ta.ROW_EXIT, ta.BATCH_EXIT})
            for exit_name in (ta.ROW_EXIT, ta.BATCH_EXIT):
                evidence = audit.evidence[field_type][exit_name]
                self.assertEqual(evidence.first_elimination is None, evidence.survives)

    def test_compare_type_detection_multi_column_and_differing_helper(self):
        audits = ta.compare_type_detection(
            ["a", "b"],
            [[True, "x"], [1, "y"]],
            field_types=FIELD_TYPES,
            batch_size=2,
        )
        self.assertEqual(list(audits.keys()), ["a", "b"])
        self.assertIs(audits["a"].batch_selected, BoolField)
        self.assertIs(audits["a"].row_selected, IntegerField)
        self.assertIs(audits["b"].batch_selected, TextField)
        self.assertEqual([column.field_name for column in ta.differing_columns(audits)], ["a"])

    def test_compare_type_detection_no_rows_returns_fallback(self):
        audits = ta.compare_type_detection(["a"], [], field_types=FIELD_TYPES, batch_size=2)
        self.assertIs(audits["a"].row_selected, TextField)
        self.assertIs(audits["a"].batch_selected, TextField)

    def test_shard_templates_match_materialized_values(self):
        values = [True, True, 1, 1, None, "x"]
        shards = [
            ta.ShardTemplate(True, 2, (0,)),
            ta.ShardTemplate(1, 2, (1,)),
            ta.ShardTemplate(None, 1, (2,)),
            ta.ShardTemplate("x", 1, (3,)),
        ]
        for batch_size in range(1, 6):
            materialized = ta.audit_column(values, "c", field_types=FIELD_TYPES, batch_size=batch_size)
            templated = ta.audit_column(
                values, "c", field_types=FIELD_TYPES, batch_size=batch_size, shards=shards
            )
            self.assertIs(templated.row_selected, materialized.row_selected)
            self.assertIs(templated.batch_selected, materialized.batch_selected)
            for field_type in FIELD_TYPES:
                for exit_name in (ta.ROW_EXIT, ta.BATCH_EXIT):
                    left = materialized.evidence[field_type][exit_name].first_elimination
                    right = templated.evidence[field_type][exit_name].first_elimination
                    self.assertEqual(
                        None if left is None else (left.row_number, left.batch_number),
                        None if right is None else (right.row_number, right.batch_number),
                    )

    def test_expand_shards_preserves_row_numbers_and_shard_ids(self):
        shards = [ta.ShardTemplate(True, 2, ("s0",)), ta.ShardTemplate(1, 1, ("s1",))]
        expanded = ta.expand_shards(shards)
        self.assertEqual([row.row_number for row in expanded], [0, 1, 2])
        self.assertEqual([row.value for row in expanded], [True, True, 1])
        self.assertEqual(expanded[0].shards, ("s0",))
        self.assertEqual(expanded[2].shards, ("s1",))

    def test_batch_boundaries_are_independent_of_transport_shards(self):
        # One long shard spanning several feed batches: the shard count does not set batch limits.
        shards = [ta.ShardTemplate(1, 5, (0,))]
        audit = ta.audit_column([1] * 5, "c", field_types=FIELD_TYPES, batch_size=2, shards=shards)
        kept = ta.first_kept_point(audit, IntegerField, exit=ta.BATCH_EXIT)
        self.assertEqual((kept.row_number, kept.batch_number), (0, 0))

    def test_large_repetitive_column_does_not_materialize_rows(self):
        shards = [
            ta.ShardTemplate(True, 10 ** 9, (0,)),
            ta.ShardTemplate(1, 10 ** 9, (1,)),
            ta.ShardTemplate("x", 10 ** 9, (2,)),
        ]
        start = time.time()
        audit = ta.audit_column([None], "c", field_types=FIELD_TYPES, batch_size=2, shards=shards)
        self.assertLess(time.time() - start, 1.0)
        elimination = ta.first_elimination_point(audit, BoolField, exit=ta.BATCH_EXIT)
        self.assertEqual((elimination.row_number, elimination.batch_number), (10 ** 9, 10 ** 9 // 2))

    def test_shard_count_mismatch_raises(self):
        with self.assertRaises(ValueError):
            ta.compare_type_detection(
                ["c"],
                [[True]],
                field_types=FIELD_TYPES,
                shards=[ta.ShardTemplate(True, 2, (0,))],
            )

    def test_unsupported_value_and_type_raise(self):
        with self.assertRaises(TypeError):
            ta.ensure_supported(3.14)
        with self.assertRaises(TypeError):
            ta.normalize_field_types([BoolField, float])
        with self.assertRaises(ValueError):
            ta.audit_batch_exit([ta.Run(1, 1, (0,))], FIELD_TYPES, 0)


class TypeAuditRandomizedTestCase(unittest.TestCase):
    def test_matches_native_detector_on_many_inputs(self):
        import random

        random.seed(20261206)
        pool = [None, True, False, 0, 1, 2, "1", "true", "x", "", 3, True, 1, None, "2", 10, "10"]
        for _ in range(2000):
            values = [random.choice(pool) for _ in range(random.randint(1, 18))]
            batch_size = random.randint(1, 9)
            audit = ta.audit_column(values, "c", field_types=FIELD_TYPES, batch_size=batch_size)
            native_row, native_batch = native_detection(values, batch_size)
            self.assertIs(audit.row_selected, native_row)
            self.assertIs(audit.batch_selected, native_batch)
