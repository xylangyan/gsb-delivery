# -*- coding: utf-8 -*-


import datetime

import pytest

from pymeeus.Angle import Angle
from pymeeus.Coordinates import (
    azimuth_from_north,
    azimuth_in_window,
    normalize_azimuth,
)
from pymeeus.Epoch import Epoch
from pymeeus.Observation import (
    EXCLUDED,
    INCLUDED,
    PENDING,
    Exposure,
    ObservationArchive,
    ScheduleWindow,
    Station,
    business_day,
    display_azimuth,
    evaluate_exposure,
)


def test_epoch_keeps_distinct_microsecond_samples():
    first = Epoch(datetime.datetime(2020, 1, 1, 0, 0, 0, 1), utc=True)
    second = Epoch(datetime.datetime(2020, 1, 1, 0, 0, 0, 2), utc=True)
    assert first.exact_microseconds() != second.exact_microseconds()
    assert first != second
    assert not first == second


def test_epoch_same_real_instant_utc_and_tt():
    utc = Epoch(datetime.datetime(2020, 1, 1, 0, 0, 0), utc=True)
    tt = Epoch(datetime.datetime(2020, 1, 1, 0, 1, 9, 184000))
    assert utc.exact_microseconds() == tt.exact_microseconds()
    assert utc == tt


def test_epoch_explicit_local_offset():
    local = Epoch(2020, 1, 1, 8, 0, 0, local=True, local_offset=8 * 3600)
    utc = Epoch(2020, 1, 1, 0, 0, 0, utc=True)
    assert local.exact_microseconds() == utc.exact_microseconds()
    assert local.get_full_date(utc=True) == (2020, 1, 1, 0, 0, 0.0)
    assert local.get_full_date(local=True, local_offset=8 * 3600) == \
        (2020, 1, 1, 8, 0, 0.0)


@pytest.mark.parametrize("azimuth,start,end,expected", [
    (359.0, 350.0, 10.0, True),
    (0.0, 350.0, 10.0, True),
    (9.999999, 350.0, 10.0, True),
    (10.0, 350.0, 10.0, False),
    (349.0, 350.0, 10.0, False),
    (350.0, 350.0, 10.0, True),
    (180.0, 180.0, 180.0, False),
    (0.0, 0.0, 360.0, True),
    (123.25, 0.0, 360.0, True),
])
def test_azimuth_window_half_open_and_wrapped(azimuth, start, end,
                                              expected):
    assert azimuth_in_window(azimuth, start, end) == expected


def test_azimuth_north_zero_east_ninety():
    assert azimuth_from_north(180.0) == 0.0
    assert azimuth_from_north(270.0) == 90.0
    assert azimuth_from_north(0.0) == 180.0
    assert azimuth_from_north(90.0) == 270.0
    assert normalize_azimuth(-1.0) == 359.0


def test_station_business_day_is_half_open_at_boundary():
    station = Station("A", 40, 0, utc_offset=3600, day_start=6 * 3600)
    before = datetime.datetime(2020, 1, 1, 4, 59, 59, 999999)
    boundary = datetime.datetime(2020, 1, 1, 5, 0, 0)
    assert business_day(before, station) == datetime.date(2019, 12, 31)
    assert business_day(boundary, station) == datetime.date(2020, 1, 1)
    start, end = station.business_day_bounds(datetime.date(2020, 1, 1))
    assert start == _to_tt_usec(boundary) < end
    assert end - start == 86400 * 1000000


def _to_tt_usec(value):
    return Epoch(value, utc=True).exact_microseconds()


def test_archive_merges_equivalent_credentials_only():
    station = Station("A", 40, 0)
    archive = ObservationArchive([station])
    utc = archive.add_utc("A", "sun", datetime.datetime(2020, 1, 1, 0, 0))
    equivalent_tt = archive.add_tt(
        "A", "sun", datetime.datetime(2020, 1, 1, 0, 1, 9, 184000))
    assert utc is equivalent_tt
    assert len(archive.exposures) == 1
    assert len(utc.credentials) == 2

    different = archive.add_utc(
        "A", "sun", datetime.datetime(2020, 1, 1, 0, 0, 0, 1))
    assert different is not utc
    assert len(archive.exposures) == 2
    assert archive.lookup(datetime.datetime(2020, 1, 1, 0, 0, 0, 1)) == \
        [different]


def test_archive_lookup_by_utc_and_tt_returns_same_exposure():
    station = Station("A", 40, 0)
    archive = ObservationArchive([station])
    exposure = archive.add_utc("A", "moon", datetime.datetime(2020, 1, 1, 3))
    utc_result = archive.lookup(datetime.datetime(2020, 1, 1, 3), body="moon")
    tt_result = archive.lookup(
        datetime.datetime(2020, 1, 1, 3, 1, 9, 184000), body="moon",
        time_scale="tt")
    assert utc_result == tt_result == [exposure]


def test_display_azimuth_is_north_zero_east_ninety():
    station = Station("A", 0, 0)
    epoch = Epoch(datetime.datetime(2020, 3, 20, 12), utc=True)
    azimuth = display_azimuth(epoch, station, "sun", "tt")
    assert 0.0 <= azimuth < 360.0
    assert isinstance(azimuth, float)


def test_exposure_exact_hit_and_exclusion():
    station = Station("A", 40, 0, utc_offset=0)
    archive = ObservationArchive([station])
    exact = archive.add_utc("A", "sun", datetime.datetime(2020, 1, 1, 18))
    wide = ScheduleWindow(datetime.date(2020, 1, 1), datetime.date(2020, 1, 2),
                          None, None, "sun")
    result = evaluate_exposure(exact, wide)
    assert result.status == INCLUDED and result.hit is True
    assert result.business_day == datetime.date(2020, 1, 1)
    assert result.exposure.tt_usec == exact.tt_usec
    assert result.proven_ranges == [(exact.tt_usec, exact.tt_usec)]

    azimuth = result.azimuth
    inside = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2),
                            azimuth - 1, azimuth + 1, "sun")
    outside = ScheduleWindow(datetime.date(2020, 1, 1),
                             datetime.date(2020, 1, 2),
                             azimuth + 1, azimuth - 1, "sun")
    assert evaluate_exposure(exact, inside).status == INCLUDED
    assert evaluate_exposure(exact, outside).status == EXCLUDED


def test_precision_range_across_day_boundary_is_pending():
    station = Station("A", 40, 0)
    archive = ObservationArchive([station])
    exposure = archive.add_utc("A", "sun",
                               datetime.datetime(2020, 1, 1, 0, 0),
                               precision=120)
    window = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2), None, None, "sun")
    result = evaluate_exposure(exposure, window)
    assert result.status == PENDING
    assert result.hit is None
    assert result.proven_ranges
    assert result.pending_ranges
    assert result.excluded_ranges
    assert all(left < right for left, right in result.proven_ranges)


def test_precision_range_wholly_inside_window_is_proven():
    station = Station("A", 40, 0)
    archive = ObservationArchive([station])
    exposure = archive.add_utc("A", "sun",
                               datetime.datetime(2020, 1, 1, 14),
                               precision=60)
    window = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2), None, None, "sun")
    result = evaluate_exposure(exposure, window)
    assert result.status == INCLUDED
    assert result.hit is True
    assert result.proven_ranges == [exposure.tt_range_usec()]
    assert result.pending_ranges == []


def test_legacy_receipt_crossing_north_zero_stays_pending():
    station = Station("A", 40, 0, utc_offset=0)
    archive = ObservationArchive([station])
    exposure = archive.add_utc("A", "sun",
                               datetime.datetime(2020, 1, 1, 18),
                               precision=60)
    center = display_azimuth(exposure, station, "sun", "tt")
    window = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2), center, center + 0.0001,
                            "sun")
    result = evaluate_exposure(exposure, window)
    assert result.status == PENDING
    assert result.pending_ranges
    assert result.proven_ranges or result.excluded_ranges


def test_legacy_moon_receipt_uses_moon_not_sun():
    station = Station("A", 40, 0, utc_offset=0)
    archive = ObservationArchive([station])
    exposure = archive.add_utc("A", "moon",
                               datetime.datetime(2020, 1, 1, 18),
                               precision=60)
    center = display_azimuth(exposure, station, "moon", "tt")
    window = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2), center, center + 0.0001)
    result = evaluate_exposure(exposure, window)
    assert result.status == PENDING
    assert abs(result.azimuth - center) < 1e-9


def test_correction_recomputes_only_one_station():
    west = Station("west", 35, 120, utc_offset=-8 * 3600)
    east = Station("east", 35, 60, utc_offset=10 * 3600)
    archive = ObservationArchive([west, east])
    instant = datetime.datetime(2020, 1, 1, 0, 0, 1)
    archive.add_utc("west", "sun", instant)
    archive.add_utc("east", "sun", instant)
    window = ScheduleWindow(datetime.date(2019, 12, 31),
                            datetime.date(2020, 1, 4), None, None, "sun")
    east_results = archive.apply_window_correction("east", window)
    east_history = [result.exposure.exposure_id for result in east_results]
    west_results = archive.apply_window_correction("west", window)
    assert [result.exposure.exposure_id for result in west_results]
    after = archive.station_results("east")
    assert [result.exposure.exposure_id for result in after] == east_history
    assert archive.station_results("west") == west_results


def test_audit_artifact_roundtrip():
    station = Station("A", 40, 0)
    archive = ObservationArchive([station])
    archive.add_utc("A", "sun", datetime.datetime(2020, 1, 1, 18))
    window = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2), None, None, "sun")
    artifact = archive.audit(window, "A")
    assert artifact and isinstance(artifact[0]["azimuth"], float)
    assert artifact[0]["business_day"] == "2020-01-01"
    assert artifact[0]["status"] == INCLUDED
    assert artifact[0]["tt_usec"] == artifact[0]["utc_usec"] + \
        Epoch(datetime.datetime(2020, 1, 1, 18))._utc_offset_usec()
    assert isinstance(archive.to_json(window, "A"), str)


def test_audit_artifact_records_tt_credential():
    station = Station("A", 40, 0)
    archive = ObservationArchive([station])
    exposure = archive.add_tt("A", "sun",
                              datetime.datetime(2020, 1, 1, 12, 1, 9, 184000))
    window = ScheduleWindow(datetime.date(2020, 1, 1),
                            datetime.date(2020, 1, 2), None, None, "sun")
    row = archive.audit(window, "A")[0]
    assert row["tt"] == "2020-01-01T12:01:09.184000 TT"
    assert row["utc"] == "2020-01-01T12:00:00.000000Z"
    assert row["utc_usec"] == exposure.tt_usec - \
        Epoch(datetime.datetime(2020, 1, 1, 12))._utc_offset_usec()


def test_exposure_hash_and_repr():
    station = Station("A", 40, 0)
    first = Exposure(station, "sun", 1000000)
    second = Exposure(station, "sun", 1000001)
    assert first != second
    assert hash(first) != hash(second)
    assert repr(first).startswith("Exposure(")
