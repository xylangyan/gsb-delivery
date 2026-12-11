"""Tests for the shift-ledger scenario described in GSB1109-PERSONAL-63331.

The fixtures follow the task statement exactly:

* cumulative TIME samples ``27:00:00.000001`` and ``-00:00:00.000001`` sum to
  exactly 27 hours, while the simple wall clock ``03:00:00`` stays ``03:00``;
* Berlin fall-back day 2026-10-25 has two printed ``02:30`` tickets with
  offsets ``+02:00`` and ``+01:00``; boundaries move from ``00:45Z`` to
  ``01:15Z``; the ``01:00Z`` ticket is the only attribution flip;
* an offset-less ``02:30`` is pending and excluded from shift totals;
* published reports are immutable, corrections are append-only lists, and
  ingestion is idempotent per ``(device_id, sequence)`` while repeated
  sequence numbers across devices stay independent;
* a one-boundary correction over 30 received days is scoped to the affected
  date only.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from pymysql import converters
from pymysql.shift_ledger import (
    CorrectionOutcome,
    LedgerRecord,
    ShiftBoundary,
    ShiftLedger,
    ShiftSide,
    TimeLiteralError,
    build_report_entry,
    parse_offset_minutes,
    parse_time_reading,
    resolve_wall_clock,
    scenario_boundaries,
    scenario_fixture_records,
    UTC,
)

BERLIN_DAY = date(2026, 10, 25)
ORIGINAL_BOUNDARY = ShiftBoundary(
    "original-0045", datetime(2026, 10, 25, 0, 45, tzinfo=UTC)
)
CORRECTED_BOUNDARY = ShiftBoundary(
    "corrected-0115", datetime(2026, 10, 25, 1, 15, tzinfo=UTC)
)


# ---------------------------------------------------------------------------
# TIME sign / fractional digits / duration versus wall clock
# ---------------------------------------------------------------------------


def test_cumulative_samples_preserve_sign_fraction_and_sum_to_27_hours():
    positive = parse_time_reading("27:00:00.000001")
    negative = parse_time_reading("-00:00:00.000001")

    assert positive.raw == "27:00:00.000001"
    assert positive.negative is False
    assert positive.sign == 1
    assert (positive.hours, positive.minutes, positive.seconds) == (27, 0, 0)
    assert positive.fraction_digits == 6
    assert positive.microseconds == 1
    assert positive.duration == timedelta(hours=27, microseconds=1)
    assert positive.format_duration() == "27:00:00.000001"

    assert negative.raw == "-00:00:00.000001"
    assert negative.negative is True
    assert negative.sign == -1
    assert negative.hours == 0
    assert negative.fraction_digits == 6
    assert negative.microseconds == 1
    assert negative.duration == -timedelta(microseconds=1)
    assert negative.format_duration() == "-00:00:00.000001"

    # The two samples in the statement total exactly 27 hours.
    assert positive.duration + negative.duration == timedelta(hours=27)

    # The metadata parser agrees with the driver's own timedelta decoder.
    assert positive.duration == converters.convert_timedelta("27:00:00.000001")
    assert negative.duration == converters.convert_timedelta("-00:00:00.000001")


def test_fractional_digit_count_is_kept_separate_from_value():
    short_fraction = parse_time_reading("03:00:00.5")
    assert short_fraction.fraction_digits == 1
    assert short_fraction.microseconds == 500_000
    assert short_fraction.duration == timedelta(hours=3, microseconds=500_000)
    assert short_fraction.format_duration() == "03:00:00.5"

    four_digits = parse_time_reading("01:02:03.1234")
    assert four_digits.fraction_digits == 4
    assert four_digits.microseconds == 123_400
    assert four_digits.format_duration() == "01:02:03.1234"

    with pytest.raises(TimeLiteralError):
        parse_time_reading("27:00:00X511581")


def test_simple_local_time_stays_wall_clock_without_modulo_wrap():
    simple = parse_time_reading("03:00:00")
    assert simple.is_wall_clock is True
    assert simple.as_wall_time() == time(3, 0, 0)
    assert simple.as_wall_time().isoformat() == "03:00:00"

    cumulative = parse_time_reading("27:00:00")
    assert cumulative.is_wall_clock is False
    with pytest.raises(ValueError, match="duration"):
        cumulative.as_wall_time()

    # The registered wall-clock converter also refuses to wrap 27 hours.
    assert converters.convert_time("03:00:00") == time(3, 0, 0)
    assert converters.convert_time("27:00:00") == "27:00:00"


# ---------------------------------------------------------------------------
# DST fall-back resolution and boundary attribution
# ---------------------------------------------------------------------------


def test_offset_parsing_accepts_the_common_forms():
    assert parse_offset_minutes("+02:00") == 120
    assert parse_offset_minutes("UTC+01:00") == 60
    assert parse_offset_minutes("GMT-05:00") == -300
    assert parse_offset_minutes("+0200") == 120
    assert parse_offset_minutes(90) == 90
    assert parse_offset_minutes(timedelta(hours=2)) == 120
    with pytest.raises(ValueError):
        parse_offset_minutes("02:30")


def test_berlin_two_0230_tickets_resolve_to_distinct_utc_instants():
    first = resolve_wall_clock(BERLIN_DAY, "02:30", "+02:00")
    second = resolve_wall_clock(BERLIN_DAY, "02:30", "+01:00")

    assert first == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert second == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert first < second

    # Cross-check against the real Berlin zone when the zone database exists.
    try:
        from zoneinfo import ZoneInfo
    except ImportError:  # pragma: no cover
        ZoneInfo = None  # type: ignore[assignment]
    if ZoneInfo is not None:
        berlin = ZoneInfo("Europe/Berlin")
        before_fallback = datetime(2026, 10, 25, 2, 30, tzinfo=berlin).replace(fold=0)
        after_fallback = datetime(2026, 10, 25, 2, 30, tzinfo=berlin).replace(fold=1)
        assert before_fallback.astimezone(UTC) == first
        assert after_fallback.astimezone(UTC) == second


def test_fixture_tickets_match_the_statements_attribution_table():
    records = scenario_fixture_records(BERLIN_DAY)
    by_sequence = {record.sequence: record for record in records}

    first_offset = by_sequence["T-0230-CEST"]
    second_offset = by_sequence["T-0230-CET"]
    direct_utc = by_sequence["T-0100-UTC"]
    unmarked = by_sequence["T-0230-UNMARKED"]

    assert first_offset.resolved_utc() == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert second_offset.resolved_utc() == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert direct_utc.resolved_utc() == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    assert unmarked.resolved_utc() is None
    assert unmarked.pending is True

    old_sides = {
        seq: build_report_entry(record, ORIGINAL_BOUNDARY).side
        for seq, record in by_sequence.items()
    }
    new_sides = {
        seq: build_report_entry(record, CORRECTED_BOUNDARY).side
        for seq, record in by_sequence.items()
    }

    assert old_sides["T-0230-CEST"] is ShiftSide.PREVIOUS
    assert new_sides["T-0230-CEST"] is ShiftSide.PREVIOUS
    assert old_sides["T-0230-CET"] is ShiftSide.NEXT
    assert new_sides["T-0230-CET"] is ShiftSide.NEXT
    assert old_sides["T-0100-UTC"] is ShiftSide.NEXT
    assert new_sides["T-0100-UTC"] is ShiftSide.PREVIOUS
    assert old_sides["T-0230-UNMARKED"] is None
    assert new_sides["T-0230-UNMARKED"] is None


def test_boundary_is_inclusive_at_the_handover_instant():
    boundary = ShiftBoundary("b", datetime(2026, 10, 25, 0, 45, tzinfo=UTC))
    at_boundary = datetime(2026, 10, 25, 0, 45, 0, tzinfo=UTC)
    just_before = datetime(2026, 10, 25, 0, 44, 59, tzinfo=UTC)
    assert boundary.classify(at_boundary) is ShiftSide.NEXT
    assert boundary.classify(just_before) is ShiftSide.PREVIOUS

    with pytest.raises(ValueError):
        ShiftBoundary("naive", datetime(2026, 10, 25, 0, 45))


# ---------------------------------------------------------------------------
# Published reports, correction lists and immutability
# ---------------------------------------------------------------------------


def _berlin_ledger_with_tickets() -> ShiftLedger:
    ledger = ShiftLedger()
    for record in scenario_fixture_records(BERLIN_DAY):
        assert ledger.ingest(record) is True
    return ledger


def test_published_report_keeps_old_attribution_after_correction():
    ledger = _berlin_ledger_with_tickets()
    old_report = ledger.publish(BERLIN_DAY, ORIGINAL_BOUNDARY)

    old_by_seq = {entry.sequence: entry for entry in old_report.entries}
    assert old_by_seq["T-0100-UTC"].side is ShiftSide.NEXT
    assert old_by_seq["T-0230-UNMARKED"].side is None

    outcome = ledger.apply_boundary_correction(
        "CORR-BERLIN-0045-TO-0115",
        BERLIN_DAY,
        CORRECTED_BOUNDARY,
        old_boundary=ORIGINAL_BOUNDARY,
    )
    assert isinstance(outcome, CorrectionOutcome)
    assert outcome.duplicate is False

    changes = outcome.notice.changes
    assert len(changes) == 1
    change = changes[0]
    assert change.sequence == "T-0100-UTC"
    assert change.issued_utc == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    assert change.old_side is ShiftSide.NEXT
    assert change.new_side is ShiftSide.PREVIOUS

    new_by_seq = {entry.sequence: entry for entry in outcome.report.entries}
    assert new_by_seq["T-0100-UTC"].side is ShiftSide.PREVIOUS
    assert new_by_seq["T-0230-CEST"].side is ShiftSide.PREVIOUS
    assert new_by_seq["T-0230-CET"].side is ShiftSide.NEXT
    assert new_by_seq["T-0230-UNMARKED"].side is None

    # The already-published old daily report still shows the old attribution.
    old_stored = ledger.published_report(BERLIN_DAY, ORIGINAL_BOUNDARY.version)
    assert old_stored is old_report
    old_sides = {entry.sequence: entry.side for entry in old_stored.entries}
    assert old_sides["T-0100-UTC"] is ShiftSide.NEXT
    assert ledger.current_report(BERLIN_DAY).boundary_version == (
        CORRECTED_BOUNDARY.version
    )

    # Published snapshots are frozen.
    with pytest.raises(AttributeError):
        old_report.boundary_version = "tampered"  # type: ignore[misc]


def test_correction_repush_is_idempotent_and_does_not_duplicate_entries():
    ledger = _berlin_ledger_with_tickets()
    ledger.publish(BERLIN_DAY, ORIGINAL_BOUNDARY)
    first = ledger.apply_boundary_correction(
        "CORR-DUP", BERLIN_DAY, CORRECTED_BOUNDARY, ORIGINAL_BOUNDARY
    )
    second = ledger.apply_boundary_correction(
        "CORR-DUP", BERLIN_DAY, CORRECTED_BOUNDARY, ORIGINAL_BOUNDARY
    )

    assert second.duplicate is True
    assert second.notice is first.notice
    assert second.report is first.report
    assert len(ledger.correction_notices(BERLIN_DAY)) == 1
    assert ledger.published_versions(BERLIN_DAY) == (
        ORIGINAL_BOUNDARY.version,
        CORRECTED_BOUNDARY.version,
    )

    # Re-publishing the same boundary version returns the same snapshot.
    assert ledger.publish(BERLIN_DAY, ORIGINAL_BOUNDARY) is (
        ledger.published_report(BERLIN_DAY, ORIGINAL_BOUNDARY.version)
    )


def test_unoffset_ticket_is_excluded_from_shift_totals():
    records = (
        LedgerRecord(
            device_id="DEV",
            sequence="A",
            report_date=BERLIN_DAY,
            wall_clock="02:30",
            offset="+02:00",
            runtime_raw="01:00:00",
        ),
        LedgerRecord(
            device_id="DEV",
            sequence="B",
            report_date=BERLIN_DAY,
            wall_clock="02:30",
            offset="+01:00",
            runtime_raw="02:00:00",
        ),
        LedgerRecord(
            device_id="DEV",
            sequence="C",
            report_date=BERLIN_DAY,
            issued_utc=datetime(2026, 10, 25, 1, 0, tzinfo=UTC),
            runtime_raw="03:00:00",
        ),
        LedgerRecord(
            device_id="DEV",
            sequence="D-PENDING",
            report_date=BERLIN_DAY,
            wall_clock="02:30",
            offset=None,
            runtime_raw="09:00:00",
        ),
    )
    ledger = ShiftLedger()
    for record in records:
        ledger.ingest(record)

    corrected_report = ledger.publish(BERLIN_DAY, CORRECTED_BOUNDARY)
    assert corrected_report.shift_runtime(ShiftSide.PREVIOUS) == timedelta(hours=4)
    assert corrected_report.shift_runtime(ShiftSide.NEXT) == timedelta(hours=2)
    assert [entry.sequence for entry in corrected_report.pending_entries] == [
        "D-PENDING"
    ]
    # Device actual duration is independent of shift attribution and includes
    # the pending reading.
    assert corrected_report.device_runtime("DEV") == timedelta(hours=15)


# ---------------------------------------------------------------------------
# Idempotent ingestion and cross-device sequence reuse
# ---------------------------------------------------------------------------


def test_repeated_sequence_across_devices_stays_independent():
    day = date(2026, 10, 25)
    ledger = ShiftLedger()
    device_a = LedgerRecord(
        device_id="DEVICE-A",
        sequence="MEAS-27",
        report_date=day,
        runtime_raw="27:00:00.000001",
    )
    device_b = LedgerRecord(
        device_id="DEVICE-B",
        sequence="MEAS-27",
        report_date=day,
        runtime_raw="-00:00:00.000001",
    )

    assert ledger.ingest(device_a) is True
    assert ledger.ingest(device_a) is False  # correction/record re-delivery
    assert ledger.ingest(device_b) is True  # same sequence, other device
    assert ledger.ingest(device_b) is False

    assert len(ledger.records(day)) == 2
    assert ledger.device_runtime_total("DEVICE-A") == timedelta(
        hours=27, microseconds=1
    )
    assert ledger.device_runtime_total("DEVICE-B") == -timedelta(microseconds=1)
    # The two devices' samples aggregate to exactly 27 hours.
    assert ledger.runtime_total(day) == timedelta(hours=27)


# ---------------------------------------------------------------------------
# Thirty-day scope of a single boundary change
# ---------------------------------------------------------------------------


def test_single_boundary_change_over_thirty_days_is_scoped_to_one_date():
    first_day = date(2026, 9, 26)
    days = [first_day + timedelta(days=i) for i in range(30)]
    assert days[-1] == BERLIN_DAY

    ledger = ShiftLedger()
    published = {}
    boundaries = {}
    for index, day in enumerate(days[:-1]):
        record = LedgerRecord(
            device_id=f"DEVICE-{index % 4}",
            sequence=f"SEQ-{index}",
            report_date=day,
            wall_clock="12:00",
            offset="+00:00",
            runtime_raw=f"{index % 24:02d}:00:00",
        )
        assert ledger.ingest(record) is True
        boundary = ShiftBoundary(
            f"boundary-{day.isoformat()}",
            datetime(day.year, day.month, day.day, 0, 45, tzinfo=UTC),
        )
        boundaries[day] = boundary
        published[day] = ledger.publish(day, boundary)

    for record in scenario_fixture_records(BERLIN_DAY):
        ledger.ingest(record)
    published[BERLIN_DAY] = ledger.publish(BERLIN_DAY, ORIGINAL_BOUNDARY)

    outcome = ledger.apply_boundary_correction(
        "CORR-ONLY-BERLIN",
        BERLIN_DAY,
        CORRECTED_BOUNDARY,
        ORIGINAL_BOUNDARY,
    )
    assert [change.sequence for change in outcome.notice.changes] == ["T-0100-UTC"]

    # Every other date keeps its exact published snapshot and queryable result.
    for day in days[:-1]:
        assert ledger.published_report(day, boundaries[day].version) is published[day]
        assert ledger.current_report(day) is published[day]
        assert ledger.correction_notices(day) == ()

    assert ledger.correction_notices() == (outcome.notice,)
    assert ledger.correction_notices(BERLIN_DAY) == (outcome.notice,)

    # The Berlin old report is still the original publication; only the new
    # current report carries the corrected attribution list.
    assert (
        ledger.published_report(BERLIN_DAY, ORIGINAL_BOUNDARY.version)
        is published[BERLIN_DAY]
    )
    assert ledger.current_report(BERLIN_DAY) is outcome.report


def test_scenario_boundaries_helper_matches_statement():
    original, corrected = scenario_boundaries()
    assert original.utc == datetime(2026, 10, 25, 0, 45, tzinfo=UTC)
    assert corrected.utc == datetime(2026, 10, 25, 1, 15, tzinfo=UTC)
