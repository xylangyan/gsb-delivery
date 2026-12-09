# -*- coding: utf-8 -*-
"""Date parsing for the scheduling service.

Both legacy batch processes parse their dates with parsedatetime, so every
human-entered date in the service (plan starts, restart orders, paper
receipt dates, query dates) goes through the same parser here.
"""
import datetime as _dt

import parsedatetime as _pdt

_calendar = _pdt.Calendar()


def parse_date(value):
    """Parse ``value`` into a ``datetime.date``.

    Accepts ``datetime.date``/``datetime.datetime`` instances verbatim and
    parses strings with parsedatetime (e.g. ``'2019-01-31'``,
    ``'January 31, 2019'``, ``'31 Jan 2019'``).
    """
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, str):
        struct, context = _calendar.parse(value)
        if not context or not context.hasDateOrTime:
            raise ValueError('unparseable date: %r' % (value,))
        return _dt.date(struct.tm_year, struct.tm_mon, struct.tm_mday)
    raise TypeError('expected a date or date string, got %r' % (value,))
