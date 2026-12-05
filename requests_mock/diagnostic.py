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

"""Optional records describing how an adapter selected a response.

The records deliberately contain the results that were observed while a
request was being dispatched.  They never re-run matchers or additional
callbacks, so reading an archive cannot change stateful matching behaviour.
"""

import itertools
import threading
import urllib.parse
import weakref


_chain_ids = itertools.count(1)
_thread_state = threading.local()
_active_diagnostic_mockers = weakref.WeakSet()


def register_active_mocker(mocker):
    _active_diagnostic_mockers.add(mocker)


def unregister_active_mocker(mocker):
    _active_diagnostic_mockers.discard(mocker)


def recording_requested():
    """Return True if an active mocker has requested diagnostics."""
    for mocker in list(_active_diagnostic_mockers):
        if getattr(mocker, '_request_diagnostics', False):
            return True
    return False


def parse_query_occurrences(query):
    """Return query values in their original string order.

    ``urllib.parse.parse_qsl`` keeps the order of duplicate parameters while
    returning them as pairs.  The pair position is therefore the original
    occurrence number even when a name appears more than once.
    """
    if not query:
        return []

    occurrences = []
    name_counts = {}
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    for i, (name, value) in enumerate(pairs):
        name_index = name_counts.get(name, 0)
        name_counts[name] = name_index + 1
        occurrences.append(QueryOccurrence(i, name, value,
                                           name_index=name_index))
    return occurrences


class QueryOccurrence(object):
    """A single value in a query string, including its original position."""

    def __init__(self, index, name, value, name_index=None):
        self.index = index
        self.original_index = index
        self.position = index
        self.name_index = index if name_index is None else name_index
        self.occurrence_index = self.name_index
        self.name = name
        self.value = value
        self.consumed = False

    def copy(self):
        occurrence = QueryOccurrence(self.index, self.name, self.value,
                                     name_index=self.name_index)
        occurrence.consumed = self.consumed
        return occurrence

    def __repr__(self):
        return ('QueryOccurrence(index=%r, name=%r, value=%r, consumed=%r)'
                % (self.index, self.name, self.value, self.consumed))

    def as_dict(self):
        return {
            'index': self.index,
            'original_index': self.original_index,
            'position': self.position,
            'name_index': self.name_index,
            'occurrence_index': self.occurrence_index,
            'name': self.name,
            'value': self.value,
            'consumed': self.consumed,
        }


class QueryCheck(object):
    """Query-string evidence produced while one matcher URL was checked."""

    def __init__(self, query, matcher_query, complete_qs,
                 occurrences=None):
        self.query = query
        self.matcher_query = matcher_query
        self.complete_qs = complete_qs
        self.occurrences = occurrences or []
        self.consumed = []
        self.remaining = []
        self.matched = None
        self.complete_qs_satisfied = None
        self.reason = None

    def copy_for_match(self):
        occurrences = [o.copy() for o in self.occurrences]
        return QueryCheck(self.query, self.matcher_query,
                          self.complete_qs, occurrences)

    def consume(self, occurrence):
        occurrence.consumed = True
        self.consumed.append(occurrence)

    def finish(self):
        self.remaining = [o for o in self.occurrences if not o.consumed]

    def __repr__(self):
        return ('QueryCheck(matched=%r, consumed=%r, remaining=%r)'
                % (self.matched, self.consumed, self.remaining))

    def as_dict(self):
        return {
            'query': self.query,
            'matcher_query': self.matcher_query,
            'complete_qs': self.complete_qs,
            'matched': self.matched,
            'complete_qs_satisfied': self.complete_qs_satisfied,
            'reason': self.reason,
            'occurrences': [o.as_dict() for o in self.occurrences],
            'consumed': [o.as_dict() for o in self.consumed],
            'remaining': [o.as_dict() for o in self.remaining],
        }


class MatcherCheck(object):
    """The result of one registration checked for one adapter access."""

    def __init__(self, matcher, registration_index=None):
        self.matcher = matcher
        self.registration_index = registration_index
        self.registration = matcher
        self.is_registered = hasattr(matcher, '_method')
        self.method = getattr(matcher, '_method', None)
        self.url = getattr(matcher, '_url', None)
        self.complete_qs = getattr(matcher, '_complete_qs', None)
        self.request_headers = getattr(matcher, '_request_headers', {})
        self.real_http = getattr(matcher, '_real_http', False)
        self.registration_call_count = getattr(matcher, 'call_count', None)

        self.method_matched = None
        self.url_matched = None
        self.headers_matched = None
        self.query = None
        self.additional_matcher = getattr(matcher, '_additional_matcher', None)
        self.additional_executed = False
        self.additional_result = None
        self.additional_exception = None

        self.matched = None
        self.outcome = None
        self.response_matcher = None
        self.response_index = None
        self.response = None
        self.exception = None

    @property
    def additional_error(self):
        return self.additional_exception

    @property
    def exception_info(self):
        return _exception_dict(self.exception)

    @property
    def additional_exception_info(self):
        return _exception_dict(self.additional_exception)

    def __repr__(self):
        return ('MatcherCheck(index=%r, matched=%r, outcome=%r)'
                % (self.registration_index, self.matched, self.outcome))

    def as_dict(self):
        return {
            'registration_index': self.registration_index,
            'is_registered': self.is_registered,
            'method': self.method,
            'url': self.url,
            'complete_qs': self.complete_qs,
            'request_headers': dict(self.request_headers or {}),
            'real_http': self.real_http,
            'registration_call_count': self.registration_call_count,
            'method_matched': self.method_matched,
            'url_matched': self.url_matched,
            'query_matched':
                self.query.matched if self.query is not None else None,
            'headers_matched': self.headers_matched,
            'additional_executed': self.additional_executed,
            'additional_result': self.additional_result,
            'additional_exception':
                _exception_dict(self.additional_exception),
            'matched': self.matched,
            'outcome': self.outcome,
            'response_index': self.response_index,
            'response_status':
                getattr(self.response, 'status_code', None),
            'exception': _exception_dict(self.exception),
            'query': self.query.as_dict() if self.query is not None else None,
        }


class AdapterAccess(object):
    """One actual call to an adapter's send method."""

    def __init__(self, adapter, request, chain, hop, access_index,
                 global_index, prepared_request=None):
        self.adapter = adapter
        self.adapter_id = getattr(adapter, '_diagnostic_id', None)
        self.adapter_name = getattr(adapter, '_diagnostic_name', None)
        self.request = request
        self.prepared_request = (
            prepared_request if prepared_request is not None else request)
        self.method = getattr(request, 'method', None)
        self.url = getattr(request, 'url', None)
        self.chain = chain
        self.hop = hop
        self.access_index = access_index
        self.global_index = global_index

        self.checked = []
        self.outcome = None
        self.response = None
        self.exception = None
        self.matcher = None
        self.response_index = None
        self.response_matcher = None
        self.connection = adapter

        self.previous_access = None
        self.handoff_from = None
        self.handoff_to = None
        self.same_request = False
        self.redirected_from = None
        self.history_index = None

    @property
    def checked_matchers(self):
        return self.checked

    @property
    def matchers_checked(self):
        return self.checked

    @property
    def adopted_response(self):
        return self.response

    @property
    def response_source(self):
        return self.response

    @property
    def result(self):
        return self.outcome

    @property
    def status_code(self):
        return getattr(self.response, 'status_code', None)

    @property
    def registration_index(self):
        return getattr(self.matcher, '_registration_index', None)

    @property
    def registration(self):
        return self.matcher

    def __repr__(self):
        return ('AdapterAccess(hop=%r, access=%r, adapter=%r, outcome=%r)'
                % (self.hop, self.access_index, self.adapter_id,
                   self.outcome))

    def as_dict(self):
        return {
            'adapter_id': self.adapter_id,
            'adapter_name': self.adapter_name,
            'method': self.method,
            'url': self.url,
            'hop': self.hop,
            'access_index': self.access_index,
            'global_index': self.global_index,
            'outcome': self.outcome,
            'status_code': self.status_code,
            'matcher_index': self.registration_index,
            'response_index': self.response_index,
            'exception': _exception_dict(self.exception),
            'same_request': self.same_request,
            'handoff_from':
                self.handoff_from.global_index
                if self.handoff_from is not None else None,
            'handoff_to':
                self.handoff_to.global_index
                if self.handoff_to is not None else None,
            'redirected_from':
                self.redirected_from.global_index
                if self.redirected_from is not None else None,
            'history_index': self.history_index,
            'checked': [check.as_dict() for check in self.checked],
        }


class DiagnosticChain(object):
    """All adapter accesses connected to one top-level request."""

    def __init__(self):
        self.chain_id = next(_chain_ids)
        self.hops = []
        self.accesses = []
        self.complete = False
        self.exception = None

    def add_hop(self, hop):
        self.hops.append(hop)

    def add_access(self, access):
        self.accesses.append(access)

    def for_hop(self, hop):
        return [access for access in self.accesses if access.hop == hop]

    def hop_for(self, hop):
        for item in self.hops:
            if item.hop == hop:
                return item
        return None

    def by_global_index(self, index):
        for access in self.accesses:
            if access.global_index == index:
                return access
        return None

    def __iter__(self):
        return iter(self.accesses)

    def __len__(self):
        return len(self.accesses)

    def __repr__(self):
        return ('DiagnosticChain(chain_id=%r, hops=%r, accesses=%r)'
                % (self.chain_id, len(self.hops), len(self.accesses)))

    def as_dict(self):
        return {
            'chain_id': self.chain_id,
            'hops': len(self.hops),
            'complete': self.complete,
            'exception': _exception_dict(self.exception),
            'accesses': [access.as_dict() for access in self.accesses],
        }


def _associate_response(request, chain):
    try:
        request._diagnostic_chain = chain
    except (AttributeError, TypeError):
        pass


def attach_chain(prepared_request, chain):
    """Attach the diagnostic chain to the prepared request for later lookup."""
    _associate_response(prepared_request, chain)


def chain_for(request):
    """Return a chain previously attached to a request object."""
    chain = getattr(request, '_diagnostic_chain', None)
    if chain is not None:
        return chain

    proxy = getattr(request, 'request', None)
    return getattr(proxy, '_diagnostic_chain', None)


def chain_for_response(response):
    """Find the diagnostic chain for a ``requests.Response``.

    The chain is attached to both the prepared request and proxy while the
    request was in flight, so this only reads saved state.
    """
    chain = chain_for(getattr(response, 'request', None))
    if chain is not None:
        return chain

    return chain_for(response)


def archive_from_response(response):
    """Return a serializable diagnostic archive for a response.

    This is opt-in: if diagnostics were not enabled the response carries no
    chain and ``None`` is returned.  The function never calls matchers or
    additional matcher callbacks.
    """
    chain = chain_for_response(response)
    if chain is None:
        return None

    archive = chain.as_dict()
    archive['response'] = {
        'status_code': getattr(response, 'status_code', None),
        'url': getattr(response, 'url', None),
        'history': [
            {
                'status_code': getattr(item, 'status_code', None),
                'url': getattr(item, 'url', None),
                'location': (getattr(item, 'headers', {}) or {}).get(
                    'Location'),
            }
            for item in getattr(response, 'history', []) or []
        ],
    }
    return archive


class _Hop(object):
    """The send context shared by handoffs for one logical request."""

    def __init__(self, chain, hop, request, parent=None):
        self.chain = chain
        self.hop = hop
        self.request = request
        self.parent = parent
        self.accesses = []
        self.closed = False
        chain.add_hop(self)

    def record_access(self, access):
        access.hop = self.hop
        access.access_index = len(self.accesses)
        access.global_index = len(self.chain.accesses)
        access.chain = self.chain

        if self.parent is not None and self.parent.accesses:
            access.redirected_from = self.parent.accesses[-1]

        self.accesses.append(access)
        self.chain.add_access(access)
        return access


def begin_session():
    """Start the diagnostic scope for one top-level ``Session.send`` call."""
    depth = getattr(_thread_state, 'session_depth', 0)
    if depth == 0:
        _thread_state.session_chain = DiagnosticChain()
        _thread_state.session_recording = recording_requested()
        _thread_state.session_hop = None
        _thread_state.session_closed_hop = None

    _thread_state.session_depth = depth + 1
    return depth == 0


def end_session(owns_session, exception=None):
    """End a diagnostic session scope, closing the current logical hop."""
    depth = getattr(_thread_state, 'session_depth', 0)
    if depth <= 0:
        return

    _thread_state.session_depth = depth - 1
    if depth != 1 or not owns_session:
        return

    hop = getattr(_thread_state, 'session_hop', None)
    if hop is not None:
        hop.closed = True

    chain = getattr(_thread_state, 'session_chain', None)
    if chain is not None:
        chain.complete = exception is None
        if exception is not None:
            chain.exception = exception

    _thread_state.session_hop = None
    _thread_state.session_chain = None
    _thread_state.session_recording = False
    _thread_state.session_closed_hop = None


def session_is_recording():
    return bool(getattr(_thread_state, 'session_recording', False))


def session_chain():
    return getattr(_thread_state, 'session_chain', None)


def begin_send(request):
    """Start or reuse the diagnostic hop for a send call.

    Returns ``(hop, owns_hop)``.  A call that hands the same prepared request
    to another mocker reuses the current hop.  A request created for a redirect
    is a new prepared request and therefore starts the next hop.
    """
    session_depth = getattr(_thread_state, 'session_depth', 0)
    current = None
    if session_depth:
        current = getattr(_thread_state, 'session_hop', None)
    else:
        current = getattr(_thread_state, 'hop', None)

    if (current is not None and current.request is request and
            not current.closed):
        return current, False

    if session_depth:
        chain = getattr(_thread_state, 'session_chain', None)
        if chain is None:
            chain = DiagnosticChain()
            _thread_state.session_chain = chain
        hop_number = (current.hop + 1) if current is not None else 0
        hop = _Hop(chain, hop_number, request, parent=current)
        _thread_state.session_hop = hop
        return hop, False

    chain = current.chain if current is not None else DiagnosticChain()
    hop_number = (current.hop + 1) if current is not None else 0
    hop = _Hop(chain, hop_number, request, parent=current)
    _thread_state.hop = hop
    return hop, True


def end_send(hop, owns_hop):
    if not owns_hop:
        return

    hop.closed = True
    parent = hop.parent
    if parent is not None:
        _thread_state.hop = parent
    elif getattr(_thread_state, 'hop', None) is hop:
        del _thread_state.hop


def current_hop():
    return getattr(_thread_state, 'hop', None)


def _exception_dict(exc):
    if exc is None:
        return None

    return {
        'type': type(exc).__name__,
        'message': str(exc),
    }


__all__ = [
    'AdapterAccess',
    'DiagnosticChain',
    'MatcherCheck',
    'QueryCheck',
    'QueryOccurrence',
    'parse_query_occurrences',
]
