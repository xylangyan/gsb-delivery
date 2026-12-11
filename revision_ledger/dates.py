"""Date provenance classification for source originals.

The reconciliation story hinges on three different source states that a naive
cleaning step would collapse into one "unknown" bucket:

* ``A`` arrives as SQL ``NULL``  -> Python ``None`` (an explicit source null,
  still waiting for investigation).
* ``B`` arrives as the MySQL zero date ``0000-00-00`` -> the raw string is an
  anomalous but *real* source observation that must stay visible in history.
* ``C`` arrives as a real calendar date (the 7th).

This module classifies a raw fetched value without ever rewriting one anomaly
into another: a zero date is never converted to ``None`` and a SQL null is
never manufactured into a zero date.
"""

from __future__ import annotations

import datetime as _datetime
from dataclasses import dataclass
from enum import Enum
from typing import Any

ZERO_DATE = "0000-00-00"
ZERO_DATETIME = "0000-00-00 00:00:00"

_DATE_PARTS = 3


class DateProvenance(str, Enum):
    """How a source date value should be interpreted."""

    SQL_NULL = "sql_null"
    MYSQL_ZERO_DATE = "mysql_zero_date"
    VALID_DATE = "valid_date"
    UNPARSED = "unparsed"

    @property
    def is_business_day(self) -> bool:
        return self is DateProvenance.VALID_DATE


@dataclass(frozen=True)
class SourceDate:
    """A classified source date with its original raw value preserved."""

    kind: DateProvenance
    raw: Any
    day: str | None
    note: str | None = None

    @property
    def is_null(self) -> bool:
        return self.kind is DateProvenance.SQL_NULL

    @property
    def is_zero_date(self) -> bool:
        return self.kind is DateProvenance.MYSQL_ZERO_DATE

    @property
    def business_day(self) -> str | None:
        return self.day if self.kind.is_business_day else None

    def to_report_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "raw": self.raw,
            "day": self.day,
            "note": self.note,
        }


def _decode_text(value: bytes | bytearray | str) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("ascii")
    return value


def is_mysql_zero_date(value: Any) -> bool:
    """Return True for the MySQL zero date / zero datetime tokens."""
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(value, str):
        return False
    text = value.strip()
    return text == ZERO_DATE or text.startswith(ZERO_DATE + " ")


def parse_source_date(value: Any) -> SourceDate:
    """Classify a raw source date value.

    The ``raw`` field always retains the value exactly as fetched, so callers
    can audit the original anomaly later.  Valid dates are normalized to an
    ISO ``YYYY-MM-DD`` business day; nulls and zero dates never receive a
    business day.
    """
    if value is None:
        return SourceDate(
            kind=DateProvenance.SQL_NULL,
            raw=None,
            day=None,
            note="source column is SQL NULL; kept as explicit pending null",
        )

    if isinstance(value, (_datetime.date, _datetime.datetime)):
        day = value.isoformat()[:10]
        return SourceDate(
            kind=DateProvenance.VALID_DATE,
            raw=value,
            day=day,
        )

    if isinstance(value, (bytes, bytearray, str)):
        text = _decode_text(value)
        if is_mysql_zero_date(text):
            return SourceDate(
                kind=DateProvenance.MYSQL_ZERO_DATE,
                raw=text,
                day=None,
                note="MySQL zero date anomaly preserved verbatim; not SQL NULL",
            )
        parts = text.split("-", _DATE_PARTS - 1)
        if len(parts) == _DATE_PARTS:
            try:
                year, month, day = (int(part) for part in parts)
                parsed = _datetime.date(year, month, day)
            except (ValueError, TypeError):
                return SourceDate(
                    kind=DateProvenance.UNPARSED,
                    raw=text,
                    day=None,
                    note="illegal or unparseable source date retained as raw text",
                )
            return SourceDate(
                kind=DateProvenance.VALID_DATE,
                raw=text,
                day=parsed.isoformat(),
            )

    return SourceDate(
        kind=DateProvenance.UNPARSED,
        raw=value,
        day=None,
        note="unsupported date value type retained for audit",
    )


def business_day_of(value: Any) -> str | None:
    """Convenience helper returning the ISO business day or ``None``."""
    return parse_source_date(value).business_day
