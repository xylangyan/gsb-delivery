import unittest
from decimal import Decimal

from agate.aggregations.percentiles import LEGACY_CDF_RULE
from agate.reporting import ArchiveStore, MappingEntry, ReadLimitExceeded, Segment
from agate.reporting.provenance import Origin


def make_store():
    # A1-A26 are 0, A27 is null, A28 is 10, A29-A99 are 20.
    a_segments = [
        Segment('A', 1, 26, 'r0', Decimal('0')),
        Segment('A', 27, 27, 'r0', None),
        Segment('A', 28, 28, 'r0', Decimal('10')),
        Segment('A', 29, 99, 'r0', Decimal('20')),
    ]
    # B1-B2 are 0, B3 is null.
    b_segments = [
        Segment('B', 1, 2, 'r0', Decimal('0')),
        Segment('B', 3, 3, 'r0', None),
    ]

    store = ArchiveStore()
    store.create_initial_version(
        {'A': a_segments, 'B': b_segments},
        'v0',
        ordering='value, source number, original index',
    )

    return store


class TestSegment(unittest.TestCase):
    def test_length_and_valid_count(self):
        segment = Segment('A', 1, 10, 'r0', Decimal('3'))

        self.assertEqual(segment.length, 10)
        self.assertEqual(segment.valid_count, 10)

        null_segment = Segment('A', 11, 12, 'r0', None)

        self.assertEqual(null_segment.length, 2)
        self.assertEqual(null_segment.valid_count, 0)
        self.assertTrue(null_segment.contains(11))
        self.assertFalse(null_segment.contains(13))

    def test_split_preserves_neighbors(self):
        segment = Segment('A', 1, 5, 'r0', Decimal('0'))

        pieces = segment.split_at(3, Decimal('20'), 'r1')

        self.assertEqual(
            pieces,
            [
                Segment('A', 1, 2, 'r0', Decimal('0')),
                Segment('A', 3, 3, 'r1', Decimal('20')),
                Segment('A', 4, 5, 'r0', Decimal('0')),
            ],
        )

    def test_split_at_boundary(self):
        segment = Segment('A', 1, 5, 'r0', Decimal('0'))

        self.assertEqual(
            segment.split_at(1, Decimal('1'), 'r1'),
            [Segment('A', 1, 1, 'r1', Decimal('1')), Segment('A', 2, 5, 'r0', Decimal('0'))],
        )


class TestScenarioFromPrompt(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_initial_version(self):
        result = self.store.percentile('v0', 29)

        self.assertEqual(result.total_valid, 100)
        self.assertEqual(result.mode, 'midpoint')
        self.assertEqual(result.value, Decimal('15'))
        self.assertEqual(result.origins, (Origin('A', 28, 'r0'), Origin('A', 29, 'r0')))

    def test_mapping_version(self):
        self.store.issue_mapping(
            'v0',
            [
                MappingEntry(1, 25, 'r0'),
                MappingEntry(2, 26, 'r0'),
                MappingEntry(3, 27, 'r0'),
            ],
            'v1',
        )

        result = self.store.percentile('v1', 29)

        self.assertEqual(result.total_valid, 98)
        self.assertEqual(result.mode, 'single')
        self.assertEqual(result.value, Decimal('20'))
        self.assertEqual(result.origins, (Origin('A', 30, 'r0'),))

    def test_correction_restores_backup_records(self):
        self.store.issue_mapping(
            'v0',
            [
                MappingEntry(1, 25, 'r0'),
                MappingEntry(2, 26, 'r0'),
                MappingEntry(3, 27, 'r0'),
            ],
            'v1',
        )
        self.store.issue_correction('v1', 'A', 25, Decimal('20'), 'r1', 'v2')

        result = self.store.percentile('v2', 29)

        self.assertEqual(result.total_valid, 99)
        self.assertEqual(result.mode, 'single')
        self.assertEqual(result.value, Decimal('20'))
        self.assertEqual(result.origins, (Origin('A', 29, 'r0'),))

        backup = [origin for _, origin in self.store.materialize('v2') if origin.source == 'B']

        # B1 counts independently again; B2 and B3 remain matched.
        self.assertEqual(backup, [Origin('B', 1, 'r0')])

        mapped_backup = [origin for _, origin in self.store.materialize('v1') if origin.source == 'B']

        self.assertEqual(mapped_backup, [])

    def test_reopening_mapping_version_is_stable(self):
        self.store.issue_mapping(
            'v0',
            [
                MappingEntry(1, 25, 'r0'),
                MappingEntry(2, 26, 'r0'),
                MappingEntry(3, 27, 'r0'),
            ],
            'v1',
        )
        self.store.issue_correction('v1', 'A', 25, Decimal('20'), 'r1', 'v2')

        reopened = self.store.percentile('v1', 29)

        self.assertEqual(reopened.total_valid, 98)
        self.assertEqual(reopened.origins, (Origin('A', 30, 'r0'),))

    def test_all_percentiles_match_restored_ordering(self):
        from agate.aggregations.percentiles import percentile_ranks

        self.store.issue_mapping(
            'v0',
            [
                MappingEntry(1, 25, 'r0'),
                MappingEntry(2, 26, 'r0'),
                MappingEntry(3, 27, 'r0'),
            ],
            'v1',
        )
        self.store.issue_correction('v1', 'A', 25, Decimal('20'), 'r1', 'v2')

        for version_id in ('v0', 'v1', 'v2'):
            records = self.store.materialize(version_id)
            total = len(records)

            for percentile in range(101):
                if percentile == 0:
                    low = high = 1
                elif percentile == 100:
                    low = high = total
                else:
                    low, high = percentile_ranks(total, percentile)

                expected_value = records[low - 1][0]

                if low != high:
                    expected_value = (expected_value + records[high - 1][0]) / 2

                self.store.reset_reads()
                result = self.store.percentile(version_id, percentile)

                self.assertEqual(result.value, expected_value)

                for origin in result.origins:
                    self.assertIn(origin, [record[1] for record in records])


class TestMappingRules(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_duplicate_backup_index_rejected(self):
        with self.assertRaises(ValueError):
            self.store.issue_mapping(
                'v0',
                [MappingEntry(1, 25, 'r0'), MappingEntry(1, 26, 'r0')],
                'bad',
            )

    def test_duplicate_master_index_rejected(self):
        with self.assertRaises(ValueError):
            self.store.issue_mapping(
                'v0',
                [MappingEntry(1, 25, 'r0'), MappingEntry(2, 25, 'r0')],
                'bad',
            )

    def test_stale_revision_rejected(self):
        self.store.issue_correction('v0', 'A', 25, Decimal('20'), 'r1', 'corrected')

        with self.assertRaises(ValueError):
            self.store.issue_mapping('corrected', [MappingEntry(1, 25, 'r0')], 'bad')

    def test_mapping_only_covers_named_revision(self):
        self.store.issue_mapping('v0', [MappingEntry(1, 25, 'r0')], 'v1')
        self.store.issue_correction('v1', 'A', 25, Decimal('20'), 'r1', 'v2')

        # The correction changed A25's revision, so the B1 correspondence lapses.
        backup = [origin for _, origin in self.store.materialize('v2') if origin.source == 'B']

        self.assertIn(Origin('B', 1, 'r0'), backup)

    def test_legacy_rule_reproduces_old_value(self):
        fixed = self.store.percentile('v0', 29)
        legacy = self.store.percentile('v0', 29, rule=LEGACY_CDF_RULE)

        self.assertEqual(fixed.value, Decimal('15'))
        self.assertEqual(legacy.value, Decimal('10'))
        self.assertEqual(legacy.rule, LEGACY_CDF_RULE)


class TestSuppressedIndexResolution(unittest.TestCase):
    def test_origin_skips_suppressed_backup_indices(self):
        a_segments = [Segment('A', 1, 10, 'r0', Decimal('100'))]
        b_segments = [Segment('B', 1, 5, 'r0', Decimal('50'))]

        store = ArchiveStore()
        store.create_initial_version({'A': a_segments, 'B': b_segments}, 'v0')
        store.issue_mapping(
            'v0',
            [MappingEntry(2, 2, 'r0'), MappingEntry(4, 4, 'r0')],
            'v1',
        )

        # 15 - 2 suppressed = 13 valid. Rank 2 is the second effective B record.
        result = store.percentile('v1', 15)

        self.assertEqual(result.total_valid, 13)
        self.assertEqual(result.origins, (Origin('B', 3, 'r0'),))

        # Restoring B2 makes the second effective B record B2 again. With
        # 14 valid records the 10th percentile lands on rank 2.
        store.issue_correction('v1', 'A', 2, Decimal('100'), 'r1', 'v2')

        self.assertEqual(store.percentile('v2', 10).origins, (Origin('B', 2, 'r0'),))

    def test_backup_correction_under_active_suppression(self):
        a_segments = [Segment('A', 1, 10, 'r0', Decimal('100'))]
        b_segments = [Segment('B', 1, 5, 'r0', Decimal('50'))]

        store = ArchiveStore()
        store.create_initial_version({'A': a_segments, 'B': b_segments}, 'v0')
        store.issue_mapping('v0', [MappingEntry(2, 2, 'r0'), MappingEntry(4, 4, 'r0')], 'v1')
        store.issue_correction('v1', 'B', 3, Decimal('60'), 'rb1', 'v2')

        # B3 is still one effective record; the suppressed B2/B4 stay excluded.
        backup = sorted(
            (origin for _, origin in store.materialize('v2') if origin.source == 'B'),
            key=lambda origin: origin.index,
        )

        self.assertEqual(
            backup,
            [Origin('B', 1, 'r0'), Origin('B', 3, 'rb1'), Origin('B', 5, 'r0')],
        )
        self.assertEqual(store.valid_total('v2'), 13)


class TestArchiveValidationAndBudget(unittest.TestCase):
    def test_ranges_must_start_at_one_and_be_contiguous(self):
        with self.assertRaises(ValueError):
            ArchiveStore().create_initial_version(
                {'A': [Segment('A', 2, 3, 'r0', Decimal('1'))]},
                'v0',
            )

        with self.assertRaises(ValueError):
            ArchiveStore().create_initial_version(
                {'A': [Segment('A', 1, 2, 'r0', Decimal('1')), Segment('A', 4, 5, 'r0', Decimal('1'))]},
                'v0',
            )

    def test_order_width_limited_to_eight_segments(self):
        # Every index is its own segment, so nine correspondences touch
        # nine master and nine backup current segments.
        a_segments = [Segment('A', index, index, 'r0', Decimal(index)) for index in range(1, 20)]
        b_segments = [Segment('B', index, index, 'r0', Decimal(index)) for index in range(1, 20)]

        store = ArchiveStore()
        store.create_initial_version({'A': a_segments, 'B': b_segments}, 'v0')

        wide_mapping = [MappingEntry(index, index, 'r0') for index in range(1, 10)]

        with self.assertRaises(ValueError):
            store.issue_mapping('v0', wide_mapping, 'wide')

    def test_read_budget_enforced_and_logarithmic(self):
        size = 20_000
        segments = [Segment('A', index, index, 'r0', Decimal(index % 97)) for index in range(1, size + 1)]

        store = ArchiveStore()
        store.create_initial_version({'A': segments}, 'big')

        store.reset_reads()
        store.percentile('big', 29)

        self.assertLessEqual(store.reads, 1024)

        store.reset_reads()
        store.issue_correction('big', 'A', size // 2, Decimal('5'), 'r1', 'big2')
        store.percentile('big2', 29)

        self.assertLessEqual(store.reads, 1024)

    def test_budget_raises_when_limit_too_tight(self):
        store = ArchiveStore(read_limit=2)
        store.create_initial_version(
            {'A': [Segment('A', 1, 8, 'r0', Decimal('1'))]},
            'v0',
        )

        with self.assertRaises(ReadLimitExceeded):
            store.percentile('v0', 50)

    def test_initial_full_pass_is_exempt_from_budget(self):
        segments = [Segment('A', index, index, 'r0', Decimal(index)) for index in range(1, 5_001)]

        store = ArchiveStore(read_limit=1024)
        store.create_initial_version({'A': segments}, 'v0')

        self.assertEqual(store.valid_total('v0'), 5_000)


if __name__ == '__main__':
    unittest.main()
