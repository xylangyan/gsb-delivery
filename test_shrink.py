#!/usr/bin/env python3
"""Tests for size constrained VCD short roll deliveries and look-back tickets."""

import hashlib
import json
import os
import resource
import sys
import tempfile
import time
import unittest

from vcdvcd import VCDVCD
from vcdvcd.shrink import (
    ShrinkError,
    index_vcd,
    load_work_order,
    pack,
    solve,
    verify_delivery,
    write_delivery,
    conflict_report,
)

SCENARIO_A_VCD = '''$timescale 1ns $end
$scope module tb $end
$var reg 1 ! Q $end
$var reg 1 " S $end
$var wire 1 ! Qalias $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
0"
$end
#10
1!
1"
0!
#11
#12
'''


def write_file(directory, name, content):
    path = os.path.join(directory, name)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(content)
    return path


def order(directory, name, payload):
    return write_file(directory, name, json.dumps(payload))


def source_bytes(path, start, end):
    with open(path, 'rb') as handle:
        handle.seek(start)
        return handle.read(end - start)


class ScenarioATest(unittest.TestCase):
    """Q=0,S=0 initially; at t10 A:Q=1, B:S=1, C:Q=0, each package cost 2."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name
        self.source = write_file(
            self.directory, 'scenario_a.vcd', SCENARIO_A_VCD)
        self.costs = {1: 2, 2: 2, 3: 2}

    def tearDown(self):
        self.tmp.cleanup()

    def _work_order(self, name, capacity, time_assertions=None,
                    event_assertions=None):
        return order(self.directory, name + '.json', {
            'name': name,
            'capacity': capacity,
            'costs': self.costs,
            'independent_times': [11, 12],
            'time_assertions': time_assertions or [],
            'event_assertions': event_assertions or [],
        })

    def _index(self, work_order_path):
        return index_vcd(self.source, load_work_order(work_order_path))

    def test_occurrence_numbering_and_byte_boundaries(self):
        work_order_path = self._work_order(
            'all', 100,
            time_assertions=[
                {'signal': 'tb.Q', 'time': 11, 'expect': '0'}],
            event_assertions=[
                {'occurrence': 2, 'bypass_signal': 'tb.Q', 'expect': '1'}])
        index = self._index(work_order_path)
        self.assertEqual(index.total_packages, 3)
        self.assertEqual(
            [record.occ for record in index.records], [1, 2, 3])
        self.assertEqual(
            [record.value for record in index.records], ['1', '1', '0'])
        expected_tokens = [b'1!', b'1"', b'0!']
        for record, token in zip(index.records, expected_tokens):
            self.assertEqual(
                source_bytes(self.source, record.start, record.end), token)
            self.assertEqual(record.cost, 2)

    def test_individual_orders_feasible_at_capacity_four(self):
        time_order = self._work_order(
            'time_only', 4,
            time_assertions=[
                {'signal': 'tb.Q', 'time': 11, 'expect': '0'}])
        index = self._index(time_order)
        plan = solve(index, load_work_order(time_order))
        self.assertTrue(plan['feasible'])
        # Opening initialisation already holds Q=0, so the strict minimum
        # needs no package; this is why the order passes alone yet changes
        # once the event order (which forces Q=1) shares the same roll.
        self.assertEqual(
            [record.occ for record in plan['retained']], [])
        self.assertEqual(plan['required_cost'], 0)

        event_order = self._work_order(
            'event_only', 4,
            event_assertions=[
                {'occurrence': 2, 'bypass_signal': 'tb.Q', 'expect': '1'}])
        index = self._index(event_order)
        plan = solve(index, load_work_order(event_order))
        self.assertTrue(plan['feasible'])
        self.assertEqual(
            sorted(record.occ for record in plan['retained']), [1, 2])
        self.assertEqual(plan['required_cost'], 4)

    def test_combined_order_infeasible_at_four_feasible_at_six(self):
        combined = self._work_order(
            'combined', 4,
            time_assertions=[
                {'signal': 'tb.Q', 'time': 11, 'expect': '0'}],
            event_assertions=[
                {'occurrence': 2, 'bypass_signal': 'tb.Q', 'expect': '1'}])
        work_order = load_work_order(combined)
        index = index_vcd(self.source, work_order)
        plan = solve(index, work_order)
        self.assertFalse(plan['feasible'])
        self.assertEqual(plan['required_cost'], 6)
        self.assertEqual(plan['shortfall'], 2)
        report = conflict_report(index, work_order, plan)
        self.assertEqual(report['reason'], 'capacity_exceeded')
        self.assertEqual(
            sorted(report['conflicting_occurrences']), [1, 2, 3])

        work_order.capacity = 6
        plan = solve(index, work_order)
        self.assertTrue(plan['feasible'])
        delivery, _ = pack(
            self.source, combined, os.path.join(self.directory, 'out4'))
        self.assertIsNone(delivery)

    def test_combined_capacity_six_delivers_and_offline_verifies(self):
        combined = self._work_order(
            'combined6', 6,
            time_assertions=[
                {'signal': 'tb.Q', 'time': 11, 'expect': '0'}],
            event_assertions=[
                {'occurrence': 2, 'bypass_signal': 'tb.Q', 'expect': '1'}])
        out_dir = os.path.join(self.directory, 'out6')
        (short_path, ticket_path, ticket), plan = pack(
            self.source, combined, out_dir)
        self.assertEqual(ticket['retained_cost'], 6)
        self.assertEqual(
            sorted(entry['occurrence']
                   for entry in ticket['retained_packages']), [1, 2, 3])

        with open(short_path, encoding='utf-8') as handle:
            short_text = handle.read()
        for stamp in ('#10', '#11', '#12'):
            self.assertIn(stamp, short_text)
        for entry in ticket['retained_packages']:
            token = source_bytes(
                self.source, entry['source_start'], entry['source_end'])
            self.assertEqual(len(token), entry['source_bytes'])
            self.assertIn(token.decode('ascii'), short_text)

        result = verify_delivery(short_path, ticket_path)
        self.assertTrue(result['ok'], result['checks'])
        assertion_checks = [
            item for item in result['checks']
            if item['check'].startswith(('time_assertion', 'event_assertion'))]
        self.assertEqual(len(assertion_checks), 2)
        self.assertTrue(all(item['ok'] for item in assertion_checks))

        short_vcd = VCDVCD(short_path)
        self.assertEqual(short_vcd['tb.Q'][11], '0')
        self.assertEqual(short_vcd['tb.S'][12], '1')

    def test_alias_resolves_to_same_signal(self):
        work_order_path = self._work_order(
            'alias', 4,
            time_assertions=[
                {'signal': 'tb.Qalias', 'time': 11, 'expect': '0'}])
        index = self._index(work_order_path)
        self.assertEqual(
            index.references_to_ids['tb.Q'],
            index.references_to_ids['tb.Qalias'])
        plan = solve(index, load_work_order(work_order_path))
        self.assertTrue(plan['feasible'])
        out_dir = os.path.join(self.directory, 'alias_out')
        (short_path, ticket_path, ticket), _ = pack(
            self.source, work_order_path, out_dir)
        self.assertEqual(ticket['aliases']['!'], ['tb.Q', 'tb.Qalias'])
        self.assertTrue(verify_delivery(short_path, ticket_path)['ok'])


class DuplicateOccurrenceTest(unittest.TestCase):
    """Two identical S=1 packages at t10; only the second occurrence is named."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name
        self.source = write_file(self.directory, 'dup.vcd', '''$timescale 1ns $end
$scope module tb $end
$var reg 1 ! Q $end
$var reg 1 " S $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
0"
$end
#10
1"
1"
#11
''')

    def tearDown(self):
        self.tmp.cleanup()

    def test_second_occurrence_is_distinguished(self):
        work_order_path = order(self.directory, 'dup.json', {
            'name': 'dup',
            'capacity': 4,
            'costs': {1: 2, 2: 2},
            'independent_times': [11],
            'time_assertions': [
                {'signal': 'tb.Q', 'time': 11, 'expect': '0'}],
            'event_assertions': [
                {'occurrence': 2, 'bypass_signal': 'tb.Q', 'expect': '0'}],
        })
        work_order = load_work_order(work_order_path)
        index = index_vcd(self.source, work_order)
        self.assertEqual(index.total_packages, 2)
        self.assertEqual(
            [record.occ for record in index.by_id['"']], [2])
        plan = solve(index, work_order)
        self.assertTrue(plan['feasible'])
        out_dir = os.path.join(self.directory, 'out')
        (short_path, ticket_path, ticket), _ = pack(
            self.source, work_order_path, out_dir)

        retained = ticket['retained_packages']
        self.assertEqual(len(retained), 1)
        self.assertEqual(retained[0]['occurrence'], 2)
        self.assertEqual(
            source_bytes(
                self.source,
                retained[0]['source_start'],
                retained[0]['source_end']),
            b'1"')

        with open(short_path, encoding='utf-8') as handle:
            short_text = handle.read()
        self.assertEqual(short_text.count('1"'), 1)
        self.assertIn('occ=2', short_text)
        self.assertNotIn('occ=1', short_text)

        result = verify_delivery(short_path, ticket_path)
        self.assertTrue(result['ok'], result['checks'])
        short_vcd = VCDVCD(short_path)
        self.assertEqual(short_vcd['tb.Q'][11], '0')
        self.assertEqual(short_vcd['tb.S'][11], '1')


class InitialisationSemanticsTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name
        self.source = write_file(self.directory, 'init.vcd', '''$timescale 1ns $end
$scope module tb $end
$var reg 1 ! assigned $end
$var reg 1 " unassigned $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
x!
$end
#5
1!
''')

    def tearDown(self):
        self.tmp.cleanup()

    def test_unassigned_differs_from_opening_initialisation(self):
        work_order_path = order(self.directory, 'init.json', {
            'name': 'init',
            'capacity': 10,
            'time_assertions': [
                {'signal': 'tb.assigned', 'time': 3, 'expect': 'x'},
                {'signal': 'tb.unassigned', 'time': 3, 'expect': None},
            ],
        })
        work_order = load_work_order(work_order_path)
        index = index_vcd(self.source, work_order)
        self.assertEqual(index.init_values, {'!': 'x'})
        self.assertIn('"', index.unassigned)
        plan = solve(index, work_order)
        self.assertTrue(plan['feasible'])
        out_dir = os.path.join(self.directory, 'out')
        (short_path, ticket_path, ticket), _ = pack(
            self.source, work_order_path, out_dir)
        self.assertEqual(ticket['initial_values'], {'!': 'x'})
        self.assertEqual(ticket['unassigned_identifiers'], ['"'])
        result = verify_delivery(short_path, ticket_path)
        self.assertTrue(result['ok'], result['checks'])


class MinimumCostSelectionTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_cheaper_same_value_predecessor_beats_newest(self):
        source = write_file(self.directory, 'cheap.vcd', '''$timescale 1ns $end
$scope module tb $end
$var reg 1 ! Q $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
$end
#5
1!
#8
1!
#11
''')
        work_order_path = order(self.directory, 'cheap.json', {
            'name': 'cheap',
            'capacity': 10,
            'costs': {1: 1, 2: 5},
            'time_assertions': [
                {'signal': 'tb.Q', 'time': 9, 'expect': '1'}],
        })
        work_order = load_work_order(work_order_path)
        index = index_vcd(source, work_order)
        plan = solve(index, work_order)
        self.assertTrue(plan['feasible'])
        self.assertEqual(
            [record.occ for record in plan['retained']], [1])
        self.assertEqual(plan['required_cost'], 1)

    def test_equal_cost_tie_keeps_one_minimum_package(self):
        source = write_file(self.directory, 'tie.vcd', '''$timescale 1ns $end
$scope module tb $end
$var reg 1 ! Q $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
$end
#5
1!
#8
1!
#11
''')
        work_order_path = order(self.directory, 'tie.json', {
            'name': 'tie',
            'capacity': 10,
            'costs': {1: 3, 2: 3},
            'time_assertions': [
                {'signal': 'tb.Q', 'time': 9, 'expect': '1'}],
        })
        work_order = load_work_order(work_order_path)
        index = index_vcd(source, work_order)
        plan = solve(index, work_order)
        self.assertEqual(plan['required_cost'], 3)
        self.assertEqual(len(plan['retained']), 1)
        self.assertIn(plan['retained'][0].occ, (1, 2))


class VectorAndCrossSignalTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_vector_packages_and_independent_signal_costs(self):
        source = write_file(self.directory, 'vec.vcd', '''$timescale 1ns $end
$scope module tb $end
$var reg 2 ! bus $end
$var reg 1 " bit $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
b00 !
0"
$end
#5
b10 !
#6
1"
#7
b11 !
#10
''')
        work_order_path = order(self.directory, 'vec.json', {
            'name': 'vec',
            'capacity': 100,
            'costs': {1: 4, 2: 1, 3: 4},
            'time_assertions': [
                {'signal': 'tb.bus', 'time': 8, 'expect': '11'},
                {'signal': 'tb.bit', 'time': 8, 'expect': '1'}],
        })
        work_order = load_work_order(work_order_path)
        index = index_vcd(source, work_order)
        self.assertEqual(index.total_packages, 3)
        vector_record = next(
            record for record in index.records if record.identifier == '!')
        self.assertEqual(vector_record.value, '10')
        self.assertEqual(
            source_bytes(source, vector_record.start, vector_record.end),
            b'b10 !')

        plan = solve(index, work_order)
        self.assertTrue(plan['feasible'])
        retained = sorted(
            record.occ for record in plan['retained'])
        # bus needs its newest change (occ 3, value 11); bit needs occ 2.
        self.assertEqual(retained, [2, 3])
        self.assertEqual(plan['required_cost'], 5)

        out_dir = os.path.join(self.directory, 'out')
        (short_path, ticket_path, ticket), _ = pack(
            source, work_order_path, out_dir)
        self.assertTrue(verify_delivery(short_path, ticket_path)['ok'])
        short_vcd = VCDVCD(short_path)
        self.assertEqual(short_vcd['tb.bus'][8], '11')
        self.assertEqual(short_vcd['tb.bit'][8], '1')


class InfeasibleAndStabilityTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self.tmp.name
        self.source = write_file(self.directory, 'a.vcd', SCENARIO_A_VCD)

    def tearDown(self):
        self.tmp.cleanup()

    def test_original_mismatch_is_rejected(self):
        work_order_path = order(self.directory, 'wrong.json', {
            'name': 'wrong',
            'capacity': 10,
            'time_assertions': [
                {'signal': 'tb.Q', 'time': 11, 'expect': '1'}],
        })
        work_order = load_work_order(work_order_path)
        index = index_vcd(self.source, work_order)
        with self.assertRaises(ShrinkError):
            solve(index, work_order)

    def test_old_delivery_still_opens_after_a_new_work_order(self):
        first_order = order(self.directory, 'first.json', {
            'name': 'first',
            'capacity': 6,
            'costs': {1: 2, 2: 2, 3: 2},
            'event_assertions': [
                {'occurrence': 2, 'bypass_signal': 'tb.Q', 'expect': '1'}],
        })
        first_dir = os.path.join(self.directory, 'first_out')
        (first_short, first_ticket, _), _ = pack(
            self.source, first_order, first_dir)

        def digest(path):
            with open(path, 'rb') as handle:
                return hashlib.sha256(handle.read()).hexdigest()

        short_hash = digest(first_short)
        ticket_hash = digest(first_ticket)

        second_order = order(self.directory, 'second.json', {
            'name': 'second',
            'capacity': 4,
            'costs': {1: 2, 2: 2, 3: 2},
            'time_assertions': [
                {'signal': 'tb.Q', 'time': 11, 'expect': '0'}],
        })
        pack(self.source, second_order,
             os.path.join(self.directory, 'second_out'))

        self.assertEqual(digest(first_short), short_hash)
        self.assertEqual(digest(first_ticket), ticket_hash)
        self.assertTrue(
            verify_delivery(first_short, first_ticket)['ok'])


def _write_scale_vcd(path, span, change_count):
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('$timescale 1ns $end\n')
        handle.write('$scope module tb $end\n')
        for index in range(8):
            handle.write('$var reg 1 {} sig{} $end\n'.format(
                chr(33 + index), index))
        handle.write('$upscope $end\n$enddefinitions $end\n')
        handle.write('#0\n$dumpvars\n')
        for index in range(8):
            handle.write('0{}\n'.format(chr(33 + index)))
        handle.write('$end\n')
        step = max(1, span // change_count)
        for number in range(change_count):
            stamp = min(span, number * step)
            identifier = chr(33 + (number % 7))
            value = '1' if number % 2 == 0 else '0'
            handle.write('#{}\n{}{}\n'.format(stamp, value, identifier))
        handle.write('#{}\n'.format(span))


class ScaleTest(unittest.TestCase):
    CHANGE_COUNT = 300_000
    MEMORY_LIMIT = 128 * 1024 * 1024

    def _pack(self, source, work_order_path, out_dir):
        start = time.perf_counter()
        pack(source, work_order_path, out_dir)
        return time.perf_counter() - start

    def test_huge_empty_window_is_linear_and_bounded(self):
        dense = os.path.join(self.directory.name, 'dense.vcd')
        sparse = os.path.join(self.directory.name, 'sparse.vcd')
        _write_scale_vcd(dense, 1_000_000, self.CHANGE_COUNT)
        _write_scale_vcd(sparse, 100_000_000, self.CHANGE_COUNT)

        def work_order(path, name):
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump({
                    'name': name,
                    'capacity': 100,
                    'time_assertions': [
                        {'signal': 'tb.sig7', 'time': 50, 'expect': '0'}],
                    'event_assertions': [
                        {'occurrence': 1,
                         'bypass_signal': 'tb.sig7', 'expect': '0'},
                        {'occurrence': self.CHANGE_COUNT,
                         'bypass_signal': 'tb.sig7', 'expect': '0'}],
                }, handle)
            return path

        dense_order = work_order(
            os.path.join(self.directory.name, 'dense.json'), 'dense')
        sparse_order = work_order(
            os.path.join(self.directory.name, 'sparse.json'), 'sparse')

        dense_time = self._pack(
            dense, dense_order,
            os.path.join(self.directory.name, 'dense_out'))
        sparse_time = self._pack(
            sparse, sparse_order,
            os.path.join(self.directory.name, 'sparse_out'))
        self.assertLessEqual(
            sparse_time, dense_time * 2,
            'sparse={} dense={}'.format(sparse_time, dense_time))

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform.startswith('linux'):
            peak *= 1024
        self.assertLess(peak, self.MEMORY_LIMIT)

        sparse_index = index_vcd(
            sparse, load_work_order(sparse_order))
        self.assertEqual(sparse_index.total_packages, self.CHANGE_COUNT)
        self.assertLessEqual(len(sparse_index.records), 2)

        ticket_path = os.path.join(
            self.directory.name, 'sparse_out', 'sparse.ticket.json')
        short_path = os.path.join(
            self.directory.name, 'sparse_out', 'sparse.short.vcd')
        result = verify_delivery(short_path, ticket_path)
        self.assertTrue(result['ok'], result['checks'])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = self._Tmp(self.tmp.name)

    class _Tmp:
        def __init__(self, name):
            self.name = name

    def tearDown(self):
        self.tmp.cleanup()


if __name__ == '__main__':
    unittest.main()
