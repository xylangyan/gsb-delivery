# -*- coding: utf-8 -*-


# PyMeeus: Python module implementing astronomical algorithms.
# Copyright (C) 2018  Dagoberto Salazar
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Lesser General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


import datetime
import json

from pymeeus.Angle import Angle
from pymeeus.Epoch import (
    Epoch,
    US_PER_SEC,
    _to_utc_usec,
    _tt_utc_offset_usec,
    _usec_to_datetime,
)
from pymeeus.Coordinates import (
    azimuth_in_window,
    ecliptical2equatorial,
    equatorial2horizontal,
    nutation_longitude,
    normalize_azimuth,
    true_obliquity,
)
from pymeeus.Moon import Moon
from pymeeus.Sun import Sun


"""
.. module:: Observation
   :synopsis: Auditable observations of the Sun and Moon
   :license: GNU Lesser General Public License v3 (LGPLv3)

This module provides a small, explicit layer on top of the astronomical
routines.  It keeps exact microsecond instants instead of relying on the
floating point Julian date, records the civil time scale used by the caller,
computes business days from a station's signed UTC offset and reports the
displayed horizontal azimuth using the common ``north = 0, east = 90``
convention.
"""


INCLUDED = "included"
EXCLUDED = "excluded"
PENDING = "pending"

SUN = "sun"
MOON = "moon"
BODIES = (SUN, MOON)


def _normalize_body(body):
    if not isinstance(body, str):
        raise TypeError("The body must be a string")
    value = body.strip().lower()
    if value not in BODIES:
        raise ValueError("The body must be 'sun' or 'moon'")
    return value


def _as_date(value):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            raise ValueError("Invalid ISO date: {!r}".format(value))
    raise TypeError("Invalid date value")


def _parse_time_scale(value):
    if value is None:
        return "utc"
    if not isinstance(value, str):
        raise TypeError("The time scale must be a string")
    scale = value.strip().lower()
    if scale in ("utc", "universal", "ut"):
        return "utc"
    if scale in ("tt", "tdt", "terrestrial"):
        return "tt"
    raise ValueError("The time scale must be 'utc' or 'tt'")


def _parse_iso_datetime(value):
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        for pattern in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f",
                        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.datetime.strptime(text, pattern)
            except ValueError:
                pass
        raise ValueError("Invalid ISO datetime: {!r}".format(value))


def _to_tt_usec(instant, time_scale="utc", leap_seconds=None):
    """Convert a public instant to the canonical TT microsecond value."""

    if isinstance(instant, Exposure):
        return instant.tt_usec
    if isinstance(instant, str) and instant.strip().endswith("Z"):
        instant = _parse_iso_datetime(instant)
        time_scale = "utc"
    scale = _parse_time_scale(time_scale)
    utc_usec = _to_utc_usec(instant, scale, leap_seconds)
    return utc_usec + _tt_utc_offset_usec(utc_usec, leap_seconds)


def _utc_usec(tt_usec, leap_seconds=None):
    return _to_utc_usec(tt_usec, "tt", leap_seconds)


def _from_tt_usec(tt_usec, scale="utc", leap_seconds=None):
    value = _utc_usec(tt_usec, leap_seconds) if scale == "utc" else tt_usec
    return _usec_to_datetime(value)


def _iso(instant, scale="utc", leap_seconds=None):
    value = _from_tt_usec(instant, scale, leap_seconds)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z" if scale == "utc" \
        else value.strftime("%Y-%m-%dT%H:%M:%S.%f") + " TT"


def _precision_usec(precision):
    """Translate a precision argument into a microsecond half-width."""

    if precision is None:
        return 0
    if isinstance(precision, datetime.timedelta):
        return int(round(precision.total_seconds() * US_PER_SEC))
    if isinstance(precision, (int, float)):
        return int(round(float(precision) * US_PER_SEC))
    if isinstance(precision, (tuple, list)) and len(precision) == 2:
        low, high = precision
        return int(round(max(abs(float(low)), abs(float(high))) * US_PER_SEC))
    raise TypeError("Invalid precision value")


class Station(object):
    """A site with its signed local day boundary and observing coordinates.

    ``utc_offset`` is the signed local time minus UTC, in seconds.  It is the
    quantity used by :meth:`Epoch.utc2local` for the machine time zone, but
    here it is explicit and independent for each station.  ``day_start`` is
    the local time, in seconds after local midnight, where the business day
    begins.  The business day is therefore the date of
    ``instant + utc_offset - day_start`` and is half-open: it begins at
    ``day_start`` and ends at the same time on the next local date.

    ``latitude`` is positive north and ``longitude`` uses the PyMeeus
    convention of positive west from Greenwich.  Pass
    ``longitude_west=False`` to provide an east-positive longitude.
    """

    def __init__(self, name, latitude, longitude, utc_offset=0,
                 day_start=0, height=0.0, longitude_west=True):
        if not isinstance(name, str) or not name:
            raise TypeError("The station name must be a non-empty string")
        if not isinstance(latitude, (int, float, Angle)):
            raise TypeError("Invalid latitude")
        if not isinstance(longitude, (int, float, Angle)):
            raise TypeError("Invalid longitude")
        self.name = name
        self.latitude = Angle(latitude)
        self.longitude = Angle(longitude)
        if not longitude_west:
            self.longitude = Angle(-float(self.longitude))
        self.utc_offset = float(utc_offset)
        self.day_start = float(day_start)
        self.height = float(height)

    def __repr__(self):
        return ("Station({!r}, latitude={}, longitude={}, utc_offset={}, "
                "day_start={})".format(
                    self.name, float(self.latitude), float(self.longitude),
                    self.utc_offset, self.day_start))

    def local_datetime(self, instant, time_scale="utc", leap_seconds=None):
        tt_usec = _to_tt_usec(instant, time_scale, leap_seconds)
        utc_usec = _utc_usec(tt_usec, leap_seconds)
        local_usec = utc_usec + int(round(self.utc_offset * US_PER_SEC))
        return _usec_to_datetime(local_usec)

    def business_day(self, instant, time_scale="utc", leap_seconds=None):
        local = self.local_datetime(instant, time_scale, leap_seconds)
        local_usec = _to_utc_usec(local, "utc")
        local_usec -= int(round(self.day_start * US_PER_SEC))
        return _usec_to_datetime(local_usec).date()

    def business_day_bounds(self, day, leap_seconds=None):
        """Return the half-open TT microsecond bounds of a business day."""

        day = _as_date(day)
        local_start = datetime.datetime(day.year, day.month, day.day)
        local_start += datetime.timedelta(seconds=self.day_start)
        utc_start = local_start - datetime.timedelta(seconds=self.utc_offset)
        start_tt = _to_tt_usec(utc_start, "utc", leap_seconds)
        local_end = local_start + datetime.timedelta(days=1)
        utc_end = local_end - datetime.timedelta(seconds=self.utc_offset)
        end_tt = _to_tt_usec(utc_end, "utc", leap_seconds)
        return start_tt, end_tt

    def contains_business_day(self, instant, day, time_scale="utc",
                              leap_seconds=None):
        return self.business_day(instant, time_scale, leap_seconds) == \
            _as_date(day)


class ScheduleWindow(object):
    """A half-open business-day and azimuth window.

    The day interval is ``[start_day, end_day)``.  The azimuth interval is
    ``[start_azimuth, end_azimuth)`` and may wrap at the north zero point;
    when its limits are equal it is empty.  ``None`` means that the
    corresponding constraint is not applied.
    """

    def __init__(self, start_day=None, end_day=None, start_azimuth=None,
                 end_azimuth=None, body=None):
        self.start_day = None if start_day is None else _as_date(start_day)
        self.end_day = None if end_day is None else _as_date(end_day)
        if (self.start_day is not None and self.end_day is not None
                and self.end_day < self.start_day):
            raise ValueError("The day window must not run backwards")
        self.start_azimuth = None if start_azimuth is None else \
            float(start_azimuth)
        self.end_azimuth = None if end_azimuth is None else \
            float(end_azimuth)
        if (self.start_azimuth is None) != (self.end_azimuth is None):
            raise ValueError("An azimuth window needs both limits")
        self.body = None if body is None else _normalize_body(body)

    def __repr__(self):
        return ("ScheduleWindow({}, {}, {}, {})".format(
            self.start_day, self.end_day, self.start_azimuth,
            self.end_azimuth))

    def contains_day(self, business_day):
        business_day = _as_date(business_day)
        if self.start_day is not None and business_day < self.start_day:
            return False
        if self.end_day is not None and business_day >= self.end_day:
            return False
        return True

    def contains_azimuth(self, azimuth):
        if self.start_azimuth is None:
            return True
        return azimuth_in_window(azimuth, self.start_azimuth,
                                 self.end_azimuth)

    def contains(self, business_day, azimuth=None):
        if not self.contains_day(business_day):
            return False
        if self.start_azimuth is None:
            return True
        if azimuth is None:
            return False
        return self.contains_azimuth(azimuth)


Window = ScheduleWindow
ActionWindow = ScheduleWindow


class Exposure(object):
    """An exposure with an exact canonical TT identity.

    Two credentials for the same real instant (one expressed in UTC and one
    in TT) resolve to the same canonical ``tt_usec``.  Two samples whose
    microsecond values differ resolve to different Exposure objects.  The
    object also stores the precision half-width of a legacy receipt; an exact
    timestamp has ``precision_usec == 0``.
    """

    __slots__ = ("station", "body", "_tt_usec", "_precision_usec",
                 "_credentials", "exposure_id")

    def __init__(self, station, body, tt_usec, precision_usec=0,
                 exposure_id=None):
        self.station = station
        self.body = _normalize_body(body)
        self._tt_usec = int(tt_usec)
        self._precision_usec = int(precision_usec)
        self._credentials = []
        if exposure_id is None:
            exposure_id = "{}:{}:{}".format(
                station.name, self.body, self._tt_usec)
            if self._precision_usec:
                exposure_id += "+-{}".format(self._precision_usec)
        self.exposure_id = exposure_id

    def __repr__(self):
        return "Exposure({!r}, {!r}, tt_usec={})".format(
            self.station.name, self.body, self._tt_usec)

    def __eq__(self, other):
        if not isinstance(other, Exposure):
            return NotImplemented
        return (self.station.name, self.body, self._tt_usec,
                self._precision_usec) == (other.station.name, other.body,
                                          other._tt_usec,
                                          other._precision_usec)

    def __ne__(self, other):
        result = self.__eq__(other)
        return NotImplemented if result is NotImplemented else not result

    def __hash__(self):
        return hash((self.station.name, self.body, self._tt_usec,
                     self._precision_usec))

    @property
    def tt_usec(self):
        return self._tt_usec

    @property
    def precision_usec(self):
        return self._precision_usec

    @property
    def precision(self):
        return self._precision_usec / float(US_PER_SEC)

    @property
    def tt_datetime(self):
        return _usec_to_datetime(self._tt_usec)

    @property
    def utc_datetime(self):
        return _from_tt_usec(self._tt_usec, "utc")

    def tt_range_usec(self):
        return (self._tt_usec - self._precision_usec,
                self._tt_usec + self._precision_usec)

    def add_credential(self, time_scale, usec):
        scale = _parse_time_scale(time_scale)
        credential = (scale, int(usec))
        if credential not in self._credentials:
            self._credentials.append(credential)
        return credential

    @property
    def credentials(self):
        return list(self._credentials)


def _horizontal_for_body(body, epoch, station):
    """Return apparent azimuth/elevation for a body and TT Epoch."""

    if body == SUN:
        lon, lat, r = Sun.apparent_geocentric_position(epoch)
        ra, dec = ecliptical2equatorial(lon.to_positive(), lat,
                                        true_obliquity(epoch))
    elif body == MOON:
        ra, dec, distance, parallax = Moon.apparent_equatorial_pos(epoch)
    else:
        raise ValueError("Unknown body")
    theta = epoch.apparent_sidereal_time(
        true_obliquity(epoch), nutation_longitude(epoch)) * 360.0
    hour_angle = Angle(theta - float(station.longitude) - float(ra))
    azimuth, elevation = equatorial2horizontal(
        hour_angle, dec, station.latitude, north=True)
    return normalize_azimuth(azimuth), elevation


def display_azimuth(instant, station=None, body=SUN, time_scale="tt"):
    """Return the displayed azimuth, with north at 0 and east at 90 degrees.

    ``instant`` may be an :class:`Epoch`, a datetime, an ISO string or a
    tuple of calendar fields.  The default scale is TT because the argument is
    normally the internal time kept by :class:`Epoch`.  Use
    ``time_scale='utc'`` for civil timestamps.
    """

    if station is None:
        raise ValueError("A station is required")
    if isinstance(station, Exposure):
        station = station.station
    body = _normalize_body(body)
    epoch = Epoch(_usec_to_datetime(_to_tt_usec(instant, time_scale)))
    return _horizontal_for_body(body, epoch, station)[0]


def display_horizontal(instant, station, body=SUN, time_scale="tt"):
    """Return ``(azimuth, elevation)`` in the displayed azimuth convention."""

    if isinstance(station, Exposure):
        station = station.station
    body = _normalize_body(body)
    epoch = Epoch(_usec_to_datetime(_to_tt_usec(instant, time_scale)))
    return _horizontal_for_body(body, epoch, station)


def sun_azimuth(instant, station, time_scale="tt"):
    return display_azimuth(instant, station, SUN, time_scale)


def moon_azimuth(instant, station, time_scale="tt"):
    return display_azimuth(instant, station, MOON, time_scale)


def business_day(instant, station, time_scale="utc", leap_seconds=None):
    return station.business_day(instant, time_scale, leap_seconds)


def _hit_at(tt_usec, station, window, body=None, leap_seconds=None):
    azimuth = _horizontal_for_body(
        body or window.body or SUN,
        Epoch(_usec_to_datetime(tt_usec)),
        station)[0]
    return window.contains(station.business_day(
        tt_usec, "tt", leap_seconds), azimuth)


def _azimuth_at(tt_usec, body, station):
    return _horizontal_for_body(
        body, Epoch(_usec_to_datetime(tt_usec)), station)[0]


def _find_transition(low, high, body, station, window, low_hit, high_hit,
                     tolerance, leap_seconds=None):
    """Bisect a status transition, returning an approximate TT microsecond."""

    while high - low > tolerance:
        middle = (low + high) // 2
        if _hit_at(middle, station, window, body, leap_seconds) == low_hit:
            low = middle
        else:
            high = middle
    return high


def _status_ranges(low, high, station, window, body=None, step=1,
                   leap_seconds=None):
    """Classify a closed uncertainty interval.

    The interval is split at business-day boundaries and at sampled hit/miss
    transitions.  The result is a list of ``(start, end, status)`` triples,
    where ``status`` is one of ``included``, ``excluded`` or ``pending``.
    The transition samples are returned as pending because the exact receipt
    instant is not known inside its precision interval.
    """

    low = int(low)
    high = int(high)
    if high < low:
        low, high = high, low
    body = body or window.body or SUN
    cuts = {low, high}
    day_boundaries = set()
    # Add the exact local business-day boundaries inside the uncertainty.
    day = station.business_day(low, "tt", leap_seconds)
    cursor = day
    for _ in range(400):
        start, end = station.business_day_bounds(cursor, leap_seconds)
        if low < start < high:
            cuts.add(start)
            day_boundaries.add(start)
        if low < end < high:
            cuts.add(end)
            day_boundaries.add(end)
        if end >= high:
            break
        cursor = _usec_to_datetime(end).date() + datetime.timedelta(days=1)

    interval = max(1, int(step))
    span = high - low
    scan_step = max(interval, span // 4000) if span else interval
    transitions = []
    start = low
    while start < high:
        end = min(high, start + scan_step)
        left_hit = _hit_at(start, station, window, body, leap_seconds)
        right_hit = _hit_at(end, station, window, body, leap_seconds)
        if left_hit != right_hit:
            transition = _find_transition(
                start, end, body, station, window, left_hit, right_hit,
                max(1, (end - start) // 200), leap_seconds)
            transitions.append(transition)
        start = end

    width = max(1, interval)
    pending_intervals = []
    for point in transitions:
        if any(abs(point - boundary) <= width for boundary in day_boundaries):
            continue
        pending_intervals.append((max(low, point - width),
                                  min(high, point + width)))
        cuts.update({max(low, point - width), point, min(high, point + width)})
    cuts = sorted(cuts)
    ranges = []
    for left, right in zip(cuts, cuts[1:]):
        if right <= left:
            continue
        middle = (left + right) // 2
        if any(first <= middle <= last for first, last in pending_intervals):
            status = PENDING
        else:
            hit = _hit_at(middle, station, window, body, leap_seconds)
            status = INCLUDED if hit else EXCLUDED
        ranges.append((left, right, status))
    if not ranges:
        hit = _hit_at(low, station, window, body, leap_seconds)
        ranges = [(low, high, INCLUDED if hit else EXCLUDED)]
    return _merge_ranges(ranges)


def _merge_ranges(ranges):
    if not ranges:
        return ranges
    output = [list(ranges[0])]
    for left, right, status in ranges[1:]:
        if output[-1][2] == status and output[-1][1] == left:
            output[-1][1] = right
        else:
            output.append([left, right, status])
    return [(left, right, status) for left, right, status in output]


class Evaluation(object):
    """An auditable evaluation of one exposure against a schedule window."""

    def __init__(self, exposure, station, window, status, azimuth,
                 business_day, proven_ranges=None, pending_ranges=None,
                 excluded_ranges=None, leap_seconds=None):
        self.exposure = exposure
        self.station = station
        self.window = window
        self.status = status
        self.azimuth = azimuth
        self.business_day = business_day
        self.proven_ranges = proven_ranges or []
        self.pending_ranges = pending_ranges or []
        self.excluded_ranges = excluded_ranges or []
        self.leap_seconds = leap_seconds

    @property
    def hit(self):
        if self.status == INCLUDED:
            return True
        if self.status == EXCLUDED:
            return False
        return None

    def _range_dicts(self, ranges):
        return [{"start_tt": _iso(start, "tt"), "end_tt": _iso(end, "tt"),
                 "start_utc": _iso(start, "utc"),
                 "end_utc": _iso(end, "utc")}
                for start, end in ranges]

    def as_dict(self):
        return {
            "exposure_id": self.exposure.exposure_id,
            "station": self.station.name,
            "body": self.exposure.body,
            "tt_usec": self.exposure.tt_usec,
            "utc_usec": _utc_usec(self.exposure.tt_usec, self.leap_seconds),
            "tt": _iso(self.exposure.tt_usec, "tt"),
            "utc": _iso(self.exposure.tt_usec, "utc"),
            "business_day": self.business_day.isoformat(),
            "azimuth": self.azimuth,
            "status": self.status,
            "hit": self.hit,
            "precision_usec": self.exposure.precision_usec,
            "proven_ranges": self._range_dicts(self.proven_ranges),
            "pending_ranges": self._range_dicts(self.pending_ranges),
            "excluded_ranges": self._range_dicts(self.excluded_ranges),
            "window": {
                "start_day": None if self.window.start_day is None
                else self.window.start_day.isoformat(),
                "end_day": None if self.window.end_day is None
                else self.window.end_day.isoformat(),
                "start_azimuth": self.window.start_azimuth,
                "end_azimuth": self.window.end_azimuth,
            },
        }


def evaluate_exposure(exposure, window, leap_seconds=None):
    """Evaluate an exposure, retaining exact and precision-range semantics."""

    if not isinstance(exposure, Exposure):
        raise TypeError("An Exposure is required")
    if not isinstance(window, ScheduleWindow):
        raise TypeError("A ScheduleWindow is required")
    station = exposure.station
    body = window.body or exposure.body
    low, high = exposure.tt_range_usec()
    azimuth = _azimuth_at(exposure.tt_usec, body, station)
    day = station.business_day(exposure.tt_usec, "tt", leap_seconds)
    if exposure.precision_usec == 0:
        hit = window.contains(day, azimuth)
        status = INCLUDED if hit else EXCLUDED
        if hit:
            return Evaluation(exposure, station, window, status, azimuth, day,
                              proven_ranges=[(low, high)],
                              leap_seconds=leap_seconds)
        return Evaluation(exposure, station, window, status, azimuth, day,
                          excluded_ranges=[(low, high)],
                          leap_seconds=leap_seconds)

    ranges = _status_ranges(low, high, station, window, body=body,
                            leap_seconds=leap_seconds)
    included = [(a, b) for a, b, s in ranges if s == INCLUDED]
    excluded = [(a, b) for a, b, s in ranges if s == EXCLUDED]
    pending = [(a, b) for a, b, s in ranges if s == PENDING]
    # A nonzero precision interval whose endpoints agree is proven; a mixed
    # interval is pending, and its transition neighbourhoods stay visible.
    if included and not excluded and not pending:
        status = INCLUDED
    elif excluded and not included and not pending:
        status = EXCLUDED
    else:
        status = PENDING
    if not pending and status == PENDING:
        pending = [(low, high)]
    return Evaluation(exposure, station, window, status, azimuth, day,
                      proven_ranges=included, pending_ranges=pending,
                      excluded_ranges=excluded, leap_seconds=leap_seconds)


class ObservationArchive(object):
    """A queryable archive of Sun/Moon exposures.

    Stations are registered once.  The archive keeps one Exposure per
    ``(station, body, canonical TT microsecond, precision)`` identity, so an
    explicit UTC credential and the corresponding TT credential resolve to the
    same record, while different microsecond samples remain distinct.
    """

    def __init__(self, stations=None):
        self.stations = {}
        if stations:
            if isinstance(stations, dict):
                for station in stations.values():
                    self.add_station(station)
            else:
                for station in stations:
                    self.add_station(station)
        self._exposures = {}
        self._station_window = {}
        self._station_results = {}
        self._history = []

    def add_station(self, station):
        if not isinstance(station, Station):
            raise TypeError("A Station is required")
        if station.name in self.stations and self.stations[station.name] != \
                station:
            raise ValueError("A different station already uses that name")
        self.stations[station.name] = station
        return station

    def station(self, name):
        if name not in self.stations:
            raise ValueError("Unknown station: {!r}".format(name))
        return self.stations[name]

    def add_exposure(self, station, body, instant, time_scale="utc",
                     precision=0, exposure_id=None, leap_seconds=None):
        if isinstance(station, str):
            station = self.station(station)
        if not isinstance(station, Station):
            raise TypeError("A Station or station name is required")
        body = _normalize_body(body)
        precision_usec = _precision_usec(precision)
        tt_usec = _to_tt_usec(instant, time_scale, leap_seconds)
        key = (station.name, body, tt_usec, precision_usec)
        if key in self._exposures:
            exposure = self._exposures[key]
        else:
            exposure = Exposure(station, body, tt_usec, precision_usec,
                                exposure_id)
            self._exposures[key] = exposure
        exposure.add_credential(time_scale, tt_usec)
        return exposure

    add = add_exposure

    def add_utc(self, station, body, instant, **kwargs):
        kwargs["time_scale"] = "utc"
        return self.add_exposure(station, body, instant, **kwargs)

    def add_tt(self, station, body, instant, **kwargs):
        kwargs["time_scale"] = "tt"
        return self.add_exposure(station, body, instant, **kwargs)

    @property
    def exposures(self):
        return list(self._exposures.values())

    def lookup(self, instant, station=None, body=None, time_scale="utc",
               leap_seconds=None):
        """Return exposures whose canonical instant matches ``instant``."""

        tt_usec = _to_tt_usec(instant, time_scale, leap_seconds)
        matches = []
        for exposure in self._exposures.values():
            if exposure.tt_usec != tt_usec:
                continue
            if station is not None:
                name = station if isinstance(station, str) else station.name
                if exposure.station.name != name:
                    continue
            if body is not None and exposure.body != _normalize_body(body):
                continue
            matches.append(exposure)
        return sorted(matches, key=lambda item: item.exposure_id)

    def evaluate(self, window, station=None, leap_seconds=None):
        if not isinstance(window, ScheduleWindow):
            raise TypeError("A ScheduleWindow is required")
        if station is not None:
            name = station if isinstance(station, str) else station.name
            stations = [self.station(name)]
        else:
            stations = list(self.stations.values())
        results = []
        for site in stations:
            for exposure in self._exposures.values():
                if exposure.station.name != site.name:
                    continue
                if window.body is not None and exposure.body != window.body:
                    continue
                results.append(evaluate_exposure(exposure, window,
                                                 leap_seconds))
        return results

    def audit(self, window, station=None, leap_seconds=None):
        return [result.as_dict() for result in
                self.evaluate(window, station, leap_seconds)]

    def apply_window_correction(self, station, window, leap_seconds=None):
        """Re-evaluate only one station's records.

        The result for every other station is left untouched, and no annual
        or global recomputation is attempted.  This mirrors a controlled
        correction of one approved window.
        """

        if not isinstance(window, ScheduleWindow):
            raise TypeError("A ScheduleWindow is required")
        name = station if isinstance(station, str) else station.name
        site = self.station(name)
        results = self.evaluate(window, site, leap_seconds)
        self._station_window[name] = window
        self._station_results[name] = results
        self._history.append({"station": name, "window": window,
                              "results": results})
        return results

    correct_window = apply_window_correction

    def station_results(self, station):
        name = station if isinstance(station, str) else station.name
        return list(self._station_results.get(name, []))

    def as_dicts(self, window=None, station=None, leap_seconds=None):
        if window is None:
            output = []
            for results in self._station_results.values():
                output.extend(result.as_dict() for result in results)
            return output
        return self.audit(window, station, leap_seconds)

    def to_json(self, window=None, station=None, leap_seconds=None):
        return json.dumps(self.as_dicts(window, station, leap_seconds),
                          sort_keys=True)


Archive = ObservationArchive
Observatory = ObservationArchive
Site = Station
