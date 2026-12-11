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

"""Parsing of Radicale sync-collection responses.

Radicale answers a successful sync-collection REPORT with HTTP 207 and a
``DAV:multistatus`` document whose first child is the current
``DAV:sync-token``, followed by one ``DAV:response`` per changed member.
A member that still exists carries a 200 propstat with ``getetag`` and the
requested body property; a deleted member carries a direct 404 status (see
``radicale/app/report.py`` and ``radicale/storage/multifilesystem/sync.py``).

An expired or unknown sync token is answered with HTTP 403 and a
``DAV:error`` document containing ``DAV:valid-sync-token``.
"""

from typing import List, Optional, Tuple

import defusedxml.ElementTree as DefusedET

from syncclient.model import STATUS_DELETED, STATUS_PRESENT, ChangeEntry
from syncclient.transport import RawResponse

DAV_NS = "{DAV:}"
CAL_NS = "{urn:ietf:params:xml:ns:caldav}"
CARD_NS = "{urn:ietf:params:xml:ns:carddav}"

BODY_TAGS = (CAL_NS + "calendar-data", CARD_NS + "address-data")


class InvalidResponseError(ValueError):
    """The server response could not be interpreted."""


def _parse_status(text: Optional[str]) -> int:
    if not text or not text.startswith("HTTP/"):
        raise InvalidResponseError("malformed DAV:status: %r" % text)
    try:
        return int(text.split(" ", 2)[1])
    except (IndexError, ValueError) as exc:
        raise InvalidResponseError("malformed DAV:status: %r" % text) from exc


def is_token_expired(response: RawResponse) -> bool:
    if response.status != 403:
        return False
    try:
        root = DefusedET.fromstring(response.body)
    except DefusedET.ParseError:
        return False
    return root.tag == DAV_NS + "error" and root.find(
        DAV_NS + "valid-sync-token") is not None


def parse_sync_response(
        response: RawResponse) -> Tuple[str, List[ChangeEntry]]:
    """Return ``(current_sync_token, changes)`` from a 207 multistatus."""
    if response.status != 207:
        raise InvalidResponseError(
            "unexpected HTTP status %d for sync-collection" % response.status)
    try:
        root = DefusedET.fromstring(response.body)
    except DefusedET.ParseError as exc:
        raise InvalidResponseError("response is not valid XML: %s" % exc) \
            from exc
    if root.tag != DAV_NS + "multistatus":
        raise InvalidResponseError(
            "expected DAV:multistatus, got %r" % root.tag)
    token_element = root.find(DAV_NS + "sync-token")
    if token_element is None or not (token_element.text or "").strip():
        raise InvalidResponseError("response lacks a DAV:sync-token")
    current_token = token_element.text.strip()

    entries: List[ChangeEntry] = []
    for response_element in root.findall(DAV_NS + "response"):
        href_element = response_element.find(DAV_NS + "href")
        if href_element is None or not (href_element.text or "").strip():
            raise InvalidResponseError("response entry lacks a DAV:href")
        href = href_element.text.strip()
        direct_status = response_element.find(DAV_NS + "status")
        if direct_status is not None:
            status = _parse_status(direct_status.text)
            if status != STATUS_DELETED:
                raise InvalidResponseError(
                    "unexpected direct status %d for %r" % (status, href))
            entries.append(ChangeEntry(href=href, status=status))
            continue
        entry = _parse_present_entry(response_element, href)
        entries.append(entry)
    return current_token, entries


def _parse_present_entry(response_element: "DefusedET.Element",
                         href: str) -> ChangeEntry:
    etag = ""
    data: Optional[str] = None
    prop_status: Optional[int] = None
    for propstat in response_element.findall(DAV_NS + "propstat"):
        status_element = propstat.find(DAV_NS + "status")
        prop_status = _parse_status(
            status_element.text if status_element is not None else None)
        if prop_status != STATUS_PRESENT:
            continue
        prop = propstat.find(DAV_NS + "prop")
        if prop is None:
            continue
        etag_element = prop.find(DAV_NS + "getetag")
        if etag_element is not None and etag_element.text:
            etag = etag_element.text.strip()
        for body_tag in BODY_TAGS:
            body_element = prop.find(body_tag)
            if body_element is not None and body_element.text is not None:
                data = body_element.text
    if prop_status != STATUS_PRESENT:
        raise InvalidResponseError("member %r has no 200 propstat" % href)
    if not etag:
        raise InvalidResponseError("member %r has no DAV:getetag" % href)
    if data is None:
        raise InvalidResponseError("member %r has no body property" % href)
    return ChangeEntry(href=href, status=STATUS_PRESENT, etag=etag, data=data)
