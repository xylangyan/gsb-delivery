# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026-2026 jettywang <jettywang@users.noreply.github.com>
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

"""Response-based free-busy regressions.

The two external free-busy endpoints are asserted from the actual calendar
responses (CalDAV free-busy REPORT and the duty-desk ``?view=freebusy`` ICS),
not from the number of text lines:

* a recurring appointment with a same-day override, a tentative appointment
  and maintenance work, across two stored versions, including the stable busy
  VEVENT identity when only a source title changes;
* permission revocation on the Berlin fall-back day (2026-10-25), with a
  recurrence moved to the second repeated local time;
* a 100,000 occurrence series under concurrent wide and narrow requests.

"""

import datetime
import os
import threading
from typing import Dict, List, Optional, Tuple

import pytest
import vobject

from radicale.app import get as app_get
from radicale.app import report as app_report
from radicale.tests import BaseTest
from radicale.tests.helpers import busy_event_uid

UTC = datetime.timezone.utc

# Europe/Berlin with the yearly DST rules: last Sunday of March and October.
BERLIN_VTIMEZONE = """\
BEGIN:VTIMEZONE
TZID:Europe/Berlin
BEGIN:STANDARD
DTSTART:19701025T030000
RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:19700329T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU
TZOFFSETFROM:+0100
TZOFFSETTO:+0200
END:DAYLIGHT
END:VTIMEZONE
"""


def _utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _at(year: int, month: int, day: int, hour: int,
        minute: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, tzinfo=UTC)


def _freebusy_query(start: str, end: str) -> str:
    return """\
<?xml version="1.0" encoding="utf-8" ?>
<C:free-busy-query xmlns:C="urn:ietf:params:xml:ns:caldav">
    <C:time-range start="%s" end="%s"/>
</C:free-busy-query>""" % (start, end)


def _report_periods(test: BaseTest, path: str, start: str, end: str,
                    login: Optional[str] = None
                    ) -> List[Tuple[datetime.datetime, datetime.datetime, str]]:
    kwargs = {"login": login} if login else {}
    status, headers, answer = test.request(
        "REPORT", path, _freebusy_query(start, end), check=200, **kwargs)
    assert headers["Content-Type"].startswith("text/calendar")
    vcalendar = vobject.readOne(answer)
    assert len(vcalendar.vfreebusy_list) == 1
    vfb = vcalendar.vfreebusy
    assert _utc(vfb.dtstart.value) == datetime.datetime.strptime(
        start, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    assert _utc(vfb.dtend.value) == datetime.datetime.strptime(
        end, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    periods: List[Tuple[datetime.datetime, datetime.datetime, str]] = []
    for freebusy in vfb.contents.get("freebusy", []):
        fbtype = freebusy.params.get("FBTYPE", ["BUSY"])[0]
        value_start, value_end = freebusy.value[0]
        if isinstance(value_end, datetime.timedelta):
            value_end = value_start + value_end
        periods.append((_utc(value_start), _utc(value_end), fbtype))
    return periods


def _busy_vevents(test: BaseTest, path: str, start: str, end: str,
                  login: Optional[str] = None
                  ) -> List[Tuple[datetime.datetime, datetime.datetime,
                                  str, str]]:
    kwargs = {"QUERY_STRING":
              "view=freebusy&format=vevent&start=%s&end=%s" % (start, end)}
    if login:
        kwargs["login"] = login
    status, headers, answer = test.request("GET", path, check=200, **kwargs)
    assert headers["Content-Type"].startswith("text/calendar")
    assert "-busy.ics" in headers["Content-Disposition"]
    vcalendar = vobject.readOne(answer)
    assert "vfreebusy" not in vcalendar.contents
    events = []
    for component in vcalendar.contents.get("vevent", []):
        events.append((_utc(component.dtstart.value),
                       _utc(component.dtend.value),
                       component.uid.value, component.summary.value))
    return events


class TestFreeBusyResponseScenarios(BaseTest):
    """Both endpoints are checked against the actual free-busy responses."""

    def setup_method(self) -> None:
        BaseTest.setup_method(self)
        rights_file_path = os.path.join(self.colpath, "rights")
        with open(rights_file_path, "w") as handle:
            handle.write("[all]\nuser: .*\ncollection: .*\n"
                         "permissions: RrWw\n")
        self.configure({"auth": {"type": "none"},
                        "rights": {"type": "from_file",
                                   "file": rights_file_path}})

    def test_recurring_override_across_two_versions(self) -> None:
        """Moved instance, tentative appointment and maintenance stay distinct
        on the REPORT; the duty ICS merges adjacent confirmed busy time into a
        single stable identity, and cancelling the move opens the slot again."""
        calendar_path = "/calendar.ics/"
        self.mkcalendar(calendar_path)

        def standup(override_status: str) -> str:
            return """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
BEGIN:VEVENT
UID:standup-secret
DTSTART:20260101T090000Z
DTEND:20260101T110000Z
RRULE:FREQ=DAILY;COUNT=3
STATUS:CONFIRMED
END:VEVENT
BEGIN:VEVENT
UID:standup-secret
RECURRENCE-ID:20260101T090000Z
DTSTART:20260101T110000Z
DTEND:20260101T120000Z
STATUS:%s
END:VEVENT
END:VCALENDAR
""" % override_status

        tentative = """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
BEGIN:VEVENT
UID:tentative-secret
SUMMARY:Tentative review
DTSTART:20260101T100000Z
DTEND:20260101T120000Z
STATUS:TENTATIVE
END:VEVENT
END:VCALENDAR
"""

        def maintenance(start: str) -> str:
            return """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
BEGIN:VEVENT
UID:maintenance-secret
DTSTART:%s
DTEND:20260101T140000Z
STATUS:CONFIRMED
END:VEVENT
END:VCALENDAR
""" % start

        self.put(calendar_path + "standup.ics", standup("CONFIRMED"))
        self.put(calendar_path + "tentative.ics", tentative)
        self.put(calendar_path + "maintenance.ics",
                 maintenance("20260101T120000Z"))

        window_start, window_end = "20260101T100000Z", "20260101T130000Z"
        periods = _report_periods(self, calendar_path, window_start,
                                  window_end)
        # 10:00-11:00 is only tentative; 11:00-13:00 is confirmed occupied
        # (moved standup 11:00-12:00 plus maintenance 12:00-14:00, clipped).
        assert set(periods) == {
            (_at(2026, 1, 1, 10), _at(2026, 1, 1, 12), "BUSY-TENTATIVE"),
            (_at(2026, 1, 1, 11), _at(2026, 1, 1, 13), "BUSY")}
        _status, _headers, report_answer = self.request(
            "REPORT", calendar_path,
            _freebusy_query(window_start, window_end), check=200)
        for secret in ("standup-secret", "tentative-secret",
                       "maintenance-secret", "Tentative review", "SUMMARY",
                       "UID"):
            assert secret not in report_answer

        events = _busy_vevents(self, calendar_path, window_start, window_end)
        # The duty ICS shows only busy and tentative time; the adjacent
        # confirmed periods 11:00-12:00 and 12:00-13:00 become one VEVENT.
        assert events == [
            (_at(2026, 1, 1, 10), _at(2026, 1, 1, 12),
             busy_event_uid("calendar.ics", "20260101T100000Z",
                            "20260101T120000Z", "BUSY-TENTATIVE"),
             "Tentative"),
            (_at(2026, 1, 1, 11), _at(2026, 1, 1, 13),
             busy_event_uid("calendar.ics", "20260101T110000Z",
                            "20260101T130000Z", "BUSY"),
             "Busy")]
        busy_uid = events[1][2]
        _status, headers_again, answer_again = self.request(
            "GET", calendar_path, check=200,
            QUERY_STRING="view=freebusy&format=vevent&start=%s&end=%s"
                         % (window_start, window_end))
        assert headers_again["ETag"]
        assert (vobject.readOne(answer_again).contents["vevent"][1].uid.value
                == busy_uid)

        # Second version: the moved appointment is cancelled, maintenance
        # starts at 12:30. The 09:00 occurrence must not come back and
        # 12:00-12:30 becomes bookable.
        self.put(calendar_path + "standup.ics", standup("CANCELLED"),
                 check=204)
        self.put(calendar_path + "maintenance.ics",
                 maintenance("20260101T123000Z"), check=204)
        periods_v2 = _report_periods(self, calendar_path, window_start,
                                     window_end)
        assert set(periods_v2) == {
            (_at(2026, 1, 1, 10), _at(2026, 1, 1, 12), "BUSY-TENTATIVE"),
            (_at(2026, 1, 1, 11), _at(2026, 1, 1, 12), "FREE"),
            (_at(2026, 1, 1, 12, 30), _at(2026, 1, 1, 13), "BUSY")}
        # No period covers 12:00-12:30.
        for start, end, _fbtype in periods_v2:
            assert not (start < _at(2026, 1, 1, 12, 30)
                        and end > _at(2026, 1, 1, 12))
        events_v2 = _busy_vevents(self, calendar_path, window_start,
                                  window_end)
        assert events_v2 == [
            (_at(2026, 1, 1, 10), _at(2026, 1, 1, 12),
             busy_event_uid("calendar.ics", "20260101T100000Z",
                            "20260101T120000Z", "BUSY-TENTATIVE"),
             "Tentative"),
            (_at(2026, 1, 1, 12, 30), _at(2026, 1, 1, 13),
             busy_event_uid("calendar.ics", "20260101T123000Z",
                            "20260101T130000Z", "BUSY"),
             "Busy")]
        # The cancelled 11:00-13:00 busy identity disappears entirely.
        assert all(uid != busy_uid for _s, _e, uid, _summary in events_v2)

        # The ordinary occurrences on the following days are still queryable.
        adjacent = _report_periods(self, calendar_path,
                                   "20260102T000000Z", "20260104T000000Z")
        assert set(adjacent) == {
            (_at(2026, 1, 2, 9), _at(2026, 1, 2, 11), "BUSY"),
            (_at(2026, 1, 3, 9), _at(2026, 1, 3, 11), "BUSY")}

    def test_busy_identity_ignores_title_change(self) -> None:
        """A retitle that leaves range and FBTYPE unchanged keeps the busy
        VEVENT identity in the other collection."""
        calendar_path = "/other.ics/"
        self.mkcalendar(calendar_path)

        def event(summary: str) -> str:
            return """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
BEGIN:VEVENT
UID:meeting-secret
SUMMARY:%s
DTSTART:20260101T140000Z
DTEND:20260101T150000Z
STATUS:CONFIRMED
END:VEVENT
END:VCALENDAR
""" % summary

        self.put(calendar_path + "meeting.ics", event("Original title"))
        first = _busy_vevents(self, calendar_path,
                              "20260101T130000Z", "20260101T160000Z")
        assert first == [
            (_at(2026, 1, 1, 14), _at(2026, 1, 1, 15),
             busy_event_uid("other.ics", "20260101T140000Z",
                            "20260101T150000Z", "BUSY"),
             "Busy")]
        self.put(calendar_path + "meeting.ics", event("Renamed title"),
                 check=204)
        second = _busy_vevents(self, calendar_path,
                               "20260101T130000Z", "20260101T160000Z")
        assert second == first
        _status, headers, answer = self.request(
            "GET", calendar_path, check=200,
            QUERY_STRING="view=freebusy&format=vevent"
                         "&start=20260101T130000Z&end=20260101T160000Z")
        for secret in ("Original title", "Renamed title",
                       "meeting-secret"):
            assert secret not in answer
        assert headers["ETag"]


class TestFreeBusyPermissionRevocation(BaseTest):
    """Duty desk loses one collection while rescheduling on the fold night."""

    ATTENDANT = "attendant:pw"
    SUPERVISOR = "owner:pw"
    CAL1 = "/owner/roster.ics/"
    CAL2 = "/owner/neighbours.ics/"
    # Windows on 2026-10-25 (Berlin): 00:00-01:00 and 01:00-02:00 UTC.
    WINDOW_1 = ("20261025T000000Z", "20261025T010000Z")
    WINDOW_2 = ("20261025T010000Z", "20261025T020000Z")

    _RIGHTS_WITH_NEIGHBOURS = """\
[owner-all]
user: owner
collection: .*
permissions: RrWw
[attendant-roster]
user: attendant
collection: owner/roster.ics
permissions: r
[attendant-neighbours]
user: attendant
collection: owner/neighbours.ics
permissions: r
"""

    _RIGHTS_WITHOUT_NEIGHBOURS = """\
[owner-all]
user: owner
collection: .*
permissions: RrWw
[attendant-roster]
user: attendant
collection: owner/roster.ics
permissions: r
"""

    def setup_method(self) -> None:
        BaseTest.setup_method(self)
        htpasswd_file_path = os.path.join(self.colpath, ".htpasswd")
        with open(htpasswd_file_path, "w") as handle:
            handle.write("owner:pw\nattendant:pw\n")
        self.rights_file_path = os.path.join(self.colpath, "rights")
        self._write_rights(self._RIGHTS_WITH_NEIGHBOURS)
        self.configure({
            "auth": {"type": "htpasswd",
                     "htpasswd_filename": htpasswd_file_path,
                     "htpasswd_encryption": "plain"},
            "rights": {"type": "from_file",
                       "file": self.rights_file_path}})

    def _write_rights(self, content: str) -> None:
        with open(self.rights_file_path, "w") as handle:
            handle.write(content)

    def _reload_rights(self, content: str) -> None:
        self._write_rights(content)
        self.configure({"rights": {"type": "from_file",
                                   "file": self.rights_file_path}})

    def _roster(self, with_override: bool) -> str:
        # Local 02:15-02:45 every day. On 2026-10-25 the first repeated wall
        # time is UTC 00:15-00:45; after the reschedule the override is
        # expressed in UTC and lands on the second repeated wall time
        # (UTC 01:15-01:45).
        override = ""
        if with_override:
            override = """\
BEGIN:VEVENT
UID:roster-secret
RECURRENCE-ID;TZID=Europe/Berlin:20261025T021500
DTSTART:20261025T011500Z
DTEND:20261025T014500Z
STATUS:CONFIRMED
END:VEVENT
"""
        return """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
""" + BERLIN_VTIMEZONE + """\
BEGIN:VEVENT
UID:roster-secret
DTSTART;TZID=Europe/Berlin:20260101T021500
DTEND;TZID=Europe/Berlin:20260101T024500
RRULE:FREQ=DAILY;COUNT=365
STATUS:CONFIRMED
END:VEVENT
""" + override + "END:VCALENDAR\n"

    def _neighbours(self, summary: str) -> str:
        return """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
BEGIN:VEVENT
UID:neighbours-secret
SUMMARY:%s
DTSTART:20261025T004500Z
DTEND:20261025T010000Z
STATUS:CONFIRMED
END:VEVENT
END:VCALENDAR
""" % summary

    def test_revocation_during_reschedule(self) -> None:
        self.mkcalendar(self.CAL1, login=self.SUPERVISOR)
        self.mkcalendar(self.CAL2, login=self.SUPERVISOR)
        # First stored version: the plain daily series, no override yet.
        self.put(self.CAL1 + "roster.ics", self._roster(False),
                 login=self.SUPERVISOR)
        self.put(self.CAL2 + "neighbours.ics",
                 self._neighbours("Original title"), login=self.SUPERVISOR)

        # The duty desk holds an ETag of the second collection's busy view.
        status, headers, answer = self.request(
            "GET", self.CAL2, login=self.ATTENDANT, check=200,
            QUERY_STRING="view=freebusy&format=vevent"
                         "&start=%s&end=%s" % self.WINDOW_1)
        old_etag = headers["ETag"]
        expected_neighbours = [
            (_at(2026, 10, 25, 0, 45), _at(2026, 10, 25, 1),
             busy_event_uid("owner/neighbours.ics", "20261025T004500Z",
                            "20261025T010000Z", "BUSY"),
             "Busy")]
        assert _busy_vevents(self, self.CAL2, *self.WINDOW_1,
                             login=self.ATTENDANT) == expected_neighbours

        # Before the change both identities see the original 00:15-00:45
        # appointment in the first window.
        for login in (self.ATTENDANT, self.SUPERVISOR):
            assert _report_periods(self, self.CAL1, *self.WINDOW_1,
                                   login=login) == [
                (_at(2026, 10, 25, 0, 15), _at(2026, 10, 25, 0, 45),
                 "BUSY")]
        before_owner = _report_periods(self, self.CAL2, *self.WINDOW_1,
                                       login=self.SUPERVISOR)
        before_attendant = _report_periods(self, self.CAL2, *self.WINDOW_1,
                                           login=self.ATTENDANT)
        assert before_owner == before_attendant == [
            (_at(2026, 10, 25, 0, 45), _at(2026, 10, 25, 1), "BUSY")]

        # The reschedule moves the fold-day occurrence to the second local
        # time, and the right to the second collection is withdrawn together.
        self.put(self.CAL1 + "roster.ics", self._roster(True),
                 login=self.SUPERVISOR, check=204)
        self._reload_rights(self._RIGHTS_WITHOUT_NEIGHBOURS)
        # A valid login with the old ETag gets 403, without any busy detail.
        status, _headers, forbidden = self.request(
            "GET", self.CAL2, login=self.ATTENDANT, check=403,
            QUERY_STRING="view=freebusy&format=vevent"
                         "&start=%s&end=%s" % self.WINDOW_1,
            HTTP_IF_NONE_MATCH=old_etag)
        assert status == 403
        assert "BEGIN:VCALENDAR" not in forbidden
        assert "FREEBUSY" not in forbidden
        assert "neighbours-secret" not in forbidden
        assert "20261025T004500Z" not in forbidden
        status, _headers, forbidden_report = self.request(
            "REPORT", self.CAL2,
            _freebusy_query(*self.WINDOW_1), login=self.ATTENDANT, check=403)
        assert status == 403
        assert "BEGIN:VCALENDAR" not in forbidden_report
        assert "FREEBUSY" not in forbidden_report

        # First window: the attendant sees no occupation in the remaining
        # collection; the supervisor still sees 00:45-01:00 and its identity.
        assert _report_periods(self, self.CAL1, *self.WINDOW_1,
                               login=self.ATTENDANT) == []
        assert _report_periods(self, self.CAL1, *self.WINDOW_1,
                               login=self.SUPERVISOR) == []
        assert _report_periods(self, self.CAL2, *self.WINDOW_1,
                               login=self.SUPERVISOR) == [
            (_at(2026, 10, 25, 0, 45), _at(2026, 10, 25, 1), "BUSY")]
        assert _busy_vevents(self, self.CAL2, *self.WINDOW_1,
                             login=self.SUPERVISOR) == expected_neighbours

        # Second window: both only see the moved 01:15-01:45 appointment.
        for login in (self.ATTENDANT, self.SUPERVISOR):
            assert _report_periods(self, self.CAL1, *self.WINDOW_2,
                                   login=login) == [
                (_at(2026, 10, 25, 1, 15), _at(2026, 10, 25, 1, 45),
                 "BUSY")]
        status, _headers, answer = self.request(
            "REPORT", self.CAL2,
            _freebusy_query(*self.WINDOW_2),
            login=self.ATTENDANT, check=403)
        assert status == 403
        assert "FREEBUSY" not in answer

        # The fold only moves the 25th local occurrence. The adjacent days
        # keep their original local times (02:15 CEST on the 24th is 00:15
        # UTC, 02:15 CET on the 26th is 01:15 UTC).
        assert _report_periods(
            self, self.CAL1, "20261024T000000Z", "20261025T000000Z",
            login=self.SUPERVISOR) == [
                (_at(2026, 10, 24, 0, 15), _at(2026, 10, 24, 0, 45),
                 "BUSY")]
        assert _report_periods(
            self, self.CAL1, "20261026T000000Z", "20261027T000000Z",
            login=self.SUPERVISOR) == [
                (_at(2026, 10, 26, 1, 15), _at(2026, 10, 26, 1, 45),
                 "BUSY")]

        # A title-only change in the hidden collection keeps the supervisor's
        # identity, and the attendant is still refused.
        self.put(self.CAL2 + "neighbours.ics",
                 self._neighbours("Renamed title"), login=self.SUPERVISOR,
                 check=204)
        assert _busy_vevents(self, self.CAL2, *self.WINDOW_1,
                             login=self.SUPERVISOR) == expected_neighbours
        status, _headers, answer = self.request(
            "GET", self.CAL2, login=self.ATTENDANT, check=403,
            QUERY_STRING="view=freebusy&format=vevent"
                         "&start=%s&end=%s" % self.WINDOW_1)
        assert status == 403
        assert "Renamed title" not in answer


class TestFreeBusyLargeRecurrence(BaseTest):
    """A 100,000 occurrence series answers narrow windows while a year window
    is still in flight."""

    CALENDAR_PATH = "/load.ics/"
    # Both narrow windows are on 2026-10-25, one per identity each. The
    # override moves that day's occurrence out of the first window into the
    # second one; an ordinary day is checked separately.
    WINDOW_1 = ("20261025T000000Z", "20261025T010000Z")
    WINDOW_2 = ("20261025T010000Z", "20261025T020000Z")
    WINDOW_REGULAR_DAY = ("20261024T000000Z", "20261024T010000Z")
    YEAR_WINDOW = ("20260101T000000Z", "20270101T000000Z")

    def setup_method(self) -> None:
        BaseTest.setup_method(self)
        htpasswd_file_path = os.path.join(self.colpath, ".htpasswd")
        with open(htpasswd_file_path, "w") as handle:
            handle.write("owner:pw\nattendant:pw\n")
        rights_file_path = os.path.join(self.colpath, "rights")
        with open(rights_file_path, "w") as handle:
            handle.write("""\
[owner-all]
user: owner
collection: .*
permissions: RrWw
[attendant-read]
user: attendant
collection: load.ics
permissions: r
""")
        # The default 10,000 limits would reject the series and bound the
        # reports; the load scenario explicitly disables both limits.
        self.configure({
            "auth": {"type": "htpasswd",
                     "htpasswd_filename": htpasswd_file_path,
                     "htpasswd_encryption": "plain"},
            "rights": {"type": "from_file", "file": rights_file_path},
            "server": {"max_vevent_rrule_occurrence": 0},
            "reporting": {"max_freebusy_occurrence": 0}})

    def _series(self) -> str:
        # Same local-free times as the fold-night scenario: the 2026-10-25
        # occurrence is moved from 00:15-00:45 to 01:15-01:45 UTC.
        return """\
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Radicale//EN
BEGIN:VEVENT
UID:load-secret
DTSTART:20260101T001500Z
DTEND:20260101T004500Z
RRULE:FREQ=DAILY;COUNT=100000
STATUS:CONFIRMED
END:VEVENT
BEGIN:VEVENT
UID:load-secret
RECURRENCE-ID:20261025T001500Z
DTSTART:20261025T011500Z
DTEND:20261025T014500Z
STATUS:CONFIRMED
END:VEVENT
END:VCALENDAR
"""

    def test_concurrent_year_and_narrow_windows(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mkcalendar(self.CALENDAR_PATH, login="owner:pw")
        self.put(self.CALENDAR_PATH + "load.ics", self._series(),
                 login="owner:pw")

        # Hold the year-window response in the worker thread until every
        # narrow window has been delivered by the main thread. The gate keys
        # on the year query start, so narrow requests never wait on it.
        year_start = datetime.datetime.strptime(
            self.YEAR_WINDOW[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        year_gate = threading.Event()
        original_render = app_report.freebusy_collection_text

        def gated_render(collection, range_start, range_end, max_occurrence,
                         unlock_storage_fn, time_range_element=None,
                         output="vfreebusy"):
            if _utc(range_start) == year_start:
                assert year_gate.wait(10)
            return original_render(
                collection, range_start, range_end, max_occurrence,
                unlock_storage_fn, time_range_element, output)

        monkeypatch.setattr(app_report, "freebusy_collection_text",
                            gated_render)
        monkeypatch.setattr(app_get, "freebusy_collection_text", gated_render)

        year_holder: Dict[str, Tuple[int, Dict[str, str], str]] = {}

        def year_request() -> None:
            year_holder["response"] = self.request(
                "REPORT", self.CALENDAR_PATH,
                _freebusy_query(*self.YEAR_WINDOW), check=200,
                login="owner:pw")

        year_thread = threading.Thread(target=year_request)
        year_thread.start()
        # Let the worker reach the gate, so the year response is genuinely
        # unfinished while the narrow requests run.
        assert not year_gate.is_set()
        year_thread.join(0.2)
        assert year_thread.is_alive()

        # Four narrow windows in flight: one of each window per identity.
        narrow_jobs = [
            (self.WINDOW_1, "owner:pw"),
            (self.WINDOW_2, "owner:pw"),
            (self.WINDOW_1, "attendant:pw"),
            (self.WINDOW_2, "attendant:pw"),
        ]
        narrow_answers: List[Tuple[str, str, int, Dict[str, str], str]] = []
        for window, login in narrow_jobs:
            status, headers, body = self.request(
                "REPORT", self.CALENDAR_PATH,
                _freebusy_query(*window), check=200, login=login)
            narrow_answers.append((window[0], login, status, headers, body))
        # The year request is still waiting when the narrow windows finish.
        assert year_thread.is_alive()
        for _start, _login, status, headers, body in narrow_answers:
            assert status == 200
            assert headers["Content-Type"].startswith("text/calendar")
            assert len(body.encode("utf-8")) < 16 * 1024

        year_gate.set()
        year_thread.join(10)
        assert not year_thread.is_alive()
        year_status, year_headers, year_body = year_holder["response"]
        assert year_status == 200
        assert year_headers["Content-Type"].startswith("text/calendar")
        year_calendar = vobject.readOne(year_body)
        assert _utc(year_calendar.vfreebusy.dtstart.value) == _at(2026, 1, 1, 0)
        assert _utc(year_calendar.vfreebusy.dtend.value) == _at(2027, 1, 1, 0)
        # One FREEBUSY line per 2026 day; the 2026-10-25 instance is replaced
        # by its override rather than added.
        assert len(year_calendar.vfreebusy.freebusy_list) == 365
        assert "FREEBUSY;FBTYPE=BUSY:20261025T011500Z/20261025T014500Z" \
            in year_body

        # On 2026-10-25 the override moves the 00:15 occurrence into the
        # second window, so both identities get the same empty first window
        # and the same 01:15-01:45 occupation in the second window.
        expected_w1: List[Tuple[datetime.datetime, datetime.datetime,
                                str]] = []
        expected_w2 = [(_at(2026, 10, 25, 1, 15), _at(2026, 10, 25, 1, 45),
                        "BUSY")]
        for login in ("owner:pw", "attendant:pw"):
            assert _report_periods(self, self.CALENDAR_PATH,
                                   *self.WINDOW_1, login=login) == expected_w1
            assert _report_periods(self, self.CALENDAR_PATH,
                                   *self.WINDOW_2, login=login) == expected_w2

        # The series itself is intact on an ordinary day for both identities.
        expected_regular = [(_at(2026, 10, 24, 0, 15),
                             _at(2026, 10, 24, 0, 45), "BUSY")]
        for login in ("owner:pw", "attendant:pw"):
            assert _report_periods(self, self.CALENDAR_PATH,
                                   *self.WINDOW_REGULAR_DAY,
                                   login=login) == expected_regular

        # The ICS view delivers the same clipped, identity-stable period.
        assert _busy_vevents(self, self.CALENDAR_PATH,
                             *self.WINDOW_2, login="attendant:pw") == [
            (_at(2026, 10, 25, 1, 15), _at(2026, 10, 25, 1, 45),
             busy_event_uid("load.ics", "20261025T011500Z",
                            "20261025T014500Z", "BUSY"),
             "Busy")]
        assert _busy_vevents(self, self.CALENDAR_PATH,
                             *self.WINDOW_1, login="owner:pw") == []
        assert _busy_vevents(self, self.CALENDAR_PATH,
                             *self.WINDOW_REGULAR_DAY,
                             login="owner:pw") == [
            (_at(2026, 10, 24, 0, 15), _at(2026, 10, 24, 0, 45),
             busy_event_uid("load.ics", "20261024T001500Z",
                            "20261024T004500Z", "BUSY"),
             "Busy")]
