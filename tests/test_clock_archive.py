"""DB-free tests for clock-archive attestation across two devices.

No ClickHouse server is involved: readings are constructed from the source
evidence (raw tick, precision, timezone basis, correlation/original ids) that
the provenance entry point produces. They drive the same reconciliation rules
a real handoff would.
"""

from datetime import datetime
from unittest import TestCase

from clickhouse_driver.clockarchive import (
    ClockArchiveAttestor,
    ClockReading,
    ColumnDefinitionErratum,
    display_text,
    normalize_tick,
)
from clickhouse_driver.clockarchive.attestation import (
    MATCH,
    MISMATCH,
    NULL_READING,
    PENDING,
    UNPAIRED,
    has_exact_repr,
    in_display_window,
)


TICK_0030Z_MS = 1729989000000
TICK_0130Z_MS = 1729992600000
TICK_0030Z_US = TICK_0030Z_MS * 1000
TICK_0130Z_US = TICK_0130Z_MS * 1000

BERLIN = 'Europe/Berlin'


def reading(block_id, row_index, device, correlation_id, original_id, tick,
            scale, tz_name, wall_text, is_null=False):
    display = (
        datetime.strptime(wall_text, '%Y-%m-%d %H:%M:%S')
        if wall_text else None
    )
    return ClockReading(
        block_id=block_id, row_index=row_index, device=device,
        correlation_id=correlation_id, original_id=original_id,
        tick=tick, scale=scale, tz_name=tz_name, display=display,
        is_null=is_null,
    )


class NormalizeTestCase(TestCase):
    def test_fold_microseconds_to_milliseconds(self):
        self.assertEqual(
            normalize_tick(TICK_0030Z_US, 6, 3), TICK_0030Z_MS
        )

    def test_fold_reports_loss_of_precision(self):
        # 1234 us truncated to ms loses the 34 us tail.
        self.assertTrue(has_exact_repr(1234000, 6, 3))
        self.assertFalse(has_exact_repr(1234, 6, 3))

    def test_refuses_finer_common_scale(self):
        with self.assertRaises(ValueError):
            normalize_tick(1, 3, 6)

    def test_display_text_respects_scale(self):
        value = datetime(2024, 10, 27, 2, 30, 0, 125000)
        self.assertEqual(
            display_text(value, 3), '2024-10-27 02:30:00.125'
        )
        self.assertEqual(
            display_text(value, 0), '2024-10-27 02:30:00'
        )
        self.assertIsNone(display_text(None, 3))


class DisplayWindowTestCase(TestCase):
    def _reading(self, wall_text):
        return reading('A1', 0, 'A', 'X', 'a', 1, 3, BERLIN, wall_text)

    def test_start_inclusive_end_exclusive_and_ambiguous_hour(self):
        start = datetime(2024, 10, 27, 2, 0)
        end = datetime(2024, 10, 27, 3, 0)

        # The two distinct instants both render 02:30 during the fallback.
        first = self._reading('2024-10-27 02:30:00')
        second = self._reading('2024-10-27 02:30:00')
        at_start = self._reading('2024-10-27 02:00:00')
        at_end = self._reading('2024-10-27 03:00:00')

        self.assertTrue(in_display_window(first, start, end))
        self.assertTrue(in_display_window(second, start, end))
        self.assertTrue(in_display_window(at_start, start, end))
        # End is exclusive.
        self.assertFalse(in_display_window(at_end, start, end))

    def test_null_display_never_in_window(self):
        null_reading = reading(
            'A1', 0, 'A', 'X', 'a', 0, 3, BERLIN, None, is_null=True
        )
        self.assertFalse(
            in_display_window(
                null_reading,
                datetime(1970, 1, 1), datetime(2100, 1, 1),
            )
        )


class TwoDeviceAttestationTestCase(TestCase):
    def _build_archive(self, b_scale=6, b_tz='UTC'):
        attestor = ClockArchiveAttestor()
        # Device A: millisecond column, Berlin local display.
        attestor.add_block('A1', [
            reading('A1', 0, 'A', 'PHYS-1', 'A-1', TICK_0030Z_MS, 3,
                    BERLIN, '2024-10-27 02:30:00'),
            reading('A1', 1, 'A', 'PHYS-1', 'A-2', TICK_0130Z_MS, 3,
                    BERLIN, '2024-10-27 02:30:00'),
        ])
        # Device B: same correlation id in UTC microseconds.
        attestor.add_block('B1', [
            reading('B1', 0, 'B', 'PHYS-1', 'B-1', TICK_0030Z_US, b_scale,
                    b_tz, '2024-10-27 00:30:00'),
            reading('B1', 1, 'B', 'PHYS-1', 'B-2', TICK_0130Z_US, b_scale,
                    b_tz, '2024-10-27 01:30:00'),
        ])
        return attestor

    def test_pair_on_correlation_and_exact_normalized_instant(self):
        attestor = self._build_archive()
        version = attestor.attest()

        statuses = version.statuses()
        for original_id in ('A-1', 'A-2', 'B-1', 'B-2'):
            device = original_id[0]
            self.assertEqual(
                statuses[('PHYS-1', device, original_id)], MATCH
            )

        # The fold landed on the millisecond granularity device A uses.
        verdict = version.verdicts[('PHYS-1', 'A', 'A-1')]
        self.assertEqual(verdict.common_scale, 3)
        self.assertEqual(verdict.normalized_tick, TICK_0030Z_MS)
        self.assertEqual(verdict.peer_original_ids, ('B-1',))

    def test_each_device_arrives_monotonic_by_original_tick(self):
        attestor = self._build_archive()
        version = attestor.attest()

        self.assertEqual(
            version.order_by_device['A'],
            (('A-1', TICK_0030Z_MS), ('A-2', TICK_0130Z_MS)),
        )
        self.assertEqual(
            version.order_by_device['B'],
            (('B-1', TICK_0030Z_US), ('B-2', TICK_0130Z_US)),
        )
        self.assertEqual(version.violations, ())

    def test_scale_mismatch_marks_mismatch_until_corrected(self):
        # B's archive is mis-declared as milliseconds though it stores
        # microseconds: the fold can no longer find the exact instant.
        attestor = self._build_archive(b_scale=3)
        version = attestor.attest()

        self.assertTrue(
            all(status == MISMATCH for status in version.statuses().values())
        )

    def test_same_tick_distinct_original_ids_are_separate_verdicts(self):
        attestor = ClockArchiveAttestor()
        attestor.add_block('A1', [
            reading('A1', 0, 'A', 'DUP', 'A-a', 5000, 3, 'UTC',
                    '1970-01-01 00:00:05'),
            reading('A1', 1, 'A', 'DUP', 'A-b', 5000, 3, 'UTC',
                    '1970-01-01 00:00:05'),
        ])
        attestor.add_block('B1', [
            reading('B1', 0, 'B', 'DUP', 'B-x', 5000000, 6, 'UTC',
                    '1970-01-01 00:00:05'),
        ])
        version = attestor.attest()

        # Two A originals keep independent keys; they are not merged.
        self.assertEqual(
            version.statuses()[('DUP', 'A', 'A-a')], MATCH
        )
        self.assertEqual(
            version.statuses()[('DUP', 'A', 'A-b')], MATCH
        )
        b_verdict = version.verdicts[('DUP', 'B', 'B-x')]
        self.assertEqual(
            set(b_verdict.peer_original_ids), {'A-a', 'A-b'}
        )

    def test_missing_timezone_evidence_is_pending(self):
        attestor = ClockArchiveAttestor()
        attestor.add_block('A1', [
            reading('A1', 0, 'A', 'P', 'A-1', 5000, 3, None,
                    '1970-01-01 00:00:05'),
        ])
        attestor.add_block('B1', [
            reading('B1', 0, 'B', 'P', 'B-1', 5000000, 6, 'UTC',
                    '1970-01-01 00:00:05'),
        ])
        version = attestor.attest()

        self.assertEqual(
            version.statuses()[('P', 'A', 'A-1')], PENDING
        )
        # The evidenced side also waits rather than asserting a mismatch.
        self.assertEqual(
            version.statuses()[('P', 'B', 'B-1')], PENDING
        )

    def test_unpaired_correlation_id(self):
        attestor = ClockArchiveAttestor()
        attestor.add_block('A1', [
            reading('A1', 0, 'A', 'SOLO', 'A-1', 5, 0, 'UTC',
                    '1970-01-01 00:00:05'),
        ])
        version = attestor.attest()
        self.assertEqual(
            version.statuses()[('SOLO', 'A', 'A-1')], UNPAIRED
        )

    def test_monotonic_violation_is_reported(self):
        attestor = ClockArchiveAttestor()
        attestor.add_block('A1', [
            reading('A1', 0, 'A', 'Q', 'A-1', 20, 0, 'UTC',
                    '1970-01-01 00:00:20'),
            reading('A1', 1, 'A', 'Q', 'A-2', 10, 0, 'UTC',
                    '1970-01-01 00:00:10'),
        ])
        version = attestor.attest()
        self.assertEqual(len(version.violations), 1)
        violation = version.violations[0]
        self.assertEqual(violation.device, 'A')
        self.assertEqual((violation.first, violation.second),
                         ('A-1', 'A-2'))


class NullVersusZeroTickTestCase(TestCase):
    def test_null_and_genuine_zero_follow_separate_block_rules(self):
        attestor = ClockArchiveAttestor()
        # First block: a real NULL (slot 0) beside a genuine tick-0 row.
        attestor.add_block('N1', [
            reading('N1', 0, 'A', 'N', 'A-null', 0, 3, BERLIN,
                    None, is_null=True),
            reading('N1', 1, 'A', 'N', 'A-zero', 0, 3, BERLIN,
                    '1970-01-01 01:00:00'),
        ])
        # Second block, same correlation id from device B: one tick-0 row.
        attestor.add_block('N2', [
            reading('N2', 0, 'B', 'N', 'B-zero', 0, 6, 'UTC',
                    '1970-01-01 00:00:00'),
        ])
        version = attestor.attest()
        statuses = version.statuses()

        self.assertEqual(statuses[('N', 'A', 'A-null')], NULL_READING)
        # The genuine tick-0 rows still pair exactly at common scale 3.
        self.assertEqual(statuses[('N', 'A', 'A-zero')], MATCH)
        self.assertEqual(statuses[('N', 'B', 'B-zero')], MATCH)

        null_verdict = version.verdicts[('N', 'A', 'A-null')]
        self.assertIsNone(null_verdict.normalized_tick)


class ErratumTestCase(TestCase):
    def _build(self):
        attestor = ClockArchiveAttestor()
        attestor.add_block('A1', [
            reading('A1', 0, 'A', 'PHYS-1', 'A-1', TICK_0030Z_MS, 3,
                    BERLIN, '2024-10-27 02:30:00'),
            reading('A1', 1, 'A', 'PHYS-1', 'A-2', TICK_0130Z_MS, 3,
                    BERLIN, '2024-10-27 02:30:00'),
        ])
        # B arrives without a trustworthy timezone basis, so it cannot be
        # attested yet.
        attestor.add_block('B1', [
            reading('B1', 0, 'B', 'PHYS-1', 'B-1', TICK_0030Z_US, 6,
                    None, '2024-10-27 00:30:00'),
            reading('B1', 1, 'B', 'PHYS-1', 'B-2', TICK_0130Z_US, 6,
                    None, '2024-10-27 01:30:00'),
        ])
        return attestor

    def test_erratum_reopens_version_without_rewriting_history(self):
        attestor = self._build()
        first = attestor.attest()
        self.assertEqual(first.number, 1)
        self.assertTrue(
            all(status == PENDING
                for status in first.statuses().values())
        )
        # Without evidence B contributes no ordered tick.
        self.assertEqual(
            first.order_by_device['B'],
            (('B-1', None), ('B-2', None)),
        )

        attestor.apply_erratum(
            ColumnDefinitionErratum(
                'E1', 'B1', corrected_scale=6,
                corrected_tz_name='UTC', note='restore UTC basis',
            )
        )
        second = attestor.attest()
        self.assertEqual(second.number, 2)

        # Only the corrected block is reprocessed; A's archive is untouched.
        self.assertEqual(second.reprocessed_block_ids, frozenset({'B1'}))

        # The issued version is immutable and keeps its old verdicts.
        self.assertTrue(
            all(status == PENDING
                for status in first.statuses().values())
        )
        self.assertEqual(first.number, 1)

        # New version attests the exact normalized instants and ordering.
        self.assertTrue(
            all(status == MATCH
                for status in second.statuses().values())
        )
        self.assertEqual(
            second.order_by_device['B'],
            (('B-1', TICK_0030Z_US), ('B-2', TICK_0130Z_US)),
        )

    def test_diff_reports_changed_pairings_order_and_scope(self):
        attestor = self._build()
        attestor.attest()
        attestor.apply_erratum(
            ColumnDefinitionErratum('E1', 'B1', 6, 'UTC')
        )
        attestor.attest()

        diff = attestor.diff_versions(1, 2)
        changed = {key: (before, after)
                   for key, before, after in diff['changed_pairings']}

        for key in (
            ('PHYS-1', 'A', 'A-1'),
            ('PHYS-1', 'A', 'A-2'),
            ('PHYS-1', 'B', 'B-1'),
            ('PHYS-1', 'B', 'B-2'),
        ):
            self.assertEqual(changed[key], (PENDING, MATCH))

        self.assertIn('B', diff['changed_order'])
        self.assertEqual(diff['new_errata'], ('E1',))
        self.assertEqual(
            diff['reprocessed_block_ids'], frozenset({'B1'})
        )

    def test_duplicate_erratum_id_rejected(self):
        attestor = self._build()
        erratum = ColumnDefinitionErratum('E1', 'B1', 6, 'UTC')
        attestor.apply_erratum(erratum)
        with self.assertRaises(ValueError):
            attestor.apply_erratum(
                ColumnDefinitionErratum('E1', 'B1', 6, 'UTC')
            )

    def test_erratum_unknown_block_rejected(self):
        attestor = self._build()
        with self.assertRaises(KeyError):
            attestor.apply_erratum(
                ColumnDefinitionErratum('E2', 'GHOST', 6, 'UTC')
            )

    def test_window_filters_before_attestation(self):
        attestor = self._build()
        attestor.apply_erratum(
            ColumnDefinitionErratum('E1', 'B1', 6, 'UTC')
        )
        window = (
            datetime(2024, 10, 27, 2, 0),
            datetime(2024, 10, 27, 3, 0),
        )
        version = attestor.attest(window=window)

        # Both ambiguous 02:30 readings on A are in scope; B's 00:30/01:30
        # UTC displays are outside the local window.
        self.assertIn(('PHYS-1', 'A', 'A-1'), version.verdicts)
        self.assertIn(('PHYS-1', 'A', 'A-2'), version.verdicts)
        self.assertNotIn(('PHYS-1', 'B', 'B-1'), version.verdicts)
        for verdict in version.verdicts.values():
            if verdict.device == 'A':
                self.assertEqual(verdict.status, UNPAIRED)
