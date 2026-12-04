"""End-to-end pipeline: date-range queries -> validation -> solve -> artifacts.

Running ``python run_dispatch.py`` (or :func:`build_pipeline`) produces:

* ``outputs/date_range_queries.json``  -- Q1 Hebrew nominal range + Q2 UTC range
* ``outputs/dispatch_schedule.json``   -- current executable appointments
* ``outputs/conflict_proof.json``      -- naive-repair conflict + final proofs
* ``outputs/rebooking_rationale.json`` -- one reason per change
* ``outputs/DISPATCH_REPORT.md``       -- full Chinese deliverable report
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import calendar_queries as cq
from .ledger import MaterialLedger, load_ledger
from .solver import (
    solve_tisha_board,
    solve_cross_midnight,
    build_final_appointments,
)
from .time_windows import Interval, parse_utc, to_local_wall

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = WORKSPACE_ROOT / "outputs"


def build_board_clock_query(ledger: MaterialLedger) -> dict[str, Any]:
    """Query type 2 (slice A): project A/B/C and the closure onto all zones."""
    board = [w for w in ledger.windows if w.board == "TISHA-5778-DISK"]
    tz_ids = sorted({site.tz for site in ledger.sites if site.id in {"LIB-JLM", "LIB-NYC"}})
    windows = []
    for window in sorted(board, key=lambda w: w.interval.start):
        row: dict[str, Any] = {
            "window_id": window.id,
            "duration_min": window.duration_min,
            "utc": window.interval.as_iso(),
            "local_wall_by_tz": {
                tz: {
                    "start": to_local_wall(window.interval.start, tz),
                    "end": to_local_wall(window.interval.end, tz),
                }
                for tz in tz_ids
            },
        }
        closure_hits = []
        for closure in ledger.closures:
            hit = window.interval.overlap(closure.interval)
            if hit is not None:
                closure_hits.append(
                    {
                        "closure_id": closure.id,
                        "site_id": closure.site_id,
                        "overlap_utc": hit.as_iso(),
                        "overlap_minutes": hit.minutes,
                        "local_window": (
                            f"{to_local_wall(hit.start, closure.tz)} .. "
                            f"{to_local_wall(hit.end, closure.tz)} {closure.tz}"
                        ),
                    }
                )
        row["closure_overlaps"] = closure_hits
        windows.append(row)

    closure_rows = [
        {
            "closure_id": c.id,
            "site_id": c.site_id,
            "tz": c.tz,
            "local_start": to_local_wall(c.interval.start, c.tz),
            "local_end": to_local_wall(c.interval.end, c.tz),
            "utc": c.interval.as_iso(),
            "nominal_hebrew": c.nominal_hebrew,
            "actual_hebrew": c.actual_hebrew,
            "approved_rule": c.approved_rule,
            "applies_to_edge": {"transfer_id": c.applies_transfer_id, "role": c.applies_role},
            "reason": c.reason_code,
        }
        for c in ledger.closures
    ]
    return {
        "query_type": "ABSOLUTE_CLOCK_TIMEZONE_RANGE",
        "description": (
            "把候选窗口与当地停办起止统一投影到 UTC 绝对时钟；"
            "可用性按整段包含判定，跨午夜区间保持连续。"
        ),
        "timezones_in_case1": tz_ids,
        "windows": windows,
        "closure_signoffs": closure_rows,
    }


def build_rationales(ledger: MaterialLedger, tisha: dict, xmid: dict, final: dict) -> list[dict[str, Any]]:
    """One auditable reason record per rebooking / new assignment."""
    optimum = tisha["optimum"]["assignment"]
    records: list[dict[str, Any]] = []

    yi = ledger.transfer("XFER-YI")
    records.append(
        {
            "change_id": "CHG-01",
            "transfer_id": "XFER-YI",
            "order_label": yi.label,
            "original_event_id": yi.original_event_id,
            "from_window": yi.committed_window,
            "to_window": optimum["XFER-YI"],
            "change_kind": "FORCED_BY_SIGNED_CLOSURE",
            "trigger": "实际停办签单 CLOSE-SIGN-60032-TISHA-5778 更新：乙的收馆 LIB-JLM 在 B 整段停办",
            "ritual_basis": {
                "nominal_hebrew": yi.nominal_hebrew,
                "nominal_fact": "HebrewDate(5778,5,9)=2018-07-21 Saturday；原生 fast_day()=None，名义仍是九日",
                "actual_fact": "HebrewDate(5778,5,10)=2018-07-22 Sunday；原生 fast_day()='9 of Av'，实际 Tisha B'Av 在十日",
                "approved_rule": "NOMINAL_9_AV_ON_SHABBAT__POSTPONE_ACTUAL_FAST_TO_10_AV",
            },
            "real_time_evidence": next(
                c for c in tisha["candidate_validation"]
                if c["transfer_id"] == "XFER-YI" and c["window_id"] == "A"
            ),
            "why_this_slot": "B 被签单封死（重叠 40 分钟）；按材料批准口径乙仅可转 A；A 上发馆 LIB-NYC、收馆 LIB-JLM 与唯一运输员 CR-01 均整段可用。",
            "preservation_note": "乙原约 B 已不可接受，不存在保住原时间的可能。",
        }
    )

    jia = ledger.transfer("XFER-JIA")
    records.append(
        {
            "change_id": "CHG-02",
            "transfer_id": "XFER-JIA",
            "order_label": jia.label,
            "original_event_id": jia.original_event_id,
            "from_window": jia.committed_window,
            "to_window": optimum["XFER-JIA"],
            "change_kind": "GLOBAL_CONFLICT_CHAIN_MIN_CHANGE",
            "trigger": "CHG-01 把乙并入 A 后，与甲在 A 的一期承诺争抢唯一运输员 CR-01（同区间重叠 40 分钟）",
            "preservation_attempt": {
                "kept_window": "A",
                "result": "不可行：tisha.naive_local_repair 证明 {甲:A, 乙:A} 触发运输员双订冲突",
                "policy_step": "决策口径第一步要求尽量保住甲原约 A 且其本身仍可接受；但在乙唯一可选 A 的硬约束下，保 A 无全局可行解，故进入最小变动重排。",
            },
            "real_time_evidence": next(
                c for c in tisha["candidate_validation"]
                if c["transfer_id"] == "XFER-JIA" and c["window_id"] == "C"
            ),
            "why_this_slot": "甲的批准备选 C 经真实时钟校验：耶路撒冷馆当地 16:20-17:00（停办段 15:40-16:20 之后）、纽约馆 09:20-10:00 均在开放内，CR-01 当班覆盖；C 与乙的 A 不重叠（中间隔 B 的 40 分钟）。",
            "minimality": tisha["minimality_proof"],
        }
    )

    xfer = ledger.transfer("XFER-XMID")
    records.append(
        {
            "change_id": "CHG-03",
            "transfer_id": "XFER-XMID",
            "order_label": xfer.label,
            "original_event_id": xfer.original_event_id,
            "from_window": None,
            "to_window": xfer.computed_approved_slot,
            "change_kind": "NEW_INTAKE_CONTIGUOUS_COMMON_OPEN",
            "trigger": "新到跨午夜工单：奥克兰馆本地工单 2026-12-10 23:00 跨午夜至 12-11 01:30，洛杉矶馆两段开放与它在 UTC 交集为 F1(30min)/F2(60min) 两个离散片段",
            "real_time_evidence": xmid["approved_slot_check"],
            "why_this_slot": (
                "W-XMID-OK=[11:40,12:20)Z 完整位于 F2=[11:30,12:30)Z 内；"
                "洛杉矶墙钟 2026-12-10 03:40-04:20（同一公历日 12-10），"
                "奥克兰墙钟 2026-12-11 00:40-01:20（另一公历日 12-11）；"
                "诱饵 W-XMID-STITCH-DECOY 跨片段拼时被拒。"
            ),
            "rule": "40 分钟整段在共同开放范围；零散两段不拼时。",
        }
    )
    return records


def build_conflict_proof(ledger: MaterialLedger, tisha: dict, xmid: dict, final: dict) -> dict[str, Any]:
    naive = tisha["naive_local_repair"]
    final_conflicts = final["whole_batch_courier_conflicts"]
    closure_matrix = []
    closure = ledger.closures[0]
    for window in sorted(ledger.windows, key=lambda w: w.interval.start):
        hit = window.interval.overlap(closure.interval)
        closure_matrix.append(
            {
                "window": window.id,
                "window_utc": window.interval.as_iso(),
                "closure_utc": closure.interval.as_iso(),
                "overlap_minutes": hit.minutes if hit else 0,
                "sealed": hit is not None,
            }
        )
    return {
        "proof_id": "PROOF-GSB1109-60032",
        "shared_resource": {
            "courier_id": "CR-01",
            "description": "发馆、收馆与唯一运输员必须在预约整段同时可用；运输员一单时间区间不得与另一单正长度重叠。",
        },
        "closure_blast_radius_matrix": closure_matrix,
        "naive_only_yi_repair": naive,
        "why_local_reschedule_stucks": [
            "签单后乙(XFER-YI) 的 B 收馆被 CLOSE-SIGN 覆盖 40 分钟，B 不可执行。",
            "乙的批准候选域只有 A（材料口径）。",
            "甲(XFER-JIA) 的一期承诺仍在 A；单独把乙挪到 A 后，CR-01 在 A=[12:00,12:40)Z 同时承担甲、乙两单，重叠 40 分钟。",
            "因此‘只重排直接受影响的乙’在资源层无解，即题述卡住。",
        ],
        "global_resolution": {
            "assignment": tisha["optimum"]["assignment"],
            "feasible": tisha["optimum"]["feasible"],
            "courier_conflicts_in_optimum": tisha["optimum"]["courier_conflicts"],
            "whole_batch_courier_conflicts": final_conflicts,
            "minimality": tisha["minimality_proof"],
        },
        "cross_midnight_fragment_proof": {
            "components": xmid["common_open_components_utc"],
            "decoy_rejected": xmid["naive_stitch_decoy"]["rejected"],
            "decoy_overlap_by_component": xmid["naive_stitch_decoy"]["overlap_by_component"],
            "approved_slot": xmid["approved_slot_check"]["window_id"],
        },
        "conclusion": (
            "唯一最小变动可行调度：乙用 A、甲用 C，外加跨午夜单丙用 W-XMID-OK；"
            "所有预约的发馆/收馆/运输员整段可用，全批次运输员零冲突。"
        ),
    }


def build_pipeline(output_dir: str | Path | None = None) -> dict[str, Any]:
    ledger = load_ledger()

    # ---- Query family 1: nominal Hebrew date ranges via native pyluach ----
    tisha_sample = cq.tisha_sample(5778)
    shabbat_scan = cq.scan_shabbat_ninth_av(range(5770, 5791))
    esther = cq.esther_recheck(5784)
    q1 = {
        "query_family": "Q1_HEBREW_NOMINAL_RANGE",
        "method": "pyluach.dates.HebrewDate range walk + native fast_day()/holiday(); conversion via to_greg()/to_pydate()",
        "tisha_5778_sample": tisha_sample,
        "shabbat_ninth_av_scan_5770_5790": shabbat_scan,
        "esther_5784_advance_recheck": esther,
        "same_named_activities_identity": [
            {
                "name": name,
                "independent_identities": [
                    {"activity_id": a.id, "site_id": a.site_id, "note": a.identity_note}
                    for a in ledger.activities_named(name)
                ],
            }
            for name in sorted({a.name for a in ledger.activities})
        ],
    }

    # ---- Query family 2: absolute UTC x timezone open ranges --------------
    board_clock = build_board_clock_query(ledger)
    xmid = solve_cross_midnight(ledger)
    q2 = {
        "query_family": "Q2_ABSOLUTE_CLOCK_TIMEZONE_OPEN_RANGE",
        "method": "zoneinfo projection of local wall intervals to UTC; half-open overlap; common-open components; contiguous-40 containment",
        "case1_board_a_b_c": board_clock,
        "case2_cross_midnight": xmid,
    }

    # ---- Solve -------------------------------------------------------------
    tisha_solve = solve_tisha_board(ledger)
    final = build_final_appointments(ledger, tisha_solve, xmid)
    rationales = build_rationales(ledger, tisha_solve, xmid, final)
    proof = build_conflict_proof(ledger, tisha_solve, xmid, final)

    result = {
        "ledger_id": ledger.ledger_id,
        "title": ledger.title,
        "policy": ledger.policy,
        "date_range_queries": {"Q1_hebrew_nominal": q1, "Q2_absolute_open": q2},
        "tisha_solve": tisha_solve,
        "schedule": final["appointments"],
        "whole_batch_courier_conflicts": final["whole_batch_courier_conflicts"],
        "rebooking_rationale": rationales,
        "conflict_proof": proof,
    }

    out = Path(output_dir) if output_dir is not None else DEFAULT_OUTPUT_DIR
    write_artifacts(result, out)
    report = render_report(result)
    (out / "DISPATCH_REPORT.md").write_text(report, encoding="utf-8")
    return result


def write_artifacts(result: dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    queries = {
        "Q1_hebrew_nominal": result["date_range_queries"]["Q1_hebrew_nominal"],
        "Q2_absolute_open": result["date_range_queries"]["Q2_absolute_open"],
    }
    (output_dir / "date_range_queries.json").write_text(
        json.dumps(queries, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    (output_dir / "dispatch_schedule.json").write_text(
        json.dumps(
            {
                "current_executable_appointments": result["schedule"],
                "whole_batch_courier_conflicts": result["whole_batch_courier_conflicts"],
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    (output_dir / "conflict_proof.json").write_text(
        json.dumps(result["conflict_proof"], ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (output_dir / "rebooking_rationale.json").write_text(
        json.dumps(result["rebooking_rationale"], ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Markdown report rendering
# ---------------------------------------------------------------------------

def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell).replace("\n", "<br>") for cell in row) + " |")
    return "\n".join(lines)


_HEB_MONTH_NAMES = {
    1: "Nissan", 2: "Iyar", 3: "Sivan", 4: "Tammuz", 5: "Av", 6: "Elul",
    7: "Tishrei", 8: "Cheshvan", 9: "Kislev", 10: "Teves", 11: "Shevat",
    12: "Adar", 13: "Adar II",
}


def fmt_heb(value: dict[str, int] | None) -> str:
    if not value:
        return "非礼期单"
    month_name = _HEB_MONTH_NAMES.get(value["month"], f"month{value['month']}")
    return f'Hebrew {value["year"]} 年 {month_name}(月序{value["month"]}) {value["day"]} 日'


def utc_both(iv: dict[str, Any]) -> str:
    return f'{iv["start_utc"]} → {iv["end_utc"]}'


def render_report(r: dict[str, Any]) -> str:
    q1 = r["date_range_queries"]["Q1_hebrew_nominal"]
    q2 = r["date_range_queries"]["Q2_absolute_open"]
    tisha = r["tisha_solve"]
    proof = r["conflict_proof"]
    sched = r["schedule"]
    rat = r["rebooking_rationale"]
    lines: list[str] = []

    lines.append("# 馆际交换礼期调度报告（GSB1109-PERSONAL-60032）")
    lines.append("")
    lines.append("> 口径：名义礼期用 `pyluach.dates.HebrewDate` + 原生 `fast_day()`/日期转换校验；")
    lines.append("> 排程按站点时区把当地开放/停办区间投影到同一绝对时钟 UTC；40 分钟必须整段可用。")
    lines.append("")

    # 1. 结论
    lines.append("## 一、当前可执行预约（结论）")
    lines.append("")
    lines.append(_md_table(
        ["预约", "订单", "原事件号 / 名义索引", "窗口", "UTC 绝对区间", "发馆(当地)", "收馆(当地)", "运输员", "改签"],
        [
            [
                a["appointment_id"],
                f'{a["order_label"]} `{a["transfer_id"]}`',
                f'{a["original_event_id"]}<br>{fmt_heb(a["nominal_hebrew"])}',
                a["window_id"],
                f'{a["start_utc"]} → {a["end_utc"]}（{a["duration_min"]} 分钟）',
                f'{a["sender"]["name_zh"]}<br>{a["sender"]["local_start"]} {a["sender"]["tz"]}',
                f'{a["receiver"]["name_zh"]}<br>{a["receiver"]["local_start"]} {a["receiver"]["tz"]}',
                a["courier_id"],
                "无（新单）" if a["rebooked_from"] is None else f'{a["rebooked_from"]} → {a["window_id"]}',
            ]
            for a in sched
        ],
    ))
    lines.append("")
    lines.append(f'全批次（含 2018 与 2026 两个批次、多馆多天）唯一运输员冲突数：**{len(r["whole_batch_courier_conflicts"])}**。')
    opt = tisha["optimum"]["assignment"]
    lines.append("")
    lines.append(f'调度盘链式结果：**乙 `XFER-YI` 用 {opt["XFER-YI"]}，甲 `XFER-JIA` 用 {opt["XFER-JIA"]}**；'
                 f'跨午夜工单丙 `XFER-XMID` 用 `W-XMID-OK`。')
    lines.append("")

    # 2. 材料台账与同名活动
    lines.append("## 二、材料台账与身份独立的同名活动")
    lines.append("")
    for item in q1["same_named_activities_identity"]:
        lines.append(f'- 同名活动 **“{item["name"]}”** 保留 {len(item["independent_identities"])} 个身份独立记录：')
        for ident in item["independent_identities"]:
            lines.append(f'  - `{ident["activity_id"]}` @ `{ident["site_id"]}` — {ident["note"]}')
    lines.append("")
    lines.append("关键材料（完整结构化数据见 `src/dispatch/materials.json`）：")
    lines.append("")
    lines.append(_md_table(
        ["订单", "原事件号", "名义日(Hebrew)", "原承诺窗口", "批准候选(更新后)", "发馆→收馆", "运输员"],
        [
            ["甲 XFER-JIA", "ORIG-EVT-60032-JIA-5778AV9", "5778-Av-9（周六）", "A", "[A, C]", "LIB-JLM→LIB-NYC", "CR-01"],
            ["乙 XFER-YI", "ORIG-EVT-60032-YI-5778AV9", "5778-Av-9（周六）", "B", "[A]", "LIB-NYC→LIB-JLM", "CR-01"],
            ["丙 XFER-XMID", "WO-60032-XMID-20261210", "—（非礼期）", "新到", "计算槽 W-XMID-OK", "LIB-AKL→LIB-LAX", "CR-01"],
        ],
    ))
    lines.append("")
    lines.append("已签实际停办：`CLOSE-SIGN-60032-TISHA-5778`，耶路撒冷馆（`Asia/Jerusalem`）当地 "
                 "`2018-07-22 15:40–16:20`（= UTC `2018-07-22T12:40Z–13:20Z`，恰好 B），"
                 "口径 `9 Av 逢周六顺延至 10 Av`，签单作用于乙的收馆边。")
    lines.append("")

    # 3. 查询一
    lines.append("## 三、日期范围查询一：名义 HebrewDate 范围（原生 fast_day 校验）")
    lines.append("")
    ts = q1["tisha_5778_sample"]
    res = ts["resolution"]
    lines.append("### 3.1 Tisha B'Av 小样：选 Av 九日为周六的 5778 年（pyluach 上游测试同款锚点）")
    lines.append("")
    lines.append(_md_table(
        ["名义索引", "公历日", "星期(ISO)", "原生 fast_day()", "结论"],
        [
            ["HebrewDate(5778,5,9) 名义九日", ts["nominal_ninth"]["gregorian"],
             f'周六(iso={ts["nominal_ninth"]["iso_weekday"]})',
             "None", "名义仍为九日；九日逢 Shabbat，原生不判斋"],
            ["HebrewDate(5778,5,10) 实际十日", ts["actual_tenth"]["gregorian"],
             f'周日(iso={ts["actual_tenth"]["iso_weekday"]})',
             f'`{ts["actual_tenth"]["native_fast_day"]}`', "实际 Tisha B'Av 在十日，原生 fast_day 证实"],
        ],
    ))
    lines.append("")
    lines.append(f'批准口径核对：{res["approved_rule"]}；原生解析实际斋日偏移 {res["shifted_days"]:+d} 天，'
                 f'`verified_by_native_fast_day={res["verified_by_native_fast_day"]}`。')
    lines.append("")
    lines.append("Av 1–12 名义范围逐日查询（节选关键行，完整见 `outputs/date_range_queries.json`）：")
    lines.append("")
    rows = []
    for row in ts["range_window_av_1_to_12"]["rows"]:
        day = row["nominal_hebrew"]["day"]
        if day in (8, 9, 10, 11):
            rows.append([
                f'{row["nominal_hebrew"]["month"]}/{row["nominal_hebrew"]["day"]}',
                row["gregorian"],
                f'iso{row["iso_weekday"]}' + (" (Shabbat)" if row["is_shabbat"] else ""),
                row["native_fast_day"] or "—",
                row["native_holiday"] or "—",
            ])
    lines.append(_md_table(["Hebrew 月/日", "Gregorian", "星期", "fast_day", "holiday"], rows))
    lines.append("")
    scan = q1["shabbat_ninth_av_scan_5770_5790"]
    lines.append(f'多年范围扫描（Hebrew {scan["hebrew_years_scanned"][0]}–{scan["hebrew_years_scanned"][-1]}）'
                 f'共发现 {scan["match_count"]} 个“九日逢周六”年份：')
    lines.append("")
    lines.append(_md_table(
        ["Hebrew 年", "名义 9 Av（周六）公历", "9 日 fast_day", "实际 10 Av 公历", "10 日 fast_day"],
        [[m["hebrew_year"], m["nominal_ninth_gregorian"], m["nominal_ninth_native_fast"] or "None",
          m["actual_tisha_gregorian"], m["actual_tisha_native_fast"]] for m in scan["matches"]],
    ))
    lines.append("")

    es = q1["esther_5784_advance_recheck"]
    er = es["resolution"]
    lines.append("### 3.2 再核 Esther 斋日：按批准口径提前，不把名义当实际停办")
    lines.append("")
    lines.append(f'年份 {es["hebrew_year"]} 为闰年（`_is_leap=True`），Esther 落在 Adar II（month={es["adar_month_index"]}）。')
    lines.append("")
    lines.append(_md_table(
        ["日期", "公历", "星期(ISO)", "原生 fast_day()", "结论"],
        [
            ["名义 HebrewDate(5784,13,13)", es["nominal_thirteenth"]["gregorian"],
             f'周六(iso={es["nominal_thirteenth"]["iso_weekday"]})',
             "None", "名义 13 Adar II 逢 Shabbat，不是实际斋"],
            ["提前 HebrewDate(5784,13,11)", es["approved_advanced_eleventh"]["gregorian"],
             f'周四(iso={es["approved_advanced_eleventh"]["iso_weekday"]})',
             f'`{es["approved_advanced_eleventh"]["native_fast_day"]}`',
             "批准口径提前到 11 Adar II（周四），原生证实为 Taanis Esther"],
        ],
    ))
    lines.append("")
    lines.append(f'口径：{er["approved_rule"]}；原生扫描命中偏移 {er["shifted_days"]} 天。'
                 "即 Esther 与 Tisha 方向相反：Tisha 逢周六顺延到十日，Esther 逢周六提前到十一日。")
    lines.append("")

    # 4. 查询二
    lines.append("## 四、日期范围查询二：UTC 绝对时钟 × 站点时区开放范围")
    lines.append("")
    bc = q2["case1_board_a_b_c"]
    lines.append("### 4.1 调度盘 A/B/C 统一绝对时钟换算")
    lines.append("")
    rows = []
    for w in bc["windows"]:
        jlm = w["local_wall_by_tz"]["Asia/Jerusalem"]
        nyc = w["local_wall_by_tz"]["America/New_York"]
        seal = "；".join(
            f'{h["closure_id"]} 重叠 {h["overlap_minutes"]} 分钟' for h in w["closure_overlaps"]
        ) or "无停办重叠"
        rows.append([w["window_id"], f'{w["utc"]["start_utc"]} → {w["utc"]["end_utc"]}',
                     f'{jlm["start"]} → {jlm["end"]}', f'{nyc["start"]} → {nyc["end"]}', seal])
    lines.append(_md_table(["窗口", "UTC 绝对区间", "耶路撒冷墙钟", "纽约墙钟", "签单停办重叠"], rows))
    lines.append("")
    lines.append("停办签单投影：" + "；".join(
        f'{c["closure_id"]} @ {c["site_id"]} {c["local_start"]}~{c["local_end"]} {c["tz"]} '
        f'= {utc_both(c["utc"])}（名义 {fmt_heb(c["nominal_hebrew"])} → 实际 {fmt_heb(c["actual_hebrew"])}）'
        for c in bc["closure_signoffs"]))
    lines.append("")

    xm = q2["case2_cross_midnight"]
    lines.append("### 4.2 跨午夜 + 跨公历日：共同开放交集与连续 40 分钟")
    lines.append("")
    lines.append(f'- 发馆 {xm["sender"]["site_id"]}（{xm["sender"]["tz"]}）本地工单跨午夜：'
                 f'UTC {xm["sender"]["open_utc"][0]["start_utc"]} → {xm["sender"]["open_utc"][0]["end_utc"]}（一段连续）。')
    lines.append(f'- 收馆 {xm["receiver"]["site_id"]}（{xm["receiver"]["tz"]}）两段开放：'
                 + "；".join(utc_both(iv) for iv in xm["receiver"]["open_utc"]) + "。")
    lines.append("- 两馆共同开放的离散连续片段（交集组件）：")
    lines.append("")
    lines.append(_md_table(
        ["片段", "UTC 区间", "时长", "奥克兰墙钟(发馆)", "洛杉矶墙钟(收馆)"],
        [[f'F{i+1}', c["start_utc"] + " → " + c["end_utc"], f'{c["minutes"]} 分钟',
          c["sender_wall"], c["receiver_wall"]]
         for i, c in enumerate(xm["common_open_components_utc"])],
    ))
    lines.append("")
    dec = xm["naive_stitch_decoy"]
    lines.append(f'- 需 {xm["required_duration_min"]} 分钟整段：F1 仅 '
                 f'{xm["common_open_components_utc"][0]["minutes"]} 分钟（不足），'
                 f'F2 有 {xm["common_open_components_utc"][1]["minutes"]} 分钟（可容纳）。')
    lines.append(f'- 批准槽 `W-XMID-OK` = {xm["contiguous_slot_found"]["start_utc"]} → '
                 f'{xm["contiguous_slot_found"]["end_utc"]}，完整位于 F2；'
                 "同一绝对时刻洛杉矶为 2026-12-10 凌晨、奥克兰已为 2026-12-11 凌晨（不同公历日）。")
    lines.append(f'- 拼时诱饵 `{dec["slot_id"]}`：两馆整段校验通过＝否（诱饵拒排）；'
                 f'按片段重叠分解 {[(o["component_utc"]["start_utc"], o["minutes"]) for o in dec["overlap_by_component"]]}；'
                 f'若错误拼时可累计 {dec["pooled_overlap_minutes_if_stitching"]} 分钟，但跨空隙不连续，**不得拼时**。')
    lines.append("")

    # 5. 可行性矩阵
    lines.append("## 五、已批准候选的真实时间可行性矩阵")
    lines.append("")
    label_map = {a["transfer_id"]: a["order_label"] for a in sched}
    rows = []
    for c in tisha["candidate_validation"]:
        party = "；".join(
            f'{ev["party_role"]}@{ev["site_id"]} {"可用" if ev["available_full_duration"] else "不可用"}'
            for ev in c["parties"]
        )
        rows.append([
            f'{label_map.get(c["transfer_id"], c["transfer_id"])} {c["transfer_id"]}',
            c["window_id"],
            "通过" if c["all_parties_available_full_duration"] else "不通过",
            "通过" if c["courier_ok"] else "不通过",
            party,
        ])
    lines.append(_md_table(["订单", "候选窗", "两馆整段", "运输员", "逐方证据"], rows))
    lines.append("")
    bc_check = tisha["baseline_committed_checks"]
    lines.append("原承诺基线复检：")
    lines.append("")
    lines.append(_md_table(
        ["原预约", "窗口", "整段可用", "关键证据"],
        [[f'{c["transfer_id"]} @ {c["window_id"]}', c["window_id"],
          "仍可用" if c["all_parties_available_full_duration"] else "已失效",
          "；".join(ev["detail"] + (f'（停办重叠 {sum(h["duration_min"] for h in ev["closure_overlaps_utc"])} 分钟）' if ev["closure_overlaps_utc"] else "")
                    for ev in c["parties"])]
        for c in bc_check],
    ))
    lines.append("")

    # 6. 求解与优化
    lines.append("## 六、重排求解与优化口径")
    lines.append("")
    lines.append("策略（题面口径的字典序实现）：① 签单更新后先评估原承诺时间是否仍可接受并尽量保留；"
                 "② 在全部已批准候选的小规模乘积上枚举可行分配，最小化改签单数；③ 同分按批准顺序/位移。"
                 "搜索范围仅限 A/B/C 与计算槽，不做全库逐日展开。")
    lines.append("")
    lines.append("枚举结果（候选域：甲 {A,C}，乙 {A}）：")
    lines.append("")
    lines.append(_md_table(
        ["分配 甲/乙", "可行", "保住原约数", "改签单数", "运输员冲突"],
        [[f'{o["assignment"].get("XFER-JIA")} / {o["assignment"].get("XFER-YI")}',
          "是" if o["feasible"] else "否", o["preserved_committed_acceptable"],
          o["rebooked_order_count"],
          "；".join(f'{cf["order_a"]}@{cf["window_a"]} vs {cf["order_b"]}@{cf["window_b"]} 重叠 {cf["overlap_minutes"]}min'
                    for cf in o["courier_conflicts"]) or "无"]
         for o in tisha["all_assignment_options"]],
    ))
    lines.append("")
    mp = tisha["minimality_proof"]
    lines.append(f'最小变动证明：乙原 B 签单后失效（{mp["yi_committed_B_invalid_after_signoff"]}）且批准域仅 A'
                 f'（{mp["yi_approved_domain"]}）；乙必须改且只能去 A，而 A 是甲的原承诺窗、运输员唯一，'
                 f'故甲也必须让出 A。改签数下界 = **{mp["lower_bound_rebooked_orders"]}**，'
                 f'最优解改签数 = **{mp["optimal_rebooked_orders"]}**，达到下界（{mp["achieves_lower_bound"]}）。')
    lines.append("")

    # 7. 冲突证明
    lines.append("## 七、冲突证明")
    lines.append("")
    naive = proof["naive_only_yi_repair"]
    lines.append("**7.1 只重排乙的局部修复为何卡住**")
    lines.append("")
    for bullet in proof["why_local_reschedule_stucks"]:
        lines.append(f'- {bullet}')
    lines.append("")
    if naive["courier_conflicts"]:
        cf = naive["courier_conflicts"][0]
        lines.append(_md_table(
            ["冲突项", "订单/窗口", "绝对区间(UTC)", "重叠"],
            [
                ["运输员双订 A", f'{cf["order_a"]} @ {cf["window_a"]}', cf["interval_a_utc"]["start_utc"] + " → " + cf["interval_a_utc"]["end_utc"], f'{cf["overlap_minutes"]} 分钟'],
                ["运输员双订 A", f'{cf["order_b"]} @ {cf["window_b"]}', cf["interval_b_utc"]["start_utc"] + " → " + cf["interval_b_utc"]["end_utc"], f'{cf["overlap_minutes"]} 分钟'],
            ],
        ))
    lines.append("")
    lines.append("**7.2 全局解的无冲突证明**")
    lines.append("")
    gr = proof["global_resolution"]["assignment"]
    lines.append(f'- 最优分配：乙 `XFER-YI` → {gr["XFER-YI"]}，甲 `XFER-JIA` → {gr["XFER-JIA"]}；'
                 f'该方案运输员冲突数 {len(proof["global_resolution"]["courier_conflicts_in_optimum"])}。')
    lines.append(f'- 全批次三单（跨 2018-07-22 与 2026-12-10 两天）运输员区间两两检查冲突数：'
                 f'**{len(proof["global_resolution"]["whole_batch_courier_conflicts"])}**。')
    lines.append("- 停办影响矩阵（签单区间 × A/B/C）：")
    lines.append("")
    lines.append(_md_table(
        ["窗口", "窗口 UTC", "与签单重叠(分钟)", "是否被封"],
        [[m["window"], m["window_utc"]["start_utc"] + "→" + m["window_utc"]["end_utc"],
          m["overlap_minutes"], "是" if m["sealed"] else "否"] for m in proof["closure_blast_radius_matrix"]],
    ))
    lines.append("")
    lines.append(f'**结论**：{proof["conclusion"]}')
    lines.append("")

    # 8. 改签理由
    lines.append("## 八、每次改签理由（审计链）")
    lines.append("")
    for rec in rat:
        lines.append(f'### {rec["change_id"]} {rec["transfer_id"]}（{rec["order_label"]}）：'
                     f'{rec["from_window"] or "新单"} → {rec["to_window"]} — {rec["change_kind"]}')
        lines.append("")
        lines.append(f'- 触发：{rec["trigger"]}')
        if "ritual_basis" in rec:
            rb = rec["ritual_basis"]
            lines.append(f'- 礼期依据：名义 {fmt_heb(rb["nominal_hebrew"])}；{rb["nominal_fact"]}；{rb["actual_fact"]}；口径 {rb["approved_rule"]}')
        if "preservation_attempt" in rec:
            pa = rec["preservation_attempt"]
            lines.append(f'- 保原约尝试：甲维持 {pa["kept_window"]} → {pa["result"]}；{pa["policy_step"]}')
        lines.append(f'- 选槽理由：{rec["why_this_slot"]}')
        lines.append(f'- 留痕：原事件号 `{rec["original_event_id"]}`、名义索引、旧预约、当前停办理由均保留在 '
                     '`outputs/dispatch_schedule.json` 与本报告中可查。')
        lines.append("")

    # 9. 复现
    lines.append("## 九、复现与校验")
    lines.append("")
    lines.append("```bash")
    lines.append("# 使用仓库自带 venv（已装 pyluach 2.3.0，src 经 pyluach.pth 入路径）")
    lines.append(".venv/bin/python run_dispatch.py            # 重新生成 outputs/ 全部产物")
    lines.append(".venv/bin/pytest tests/test_exchange_dispatch.py -q   # 场景不变量测试")
    lines.append(".venv/bin/pytest -q                        # 连同 pyluach 原生测试全量")
    lines.append("```")
    lines.append("")
    lines.append("代码结构：")
    lines.append("- `src/dispatch/calendar_queries.py` — 两种范围查询之 Q1（HebrewDate 遍历 + 原生 fast_day）")
    lines.append("- `src/dispatch/time_windows.py` — Q2 引擎（UTC 区间、时区投影、交集组件、连续 40 判定、运输员冲突）")
    lines.append("- `src/dispatch/materials.json` / `ledger.py` — 材料台账与类型化加载")
    lines.append("- `src/dispatch/solver.py` — 候选实时校验、枚举求解、冲突证明、改签理由")
    lines.append("- `src/dispatch/pipeline.py` / `run_dispatch.py` — 端到端产物与报告")
    lines.append("- `tests/test_exchange_dispatch.py` — 题面全部关键不变量")
    lines.append("")
    lines.append("输出产物：`outputs/date_range_queries.json`、`outputs/dispatch_schedule.json`、"
                 "`outputs/conflict_proof.json`、`outputs/rebooking_rationale.json`、`outputs/DISPATCH_REPORT.md`。")
    lines.append("")
    return "\n".join(lines)
