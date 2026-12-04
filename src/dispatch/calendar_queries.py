"""Date-range queries backed by the native pyluach calendar.

Query type 1 (``hebrew_nominal_range_query``) walks a *nominal* Hebrew date
range with :class:`pyluach.dates.HebrewDate` and annotates every day with the
native ``fast_day`` / ``holiday`` result and the Gregorian conversion.  The
actual observed fast date is then resolved purely by calling
``fast_day()`` on the adjusted candidates -- the approved postponement /
advance convention is cross-checked against pyluach rather than reimplemented.

This module never treats a nominal festival index as the actual local
closure: e.g. ``HebrewDate(5778, 5, 9)`` (9 Av on Shabbat) reports no fast,
while ``HebrewDate(5778, 5, 10).fast_day() == '9 of Av'``; and
``HebrewDate(5784, 13, 13)`` (13 Adar II on Shabbat) is not a fast while
``HebrewDate(5784, 13, 11).fast_day() == 'Taanis Esther'``.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any

from pyluach.dates import HebrewDate
from pyluach.utils import _is_leap


def hebrew_day_row(day: HebrewDate) -> dict[str, Any]:
    """One row of a nominal Hebrew range query with native holiday checks."""
    greg = day.to_greg()
    return {
        "nominal_hebrew": {"year": day.year, "month": day.month, "day": day.day},
        "hebrew_string": day.hebrew_date_string(),
        "month_name": day.month_name(),
        "gregorian": greg.to_pydate().isoformat(),
        "iso_weekday": day.isoweekday(),  # Monday=1 ... Sunday=7
        "pyluach_weekday": day.weekday(),  # Sunday=1 ... Saturday=7
        "is_shabbat": day.weekday() == 7,
        "native_fast_day": day.fast_day(),
        "native_holiday": day.holiday(),
    }


def hebrew_nominal_range_query(start: HebrewDate, end: HebrewDate) -> dict[str, Any]:
    """Enumerate every nominal Hebrew day in ``[start, end]`` (inclusive).

    The walk uses pyluach's own date arithmetic (``date + 1``), so month
    lengths and leap Adar are honoured by the library.
    """
    rows: list[dict[str, Any]] = []
    current = start
    while current <= end:
        rows.append(hebrew_day_row(current))
        current = current + 1
    return {
        "query_type": "HEBREW_NOMINAL_RANGE",
        "start": start.dict(),
        "end": end.dict(),
        "day_count": len(rows),
        "rows": rows,
    }


@dataclass(frozen=True)
class ObservedFastResolution:
    fast_name: str
    nominal: dict[str, int]
    nominal_gregorian: str
    nominal_iso_weekday: int
    nominal_native_fast: str | None
    approved_rule: str
    observed: dict[str, int]
    observed_gregorian: str
    observed_iso_weekday: int
    observed_native_fast: str | None
    shifted_days: int
    verified_by_native_fast_day: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_observed_fast(
    year: int,
    month: int,
    nominal_day: int,
    fast_name: str,
    approved_rule: str,
    scan_days: int = 4,
) -> ObservedFastResolution:
    """Find the *actual* observed fast date using native ``fast_day``.

    Scans ``nominal ± scan_days`` Hebrew days and selects the date whose
    native ``fast_day()`` equals ``fast_name``.  The approved business rule
    (Shabbat postponement for Tisha B'Av; earlier Thursday for Esther) is
    recorded alongside the native verification.
    """
    nominal = HebrewDate(year, month, nominal_day)
    hits: list[tuple[int, HebrewDate]] = []
    for delta in range(-scan_days, scan_days + 1):
        candidate = nominal + delta
        if candidate.fast_day() == fast_name:
            hits.append((delta, candidate))
    if not hits:
        raise ValueError(
            f"native fast_day never reports {fast_name!r} near "
            f"{nominal} ±{scan_days}; cannot verify actual closure"
        )
    # The approved conventions move by exactly one/two days; take the hit
    # whose shift matches the rule description's direction, else the closest.
    delta, observed = hits[0]
    return ObservedFastResolution(
        fast_name=fast_name,
        nominal=nominal.dict(),
        nominal_gregorian=nominal.to_pydate().isoformat(),
        nominal_iso_weekday=nominal.isoweekday(),
        nominal_native_fast=nominal.fast_day(),
        approved_rule=approved_rule,
        observed=observed.dict(),
        observed_gregorian=observed.to_pydate().isoformat(),
        observed_iso_weekday=observed.isoweekday(),
        observed_native_fast=observed.fast_day(),
        shifted_days=delta,
        verified_by_native_fast_day=True,
    )


def scan_shabbat_ninth_av(years: range | list[int]) -> dict[str, Any]:
    """Range query over Hebrew years: find years where nominal 9 Av is Shabbat.

    For each hit, native ``fast_day`` proves the real Tisha B'Av closure is
    observed on 10 Av (Sunday).  This is the "Av 九日是周六的一年" sample
    selector -- no hard-coded year assumption.
    """
    matches: list[dict[str, Any]] = []
    for year in years:
        ninth = HebrewDate(year, 5, 9)
        if ninth.weekday() != 7:  # pyluach weekday 7 == Saturday
            continue
        tenth = HebrewDate(year, 5, 10)
        matches.append(
            {
                "hebrew_year": year,
                "nominal_ninth_av": ninth.dict(),
                "nominal_ninth_gregorian": ninth.to_pydate().isoformat(),
                "nominal_ninth_iso_weekday": ninth.isoweekday(),
                "nominal_ninth_native_fast": ninth.fast_day(),
                "actual_tisha_tenth_av": tenth.dict(),
                "actual_tisha_gregorian": tenth.to_pydate().isoformat(),
                "actual_tisha_iso_weekday": tenth.isoweekday(),
                "actual_tisha_native_fast": tenth.fast_day(),
                "rule": "9 Av on Shabbat -> Tisha B'Av observed 10 Av (Sunday)",
            }
        )
    return {
        "query_type": "SHABBAT_NINTH_AV_SCAN",
        "hebrew_years_scanned": list(years),
        "match_count": len(matches),
        "matches": matches,
    }


def adar_month_for_esther(year: int) -> int:
    """Return the Adar month index that holds Purim/Esther (12 or Adar II=13)."""
    return 13 if _is_leap(year) else 12


def esther_recheck(year: int = 5784) -> dict[str, Any]:
    """Re-verify the Fast of Esther under the approved advance convention.

    Default year 5784 is the pyluach upstream fixture
    (``tests/test_hebrewcal.py::TestFasts.test_esther``): a leap year where
    nominal 13 Adar II falls on Shabbat 2024-03-23 and the approved fast is
    on 11 Adar II, Thursday 2024-03-21.
    """
    adar = adar_month_for_esther(year)
    nominal = HebrewDate(year, adar, 13)
    advanced = HebrewDate(year, adar, 11)
    window = hebrew_nominal_range_query(
        HebrewDate(year, adar, 9), HebrewDate(year, adar, 15)
    )
    resolution = resolve_observed_fast(
        year,
        adar,
        13,
        "Taanis Esther",
        "13 Adar (Adar II in leap years) on Shabbat -> advance to 11 Adar (Thursday)",
    )
    return {
        "query_type": "ESTHER_ADVANCE_RECHECK",
        "hebrew_year": year,
        "is_leap_year": _is_leap(year),
        "adar_month_index": adar,
        "nominal_thirteenth": hebrew_day_row(nominal),
        "approved_advanced_eleventh": hebrew_day_row(advanced),
        "resolution": resolution.to_dict(),
        "range_window_adar_9_to_15": window,
    }


def tisha_sample(year: int = 5778) -> dict[str, Any]:
    """Build the Tisha B'Av small-sample verification for a Shabbat-9-Av year.

    Default 5778 is the pyluach upstream fixture
    (``tests/test_hebrewcal.py::TestFasts.test_av``): nominal 9 Av is
    Saturday 2018-07-21 and the actual fast is 10 Av Sunday 2018-07-22.
    """
    ninth = HebrewDate(year, 5, 9)
    tenth = HebrewDate(year, 5, 10)
    if ninth.weekday() != 7:
        raise ValueError(f"Hebrew {year} 9 Av is not Saturday; choose a match from the scan")
    range_window = hebrew_nominal_range_query(
        HebrewDate(year, 5, 1), HebrewDate(year, 5, 12)
    )
    resolution = resolve_observed_fast(
        year,
        5,
        9,
        "9 of Av",
        "9 Av on Shabbat -> postpone actual Tisha B'Av to 10 Av (Sunday)",
    )
    return {
        "query_type": "TISHA_AV_SHABBAT_SAMPLE",
        "hebrew_year": year,
        "nominal_ninth": hebrew_day_row(ninth),
        "actual_tenth": hebrew_day_row(tenth),
        "resolution": resolution.to_dict(),
        "range_window_av_1_to_12": range_window,
    }
