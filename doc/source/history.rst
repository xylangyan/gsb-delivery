===============
Request History
===============

The object returned from creating a mock or registering a URI in an adapter is capable of tracking and querying the history of requests that this mock responded to.

Called
======

The easiest way to test if a request hit the adapter is to simply check the :py:attr:`called` property or the :py:attr:`call_count` property.

.. doctest::

    >>> import requests
    >>> import requests_mock

    >>> with requests_mock.mock() as m:
    ...     m.get('http://test.com', text='resp')
    ...     resp = requests.get('http://test.com')
    ...
    >>> m.called
    True
    >>> m.call_count
    1

Request Objects
===============

The history of objects that passed through the `mocker`/`adapter` can also be retrieved.

.. doctest::

    >>> history = m.request_history
    >>> len(history)
    1
    >>> history[0].method
    'GET'
    >>> history[0].url
    'http://test.com/'

The alias `last_request` is also available for the last request to go through the mocker.

This request object is a wrapper around a standard :py:class:`requests.Request` object with some additional information that make the interface more workable (as users do not generally deal with the :py:class:`~requests.Request` object).

These additions include:

:text: The data of the request converted into a unicode string.
:json: The data of the request loaded from json into python objects.
:qs: The query string of the request. See :py:func:`urllib.parse.parse_qs` for information on the return format.
:hostname: The host name that the request was sent to.
:port: The port the request was sent to.

.. doctest::

    >>> m.last_request.scheme
    'http'
    >>> m.last_request.hostname
    'test.com'

The following parameters of the :py:func:`requests.request` call are also exposed via the request object:

:timeout: How long to wait for the server to send data before giving up.
:allow_redirects: Set to :py:const:`True` if POST/PUT/DELETE redirect following is allowed.
:proxies: Dictionary mapping protocol to the URL of the proxy.
:verify: Whether the SSL certificate will be verified.
:cert: The client certificate or cert/key tuple for this request.

Note: That the default values of these attributes are the values that are passed to the adapter and not what is passed to the request method. This means that the default for :py:attr:`allow_redirects` is :py:const:`None` (even though that is interpretted as :py:const:`True`) if unset, whereas the default for verify is :py:const:`True`, and the default for proxies is the empty dict.

Reset History
===============

For mocks, adapters, and matchers, the history can be reset. This can be useful when testing complex code with multiple requests.

For mocks, use the :py:meth:`reset_mock` method.

.. doctest::

    >>> m.called
    True
    >>> m.reset_mock()
    >>> m.called
    False
    >>> m.call_count
    0

For adapters and matchers, there is a :py:meth:`reset` method. Resetting the adapter also resets the associated matchers.

.. doctest::

    >>> adapter = requests_mock.adapter.Adapter()
    >>> matcher = adapter.register_uri('GET', 'mock://test.com', text='resp')
    >>> session = requests.Session()
    >>> session.mount('mock://', adapter)
    >>> session.get('mock://test.com')
    >>> adapter.called
    True
    >>> adapter.reset()
    >>> adapter.called
    False
    >>> matcher.called  # Reset adapter also resets associated matchers
    False

However, resetting the matcher does not reset the adapter.

.. doctest::

    >>> session.get('mock://test.com')
    >>> matcher.called
    True
    >>> matcher.reset()
    >>> matcher.called
    False
    >>> adapter.called  # Reset matcher does not reset adapter
    True

Diagnostic Records
==================

Replay problems often need to explain why one registration won and another
one did not, especially when several mockers are nested.  Diagnostics are
opt-in and do not change the normal registration selection or exception
behaviour.

Enable them for an adapter or mocker:

.. code-block:: python

    adapter = requests_mock.Adapter(record_matches=True)
    # or
    with requests_mock.Mocker(request_diagnostics=True) as m:
        ...

Every actual adapter access then appends one record to
``adapter.diagnostic_history`` (also proxied as
``mocker.diagnostic_history``).  Each record contains:

- the registrations checked in reverse registration order and the first
  check that rejected it;
- the request query values in original string order, including duplicate
  names, plus which occurrences a matcher consumed and which remain;
- whether an ``additional_matcher`` was actually executed and its result;
- the response actually adopted (and its status), or the exception raised.

The records are observations.  Reading them, or calling
``archive_from_response``, never invokes matchers or additional callbacks a
second time.

.. code-block:: python

    archive = requests_mock.archive_from_response(response)
    json.dumps(archive)

``archive`` is ``None`` when diagnostics were not enabled for that request.

Handoffs and redirects
----------------------

When an inner mocker allows ``real_http=True`` and hands the same request to
an outer mocker, both adapter accesses appear in the same hop.  The later
record has ``same_request`` set and a ``handoff_from`` link.

When requests follows a redirect it creates a new prepared request.  That
access starts the next hop; it has ``redirected_from`` pointing at the prior
hop and is never reported as a handoff of the original request.

Both links use the access's ``global_index`` within the diagnostic chain.
