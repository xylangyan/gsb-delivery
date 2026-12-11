# Copyright 2012 (C) Daniel Richman, Adam Greig
#
# This file is part of strict_rfc3339.
#
# strict_rfc3339 is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# strict_rfc3339 is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with strict_rfc3339.  If not, see <http://www.gnu.org/licenses/>.

"""
Super simple lightweight RFC3339 functions
"""

import re
import time
import calendar
import datetime
from fractions import Fraction
from decimal import Decimal

__all__ = ["validate_rfc3339",
           "InvalidRFC3339Error",
           "rfc3339_to_timestamp",
           "timestamp_to_rfc3339_utcoffset",
           "timestamp_to_rfc3339_localoffset",
           "now_to_rfc3339_utcoffset",
           "now_to_rfc3339_localoffset",
           "LeapSecondTable",
           "LeapTable",
           "LeapSecondCalendar",
           "LeapCalendar",
           "LeapSecondError",
           "InvalidLeapSecondError",
           "AmbiguousLeapSecondError",
           "ReconciliationError",
           "Ticket",
           "Reconciler",
           "Reconciliation",
           "ShortLabelIndex",
           "EquidistantTickets",
           "SeriesWindow",
           "PrecisionError",
           "validate_rfc3339_with_table",
           "rfc3339_to_timestamp_with_table",
           "timestamp_to_rfc3339_with_table"]

rfc3339_regex = re.compile(
    r"^(\d\d\d\d)\-(\d\d)\-(\d\d)T"
    r"(\d\d):(\d\d):(\d\d)(\.\d+)?(Z|([+\-])(\d\d):(\d\d))$")


def validate_rfc3339(datestring, leap_table=None):
    """Check an RFC3339 string is valid via a regex and some range checks.

    Without ``leap_table`` the historical strict behaviour is retained and
    second 60 is rejected.  With a table, validity is decided on the UTC day
    the label resolves to, so local labels such as ``00:59:60+01:00`` can be
    valid on a UTC positive-leap day.
    """

    if leap_table is not None:
        return leap_table.valid(datestring)

    m = rfc3339_regex.match(datestring)
    if m is None:
        return False

    groups = m.groups()

    year, month, day, hour, minute, second = [int(i) for i in groups[:6]]

    if not 1 <= year <= 9999:
        # Have to reject this, unfortunately (despite it being OK by rfc3339):
        # calendar.timegm/calendar.monthrange can't cope (since datetime can't)
        return False

    if not 1 <= month <= 12:
        return False

    (_, max_day) = calendar.monthrange(year, month)
    if not 1 <= day <= max_day:
        return False

    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        # forbid leap seconds :-(. See README
        return False

    if groups[7] != "Z":
        (offset_sign, offset_hours, offset_mins) = groups[8:]
        if not (0 <= int(offset_hours) <= 23 and 0 <= int(offset_mins) <= 59):
            return False

    # all OK
    return True


class InvalidRFC3339Error(ValueError):
    """Subclass of ValueError thrown by rfc3339_to_timestamp"""
    pass


def rfc3339_to_timestamp(datestring, leap_table=None):
    """Convert an RFC3339 date-time string to a UTC UNIX timestamp.

    With ``leap_table`` the result is a preserved physical-second value:
    inserted seconds are counted and removed seconds are rejected.
    """

    if leap_table is not None:
        return float(leap_table.from_rfc3339(datestring))

    if not validate_rfc3339(datestring):
        raise InvalidRFC3339Error

    groups = rfc3339_regex.match(datestring).groups()

    time_tuple = [int(p) for p in groups[:6]]
    timestamp = calendar.timegm(time_tuple)

    seconds_part = groups[6]
    if seconds_part is not None:
        timestamp += float("0" + seconds_part)

    if groups[7] != "Z":
        (offset_sign, offset_hours, offset_mins) = groups[8:]
        offset_seconds = int(offset_hours) * 3600 + int(offset_mins) * 60
        if offset_sign == '-':
            offset_seconds = -offset_seconds
        timestamp -= offset_seconds

    return timestamp


def _seconds_and_microseconds(timestamp):
    """
    Split a floating point timestamp into an integer number of seconds since
    the epoch, and an integer number of microseconds (having rounded to the
    nearest microsecond).

    If `_seconds_and_microseconds(x) = (y, z)` then the following holds (up to
    the error introduced by floating point operations):

    * `x = y + z / 1_000_000.`
    * `0 <= z < 1_000_000.`
    """

    if isinstance(timestamp, int):
        return (timestamp, 0)
    else:
        timestamp_us = int(round(timestamp * 1e6))
        return divmod(timestamp_us, 1000000)

def _make_datestring_start(time_tuple, microseconds):
    ds_format = "{0:04d}-{1:02d}-{2:02d}T{3:02d}:{4:02d}:{5:02d}"
    datestring = ds_format.format(*time_tuple)

    seconds_part_str = "{0:06d}".format(microseconds)
    # There used to be a bug here where it could be 1000000
    assert len(seconds_part_str) == 6 and seconds_part_str[0] != '-'
    seconds_part_str = seconds_part_str.rstrip("0")
    if seconds_part_str != "":
        datestring += "." + seconds_part_str

    return datestring


def timestamp_to_rfc3339_utcoffset(timestamp, leap_table=None,
                                   precision=None):
    """Convert a UTC UNIX timestamp to RFC3339, with the offset as 'Z'"""

    if leap_table is not None:
        return leap_table.to_rfc3339(timestamp, offset=0,
                                     precision=precision)

    seconds, microseconds = _seconds_and_microseconds(timestamp)

    time_tuple = time.gmtime(seconds)
    datestring = _make_datestring_start(time_tuple, microseconds)
    datestring += "Z"

    assert abs(rfc3339_to_timestamp(datestring) - timestamp) < 0.000001
    return datestring


def timestamp_to_rfc3339_localoffset(timestamp, leap_table=None,
                                     precision=None):
    """
    Convert a UTC UNIX timestamp to RFC3339, using the local offset.

    localtime() provides the time parts. The difference between gmtime and
    localtime tells us the offset.
    """

    if leap_table is not None:
        time_tuple = time.localtime(
            int(_as_fraction(timestamp)))
        gm_time_tuple = time.gmtime(int(_as_fraction(timestamp)))
        offset = calendar.timegm(time_tuple) - calendar.timegm(gm_time_tuple)
        if abs(offset) % 60 != 0:
            raise ValueError("Your local offset is not a whole minute")
        return leap_table.to_rfc3339(timestamp, offset=offset,
                                     precision=precision)

    seconds, microseconds = _seconds_and_microseconds(timestamp)

    time_tuple = time.localtime(seconds)
    datestring = _make_datestring_start(time_tuple, microseconds)

    gm_time_tuple = time.gmtime(seconds)
    offset = calendar.timegm(time_tuple) - calendar.timegm(gm_time_tuple)

    if abs(offset) % 60 != 0:
        raise ValueError("Your local offset is not a whole minute")

    offset_minutes = abs(offset) // 60
    offset_hours = offset_minutes // 60
    offset_minutes %= 60

    offset_string = "{0:02d}:{1:02d}".format(offset_hours, offset_minutes)

    if offset < 0:
        datestring += "-"
    else:
        datestring += "+"

    datestring += offset_string
    assert abs(rfc3339_to_timestamp(datestring) - timestamp) < 0.000001

    return datestring


def now_to_rfc3339_utcoffset(integer=True):
    """Convert the current time to RFC3339, with the offset as 'Z'"""

    timestamp = time.time()
    if integer:
        timestamp = int(timestamp)
    return timestamp_to_rfc3339_utcoffset(timestamp)


def now_to_rfc3339_localoffset(integer=True):
    """Convert the current time to RFC3339, using the local offset."""

    timestamp = time.time()
    if integer:
        timestamp = int(timestamp)
    return timestamp_to_rfc3339_localoffset(timestamp)




# ---------------------------------------------------------------------------
# Leap-second aware labels
#
# A leap table is a mapping from a UTC day to +1 (insert 23:59:60) or -1
# (omit 23:59:59).  Labels carry a fixed whole-minute offset; validity is
# decided on the UTC day to which the label resolves.
#
# Converting a label to a "physical" second counts every elapsed second
# exactly once across the whole table.  That is the value preserved by the
# elapsed/TAI-style policy.  Converting a physical second back to a label
# first resolves the UTC day and then applies the label's fixed offset, so a
# leap second remains the sixtieth second of its local minute.
# ---------------------------------------------------------------------------

_DAY_SECONDS = 24 * 60 * 60
_LEAP_LABEL_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
    r"(\.\d+)?(Z|([+\-])(\d{2}):(\d{2}))$")

_POLICY_ALIASES = {
    "elapsed": "elapsed", "physical": "elapsed", "actual": "elapsed",
    "seconds": "elapsed", "instant": "elapsed",
    "wall": "wall", "label": "wall", "wallclock": "wall",
    "wall_clock": "wall", "civil": "wall",
    "both": "both", "all": "both", "keep_both": "both",
}


class LeapSecondError(ValueError):
    """Base class for leap-second and label errors."""
    pass


class InvalidLeapSecondError(LeapSecondError):
    """A label does not exist under the supplied leap-second table."""
    pass


class AmbiguousLeapSecondError(LeapSecondError):
    """A label could identify more than one instant under the table."""
    pass


class PrecisionError(ValueError):
    """A value cannot be rendered exactly at the requested precision."""
    pass


class ReconciliationError(ValueError):
    """A ticket cannot satisfy its declared preservation policy."""
    pass


day_seconds = _DAY_SECONDS


def _as_fraction(value):
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, Decimal):
        return Fraction(value)
    return Fraction(value)


def _fraction_digits(value):
    """Return ``(whole, digits)`` for the exact decimal expansion of value.

    A value with a non-terminating decimal expansion raises PrecisionError
    instead of being silently truncated.
    """
    value = _as_fraction(value)
    if value < 0:
        raise PrecisionError("fraction must be non-negative")
    whole = value.numerator // value.denominator
    remainder = value - whole
    numerator, denominator = remainder.numerator, remainder.denominator
    digits = ""
    seen = set()
    while numerator:
        if numerator in seen:
            raise PrecisionError("value has no finite decimal representation")
        seen.add(numerator)
        numerator *= 10
        digit, numerator = divmod(numerator, denominator)
        digits += str(digit)
        if len(digits) > 1000:
            raise PrecisionError("decimal representation is too long")
    return whole, digits


def _precision_value(precision):
    if precision is None:
        return None
    if isinstance(precision, bool):
        raise ValueError("precision must be a non-negative integer")
    if not isinstance(precision, int) or precision < 0:
        raise ValueError("precision must be a non-negative integer")
    return precision


def _format_fraction(value, precision=None):
    """Format a non-negative fraction, requiring an exact decimal.

    With no precision the shortest exact expansion is used.  With ``n``
    digits the value must be exactly representable in ``n`` digits; otherwise
    PrecisionError is raised.  Trailing tail digits are never discarded.
    """
    precision = _precision_value(precision)
    whole, digits = _fraction_digits(value)
    if precision is None:
        return whole, digits
    if len(digits) > precision:
        raise PrecisionError("value needs more fractional digits")
    return whole, digits.ljust(precision, "0")


def _day_number(year, month, day):
    return datetime.date(year, month, day).toordinal()


_EPOCH_ORDINAL = datetime.date(1970, 1, 1).toordinal()


def _physical_day_start(number, cumulative):
    return Fraction((number - _EPOCH_ORDINAL) * _DAY_SECONDS + cumulative)


def _day_parts(number):
    d = datetime.date.fromordinal(number)
    return d.year, d.month, d.day


def _parse_day_end(day):
    if isinstance(day, int):
        return day
    if isinstance(day, (datetime.date, datetime.datetime)):
        d = day.date() if isinstance(day, datetime.datetime) else day
        return _day_number(d.year, d.month, d.day)
    if isinstance(day, (tuple, list)) and len(day) == 3:
        y, m, d = [int(i) for i in day]
        calendar.monthrange(y, m)
        return _day_number(y, m, d)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(day))
    if m is None:
        raise ValueError("expected a YYYY-MM-DD day")
    y, month, d = [int(i) for i in m.groups()]
    calendar.monthrange(y, month)
    return _day_number(y, month, d)


def _parse_offset(groups):
    if groups[7] == "Z":
        return 0
    hours, minutes = int(groups[9]), int(groups[10])
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise InvalidRFC3339Error
    value = hours * 3600 + minutes * 60
    return -value if groups[8] == "-" else value


def _parse_label_fields(datestring):
    """Parse syntax that a leap table may subsequently accept or reject."""
    m = _LEAP_LABEL_RE.match(datestring)
    if m is None:
        raise InvalidRFC3339Error
    groups = m.groups()
    year, month, day, hour, minute, second = [int(i) for i in groups[:6]]
    if not 1 <= year <= 9999:
        raise InvalidRFC3339Error
    if not 1 <= month <= 12:
        raise InvalidRFC3339Error
    _, max_day = calendar.monthrange(year, month)
    if not 1 <= day <= max_day:
        raise InvalidRFC3339Error
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 60):
        raise InvalidRFC3339Error
    text = groups[6]
    fraction = (Fraction(int(text[1:]), 10 ** (len(text) - 1))
                if text is not None else Fraction(0))
    return {
        "year": year, "month": month, "day": day,
        "hour": hour, "minute": minute, "second": second,
        "fraction": fraction, "offset": _parse_offset(groups),
        "day_number": _day_number(year, month, day),
    }


def _local_nominal(fields, second=None):
    if second is None:
        second = fields["second"]
    return Fraction(fields["day_number"] * _DAY_SECONDS
                    + fields["hour"] * 3600 + fields["minute"] * 60
                    + second) + fields["fraction"]


class LeapSecondTable(object):
    """An immutable signed table of leap seconds at UTC day ends.

    Entries are ``(day, direction)`` pairs; direction +1 inserts 23:59:60
    and -1 omits 23:59:59.  A day is therefore 86401, 86400 or 86399
    seconds long.  ``day`` may be ``YYYY-MM-DD``, a date, or ``(y, m, d)``.
    """

    def __init__(self, entries=()):
        if hasattr(entries, "items"):
            entries = entries.items()
        parsed = {}
        for entry in entries:
            if isinstance(entry, str):
                text = entry.strip()
                sign, day = text[0], text[1:]
                if sign not in "+-":
                    raise ValueError("leap entry must start with + or -")
                direction = 1 if sign == "+" else -1
            else:
                day, direction = entry
            number = _parse_day_end(day)
            if direction not in (-1, 1):
                raise ValueError("leap direction must be +1 or -1")
            if number in parsed and parsed[number] != direction:
                raise ValueError("conflicting leap entries for one day")
            parsed[number] = int(direction)
        self._entries = tuple(sorted(parsed.items()))
        self._directions = parsed

    @classmethod
    def from_signs(cls, entries):
        """Build from ``-(day)``/``+(day)`` strings or ``(day, sign)`` pairs."""
        return cls(entries)

    @property
    def entries(self):
        return self._entries

    def __len__(self):
        return len(self._entries)

    def __iter__(self):
        return iter(self._entries)

    def __contains__(self, day):
        return _parse_day_end(day) in self._directions

    def __getitem__(self, day):
        return self._directions[_parse_day_end(day)]

    def direction_for_day(self, number):
        return self._directions.get(number, 0)

    def direction(self, year, month, day):
        return self.direction_for_day(_day_number(year, month, day))

    def day_length(self, day):
        number = _parse_day_end(day) if not isinstance(day, int) else day
        return _DAY_SECONDS + self.direction_for_day(number)

    def cumulative_before(self, day):
        """Leap seconds represented before the start of ``day``."""
        number = _parse_day_end(day) if not isinstance(day, int) else day
        return sum(direction for entry_day, direction in self._entries
                   if entry_day < number)

    def cumulative_after(self, day):
        number = _parse_day_end(day) if not isinstance(day, int) else day
        return sum(direction for entry_day, direction in self._entries
                   if entry_day <= number)

    def total(self):
        return sum(direction for _, direction in self._entries)

    def shift(self, day):
        """Backwards-compatible alias for cumulative_before."""
        return self.cumulative_before(day)

    def day_start(self, day):
        """Physical second at the start of a UTC day (exact Fraction)."""
        number = _parse_day_end(day) if not isinstance(day, int) else day
        return _physical_day_start(number, self.cumulative_before(number))

    def _resolve_physical(self, physical):
        """Return ``(day, within)`` for a physical second value."""
        physical = _as_fraction(physical)
        day = (_EPOCH_ORDINAL
               + physical.numerator // (physical.denominator * _DAY_SECONDS))
        # Cumulative offsets are small in practice, but this remains correct
        # for arbitrary tables and huge values.
        while True:
            start = self.day_start(day)
            if physical < start:
                day -= 1
                continue
            if physical >= start + self.day_length(day):
                day += 1
                continue
            return day, physical - start

    def _render_utc(self, physical):
        """Resolve physical seconds to UTC label fields and direction."""
        day, within = self._resolve_physical(physical)
        direction = self.direction_for_day(day)
        year, month, dom = _day_parts(day)
        if within < _DAY_SECONDS:
            whole = within.numerator // within.denominator
            fraction = within - whole
            hour, rem = divmod(whole, 3600)
            minute, second = divmod(rem, 60)
            if direction == -1 and second == 59:
                raise InvalidLeapSecondError
            return year, month, dom, hour, minute, second, fraction
        if direction == 1 and _DAY_SECONDS <= within < _DAY_SECONDS + 1:
            return year, month, dom, 23, 59, 60, within - _DAY_SECONDS
        raise InvalidLeapSecondError

    def _apply_offset(self, fields, offset):
        year, month, dom, hour, minute, second, fraction = fields
        day = _day_number(year, month, dom)
        if second == 60:
            # A leap second is the 60th second of a local minute: apply the
            # offset to 23:59:59 and keep the following second as :60.
            base = Fraction(day * _DAY_SECONDS + hour * 3600
                            + minute * 60 + 59) + offset
            local_day = base.numerator // (base.denominator * _DAY_SECONDS)
            within = base - local_day * _DAY_SECONDS
            whole = within.numerator // within.denominator
            lhour, rem = divmod(whole, 3600)
            lminute, lsecond = divmod(rem, 60)
            lyear, lmonth, ldom = _day_parts(local_day)
            return lyear, lmonth, ldom, lhour, lminute, 60, fraction
        base = Fraction(day * _DAY_SECONDS + hour * 3600
                        + minute * 60 + second) + fraction + offset
        local_day, within = divmod(base.numerator, base.denominator
                                    * _DAY_SECONDS)
        within = base - local_day * _DAY_SECONDS
        whole = within.numerator // within.denominator
        lhour, rem = divmod(whole, 3600)
        lminute, lsecond = divmod(rem, 60)
        lyear, lmonth, ldom = _day_parts(local_day)
        return lyear, lmonth, ldom, lhour, lminute, lsecond, within - whole

    def to_rfc3339(self, physical_seconds, offset=0, precision=None):
        """Render a preserved physical-second value as a label.

        ``offset`` is a fixed whole number of seconds; RFC3339 labels always
        use whole minutes, so non-minute offsets are rejected.  ``precision``
        is the exact number of fractional digits, or None for the shortest
        exact expansion.  Values needing more digits raise PrecisionError.
        """
        offset = int(offset)
        if offset % 60:
            raise ValueError("RFC3339 offsets must be whole minutes")
        if not -86340 <= offset <= 86340:
            raise ValueError("offset out of range")
        fields = self._apply_offset(self._render_utc(physical_seconds), offset)
        return _format_label(fields, offset, precision)

    def from_rfc3339(self, datestring, offset=None):
        """Return the exact physical second denoted by a label.

        Validity is determined after resolving the label's offset to UTC.
        In particular, a local label may carry ``:60`` at a non-UTC midnight.
        """
        fields = _parse_label_fields(datestring)
        if offset is not None and fields["offset"] != int(offset):
            raise ValueError("label offset does not match requested offset")
        if fields["second"] == 60:
            # A local :60 is one UTC leap second after the instant named by
            # the same label with :59.  Resolve that :59 instant first; this
            # also handles offsets that move the leap second into another
            # local day or a non-midnight local minute.
            base = _local_nominal(fields, second=59) - fields["offset"]
            utc_day = base.numerator // (base.denominator * _DAY_SECONDS)
            within = base - utc_day * _DAY_SECONDS
            if not (_DAY_SECONDS - 1 <= within < _DAY_SECONDS):
                raise InvalidLeapSecondError
            if self.direction_for_day(utc_day) != 1:
                raise InvalidLeapSecondError
            return (_physical_day_start(
                        utc_day, self.cumulative_before(utc_day))
                    + _DAY_SECONDS + fields["fraction"])
        utc_nominal = _local_nominal(fields) - fields["offset"]
        utc_day = utc_nominal.numerator // (utc_nominal.denominator
                                            * _DAY_SECONDS)
        within = utc_nominal - utc_day * _DAY_SECONDS
        if self.direction_for_day(utc_day) == -1:
            if within >= _DAY_SECONDS - 1:
                raise InvalidLeapSecondError
        return (_physical_day_start(utc_day,
                                    self.cumulative_before(utc_day))
                + within)

    def valid(self, datestring):
        try:
            self.from_rfc3339(datestring)
        except (LeapSecondError, InvalidRFC3339Error):
            return False
        return True

    def reversed(self):
        """The table with every adjustment direction reversed."""
        return LeapSecondTable([
            (_day_parts(number), -direction)
            for number, direction in self._entries])

    def copy(self):
        return LeapSecondTable(self._entries)

    def as_dict(self):
        return {_day_parts(number): direction
                for number, direction in self._entries}


LeapTable = LeapSecondTable
LeapSecondCalendar = LeapSecondTable
LeapCalendar = LeapSecondTable


def _format_label(fields, offset, precision=None):
    year, month, dom, hour, minute, second, fraction = fields
    whole, digits = _format_fraction(fraction, precision)
    if whole:
        carry = int(whole)
        if second == 60:
            # 23:59:60 + a whole second becomes the following midnight.
            base = datetime.datetime(year, month, dom, 23, 59, 59)
        else:
            base = datetime.datetime(year, month, dom, hour, minute, second)
        base += datetime.timedelta(seconds=carry)
        year, month, dom = base.year, base.month, base.day
        hour, minute, second = base.hour, base.minute, base.second
    text = "{0:04d}-{1:02d}-{2:02d}T{3:02d}:{4:02d}:{5:02d}".format(
        year, month, dom, hour, minute, second)
    if precision is None:
        if digits:
            text += "." + digits
    else:
        if precision:
            text += "." + digits
    if offset == 0:
        text += "Z"
    else:
        sign = "+" if offset > 0 else "-"
        value = abs(offset)
        text += "{0}{1:02d}:{2:02d}".format(
            sign, value // 3600, (value // 60) % 60)
    return text


def validate_rfc3339_with_table(datestring, leap_table=None):
    """Validate a label, optionally against a leap-second table."""
    if leap_table is None:
        return validate_rfc3339(datestring)
    return leap_table.valid(datestring)


def rfc3339_to_timestamp_with_table(datestring, leap_table=None):
    """Convert a label to a physical second value under a leap table."""
    if leap_table is None:
        return rfc3339_to_timestamp(datestring)
    return leap_table.from_rfc3339(datestring)


def timestamp_to_rfc3339_with_table(timestamp, leap_table, offset=0,
                                    precision=None):
    """Render a physical-second value using a leap table."""
    return leap_table.to_rfc3339(timestamp, offset=offset,
                                 precision=precision)


# ---------------------------------------------------------------------------
# Tickets, reconciliation and the short-label index
# ---------------------------------------------------------------------------

def _normalise_policy(policy):
    if policy is None:
        return "both"
    key = str(policy).strip().lower().replace("-", "_")
    try:
        return _POLICY_ALIASES[key]
    except KeyError:
        raise ValueError("policy must be elapsed, wall or both")


class Ticket(object):
    """A retained old ticket.

    ``original_id`` is the value used to look the ticket up in either
    version.  ``label`` is the old wall-clock label.  ``policy`` says what
    must survive migration: ``elapsed`` (physical value), ``wall`` (the old
    label itself), or ``both``.  ``precision`` optionally fixes the exact
    number of fractional digits required when reprinting.
    """

    def __init__(self, original_id=None, label=None, device="default",
                 policy="both", precision=None, id=None, number=None,
                 old_label=None, ticket_id=None):
        if original_id is None:
            original_id = id if id is not None else (
                number if number is not None else ticket_id)
        if label is None:
            label = old_label
        if original_id is None:
            raise ValueError("a ticket needs an original id")
        if label is None:
            raise ValueError("a ticket needs a label")
        self.original_id = original_id
        self.id = original_id
        self.number = original_id
        self.label = label
        self.old_label = label
        self.device = device
        self.policy = _normalise_policy(policy)
        self.precision = _precision_value(precision)

    def __repr__(self):
        return "Ticket({0!r}, {1!r}, device={2!r}, policy={3!r})".format(
            self.original_id, self.label, self.device, self.policy)

    def as_dict(self):
        return {"original_id": self.original_id, "label": self.label,
                "device": self.device, "policy": self.policy,
                "precision": self.precision}


class Reconciliation(object):
    """The old/new views of one ticket, plus a refusal reason if any."""

    def __init__(self, ticket, old_label, new_label=None, physical=None,
                 status="ok", reason=None, detail=None):
        self.ticket = ticket
        self.original_id = ticket.original_id
        self.id = ticket.original_id
        self.device = ticket.device
        self.policy = ticket.policy
        self.old_label = old_label
        self.new_label = new_label
        self.physical = physical
        self.status = status
        self.reason = reason
        self.detail = detail or {}
        self.pending_review = False

    @property
    def ok(self):
        return self.status == "ok"

    @property
    def rejected(self):
        return self.status == "rejected"

    def __bool__(self):
        return self.ok

    __nonzero__ = __bool__

    def __getitem__(self, key):
        return self.as_dict()[key]

    def as_dict(self):
        return {
            "original_id": self.original_id,
            "device": self.device,
            "policy": self.policy,
            "old_label": self.old_label,
            "new_label": self.new_label,
            "physical": self.physical,
            "status": self.status,
            "reason": self.reason,
            "pending_review": self.pending_review,
            "detail": dict(self.detail),
        }

    def __repr__(self):
        return ("Reconciliation({0!r}, old={1!r}, new={2!r}, "
                "status={3!r}, reason={4!r})").format(
                    self.original_id, self.old_label, self.new_label,
                    self.status, self.reason)


class ShortLabelIndex(object):
    """Per-device duplicate-label index.

    A duplicate is a label with the same second *and* the same fractional
    part in the same device.  At most two such tickets may be pending at
    once; adding a third is refused.  Different devices never collide.
    """

    def __init__(self, limit=2):
        self.limit = limit
        self._groups = {}
        self._pending = set()

    @staticmethod
    def key_for(result):
        return (result.device, result.new_label)

    def add(self, result):
        if not result.ok or result.new_label is None:
            return False
        key = self.key_for(result)
        group = self._groups.setdefault(key, [])
        if len(group) >= self.limit:
            raise ReconciliationError(
                "more than {0} duplicate short labels for device {1!r}".format(
                    self.limit, result.device))
        group.append(result)
        if len(group) == 2:
            for item in group:
                item.pending_review = True
                self._pending.add(item.original_id)
        return result.pending_review

    def collisions(self):
        return {key: tuple(value) for key, value in self._groups.items()
                if len(value) > 1}

    def collisions_for(self, results):
        """Group duplicate labels among a specific collection of results."""
        wanted = {result.original_id for result in results if result.ok}
        grouped = {}
        for key, values in self._groups.items():
            chosen = tuple(r for r in values if r.original_id in wanted)
            if len(chosen) > 1:
                grouped[key] = chosen
        return grouped

    def pending_ids(self):
        return set(self._pending)

    def clear(self):
        self._groups.clear()
        self._pending.clear()


class Reconciler(object):
    """Reconcile old tickets between an old and a new leap-second table."""

    def __init__(self, old_table, new_table=None, limit_duplicates=2):
        self.old_table = (old_table if isinstance(old_table, LeapSecondTable)
                          else LeapSecondTable(old_table))
        if new_table is None:
            self.new_table = self.old_table.reversed()
        else:
            self.new_table = (new_table
                              if isinstance(new_table, LeapSecondTable)
                              else LeapSecondTable(new_table))
        self.short_index = ShortLabelIndex(limit_duplicates)
        self._tickets = {}
        self._results = {}
        self._by_new = {}

    def reconcile(self, ticket):
        """Compute both versions of one ticket without registering it."""
        if not isinstance(ticket, Ticket):
            raise TypeError("expected a Ticket")
        try:
            physical = self.old_table.from_rfc3339(ticket.label)
        except (LeapSecondError, InvalidRFC3339Error) as exc:
            return Reconciliation(
                ticket, ticket.label, None, None, "rejected",
                "invalid_old_label", {"error": type(exc).__name__})
        fields_value = _parse_label_fields(ticket.label)
        offset = fields_value["offset"]
        elapsed_label = None
        elapsed_error = None
        try:
            elapsed_label = self.new_table.to_rfc3339(
                physical, offset=offset, precision=ticket.precision)
        except (LeapSecondError, InvalidRFC3339Error) as exc:
            elapsed_error = type(exc).__name__
        except PrecisionError as exc:
            elapsed_error = "precision_not_representable"

        wall_valid = self.new_table.valid(ticket.label)
        same_label = elapsed_label == ticket.label
        if ticket.policy == "elapsed":
            if elapsed_label is None:
                reason = ("precision_not_representable"
                          if elapsed_error == "precision_not_representable"
                          else "physical_value_unprintable")
                return Reconciliation(ticket, ticket.label, None, physical,
                                      "rejected", reason,
                                      {"error": elapsed_error})
            return Reconciliation(ticket, ticket.label, elapsed_label,
                                  physical)
        if ticket.policy == "wall":
            if not wall_valid:
                return Reconciliation(ticket, ticket.label, None, physical,
                                      "rejected",
                                      "wall_label_invalid_in_new_table",
                                      {"elapsed_candidate": elapsed_label})
            if ticket.precision is not None:
                try:
                    _format_label(
                        (fields_value["year"], fields_value["month"],
                         fields_value["day"], fields_value["hour"],
                         fields_value["minute"], fields_value["second"],
                         fields_value["fraction"]),
                        fields_value["offset"], ticket.precision)
                except PrecisionError:
                    return Reconciliation(
                        ticket, ticket.label, None, physical, "rejected",
                        "precision_not_representable",
                        {"error": "precision_not_representable"})
            return Reconciliation(ticket, ticket.label, ticket.label,
                                  physical)
        # both
        if not wall_valid:
            return Reconciliation(ticket, ticket.label, None, physical,
                                  "rejected", "cannot_preserve_both",
                                  {"elapsed_candidate": elapsed_label,
                                   "wall_valid": False})
        if not same_label:
            return Reconciliation(ticket, ticket.label, None, physical,
                                  "rejected", "cannot_preserve_both",
                                  {"elapsed_candidate": elapsed_label,
                                   "wall_valid": True})
        return Reconciliation(ticket, ticket.label, ticket.label, physical)

    def register(self, ticket, index=True):
        """Reconcile and retain a ticket under its original id."""
        result = self.reconcile(ticket)
        self._tickets[ticket.original_id] = ticket
        self._results[ticket.original_id] = result
        if index:
            try:
                self.short_index.add(result)
            except ReconciliationError:
                # Keep the result; the index refuses the third duplicate,
                # which is itself the refusal reason for that ticket.
                result.status = "rejected"
                result.reason = "short_label_duplicate_overflow"
            if result.ok:
                self._by_new.setdefault(result.new_label, []).append(result)
        return result

    def register_series(self, series, indices=None, device=None):
        """Register tickets from an equidistant series without materialising.

        ``indices`` may be a finite iterable; by default every index is
        visited.  The series itself remains lazy.
        """
        if indices is None:
            indices = range(len(series))
        registered = []
        for index in indices:
            ticket = series.ticket(index)
            if device is not None:
                ticket.device = device
            registered.append(self.register(ticket))
        return registered

    def reopen(self, original_id, table="new"):
        """Return a ticket's legal label from the old or new table.

        The registration itself is the durable "number -> ticket" mapping;
        this method performs a fresh lookup and rejects a label that is no
        longer legal under the requested table.
        """
        result = self._results.get(original_id)
        if result is None:
            raise KeyError(original_id)
        if table == "old":
            chosen = result.old_label
            leap_table = self.old_table
        elif table == "new":
            chosen = result.new_label
            leap_table = self.new_table
        else:
            raise ValueError("table must be 'old' or 'new'")
        if chosen is None:
            raise ReconciliationError(result.reason or "ticket rejected")
        if not leap_table.valid(chosen):
            raise InvalidLeapSecondError(chosen)
        return chosen

    def register_all(self, tickets):
        return [self.register(ticket) for ticket in tickets]

    def result(self, original_id):
        return self._results.get(original_id)

    def ticket(self, original_id):
        return self._tickets.get(original_id)

    def lookup(self, original_id):
        """Return both retained views keyed by the original ticket number."""
        result = self._results.get(original_id)
        if result is None:
            raise KeyError(original_id)
        return {"old": result.old_label, "new": result.new_label,
                "result": result}

    def by_new_label(self, label, device=None):
        """All original ids that produced a given new label."""
        results = self._by_new.get(label, ())
        if device is not None:
            results = [r for r in results if r.device == device]
        return list(results)

    def pending(self):
        return [r for r in self._results.values() if r.pending_review]

    def rejected(self):
        return [r for r in self._results.values() if r.rejected]

    def window(self, start_label, end_label, device=None):
        """Successful tickets whose new label is in ``[start, end)``."""
        start = self.new_table.from_rfc3339(start_label)
        end = self.new_table.from_rfc3339(end_label)
        found = []
        for result in self._results.values():
            if not result.ok:
                continue
            if device is not None and result.device != device:
                continue
            physical = self.new_table.from_rfc3339(result.new_label)
            if start <= physical < end:
                found.append(result)
        return found

    def precision_report(self, tickets, precision):
        """Split tickets into lossless and unrepresentable at ``precision``.

        The preserved label (whether elapsed or wall) is re-rendered at the
        requested exact precision.  Tail digits are never discarded; tickets
        needing more digits are returned in the second list with
        ``reason == "precision_not_representable"``.
        """
        lossless = []
        unrepresentable = []
        for item in tickets:
            ticket = item if isinstance(item, Ticket) else item.ticket
            result = self.reconcile(ticket)
            if result.ok:
                try:
                    fields = _parse_label_fields(result.new_label)
                    _format_label(
                        (fields["year"], fields["month"], fields["day"],
                         fields["hour"], fields["minute"], fields["second"],
                         fields["fraction"]),
                        fields["offset"], precision)
                except PrecisionError:
                    result.status = "rejected"
                    result.reason = "precision_not_representable"
                    result.detail = dict(result.detail)
                    result.detail["error"] = "precision_not_representable"
                    unrepresentable.append(result)
                else:
                    lossless.append(result)
            else:
                unrepresentable.append(result)
        return lossless, unrepresentable


TicketReconciler = Reconciler
Ledger = Reconciler


# ---------------------------------------------------------------------------
# Lazy equidistant ticket segments
# ---------------------------------------------------------------------------

class SeriesWindow(object):
    """Bounds of an arithmetic ticket segment inside a query window.

    The segment is never materialised.  ``first_index``/``last_index`` are
    inclusive; ``count`` is zero for an empty window.  ``first_id`` and
    ``last_id`` are the actual original ticket numbers at those ends.
    """

    def __init__(self, series, first_index, last_index):
        self.series = series
        self.first_index = first_index
        self.last_index = last_index
        self.count = 0 if last_index < first_index else last_index - first_index + 1

    @property
    def empty(self):
        return self.count == 0

    @property
    def first_id(self):
        if self.empty:
            return None
        return self.series.original_id(self.first_index)

    @property
    def last_id(self):
        if self.empty:
            return None
        return self.series.original_id(self.last_index)

    @property
    def ids(self):
        return (self.first_id, self.last_id)

    def __len__(self):
        return self.count

    def __iter__(self):
        for index in self.indices():
            yield self.series.result(index)

    def indices(self):
        for index in range(self.first_index, self.last_index + 1):
            yield index

    def items(self):
        return list(iter(self))

    def valid_items(self, device=None):
        return [result for result in self
                if result.ok and (device is None or result.device == device)]

    def as_dict(self):
        return {"first_index": self.first_index,
                "last_index": self.last_index,
                "count": self.count,
                "first_id": self.first_id,
                "last_id": self.last_id}


class EquidistantTickets(object):
    """A lazy arithmetic progression of tickets.

    ``start_label`` is an old-version label; ``step`` is in seconds;
    ``count`` may be in the billions.  Tickets are generated on demand and
    only the current one is retained.  For ``elapsed`` tickets the physical
    value advances by ``step``.  For ``wall`` tickets the old wall-clock
    label advances by ``step`` and each label is then checked against the
    new table.
    """

    def __init__(self, reconciler, start_label, step, count, start_id=0,
                 policy="elapsed", device="default", precision=None,
                 offset=None):
        if not isinstance(reconciler, Reconciler):
            raise TypeError("expected a Reconciler")
        self.reconciler = reconciler
        self.start_label = start_label
        self.step = _as_fraction(step)
        if self.step <= 0:
            raise ValueError("step must be positive")
        self.count = int(count)
        if self.count < 0:
            raise ValueError("count must be non-negative")
        self.start_id = start_id
        self.policy = _normalise_policy(policy)
        self.device = device
        self.precision = _precision_value(precision)
        parsed = _parse_label_fields(start_label)
        self.offset = parsed["offset"] if offset is None else int(offset)
        self.start_physical = reconciler.old_table.from_rfc3339(start_label)
        self.start_wall = _local_nominal(parsed)

    def original_id(self, index):
        if not 0 <= index < self.count:
            raise IndexError(index)
        return self.start_id + index

    def index_of(self, original_id):
        index = original_id - self.start_id
        if not 0 <= index < self.count:
            raise IndexError(original_id)
        return index

    def ticket(self, index):
        if self.policy == "elapsed":
            physical = self.start_physical + self.step * index
            label = self.reconciler.old_table.to_rfc3339(
                physical, offset=self.offset)
        else:
            nominal = self.start_wall + self.step * index
            label = _format_label_from_local(nominal, self.offset,
                                             self.reconciler.old_table)
        return Ticket(self.original_id(index), label, device=self.device,
                      policy=self.policy, precision=self.precision)

    def result(self, index):
        return self.reconciler.reconcile(self.ticket(index))

    def lookup(self, original_id):
        return self.result(self.index_of(original_id))

    def __iter__(self):
        for index in range(self.count):
            yield self.result(index)

    def __len__(self):
        return self.count

    def _bound_indices(self, low, high):
        """Inclusive indices whose affine value lies in [low, high)."""
        base = (self.start_physical if self.policy == "elapsed"
                else self.start_wall)
        first = (low - base) / self.step
        last = (high - base) / self.step
        # ceil(first), ceil(last) - 1
        def ceil(value):
            return -((-value.numerator) // value.denominator)
        start_index = max(0, ceil(_as_fraction(first)))
        end_index = min(self.count - 1,
                        ceil(_as_fraction(last)) - 1)
        if end_index < start_index:
            return 0, -1
        return start_index, end_index

    def _window_value(self, label):
        if self.policy == "elapsed":
            return self.reconciler.new_table.from_rfc3339(label)
        fields = _parse_label_fields(label)
        # Bring the window label into the segment's fixed local frame so a
        # window written with a different offset still denotes the same
        # wall-clock range.
        return _local_nominal(fields) - fields["offset"] + self.offset

    def window(self, start_label, end_label, device=None):
        """Return bounds for new-version labels in ``[start, end)``.

        Only arithmetic is used, so the calculation is O(1) in memory and
        independent of ``count``.  For a WALL segment, labels that the new
        table rejects in the window are skipped by :meth:`valid_items`.
        """
        if device is not None and device != self.device:
            return SeriesWindow(self, 0, -1)
        low = self._window_value(start_label)
        high = self._window_value(end_label)
        first, last = self._bound_indices(low, high)
        return SeriesWindow(self, first, last)

    def precision_report(self, precision):
        return self.reconciler.precision_report(
            (self.ticket(i) for i in range(self.count)), precision)


Equidistant = EquidistantTickets
TicketSeries = EquidistantTickets


def _format_label_from_local(nominal, offset, leap_table):
    """Render a local nominal second as an old-table label."""
    nominal = _as_fraction(nominal)
    day = nominal.numerator // (nominal.denominator * _DAY_SECONDS)
    within = nominal - day * _DAY_SECONDS
    year, month, dom = _day_parts(day)
    direction = leap_table.direction_for_day(day)
    whole = within.numerator // within.denominator
    fraction = within - whole
    if whole == _DAY_SECONDS and direction == 1:
        hour, minute, second = 23, 59, 60
    else:
        hour, rem = divmod(whole, 3600)
        minute, second = divmod(rem, 60)
    return _format_label((year, month, dom, hour, minute, second, fraction),
                         offset)


def query_window(series, start_label, end_label):
    """Convenience wrapper returning a :class:`SeriesWindow`."""
    return series.window(start_label, end_label)
