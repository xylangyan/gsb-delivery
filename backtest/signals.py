"""Deterministic generation of the historical strategy signals.

512 two-minute signal windows are scattered over the 20-year
calendar. Each signal carries one simulated fill that executes a
short, deterministic delay after the signal. A handful of signals
are pinned to edge cases (lunch break, early close, session close,
calendar end, DST transitions, weekend); the rest are drawn at
random from a fixed seed, so every rerun produces the same set.
"""

from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

SEED = 20261209
N_SIGNALS = 512
WINDOW = pd.Timedelta(minutes=2)
TZ = ZoneInfo("America/New_York")

# (edge_case, local signal time, fill delay in seconds)
EDGE_CASES: list[tuple[str, str, int]] = [
    ("lunch-fill", "2010-06-15 12:10:00", 45),
    ("erratum-lunch", "2018-03-14 11:50:00", 40),
    ("early-close-cross", "2012-11-23 14:30:00", 50),
    ("close-cross", "2015-09-08 15:59:00", 75),
    ("calendar-end", "2025-12-31 15:59:00", 80),
    ("dst-new-rule", "2007-03-12 08:45:00", 35),
    ("dst-old-rule", "2006-04-03 08:45:00", 35),
    ("weekend", "2014-08-16 10:00:00", 60),
]


def generate_signals() -> pd.DataFrame:
    """Generate the 512 signal windows and their simulated fills.

    Returns
    -------
    pd.DataFrame
        One row per signal with columns: signal_id, edge_case,
        signal_ts, window_start, window_end, fill_ts. All timestamps
        are tz-aware in America/New_York. `window_end` is exclusive.
        Rows are ordered by `signal_ts` and ids are assigned in that
        order.
    """
    rng = np.random.default_rng(SEED)
    n_random = N_SIGNALS - len(EDGE_CASES)

    first_day = pd.Timestamp("2006-01-02")
    n_days = (pd.Timestamp("2025-12-30") - first_day).days + 1
    day_offsets = rng.integers(0, n_days, n_random)
    minute_of_day = rng.integers(6 * 60, 20 * 60, n_random)
    naive = first_day + pd.to_timedelta(
        day_offsets * 24 * 60 + minute_of_day, unit="min"
    )
    random_ts = pd.Series(naive).dt.tz_localize(TZ)
    fill_delays = rng.integers(30, 91, n_random)

    rows = [
        ("random", ts, int(delay)) for ts, delay in zip(random_ts, fill_delays)
    ]
    for edge_case, ts_str, delay in EDGE_CASES:
        rows.append((edge_case, pd.Timestamp(ts_str, tz=TZ), delay))

    frame = pd.DataFrame(rows, columns=["edge_case", "signal_ts", "fill_delay_s"])
    frame = frame.sort_values("signal_ts").reset_index(drop=True)
    frame.insert(0, "signal_id", [f"S{i + 1:04d}" for i in range(len(frame))])
    frame["window_start"] = frame["signal_ts"]
    frame["window_end"] = frame["signal_ts"] + WINDOW
    frame["fill_ts"] = frame["signal_ts"] + pd.to_timedelta(
        frame["fill_delay_s"], unit="s"
    )
    return frame[
        [
            "signal_id",
            "edge_case",
            "signal_ts",
            "window_start",
            "window_end",
            "fill_delay_s",
            "fill_ts",
        ]
    ]
