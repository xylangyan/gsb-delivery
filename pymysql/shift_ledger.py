"""Shift ledger: reconcile MySQL ``TIME`` readings with local shift boundaries.

The device ledger reads two kinds of ``TIME`` values from the same driver:

* cumulative runtime readings, which are durations.  They may exceed 24 hours
  or be negative, for example ``27:00:00.000001`` and
  ``-00:00:00.000001``; the two samples sum to exactly 27 hours.  Such a
  value must never be reduced modulo 24 hours and rendered as a wall clock
  (the old report turned ``27:00:00`` into ``03:00``).
* simple local wall-clock moments such as ``03:00:00``, which keep being
  displayed as a wall clock via :class:`datetime.time`.

During an autumn clock rollback the same printed local moment can occur
twice.  On 2026-10-25 in Berlin, two tickets both printed ``02:30`` carry
fixed offsets ``UTC+02:00`` (instant ``00:30Z``) and ``UTC+01:00``
(``01:30Z``).  A ticket whose wall clock has no offset is ambiguous and stays
``pending``; it never enters shift totals.

A shift boundary is an UTC hand-over instant.  With the original boundary
``00:45Z`` and the corrected one ``01:15Z``:

* the ``00:30Z`` ticket is in the previous shift under both versions;
* the ``01:30Z`` ticket is in the next shift under both versions;
* the ticket issued at ``01:00Z`` moves from next shift to previous shift.

Published daily reports are immutable snapshots.  A late boundary correction
records only the tickets whose attribution changes and publishes a new
report version; old reports and other dates stay untouched.  Ingestion is
idempotent on ``(device_id, sequence)``: re-delivering a record or a
correction never books it twice, while the same sequence number reused by a
different device stays an independent record with its own duration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Optional, Union

from .converters import convert_timedelta

UTC = timezone.utc

TIME_LITERAL_RE = re.compile(
    r"^(?P<sign>-)?(?P<hours>\d{1,3}):(?P<minutes>\d{1,2}):"
    r"(?P<seconds>\d{1,2})(?:\.(?P<fraction>\d{1,6}))?$"
)

WALL_CLOCK_RE = re.compile(
    r"^(?P<hours>\d{1,2}):(?P<minutes>\d{2})"
    r"(?::(?P<seconds>\d{2}))?(?:\.(?P<fraction>\d{1,6}))?$"
)

OFFSET_RE = re.compile(
    r"^(?:UTC|GMT)?[ \t]*(?P<sign>[+-])[ \t]*"
    r"(?P<hours>\d{1,2})(?::?(?P<minutes>\d{2}))?$",
    re.IGNORECASE,
)

OffsetValue = Union[int, str, timedelta]

__all__ = [
    "TimeLiteralError",
    "TimeReading",
    "parse_time_reading",
    "parse_duration",
    "parse_offset_minutes",
    "offset_timezone",
    "resolve_wall_clock",
    "ShiftSide",
    "ShiftBoundary",
    "LedgerRecord",
    "ReportEntry",
    "build_report_entry",
    "DailyReport",
    "AttributionChange",
    "CorrectionNotice",
    "CorrectionOutcome",
    "ShiftLedger",
    "scenario_fixture_records",
    "scenario_boundaries",
    "driver_timedelta",
    "UTC",
]


class TimeLiteralError(ValueError):
    """Raised when a MySQL TIME literal does not match the driver grammar."""


def _fraction_to_microseconds(fraction: Optional[str]) -> int:
    if not fraction:
        return 0
    return int(fraction.ljust(6, "0")[:6])


@dataclass(frozen=True)
class TimeReading:
    """A parsed MySQL TIME literal with its original spelling preserved.

    ``raw`` keeps the exact text returned by the driver, while ``negative``,
    ``fraction_digits`` and :attr:`duration` expose the sign, the printed
    fractional precision and the resolved signed duration separately so each
    can be checked independently.
    """

    raw: str
    negative: bool
    hours: int
    minutes: int
    seconds: int
    microseconds: int
    fraction_digits: int

    @property
    def sign(self) -> int:
        return -1 if self.negative else 1

    @property
    def duration(self) -> timedelta:
        """The signed duration represented by the literal."""
        magnitude = timedelta(
            hours=self.hours,
            minutes=self.minutes,
            seconds=self.seconds,
            microseconds=self.microseconds,
        )
        return -magnitude if self.negative else magnitude

    @property
    def is_wall_clock(self) -> bool:
        """True for a non-negative time-of-day inside ``00:00:00..23:59:59``."""
        return not self.negative and self.hours <= 23

    def as_wall_time(self) -> time:
        """Return a :class:`datetime.time` for a simple local wall clock.

        Durations of 24 hours or more (or negative values) are rejected
        instead of being wrapped modulo 24 hours.
        """
        if not self.is_wall_clock:
            raise ValueError(
                f"{self.raw!r} is a duration of {self.hours} hour(s), "
                "not a wall-clock time"
            )
        return time(
            hour=self.hours,
            minute=self.minutes,
            second=self.seconds,
            microsecond=self.microseconds,
        )

    def format_duration(self) -> str:
        """Render the reading as a canonical signed MySQL TIME literal."""
        sign = "-" if self.negative else ""
        if self.fraction_digits:
            fraction = f"{self.microseconds:06d}"[: self.fraction_digits]
            return (
                f"{sign}{self.hours:02d}:{self.minutes:02d}:"
                f"{self.seconds:02d}.{fraction}"
            )
        return f"{sign}{self.hours:02d}:{self.minutes:02d}:{self.seconds:02d}"


def parse_time_reading(raw: Union[str, bytes]) -> TimeReading:
    """Parse a MySQL ``TIME`` literal into a :class:`TimeReading`.

    The grammar is the same one used by :func:`pymysql.converters.convert_timedelta`
    (optional leading sign, one to three hour digits and one to six
    fractional digits), but the original sign and fractional digit count are
    retained on the result.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("ascii")
    match = TIME_LITERAL_RE.fullmatch(raw)
    if match is None:
        raise TimeLiteralError(f"invalid MySQL TIME literal: {raw!r}")
    fraction = match.group("fraction")
    return TimeReading(
        raw=raw,
        negative=match.group("sign") == "-",
        hours=int(match.group("hours")),
        minutes=int(match.group("minutes")),
        seconds=int(match.group("seconds")),
        microseconds=_fraction_to_microseconds(fraction),
        fraction_digits=len(fraction) if fraction else 0,
    )


def parse_duration(raw: Union[str, bytes]) -> timedelta:
    """Parse a MySQL TIME literal as a signed :class:`timedelta`."""
    return parse_time_reading(raw).duration


def parse_offset_minutes(offset: OffsetValue) -> int:
    """Normalize a fixed UTC offset to signed minutes.

    Accepts an integer number of minutes, a :class:`timedelta`, or a string
    such as ``"+02:00"``, ``"UTC+01:00"`` or ``"-0500"``.
    """
    if isinstance(offset, int):
        return offset
    if isinstance(offset, timedelta):
        return int(offset.total_seconds() // 60)
    text = str(offset).strip()
    match = OFFSET_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"invalid UTC offset: {offset!r}")
    sign = -1 if match.group("sign") == "-" else 1
    hours = int(match.group("hours"))
    minutes = int(match.group("minutes") or 0)
    return sign * (hours * 60 + minutes)


def offset_timezone(offset: OffsetValue) -> timezone:
    """Return a fixed-offset :class:`timezone` for ``offset``."""
    return timezone(timedelta(minutes=parse_offset_minutes(offset)))


def resolve_wall_clock(
    day: date,
    wall_clock: str,
    offset: OffsetValue,
) -> datetime:
    """Resolve a printed local wall time plus its fixed offset to UTC.

    The wall clock is interpreted on ``day`` with the supplied fixed offset;
    no zone database is required, which also makes the two repeated
    ``02:30`` readings of a fall-back day unambiguous once their offsets are
    known.
    """
    match = WALL_CLOCK_RE.fullmatch(wall_clock)
    if match is None:
        raise ValueError(f"invalid wall-clock time: {wall_clock!r}")
    fraction = match.group("fraction")
    local = datetime(
        day.year,
        day.month,
        day.day,
        hour=int(match.group("hours")),
        minute=int(match.group("minutes")),
        second=int(match.group("seconds") or 0),
        microsecond=_fraction_to_microseconds(fraction),
        tzinfo=offset_timezone(offset),
    )
    return local.astimezone(UTC)


class ShiftSide(str, Enum):
    """Attribution of a ticket relative to a shift hand-over boundary."""

    PREVIOUS = "previous"
    NEXT = "next"


@dataclass(frozen=True)
class ShiftBoundary:
    """A named shift hand-over instant, always stored as aware UTC."""

    version: str
    utc: datetime

    def __post_init__(self) -> None:
        if self.utc.tzinfo is None or self.utc.utcoffset() is None:
            raise ValueError("shift boundary must be timezone-aware")
        object.__setattr__(self, "utc", self.utc.astimezone(UTC))

    def classify(self, issued_utc: datetime) -> ShiftSide:
        """Classify an issue instant.

        Instants strictly before the boundary belong to the previous shift;
        instants at or after the hand-over belong to the next shift.
        """
        if issued_utc.tzinfo is None or issued_utc.utcoffset() is None:
            raise ValueError("issue instant must be timezone-aware")
        instant = issued_utc.astimezone(UTC)
        if instant < self.utc:
            return ShiftSide.PREVIOUS
        return ShiftSide.NEXT


@dataclass(frozen=True)
class LedgerRecord:
    """One received measurement/ticket record from a device.

    The dedup identity is ``(device_id, sequence)``: a re-delivered record
    for the same device and test sequence is the same booking, while the same
    sequence number on another device is a separate record with its own
    duration.
    """

    device_id: str
    sequence: str
    report_date: date
    runtime_raw: Optional[str] = None
    wall_clock: Optional[str] = None
    offset: Optional[OffsetValue] = None
    issued_utc: Optional[datetime] = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.device_id, self.sequence)

    def runtime(self) -> Optional[timedelta]:
        if self.runtime_raw is None:
            return None
        return parse_duration(self.runtime_raw)

    def offset_minutes(self) -> Optional[int]:
        if self.offset is None:
            return None
        return parse_offset_minutes(self.offset)

    def resolved_utc(self) -> Optional[datetime]:
        """The true issuance instant, or ``None`` when it cannot be resolved.

        An explicit ``issued_utc`` wins; otherwise a printed wall clock plus
        its offset is resolved.  A wall clock without an offset (the
        unmarked ``02:30``) returns ``None`` and stays pending.
        """
        if self.issued_utc is not None:
            if self.issued_utc.tzinfo is None:
                return self.issued_utc.replace(tzinfo=UTC)
            return self.issued_utc.astimezone(UTC)
        if self.wall_clock is not None and self.offset is not None:
            return resolve_wall_clock(self.report_date, self.wall_clock, self.offset)
        return None

    @property
    def pending(self) -> bool:
        return self.resolved_utc() is None


@dataclass(frozen=True)
class ReportEntry:
    """One immutable row of a published daily report."""

    device_id: str
    sequence: str
    report_date: date
    side: Optional[ShiftSide]
    wall_clock: Optional[str]
    offset_minutes: Optional[int]
    issued_utc: Optional[datetime]
    runtime_raw: Optional[str]
    runtime: Optional[timedelta]

    @property
    def is_pending(self) -> bool:
        return self.side is None


def build_report_entry(record: LedgerRecord, boundary: ShiftBoundary) -> ReportEntry:
    issued = record.resolved_utc()
    side = None if issued is None else boundary.classify(issued)
    return ReportEntry(
        device_id=record.device_id,
        sequence=record.sequence,
        report_date=record.report_date,
        side=side,
        wall_clock=record.wall_clock,
        offset_minutes=record.offset_minutes(),
        issued_utc=issued,
        runtime_raw=record.runtime_raw,
        runtime=record.runtime(),
    )


@dataclass(frozen=True)
class DailyReport:
    """An immutable published daily report snapshot."""

    report_date: date
    boundary_version: str
    boundary_utc: datetime
    entries: tuple[ReportEntry, ...]
    published_at: Optional[datetime] = None

    def entries_for(
        self,
        side: Optional[ShiftSide] = None,
        device_id: Optional[str] = None,
    ) -> tuple[ReportEntry, ...]:
        result = []
        for entry in self.entries:
            if side is not None and entry.side != side:
                continue
            if device_id is not None and entry.device_id != device_id:
                continue
            result.append(entry)
        return tuple(result)

    @property
    def pending_entries(self) -> tuple[ReportEntry, ...]:
        return tuple(entry for entry in self.entries if entry.is_pending)

    def shift_runtime(
        self,
        side: ShiftSide,
        device_id: Optional[str] = None,
    ) -> timedelta:
        """Sum known runtimes of classified entries for one shift.

        Pending (offset-less) tickets are excluded by definition because they
        have no reliable shift attribution.
        """
        total = timedelta()
        for entry in self.entries_for(side=side, device_id=device_id):
            if entry.runtime is not None:
                total += entry.runtime
        return total

    def device_runtime(self, device_id: str) -> timedelta:
        """Sum every known runtime for a device, regardless of shift side."""
        total = timedelta()
        for entry in self.entries_for(device_id=device_id):
            if entry.runtime is not None:
                total += entry.runtime
        return total


@dataclass(frozen=True)
class AttributionChange:
    """A ticket whose shift attribution changed between two boundary versions."""

    device_id: str
    sequence: str
    report_date: date
    wall_clock: Optional[str]
    offset_minutes: Optional[int]
    issued_utc: datetime
    old_side: ShiftSide
    new_side: ShiftSide


@dataclass(frozen=True)
class CorrectionNotice:
    """The append-only correction list produced for one boundary revision."""

    correction_id: str
    report_date: date
    old_boundary: ShiftBoundary
    new_boundary: ShiftBoundary
    changes: tuple[AttributionChange, ...]
    created_at: datetime


@dataclass(frozen=True)
class CorrectionOutcome:
    """Result of applying (or re-delivering) a boundary correction."""

    notice: CorrectionNotice
    report: DailyReport
    duplicate: bool


class ShiftLedger:
    """In-memory shift ledger with idempotent ingestion and versioned reports.

    The ledger keeps booked records keyed by ``(device_id, sequence)``,
    immutable published reports keyed by ``(report_date, boundary_version)``
    and correction notices keyed by ``correction_id``.
    """

    def __init__(self, now: Optional[datetime] = None) -> None:
        self._records: dict[tuple[str, str], LedgerRecord] = {}
        self._reports: dict[date, dict[str, DailyReport]] = {}
        self._boundaries: dict[date, ShiftBoundary] = {}
        self._outcomes: dict[str, CorrectionOutcome] = {}
        self._notices_by_date: dict[date, list[CorrectionNotice]] = {}
        self._now = now

    def _timestamp(self) -> datetime:
        if self._now is not None:
            return self._now
        return datetime.now(UTC)

    # -- ingestion ---------------------------------------------------------

    def ingest(self, record: LedgerRecord) -> bool:
        """Book a received record.

        Returns ``True`` when the record was newly booked and ``False`` when
        the same ``(device_id, sequence)`` was already received (a re-push),
        in which case no duplicate entry is added.
        """
        if record.key in self._records:
            return False
        self._records[record.key] = record
        return True

    def records(self, report_date: Optional[date] = None) -> tuple[LedgerRecord, ...]:
        records = self._records.values()
        if report_date is not None:
            records = (r for r in records if r.report_date == report_date)
        return tuple(records)

    def pending_records(
        self, report_date: Optional[date] = None
    ) -> tuple[LedgerRecord, ...]:
        return tuple(r for r in self.records(report_date) if r.pending)

    def runtime_total(
        self,
        report_date: Optional[date] = None,
        device_id: Optional[str] = None,
    ) -> timedelta:
        total = timedelta()
        for record in self.records(report_date):
            if device_id is not None and record.device_id != device_id:
                continue
            runtime = record.runtime()
            if runtime is not None:
                total += runtime
        return total

    def device_runtime_total(self, device_id: str) -> timedelta:
        return self.runtime_total(device_id=device_id)

    # -- reports -----------------------------------------------------------

    def build_report(self, report_date: date, boundary: ShiftBoundary) -> DailyReport:
        entries = tuple(
            build_report_entry(record, boundary) for record in self.records(report_date)
        )
        return DailyReport(
            report_date=report_date,
            boundary_version=boundary.version,
            boundary_utc=boundary.utc,
            entries=entries,
        )

    def publish(self, report_date: date, boundary: ShiftBoundary) -> DailyReport:
        """Build and store an immutable report for a boundary version.

        Publishing the same ``(date, version)`` again returns the stored
        snapshot instead of creating a second publication.
        """
        versions = self._reports.setdefault(report_date, {})
        existing = versions.get(boundary.version)
        if existing is not None:
            if existing.boundary_utc != boundary.utc:
                raise ValueError(
                    f"boundary version {boundary.version!r} for {report_date} "
                    "was already published with a different instant"
                )
            return existing
        report = self.build_report(report_date, boundary)
        published = DailyReport(
            report_date=report.report_date,
            boundary_version=report.boundary_version,
            boundary_utc=report.boundary_utc,
            entries=report.entries,
            published_at=self._timestamp(),
        )
        versions[boundary.version] = published
        self._boundaries[report_date] = boundary
        return published

    def published_report(
        self, report_date: date, version: str
    ) -> Optional[DailyReport]:
        return self._reports.get(report_date, {}).get(version)

    def current_report(self, report_date: date) -> Optional[DailyReport]:
        boundary = self._boundaries.get(report_date)
        if boundary is None:
            return None
        return self._reports.get(report_date, {}).get(boundary.version)

    def published_versions(self, report_date: date) -> tuple[str, ...]:
        return tuple(self._reports.get(report_date, {}).keys())

    # -- boundary corrections ---------------------------------------------

    def apply_boundary_correction(
        self,
        correction_id: str,
        report_date: date,
        new_boundary: ShiftBoundary,
        old_boundary: Optional[ShiftBoundary] = None,
    ) -> CorrectionOutcome:
        """Apply a late shift-boundary correction for one date.

        Only records whose attribution changes between the old and new
        boundaries are included in the correction notice.  A new immutable
        report version is published for ``new_boundary``; earlier reports are
        left untouched.  Re-delivering the same ``correction_id`` returns
        the original outcome without producing another notice or report.
        """
        existing_outcome = self._outcomes.get(correction_id)
        if existing_outcome is not None:
            return CorrectionOutcome(
                notice=existing_outcome.notice,
                report=existing_outcome.report,
                duplicate=True,
            )

        original = old_boundary or self._boundaries.get(report_date)
        if original is None:
            raise ValueError(
                f"no original boundary known for {report_date}; pass old_boundary"
            )
        if original.version == new_boundary.version:
            raise ValueError("correction must use a new boundary version")

        changes = []
        for record in self.records(report_date):
            issued = record.resolved_utc()
            if issued is None:
                continue
            old_side = original.classify(issued)
            new_side = new_boundary.classify(issued)
            if old_side != new_side:
                changes.append(
                    AttributionChange(
                        device_id=record.device_id,
                        sequence=record.sequence,
                        report_date=report_date,
                        wall_clock=record.wall_clock,
                        offset_minutes=record.offset_minutes(),
                        issued_utc=issued,
                        old_side=old_side,
                        new_side=new_side,
                    )
                )
        change_tuple = tuple(changes)
        notice = CorrectionNotice(
            correction_id=correction_id,
            report_date=report_date,
            old_boundary=original,
            new_boundary=new_boundary,
            changes=change_tuple,
            created_at=self._timestamp(),
        )
        report = self.publish(report_date, new_boundary)
        self._notices_by_date.setdefault(report_date, []).append(notice)
        outcome = CorrectionOutcome(notice=notice, report=report, duplicate=False)
        self._outcomes[correction_id] = outcome
        return outcome

    def correction_notices(
        self, report_date: Optional[date] = None
    ) -> tuple[CorrectionNotice, ...]:
        if report_date is not None:
            return tuple(self._notices_by_date.get(report_date, ()))
        return tuple(
            notice for notices in self._notices_by_date.values() for notice in notices
        )


def scenario_fixture_records(day: date) -> tuple[LedgerRecord, ...]:
    """Return the four Berlin tickets from the task scenario.

    The two ``02:30`` tickets carry their real fixed offsets; the ``01:00Z``
    ticket carries its directly known issuance instant; the offset-less
    ``02:30`` is pending.
    """
    return (
        LedgerRecord(
            device_id="BERLIN-DEVICE",
            sequence="T-0230-CEST",
            report_date=day,
            wall_clock="02:30",
            offset="+02:00",
        ),
        LedgerRecord(
            device_id="BERLIN-DEVICE",
            sequence="T-0230-CET",
            report_date=day,
            wall_clock="02:30",
            offset="+01:00",
        ),
        LedgerRecord(
            device_id="BERLIN-DEVICE",
            sequence="T-0100-UTC",
            report_date=day,
            issued_utc=datetime(day.year, day.month, day.day, 1, 0, tzinfo=UTC),
        ),
        LedgerRecord(
            device_id="BERLIN-DEVICE",
            sequence="T-0230-UNMARKED",
            report_date=day,
            wall_clock="02:30",
            offset=None,
        ),
    )


def scenario_boundaries() -> tuple[ShiftBoundary, ShiftBoundary]:
    """Return the original (``00:45Z``) and corrected (``01:15Z``) boundaries."""
    return (
        ShiftBoundary(
            "original-0045",
            datetime(2026, 10, 25, 0, 45, tzinfo=UTC),
        ),
        ShiftBoundary(
            "corrected-0115",
            datetime(2026, 10, 25, 1, 15, tzinfo=UTC),
        ),
    )


# The driver's own decoder must agree with the metadata-preserving parser on
# ordinary values; this alias makes the shared semantics explicit.
def driver_timedelta(raw: Union[str, bytes]) -> timedelta:
    parsed = convert_timedelta(raw)
    if not isinstance(parsed, timedelta):
        raise TimeLiteralError(f"driver rejected TIME literal: {raw!r}")
    return parsed
