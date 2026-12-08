"""Query engines that resolve signal windows and book fills.

`FastEngine` answers every query arithmetically from the session
schedule. It never materializes the calendar's minute bars, so its
peak memory does not grow with the number of period bars that the
queries never touch.

`BaselineEngine` answers each window with an independent
`ExchangeCalendar.minutes_in_range` call. The first call
materializes the minute bars of the whole 20-year calendar, which
is exactly the waste the fast engine removes.
"""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from exchange_calendars.exchange_calendar import ExchangeCalendar

ONE_MINUTE_NS = 60 * 1_000_000_000
BAR_NS = 2 * ONE_MINUTE_NS
UTC = "UTC"


def ceil_minute(ns: int) -> int:
    """Round a nanosecond timestamp up to a whole minute."""
    rem = ns % ONE_MINUTE_NS
    return ns if rem == 0 else ns + (ONE_MINUTE_NS - rem)


@dataclass
class Booking:
    """Result of booking one simulated fill."""

    status: str  # "booked" or "error"
    session: str | None
    minute_ns: int | None
    bar_start_ns: int | None
    bar_end_ns: int | None
    error: str | None


class ScheduleView:
    """Numpy view over a calendar's session schedule.

    Reads only the session open/close/break boundaries. Never
    touches the calendar's minute index.
    """

    def __init__(self, cal: ExchangeCalendar):
        sched = cal.schedule
        self.sessions = sched.index
        self.opens = sched["open"].astype("int64").to_numpy()
        self.closes = sched["close"].astype("int64").to_numpy()
        self.has_break = sched["break_start"].notna().to_numpy()
        self.break_starts = sched["break_start"].astype("int64").to_numpy()
        self.break_ends = sched["break_end"].astype("int64").to_numpy()

    @property
    def n_sessions(self) -> int:
        """Number of sessions in the schedule."""
        return len(self.sessions)

    @property
    def last_trading_minute(self) -> int:
        """Last trading minute of the calendar as nanoseconds.

        The calendar is constructed with the default side "left",
        so the close is not a trading minute.
        """
        return int(self.closes[-1]) - ONE_MINUTE_NS


class FastEngine:
    """Resolve windows and fills from the session schedule alone."""

    def __init__(self, cal: ExchangeCalendar):
        self.cal = cal
        self.view = ScheduleView(cal)

    def window_minutes(self, start_ns: int, end_incl_ns: int) -> list[int]:
        """Trading minute labels m with start <= m <= end_incl.

        Parameters
        ----------
        start_ns
            Window start as UTC nanoseconds.
        end_incl_ns
            Inclusive window end as UTC nanoseconds.
        """
        view = self.view
        out: list[int] = []
        lo = int(view.closes.searchsorted(start_ns, side="right"))
        hi = int(view.opens.searchsorted(end_incl_ns, side="right"))
        for idx in range(lo, hi):
            open_ = int(view.opens[idx])
            close = int(view.closes[idx])
            if view.has_break[idx]:
                segments = (
                    (open_, int(view.break_starts[idx])),
                    (int(view.break_ends[idx]), close),
                )
            else:
                segments = ((open_, close),)
            for seg_lo, seg_hi in segments:
                minute = ceil_minute(max(start_ns, seg_lo))
                last = min(end_incl_ns, seg_hi - ONE_MINUTE_NS)
                while minute <= last:
                    out.append(minute)
                    minute += ONE_MINUTE_NS
        return out

    def first_trading_minute(self, ts_ns: int) -> tuple[int, int] | None:
        """First trading minute at or after a timestamp.

        Returns
        -------
        tuple of (minute_ns, session_index) or None
            None if the timestamp lies beyond the calendar's last
            trading minute.
        """
        view = self.view
        if ts_ns > view.last_trading_minute:
            return None
        minute = ceil_minute(ts_ns)
        idx = int(view.closes.searchsorted(minute, side="right"))
        open_ = int(view.opens[idx])
        if minute < open_:
            return open_, idx
        if view.has_break[idx]:
            break_start = int(view.break_starts[idx])
            break_end = int(view.break_ends[idx])
            if break_start <= minute < break_end:
                return break_end, idx
        return minute, idx

    def bar_for(self, session_idx: int, minute_ns: int) -> tuple[int, int]:
        """Two-minute period bar that contains a trading minute.

        Bars tile each subsession from its open, matching the
        calendar's trading index for a two-minute period.
        """
        view = self.view
        if (
            view.has_break[session_idx]
            and minute_ns >= int(view.break_ends[session_idx])
        ):
            sub_open = int(view.break_ends[session_idx])
        else:
            sub_open = int(view.opens[session_idx])
        offset = (minute_ns - sub_open) // BAR_NS
        left = sub_open + offset * BAR_NS
        return left, left + BAR_NS

    def book_fill(self, fill_ns: int) -> Booking:
        """Book a simulated fill to its session and period bar.

        The fill books to the first trading minute at or after its
        timestamp. A fill beyond the calendar's last trading minute
        cannot be booked and returns an error that mirrors the one
        raised by `ExchangeCalendar.minutes_window`.
        """
        resolved = self.first_trading_minute(fill_ns)
        if resolved is None:
            last = pd.Timestamp(self.view.last_trading_minute, tz=UTC)
            message = (
                "Minutes window cannot end after the calendar's last"
                f" minute ({last}). `count` cannot be higher than 1 for"
                f" `minute` '{last}'."
            )
            return Booking("error", None, None, None, None, message)
        minute_ns, idx = resolved
        bar_start, bar_end = self.bar_for(idx, minute_ns)
        session = self.view.sessions[idx].date().isoformat()
        return Booking("booked", session, minute_ns, bar_start, bar_end, None)


class BaselineEngine:
    """Per-window independent queries against the calendar.

    Each window is resolved with its own `minutes_in_range` call.
    The first call materializes the minute bars of the whole
    calendar and keeps them alive for the rest of the run.
    """

    def __init__(self, cal: ExchangeCalendar):
        self.cal = cal

    def window_minutes(
        self, start: pd.Timestamp, end_incl: pd.Timestamp
    ) -> list[pd.Timestamp]:
        """Trading minutes between two minutes, inclusive."""
        return list(self.cal.minutes_in_range(start, end_incl))
