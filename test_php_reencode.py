# -*- coding: utf-8 -*-
import unittest
from collections import OrderedDict

import phpserialize
from php_reencode import (
    BindingError, EncodingError, KeyConflictError, Manifest, ReencodeQueue,
    ReencodeRecord, key_loc, reencode, value_loc, verify_serialized_lengths,
)


def build_blob(pairs):
    return phpserialize.dumps(OrderedDict(pairs))


LATIN_E = b'\xe9'          # é encoded as latin-1
UTF8_E = b'\xc3\xa9'       # same é encoded as UTF-8


class ReencodeTestCase(unittest.TestCase):

    # -- the canonical two-é-key inventory ------------------------------

    def _sample_blob(self):
        return phpserialize.dumps(OrderedDict([
            (LATIN_E, OrderedDict([
                (b'label', b'caf\xe9'),
                (b'idx', LATIN_E),
            ])),
            (UTF8_E, OrderedDict([
                (b'label', b'caf\xc3\xa9'),
                (b'idx', UTF8_E),
            ])),
        ]))

    def _sample_manifest(self):
        return Manifest(
            key_encodings={
                ((), LATIN_E): ('latin-1',),
                ((), UTF8_E): ('utf-8',),
            },
            pinned_keys={((), LATIN_E)},
            aliases={((), UTF8_E): 'é'},
            text_slots={
                ((LATIN_E,), b'label'): ('latin-1',),
                ((UTF8_E,), b'label'): ('utf-8',),
                ((LATIN_E,), b'idx'): ('latin-1',),
                ((UTF8_E,), b'idx'): ('utf-8',),
            },
            bindings={
                value_loc((LATIN_E,), b'idx'): key_loc((), LATIN_E),
                value_loc((UTF8_E,), b'idx'): key_loc((), UTF8_E),
            },
        )

    def test_two_keys_stay_distinct_alias_and_pin(self):
        record = ReencodeRecord('sample', self._sample_blob(),
                                self._sample_manifest()).run()
        self.assertEqual(record.status, 'ok')

        first = record.key_slot((), LATIN_E)
        second = record.key_slot((), UTF8_E)
        self.assertEqual(first.position, 0)
        self.assertEqual(first.encoding, 'latin-1')
        self.assertTrue(first.pinned)
        self.assertEqual(first.output, LATIN_E)
        self.assertEqual(second.position, 1)
        self.assertEqual(second.encoding, 'utf-8')
        self.assertEqual(second.alias, 'é')
        self.assertEqual(second.output, 'é'.encode('utf-8'))

        reloaded = phpserialize.loads(record.output, decode_strings=False,
                                      array_hook=OrderedDict)
        self.assertEqual(list(reloaded.keys()), [LATIN_E, UTF8_E])
        self.assertEqual(reloaded[LATIN_E][b'label'], 'café'.encode('utf-8'))
        self.assertEqual(reloaded[UTF8_E][b'label'], 'café'.encode('utf-8'))
        # the first signed index still points at the pinned original bytes
        self.assertEqual(reloaded[LATIN_E][b'idx'], LATIN_E)
        # the second index follows the alias and is written as UTF-8
        self.assertEqual(reloaded[UTF8_E][b'idx'], UTF8_E)

    def test_binding_audit_points_both_ways(self):
        record = ReencodeRecord('sample', self._sample_blob(),
                                self._sample_manifest()).run()
        first_target = key_loc((), LATIN_E)
        second_target = key_loc((), UTF8_E)
        self.assertEqual(
            record.targets_of(value_loc((LATIN_E,), b'idx')),
            [first_target])
        self.assertEqual(
            record.targets_of(value_loc((UTF8_E,), b'idx')),
            [second_target])
        self.assertIn(value_loc((LATIN_E,), b'idx'),
                      record.sources_to(first_target))
        self.assertIn(value_loc((UTF8_E,), b'idx'),
                      record.sources_to(second_target))

    def test_only_moving_second_key_keeps_first_index_usable(self):
        # same alias candidate on either key is legal; here only the second
        # key moves, the pinned first key keeps its original literal
        manifest = self._sample_manifest()
        manifest.aliases = {((), UTF8_E): 'é'}
        manifest.pinned_keys = {((), LATIN_E)}
        record = ReencodeRecord('sample', self._sample_blob(),
                                manifest).run()
        self.assertEqual(record.status, 'ok')
        self.assertEqual(record.key_final((), LATIN_E), LATIN_E)
        self.assertEqual(record.key_final((), UTF8_E), 'é')

    def test_conflict_when_both_keys_fixed_to_same_literal(self):
        manifest = Manifest(
            key_encodings={
                ((), LATIN_E): ('latin-1',),
                ((), UTF8_E): ('utf-8',),
            },
            fixed_keys={((), LATIN_E): 'é', ((), UTF8_E): 'é'},
        )
        queue = ReencodeQueue()
        conflict = queue.add('conflicting', self._sample_blob(), manifest)
        self.assertEqual(conflict.status, 'conflict')
        self.assertIsInstance(conflict.error, KeyConflictError)

        # an independent object in the same queue must survive untouched
        other = queue.add('independent', phpserialize.dumps(b'plain'),
                          Manifest())
        self.assertEqual(other.status, 'ok')
        self.assertEqual(queue.summary(),
                         OrderedDict([('total', 2), ('ok', 1),
                                      ('conflict', 1), ('error', 0)]))
        self.assertEqual(list(queue.outputs()), ['independent'])

    # -- text vs binary slots and scalar types --------------------------

    def test_text_utf8_and_binary_with_identical_bytes(self):
        blob = build_blob([
            (b'text', LATIN_E),
            (b'blob', LATIN_E),
        ])
        manifest = Manifest(
            text_slots={((), b'text'): ('latin-1',)},
            binary_slots={((), b'blob')},
        )
        output, record = reencode(blob, manifest)
        reloaded = phpserialize.loads(output, decode_strings=False)
        self.assertEqual(reloaded[b'text'], UTF8_E)
        self.assertEqual(reloaded[b'blob'], LATIN_E)
        self.assertEqual(record.value_slot((), b'text').encoding, 'latin-1')
        self.assertEqual(record.value_slot((), b'blob').kind, 'binary')
        self.assertEqual(record.value_slot((), b'blob').output, LATIN_E)

    def test_scalar_types_are_preserved(self):
        blob = phpserialize.dumps(OrderedDict([
            (b'i', 7), (b'f', 2.5), (b'b', True), (b'n', None),
        ]))
        output, _ = reencode(blob, Manifest())
        reloaded = phpserialize.loads(output, decode_strings=False)
        self.assertIsInstance(reloaded[b'i'], int)
        self.assertIsInstance(reloaded[b'f'], float)
        self.assertIsInstance(reloaded[b'b'], bool)
        self.assertIsNone(reloaded[b'n'])

    def test_signed_fix_replaces_undecodable_garble(self):
        blob = build_blob([(b'garbled', b'caf\xff\xe9')])
        manifest = Manifest(
            text_slots={((), b'garbled'): ('utf-8',)},
            fixed_values={((), b'garbled'): 'café'},
        )
        output, record = reencode(blob, manifest)
        reloaded = phpserialize.loads(output, decode_strings=False)
        self.assertEqual(reloaded[b'garbled'], 'café'.encode('utf-8'))
        self.assertIsNone(record.value_slot((), b'garbled').encoding)

    def test_signed_fix_mismatch_is_rejected(self):
        blob = build_blob([(b'text', b'caf\xe9')])
        manifest = Manifest(
            text_slots={((), b'text'): ('latin-1',)},
            fixed_values={((), b'text'): 'tea'},
        )
        record = ReencodeRecord('x', blob, manifest).run()
        self.assertEqual(record.status, 'error')
        self.assertIn('SignedFixMismatch', repr(record.error))

    def test_no_allowed_encoding_raises(self):
        blob = build_blob([(b'text', b'\xff\xff')])
        record = ReencodeRecord('x', blob, Manifest(
            text_slots={((), b'text'): ('utf-8',)})).run()
        self.assertEqual(record.status, 'error')
        self.assertIsInstance(record.error, EncodingError)

    # -- long strings keep correct byte lengths and offsets -------------

    def test_long_string_length_counts_final_utf8_bytes(self):
        long_latin = ('é' * 1000).encode('latin-1')
        blob = phpserialize.dumps(OrderedDict([
            (b'long', long_latin),
            (b'next', b'after'),
        ]))
        manifest = Manifest(text_slots={((), b'long'): ('latin-1',)})
        output, _ = reencode(blob, manifest)
        declared = verify_serialized_lengths(output)
        self.assertIn(2000, [length for _, length in declared])
        reloaded = phpserialize.loads(output, decode_strings=False)
        self.assertEqual(reloaded[b'long'], ('é' * 1000).encode('utf-8'))
        self.assertEqual(reloaded[b'next'], b'after')

    # -- nested arrays and plain objects --------------------------------

    def test_nested_array_and_phpobject(self):
        blob = phpserialize.dumps(phpserialize.phpobject(
            b'Inventory', OrderedDict([
                (b'head', OrderedDict([(b'name', b'caf\xe9')])),
                (b'raw', b'\x00\x01\x02'),
            ])))
        manifest = Manifest(
            text_slots={((b'head',), b'name'): ('latin-1',)},
            binary_slots={((), b'raw')},
        )
        output, record = reencode(blob, manifest)
        reloaded = phpserialize.loads(
            output, decode_strings=False,
            object_hook=phpserialize.phpobject, array_hook=OrderedDict)
        self.assertEqual(reloaded.__name__, b'Inventory')
        self.assertEqual(reloaded.__php_vars__[b'head'][b'name'],
                         'café'.encode('utf-8'))
        self.assertEqual(reloaded.__php_vars__[b'raw'], b'\x00\x01\x02')
        name_report = record.slot(('name', ()))
        self.assertEqual(name_report.encoding, 'utf-8')

    def test_key_binding_moves_index_with_alias(self):
        blob = build_blob([
            (LATIN_E, b'v1'),
            (UTF8_E, OrderedDict([(b'ref', LATIN_E)])),
        ])
        manifest = Manifest(
            key_encodings={
                ((), LATIN_E): ('latin-1',),
                ((), UTF8_E): ('utf-8',),
            },
            aliases={((), LATIN_E): 'é'},
            text_slots={((UTF8_E,), b'ref'): ('latin-1',)},
            bindings={
                key_loc((), UTF8_E): key_loc((), LATIN_E),
                value_loc((UTF8_E,), b'ref'): key_loc((), LATIN_E),
            },
        )
        record = ReencodeRecord('x', blob, manifest).run()
        self.assertEqual(record.status, 'ok', record.error)
        reloaded = phpserialize.loads(record.output, decode_strings=False,
                                      array_hook=OrderedDict)
        # both keys now share the real PHP literal and merge into one entry
        self.assertEqual(list(reloaded.keys()), [UTF8_E])
        self.assertEqual(reloaded[UTF8_E][b'ref'], UTF8_E)
        self.assertEqual(record.key_final((), UTF8_E), 'é')
        self.assertEqual(
            record.targets_of(key_loc((), UTF8_E)),
            [key_loc((), LATIN_E)])

    def test_pinned_slot_cannot_be_rebound(self):
        blob = build_blob([(LATIN_E, b'v'), (UTF8_E, b'w')])
        manifest = Manifest(
            key_encodings={
                ((), LATIN_E): ('latin-1',),
                ((), UTF8_E): ('utf-8',),
            },
            pinned_keys={((), LATIN_E)},
            bindings={key_loc((), LATIN_E): key_loc((), UTF8_E)},
        )
        record = ReencodeRecord('x', blob, manifest).run()
        self.assertEqual(record.status, 'error')
        self.assertIsInstance(record.error, BindingError)

    def test_binary_slot_with_same_bytes_ignores_text_fix(self):
        blob = build_blob([
            (b'text', LATIN_E),
            (b'blob', LATIN_E),
        ])
        manifest = Manifest(
            text_slots={((), b'text'): ('latin-1',)},
            binary_slots={((), b'blob')},
            fixed_values={((), b'text'): 'é', ((), b'blob'): 'é'},
        )
        output, record = reencode(blob, manifest)
        reloaded = phpserialize.loads(output, decode_strings=False)
        self.assertEqual(reloaded[b'text'], UTF8_E)
        self.assertEqual(reloaded[b'blob'], LATIN_E)
        self.assertEqual(record.value_slot((), b'blob').output, LATIN_E)

    def test_cross_text_binding_is_rejected(self):
        blob = build_blob([(LATIN_E, b'v'), (b'ref', b'a')])
        manifest = Manifest(
            key_encodings={((), LATIN_E): ('latin-1',)},
            text_slots={((), b'ref'): ('latin-1',)},
            bindings={value_loc((), b'ref'): key_loc((), LATIN_E)},
        )
        record = ReencodeRecord('x', blob, manifest).run()
        self.assertEqual(record.status, 'error')
        self.assertIsInstance(record.error, BindingError)

    def test_binding_on_non_text_slot_is_rejected(self):
        blob = build_blob([(LATIN_E, b'v'), (b'ref', 5)])
        manifest = Manifest(
            key_encodings={((), LATIN_E): ('latin-1',)},
            bindings={value_loc((), b'ref'): key_loc((), LATIN_E)},
        )
        record = ReencodeRecord('x', blob, manifest).run()
        self.assertEqual(record.status, 'error')
        self.assertIsInstance(record.error, BindingError)

    def test_binary_key_binding_requires_equal_bytes(self):
        blob = build_blob([(b'k1', b'v1'), (b'k2', b'v2')])
        manifest = Manifest(
            binary_keys={((), b'k1')},
            bindings={key_loc((), b'k1'): key_loc((), b'k2')},
        )
        record = ReencodeRecord('x', blob, manifest).run()
        self.assertEqual(record.status, 'error')
        self.assertIsInstance(record.error, BindingError)

    # -- ordinary phpserialize usage is untouched -----------------------

    def test_plain_loads_dumps_still_work(self):
        self.assertEqual(phpserialize.loads(phpserialize.dumps('café'),
                                            decode_strings=True), 'café')
        self.assertEqual(
            phpserialize.loads(b's:3:"\x01\x02\x03";'), b'\x01\x02\x03')


if __name__ == '__main__':
    unittest.main()
