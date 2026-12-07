"""Time coordinate helpers using cfgrib's exact GRIB-to-CF conversion."""

from __future__ import annotations

import datetime as _dt

from cfgrib import cfmessage

EPOCH = _dt.datetime(1970, 1, 1)


class _KeyView:
    """Minimal mapping adapter so cfgrib computed-key getters read plain dicts."""

    def __init__(self, values: dict[str, object]):
        self._values = values

    def __getitem__(self, key: str) -> object:
        return self._values[key.partition(":")[0]]


def grib_ref_time_s(data_date: int, data_time: int) -> int:
    """Seconds since 1970-01-01 for GRIB dataDate/dataTime, as cfgrib does."""
    return int(
        cfmessage.from_grib_date_time(
            _KeyView({"dataDate": data_date, "dataTime": data_time})
        )
    )


def grib_step_s(end_step: int, step_units: int) -> tuple[int, float]:
    """Return ``(step_seconds, step_hours)`` using the ecCodes unit table."""
    unit_seconds = cfmessage.GRIB_STEP_UNITS_TO_SECONDS[step_units]
    if unit_seconds is None:
        raise ValueError(f"unsupported GRIB stepUnits={step_units!r}")
    step_hours = cfmessage.from_grib_step(
        _KeyView({"endStep": end_step, "stepUnits": step_units})
    )
    return int(round(step_hours * 3600.0)), float(step_hours)


def grib_valid_native_s(validity_date: int, validity_time: int) -> int:
    return int(
        cfmessage.from_grib_date_time(
            _KeyView({"validityDate": validity_date, "validityTime": validity_time})
        )
    )


def iso_utc(seconds: int) -> str:
    """Format epoch seconds as a naive UTC ISO-8601 string (GRIB has no zone)."""
    return (EPOCH + _dt.timedelta(seconds=int(seconds))).strftime("%Y-%m-%dT%H:%M:%S")


def format_step(step_s: int) -> str:
    hours, remainder = divmod(step_s, 3600)
    minutes, seconds = divmod(remainder, 60)
    if seconds:
        return f"{hours}h{minutes}m{seconds}s"
    if minutes:
        return f"{hours}h{minutes}m"
    return f"{hours}h"
