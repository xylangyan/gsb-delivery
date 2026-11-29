import json
import os
import tempfile
import unittest
from decimal import Decimal

from agate import Table
from agate.aggregations import Percentiles
from agate.aggregations.percentiles import LEGACY_CDF_RULE
from agate.data_types import Number
from agate.reporting import ArchiveStore, MappingEntry, ReportRegistry, Segment
from agate.reporting.provenance import Origin
from agate.reporting.reports import percentile_report_for_table


def make_store():
    a_segments = [
        Segment('A', 1, 26, 'r0', Decimal('0')),
        Segment('A', 27, 27, 'r0', None),
        Segment('A', 28, 28, 'r0', Decimal('10')),
        Segment('A', 29, 99, 'r0', Decimal('20')),
    ]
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


class TestDailyReport(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_publish_lists_required_audit_fields(self):
        registry = ReportRegistry(self.store)
        report = registry.publish('r1', 'v0', 29)

        self.assertEqual(report.total_valid, 100)
        self.assertEqual(report.mode, 'midpoint')
        self.assertEqual(report.value, Decimal('15'))
        self.assertEqual(report.origins(), (Origin('A', 28, 'r0'), Origin('A', 29, 'r0')))

        description = '\n'.join(report.describe())

        self.assertIn('valid total 100', description)
        self.assertIn('midpoint', description)
        self.assertIn('A28', description)
        self.assertIn('A29', description)
        self.assertIn('revision r0', description)

    def test_reopen_consistent_report(self):
        registry = ReportRegistry(self.store)
        registry.publish('r1', 'v0', 29)

        trace = registry.reopen('r1')

        self.assertTrue(trace.traceable)
        self.assertTrue(trace.consistent)
        self.assertEqual(trace.recomputed.value, Decimal('15'))

    def test_reopen_after_version_chain(self):
        self.store.issue_mapping(
            'v0',
            [MappingEntry(1, 25, 'r0'), MappingEntry(2, 26, 'r0'), MappingEntry(3, 27, 'r0')],
            'v1',
        )
        self.store.issue_correction('v1', 'A', 25, Decimal('20'), 'r1', 'v2')

        registry = ReportRegistry(self.store)
        mapping_report = registry.publish('mapping', 'v1', 29)
        correction_report = registry.publish('correction', 'v2', 29)

        self.assertEqual(registry.reopen('mapping').recomputed.origins, (Origin('A', 30, 'r0'),))
        self.assertEqual(registry.reopen('correction').recomputed.origins, (Origin('A', 29, 'r0'),))
        self.assertEqual(mapping_report.value, Decimal('20'))
        self.assertEqual(correction_report.value, Decimal('20'))

    def test_value_only_report_is_not_traceable(self):
        registry = ReportRegistry(self.store)
        registry.publish_value_only('lost', Decimal('10'))

        trace = registry.reopen('lost')

        self.assertFalse(trace.traceable)
        self.assertFalse(trace.consistent)
        self.assertIsNone(trace.recomputed)
        self.assertIn('not traceable', trace.note)
        self.assertIn('source not traceable', '\n'.join(trace.report.describe()))

    def test_legacy_report_reopens_under_original_rule(self):
        registry = ReportRegistry(self.store)
        report = registry.publish('old', 'v0', 29, rule=LEGACY_CDF_RULE)

        self.assertEqual(report.value, Decimal('10'))
        self.assertEqual(report.rule, LEGACY_CDF_RULE)

        trace = registry.reopen('old')

        self.assertTrue(trace.traceable)
        self.assertTrue(trace.consistent)
        self.assertEqual(trace.recomputed.value, Decimal('10'))
        self.assertEqual(trace.recomputed.rule, LEGACY_CDF_RULE)

    def test_persistence_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'reports.json')

            registry = ReportRegistry(self.store, path)
            registry.publish('r1', 'v0', 29)
            registry.publish_value_only('lost', Decimal('10'))

            with open(path, encoding='utf-8') as handle:
                payload = json.load(handle)

            self.assertEqual(len(payload['reports']), 2)

            fresh_store = make_store()
            reopened_registry = ReportRegistry(fresh_store, path)

            self.assertTrue(reopened_registry.reopen('r1').consistent)
            self.assertFalse(reopened_registry.reopen('lost').traceable)
            self.assertEqual(reopened_registry.reports['r1'].value, Decimal('15'))

    def test_missing_input_version_is_not_traceable(self):
        registry = ReportRegistry(self.store)
        registry.publish('r1', 'v0', 29)

        empty_store = ArchiveStore()
        other_registry = ReportRegistry(empty_store)

        for report_id, report in registry.reports.items():
            other_registry.reports[report_id] = report

        trace = other_registry.reopen('r1')

        self.assertFalse(trace.traceable)
        self.assertIn('no longer available', trace.note)


class TestPlainTableProvenance(unittest.TestCase):
    def test_default_sources_use_row_positions(self):
        rows = [(Decimal('0'),)] * 28 + [(Decimal('10'),)] + [(Decimal('20'),)] * 71
        table = Table(rows, ['x'], [Number()])

        result = percentile_report_for_table(table, 'x', 29)

        self.assertEqual(result.total_valid, 100)
        self.assertEqual(result.mode, 'midpoint')
        self.assertEqual(result.value, Decimal('15'))
        self.assertEqual(result.origins, (Origin('table', 29, None), Origin('table', 30, None)))

    def test_explicit_sources_are_preserved(self):
        rows = [(Decimal('0'),)] * 28 + [(Decimal('10'),)] + [(Decimal('20'),)] * 71
        table = Table(rows, ['x'], [Number()])
        sources = [Origin('A', index + 1, 'r0') for index in range(100)]

        result = percentile_report_for_table(table, 'x', 29, sources=sources)

        self.assertEqual(result.origins, (Origin('A', 29, 'r0'), Origin('A', 30, 'r0')))

    def test_equal_values_order_by_source_then_index(self):
        rows = [(Decimal('5'),)] * 4
        table = Table(rows, ['x'], [Number()])
        # Rows arrive in an arbitrary order; provenance must still sort ties.
        sources = [
            Origin('B', 2, 'r0'),
            Origin('A', 2, 'r0'),
            Origin('B', 1, 'r0'),
            Origin('A', 1, 'r0'),
        ]

        result = Percentiles('x').run_with_sources(table, sources)

        self.assertEqual(
            result[50].origins,
            (Origin('A', 2, 'r0'), Origin('B', 1, 'r0')),
        )

    def test_null_readings_excluded_but_indexed(self):
        rows = (
            [(Decimal('0'),)] * 26
            + [(None,)]
            + [(Decimal('10'),)]
            + [(Decimal('20'),)] * 72
        )
        table = Table(rows, ['x'], [Number()])

        result = percentile_report_for_table(table, 'x', 29)

        self.assertEqual(result.total_valid, 99)
        self.assertEqual(result.mode, 'single')
        self.assertEqual(result.value, Decimal('20'))


if __name__ == '__main__':
    unittest.main()
