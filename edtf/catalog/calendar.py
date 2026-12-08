"""Proleptic Gregorian date helpers for catalog labels."""

from __future__ import annotations

from functools import cache

MIN_YEAR = 1
MAX_YEAR = 9999


def is_leap_year(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def days_in_month(year: int, month: int) -> int:
    if not 1 <= month <= 12:
        raise ValueError(f"month out of range: {month}")
    if month == 2:
        return 29 if is_leap_year(year) else 28
    return (31, 0, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]


def is_valid_date(year: int, month: int, day: int) -> bool:
    if not MIN_YEAR <= year <= MAX_YEAR:
        return False
    if not 1 <= month <= 12:
        return False
    return 1 <= day <= days_in_month(year, month)


@cache
def days_before_year(year: int) -> int:
    previous = year - 1
    return previous * 365 + previous // 4 - previous // 100 + previous // 400


def to_ordinal(year: int, month: int, day: int) -> int:
    if not is_valid_date(year, month, day):
        raise ValueError(f"not a Gregorian date: {year:04d}-{month:02d}-{day:02d}")
    total = days_before_year(year)
    for prefix_month in range(1, month):
        total += days_in_month(year, prefix_month)
    return total + day - 1


def from_ordinal(ordinal: int) -> tuple[int, int, int]:
    if ordinal < 0 or ordinal >= days_before_year(MAX_YEAR + 1):
        raise ValueError(f"ordinal outside supported years: {ordinal}")
    low, high = MIN_YEAR, MAX_YEAR
    while low < high:
        mid = (low + high + 1) // 2
        if days_before_year(mid) <= ordinal:
            low = mid
        else:
            high = mid - 1
    year = low
    remainder = ordinal - days_before_year(year)
    month = 1
    while remainder >= days_in_month(year, month):
        remainder -= days_in_month(year, month)
        month += 1
    return year, month, remainder + 1


def format_date(ordinal: int) -> str:
    year, month, day = from_ordinal(ordinal)
    return f"{year:04d}-{month:02d}-{day:02d}"


def parse_iso_date(value: str) -> int:
    year_s, month_s, day_s = value.split("-")
    return to_ordinal(int(year_s), int(month_s), int(day_s))
