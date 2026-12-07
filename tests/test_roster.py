"""Tests for the joint submission roster preflight."""

import json

from . import _unittest as unittest
from datatest.roster import (
    Manifest,
    build_large_example,
    main,
    preflight,
    verify_receipts,
)


ENTRIES = {
    'A1': {'gate': u'查架', 'ledger': u'称量'},
    'A2': {'gate': u'查架', 'ledger': u'称量'},
    'B': {'gate': u'收件', 'ledger': u'封存'},
    'C1': {'ledger': u'分类'},
    'C2': {'ledger': u'分类'},
}


def example_manifest(**kwds):
    data = {
        'entries': ENTRIES,
        'segments': [{
            'name': 'S1',
            'gate': {'order': ['A1', 'A2', 'B'],
                     'target': [u'查架', u'收件']},
            'ledger': {'order': ['A2', 'A1', 'B'],
                       'target': [u'称量', u'封存']},
        }],
        'fees': {'A2': 1, 'A1': 9},
        'priority': ['A2', 'A1', 'B'],
    }
    data.update(kwds)
    return data


def ledger_manifest(**kwds):
    data = {
        'entries': ENTRIES,
        'segments': [{
            'name': 'S1',
            'gate': {'order': ['A1', 'A2', 'B'],
                     'target': [u'查架', u'收件']},
            'ledger': {'order': ['A2', 'A1', 'B', 'C1', 'C2'],
                       'target': [u'称量', u'封存', u'分类']},
        }],
        'fees': {'A2': 1, 'A1': 9, 'C2': 12, 'C1': 1},
        'priority': ['A2', 'A1', 'C2', 'C1', 'B'],
    }
    data.update(kwds)
    return data


class TestBasicScenario(unittest.TestCase):
    def test_cheapest_single_hold(self):
        result = preflight(example_manifest())
        self.assertTrue(result.valid)
        self.assertEqual(result.held, ('A2',))
        self.assertEqual(result.cost, 1)

    def test_receipts_keep_real_original_positions(self):
        manifest = Manifest.from_data(example_manifest())
        result = manifest.solve()
        gate = result.receipt['S1']['gate']
        ledger = result.receipt['S1']['ledger']

        self.assertEqual(
            [x['id'] for x in gate['original']], ['A1', 'A2', 'B'])
        self.assertEqual(
            [x['id'] for x in ledger['original']], ['A2', 'A1', 'B'])
        self.assertEqual(gate['original_positions'], {'A1': 0, 'A2': 1, 'B': 2})
        self.assertEqual(ledger['original_positions'], {'A2': 0, 'A1': 1, 'B': 2})

        original_gate = gate['original_validation']
        self.assertFalse(original_gate['valid'])
        self.assertEqual(original_gate['differences'], [{
            'type': 'Extra',
            'position': 0,
            'original_position': 0,
            'value': u'查架',
            'id': 'A1',
        }])
        self.assertTrue(gate['validation']['valid'])

        original_ledger = ledger['original_validation']
        self.assertEqual(original_ledger['differences'][0]['id'], 'A2')
        self.assertEqual(original_ledger['differences'][0]['original_position'], 0)

    def test_original_validation_is_real_validate_order(self):
        manifest = Manifest.from_data(example_manifest())
        records = manifest.original_validation('S1')
        self.assertFalse(records['gate'].valid)
        self.assertEqual(
            [type(x).__name__ for x in records['gate'].differences],
            ['Extra'])
        self.assertEqual(records['gate'].differences[0].args, ((0, u'查架'),))

    def test_gate_and_ledger_differ_in_value_and_order(self):
        manifest = Manifest.from_data(example_manifest())
        gate = manifest.segments[0].exits['gate']
        ledger = manifest.segments[0].exits['ledger']
        self.assertEqual(gate.order[0].value, u'查架')
        self.assertEqual(ledger.order[0].value, u'称量')
        self.assertEqual(gate.order[1].id, 'A2')
        self.assertEqual(ledger.order[0].id, 'A2')

    def test_explicit_global_positions(self):
        data = {
            'entries': ENTRIES,
            'segments': [
                {'name': 'S0',
                 'gate': {'order': ['B'], 'target': [u'收件']},
                 'ledger': {'order': ['B'], 'target': [u'封存']}},
                {'name': 'S1',
                 'gate': {'order': [
                     {'id': 'A1', 'position': 3},
                     {'id': 'A2', 'position': 4},
                     {'id': 'B', 'position': 5}],
                     'target': [u'查架', u'收件']},
                 'ledger': {'order': [
                     {'id': 'A2', 'position': 3},
                     {'id': 'A1', 'position': 4},
                     {'id': 'B', 'position': 5}],
                     'target': [u'称量', u'封存']}},
            ],
            'fees': {'A2': 1, 'A1': 9},
            'priority': ['A2', 'A1', 'B'],
        }
        result = preflight(data)
        self.assertEqual(result.held, ('A2',))
        record = result.receipt['S1']['gate']['original_validation']
        self.assertEqual(record['differences'], [{
            'type': 'Extra',
            'position': 0,
            'original_position': 3,
            'value': u'查架',
            'id': 'A1',
        }])

    def test_start_offset(self):
        data = example_manifest()
        data['segments'][0]['gate']['start'] = 2
        result = preflight(data)
        gate = result.receipt['S1']['gate']
        self.assertEqual(
            [x['position'] for x in gate['original']], [2, 3, 4])


class TestCheapestAndTieBreak(unittest.TestCase):
    def test_binding_forces_pair(self):
        data = ledger_manifest(bindings=[['A2', 'C2']])
        result = preflight(data)
        self.assertTrue(result.valid)
        self.assertEqual(result.held, ('A1', 'C1'))
        self.assertEqual(result.cost, 10)

    def test_lock_binding_member_keeps_whole_group(self):
        data = ledger_manifest(bindings=[['A2', 'C2']], locks=['C1'])
        result = preflight(data)
        self.assertTrue(result.valid)
        self.assertEqual(result.held, ('A2', 'C2'))
        self.assertEqual(result.cost, 13)

    def test_lock_both_binding_members_conflicts(self):
        data = ledger_manifest(
            bindings=[['A2', 'C2']], locks=['C1', 'A2'])
        result = preflight(data)
        self.assertFalse(result.valid)
        self.assertEqual(result.held, ())
        self.assertEqual(set(result.conflicts), set(['gate', 'ledger']))
        self.assertTrue(result.conflicts['gate']['conflict'])
        self.assertTrue(result.conflicts['ledger']['conflict'])

        gate_diff = result.conflicts['gate']['segments']['S1'][
            'validation']['differences']
        self.assertEqual(gate_diff[0]['id'], 'A1')
        self.assertEqual(gate_diff[0]['original_position'], 0)

        ledger_diff = result.conflicts['ledger']['segments']['S1'][
            'validation']['differences']
        self.assertEqual([x['id'] for x in ledger_diff], ['A2', 'C2'])
        self.assertEqual(
            [x['original_position'] for x in ledger_diff], [0, 4])

        for exit_name, block in result.conflicts.items():
            record = block['segments']['S1']
            self.assertFalse(record['validation']['valid'])
            self.assertEqual(
                record['validation']['differences'],
                record['original_validation']['differences'])

    def test_same_cost_uses_priority(self):
        data = ledger_manifest(
            fees={'A2': 1, 'A1': 9, 'C2': 1, 'C1': 1},
            priority=['A2', 'A1', 'C1', 'C2', 'B'])
        data['bindings'] = [['A2', 'C2']]
        result = preflight(data)
        self.assertEqual(result.held, ('A2', 'C2'))
        self.assertEqual(result.cost, 2)

    def test_priority_decides_which_hold_first(self):
        data = example_manifest(priority=['A1', 'A2', 'B'])
        result = preflight(data)
        self.assertEqual(result.held, ('A2',))

        data = example_manifest(
            fees={'A2': 1, 'A1': 1}, priority=['A1', 'A2', 'B'])
        result = preflight(data)
        self.assertEqual(result.held, ('A1',))

        data = example_manifest(
            fees={'A2': 1, 'A1': 1}, priority=['A2', 'A1', 'B'])
        result = preflight(data)
        self.assertEqual(result.held, ('A2',))

    def test_holdable_limits_candidates(self):
        data = example_manifest(holdable=['A2'])
        result = preflight(data)
        self.assertTrue(result.valid)
        self.assertEqual(result.held, ('A2',))

    def test_holdable_cannot_make_valid(self):
        data = ledger_manifest(holdable=['A2'])
        result = preflight(data)
        self.assertFalse(result.valid)
        self.assertEqual(set(result.conflicts), set(['gate', 'ledger']))

    def test_fee_must_be_nonnegative(self):
        with self.assertRaises(ValueError):
            Manifest.from_data(example_manifest(fees={'A2': -1}))


class TestBindingModel(unittest.TestCase):
    def test_binding_group_is_atomic(self):
        manifest = Manifest.from_data(ledger_manifest(bindings=[['A2', 'C2']]))
        groups = manifest._atomic_groups()
        group = [x for x in groups if 'A2' in x.ids][0]
        self.assertEqual(group.ids, ('A2', 'C2'))
        self.assertEqual(group.cost, 13)
        self.assertTrue(group.enabled)

    def test_lock_disables_entire_binding_group(self):
        manifest = Manifest.from_data(
            ledger_manifest(bindings=[['A2', 'C2']], locks=['A2']))
        groups = manifest._atomic_groups()
        group = [x for x in groups if 'A2' in x.ids][0]
        self.assertFalse(group.enabled)

        manifest = Manifest.from_data(
            ledger_manifest(bindings=[['A2', 'C2']], locks=['C1']))
        groups = manifest._atomic_groups()
        group = [x for x in groups if 'A2' in x.ids][0]
        self.assertTrue(group.enabled)

    def test_multiple_bindings_transitive(self):
        manifest = Manifest.from_data(
            ledger_manifest(bindings=[['A2', 'C2'], ['C2', 'C1']]))
        groups = manifest._atomic_groups()
        group = [x for x in groups if 'A2' in x.ids][0]
        self.assertEqual(group.ids, ('A2', 'C1', 'C2'))
        self.assertEqual(group.cost, 14)

    def test_only_visible_exit_needs_target(self):
        data = {
            'entries': ENTRIES,
            'segments': [{
                'name': 'S1',
                'gate': {'order': ['A1', 'A2', 'B'],
                         'target': [u'查架', u'收件']},
                'ledger': {'order': ['C1', 'C2'],
                           'target': [u'分类']},
            }],
            'fees': {'A2': 1, 'A1': 9, 'C2': 12, 'C1': 1},
            'priority': ['A2', 'A1', 'C2', 'C1', 'B'],
        }
        result = preflight(data)
        self.assertTrue(result.valid)
        self.assertEqual(result.held, ('A2', 'C1'))
        self.assertEqual(result.cost, 2)


class TestLargeExample(unittest.TestCase):
    def test_sixteen_independent_segments(self):
        manifest = build_large_example(16)
        result = manifest.solve()
        self.assertTrue(result.valid)
        self.assertEqual(result.cost, 144)
        self.assertEqual(len(result.held), 16)
        self.assertEqual(len(result.receipt), 16)
        for name, exits in result.receipt.items():
            for exit_name, record in exits.items():
                self.assertTrue(record['validation']['valid'])
                self.assertFalse(record['original_validation']['valid'])

    def test_independent_segment_receipt_survives_component_conflict(self):
        manifest = build_large_example(16)
        manifest.holdable = frozenset(
            ['S01A', 'S02A'] + ['S{0:02d}B'.format(n) for n in range(3, 17)])
        manifest.add_binding(['S01A', 'S02A'])
        manifest.lock('S01A')
        manifest.lock('S02A')
        result = manifest.solve()
        self.assertFalse(result.valid)
        self.assertEqual(
            list(result.conflicts['gate']['segments']), ['S01', 'S02'])
        self.assertTrue(result.conflicts['gate']['conflict'])

        for name in ['S03', 'S04', 'S16']:
            self.assertNotIn(name, result.conflicts['gate']['segments'])
            self.assertTrue(result.receipt[name]['gate']['validation']['valid'])

        checks = verify_receipts(manifest, result.held, result.receipt)
        self.assertTrue(
            all(v['matches_receipt']
                for segment in checks.values()
                for v in segment.values()))

    def test_cross_segment_binding_recomputes_component_only(self):
        manifest = build_large_example(16)
        first = manifest.solve()
        self.assertEqual(len(first.recomputed_segments), 16)
        self.assertEqual(first.reused_segments, ())

        manifest.add_binding(['S01A', 'S02A'])
        second = manifest.solve()
        self.assertEqual(second.recomputed_segments, ('S01', 'S02'))
        self.assertEqual(
            second.reused_segments,
            tuple('S{0:02d}'.format(n) for n in range(3, 17)))


class TestSerializationAndCli(unittest.TestCase):
    def test_manifest_round_trip(self):
        manifest = build_large_example(16, bind=True)
        payload = manifest.as_dict()
        json.dumps(payload)
        rebuilt = Manifest.from_data(json.loads(json.dumps(payload)))
        result = rebuilt.solve()
        self.assertTrue(result.valid)
        self.assertEqual(result.cost, 144)

    def test_result_json_serializable(self):
        result = preflight(example_manifest())
        payload = json.loads(json.dumps(result.as_dict()))
        self.assertEqual(payload['held'], ['A2'])
        self.assertEqual(payload['cost'], 1)

    def test_cli_reads_manifest(self):
        import tempfile
        import os
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as fh:
            json.dump(example_manifest(), fh)
            path = fh.name
        try:
            import io
            import contextlib
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main([path])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload['held'], ['A2'])
        finally:
            os.unlink(path)
