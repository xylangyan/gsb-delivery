"""Runnable walkthrough of the specification's worked samples.

Run from the workspace root with the project interpreter::

    .venv/bin/python -m rain_ledger.demo

It prints, for each edition: exact total, coverage, per-station accounts,
every used original record with its component spans, shadowed records and
retained gaps.  It also runs the long-archive lazy/scale demonstration and a
cftime Feb-30 alignment check.
"""

from __future__ import annotations

import math
import time
from fractions import Fraction

from .calendars import CAL_360, CAL_NOLEAP, Date, map_coord
from .engine import settle
from .model import Correction, QueryWindow, Roster, SourceRecord, StaticTable, Version
from .repeats import RepeatCatalog, RepeatSpec, TemplateItem
from .report import render_text

SAMPLE_YEAR = 2024
STA_P = "STATION-NOLEAP-ROSTER-01"
STA_Q = "STATION-360DAY-ROSTER-02"
ROSTER = Roster((STA_P, STA_Q))


def sample_window() -> QueryWindow:
    """The mandated query: noleap 2024-02-14 00 -> 2024-02-16 00."""
    return QueryWindow(Date(SAMPLE_YEAR, 2, 14), Date(SAMPLE_YEAR, 2, 16))


def build_signed_small_table() -> StaticTable:
    """The given small original table: noleap priority row + two 360 rows."""
    priority_row = SourceRecord(
        "SRC-NOLEAP-20240214-ALLDAY-12",
        STA_P,
        CAL_NOLEAP,
        Date(SAMPLE_YEAR, 2, 14),
        Date(SAMPLE_YEAR, 2, 15),
        12,
        measured=True,
        source_ref="noleap 站 2 月 14 日全天实测",
    )
    feb15 = SourceRecord(
        "SRC-360-20240215-ALLDAY-30",
        STA_Q,
        CAL_360,
        Date(SAMPLE_YEAR, 2, 15),
        Date(SAMPLE_YEAR, 2, 16),
        30,
        source_ref="360_day 站 2 月 15 日全天",
    )
    feb16 = SourceRecord(
        "SRC-360-20240216-ALLDAY-30",
        STA_Q,
        CAL_360,
        Date(SAMPLE_YEAR, 2, 16),
        Date(SAMPLE_YEAR, 2, 17),
        30,
        source_ref="360_day 站 2 月 16 日全天",
    )
    table = StaticTable((priority_row, feb15, feb16))
    table.validate_station_intervals()
    return table


def build_signed_small_version() -> Version:
    """V1: the signed original edition of the small sample."""
    return Version("V1-已签原版-小样", build_signed_small_table())


def build_corrected_small_version() -> Version:
    """V2: a later edition correcting the noleap row to missing."""
    table = build_signed_small_table()
    priority_row = next(
        r for r in table.records if r.record_id == "SRC-NOLEAP-20240214-ALLDAY-12"
    )
    corrected_missing = SourceRecord(
        priority_row.record_id,
        priority_row.station_id,
        priority_row.calendar,
        priority_row.start,
        priority_row.end,
        priority_row.amount,
        measured=False,
        source_ref="晚补更正：该条更正为缺测（不改动 V1 已签版）",
    )
    return Version(
        "V2-更正版-NOLEAP-FEB14-改缺测",
        table,
        corrections=(Correction(op="replace", record=corrected_missing),),
    )


def build_cross_month_version() -> tuple[Version, QueryWindow]:
    """A 360_day segment crossing the Feb/Mar boundary, total 30 over 3 days."""
    cross = SourceRecord(
        "SRC-360-跨月-20240229-to-20240302-30",
        STA_Q,
        CAL_360,
        Date(SAMPLE_YEAR, 2, 29),  # 360_day Feb has 30 days; Feb 29 is valid
        Date(SAMPLE_YEAR, 3, 2),
        30,
        source_ref="跨月整段：Feb29、Feb30、Mar1 三个源历日，均匀折算",
    )
    window = QueryWindow(Date(SAMPLE_YEAR, 2, 27), Date(SAMPLE_YEAR, 3, 3))
    return Version("V3-跨月比例分账验证", StaticTable((cross,))), window


def build_long_versions() -> tuple[Version, Version, RepeatCatalog, RepeatSpec, RepeatSpec]:
    p_spec = RepeatSpec(
        spec_id="LONG-P-NOLEAP-FEB14",
        station_id=STA_P,
        calendar=CAL_NOLEAP,
        scheme_month=2,
        items=(TemplateItem(13, 14, 12, code="F14"),),
        period_years=4,
        start_year=2000,
        end_year=2024,
        id_prefix="LPN",
        id_start=1000,
        id_stride=1000,
        priority=0,
    )
    q_spec = RepeatSpec(
        spec_id="LONG-Q-360-FEB1516",
        station_id=STA_Q,
        calendar=CAL_360,
        scheme_month=2,
        items=(
            TemplateItem(14, 15, 30, code="F15"),
            TemplateItem(15, 16, 30, code="F16"),
        ),
        period_years=5,
        start_year=2004,
        end_year=2024,
        id_prefix="LQQ",
        id_start=2000,
        id_stride=5000,
        priority=1,
    )
    catalog = RepeatCatalog((p_spec, q_spec))
    base = Version("V4-长档周期重复-原版", catalog)
    p_2024_missing = p_spec.instance_record(2024, 0, measured=False)
    corrected = base.with_corrections(
        [Correction(op="replace", record=p_2024_missing)],
        version_id="V5-长档-更正P站2024段缺测",
    )
    return base, corrected, catalog, p_spec, q_spec


def cftime_alignment_check() -> None:
    print("-" * 78)
    print("cftime 360_day 2月30日对齐检查（不构造公历不存在的原样日期）")
    try:
        import cftime

        feb30 = cftime.datetime(SAMPLE_YEAR, 2, 30, calendar="360_day")
        feb30_end = cftime.datetime(SAMPLE_YEAR, 3, 1, calendar="360_day")
        print(f"  cftime 可表示 360_day 日期: {feb30}")
        naive = cftime.num2date(
            cftime.date2num(feb30, "days since 0001-01-01 00:00:00", calendar="360_day"),
            "days since 0001-01-01 00:00:00",
            calendar="standard",
        )
        print(f"  把同一数值硬按 standard 反转会得到错位日期: {naive}  (错误口径)")
    except ImportError:  # pragma: no cover
        print("  (cftime 未安装，跳过 cftime 对照)")
        feb30 = Date(SAMPLE_YEAR, 2, 30)
        feb30_end = Date(SAMPLE_YEAR, 3, 1)
    from .calendars import date_coord, coord_to_date

    x = date_coord(CAL_360, Date(SAMPLE_YEAR, 2, 30))
    x_end = date_coord(CAL_360, Date(SAMPLE_YEAR, 3, 1))
    mapped = map_coord(CAL_360, CAL_NOLEAP, x)
    mapped_end = map_coord(CAL_360, CAL_NOLEAP, x_end)
    print(
        f"  比例映射: 360_day {Date(SAMPLE_YEAR,2,30)} 00 -> noleap "
        f"{coord_to_date(CAL_NOLEAP, mapped)}"
    )
    print(
        f"  该全天段终点 -> noleap {coord_to_date(CAL_NOLEAP, mapped_end)} "
        f"(恰好是 {SAMPLE_YEAR}-03-01 00:00 的合法月界)"
    )
    assert coord_to_date(CAL_NOLEAP, mapped_end) == Date(SAMPLE_YEAR, 3, 1)


def scale_demonstration() -> None:
    print("-" * 78)
    print("长档规模与惰性查询演示")
    window = sample_window()

    huge_p = RepeatSpec(
        "HUGE-P", STA_P, CAL_NOLEAP, 2,
        (TemplateItem(13, 14, 12, code="F14"),),
        period_years=1, start_year=1, end_year=50_000_000,
        id_prefix="HGP", id_stride=1,
    )
    huge_q = RepeatSpec(
        "HUGE-Q", STA_Q, CAL_360, 2,
        (TemplateItem(14, 15, 30, code="F15"),
         TemplateItem(15, 16, 30, code="F16")),
        period_years=1, start_year=1, end_year=50_000_000,
        id_prefix="HGQ", id_stride=1,
    )
    huge_catalog = RepeatCatalog((huge_p, huge_q))
    potential = huge_catalog.potential_record_count()
    t0 = time.perf_counter()
    records = huge_catalog.records_for_window(window)
    t_gen = time.perf_counter() - t0
    report = settle(window, Version("HUGE-QUERY", huge_catalog), ROSTER)
    t_settle = time.perf_counter() - t0
    print(f"  虚拟长档潜在原记录总数(解析计数): {potential:,} 条 (约 {potential/1e8:.2f} 亿)")
    print(f"  短窗 {window.start} -> {window.end} 实际材料化: {len(records)} 条 "
          f"(生成 {t_gen*1000:.3f} ms)")
    print(f"  汇总完成总耗时 {t_settle*1000:.3f} ms; 总量={report.total_amount}, "
          f"覆盖={report.coverage_days} 天")

    adv_p = RepeatSpec(
        "ADV-P", STA_P, CAL_NOLEAP, 2,
        (TemplateItem(13, 14, 12, code="F14"),),
        period_years=99991, start_year=2024, end_year=2_000_000,
        id_prefix="ADP", id_stride=10,
    )
    adv_q = RepeatSpec(
        "ADV-Q", STA_Q, CAL_360, 2,
        (TemplateItem(14, 15, 30, code="F15"),
         TemplateItem(15, 16, 30, code="F16")),
        period_years=99989, start_year=2024, end_year=2_000_000,
        id_prefix="ADQ", id_stride=10,
    )
    lcm_years = math.lcm(adv_p.period_years, adv_q.period_years)
    adv_catalog = RepeatCatalog((adv_p, adv_q))
    t0 = time.perf_counter()
    adv_report = settle(window, Version("ADV-LCM", adv_catalog), ROSTER)
    elapsed = (time.perf_counter() - t0) * 1000
    print(
        f"  周期对抗: P={adv_p.period_years} 年, Q={adv_q.period_years} 年, "
        f"LCM={lcm_years:,} 年 (远大于 2 天查询窗)"
    )
    print(f"  未计算/铺开 LCM; 短窗材料化 {adv_report.records_materialized} 条, "
          f"耗时 {elapsed:.3f} ms; 总量={adv_report.total_amount}, "
          f"覆盖={adv_report.coverage_days} 天")
    for line in adv_report.usage:
        print(f"      采用 {line.record_id} 分量 {line.amount}")


def main(argv: list[str] | None = None) -> None:
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Rainfall settlement ledger walkthrough")
    parser.add_argument(
        "--json-out",
        default=None,
        help="optional path to write the exact accounts of all scenarios as JSON",
    )
    args = parser.parse_args(argv)

    cftime_alignment_check()

    window = sample_window()
    accounts: dict[str, dict] = {}

    v1 = build_signed_small_version()
    r1 = settle(window, v1, ROSTER)
    print(render_text(r1))
    assert r1.total_amount == Fraction(42), r1.total_amount
    assert r1.coverage_days == Fraction(29, 15), r1.coverage_days
    accounts["small_signed_v1"] = r1.as_dict()

    v2 = build_corrected_small_version()
    r2 = settle(window, v2, ROSTER)
    print(render_text(r2))
    assert r2.total_amount == Fraction(60), r2.total_amount
    assert r2.coverage_days == Fraction(28, 15), r2.coverage_days
    accounts["small_corrected_v2"] = r2.as_dict()

    # The signed old edition must still produce the old account.
    r1_again = settle(window, v1, ROSTER)
    assert r1_again.total_amount == Fraction(42)

    v3, xwin = build_cross_month_version()
    r3 = settle(xwin, v3, ROSTER)
    print(render_text(r3))
    assert r3.total_amount == Fraction(30), r3.total_amount
    assert r3.coverage_days == Fraction(29, 10), r3.coverage_days
    accounts["cross_month_v3"] = r3.as_dict()

    v4, v5, catalog, p_spec, q_spec = build_long_versions()
    r4 = settle(sample_window(), v4, ROSTER)
    print(render_text(r4))
    assert r4.total_amount == Fraction(42), r4.total_amount
    assert r4.coverage_days == Fraction(29, 15)
    assert r4.usage_for(p_spec.record_id_for(2024, 0)) is not None
    assert r4.usage_for(q_spec.record_id_for(2024, 1)) is not None
    accounts["long_repeat_base_v4"] = r4.as_dict()

    r5 = settle(sample_window(), v5, ROSTER)
    print(render_text(r5))
    assert r5.total_amount == Fraction(60), r5.total_amount
    assert r5.coverage_days == Fraction(28, 15)
    assert r5.missing_records == (p_spec.record_id_for(2024, 0),)
    accounts["long_repeat_corrected_v5"] = r5.as_dict()

    scale_demonstration()
    print("\n全部样例断言通过：42/(29/15)、60/(28/15)、跨月 30/(29/10)、长档两版一致。")

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"精确账 JSON 已写出: {out_path}")


if __name__ == "__main__":
    main()
