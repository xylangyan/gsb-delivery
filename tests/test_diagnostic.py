import json

import requests

import requests_mock
from requests_mock import adapter
from requests_mock import diagnostic
from requests_mock import exceptions
from . import base


class _LocalHttpServer(object):
    """A tiny localhost HTTP replacement for the replay harness.

    The acceptance example never reaches the network.  It still uses a real
    requests Session, a real HTTP-style response, and actual adapter sends.
    """

    def __init__(self):
        self.hits = []

    def handler(self):
        return self

    def __call__(self, request, context):
        self.hits.append((request.method, request.url))
        return 'local-server'


class QueryOccurrenceTests(base.TestCase):

    def test_query_occurrences_keep_original_positions(self):
        occurrences = diagnostic.parse_query_occurrences(
            'tag=x&tag=x&page=2')

        self.assertEqual([0, 1, 2], [o.index for o in occurrences])
        self.assertEqual([0, 1], [o.name_index for o in
                                  occurrences[:2]])
        self.assertEqual('tag', occurrences[0].name)
        self.assertEqual('tag', occurrences[1].name)
        self.assertEqual('page', occurrences[2].name)

    def test_occurrence_diagnostics_do_not_rerun_matchers(self):
        calls = []

        def check(request):
            calls.append(request.url)
            return False

        matcher = adapter._Matcher(
            'GET',
            'http://example.test/?tag=x&tag=x',
            [],
            complete_qs=True,
            additional_matcher=check,
            request_headers={},
            real_http=False,
            case_sensitive=False)

        request = adapter._RequestObjectProxy._create(
            'GET', 'http://example.test/?tag=x&tag=x')

        record = diagnostic.MatcherCheck(matcher, 0)
        matcher._match(request, record)

        self.assertEqual([request.url], calls)
        self.assertFalse(record.additional_result)
        self.assertEqual(2, len(record.query.occurrences))
        self.assertEqual([0, 1],
                         [o.original_index for o in
                          record.query.occurrences])
        self.assertEqual([0, 1], [o.index for o in record.query.consumed])


class LegacyReplayTests(base.TestCase):

    def test_existing_selection_and_exception_rules_unchanged(self):
        adapter = requests_mock.Adapter()
        session = requests.Session()
        session.mount('mock://', adapter)

        adapter.register_uri('GET', 'mock://example.test/items',
                             text='loose')
        adapter.register_uri('GET',
                             'mock://example.test/items?tag=x',
                             complete_qs=True,
                             text='strict')

        resp = session.get('mock://example.test/items?tag=x')
        self.assertEqual('strict', resp.text)

        with self.assertRaises(exceptions.NoMockAddress):
            session.get('mock://example.test/none')

        self.assertIsNone(adapter.last_diagnostic)
        self.assertEqual([], adapter.diagnostic_history)
        self.assertEqual(2, adapter.call_count)


class AdapterDiagnosticTests(base.TestCase):

    def setUp(self):
        super(AdapterDiagnosticTests, self).setUp()
        self.adapter = requests_mock.Adapter(record_matches=True)
        self.session = requests.Session()
        self.session.mount('mock://', self.adapter)

    def test_opt_in_records_each_adapter_access(self):
        self.adapter.register_uri('GET', 'mock://example.test/',
                                  text='ok')

        resp = self.session.get('mock://example.test/')

        self.assertEqual('ok', resp.text)
        self.assertEqual(1, len(self.adapter.diagnostic_history))
        access = self.adapter.last_diagnostic
        self.assertEqual('response', access.outcome)
        self.assertEqual('mock://example.test/', access.url)
        self.assertEqual(1, len(access.checked))
        self.assertEqual('response', access.checked[0].outcome)
        self.assertIs(resp, access.response)

    def test_recording_off_by_default(self):
        adapter = requests_mock.Adapter()
        session = requests.Session()
        session.mount('mock://', adapter)
        adapter.register_uri('GET', 'mock://example.test/', text='ok')

        resp = session.get('mock://example.test/')

        self.assertEqual('ok', resp.text)
        self.assertEqual([], adapter.diagnostic_history)
        self.assertIsNone(requests_mock.archive_from_response(resp))

    def test_no_match_keeps_checked_evidence(self):
        self.adapter.register_uri('GET', 'mock://example.test/one',
                                  text='one')
        self.adapter.register_uri('GET', 'mock://example.test/two',
                                  text='two')

        with self.assertRaises(exceptions.NoMockAddress):
            self.session.get('mock://example.test/three')

        access = self.adapter.last_diagnostic
        self.assertEqual('no_match', access.outcome)
        self.assertEqual(2, len(access.checked))
        self.assertEqual([1, 0], [c.registration_index for c in
                                  access.checked])

    def test_additional_matcher_exception_keeps_evidence(self):
        class Boom(Exception):
            pass

        def check(request):
            raise Boom('extra failed')

        self.adapter.register_uri('GET', 'mock://example.test/',
                                  additional_matcher=check,
                                  text='ok')

        with self.assertRaises(Boom):
            self.session.get('mock://example.test/')

        check_record = self.adapter.last_diagnostic.checked[0]
        self.assertTrue(check_record.additional_executed)
        self.assertEqual('Boom',
                         check_record.additional_exception_info['type'])
        self.assertEqual('exception', self.adapter.last_diagnostic.outcome)

    def test_response_callback_exception_keeps_evidence(self):
        def text_callback(request, context):
            raise RuntimeError('body failed')

        self.adapter.register_uri('GET', 'mock://example.test/',
                                  text=text_callback)

        with self.assertRaises(RuntimeError):
            self.session.get('mock://example.test/')

        access = self.adapter.last_diagnostic
        self.assertEqual('exception', access.outcome)
        self.assertEqual('exception', access.checked[0].outcome)


class StatefulDiagnosticTests(base.TestCase):

    def setUp(self):
        super(StatefulDiagnosticTests, self).setUp()
        self.adapter = requests_mock.Adapter(record_matches=True)
        self.session = requests.Session()
        self.session.mount('mock://', self.adapter)

        self.calls = []

        def once_false(request):
            self.calls.append(request.url)
            return False

        self.matcher = self.adapter.register_uri(
            'GET',
            'mock://example.test/items?tag=x&tag=x',
            complete_qs=True,
            additional_matcher=once_false,
            text='strict')

    def test_strict_match_runs_additional_only_once(self):
        with self.assertRaises(exceptions.NoMockAddress):
            self.session.get('mock://example.test/items?tag=x&tag=x')

        access = self.adapter.last_diagnostic
        check = access.checked[0]
        self.assertEqual(['mock://example.test/items?tag=x&tag=x'],
                         self.calls)
        self.assertTrue(check.additional_executed)
        self.assertFalse(check.additional_result)
        self.assertEqual(0, self.matcher.call_count)

        # Reading the evidence must not run the stateful callback again.
        archive = access.as_dict()
        json.dumps(archive)
        self.assertEqual(['mock://example.test/items?tag=x&tag=x'],
                         self.calls)
        for occurrence in archive['checked'][0]['query']['occurrences']:
            self.assertEqual('x', occurrence['value'])

    def test_short_request_rejects_before_additional(self):
        url = 'mock://example.test/items?tag=x&tag=x&page=2'
        with self.assertRaises(exceptions.NoMockAddress):
            self.session.get(url)

        access = self.adapter.last_diagnostic
        check = access.checked[0]
        self.assertEqual([], self.calls)
        self.assertFalse(check.additional_executed)
        self.assertFalse(check.query.complete_qs_satisfied)
        self.assertFalse(check.query.matched)


class NestedRedirectDiagnosticTests(base.TestCase):

    def _run(self):
        base_url = 'http://example.test'
        entries = base_url + '/entries?tag=x&tag=x'
        short = base_url + '/entries?tag=x&tag=x&page=2'
        target = base_url + '/target?tag=x&tag=x'

        local = _LocalHttpServer()

        with requests_mock.Mocker(request_diagnostics=True) as outer:
            outer.get(base_url + '/entries',
                      status_code=302,
                      headers={'Location': target},
                      text='')
            state = {'calls': []}

            def strict_extra(request):
                state['calls'].append(request.url)
                return False

            with requests_mock.Mocker(request_diagnostics=True,
                                      real_http=True) as inner:
                inner.get(target, text=local)

                inner.get(entries,
                          complete_qs=True,
                          additional_matcher=strict_extra,
                          text='strict')

                long_resp = requests.get(entries)
                short_resp = requests.get(short)

                return long_resp, short_resp, state['calls'], outer, inner

    def test_two_layer_redirect_archive(self):
        long_resp, short_resp, calls, outer, inner = self._run()

        self.assertEqual(200, long_resp.status_code)
        self.assertEqual('local-server', long_resp.text)
        self.assertEqual([302], [r.status_code for r in long_resp.history])

        self.assertEqual(['http://example.test/entries?tag=x&tag=x'],
                         calls)
        self.assertEqual(200, short_resp.status_code)
        self.assertEqual('local-server', short_resp.text)

        long_archive = requests_mock.archive_from_response(long_resp)
        short_archive = requests_mock.archive_from_response(short_resp)

        self.assertNotEqual(long_archive['chain_id'],
                            short_archive['chain_id'])
        self.assertEqual(3, len(short_archive['accesses']))
        self.assertEqual(2, short_archive['hops'])

        accesses = long_archive['accesses']
        self.assertEqual(3, len(accesses))

        first = accesses[0]
        self.assertEqual(0, first['hop'])
        self.assertEqual('no_match', first['outcome'])
        self.assertEqual(1, first['checked'][0]['registration_index'])
        self.assertTrue(first['checked'][0]['additional_executed'])
        self.assertFalse(first['checked'][0]['additional_result'])
        self.assertEqual([0, 1],
                         [o['original_index'] for o in
                          first['checked'][0]['query']['consumed']])

        second = accesses[1]
        self.assertEqual(0, second['hop'])
        self.assertEqual('response', second['outcome'])
        self.assertEqual(302, second['status_code'])
        self.assertEqual(first['global_index'], second['handoff_from'])
        self.assertTrue(second['same_request'])

        third = accesses[2]
        self.assertEqual(1, third['hop'])
        self.assertEqual('response', third['outcome'])
        self.assertEqual(200, third['status_code'])
        self.assertEqual(second['global_index'], third['redirected_from'])
        self.assertFalse(third['same_request'])
        self.assertEqual(0, third['matcher_index'])

        self.assertEqual(2, long_archive['hops'])
        self.assertEqual(200, long_archive['response']['status_code'])
        self.assertEqual(302,
                         long_archive['response']['history'][0]['status_code'])

        # The short request did not run the strict branch's callback; its
        # diagnostic decision cannot be borrowed from the earlier URL shape.
        short_inner = [a for a in short_archive['accesses']
                       if a['adapter_id'] ==
                       inner.diagnostic_history[-1].adapter_id]
        strict_short = [a for a in short_inner
                        if a['hop'] == 0][0]
        self.assertFalse(strict_short['checked'][0]['additional_executed'])
        self.assertFalse(
            strict_short['checked'][0]['query']['complete_qs_satisfied'])

        self.assertEqual(2, len(outer.diagnostic_history))
        self.assertEqual(4, len(inner.diagnostic_history))
