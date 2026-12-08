from __future__ import absolute_import

from unittest import TestCase

import hjson
from hjson import HjsonDecoder, HjsonDecodeError, OrderedDict


class CountingHook(object):
    """Records every call so tests can observe when callbacks happen."""

    def __init__(self):
        self.calls = []

    def __call__(self, pairs):
        self.calls.append(list(pairs))
        return OrderedDict(pairs)


class BusinessError(Exception):
    pass


class TestStrictHooks(TestCase):

    def loads_strict(self, s, hook):
        return hjson.loads(s, object_pairs_hook=hook, strict_hooks=True)

    def test_no_callback_on_trailing_garbage(self):
        # complete inner object at the front, genuinely invalid tail
        hook = CountingHook()
        self.assertRaises(HjsonDecodeError,
            self.loads_strict, '{a: {b: 1}}\n}', hook)
        self.assertEqual(hook.calls, [])

    def test_no_callback_on_extra_object(self):
        hook = CountingHook()
        self.assertRaises(HjsonDecodeError,
            self.loads_strict, '{a: 1}\n{b: 2}', hook)
        self.assertEqual(hook.calls, [])

    def test_no_callback_on_braceless_retry(self):
        # the braceless root attempt completes an inner object and then
        # fails; the discarded attempt must not fire the hook
        hook = CountingHook()
        self.assertRaises(HjsonDecodeError,
            self.loads_strict, 'a: {x: 1}\nb: {y: 2}\n}c', hook)
        self.assertEqual(hook.calls, [])

    def test_fragment_vs_whole_document(self):
        # fragment read accepts the first value and fires for exactly that
        hook = CountingHook()
        dec = HjsonDecoder(object_pairs_hook=hook, strict_hooks=True)
        obj, end = dec.raw_decode('{a: 1} {b: 2}')
        self.assertEqual(obj, OrderedDict([('a', 1)]))
        self.assertEqual(hook.calls, [[('a', 1)]])
        self.assertEqual('{b: 2}', '{a: 1} {b: 2}'[end:].strip())
        # whole-document read of the same text rejects it, firing nothing
        hook2 = CountingHook()
        dec2 = HjsonDecoder(object_pairs_hook=hook2, strict_hooks=True)
        self.assertRaises(HjsonDecodeError, dec2.decode, '{a: 1} {b: 2}')
        self.assertEqual(hook2.calls, [])

    def test_callback_order_values_and_duplicates(self):
        s = '{a: 1, a: 2, b: {c: 3, c: 4}, d: [{e: 5}]}'
        strict_hook = CountingHook()
        strict_result = self.loads_strict(s, strict_hook)
        plain_hook = CountingHook()
        plain_result = hjson.loads(s, object_pairs_hook=plain_hook)
        # same callbacks, same order, same values as a normal parse
        self.assertEqual(strict_hook.calls, plain_hook.calls)
        # inner objects are delivered before their parents
        self.assertEqual(strict_hook.calls[0], [('c', 3), ('c', 4)])
        self.assertEqual(strict_hook.calls[1], [('e', 5)])
        # duplicate keys are both delivered, in original key order
        self.assertEqual(
            [k for k, v in strict_hook.calls[2]], ['a', 'a', 'b', 'd'])
        # the hook results are visible in the accepted result
        self.assertEqual(strict_result, plain_result)
        self.assertEqual(strict_result['a'], 2)
        self.assertEqual(strict_result['b'], OrderedDict([('c', 4)]))
        self.assertEqual(strict_result['d'], [OrderedDict([('e', 5)])])

    def test_braceless_root_callbacks(self):
        s = 'a: {x: 1}\nb: 2'
        hook = CountingHook()
        result = self.loads_strict(s, hook)
        self.assertEqual(result, OrderedDict([
            ('a', OrderedDict([('x', 1)])), ('b', 2)]))
        self.assertEqual(len(hook.calls), 2)
        self.assertEqual(hook.calls[0], [('x', 1)])
        self.assertEqual([k for k, v in hook.calls[1]], ['a', 'b'])

    def test_business_exception_propagates(self):
        def hook(pairs):
            if pairs and pairs[0][0] == 'bad':
                raise BusinessError('rejected')
            return OrderedDict(pairs)
        # legal input: the business exception surfaces as-is
        self.assertRaises(BusinessError,
            hjson.loads, '{bad: 1}', object_pairs_hook=hook,
            strict_hooks=True)
        # invalid input: the syntax error surfaces, the hook never runs
        try:
            hjson.loads('{bad: 1} }', object_pairs_hook=hook,
                strict_hooks=True)
        except HjsonDecodeError:
            pass
        else:
            self.fail('expected HjsonDecodeError')

    def test_error_positions_match(self):
        samples = [
            '{a: {b: 1}}\n}',
            '{a: 1}\n{b: 2}',
            'a: {x: 1}\nb: {y: 2}\n}c',
            '{a: "unterminated',
            '[1, 2, }',
        ]
        for s in samples:
            try:
                hjson.loads(s, object_pairs_hook=OrderedDict)
            except HjsonDecodeError as e:
                plain = (e.msg, e.pos, e.end)
            else:
                self.fail('expected HjsonDecodeError for %r' % s)
            try:
                hjson.loads(s, object_pairs_hook=OrderedDict,
                    strict_hooks=True)
            except HjsonDecodeError as e:
                strict = (e.msg, e.pos, e.end)
            else:
                self.fail('expected HjsonDecodeError for %r' % s)
            self.assertEqual(strict, plain)

    def test_blank_and_comment_only(self):
        hook = CountingHook()
        self.assertEqual(self.loads_strict('', hook), {})
        self.assertEqual(self.loads_strict('# only a comment\n', hook), {})
        self.assertEqual(hook.calls, [])

    def test_deep_nesting_and_many_objects(self):
        depth = 100
        s = '[' * depth + '{k: 1}' + ']' * depth
        hook = CountingHook()
        result = self.loads_strict(s, hook)
        self.assertEqual(len(hook.calls), 1)
        node = result
        for _ in range(depth):
            node = node[0]
        self.assertEqual(node, OrderedDict([('k', 1)]))
        many = '[' + ','.join('{k: %d}' % i for i in range(1000)) + ']'
        hook2 = CountingHook()
        result2 = self.loads_strict(many, hook2)
        self.assertEqual(len(hook2.calls), 1000)
        self.assertEqual(result2[999], OrderedDict([('k', 999)]))

    def test_strict_hooks_without_hooks_is_plain(self):
        self.assertEqual(hjson.loads('{a: 1}', strict_hooks=True),
            {'a': 1})
        self.assertRaises(HjsonDecodeError,
            hjson.loads, '{a: 1} }', strict_hooks=True)
