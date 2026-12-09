# -*- coding: utf-8 -*-
"""Month-interval due-date arithmetic for the two legacy batch conventions.

The scheduling service inherits two legacy batch processes.  Both parse
their dates with parsedatetime, but they disagree on how monthly due dates
roll forward:

- ``CLAMPED`` ("认被夹短后的实际月底" -- recognises the clamped actual
  month-end): each due date is derived from the *previous* due date.  When
  the day-of-month does not exist in the target month it is clamped to the
  real last day of that month, and the clamped date becomes the base for
  the next step.  Example from 2019-01-31 with a 1-month interval:
  01-31, 02-28, 03-28, 04-28, ...

- ``ANCHOR`` ("认本段起点" -- recognises the segment start): every due
  date of a segment is derived from the segment start; clamping is applied
  per month but never propagates.  Same example: 01-31, 02-28, 03-31,
  04-30, ...

A single plan follows exactly one of the two conventions for its whole
lifetime, across every restart segment.  Both conventions are leap-year
safe (2020-02-29 is a real due date; 2019-02-29 is not).
"""
from bisect import bisect_right
from datetime import date
from math import gcd

CLAMPED = 'clamped'
ANCHOR = 'anchor'
CONVENTIONS = (CLAMPED, ANCHOR)

_MONTH_LENGTHS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_CUM_COMMON = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
_CUM_LEAP = (0, 31, 60, 91, 121, 152, 182, 213, 244, 274, 305, 335)

# Months shorter than 31 days (February handled separately for leap years).
_SHORT_30 = (4, 6, 9, 11)


def is_leap_year(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def month_length(year, month):
    if month == 2 and is_leap_year(year):
        return 29
    return _MONTH_LENGTHS[month - 1]


def ym_of(year, month):
    """Absolute month index for a (year, month) pair."""
    return year * 12 + (month - 1)


def month_length_ym(ym):
    return month_length(ym // 12, ym % 12 + 1)


def add_months_clamped(year, month, day, months):
    """Add ``months`` months, clamping the day to the real month length."""
    ym = ym_of(year, month) + months
    return ym // 12, ym % 12 + 1, min(day, month_length_ym(ym))


def ordinal_of_ym(ym, day):
    """Ordinal (compatible with ``date.toordinal``) for an absolute month
    index plus a day-of-month.  Avoids ``datetime`` overhead in hot loops."""
    year = ym // 12
    leaps = (year - 1) // 4 - (year - 1) // 100 + (year - 1) // 400
    base = 365 * (year - 1) + leaps
    cum = _CUM_LEAP if is_leap_year(year) else _CUM_COMMON
    return base + cum[ym % 12] + day


def _next_clamp_k(ym, day, interval, limit_ym):
    """Smallest step count k >= 1 such that landing month ``ym + k*interval``
    is shorter than ``day`` (i.e. the rolling CLAMPED day would clamp there),
    or ``None`` if no clamp happens at or before ``limit_ym``.

    The day-of-month under the CLAMPED convention decreases monotonically and
    can only change in months shorter than the current day, so clamps are
    found by scanning the reachable month residue classes (at most 12) plus,
    for the day-29-in-February case, up to one full 400-year Gregorian cycle.
    """
    if day <= 28:
        return None
    period = 12 // gcd(interval, 12)
    best = None
    for k0 in range(1, period + 1):
        landing = ym + k0 * interval
        month = landing % 12 + 1
        k = None
        if month in _SHORT_30:
            if day > 30:
                k = k0
        elif month == 2:
            if day > 29:
                k = k0
            else:
                # day == 29 clamps only in a non-leap February.
                t = 0
                while t <= 400:
                    candidate = k0 + t * period
                    if ym + candidate * interval > limit_ym:
                        break
                    if not is_leap_year((ym + candidate * interval) // 12):
                        k = candidate
                        break
                    t += 1
        if k is not None and ym + k * interval <= limit_ym:
            if best is None or k < best:
                best = k
    return best


def is_due_on(seg_starts, interval, convention, target_ord):
    """Fast check: is ``target_ord`` a due date of the schedule?

    ``seg_starts`` is a sorted tuple of segment-start ordinals (the plan
    start followed by every restart date).  The target must fall inside the
    plan span; the caller enforces the plan end.  Runs in O(1) for ANCHOR
    and O(number of clamp events) -- at most a handful -- for CLAMPED.
    """
    idx = bisect_right(seg_starts, target_ord) - 1
    if idx < 0:
        return False
    start = date.fromordinal(seg_starts[idx])
    target = date.fromordinal(target_ord)
    start_ym = ym_of(start.year, start.month)
    target_ym = ym_of(target.year, target.month)
    delta = target_ym - start_ym
    if delta % interval:
        return False
    if convention == ANCHOR:
        return target.day == min(start.day, month_length_ym(target_ym))
    # CLAMPED: walk only the clamp events up to the target month.
    k_target = delta // interval
    ym = start_ym
    day = start.day
    k_done = 0
    while day > 28:
        kc = _next_clamp_k(ym, day, interval, target_ym)
        if kc is None or k_done + kc > k_target:
            break
        k_done += kc
        ym += kc * interval
        day = month_length_ym(ym)
    return target.day == day


def iter_due_ym_day(seg_starts, interval, convention, limit_ord):
    """Yield ``(ym, day, ordinal)`` for every due date below ``limit_ord``.

    ``ym`` is the absolute month index (see ``ym_of``); the ordinal matches
    ``date.toordinal``.  Reference (naive) generator; also used to build
    the due-date index.
    """
    for idx, seg_start in enumerate(seg_starts):
        stop = seg_starts[idx + 1] if idx + 1 < len(seg_starts) else limit_ord
        if stop > limit_ord:
            stop = limit_ord
        if seg_start >= stop:
            continue
        start = date.fromordinal(seg_start)
        start_ym = ym_of(start.year, start.month)
        if convention == ANCHOR:
            k = 0
            while True:
                ym = start_ym + k * interval
                day = min(start.day, month_length_ym(ym))
                if ordinal_of_ym(ym, day) >= stop:
                    break
                yield ym, day, ordinal_of_ym(ym, day)
                k += 1
        else:
            ym = start_ym
            day = start.day
            while True:
                if ordinal_of_ym(ym, day) >= stop:
                    break
                yield ym, day, ordinal_of_ym(ym, day)
                ym += interval
                length = month_length_ym(ym)
                if length < day:
                    day = length


def iter_due_ordinals(seg_starts, interval, convention, limit_ord):
    """Yield every due-date ordinal of the schedule below ``limit_ord``."""
    for _, _, due_ord in iter_due_ym_day(seg_starts, interval, convention,
                                         limit_ord):
        yield due_ord
