# -*- coding: utf-8 -*-

import json
import threading
import unittest
import urllib.error
import urllib.parse
from io import StringIO
from urllib.request import Request

import SPARQLWrapper.Wrapper as _victim
from SPARQLWrapper import JSON, XML, SPARQLWrapper
from SPARQLWrapper.Wrapper import (
    NegotiationError,
    REASON_CONTENT_TYPE_NOT_ALLOWED,
    REASON_HTTP_ERROR,
    REASON_MALFORMED_BODY,
    REASON_NO_CONTENT_TYPE,
    REASON_WRONG_RESULT_KIND,
)

ENDPOINT = "http://example.org/sparql"

SELECT_JSON_EMPTY = json.dumps(
    {"head": {"vars": ["s"]}, "results": {"bindings": []}}
)
SELECT_JSON_ROW = json.dumps(
    {
        "head": {"vars": ["s"]},
        "results": {
            "bindings": [
                {"s": {"type": "uri", "value": "http://example.org/row"}}
            ]
        },
    }
)
ASK_JSON_FALSE = json.dumps({"head": {}, "boolean": False})
SELECT_XML_EMPTY = (
    '<?xml version="1.0"?>'
    '<sparql xmlns="http://www.w3.org/2005/sparql-results#">'
    "<head><vars><var>s</var></vars></head><results/></sparql>"
)
ASK_XML_FALSE = (
    '<?xml version="1.0"?>'
    '<sparql xmlns="http://www.w3.org/2005/sparql-results#">'
    "<head/><boolean>false</boolean></sparql>"
)


class FakeResponse:
    def __init__(self, body, content_type, url="http://example.org/sparql"):
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.content_type = content_type
        self.url = url
        self.read_count = 0
        self.position = 0

    def info(self):
        headers = {}
        if self.content_type is not None:
            headers["Content-Type"] = self.content_type
        return headers

    def geturl(self):
        return self.url

    def getcode(self):
        return 200

    def read(self, amount=None):
        self.read_count += 1
        if amount is None:
            chunk = self.body[self.position :]
            self.position = len(self.body)
            return chunk
        chunk = self.body[self.position : self.position + amount]
        self.position += len(chunk)
        return chunk


def request_accept(request):
    return request.get_header("Accept") or ""


def request_query(request):
    if request.get_method() == "GET":
        parsed = urllib.parse.parse_qs(
            urllib.parse.urlparse(request.get_full_url()).query
        )
    else:
        parsed = urllib.parse.parse_qs(request.data.decode("ascii"))
    return parsed.get("query", [""])[0]


def request_params(request):
    if request.get_method() == "GET":
        return urllib.parse.parse_qs(urllib.parse.urlparse(request.get_full_url()).query)
    return urllib.parse.parse_qs(request.data.decode("ascii"))


class NegotiationTestCase(unittest.TestCase):
    def setUp(self):
        self.original_opener = _victim.urlopener

    def tearDown(self):
        _victim.urlopener = self.original_opener

    def make_wrapper(self, formats=None, query="SELECT ?s WHERE { ?s ?p ?o }"):
        wrapper = SPARQLWrapper(ENDPOINT)
        wrapper.setQuery(query)
        if formats is not None:
            wrapper.setNegotiationFormats(formats)
        return wrapper

    def test_json_then_xml_fallback_on_ask_wrong_kind(self):
        calls = []

        def opener(request):
            calls.append(request_accept(request))
            if "sparql-results+json" in request_accept(request):
                # A well-formed SELECT table is the wrong result kind for an ASK.
                return FakeResponse(SELECT_JSON_EMPTY, "application/sparql-results+json")
            return FakeResponse(ASK_XML_FALSE, "application/sparql-results+xml")

        _victim.urlopener = opener
        wrapper = self.make_wrapper([JSON, XML], query="ASK { ?s ?p ?o }")
        result = wrapper.query()

        self.assertEqual(2, len(result.attempts))
        self.assertEqual(JSON, result.attempts[0].format)
        self.assertFalse(result.attempts[0].accepted)
        self.assertEqual(REASON_WRONG_RESULT_KIND, result.attempts[0].reason)
        self.assertEqual(XML, result.attempts[1].format)
        self.assertTrue(result.attempts[1].accepted)
        self.assertEqual("application/sparql-results+xml", result.attempts[1].content_type)

        document = result.convert()
        boolean = document.getElementsByTagName("boolean")[0]
        self.assertEqual("false", boolean.firstChild.data)

    def test_ask_false_and_empty_select_are_accepted(self):
        def opener(request):
            accept = request_accept(request)
            if "sparql-results+json" in accept:
                return FakeResponse(ASK_JSON_FALSE, "application/sparql-results+json")
            return FakeResponse(ASK_XML_FALSE, "application/sparql-results+xml")

        _victim.urlopener = opener
        wrapper = self.make_wrapper([JSON, XML], query="ASK { ?s ?p ?o }")
        result = wrapper.query()
        self.assertEqual(1, len(result.attempts))
        self.assertTrue(result.attempts[0].accepted)
        self.assertEqual({"head": {}, "boolean": False}, result.convert())

        def select_opener(request):
            return FakeResponse(SELECT_JSON_EMPTY, "application/sparql-results+json")

        _victim.urlopener = select_opener
        wrapper = self.make_wrapper([JSON, XML])
        result = wrapper.query()
        self.assertTrue(result.attempts[0].accepted)
        self.assertEqual([], result.convert()["results"]["bindings"])

    def test_preference_reorders_but_does_not_override_explicit_order(self):
        formats = [XML, JSON]

        def opener(request):
            return FakeResponse(SELECT_JSON_EMPTY, "application/sparql-results+json")

        _victim.urlopener = opener
        wrapper = self.make_wrapper(formats)
        first = wrapper.query()
        # The caller's order is respected until a format has been accepted.
        self.assertEqual(XML, first.attempts[0].format)
        # The endpoint chose another allowed format; it is validated and recorded.
        self.assertEqual(JSON, first.attempts[0].response_format)
        self.assertTrue(first.attempts[0].accepted)

        # The accepted actual format is promoted ahead of the caller order.
        second = wrapper.query()
        self.assertEqual(JSON, second.attempts[0].format)
        self.assertTrue(second.attempts[0].accepted)

    def test_server_selected_other_allowed_format_is_accounted(self):
        def opener(request):
            return FakeResponse(SELECT_XML_EMPTY, "application/sparql-results+xml")

        _victim.urlopener = opener
        wrapper = self.make_wrapper([JSON, XML])
        result = wrapper.query()
        self.assertEqual(1, len(result.attempts))
        self.assertEqual(JSON, result.attempts[0].format)
        self.assertEqual(XML, result.attempts[0].response_format)
        self.assertTrue(result.attempts[0].accepted)

        # The accepted actual format becomes the preference.
        result = wrapper.query()
        self.assertEqual(XML, result.attempts[0].format)

    def test_missing_content_type_aborts(self):
        _victim.urlopener = lambda request: FakeResponse(SELECT_JSON_EMPTY, None)
        wrapper = self.make_wrapper([JSON, XML])
        with self.assertRaises(NegotiationError) as caught:
            wrapper.query()
        self.assertEqual(REASON_NO_CONTENT_TYPE, caught.exception.reason)
        self.assertEqual(1, len(caught.exception.attempts))

    def test_disallowed_content_type_aborts(self):
        _victim.urlopener = lambda request: FakeResponse(SELECT_JSON_EMPTY, "text/html")
        wrapper = self.make_wrapper([JSON, XML])
        with self.assertRaises(NegotiationError) as caught:
            wrapper.query()
        self.assertEqual(REASON_CONTENT_TYPE_NOT_ALLOWED, caught.exception.reason)
        self.assertEqual(1, len(caught.exception.attempts))

    def test_content_type_outside_caller_list_aborts(self):
        wrapper = self.make_wrapper([JSON])
        _victim.urlopener = lambda request: FakeResponse(
            SELECT_XML_EMPTY, "application/sparql-results+xml"
        )
        with self.assertRaises(NegotiationError) as caught:
            wrapper.query()
        self.assertEqual(REASON_CONTENT_TYPE_NOT_ALLOWED, caught.exception.reason)

    def test_malformed_body_is_not_retried(self):
        calls = []

        def opener(request):
            calls.append(request_accept(request))
            return FakeResponse('{"head": ', "application/sparql-results+json")

        _victim.urlopener = opener
        wrapper = self.make_wrapper([JSON, XML])
        with self.assertRaises(NegotiationError) as caught:
            wrapper.query()
        self.assertEqual(1, len(calls))
        self.assertEqual(1, len(caught.exception.attempts))
        self.assertEqual(REASON_MALFORMED_BODY, caught.exception.reason)

    def test_http_error_other_than_406_aborts(self):
        calls = []

        def opener(request):
            calls.append(request_accept(request))
            raise urllib.error.HTTPError(
                request.get_full_url(), 500, "Internal", {}, StringIO("<html>boom</html>")
            )

        _victim.urlopener = opener
        wrapper = self.make_wrapper([JSON, XML])
        with self.assertRaises(NegotiationError) as caught:
            wrapper.query()
        self.assertEqual(1, len(calls))
        self.assertEqual(REASON_HTTP_ERROR, caught.exception.reason)

    def test_reader_is_single_pass(self):
        _victim.urlopener = lambda request: FakeResponse(
            SELECT_JSON_EMPTY, "application/sparql-results+json"
        )
        wrapper = self.make_wrapper([JSON, XML])
        result = wrapper.query()
        parsed = result.convert()
        self.assertEqual([], parsed["results"]["bindings"])
        # Second read yields nothing: the body was consumed exactly once.
        self.assertEqual(b"", result.response.read())


class NegotiationConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.original_opener = _victim.urlopener

    def tearDown(self):
        _victim.urlopener = self.original_opener

    def test_overlapping_queries_keep_their_own_snapshot_and_sequence(self):
        old_json_blocked = threading.Event()
        old_json_release = threading.Event()
        sent = []
        lock = threading.Lock()

        def opener(request):
            query = request_query(request)
            accept = request_accept(request)
            with lock:
                sent.append(
                    {
                        "query": query,
                        "method": request.get_method(),
                        "params": request_params(request),
                        "accept": accept,
                    }
                )
            if query.startswith("SELECT ?old"):
                if "sparql-results+json" in accept:
                    old_json_blocked.set()
                    old_json_release.wait(5)
                    raise urllib.error.HTTPError(
                        request.get_full_url(),
                        406,
                        "Not Acceptable",
                        {"Content-Type": "text/html"},
                        StringIO("nope"),
                    )
                return FakeResponse(SELECT_XML_EMPTY, "application/sparql-results+xml")
            return FakeResponse(SELECT_JSON_EMPTY, "application/sparql-results+json")

        _victim.urlopener = opener
        wrapper = SPARQLWrapper(ENDPOINT)
        wrapper.setNegotiationFormats([JSON, XML])
        wrapper.setQuery("SELECT ?old WHERE { ?old ?p ?o }")
        wrapper.addParameter("default-graph-uri", "http://example.org/old-graph")

        old_result = {}
        old_errors = []

        def run_old():
            try:
                old_result["value"] = wrapper.query()
            except Exception as error:  # pragma: no cover - failure diagnostics
                old_errors.append(error)

        old_thread = threading.Thread(target=run_old)
        old_thread.start()
        self.assertTrue(old_json_blocked.wait(5))

        # The same wrapper is reused for a newer logical query.
        wrapper.setMethod("POST")
        wrapper.clearParameter("default-graph-uri")
        wrapper.addParameter("default-graph-uri", "http://example.org/new-graph")
        wrapper.setQuery("SELECT ?new WHERE { ?new ?p ?o }")
        new_result = wrapper.query()

        self.assertEqual(1, len(new_result.attempts))
        self.assertTrue(new_result.attempts[0].accepted)
        self.assertEqual(JSON, new_result.attempts[0].format)

        old_json_release.set()
        old_thread.join(5)
        self.assertFalse(old_thread.is_alive())
        self.assertEqual([], old_errors)

        old = old_result["value"]
        self.assertEqual(2, len(old.attempts))
        self.assertEqual(JSON, old.attempts[0].format)
        self.assertFalse(old.attempts[0].accepted)
        self.assertEqual(XML, old.attempts[1].format)
        self.assertTrue(old.attempts[1].accepted)
        self.assertEqual(XML, old.responseFormat)

        old_xml = [
            item
            for item in sent
            if item["query"].startswith("SELECT ?old")
            and "sparql-results+xml" in item["accept"]
        ]
        self.assertEqual(1, len(old_xml))
        self.assertEqual("GET", old_xml[0]["method"])
        self.assertEqual(
            ["http://example.org/old-graph"], old_xml[0]["params"].get("default-graph-uri")
        )

        # The newer accepted JSON preference must not be replaced by the older query.
        third = wrapper.query()
        self.assertEqual(JSON, third.attempts[0].format)
        self.assertTrue(third.attempts[0].accepted)

    def test_ask_success_keeps_select_preference(self):
        _victim.urlopener = lambda request: FakeResponse(
            SELECT_JSON_EMPTY, "application/sparql-results+json"
        )
        wrapper = SPARQLWrapper(ENDPOINT)
        wrapper.setNegotiationFormats([JSON, XML])
        wrapper.setQuery("SELECT ?s WHERE { ?s ?p ?o }")
        first = wrapper.query()
        self.assertEqual(JSON, first.attempts[0].format)

        calls = []

        def ask_opener(request):
            accept = request_accept(request)
            calls.append(accept)
            if "sparql-results+json" in accept:
                # A well-formed SELECT table is the wrong place for an ASK answer.
                return FakeResponse(SELECT_JSON_EMPTY, "application/sparql-results+json")
            return FakeResponse(ASK_XML_FALSE, "application/sparql-results+xml")

        _victim.urlopener = ask_opener
        wrapper.setQuery("ASK { ?s ?p ?o }")
        ask = wrapper.query()
        self.assertEqual(2, len(ask.attempts))
        self.assertEqual(REASON_WRONG_RESULT_KIND, ask.attempts[0].reason)
        self.assertEqual(XML, ask.attempts[1].format)

        # SELECT's accepted JSON preference survived the ASK's XML success.
        _victim.urlopener = lambda request: FakeResponse(
            SELECT_JSON_EMPTY, "application/sparql-results+json"
        )
        wrapper.setQuery("SELECT ?s WHERE { ?s ?p ?o }")
        again = wrapper.query()
        self.assertEqual(JSON, again.attempts[0].format)

    def test_malformed_first_body_preserves_preference(self):
        _victim.urlopener = lambda request: FakeResponse(
            SELECT_JSON_EMPTY, "application/sparql-results+json"
        )
        wrapper = SPARQLWrapper(ENDPOINT)
        wrapper.setNegotiationFormats([JSON, XML])
        wrapper.setQuery("SELECT ?s WHERE { ?s ?p ?o }")
        wrapper.query()

        calls = []

        def bad_opener(request):
            calls.append(request_accept(request))
            return FakeResponse('{"head": ', "application/sparql-results+json")

        _victim.urlopener = bad_opener
        with self.assertRaises(NegotiationError) as caught:
            wrapper.query()
        self.assertEqual(1, len(calls))
        self.assertEqual(REASON_MALFORMED_BODY, caught.exception.reason)
        self.assertEqual(JSON, caught.exception.attempts[0].format)

        _victim.urlopener = lambda request: FakeResponse(
            SELECT_JSON_EMPTY, "application/sparql-results+json"
        )
        after = wrapper.query()
        self.assertEqual(JSON, after.attempts[0].format)
        self.assertTrue(after.attempts[0].accepted)


if __name__ == "__main__":
    unittest.main()
