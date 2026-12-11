# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026-2026 The Radicale sync client authors
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

"""HTTP transports for sync-collection REPORT requests."""

import base64
import contextlib
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

SYNC_COLLECTION_TEMPLATE = """\
<?xml version="1.0" encoding="utf-8" ?>
<sync-collection xmlns="DAV:">
    <prop>
        <getetag />
        <calendar-data xmlns="urn:ietf:params:xml:ns:caldav" />
    </prop>
    <sync-token><![CDATA[{token}]]></sync-token>
</sync-collection>"""


@dataclass
class RawResponse:
    """What the server returned for one REPORT, before any interpretation."""

    status: int
    body: str
    round_tag: str = ""


class Transport:
    """Interface every transport implements."""

    def send_report(self, collection_url: str, token: str,
                    round_tag: str) -> RawResponse:
        raise NotImplementedError


class UrllibTransport(Transport):
    """Transport talking to a real Radicale server over HTTP(S)."""

    def __init__(self, login: str = "", password: str = "",
                 timeout: float = 30.0,
                 opener: Optional[
                     Callable[[urllib.request.Request], Any]
                 ] = None) -> None:
        self._login = login
        self._password = password
        self._timeout = timeout
        self._opener = opener

    def send_report(self, collection_url: str, token: str,
                    round_tag: str) -> RawResponse:
        data = SYNC_COLLECTION_TEMPLATE.format(token=token).encode("utf-8")
        request = urllib.request.Request(
            collection_url, data=data, method="REPORT",
            headers={"Content-Type": "text/xml; charset=utf-8",
                     "Depth": "0"})
        if self._login:
            credentials = base64.b64encode(
                ("%s:%s" % (self._login, self._password)).encode()
            ).decode("ascii")
            request.add_header("Authorization", "Basic " + credentials)
        try:
            if self._opener is not None:
                response = self._opener(request)
            else:
                response = urllib.request.urlopen(  # nosec B310 - user URL
                    request, timeout=self._timeout)
            with contextlib.closing(response):
                body = response.read().decode("utf-8")
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as e:
            with contextlib.closing(e):
                body = e.read().decode("utf-8")
            status = e.code
        return RawResponse(status=status, body=body, round_tag=round_tag)


class ScriptedTransport(Transport):
    """Deterministic transport for tests and fault injection.

    Each queued response is either a :class:`RawResponse` returned in order,
    or a callable receiving ``(collection_url, token, round_tag)`` and
    returning one. Exhausting the queue raises instead of silently replaying
    an old response.
    """

    def __init__(self, responses: Optional[List[object]] = None) -> None:
        self._responses: List[object] = list(responses or [])
        self.requests: List[tuple] = []

    def enqueue(self, response: object) -> None:
        self._responses.append(response)

    def send_report(self, collection_url: str, token: str,
                    round_tag: str) -> RawResponse:
        self.requests.append((collection_url, token, round_tag))
        if not self._responses:
            raise RuntimeError(
                "ScriptedTransport has no response left for round %r" %
                round_tag)
        response = self._responses.pop(0)
        if callable(response):
            response = response(collection_url, token, round_tag)
        if not isinstance(response, RawResponse):
            raise TypeError("scripted response must be a RawResponse")
        return response
