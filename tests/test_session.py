import threading
import unittest

import jmespath
from jmespath import functions


class PauseControl(object):
    def __init__(self):
        self.reached = threading.Event()
        self.resume = threading.Event()


class VocabFunctions(functions.Functions):
    """Custom functions that read vocabularies through the session."""

    def __init__(self, session, pause=None):
        self.session = session
        self.pause = pause
        self.options = None
        self.audit_count = 0
        self.nested_expression = 'fallback_lookup(@)'

    @functions.signature({'types': ['string']})
    def _func_lookup(self, name):
        value = self.session.reader.get(name)
        if value is not None:
            return value
        if self.pause is not None:
            self.pause.reached.set()
            self.pause.resume.wait(10)
        return jmespath.search(self.nested_expression, name, self.options)

    @functions.signature({'types': ['string']})
    def _func_fallback_lookup(self, name):
        return self.session.reader.get(name, vocabulary='fallback')

    @functions.signature({'types': []})
    def _func_probe(self, value):
        return value

    @functions.signature({'types': []})
    def _func_audit(self, value):
        self.audit_count += 1
        return value


class BaseSessionTest(unittest.TestCase):
    reusable = ['lookup', 'fallback_lookup', 'probe']

    def make_session(self, default=None, fallback=None, pause=None):
        session = jmespath.QuerySession(reusable_functions=self.reusable)
        if default is not None:
            session.set_vocabulary(default, 'default')
        if fallback is not None:
            session.set_vocabulary(fallback, 'fallback')
        funcs = VocabFunctions(session, pause=pause)
        options = jmespath.Options(custom_functions=funcs, session=session)
        funcs.options = options
        return session, funcs, options


class TestQuerySession(BaseSessionTest):
    def test_basic_reuse_across_searches(self):
        session, funcs, options = self.make_session(
            default={'A': 'local-a'})
        result1 = jmespath.search("lookup('A')", {}, options)
        result2 = jmespath.search("lookup('A')", {}, options)
        self.assertEqual(result1, 'local-a')
        self.assertEqual(result2, 'local-a')
        self.assertEqual(session.call_counts['lookup'], 1)
        self.assertEqual(session.cache_hits, 1)

    def test_unrelated_entry_does_not_invalidate(self):
        # Adding an entry for another key must not cause product A
        # to be looked up again.
        session, funcs, options = self.make_session(
            default={}, fallback={'A': 'fallback-a'})
        self.assertEqual(jmespath.search("lookup('A')", {}, options),
                         'fallback-a')
        session.update_vocabulary({'B': 'other-store-b'})
        self.assertEqual(jmespath.search("lookup('A')", {}, options),
                         'fallback-a')
        self.assertEqual(session.call_counts['lookup'], 1)
        self.assertEqual(session.cache_hits, 1)

    def test_new_entry_for_previously_missing_key_invalidates(self):
        # A was missing, so the fallback result was cached.  Once A
        # appears in the local vocabulary, the old fallback result
        # must be invalidated.
        session, funcs, options = self.make_session(
            default={}, fallback={'A': 'fallback-a'})
        self.assertEqual(jmespath.search("lookup('A')", {}, options),
                         'fallback-a')
        session.update_vocabulary({'A': 'local-a'})
        self.assertEqual(jmespath.search("lookup('A')", {}, options),
                         'local-a')
        self.assertEqual(session.call_counts['lookup'], 2)

    def test_missing_key_read_is_recorded(self):
        session, funcs, options = self.make_session(
            default={}, fallback={'A': 'fallback-a'})
        version = session.version
        jmespath.search("lookup('A')", {}, options)
        reads = [r for r in session.access_log
                 if r.vocabulary == 'default' and r.key == 'A']
        self.assertEqual(len(reads), 1)
        self.assertFalse(reads[0].found)
        self.assertEqual(reads[0].version, version)

    def test_access_log_records_keys_versions_and_counts(self):
        session, funcs, options = self.make_session(
            default={'A': 'local-a', 'B': 'local-b'})
        version = session.version
        jmespath.search("lookup('A')", {}, options)
        jmespath.search("lookup('B')", {}, options)
        log = session.access_log
        self.assertEqual(
            [(r.vocabulary, r.key, r.version, r.found) for r in log],
            [('default', 'A', version, True),
             ('default', 'B', version, True)])
        self.assertEqual(session.call_counts,
                         {'lookup': 2})

    def test_undeclared_functions_run_per_evaluation(self):
        session, funcs, options = self.make_session(default={})
        jmespath.search('audit(`1`)', {}, options)
        jmespath.search('audit(`1`)', {}, options)
        jmespath.search('audit(`1`)', {}, options)
        self.assertEqual(funcs.audit_count, 3)
        self.assertEqual(session.call_counts['audit'], 3)

    def test_audit_inside_reusable_outer_is_not_swallowed(self):
        # The outer lookup is declared reusable, but its evaluation
        # calls the non-reusable audit function on the nested path.
        # Reusing the outer result must not swallow the next audit.
        session, funcs, options = self.make_session(
            default={}, fallback={'A': 'fallback-a'})
        funcs.nested_expression = 'audit(fallback_lookup(@))'
        result1 = jmespath.search("lookup('A')", {}, options)
        result2 = jmespath.search("lookup('A')", {}, options)
        self.assertEqual(result1, 'fallback-a')
        self.assertEqual(result2, 'fallback-a')
        self.assertEqual(funcs.audit_count, 2)
        self.assertEqual(session.call_counts['lookup'], 2)
        # The inner reusable function itself is still cached.
        self.assertEqual(session.call_counts['fallback_lookup'], 1)

    def test_number_one_and_boolean_true_are_distinct_calls(self):
        session, funcs, options = self.make_session()
        self.assertEqual(jmespath.search('probe(`1`)', {}, options), 1)
        self.assertEqual(jmespath.search('probe(`true`)', {}, options), True)
        self.assertEqual(jmespath.search('probe(`1`)', {}, options), 1)
        self.assertEqual(jmespath.search('probe(`true`)', {}, options), True)
        self.assertEqual(session.call_counts['probe'], 2)
        self.assertEqual(session.cache_hits, 2)

    def test_object_key_order_does_not_matter(self):
        session, funcs, options = self.make_session()
        first = jmespath.search('probe({a: `1`, b: `2`})', {}, options)
        second = jmespath.search('probe({b: `2`, a: `1`})', {}, options)
        self.assertEqual(first, {'a': 1, 'b': 2})
        self.assertEqual(second, {'a': 1, 'b': 2})
        self.assertEqual(session.call_counts['probe'], 1)

    def test_vocabulary_value_one_vs_true_invalidates(self):
        session, funcs, options = self.make_session(default={'A': 1})
        self.assertEqual(jmespath.search("lookup('A')", {}, options), 1)
        session.update_vocabulary({'A': True})
        self.assertEqual(jmespath.search("lookup('A')", {}, options), True)
        self.assertEqual(session.call_counts['lookup'], 2)

    def test_short_circuit_or_does_not_evaluate_rhs(self):
        session, funcs, options = self.make_session(
            default={'A': 'local-a', 'B': 'local-b'})
        result = jmespath.search("lookup('A') || lookup('B')", {}, options)
        self.assertEqual(result, 'local-a')
        self.assertEqual(session.call_counts['lookup'], 1)
        self.assertEqual([r.key for r in session.access_log], ['A'])

    def test_short_circuit_and_does_not_evaluate_rhs(self):
        session, funcs, options = self.make_session()
        result = jmespath.search('probe(`""`) && probe(`true`)', {}, options)
        self.assertEqual(result, '')
        self.assertEqual(session.call_counts['probe'], 1)

    def test_compiled_object_interface_unchanged(self):
        compiled = jmespath.compile('foo.bar')
        self.assertEqual(compiled.search({'foo': {'bar': 1}}), 1)
        self.assertEqual(jmespath.search('foo.bar', {'foo': {'bar': 2}}), 2)

    def test_compiled_object_with_session(self):
        session, funcs, options = self.make_session(
            default={'A': 'local-a'})
        compiled = jmespath.compile("lookup('A')")
        self.assertEqual(compiled.search({}, options=options), 'local-a')
        self.assertEqual(compiled.search({}, options=options), 'local-a')
        self.assertEqual(session.call_counts['lookup'], 1)

    def test_search_without_session_is_unaffected(self):
        session, funcs, options = self.make_session(
            default={'A': 'local-a'})
        plain = jmespath.Options(custom_functions=funcs)
        # Without a session on the options, no caching takes place.
        jmespath.search('probe(`1`)', {}, plain)
        jmespath.search('probe(`1`)', {}, plain)
        self.assertNotIn('probe', session.call_counts)

    def test_paused_query_keeps_old_generation(self):
        # The first query is paused after finding A missing, before
        # its nested search.  A new generation and a new outer query
        # happen meanwhile.  The first query's nested search must
        # still see the old generation, the new query only the new
        # one, and the late-finishing old query must not let a later
        # query get back the old result.
        pause = PauseControl()
        session, funcs, options = self.make_session(
            default={}, fallback={'A': 'fallback-v1'}, pause=pause)
        old_version = session.version
        results = {}
        errors = []

        def run_first():
            try:
                results['first'] = jmespath.search(
                    "lookup('A')", {}, options)
            except Exception as e:
                errors.append(e)

        thread = threading.Thread(target=run_first)
        thread.start()
        self.assertTrue(pause.reached.wait(10))
        session.update_vocabulary({'A': 'local-v2'})
        new_version = session.version
        results['second'] = jmespath.search("lookup('A')", {}, options)
        pause.resume.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        # The first-started query still saw the old generation in its
        # nested search; the new query only saw the new generation.
        self.assertEqual(results['first'], 'fallback-v1')
        self.assertEqual(results['second'], 'local-v2')
        # The nested read participated in the old generation even
        # though it happened after the update was published.
        fallback_reads = [r for r in session.access_log
                          if r.vocabulary == 'fallback']
        self.assertEqual([r.version for r in fallback_reads],
                         [old_version])
        default_reads = [r for r in session.access_log
                         if r.vocabulary == 'default']
        self.assertEqual(
            [(r.key, r.version, r.found) for r in default_reads],
            [('A', old_version, False), ('A', new_version, True)])
        # Even though the old query finished last, a later query must
        # not get back the old result.
        self.assertEqual(jmespath.search("lookup('A')", {}, options),
                         'local-v2')
        self.assertEqual(session.call_counts['lookup'], 2)


if __name__ == '__main__':
    unittest.main()
