"""Calendar versions used by the historical backtest.

Three sheets of the same fictional New York exchange are defined:

- ``v1``: the trading times as originally published. Continuous
  09:30-16:00 session on every weekday. No lunch break and no early
  closes.
- ``v2``: the corrected sheet. Adds the lunch break 12:00-13:00 and
  the early closes (14:00) that the exchange later published.
- ``v2e``: the corrected sheet plus one erratum that affects lunch.
  From 2016-07-01 the lunch break starts at 11:30, not 12:00.

All sheets span 20 years (2006-01-02 to 2025-12-31) in
America/New_York, a zone whose DST start rule changed in 2007, so the
span covers different DST starts.
"""

from datetime import time
from typing import Literal
from zoneinfo import ZoneInfo

import pandas as pd

from exchange_calendars.exchange_calendar import ExchangeCalendar

CALENDAR_START = "2006-01-02"
CALENDAR_END = "2025-12-31"
LUNCH_ERRATUM_DATE = pd.Timestamp("2016-07-01")
EARLY_CLOSE_TIME = time(14, 0)

Version = Literal["v1", "v2", "v2e"]


def early_close_dates() -> pd.DatetimeIndex:
    """Early-close dates recorded by the corrected sheet.

    The exchange closes at 14:00 on the last weekday on or before
    July 3 and on the Friday after the fourth Thursday of November
    of every year covered by the calendar.
    """
    dates = []
    for year in range(2006, 2026):
        july3 = pd.Timestamp(year, 7, 3)
        while july3.weekday() >= 5:
            july3 -= pd.Timedelta(days=1)
        dates.append(july3)
        thursdays = pd.date_range(
            pd.Timestamp(year, 11, 1), pd.Timestamp(year, 11, 30), freq="W-THU"
        )
        dates.append(thursdays[3] + pd.Timedelta(days=1))
    return pd.DatetimeIndex(sorted(dates))


class PublishedCalendarV1(ExchangeCalendar):
    """Trading times as originally published (the old sheet)."""

    name = "BTPUB1"
    tz = ZoneInfo("America/New_York")
    open_times = ((None, time(9, 30)),)
    close_times = ((None, time(16, 0)),)


class CorrectedCalendarV2(PublishedCalendarV1):
    """Corrected sheet: adds the lunch break and early closes."""

    name = "BTCOR2"
    break_start_times = ((None, time(12, 0)),)
    break_end_times = ((None, time(13, 0)),)

    @property
    def special_closes_adhoc(self) -> list[tuple[time, pd.DatetimeIndex]]:
        return [(EARLY_CLOSE_TIME, early_close_dates())]


class CorrectedCalendarV2Erratum(CorrectedCalendarV2):
    """Corrected sheet plus the erratum that affects lunch.

    From 2016-07-01 the lunch break starts at 11:30. The old sheet
    is not amended; it is simply reopened as-is for the rerun.
    """

    name = "BTCOR2E"
    break_start_times = (
        (None, time(12, 0)),
        (LUNCH_ERRATUM_DATE, time(11, 30)),
    )


_VERSIONS = {
    "v1": PublishedCalendarV1,
    "v2": CorrectedCalendarV2,
    "v2e": CorrectedCalendarV2Erratum,
}


def get_calendar(
    version: Version,
    start: str | None = None,
    end: str | None = None,
) -> ExchangeCalendar:
    """Return a calendar of the given sheet version.

    Parameters
    ----------
    version
        Sheet version: "v1" (as published), "v2" (corrected) or
        "v2e" (corrected plus the lunch erratum).
    start
        First session date, defaults to `CALENDAR_START`.
    end
        Last session date, defaults to `CALENDAR_END`.
    """
    cls = _VERSIONS[version]
    return cls(
        start=start or CALENDAR_START,
        end=end or CALENDAR_END,
    )
