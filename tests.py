# -*- coding: utf-8 -*-
import hashlib
import unittest
import phpserialize
import phpdiff


class PhpSerializeTestCase(unittest.TestCase):

    def test_dumps_int(self):
        self.assertEqual(phpserialize.dumps(5), b'i:5;')

    def test_dumps_float(self):
        self.assertEqual(phpserialize.dumps(5.6), b'd:5.6;')

    def test_dumps_str(self):
        self.assertEqual(phpserialize.dumps('Hello world'),
                         b's:11:"Hello world";')

    def test_dumps_unicode(self):
        self.assertEqual(phpserialize.dumps('Björk Guðmundsdóttir'),
                         b's:23:"Bj\xc3\xb6rk Gu\xc3\xb0mundsd\xc3\xb3ttir";')

    def test_dumps_binary(self):
        self.assertEqual(phpserialize.dumps(b'\001\002\003'),
                         b's:3:"\x01\x02\x03";')

    def test_dumps_list(self):
        self.assertEqual(phpserialize.dumps([7, 8, 9]),
                         b'a:3:{i:0;i:7;i:1;i:8;i:2;i:9;}')

    def test_dumps_tuple(self):
        self.assertEqual(phpserialize.dumps((7, 8, 9)),
                         b'a:3:{i:0;i:7;i:1;i:8;i:2;i:9;}')

    def test_dumps_dict(self):
        self.assertEqual(phpserialize.dumps({'a': 1, 'b': 2, 'c': 3}),
                         b'a:3:{s:1:"a";i:1;s:1:"c";i:3;s:1:"b";i:2;}')

    def test_loads_dict(self):
        self.assertEqual(phpserialize.loads(b'a:3:{s:1:"a";i:1;s:1:"c";i:3;s:1:"b";i:2;}',
                         decode_strings=True), {'a': 1, 'b': 2, 'c': 3})

    def test_loads_unicode(self):
        self.assertEqual(phpserialize.loads(b's:23:"Bj\xc3\xb6rk Gu\xc3\xb0mundsd\xc3\xb3ttir";',
                         decode_strings=True), b'Bj\xc3\xb6rk Gu\xc3\xb0mundsd\xc3\xb3ttir'.decode('utf-8'))

    def test_loads_binary(self):
        self.assertEqual(phpserialize.loads(b's:3:"\001\002\003";', decode_strings=False),
                         b'\001\002\003')

    def test_dumps_and_loads_dict(self):
        self.assertEqual(phpserialize.loads(phpserialize.dumps({'a': 1, 'b': 2, 'c': 3}),
                         decode_strings=True), {'a': 1, 'b': 2, 'c': 3})

    def test_list_roundtrips(self):
        x = phpserialize.loads(phpserialize.dumps(list(range(2))))
        self.assertEqual(x, {0: 0, 1: 1})
        y = phpserialize.dict_to_list(x)
        self.assertEqual(y, [0, 1])

    def test_tuple_roundtrips(self):
        x = phpserialize.loads(phpserialize.dumps(list(range(2))))
        self.assertEqual(x, {0: 0, 1: 1})
        y = phpserialize.dict_to_tuple(x)
        self.assertEqual(y, (0, 1))

    def test_fileio_support_with_chaining_and_all(self):
        f = phpserialize.BytesIO()
        phpserialize.dump([1, 2], f)
        phpserialize.dump(42, f)
        f = phpserialize.BytesIO(f.getvalue())
        self.assertEqual(phpserialize.load(f), {0: 1, 1: 2})
        self.assertEqual(phpserialize.load(f), 42)

    def test_object_hook(self):
        class User(object):
            def __init__(self, username):
                self.username = username

        def load_object_hook(name, d):
            return {'WP_User': User}[name](**d)

        def dump_object_hook(obj):
            if isinstance(obj, User):
                return phpserialize.phpobject('WP_User', {'username': obj.username})
            raise LookupError('unknown object')

        user = User('test')
        x = phpserialize.dumps(user, object_hook=dump_object_hook)
        y = phpserialize.loads(x, object_hook=load_object_hook,
                               decode_strings=True)
        self.assert_(b'WP_User' in x)
        self.assertEqual(type(y), type(user))
        self.assertEqual(y.username, user.username)

    def test_basic_object_hook(self):
        data = b'O:7:"WP_User":1:{s:8:"username";s:5:"admin";}'
        user = phpserialize.loads(data, object_hook=phpserialize.phpobject,
                                  decode_strings=True)
        self.assertEqual(user.username, 'admin')
        self.assertEqual(user.__name__, 'WP_User')


class ArchiveScannerTestCase(unittest.TestCase):

    def test_physical_items_offsets_and_typed_keys(self):
        data = b'a:2:{i:0;s:3:"foo";s:1:"0";s:3:"bar";}'
        result = phpdiff.scan(data)
        self.assertTrue(result.complete)
        top = result.top
        first, second = top.physical_items
        self.assertEqual(first.bytes(data), b'i:0;s:3:"foo";')
        self.assertEqual(first.key_bytes(data), b'i:0;')
        self.assertEqual(first.value_bytes(data), b's:3:"foo";')
        self.assertEqual(second.span[0], len(b'a:2:{i:0;s:3:"foo";'))
        self.assertEqual(second.key_bytes(data), b's:1:"0";')
        self.assertEqual(first.digest,
                         hashlib.sha1(b'i:0;s:3:"foo";').hexdigest())
        # typed aliases of the same business key 0
        self.assertEqual(first.key.business, 0)
        self.assertEqual(second.key.business, 0)
        self.assertNotEqual(first.key, second.key)
        self.assertTrue(first.key.alias_of(second.key))
        # last write wins for the business view
        self.assertEqual(top.effective_items()[0].value, b'bar')
        self.assertTrue(first.superseded)
        self.assertEqual(top.duplicates(), [first])
        # superseded bodies are dropped, evidence (span + digest) stays
        self.assertIs(first.value, phpdiff.BODY_DROPPED)

    def test_inner_array_sealed_before_container_complete(self):
        scanner = phpdiff.ArchiveScanner()
        events = scanner.feed(b'a:2:{i:0;a:1:{i:0;i:1;}')
        sealed = [e[1] for e in events if e[0] == phpdiff.SEALED]
        self.assertEqual(len(sealed), 1)
        inner = sealed[0]
        self.assertEqual(inner.span, (9, 23))
        self.assertEqual(inner.path, (0,))
        self.assertFalse(scanner.top.sealed)
        items = [e[1] for e in events if e[0] == phpdiff.ITEM]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].value, 1)
        self.assertIs(items[1].child, inner)
        events = scanner.feed(b'i:1;i:2;}')
        self.assertTrue(scanner.top.sealed)
        self.assertEqual(scanner.close(), [])

    def test_truncated_tail_does_not_block_completed_arrays(self):
        data = (b'a:2:{i:0;a:1:{i:0;i:1;}'
                b'i:1;a:2:{i:0;i:2;i:1;')
        result = phpdiff.scan(data)
        self.assertFalse(result.complete)
        self.assertEqual(len(result.incomplete_items), 1)
        first = result.vehicle_map()[(0,)]
        second = result.vehicle_map()[(1,)]
        self.assertTrue(first.sealed)
        self.assertFalse(second.sealed)
        # the stalled array still delivered its completed items
        self.assertEqual([i.value for i in second.physical_items], [2])
        # sealed arrays can be taken over independently
        self.assertEqual([c.path for c in result.sealed_containers],
                         [(0,)])

    def test_incremental_feed_matches_one_shot(self):
        data = (b'a:2:{i:0;a:2:{s:1:"k";i:1;i:1;i:2;}'
                b'i:1;a:1:{i:0;s:3:"big";}}')
        scanner = phpdiff.ArchiveScanner()
        events = []
        for pos in range(len(data)):
            events.extend(scanner.feed(data[pos:pos + 1]))
        events.extend(scanner.close())
        one_shot = phpdiff.scan(data)
        self.assertEqual(
            [(e[0], getattr(e[1], 'span', None)) for e in events],
            [(e[0], getattr(e[1], 'span', None))
             for e in one_shot.events])
        self.assertEqual(scanner.buffered, 0)

    def test_in_flight_memory_does_not_depend_on_future_content(self):
        big = b's:1000:"' + b'x' * 1000 + b'";'
        data = b'a:2:{i:0;' + big + b'i:1;i:2;}'
        scanner = phpdiff.ArchiveScanner()
        head = len(b'a:2:{i:0;') + len(big)
        events = scanner.feed(data[:head])
        # the big item is delivered before anything after it arrives
        delivered = [e for e in events if e[0] == phpdiff.ITEM]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][2], b'i:0;' + big)
        # and its bytes are dropped from the in-flight buffer
        self.assertLessEqual(scanner.buffered, 10)
        scanner.feed(data[head:-3])
        self.assertLessEqual(scanner.buffered, 10)

    def test_object_containers(self):
        data = b'O:4:"User":1:{s:4:"name";s:3:"bob";}'
        result = phpdiff.scan(data)
        self.assertTrue(result.complete)
        top = result.top
        self.assertEqual(top.kind, 'O')
        self.assertEqual(top.name, b'User')
        item = top.effective_items()[b'name']
        self.assertEqual(item.key, phpdiff.TypedKey('s', b'name'))
        self.assertEqual(item.value, b'bob')

    def test_scalar_top_level_and_empty_input(self):
        self.assertEqual(phpdiff.scan(b'i:5;').top, 5)
        result = phpdiff.scan(b'')
        self.assertFalse(result.complete)
        self.assertIsNone(result.top)

    def test_normal_loads_unaffected(self):
        data = b'a:2:{i:0;a:2:{i:0;i:1;i:1;i:2;}i:1;a:1:{i:0;i:9;}}'
        self.assertEqual(phpserialize.loads(data),
                         {0: {0: 1, 1: 2}, 1: {0: 9}})


class ArchiveDiffTestCase(unittest.TestCase):

    A_OLD = b'a:3:{i:0;s:1:"x";i:1;s:1:"y";i:2;s:1:"z";}'
    A_NEW = b'a:4:{i:0;s:1:"x";i:2;s:1:"z";i:1;s:1:"y";i:1;s:2:"y2";}'
    B_OLD = b'a:3:{i:0;s:1:"p";i:1;s:1:"q";i:2;s:1:"r";}'
    B_NEW = b'a:3:{i:2;s:1:"r";i:0;s:1:"p";i:1;s:1:"q";}'
    C = b'a:1:{i:0;i:7;}'
    OLD = b'a:3:{i:0;' + A_OLD + b'i:1;' + B_OLD + b'i:2;' + C + b'}'
    NEW = b'a:3:{i:0;' + A_NEW + b'i:1;' + B_NEW + b'i:2;' + C + b'}'

    def test_reorder_duplicate_and_real_change_are_distinct(self):
        diff = phpdiff.diff_archives(self.OLD, self.NEW)
        a = diff.array_diff((0,))
        b = diff.array_diff((1,))
        c = diff.array_diff((2,))
        # A: one real change with the original key kept as evidence
        self.assertEqual(len(a.changed), 1)
        change = a.changed[0]
        self.assertEqual(change.old_item.value, b'y')
        self.assertEqual(change.new_item.value, b'y2')
        key_bytes, digest = change.old_key_evidence(self.OLD)
        self.assertEqual(key_bytes, b'i:1;')
        self.assertEqual(digest, change.old_item.digest)
        # A: the swapped row is a pure physical move
        self.assertEqual(len(a.repositioned), 1)
        self.assertEqual(a.repositioned[0][0].business_key, 2)
        # A: the kept old draft is a physical duplicate, not an addition
        self.assertEqual(a.added, [])
        self.assertEqual(a.removed, [])
        self.assertEqual(len(a.duplicate_changes), 1)
        state, old_item, new_item = a.duplicate_changes[0]
        self.assertEqual(state, 'new')
        self.assertIsNone(old_item)
        self.assertEqual(new_item.bytes(self.NEW), b'i:1;s:1:"y";')
        # B: business-identical, only physical positions changed
        self.assertEqual(b.added, [])
        self.assertEqual(b.removed, [])
        self.assertEqual(b.changed, [])
        self.assertEqual(len(b.repositioned), 3)
        # C: untouched
        self.assertFalse(c.has_changes)
        # the top container only sees A's real change, not B's reorder
        top = diff.array_diff(())
        self.assertEqual(len(top.changed), 1)
        self.assertEqual(top.repositioned, [])
        self.assertTrue(diff.verify())

    def test_verify_detects_tampering(self):
        diff = phpdiff.diff_archives(self.OLD, self.NEW)
        tampered = self.OLD.replace(b's:1:"y"', b's:1:"q"')
        self.assertFalse(diff.verify(old_source=tampered))

    def test_typed_key_alias_is_not_a_business_change(self):
        old = b'a:1:{i:0;i:5;}'
        new = b'a:1:{s:1:"0";i:5;}'
        diff = phpdiff.diff_archives(old, new)
        top = diff.array_diff(())
        self.assertEqual(top.added, [])
        self.assertEqual(top.removed, [])
        self.assertEqual(top.changed, [])
        self.assertEqual(len(top.repositioned), 1)
        old_item, new_item = top.repositioned[0]
        self.assertTrue(old_item.key.alias_of(new_item.key))


class MoveTestCase(unittest.TestCase):

    OLD = (b'a:2:{i:0;a:2:{i:0;i:1;i:1;i:2;}'
           b'i:1;a:1:{i:0;i:9;}}')
    NEW = (b'a:2:{i:0;a:1:{i:0;i:1;}'
           b'i:1;a:2:{i:0;i:9;i:1;i:2;}}')

    def test_confirmed_move_and_apply(self):
        diff = phpdiff.diff_archives(self.OLD, self.NEW)
        self.assertEqual(len(diff.moves), 1)
        move = diff.moves[0]
        self.assertEqual(move.status, phpdiff.CONFIRMED)
        self.assertEqual(move.key, 1)
        self.assertEqual(move.source.path, (0,))
        self.assertEqual(move.target.path, (1,))
        a = diff.array_diff((0,))
        b = diff.array_diff((1,))
        self.assertEqual(a.moved_out, [move])
        self.assertEqual(b.moved_in, [move])
        self.assertEqual(a.removed, [])
        self.assertEqual(b.added, [])
        # the product relocates the original item bytes
        self.assertEqual(move.item.bytes(self.OLD), b'i:1;i:2;')
        self.assertEqual(diff.apply(), self.NEW)
        self.assertTrue(diff.verify())

    def test_pending_move_when_target_tail_missing(self):
        truncated = self.NEW[:-2]
        diff = phpdiff.diff_archives(self.OLD, truncated)
        self.assertEqual(len(diff.moves), 1)
        move = diff.moves[0]
        self.assertEqual(move.status, phpdiff.PENDING)
        self.assertEqual(diff.pending_moves, [move])
        # the old confirmed source stays queryable
        self.assertEqual(move.item.bytes(self.OLD), b'i:1;i:2;')
        a = diff.array_diff((0,))
        self.assertEqual(a.removed, [])
        self.assertFalse(a.incomplete)
        self.assertTrue(diff.array_diff((1,)).incomplete)
        # pending moves are not applied; the archive is left as-is
        self.assertEqual(diff.apply(), self.OLD)

    def test_stalled_vehicle_does_not_block_sealed_ones(self):
        old = (b'a:3:{i:0;a:2:{i:0;i:1;i:1;i:2;}'
               b'i:1;a:1:{i:0;i:9;}i:2;a:1:{i:0;i:7;}}')
        new = (b'a:3:{i:0;a:1:{i:0;i:1;}'
               b'i:1;a:2:{i:0;i:9;i:1;i:2;}i:2;a:1:{i:0;')
        result = phpdiff.scan(new)
        self.assertEqual([c.path for c in result.sealed_containers],
                         [(0,), (1,)])
        diff = phpdiff.diff_archives(old, result)
        self.assertEqual(len(diff.confirmed_moves), 1)
        self.assertTrue(diff.array_diff((2,)).incomplete)
        self.assertFalse(diff.array_diff((0,)).incomplete)

    def test_one_source_has_only_one_destination(self):
        old = (b'a:3:{i:0;a:1:{i:0;i:5;}i:1;a:0:{}'
               b'i:2;a:0:{}}')
        new = (b'a:3:{i:0;a:0:{}i:1;a:1:{i:0;i:5;}'
               b'i:2;a:1:{i:0;i:5;}}')
        diff = phpdiff.diff_archives(old, new)
        self.assertEqual(len(diff.moves), 1)
        self.assertEqual(diff.moves[0].target.path, (1,))
        c = diff.array_diff((2,))
        self.assertEqual(len(c.added), 1)
        self.assertEqual(c.moved_in, [])

    def test_equal_value_with_different_key_is_not_a_move(self):
        old = b'a:2:{i:0;a:1:{i:0;i:5;}i:1;a:0:{}}'
        new = b'a:2:{i:0;a:0:{}i:1;a:1:{i:7;i:5;}}'
        diff = phpdiff.diff_archives(old, new)
        self.assertEqual(diff.moves, [])
        self.assertEqual(len(diff.array_diff((0,)).removed), 1)
        self.assertEqual(len(diff.array_diff((1,)).added), 1)


if __name__ == '__main__':
    unittest.main()