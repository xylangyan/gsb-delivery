# -*- coding: utf-8 -*-

"""
SPARQL Wrapper exceptions

..
  Developers involved:

  * Ivan Herman <http://www.ivan-herman.net>
  * Sergio Fernández <http://www.wikier.org>
  * Carlos Tejo Alonso <http://www.dayures.net>
  * Alexey Zakhlestin <https://indeyets.ru/>

  Organizations involved:

  * `World Wide Web Consortium <http://www.w3.org>`_
  * `Foundation CTIC <http://www.fundacionctic.org/>`_

  :license: `W3C® Software notice and license <http://www.w3.org/Consortium/Legal/copyright-software>`_

"""

from typing import Optional

import urllib.error


class SPARQLWrapperException(Exception):
    """
    Base class for SPARQL Wrapper exceptions
    """

    msg = "an exception has occurred"

    def __init__(self, response: Optional[bytes] = None):
        """
        :param string response: The server response
        """
        if response:
            formatted_msg = "%s: %s. \n\nResponse:\n%r" % (
                self.__class__.__name__,
                self.msg,
                response,
            )
        else:
            formatted_msg = "%s: %s." % (self.__class__.__name__, self.msg)

        super(SPARQLWrapperException, self).__init__(formatted_msg)


class EndPointInternalError(SPARQLWrapperException):
    """
    Exception type for Internal Server Error responses. Usually HTTP response status code ``500``.
    """

    msg = "The endpoint returned the HTTP status code 500"


class QueryBadFormed(SPARQLWrapperException):
    """
    Query Bad Formed exception. Usually HTTP response status code ``400``.
    """

    msg = "A bad request has been sent to the endpoint: probably the SPARQL query is badly formed"


class EndPointNotFound(SPARQLWrapperException):
    """
    End Point Not Found exception. Usually HTTP response status code ``404``.
    """

    msg = "It was not possible to connect to the given endpoint: check it is correct"


class Unauthorized(SPARQLWrapperException):
    """
    Access is denied due to invalid credentials (unauthorized). Usually HTTP response status code ``401``.

    .. versionadded:: 1.8.2
    """

    msg = "Access to that endpoint is denied due to invalid credentials (unauthorized). Check the credentials"


class URITooLong(SPARQLWrapperException):
    """
    The URI requested by the client is longer than the server is willing to interpret. Usually HTTP response
    status code ``414``.

    .. versionadded:: 1.8.3
    """

    msg = (
        "The URI requested by the client is longer than the server is willing to interpret. "
        "Check if the request was sent using GET method instead of POST method."
    )


class NegotiationError(SPARQLWrapperException):
    """
    A negotiated query could not obtain an acceptable SPARQL Results response.

    The :attr:`reason` attribute contains a stable machine-readable reason, while
    :attr:`detail` contains a human-readable explanation.  The :attr:`attempts`
    attribute is the ordered receipt of every HTTP request that was sent.

    .. versionadded:: 2.0.1
    """

    msg = "No acceptable response could be obtained during format negotiation"

    def __init__(
        self,
        detail: Optional[str] = None,
        attempts: Optional[list] = None,
        reason: Optional[str] = None,
        response: Optional[bytes] = None,
    ):
        super().__init__(response)
        self.reason = reason
        self.detail = detail
        self.attempts = list(attempts or ())
        self.receipt = self.attempts

    def __str__(self) -> str:
        base = super().__str__()
        if self.reason or self.detail:
            return "%s [%s] %s" % (base, self.reason or "", self.detail or "")
        return base


# HTTP failures encountered while negotiating remain compatible with the legacy
# exception hierarchy, so existing callers keep catching the same classes.
class NegotiationHTTPError(NegotiationError, SPARQLWrapperException):
    """Negotiated request aborted because of an HTTP status error."""

    def __init__(self, code: int, payload: Optional[bytes], detail: str, attempts: list):
        NegotiationError.__init__(
            self,
            detail=detail,
            attempts=attempts,
            reason="http-error",
            response=payload,
        )
        self.code = code
        self.status = code

    def __str__(self) -> str:
        return "HTTP status %s: %s" % (self.code, self.detail)


class NegotiationQueryBadFormed(NegotiationHTTPError, QueryBadFormed):
    """Negotiated request aborted by HTTP ``400``."""

    def __init__(self, payload: Optional[bytes], detail: str, attempts: list):
        NegotiationHTTPError.__init__(self, 400, payload, detail, attempts)
        self.reason = "http-error"


class NegotiationUnauthorized(NegotiationHTTPError, Unauthorized):
    """Negotiated request aborted by HTTP ``401``."""

    def __init__(self, payload: Optional[bytes], detail: str, attempts: list):
        NegotiationHTTPError.__init__(self, 401, payload, detail, attempts)


class NegotiationEndPointNotFound(NegotiationHTTPError, EndPointNotFound):
    """Negotiated request aborted by HTTP ``404``."""

    def __init__(self, payload: Optional[bytes], detail: str, attempts: list):
        NegotiationHTTPError.__init__(self, 404, payload, detail, attempts)


class NegotiationURITooLong(NegotiationHTTPError, URITooLong):
    """Negotiated request aborted by HTTP ``414``."""

    def __init__(self, payload: Optional[bytes], detail: str, attempts: list):
        NegotiationHTTPError.__init__(self, 414, payload, detail, attempts)


class NegotiationEndPointInternalError(NegotiationHTTPError, EndPointInternalError):
    """Negotiated request aborted by HTTP ``500``."""

    def __init__(self, payload: Optional[bytes], detail: str, attempts: list):
        NegotiationHTTPError.__init__(self, 500, payload, detail, attempts)


class NegotiationNetworkError(NegotiationError, urllib.error.URLError):
    """Negotiated request aborted by a network/transport failure."""

    def __init__(self, error: object, attempts: list):
        NegotiationError.__init__(
            self,
            detail="Network error while contacting the endpoint: %r" % (error,),
            attempts=attempts,
            reason="network-error",
        )
        self.error = error

    def __str__(self) -> str:
        return self.detail or NegotiationError.msg


# Convenient aliases, so callers can use the name that best matches their code.
NegotiationFailed = NegotiationError
SPARQLNegotiationError = NegotiationError
