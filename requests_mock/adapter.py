# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import urllib.parse
import weakref

from requests.adapters import BaseAdapter
from requests.utils import requote_uri

from requests_mock import diagnostic
from requests_mock import exceptions
from requests_mock.request import _RequestObjectProxy
from requests_mock.response import _MatcherResponse

import logging

logger = logging.getLogger(__name__)

try:
    import purl
    purl_types = (purl.URL,)
except ImportError:
    purl = None
    purl_types = ()

ANY = object()


def _registration_index(matcher):
    return getattr(matcher, '_registration_index', None)


class _RequestHistoryTracker(object):

    def __init__(self):
        self.request_history = []

    def _add_to_history(self, request):
        self.request_history.append(request)

    @property
    def last_request(self):
        """Retrieve the latest request sent"""
        try:
            return self.request_history[-1]
        except IndexError:
            return None

    @property
    def called(self):
        return self.call_count > 0

    @property
    def called_once(self):
        return self.call_count == 1

    @property
    def call_count(self):
        return len(self.request_history)

    def reset(self):
        self.request_history = []


class _RunRealHTTP(Exception):
    """A fake exception to jump out of mocking and allow a real request.

    This exception is caught at the mocker level and allows it to execute this
    request through the real requests mechanism rather than the mocker.

    It should never be exposed to a user.
    """


class _Matcher(_RequestHistoryTracker):
    """Contains all the information about a provided URL to match."""

    def __init__(self, method, url, responses, complete_qs, request_headers,
                 additional_matcher, real_http, case_sensitive):
        """
        :param bool complete_qs: Match the entire query string. By default URLs
            match if all the provided matcher query arguments are matched and
            extra query arguments are ignored. Set complete_qs to true to
            require that the entire query string needs to match.
        """
        super(_Matcher, self).__init__()

        self._method = method
        self._url = url
        self._responses = responses
        self._response_sequence = list(responses)
        self._complete_qs = complete_qs
        self._request_headers = request_headers
        self._real_http = real_http
        self._additional_matcher = additional_matcher

        # url can be a regex object or ANY so don't always run urlparse
        if isinstance(url, str):
            url_parts = urllib.parse.urlparse(url)
            self._scheme = url_parts.scheme.lower()
            self._netloc = url_parts.netloc.lower()
            self._path = requote_uri(url_parts.path or '/')
            self._query = url_parts.query

            if not case_sensitive:
                self._path = self._path.lower()
                self._query = self._query.lower()

        elif isinstance(url, purl_types):
            self._scheme = url.scheme()
            self._netloc = url.netloc()
            self._path = url.path()
            self._query = url.query()

            if not case_sensitive:
                self._path = self._path.lower()
                self._query = self._query.lower()

        else:
            self._scheme = None
            self._netloc = None
            self._path = None
            self._query = None

    def _match_method(self, request):
        if self._method is ANY:
            return True

        if request.method.lower() == self._method.lower():
            return True

        return False

    def _match_url(self, request, diagnostic_check=None):
        if self._url is ANY:
            if diagnostic_check is not None:
                diagnostic_check.url_matched = True
            return True

        # regular expression matching
        if hasattr(self._url, 'search'):
            matched = self._url.search(request.url) is not None
            if diagnostic_check is not None:
                diagnostic_check.url_matched = matched
            return matched

        # scheme is always matched case insensitive
        if self._scheme and request.scheme.lower() != self._scheme:
            if diagnostic_check is not None:
                diagnostic_check.url_matched = False
            return False

        # netloc is always matched case insensitive
        if self._netloc and request.netloc.lower() != self._netloc:
            if diagnostic_check is not None:
                diagnostic_check.url_matched = False
            return False

        if (request.path or '/') != self._path:
            if diagnostic_check is not None:
                diagnostic_check.url_matched = False
            return False

        # construct our own qs structure as we remove items from it below
        request_qs = urllib.parse.parse_qs(request.query,
                                           keep_blank_values=True)
        matcher_qs = urllib.parse.parse_qs(self._query, keep_blank_values=True)

        query_check = None
        if diagnostic_check is not None:
            query_check = diagnostic.QueryCheck(
                request.query,
                self._query,
                self._complete_qs,
                diagnostic.parse_query_occurrences(request.query))
            diagnostic_check.query = query_check

        for k, vals in matcher_qs.items():
            for v in vals:
                try:
                    request_qs.get(k, []).remove(v)
                except ValueError:
                    if query_check is not None:
                        query_check.matched = False
                        query_check.reason = 'matcher_value_not_in_request'
                        query_check.finish()
                        diagnostic_check.url_matched = False
                    return False

                if query_check is not None:
                    for occurrence in query_check.occurrences:
                        if (not occurrence.consumed and
                                occurrence.name == k and
                                occurrence.value == v):
                            query_check.consume(occurrence)
                            break

        if self._complete_qs:
            remaining = [v for v in request_qs.values() if v]
            if query_check is not None:
                query_check.complete_qs_satisfied = not remaining
            if remaining:
                if query_check is not None:
                    query_check.matched = False
                    query_check.reason = 'complete_qs_unmatched_values'
                    query_check.finish()
                    diagnostic_check.url_matched = False
                return False

        if query_check is not None:
            query_check.matched = True
            query_check.finish()
            diagnostic_check.url_matched = True

        return True

    def _match_headers(self, request, diagnostic_check=None):
        for k, vals in self._request_headers.items():

            try:
                header = request.headers[k]
            except KeyError:
                # NOTE(jamielennox): This seems to be a requests 1.2/2
                # difference, in 2 they are just whatever the user inputted in
                # 1 they are bytes. Let's optionally handle both and look at
                # removing this when we depend on requests 2.
                if not isinstance(k, str):
                    if diagnostic_check is not None:
                        diagnostic_check.headers_matched = False
                    return False

                try:
                    header = request.headers[k.encode('utf-8')]
                except KeyError:
                    if diagnostic_check is not None:
                        diagnostic_check.headers_matched = False
                    return False

            if header != vals:
                if diagnostic_check is not None:
                    diagnostic_check.headers_matched = False
                return False

        if diagnostic_check is not None:
            diagnostic_check.headers_matched = True

        return True

    def _match_additional(self, request, diagnostic_check=None):
        if callable(self._additional_matcher):
            try:
                result = self._additional_matcher(request)
            except Exception as exc:
                if diagnostic_check is not None:
                    diagnostic_check.additional_executed = True
                    diagnostic_check.additional_exception = exc
                raise

            if diagnostic_check is not None:
                diagnostic_check.additional_executed = True
                diagnostic_check.additional_result = result

            return result

        if self._additional_matcher is not None:
            raise TypeError("Unexpected format of additional matcher.")

        return True

    def _match(self, request, diagnostic_check=None):
        method_matched = self._match_method(request)
        if diagnostic_check is not None:
            diagnostic_check.method_matched = method_matched

        if not method_matched:
            return False

        if not self._match_url(request, diagnostic_check):
            return False

        if not self._match_headers(request, diagnostic_check):
            return False

        return self._match_additional(request, diagnostic_check)

    def __call__(self, request, diagnostic_check=None):
        if not self._match(request, diagnostic_check):
            return None

        # doing this before _add_to_history means real requests are not stored
        # in the request history. I'm not sure what is better here.
        if self._real_http:
            if diagnostic_check is not None:
                diagnostic_check.outcome = 'real_http'
            raise _RunRealHTTP()

        if len(self._responses) > 1:
            response_index = len(self._response_sequence) - len(
                self._responses)
            response_matcher = self._responses.pop(0)
        else:
            response_matcher = self._responses[0]
            response_index = (max(len(self._response_sequence) - 1, 0)
                              if self._response_sequence else 0)

        if diagnostic_check is not None:
            diagnostic_check.matched = True
            diagnostic_check.outcome = 'response'
            diagnostic_check.response_matcher = response_matcher
            diagnostic_check.response_index = response_index

        self._add_to_history(request)
        if diagnostic_check is not None:
            try:
                response = response_matcher.get_response(request)
            except Exception as exc:
                diagnostic_check.exception = exc
                diagnostic_check.outcome = 'exception'
                raise
            diagnostic_check.response = response
            return response

        return response_matcher.get_response(request)


class Adapter(BaseAdapter, _RequestHistoryTracker):
    """A fake adapter than can return predefined responses.

    """
    def __init__(self, case_sensitive=False, record_matches=False):
        super(Adapter, self).__init__()
        self._case_sensitive = case_sensitive
        self._matchers = []
        self._record_matches = record_matches
        self._diagnostic_history = []
        self._diagnostic_id = id(self)
        self._diagnostic_name = None

    @property
    def record_matches(self):
        """Whether every access to this adapter keeps a diagnostic record."""
        return self._record_matches

    @record_matches.setter
    def record_matches(self, value):
        self._record_matches = bool(value)

    @property
    def diagnostic_history(self):
        """All recorded accesses, oldest first."""
        return self._diagnostic_history

    @property
    def diagnostics(self):
        return self._diagnostic_history

    @property
    def last_diagnostic(self):
        try:
            return self._diagnostic_history[-1]
        except IndexError:
            return None

    @property
    def last_chain(self):
        access = self.last_diagnostic
        return access.chain if access is not None else None

    def clear_diagnostics(self):
        self._diagnostic_history = []

    @property
    def diagnostic_archive(self):
        return [access.as_dict() for access in self._diagnostic_history]

    def archive(self):
        return {
            'adapter_id': self._diagnostic_id,
            'accesses': self.diagnostic_archive,
        }

    def send(self, request, **kwargs):
        prepared_request = request
        request = _RequestObjectProxy(request,
                                      case_sensitive=self._case_sensitive,
                                      **kwargs)

        recording = (self._record_matches or
                     diagnostic.session_is_recording())
        hop, owns_hop = diagnostic.begin_send(prepared_request)
        access = None

        try:
            history_index = len(self.request_history)
            self._add_to_history(request)

            if recording:
                access = diagnostic.AdapterAccess(
                    self,
                    request,
                    hop.chain,
                    hop.hop,
                    len(hop.accesses),
                    len(hop.chain.accesses),
                    prepared_request=prepared_request)
                access.history_index = history_index
                access.previous_access = (
                    hop.accesses[-1] if hop.accesses else None)
                if access.previous_access is not None:
                    access.same_request = (
                        access.previous_access.prepared_request is
                        prepared_request)
                    if access.same_request:
                        access.handoff_from = access.previous_access
                        access.previous_access.handoff_to = access
                hop.record_access(access)
                self._diagnostic_history.append(access)
                request._diagnostic = access
                diagnostic.attach_chain(prepared_request, hop.chain)
                diagnostic.attach_chain(request, hop.chain)

            for matcher in reversed(self._matchers):
                check = None
                if access is not None:
                    check = diagnostic.MatcherCheck(
                        matcher,
                        _registration_index(matcher))
                    access.checked.append(check)

                try:
                    if check is not None and hasattr(matcher, '_match'):
                        resp = matcher(request, check)
                    else:
                        resp = matcher(request)
                except Exception as exc:
                    request._matcher = weakref.ref(matcher)
                    if access is not None:
                        if isinstance(exc, _RunRealHTTP):
                            access.outcome = 'handoff'
                        else:
                            access.outcome = 'exception'
                            access.exception = exc
                        if check is not None and check.outcome is None:
                            check.outcome = access.outcome
                            check.exception = exc
                    raise

                if resp is not None:
                    request._matcher = weakref.ref(matcher)
                    resp.connection = self
                    if access is not None:
                        access.outcome = 'response'
                        access.response = resp
                        access.matcher = matcher
                        access.response_index = check.response_index
                        access.response_matcher = check.response_matcher
                        check.matched = True
                        if check.outcome != 'exception':
                            check.outcome = 'response'
                        check.response = resp
                    logger.debug('{} {} {}'.format(request._request.method,
                                                   request._request.url,
                                                   resp.status_code))
                    return resp

                if check is not None:
                    check.outcome = 'no_match'
                    check.matched = False

            if access is not None:
                access.outcome = 'no_match'
            raise exceptions.NoMockAddress(request)
        finally:
            diagnostic.end_send(hop, owns_hop)

    def close(self):
        pass

    def register_uri(self, method, url, response_list=None, **kwargs):
        """Register a new URI match and fake response.

        :param str method: The HTTP method to match.
        :param str url: The URL to match.
        """
        complete_qs = kwargs.pop('complete_qs', False)
        additional_matcher = kwargs.pop('additional_matcher', None)
        request_headers = kwargs.pop('request_headers', {})
        real_http = kwargs.pop('_real_http', False)
        json_encoder = kwargs.pop('json_encoder', None)

        if response_list and kwargs:
            raise RuntimeError('You should specify either a list of '
                               'responses OR response kwargs. Not both.')
        elif real_http and (response_list or kwargs):
            raise RuntimeError('You should specify either response data '
                               'OR real_http. Not both.')
        elif not response_list:
            if json_encoder is not None:
                kwargs['json_encoder'] = json_encoder
            response_list = [] if real_http else [kwargs]

        # NOTE(jamielennox): case_sensitive is not present as a kwarg because i
        # think there would be an edge case where the adapter and register_uri
        # had different values.
        # Ideally case_sensitive would be a value passed to match() however
        # this would change the contract of matchers so we pass ito to the
        # proxy and the matcher separately.
        responses = [_MatcherResponse(**k) for k in response_list]
        matcher = _Matcher(method,
                           url,
                           responses,
                           case_sensitive=self._case_sensitive,
                           complete_qs=complete_qs,
                           additional_matcher=additional_matcher,
                           request_headers=request_headers,
                           real_http=real_http)
        self.add_matcher(matcher)
        return matcher

    def add_matcher(self, matcher):
        """Register a custom matcher.

        A matcher is a callable that takes a `requests.Request` and returns a
        `requests.Response` if it matches or None if not.

        :param callable matcher: The matcher to execute.
        """
        try:
            matcher._registration_index = len(self._matchers)
        except (AttributeError, TypeError):
            pass

        self._matchers.append(matcher)

    def reset(self):
        super(Adapter, self).reset()
        for matcher in self._matchers:
            matcher.reset()


__all__ = ['Adapter']
