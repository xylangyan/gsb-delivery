"""Independent verification of the fast engine.

Every fast-engine result is recomputed through an independent path
that generates the full sessions involved: whole-session minute
indices via `ExchangeCalendar.session_minutes` and whole-session
two-minute period intervals via `ExchangeCalendar.trading_index`.
Boundary errors are verified against the actual
`ExchangeCalendar.minutes_window` out-of-bounds error. The fast
engine must agree with this verification on every window, every
fill boundary and every error.
"""

import pandas as pd

from exchange_calendars.exchange_calendar import ExchangeCalendar

from backtest.engine import ONE_MINUTE_NS, FastEngine


class _SessionCache:
    """Per-session caches for full-session minutes and period bars."""

    def __init__(self, cal: ExchangeCalendar):
        self.cal = cal
        self.minutes: dict[pd.Timestamp, pd.DatetimeIndex] = {}
        self.bars: dict[pd.Timestamp, pd.IntervalIndex] = {}

    def session_minutes(self, session: pd.Timestamp) -> pd.DatetimeIndex:
        if session not in self.minutes:
            self.minutes[session] = self.cal.session_minutes(session)
        return self.minutes[session]

    def session_bars(self, session: pd.Timestamp) -> pd.IntervalIndex:
        if session not in self.bars:
            label = session.date().isoformat()
            index = self.cal.trading_index(label, label, "2min")
            assert isinstance(index, pd.IntervalIndex)
            self.bars[session] = index
        return self.bars[session]


def _verified_window_minutes(
    cal: ExchangeCalendar,
    cache: _SessionCache,
    start_ns: int,
    end_incl_ns: int,
) -> list[int]:
    """Window minutes from the full minutes of overlapping sessions."""
    sched = cal.schedule
    opens = sched["open"].astype("int64")
    closes = sched["close"].astype("int64")
    overlapping = sched.index[(opens <= end_incl_ns) & (closes > start_ns)]
    minutes: list[int] = []
    for session in overlapping:
        full = cache.session_minutes(session)
        minutes.extend(
            m.value for m in full if start_ns <= m.value <= end_incl_ns
        )
    return sorted(minutes)


def _verified_booking(
    cal: ExchangeCalendar,
    cache: _SessionCache,
    fill_ts: pd.Timestamp,
) -> tuple[str, pd.Timestamp, pd.Interval]:
    """Book a fill from full-session minutes and period bars."""
    sched = cal.schedule
    closes = sched["close"].astype("int64")
    candidates = sched.index[closes > fill_ts.value]
    for session in candidates:
        full = cache.session_minutes(session)
        later = full[full >= fill_ts]
        if len(later):
            minute = later[0]
            bars = cache.session_bars(session)
            containing = bars[bars.contains(minute)]
            assert len(containing) == 1
            return session.date().isoformat(), minute, containing[0]
    raise AssertionError("no session found for a bookable fill")


def verify_version(
    cal: ExchangeCalendar, signals: pd.DataFrame
) -> pd.DataFrame:
    """Verify fast-engine results for one calendar version.

    Parameters
    ----------
    cal
        Calendar of the version under verification.
    signals
        Signal windows and fills as returned by
        `backtest.signals.generate_signals`.

    Returns
    -------
    pd.DataFrame
        One row per signal with the fast and verified results and a
        boolean `match` column. `match` is False on any disagreement
        in window minutes, fill boundary, period bar or error.
    """
    fast = FastEngine(cal)
    cache = _SessionCache(cal)
    rows = []
    for signal in signals.itertuples():
        start_ns = signal.window_start.value
        end_incl_ns = start_ns + ONE_MINUTE_NS
        fast_minutes = fast.window_minutes(start_ns, end_incl_ns)
        verified_minutes = _verified_window_minutes(
            cal, cache, start_ns, end_incl_ns
        )
        window_match = fast_minutes == verified_minutes

        fast_booking = fast.book_fill(signal.fill_ts.value)
        if fast_booking.status == "error":
            verified_error = None
            try:
                cal.minutes_window(cal.last_minute, 2)
            except ValueError as exc:
                verified_error = str(exc)
            fill_match = (
                verified_error is not None
                and verified_error == fast_booking.error
            )
            rows.append(
                (
                    signal.signal_id,
                    window_match,
                    fill_match,
                    "error",
                    None,
                    None,
                    fast_booking.error,
                    verified_error,
                )
            )
            continue

        session, minute, bar = _verified_booking(cal, cache, signal.fill_ts)
        fill_match = (
            session == fast_booking.session
            and minute.value == fast_booking.minute_ns
            and bar.left.value == fast_booking.bar_start_ns
            and bar.right.value == fast_booking.bar_end_ns
        )
        rows.append(
            (
                signal.signal_id,
                window_match,
                fill_match,
                "booked",
                session,
                minute.isoformat(),
                None,
                None,
            )
        )
    return pd.DataFrame(
        rows,
        columns=[
            "signal_id",
            "window_match",
            "fill_match",
            "fill_status",
            "verified_session",
            "verified_minute",
            "fast_error",
            "verified_error",
        ],
    )
