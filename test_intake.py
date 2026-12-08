# -*- coding: utf-8 -*-
"""Tests for exact EDN decimals and the auditable intake ledger."""

import decimal
import os
import shutil
import tempfile
import threading
import unittest

from edn_format import loads, dumps
from edn_format.intake import (
    ConflictError,
    decode_record,
    DecimalSlot,
    Dispatch,
    ExactDecimalMap,
    Ledger,
    RecordError,
    decimal_key,
)


LONG_M = '1.' + '1234567890' * 2000 + 'M'


class ExactDecimalReadingTest(unittest.TestCase):
    def test_m_literal_keeps_every_digit(self):
        value = loads(LONG_M)
        self.assertEqual(20001, len(value.as_tuple().digits))
        self.assertEqual(decimal.Decimal(LONG_M[:-1]), value)
        self.assertEqual(LONG_M, dumps(value))

    def test_trailing_zeros_and_signed_zero_survive_dump(self):
        for literal in ('1.00M', '1.2300M', '0.00M', '-0.00M', '1E+3M'):
            expected = decimal.Decimal(literal[:-1])
            value = loads(literal)
            self.assertEqual(expected.as_tuple(), value.as_tuple(), literal)
            self.assertEqual(literal, dumps(value))
            self.assertEqual(
                expected.as_tuple(), loads(dumps(value)).as_tuple(), literal)

    def test_reading_is_independent_of_caller_context(self):
        literal = '1.' + '9' * 80 + 'M'
        for precision in (1, 4, 28, 10000):
            context = decimal.Context(prec=precision)
            state = decimal.localcontext(context)
            state.__enter__()
            try:
                value = loads(literal)
                self.assertEqual(decimal.Decimal(literal[:-1]), value)
                self.assertFalse(context.flags[decimal.Rounded], precision)
                self.assertFalse(context.flags[decimal.Inexact], precision)
            finally:
                state.__exit__(None, None, None)

    def test_reading_does_not_touch_the_shared_context(self):
        before = decimal.getcontext()
        loads(LONG_M)
        self.assertEqual(before, decimal.getcontext())

    def test_plain_float_unchanged(self):
        self.assertEqual(32.23, loads('32.23'))
        self.assertEqual('32.23', dumps(loads('32.23')))

    def test_exact_decimal_map_keeps_scale_distinct(self):
        values = ExactDecimalMap()
        values[loads('1.0M')] = 'a'
        values[loads('1.00M')] = 'b'
        values[loads('1E+0M')] = 'c'
        self.assertEqual(3, len(values))
        self.assertEqual('a', values[loads('1.0M')])
        self.assertEqual('b', values[loads('1.00M')])
        self.assertEqual('c', values[loads('1E+0M')])

    def test_negative_zero_is_distinct_from_zero(self):
        self.assertNotEqual(decimal_key(loads('0.0M')),
                            decimal_key(loads('-0.0M')))


class SlotTest(unittest.TestCase):
    def test_slots_report_their_own_settings(self):
        a = DecimalSlot('A', precision=9, rounding=decimal.ROUND_HALF_UP)
        b = DecimalSlot('B', precision=3, rounding=decimal.ROUND_DOWN)
        self.assertEqual(9, a.precision)
        self.assertEqual(3, b.precision)
        self.assertEqual(decimal.ROUND_HALF_UP, a.rounding)
        self.assertEqual(decimal.ROUND_DOWN, b.rounding)

    def test_clearing_keeps_witnessed_history(self):
        slot = DecimalSlot('A')
        slot.observe(['Rounded', 'Inexact'])
        slot.clear()
        self.assertEqual([], sorted(slot.flags))
        self.assertEqual(['Inexact', 'Rounded'], sorted(slot.replay))


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix='edn-intake-')

    def tearDown(self):
        shutil.rmtree(self.directory)

    def make(self, **kwargs):
        return Ledger(self.directory, ['A', 'B'],
                      sync=kwargs.pop('sync', False), **kwargs)

    def test_success_rejection_and_correction_are_auditable(self):
        ledger = self.make(sync=True)
        slots = {}

        def slot_for(letter):
            station = ledger.dispatch.station_for(letter)[0]
            if station not in slots:
                slots[station] = ledger.declare(station, precision=7)
            return slots[station]

        ok_plan = ledger.plan('ok', ['1.2300M'])
        bad_plan = ledger.plan('bad', ['[1 2'])
        fixed_plan = ledger.plan('fixed', ['1.00M'])
        for letter in ('ok', 'bad', 'fixed'):
            slot_for(letter)
            ledger.read(letter, slot_for(letter))
            ledger.receipt(letter, 'r-' + letter, slot_for(letter))
        ledger.issue('ok', 'r-ok', slot_for('ok'))

        # A receipt that arrives after the station was cleared still exists
        # in the journal and can still support a corrected signature.
        station = fixed_plan['station']
        ledger.clear(station)
        ledger.correct('fixed', 'r-fixed', slots[station],
                       loads('1.000M'))

        view = ledger.reconcile()
        self.assertTrue(view.ok, view.conflicts)
        self.assertEqual(loads('1.2300M'), view.values['ok'])
        self.assertEqual(loads('1.000M'), view.values['fixed'])
        self.assertFalse(view.issued['ok']['corrected'])
        self.assertTrue(view.issued['fixed']['corrected'])
        self.assertEqual('EOF Reached', view.rejections['bad']['reason'])
        self.assertIsInstance(view.rejections['bad']['position'], int)
        self.assertEqual('r-ok', view.issued['ok']['receipt'])
        provenance = ledger.provenance('ok')
        self.assertTrue(all(record['letter'] == 'ok' for record in provenance))
        self.assertEqual(1, sum(1 for record in provenance
                                if record['kind'] == 'accept'))

    def test_full_replay_equals_checkpoint_catch_up(self):
        ledger = self.make(sync=True)
        slots = {}
        for index in range(100):
            letter = 'b{}'.format(index)
            ledger.plan(letter, ['{}M'.format(index)])
            station = ledger.dispatch.station_for(letter)[0]
            if station not in slots:
                slots[station] = ledger.declare(station)
            ledger.read(letter, slots[station])
            ledger.receipt(letter, 'r' + letter, slots[station])
        path = os.path.join(self.directory, 'cp.bin')
        ledger.checkpoint(path)
        checkpoint = Ledger.load_checkpoint(path)

        ledger.plan('late', ['1.5000M'])
        station = ledger.dispatch.station_for('late')[0]
        if station not in slots:
            slots[station] = ledger.declare(station)
        ledger.read('late', slots[station])
        ledger.receipt('late', 'r-late', slots[station])

        full, full_stats = ledger.full_replay()
        tail, tail_stats = ledger.catch_up(checkpoint)
        self.assertEqual(full.fingerprint(), tail.fingerprint())
        self.assertIn('late', tail.values)
        self.assertEqual(tail.values['late'], full.values['late'])
        total = sum(1 for _ in open(os.path.join(self.directory, 'ledger.edn')))
        self.assertLessEqual(tail_stats['parse_calls'], 3)
        self.assertLessEqual(tail_stats['parse_calls'], total // 4)
        self.assertLessEqual(tail_stats['bytes_read'],
                             (os.path.getsize(
                                 os.path.join(self.directory, 'ledger.edn'))) // 4)

    def test_resume_after_kill_discards_torn_tail(self):
        ledger = self.make(sync=True)
        plan = ledger.plan('a', ['1.0M'])
        slot = ledger.declare(plan['station'])
        ledger.read('a', slot)
        path = os.path.join(self.directory, 'cp.bin')
        ledger.checkpoint(path)
        checkpoint = Ledger.load_checkpoint(path)
        ledger.close()
        with open(os.path.join(self.directory, 'ledger.edn'), 'ab') as handle:
            handle.write(b'{"kind": "accept", "letter": "TORN"')
        resumed = Ledger(self.directory, ['A', 'B'], checkpoint=checkpoint,
                         sync=True)
        view = resumed.reconcile()
        self.assertNotIn('TORN', view.values)
        with open(os.path.join(self.directory, 'ledger.edn')) as handle:
            records = [line for line in handle if line.strip()]
        self.assertEqual(2, len(records))
        self.assertEqual(['state', 'accept'],
                         [decode_record(record)['kind'] for record in records])
        resumed.close()

    def test_resume_can_continue_reading_same_letter(self):
        ledger = self.make(sync=True)
        plan = ledger.plan('a', ['1.00M'])
        slot = ledger.declare(plan['station'])
        ledger.read('a', slot)
        path = os.path.join(self.directory, 'cp.bin')
        ledger.checkpoint(path)
        ledger.close()
        resumed = Ledger.resume(self.directory, ['A', 'B'], path)
        outcome = resumed.read('a', resumed.slot(plan['station']))
        self.assertEqual('accepted', outcome['status'])
        self.assertEqual(loads('1.00M'), resumed.reconcile().values['a'])
        resumed.close()

    def test_signature_requires_a_read_and_its_receipt(self):
        ledger = self.make()
        plan = ledger.plan('a', ['1.0M'])
        slot = ledger.declare(plan['station'])
        with self.assertRaises(RecordError):
            ledger.issue('a', 'r1', slot)
        ledger.read('a', slot)
        with self.assertRaises(RecordError):
            ledger.issue('a', 'r1', slot)
        ledger.receipt('a', 'r1', slot)
        ledger.issue('a', 'r1', slot)
        view = ledger.reconcile()
        self.assertTrue(view.ok, view.conflicts)
        self.assertEqual(loads('1.0M'), view.values['a'])

    def test_issue_and_correction_reject_other_station(self):
        ledger = self.make()
        plan = ledger.plan('a', ['1.0M'])
        station = plan['station']
        other = 'B' if station == 'A' else 'A'
        slot = ledger.declare(station)
        other_slot = ledger.declare(other)
        ledger.read('a', slot)
        ledger.receipt('a', 'r1', slot)
        with self.assertRaises(Exception):
            ledger.issue('a', 'r1', other_slot)
        with self.assertRaises(Exception):
            ledger.correct('a', 'r1', other_slot, loads('2M'))

    def test_dispatch_is_deterministic_and_single_station(self):
        first = Dispatch(['A', 'B']).plan('letter', ['1M', '2M'])
        second = Dispatch(['B', 'A']).plan('letter', ['1M', '2M'])
        self.assertEqual(first, second)
        self.assertIn(first['original-digest'], first['original-trail'])
        self.assertEqual(2, len(first['original-trail']))

    def test_conflicting_signatures_are_withheld(self):
        ledger = self.make(sync=True)
        ledger.plan('a', ['1.0M'])
        slot = ledger.declare(ledger.dispatch.station_for('a')[0])
        ledger.read('a', slot)
        ledger.receipt('a', 'r1', slot)
        ledger.issue('a', 'r1', slot)
        ledger.receipt('a', 'r2', slot)
        ledger._append({
            'kind': 'signature',
            'letter': 'a',
            'station': slot.station,
            'receipt': 'r2',
            'value': loads('2M'),
            'slot': slot.snapshot(),
        })
        view = ledger.reconcile()
        self.assertIn('a', view.conflicts)
        self.assertNotIn('a', view.values)
        with self.assertRaises(ConflictError):
            view.publish()
        self.assertEqual(['a'], view.publish(strict=False) and
                         sorted(view.conflicts))

    def test_wrong_station_and_unknown_letter_are_refused(self):
        ledger = self.make()
        ledger.plan('a', ['1M'])
        station = ledger.dispatch.station_for('a')[0]
        other = 'B' if station == 'A' else 'A'
        with self.assertRaises(Exception):
            ledger.read('a', ledger.declare(other))
        with self.assertRaises(RecordError):
            ledger.issue('x', 'r', ledger.declare(station))

    def test_parallel_reads_converge(self):
        ledger = self.make(sync=True)
        for index in range(200):
            ledger.plan('p{}'.format(index), ['{}M'.format(index)])
        slots = {}
        for station in ledger.stations:
            slots[station] = ledger.declare(station)

        def worker(start):
            for index in range(start, 200, 4):
                letter = 'p{}'.format(index)
                slot = slots[ledger.dispatch.station_for(letter)[0]]
                ledger.read(letter, slot)
                ledger.receipt(letter, 'r' + letter, slot)

        threads = [threading.Thread(target=worker, args=(start,))
                   for start in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        view = ledger.reconcile()
        self.assertEqual(200, len(view.values))
        self.assertEqual(
            [loads('{}M'.format(index)) for index in range(200)],
            [view.values['p{}'.format(index)] for index in range(200)])
        full, _ = ledger.full_replay()
        self.assertEqual(view.fingerprint(), full.fingerprint())


if __name__ == '__main__':
    unittest.main()
