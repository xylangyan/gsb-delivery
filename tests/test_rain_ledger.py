"""Tests for the two-calendar rainfall settlement ledger.

The numeric anchors are the worked examples from the task statement:

* signed small edition: window noleap 2024-02-14 00 -> 2024-02-16 00
  gives total 42, coverage 29/15 days; the 360_day Feb-15 record is fully
  shadowed by the priority noleap Feb-14 row, the Feb-16 record contributes
  30 over a mapped 14/15 target-day interval;
* corrected edition (noleap row -> missing): total 60, coverage 28/15 and
  both adjacent 360_day records remain traceable;
* a cross-month 360_day segment is split by source-duration proportions
  (20 for the Feb piece, 10 for the Mar piece) with month-specific ratios;
* the long archive is resolved lazily from repeat specs and never expands
  years or the two periods' LCM.
"""

from __future__ import annotations

import json
import math
import sys
import time
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rain_ledger.calendars import (  # noqa: E402
    CAL_360,
    CAL_NOLEAP,
    Date,
    coord_to_date,
    date_coord,
    map_coord,
    month_length,
)
from rain_ledger.demo import (  # noqa: E402
    ROSTER,
    STA_P,
    STA_Q,
    build_corrected_small_version,
    build_cross_month_version,
    build_long_versions,
    build_signed_small_version,
    sample_window,
)
from rain_ledger.engine import settle  # noqa: E402
from rain_ledger.model import (  # noqa: E402
    Correction,
    QueryWindow,
    Roster,
    SourceRecord,
    StaticTable,
    Version,
)
from rain_ledger.repeats import RepeatCatalog, RepeatSpec, TemplateItem  # noqa: E402
from rain_ledger.report import render_json, render_text  # noqa: E402

YEAR = 2024
WINDOW = sample_window()
SIGNED = build_signed_small_version()
CORRECTED = build_corrected_small_version()


# ---------------------------------------------------------------------------
# Calendar alignment fundamentals + cftime cross-check
# ---------------------------------------------------------------------------


def test_month_length_tables_match_cftime():
    import cftime

    assert month_length(CAL_360, YEAR, 2) == 30
    assert month_length(CAL_NOLEAP, YEAR, 2) == 28
    diff_360 = (
        cftime.datetime(YEAR, 3, 1, calendar="360_day")
        - cftime.datetime(YEAR, 2, 1, calendar="360_day")
    ).days
    diff_no = (
        cftime.datetime(YEAR, 3, 1, calendar="noleap")
        - cftime.datetime(YEAR, 2, 1, calendar="noleap")
    ).days
    assert diff_360 == 30
    assert diff_no == 28


def test_exact_coordinates_match_cftime_day_numbers_for_midnights():
    import cftime

    cases = [
        (CAL_360, Date(YEAR, 2, 15)),
        (CAL_360, Date(YEAR, 2, 16)),
        (CAL_360, Date(YEAR, 2, 30)),
        (CAL_360, Date(YEAR, 3, 2)),
        (CAL_NOLEAP, Date(YEAR, 2, 14)),
        (CAL_NOLEAP, Date(YEAR, 2, 16)),
    ]
    for calendar, date in cases:
        mine = date_coord(calendar, date)
        cftime_num = int(
            cftime.date2num(
                cftime.datetime(date.year, date.month, date.day, calendar=calendar),
                "days since 0001-01-01 00:00:00",
                calendar=calendar,
            )
        )
        assert mine == Fraction(cftime_num), (calendar, date, mine, cftime_num)


def test_360_feb30_is_never_turned_into_a_real_noleap_date():
    # 360_day 2024-02-30 00 sits at fraction 29/30 of the 30-day Feb.
    start = date_coord(CAL_360, Date(YEAR, 2, 30))
    end = date_coord(CAL_360, Date(YEAR, 3, 1))
    mapped_start = map_coord(CAL_360, CAL_NOLEAP, start)
    mapped_end = map_coord(CAL_360, CAL_NOLEAP, end)
    assert coord_to_date(CAL_NOLEAP, mapped_start) == Date(YEAR, 2, 28, 1, 36)
    assert coord_to_date(CAL_NOLEAP, mapped_end) == Date(YEAR, 3, 1)
    # The naive numeric reuse lands on a bogus 1995-02-14 (demonstrated in demo).
    # Our mapping stays inside the legitimate noleap Feb/Mar boundary chain.
    assert mapped_end == date_coord(CAL_NOLEAP, Date(YEAR, 3, 1))


def test_window_month_labels_cover_exact_months():
    assert WINDOW.month_labels() == [(YEAR, 2)]
    cross_window = QueryWindow(Date(YEAR, 2, 27), Date(YEAR, 3, 3))
    assert cross_window.month_labels() == [(YEAR, 2), (YEAR, 3)]
    # A window ending exactly on a month start excludes that month.
    edge = QueryWindow(Date(YEAR, 2, 1), Date(YEAR, 3, 1))
    assert edge.month_labels() == [(YEAR, 2)]


# ---------------------------------------------------------------------------
# Mandated small sample — signed edition
# ---------------------------------------------------------------------------


def test_signed_small_sample_exact_totals():
    report = settle(WINDOW, SIGNED, ROSTER)
    assert report.total_amount == Fraction(42)
    assert report.coverage_days == Fraction(29, 15)
    assert report.window_days == Fraction(2)
    assert report.gap_days == Fraction(1, 15)
    # Conservation: covered + retained gap == window length.
    assert report.coverage_days + report.gap_days == report.window_days
    # Station contributions.
    p = report.station(STA_P)
    q = report.station(STA_Q)
    assert (p.amount, p.coverage_days) == (Fraction(12), Fraction(1))
    assert (q.amount, q.coverage_days) == (Fraction(30), Fraction(14, 15))
    assert p.used_record_ids == ("SRC-NOLEAP-20240214-ALLDAY-12",)
    assert q.used_record_ids == ("SRC-360-20240216-ALLDAY-30",)
    assert sum(acc.amount for acc in report.stations) == report.total_amount
    assert sum(acc.coverage_days for acc in report.stations) == report.coverage_days


def test_signed_sample_drilldown_components_and_shadowing():
    report = settle(WINDOW, SIGNED, ROSTER)
    n_line = report.usage_for("SRC-NOLEAP-20240214-ALLDAY-12")
    b_line = report.usage_for("SRC-360-20240216-ALLDAY-30")
    a_line = report.usage_for("SRC-360-20240215-ALLDAY-30")
    assert n_line is not None and b_line is not None and a_line is None

    assert n_line.amount == Fraction(12)
    assert n_line.used_fraction == Fraction(1)
    assert len(n_line.spans) == 1
    assert n_line.spans[0].left == date_coord(CAL_NOLEAP, Date(YEAR, 2, 14))
    assert n_line.spans[0].right == date_coord(CAL_NOLEAP, Date(YEAR, 2, 15))

    assert b_line.amount == Fraction(30)
    assert b_line.used_source_duration == Fraction(1)
    assert b_line.coverage_days == Fraction(14, 15)
    b_span = b_line.spans[0]
    expected_b_left = date_coord(CAL_NOLEAP, Date(YEAR, 2, 15))
    expected_b_right = date_coord(CAL_NOLEAP, Date(YEAR, 2, 1)) + Fraction(
        16 * 28, 30
    )
    assert b_span.left == expected_b_left
    assert b_span.right == expected_b_right
    assert b_span.target_days == Fraction(14, 15)
    assert b_span.amount == Fraction(30)

    # The first 360_day record (Feb 15) maps into noleap Feb 14 and is fully
    # shadowed by the priority noleap Feb-14 record.
    assert len(report.shadowed) == 1
    shadow = report.shadowed[0]
    assert shadow.record_id == "SRC-360-20240215-ALLDAY-30"
    assert shadow.winner_record_id == "SRC-NOLEAP-20240214-ALLDAY-12"
    assert shadow.right - shadow.left == Fraction(14, 15)

    # The single retained gap is the tail of noleap Feb 15 after B's image.
    assert len(report.gaps) == 1
    assert report.gaps[0].days == Fraction(1, 15)
    assert report.gaps[0].left == expected_b_right
    assert report.gaps[0].right == WINDOW.end_coord

    assert report.records_materialized == 3
    assert report.candidates_considered == 3
    # Text + JSON render without error and carry the exact answer.
    text = render_text(report)
    assert "精确总量        : 42" in text
    payload = json.loads(render_json(report))
    assert payload["total_amount"]["exact"] == "42"
    assert payload["coverage_days"]["exact"] == "29/15"


# ---------------------------------------------------------------------------
# Corrected edition — priority station missing, low station measurements count
# ---------------------------------------------------------------------------


def test_corrected_sample_missing_priority_row():
    report = settle(WINDOW, CORRECTED, ROSTER)
    assert report.total_amount == Fraction(60)
    assert report.coverage_days == Fraction(28, 15)
    assert report.gap_days == Fraction(2, 15)
    assert report.missing_records == ("SRC-NOLEAP-20240214-ALLDAY-12",)
    q = report.station(STA_Q)
    p = report.station(STA_P)
    assert p.amount == 0 and p.coverage_days == 0
    assert q.amount == Fraction(60)
    assert q.coverage_days == Fraction(28, 15)
    assert q.used_record_ids == (
        "SRC-360-20240215-ALLDAY-30",
        "SRC-360-20240216-ALLDAY-30",
    )
    line_a = report.usage_for("SRC-360-20240215-ALLDAY-30")
    line_b = report.usage_for("SRC-360-20240216-ALLDAY-30")
    assert line_a is not None and line_b is not None
    assert line_a.amount == 30 and line_b.amount == 30
    assert line_a.coverage_days == line_b.coverage_days == Fraction(14, 15)
    # The two mapped records are adjacent at noleap Feb 15 00 ("中间相接").
    assert line_a.spans[0].right == line_b.spans[0].left == date_coord(
        CAL_NOLEAP, Date(YEAR, 2, 15)
    )
    assert report.shadowed == ()
    assert len(report.gaps) == 2
    assert sum(g.days for g in report.gaps) == Fraction(2, 15)
    payload = json.loads(render_json(report))
    assert payload["total_amount"]["exact"] == "60"
    assert payload["coverage_days"]["exact"] == "28/15"


def test_signed_edition_is_immutable_after_late_correction():
    # The corrected edition was derived from the same base table; the signed
    # V1 object must keep its identity, zero corrections and its original account.
    assert SIGNED.version_id == "V1-已签原版-小样"
    assert SIGNED.corrections == ()
    again = settle(WINDOW, SIGNED, ROSTER)
    assert again.total_amount == Fraction(42)
    assert again.coverage_days == Fraction(29, 15)
    # Building a further edition never mutates the previous one.
    extra = SourceRecord(
        "LATE-INSERT-FEB15-5",
        STA_P,
        CAL_NOLEAP,
        Date(YEAR, 2, 15),
        Date(YEAR, 2, 16),
        5,
    )
    v3 = CORRECTED.with_corrections(
        [Correction(op="insert", record=extra)], version_id="V3-追加插入版"
    )
    assert CORRECTED.corrections.__len__() == 1
    assert len(v3.corrections) == 2
    assert settle(WINDOW, CORRECTED, ROSTER).total_amount == Fraction(60)


def test_insert_correction_fills_priority_day_and_shadows_low_record():
    extra_p = SourceRecord(
        "LATE-P-NOLEAP-FEB15-5",
        STA_P,
        CAL_NOLEAP,
        Date(YEAR, 2, 15),
        Date(YEAR, 2, 16),
        5,
        source_ref="晚补插入的优先站 2 月 15 日全天 5",
    )
    version = CORRECTED.with_corrections(
        [Correction(op="insert", record=extra_p)], version_id="V3-插入优先补段"
    )
    report = settle(WINDOW, version, ROSTER)
    # A (360 Feb15 image) still wins its 14/15 piece -> 30.
    # The inserted priority Feb15 row wins the whole noleap Feb15 day -> 5,
    # fully shadowing B's mapped 14/15 piece.
    assert report.total_amount == Fraction(35)
    assert report.coverage_days == Fraction(29, 15)
    assert report.gap_days == Fraction(1, 15)
    p = report.station(STA_P)
    q = report.station(STA_Q)
    assert p.amount == Fraction(5) and p.coverage_days == Fraction(1)
    assert p.used_record_ids == ("LATE-P-NOLEAP-FEB15-5",)
    assert q.amount == Fraction(30)
    assert q.used_record_ids == ("SRC-360-20240215-ALLDAY-30",)
    assert report.usage_for("SRC-360-20240216-ALLDAY-30") is None
    winners = {(s.record_id, s.winner_record_id) for s in report.shadowed}
    assert ("SRC-360-20240216-ALLDAY-30", "LATE-P-NOLEAP-FEB15-5") in winners


# ---------------------------------------------------------------------------
# Cross-month segment split by source-segment proportion
# ---------------------------------------------------------------------------


def test_cross_month_segment_split_by_source_proportion():
    version, window = build_cross_month_version()
    report = settle(window, version, ROSTER)
    line = report.usage_for("SRC-360-跨月-20240229-to-20240302-30")
    assert line is not None
    assert report.total_amount == Fraction(30)
    assert line.amount == Fraction(30)
    assert line.source_duration == Fraction(3)
    assert line.used_source_duration == Fraction(3)
    assert report.coverage_days == Fraction(29, 10)
    # Month parts expose the source-proportion split: 2 source days in Feb
    # (amount 20) and 1 source day in Mar (amount 10), each transformed with
    # its own month ratio (28/30 and 31/30).
    assert len(line.month_parts) == 2
    feb_part, mar_part = line.month_parts
    assert (feb_part.year, feb_part.month) == (YEAR, 2)
    assert (mar_part.year, mar_part.month) == (YEAR, 3)
    assert feb_part.amount == Fraction(20)
    assert feb_part.source_duration == Fraction(2)
    assert mar_part.amount == Fraction(10)
    assert mar_part.source_duration == Fraction(1)
    assert feb_part.right == date_coord(CAL_NOLEAP, Date(YEAR, 3, 1))
    assert mar_part.left == date_coord(CAL_NOLEAP, Date(YEAR, 3, 1))
    assert feb_part.left == date_coord(CAL_NOLEAP, Date(YEAR, 2, 27)) + Fraction(2, 15)
    assert mar_part.right == date_coord(CAL_NOLEAP, Date(YEAR, 3, 1)) + Fraction(31, 30)
    text = render_text(report)
    assert "月片 2024-02" in text and "分量 20" in text
    assert "月片 2024-03" in text and "分量 10" in text


def test_cross_month_segment_clipped_at_march_day_back_maps_exactly():
    version, _ = build_cross_month_version()
    # Query only noleap 2024-03-01 00 -> 2024-03-02 00 (one target day).
    window = QueryWindow(Date(YEAR, 3, 1), Date(YEAR, 3, 2))
    report = settle(window, version, ROSTER)
    line = report.usage_for("SRC-360-跨月-20240229-to-20240302-30")
    assert line is not None
    assert report.coverage_days == Fraction(1)
    assert report.gap_days == 0
    # Target width 1 on the Mar piece (stretch 31/30) corresponds to
    # 30/31 source days at the segment rate 10/source-day -> 300/31.
    assert line.amount == Fraction(300, 31)
    assert line.used_source_duration == Fraction(30, 31)
    assert len(line.month_parts) == 1
    assert line.month_parts[0].month == 3
    assert line.month_parts[0].amount == Fraction(300, 31)


def test_cross_month_segment_clipped_in_feb_piece():
    version, _ = build_cross_month_version()
    # Query noleap 2024-02-27 00 -> 2024-02-28 00; only the tail of the Feb
    # piece enters, a target length of 13/15.
    window = QueryWindow(Date(YEAR, 2, 27), Date(YEAR, 2, 28))
    report = settle(window, version, ROSTER)
    line = report.usage_for("SRC-360-跨月-20240229-to-20240302-30")
    assert line is not None
    assert report.coverage_days == Fraction(13, 15)
    assert report.gap_days == Fraction(2, 15)
    # Source duration = (13/15) / (28/30) = 13/14; rate 10 per source day.
    assert line.amount == Fraction(65, 7)
    assert line.used_source_duration == Fraction(13, 14)


# ---------------------------------------------------------------------------
# Long archive: lazy repeats, id stride, corrections, scale / LCM safety
# ---------------------------------------------------------------------------


def test_long_repeat_spec_instantiates_only_window_segment():
    _base, _fixed, catalog, p_spec, q_spec = build_long_versions()
    records = catalog.records_for_window(WINDOW)
    ids = sorted(r.record_id for r in records)
    assert ids == sorted(
        [
            p_spec.record_id_for(2024, 0),
            q_spec.record_id_for(2024, 0),
            q_spec.record_id_for(2024, 1),
        ]
    )
    # Deterministic original numbering follows start + k*stride + item index.
    assert p_spec.record_id_for(2024, 0) == "LPN-N0000007000-Y2024-F14"
    assert q_spec.record_id_for(2024, 0) == "LQQ-N0000022000-Y2024-F15"
    assert q_spec.record_id_for(2024, 1) == "LQQ-N0000022001-Y2024-F16"
    # Analytical full-block counts (no expansion): P has 7 repeats, Q has 5.
    assert p_spec.repeat_count() == 7
    assert q_spec.repeat_count() == 5
    assert p_spec.potential_record_count() == 7
    assert q_spec.potential_record_count() == 10


def test_long_base_and_corrected_editions_reproduce_sample_numbers():
    base, fixed, _catalog, p_spec, _q_spec = build_long_versions()
    r_base = settle(WINDOW, base, ROSTER)
    assert (r_base.total_amount, r_base.coverage_days) == (
        Fraction(42),
        Fraction(29, 15),
    )
    assert r_base.usage_for(p_spec.record_id_for(2024, 0)) is not None
    r_fixed = settle(WINDOW, fixed, ROSTER)
    assert (r_fixed.total_amount, r_fixed.coverage_days) == (
        Fraction(60),
        Fraction(28, 15),
    )
    assert r_fixed.missing_records == (p_spec.record_id_for(2024, 0),)
    # The overwrite correction row carries exactly the generated source id.
    correction_ids = fixed.correction_ids()
    assert correction_ids == (p_spec.record_id_for(2024, 0),)
    # Base edition untouched.
    assert base.corrections == ()
    assert settle(WINDOW, base, ROSTER).total_amount == Fraction(42)


def test_huge_archive_counts_billions_and_queries_constant_work():
    huge_p = RepeatSpec(
        "HUGE-P", STA_P, CAL_NOLEAP, 2,
        (TemplateItem(13, 14, 12, code="F14"),),
        period_years=1, start_year=1, end_year=50_000_000,
        id_prefix="HGP",
    )
    huge_q = RepeatSpec(
        "HUGE-Q", STA_Q, CAL_360, 2,
        (
            TemplateItem(14, 15, 30, code="F15"),
            TemplateItem(15, 16, 30, code="F16"),
        ),
        period_years=1, start_year=1, end_year=50_000_000,
        id_prefix="HGQ",
    )
    catalog = RepeatCatalog((huge_p, huge_q))
    # 50M P rows + 100M Q rows = 150M potential originals, counted instantly.
    assert catalog.potential_record_count() == 150_000_000
    t0 = time.perf_counter()
    records = catalog.records_for_window(WINDOW)
    elapsed = time.perf_counter() - t0
    assert len(records) == 3
    assert all("Y2024" in r.record_id for r in records)
    assert elapsed < 1.0
    report = settle(WINDOW, Version("HUGE", catalog), ROSTER)
    assert report.total_amount == Fraction(42)
    assert report.coverage_days == Fraction(29, 15)


def test_lcm_of_periods_larger_than_window_is_never_expanded():
    adv_p = RepeatSpec(
        "ADV-P", STA_P, CAL_NOLEAP, 2,
        (TemplateItem(13, 14, 12, code="F14"),),
        period_years=99991, start_year=2024, end_year=2_000_000,
        id_prefix="ADP", id_stride=10,
    )
    adv_q = RepeatSpec(
        "ADV-Q", STA_Q, CAL_360, 2,
        (
            TemplateItem(14, 15, 30, code="F15"),
            TemplateItem(15, 16, 30, code="F16"),
        ),
        period_years=99989, start_year=2024, end_year=2_000_000,
        id_prefix="ADQ", id_stride=10,
    )
    lcm = math.lcm(adv_p.period_years, adv_q.period_years)
    assert lcm > 10**9  # ~9.998 billion years, vastly beyond the 2-day window
    catalog = RepeatCatalog((adv_p, adv_q))
    # Index arithmetic picks only k=0 (year 2024) for each spec.
    assert list(adv_p.candidate_repeat_indices(2023, 2025)) == [0]
    assert list(adv_q.candidate_repeat_indices(2023, 2025)) == [0]
    report = settle(WINDOW, Version("ADV", catalog), ROSTER)
    assert report.records_materialized == 3
    assert report.total_amount == Fraction(42)
    assert report.coverage_days == Fraction(29, 15)


def test_repeat_index_range_uses_integer_arithmetic_across_bounds():
    spec = RepeatSpec(
        "S", STA_Q, CAL_360, 2, (TemplateItem(0, 1, 1),),
        period_years=7, start_year=100, end_year=10_000, id_prefix="S",
    )
    # Probe years 2023..2025: repeat years are 100 + 7k.
    # 100 + 7*274 = 2018 (below probe), 100 + 7*275 = 2025 (inside),
    # so exact integer ceil/floor indexing returns only k=275 -> year 2025.
    indices = list(spec.candidate_repeat_indices(2023, 2025))
    assert indices == [275]
    years = [spec.start_year + k * spec.period_years for k in indices]
    assert years == [2025]
    assert all(2023 <= y <= 2025 for y in years)
    assert all((y - 100) % 7 == 0 for y in years)
    # Block end clips the upper index: probe 9990..10010 catches k=1413 (year
    # 9991) and k=1414 (year 9998, the block's last repeat).
    clipped = list(spec.candidate_repeat_indices(9990, 10_010))
    assert clipped == [1413, 1414]
    assert clipped[-1] == spec.repeat_count() - 1


# ---------------------------------------------------------------------------
# Validation / edge behavior
# ---------------------------------------------------------------------------


def test_same_station_overlap_in_one_edition_is_rejected():
    r1 = SourceRecord("R1", STA_Q, CAL_360, Date(YEAR, 2, 15), Date(YEAR, 2, 17), 10)
    r2 = SourceRecord("R2", STA_Q, CAL_360, Date(YEAR, 2, 16), Date(YEAR, 2, 18), 10)
    table = StaticTable((r1, r2))
    with pytest.raises(ValueError, match="intervals overlap"):
        table.validate_station_intervals()


def test_unknown_roster_station_raises():
    record = SourceRecord("RX", "GHOST-STATION", CAL_NOLEAP,
                          Date(YEAR, 2, 14), Date(YEAR, 2, 15), 1)
    version = Version("V", StaticTable((record,)))
    with pytest.raises(KeyError, match="GHOST-STATION"):
        settle(WINDOW, version, ROSTER)


def test_amount_coercion_is_exact_for_decimal_strings():
    record = SourceRecord(
        "RD", STA_P, CAL_NOLEAP,
        Date(YEAR, 2, 14), Date(YEAR, 2, 15), "0.1",
    )
    assert record.amount == Fraction(1, 10)
    window = QueryWindow(Date(YEAR, 2, 14), Date(YEAR, 2, 15))
    report = settle(window, Version("V", StaticTable((record,))), ROSTER)
    assert report.total_amount == Fraction(1, 10)


def test_demo_main_runs_all_worked_examples_and_assertions(capsys):
    from rain_ledger.demo import main

    main([])
    out = capsys.readouterr().out
    assert "全部样例断言通过" in out
    assert "精确总量        : 42" in out
    assert "精确总量        : 60" in out
