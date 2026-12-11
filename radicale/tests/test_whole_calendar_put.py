# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026-2026 oliviasculley <olivia@sculley.dev>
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

"""A whole-calendar PUT answers with the stored ETag and keeps sync deltas.

A whole-calendar upload replaces the collection directory. The response has
to name the collection as stored, and a client that synced before the upload
must see only the resources that actually changed.
"""

import os
import xml.etree.ElementTree as ET

from radicale import xmlutils
from radicale.tests import BaseTest

SYNC_COLLECTION = """<?xml version="1.0" encoding="utf-8" ?>
<sync-collection xmlns="DAV:">
  <prop><getetag /></prop>
  %s
</sync-collection>"""


def _event(uid, start, end, summary=None):
    return (
        "BEGIN:VEVENT\r\nUID:%s\r\nDTSTAMP:20261212T000000Z\r\n"
        "DTSTART:%s\r\nDTEND:%s\r\nSUMMARY:%s\r\n"
        "END:VEVENT\r\n" % (uid, start, end, summary or uid))


def _calendar(*events):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
        + "".join(events) + "END:VCALENDAR\r\n")


def _override(uid, recurrence_id, start, end, status=None):
    status_line = "STATUS:%s\r\n" % status if status else ""
    return (
        "BEGIN:VEVENT\r\nUID:%s\r\nRECURRENCE-ID:%s\r\n"
        "DTSTAMP:20261212T000000Z\r\nDTSTART:%s\r\nDTEND:%s\r\n"
        "%sEND:VEVENT\r\n" % (uid, recurrence_id, start, end, status_line))


class TestWholeCalendarPut(BaseTest):

    def setup_method(self):
        super().setup_method()
        rights = os.path.join(self.colpath, "rights")
        with open(rights, "w", encoding="utf-8") as handle:
            handle.write("[all]\nuser: .*\ncollection: .*\npermissions: RrWw\n")
        self.configure({
            "auth": {"type": "none", "delay": "0"},
            "rights": {"type": "from_file", "file": rights},
            "server": {"delay_on_error": "0"},
        })
        self.mkcalendar("/calendar.ics/")

    def _sync(self, token=None):
        token_xml = ("<sync-token><![CDATA[%s]]></sync-token>" % token
                     if token else "<sync-token />")
        _, _, answer = self.request(
            "REPORT", "/calendar.ics/", SYNC_COLLECTION % token_xml,
            check=207)
        root = ET.fromstring(answer)
        responses = {}
        for response in root.findall(xmlutils.make_clark("D:response")):
            href = response.find(xmlutils.make_clark("D:href")).text
            etag = response.find(".//" + xmlutils.make_clark("D:getetag"))
            responses[href] = etag.text if etag is not None else 404
        token = root.find(xmlutils.make_clark("D:sync-token")).text
        return token, responses

    def _freebusy(self, start, end):
        query = (
            '<?xml version="1.0" encoding="utf-8" ?>'
            '<C:free-busy-query xmlns:C="urn:ietf:params:xml:ns:caldav">'
            '<C:time-range start="%s" end="%s"/>'
            '</C:free-busy-query>' % (start, end))
        _, _, answer = self.request(
            "REPORT", "/calendar.ics/", query, check=200)
        return [line for line in answer.splitlines()
                if line.startswith("FREEBUSY")]

    def test_create_and_replace_answer_the_stored_etag(self):
        """The ETag of the answer describes the stored collection.

        Creating a calendar used to answer with an empty ETag, and
        replacing one used to echo the If-Match that guarded the request.
        """
        _, headers, _ = self.request(
            "PUT", "/calendar.ics/", _calendar(
                _event("alpha", "20261214T090000Z", "20261214T100000Z")),
            check=201)
        created = headers["ETag"]
        _, get_headers, _ = self.request("GET", "/calendar.ics/", check=200)
        assert created == get_headers["ETag"]

        _, headers, _ = self.request(
            "PUT", "/calendar.ics/", _calendar(
                _event("alpha", "20261214T140000Z", "20261214T150000Z")),
            check=201, http_if_match=created)
        replaced = headers["ETag"]
        assert replaced != created
        _, get_headers, _ = self.request("GET", "/calendar.ics/", check=200)
        assert replaced == get_headers["ETag"]

    def test_replace_syncs_only_the_changed_resource(self):
        """An independent resource keeps its ETag across a whole upload.

        The later upload cancels one occurrence of a series and leaves the
        second event untouched, so a client that already has the second
        event does not need to fetch it again.
        """
        series = _event("jia", "20261214T090000Z", "20261214T100000Z")
        series = series.replace(
            "END:VEVENT\r\n", "RRULE:FREQ=DAILY;COUNT=5\r\nEND:VEVENT\r\n")
        independent = _event("yi", "20261214T160000Z", "20261214T170000Z")
        _, headers, _ = self.request(
            "PUT", "/calendar.ics/", _calendar(series, independent),
            check=201)
        assert headers["ETag"]
        token, responses = self._sync()
        assert set(responses) == {"/calendar.ics/jia.ics",
                                  "/calendar.ics/yi.ics"}
        series_etag = responses["/calendar.ics/jia.ics"]
        independent_etag = responses["/calendar.ics/yi.ics"]

        cancelled = _override(
            "jia", "20261214T090000Z", "20261214T090000Z",
            "20261214T100000Z", "CANCELLED")
        _, headers, _ = self.request(
            "PUT", "/calendar.ics/", _calendar(series, cancelled, independent),
            check=201, http_if_match=headers["ETag"])
        assert headers["ETag"]
        _, responses = self._sync(token)
        assert set(responses) == {"/calendar.ics/jia.ics"}
        assert responses["/calendar.ics/jia.ics"] != series_etag

        _, headers, _ = self.request(
            "GET", "/calendar.ics/jia.ics", check=200)
        assert headers["ETag"] == responses["/calendar.ics/jia.ics"]
        _, headers, _ = self.request(
            "GET", "/calendar.ics/yi.ics", check=200)
        assert headers["ETag"] == independent_etag

    def test_replace_reports_a_removed_resource_as_deleted(self):
        """A resource missing from the new upload is a sync deletion.

        The client that synced before the upload gets a 404 for the removed
        href and no response for the resource that stayed.
        """
        kept = _event("kept", "20261214T090000Z", "20261214T100000Z")
        removed = _event("removed", "20261214T160000Z", "20261214T170000Z")
        self.request("PUT", "/calendar.ics/", _calendar(kept, removed),
                     check=201)
        token, responses = self._sync()
        assert set(responses) == {"/calendar.ics/kept.ics",
                                  "/calendar.ics/removed.ics"}

        self.request("PUT", "/calendar.ics/", _calendar(kept), check=201)
        _, responses = self._sync(token)
        assert responses == {"/calendar.ics/removed.ics": 404}

    def test_cancelled_occurrence_frees_the_day_and_keeps_the_series(self):
        """A cancellation leaves the day bookable and later occurrences busy."""
        series = _event("jia", "20261214T090000Z", "20261214T100000Z")
        series = series.replace(
            "END:VEVENT\r\n", "RRULE:FREQ=DAILY;COUNT=5\r\nEND:VEVENT\r\n")
        cancelled = _override(
            "jia", "20261214T090000Z", "20261214T090000Z",
            "20261214T100000Z", "CANCELLED")
        self.request("PUT", "/calendar.ics/", _calendar(series), check=201)
        assert self._freebusy("20261214T000000Z", "20261215T000000Z") == [
            "FREEBUSY;FBTYPE=BUSY:20261214T090000Z/20261214T100000Z"]

        self.request("PUT", "/calendar.ics/", _calendar(series, cancelled),
                     check=201)
        first_day = self._freebusy("20261214T000000Z", "20261215T000000Z")
        assert not any("FBTYPE=BUSY" in line for line in first_day)
        second_day = self._freebusy("20261215T000000Z", "20261216T000000Z")
        assert ("FREEBUSY;FBTYPE=BUSY:20261215T090000Z/"
                "20261215T100000Z") in second_day
