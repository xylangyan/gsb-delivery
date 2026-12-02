#!/usr/bin/env python3
"""HQ trimmed-mean report for archived station t-digest centroids.

This script is the worked answer for GSB1109-PERSONAL-43913. It never
recompresses the received t-digests: every archived centroid is used as one
weighted point after its station's approved linear transform.

Usage:
    python station_trim_report.py                # built-in canonical case
    python station_trim_report.py input.json     # run a JSON payload
    python station_trim_report.py input.json --json

JSON payload schema see station_trim_fixture.json. Window bounds are
percentiles in [0, 100]; fraction strings such as "200/9" keep exact
rational arithmetic.
"""

from __future__ import annotations

import json
import sys
from fractions import Fraction
from pathlib import Path

from tdigest.station_trim import (
    NegativeWeightError,
    STATUS_NO_VALUE,
    format_fraction_decimal,
    format_fraction_exact,
    parse_stations,
    report_to_dict,
    run_report,
)

LINE = "=" * 72
THIN = "-" * 72


def fex(value) -> str:
    return format_fraction_exact(value)


def fdec(value, digits: int = 4) -> str:
    return format_fraction_decimal(value, digits)


def render_ledger(ledger) -> list[str]:
    lines = ["合并后权重秩（按变换后目标值排序，半开质量段）:"]
    cursor = Fraction(0)
    for group in ledger.groups:
        start = cursor
        end = start + group.group_weight
        members = ", ".join(
            f"{m.station_id}[原c={fex(m.raw_center)},w={fex(m.weight)}]"
            for m in group.members
        )
        tie = "  <== 多站同值并列" if len({m.station_id for m in group.members}) > 1 else ""
        lines.append(
            f"  秩[{fex(start)}, {fex(end)})  v={fex(group.value):>4}  "
            f"组质量={fex(group.group_weight):>2}  {members}{tie}"
        )
        cursor = end
    lines.append(f"  总站权重 W = {fex(ledger.total_weight)}")
    lines.append(
        "  各站上报权重: "
        + ", ".join(f"{sid}={fex(w)}" for sid, w in sorted(ledger.submitted_weight_by_station.items()))
    )
    return lines


def render_window_detail(result, index: int | None = None) -> list[str]:
    label = f"窗 {index}: " if index is not None else "窗口: "
    head = (
        f"{label}百分位 [{fex(result.lo_pct)}%, {fex(result.hi_pct)}%)"
    )
    if result.status == STATUS_NO_VALUE:
        return [head, f"  -> {result.message}"]
    lines = [
        head,
        f"  权重秩区间: [{fex(result.rank_left)}, {fex(result.rank_right)})",
        f"  窗内实际采用总站权重: {fex(result.adopted_weight)}"
        f"（小数 {fdec(result.adopted_weight, 6)}）",
        f"  区间均值: {fex(result.mean)} = {fdec(result.mean, 10)}",
    ]
    lines.append("  各站实际采用权重与贡献:")
    all_stations = sorted(result.station_weights)
    for sid in all_stations:
        weight = result.station_weights[sid]
        numerator = result.station_numerators.get(sid, Fraction(0))
        lines.append(
            f"    - {sid:<8} 采用权重={fex(weight):>6}"
            f"（{fdec(weight, 6)}）  加权分子={fex(numerator):>4}"
        )
    lines.append(
        "    - 合计      采用权重="
        f"{fex(result.adopted_weight):>6}  加权分子={fex(result.adopted_numerator):>4}"
    )
    cut_lines = []
    for slice_ in result.slices:
        if len(slice_.allocations) > 1 or any(
            alloc.share_weight != slice_.slice_weight for alloc in slice_.allocations
        ):
            alloc_text = "；".join(
                f"{a.station_id} 分得 {fex(a.share_weight)}（{fdec(a.share_weight, 6)}）"
                for a in slice_.allocations
            )
            cut_lines.append(
                f"  边界/截段: v={fex(slice_.value)} 组秩[{fex(slice_.rank_start)},"
                f"{fex(slice_.rank_end)}) 截入段重量 d={fex(slice_.slice_weight)}"
                f"（组并列权重 {fex(slice_.group_weight)}）-> 按并列比例拆账: {alloc_text}"
            )
    if cut_lines:
        lines.extend(cut_lines)
    return lines


def expanded_cross_check_ab() -> tuple[list[Fraction], list[Fraction]]:
    payload = {
        "stations": [
            {"station": "甲", "centers": [{"c": 0, "w": 2}, {"c": 10, "w": 2}]},
            {"station": "乙", "transform": "10 - 2*x",
             "centers": [{"c": 2, "w": 1}, {"c": 4, "w": 1}]},
        ]
    }
    expanded: list[Fraction] = []
    for station in parse_stations(payload):
        for center in station.centers:
            value = station.transform(center.raw_center)
            expanded.extend([value] * int(center.weight))
    return sorted(expanded), payload


def run_canonical_demo() -> int:
    print(LINE)
    print("留样站 t-digest 中心汇总 · 同一目标单位 · 半开百分位截尾平均")
    print("约定: v = a*c + b；每个归档中心视为一个加权点；不二次压缩收到的 t-digest")
    print(LINE)

    print("\n【题面夹具】")
    print("  站甲（恒等变换 v=c）: 中心 0 权重 2；中心 10 权重 2；上报合计 4")
    print("  站乙（老量程反向 v=10-2*x）: 原中心 2(w1) -> v=6；原中心 4(w1) -> v=2；合计 2")
    print("  旧站丙（老量程反向 v=40-3*x）: 原中心 10(w3) -> v=10，与甲@10 精确并列；合计 3")

    # ---- Case 1: A + B only, integer expansion cross-check ----
    ab_payload = {
        "stations": [
            {"station": "甲", "transform": {"a": 1, "b": 0},
             "centers": [{"c": 0, "w": 2}, {"c": 10, "w": 2}]},
            {"station": "乙", "transform": "10 - 2*x",
             "centers": [{"c": 2, "w": 1}, {"c": 4, "w": 1}]},
        ]
    }
    ab_report = run_report(ab_payload, [(Fraction(100, 3), Fraction(100))])
    ab_result = ab_report.windows[0]
    expanded_ab, _ = expanded_cross_check_ab()
    slice_ab = expanded_ab[2:6]
    direct_mean_ab = sum(slice_ab, Fraction(0)) / len(slice_ab)

    print("\n" + THIN)
    print("案例一 · 仅甲+乙：指定一窗切在甲、乙已合并质量之间，小整数展开对照")
    print(THIN)
    print("\n".join(render_ledger(ab_report.ledger)))
    print(
        "  直接展开小整数权重（每个权重展开为等额单位点）: "
        + "[" + ", ".join(fex(v) for v in expanded_ab) + "]"
    )
    print("\n".join(render_window_detail(ab_result)))
    print(
        f"  展开对照: 秩[2,6) 展开切片 {[fex(v) for v in slice_ab]} "
        f"-> 均值 {fex(sum(slice_ab, Fraction(0)))}/{len(slice_ab)} "
        f"= {fex(direct_mean_ab)}；与引擎结果一致: {direct_mean_ab == ab_result.mean}"
    )
    print(f"  结论（案例一）: 该窗区间均值 = {fex(ab_result.mean)} = {fdec(ab_result.mean, 6)}")

    # ---- Case 2: full fixture with the tied old station ----
    full_payload = {
        "stations": [
            {"station": "甲", "transform": {"a": 1, "b": 0},
             "centers": [{"c": 0, "w": 2}, {"c": 10, "w": 2}]},
            {"station": "乙", "transform": "10 - 2*x",
             "centers": [{"c": 2, "w": 1}, {"c": 4, "w": 1}]},
            {"station": "丙旧站", "transform": "40 - 3*x",
             "centers": [{"c": 10, "w": 3}]},
        ]
    }
    headline_windows = [(Fraction(200, 9), Fraction(700, 9))]
    full_report = run_report(full_payload, headline_windows)
    headline = full_report.windows[0]

    print("\n" + THIN)
    print("案例二 · 加入与甲@10 精确并列的旧站丙：一窗同时含甲乙质量分界与并列截账")
    print(THIN)
    print("\n".join(render_ledger(full_report.ledger)))
    print(
        "  窗口设计: 百分位 [200/9%, 700/9%) = 权重秩 [2,7)。"
        "下边界 r=2 正切在 甲@0 段[0,2) 与 乙@2 段[2,3) 之间；"
        "上边界 r=7 截进 v=10 的甲(2)+丙(3) 并列组[4,9)。"
    )
    print("\n".join(render_window_detail(headline)))
    expanded_full = []
    for station in parse_stations(full_payload):
        for center in station.centers:
            value = station.transform(center.raw_center)
            expanded_full.extend([value] * int(center.weight))
    expanded_full = sorted(expanded_full)
    slice_full = expanded_full[2:7]
    direct_mean_full = sum(slice_full, Fraction(0)) / len(slice_full)
    print(
        f"  展开对照（均值口径，并列同值）: expanded[2:7]={[fex(v) for v in slice_full]} "
        f"-> {fex(direct_mean_full)}，与引擎均值 {fex(headline.mean)} 一致: "
        f"{direct_mean_full == headline.mean}"
    )
    print("  站别小数贡献核验: 甲=6/5=1.2、丙旧站=9/5=1.8（边界截入并列组后按 2:3 比例拆分）")
    print(f"  结论（案例二）: 核验窗区间均值 = {fex(headline.mean)} = {fdec(headline.mean, 10)}")

    # ---- Standard half-open percentile ranges ----
    standard = run_report(
        full_payload,
        [(0, 25), (25, 50), (50, 75), (75, 100), (0, 100)],
    )
    print("\n" + THIN)
    print("若干半开百分位范围（全夹具，W=9）区间均值与实际采用权重")
    print(THIN)
    header = (
        f"  {'窗口':<16}{'秩区间':<14}{'均值(分数)':<12}{'均值(小数)':<14}"
        f"{'总权重':<8}{'甲':<10}{'乙':<8}{'丙旧站':<10}"
    )
    print(header)
    for idx, result in enumerate(standard.windows, start=1):
        if result.status == STATUS_NO_VALUE:
            print(f"  窗{idx}: {result.message}")
            continue
        pct = f"[{fex(result.lo_pct)},{fex(result.hi_pct)})%"
        rank = f"[{fex(result.rank_left)},{fex(result.rank_right)})"
        row = (
            f"  {pct:<16}{rank:<14}{fex(result.mean):<12}{fdec(result.mean, 6):<14}"
            f"{fex(result.adopted_weight):<8}"
            f"{fex(result.station_weights.get('甲', Fraction(0))):<10}"
            f"{fex(result.station_weights.get('乙', Fraction(0))):<8}"
            f"{fex(result.station_weights.get('丙旧站', Fraction(0))):<10}"
        )
        print(row)
    conservation_w = sum((w.adopted_weight for w in standard.windows[:4]), Fraction(0))
    conservation_n = sum((w.adopted_numerator for w in standard.windows[:4]), Fraction(0))
    print(
        f"  守恒核对: 四个四分窗采用权重之和={fex(conservation_w)}（=W=9）；"
        f"加权分子之和={fex(conservation_n)}（=全池 0*2+2+6+10*5=58）"
    )

    # ---- Edge cases ----
    print("\n" + THIN)
    print("空输入 / 零权重来源 / 负权重：无值分别说明，负权重报原中心")
    print(THIN)

    empty_report = run_report([], [(0, 100)])
    print(f"  1) 空输入 payload=[] -> status={empty_report.status}, reason={empty_report.reason}")
    print(f"     {empty_report.message}")

    zero_payload = {
        "stations": [
            {"station": "零重站丁", "centers": [{"c": 1, "w": 0}, {"c": 2, "w": 0}]},
            {"station": "空中心站戊", "centers": []},
        ]
    }
    zero_report = run_report(zero_payload, [(0, 100)])
    print(f"  2) 只有零权重中心 -> status={zero_report.status}, reason={zero_report.reason}")
    print(f"     {zero_report.message}")
    print("     与空输入的区别: 站点/中心记录存在，但没有任何正质量进入权重秩。")

    negative_payload = {
        "stations": [
            {"station": "问题站己", "transform": "10 - 2*x",
             "centers": [{"c": 5, "w": -2}]}
        ]
    }
    print("  3) 负权重（站己规则 10-2*x；原中心 c=5 权重 w=-2；变换后值虽为 0 也不入账）:")
    try:
        run_report(negative_payload, [(0, 100)])
    except NegativeWeightError as err:
        print(f"     抛出 {type(err).__name__}: {err}")
    except Exception as err:  # noqa: BLE001 - demo must surface any parse failure
        print(f"     抛出 {type(err).__name__}: {err}")

    print("\n" + LINE)
    print("核算完成：全程使用收到的归档中心与权重直接建账，未对 t-digest 做再压缩。")
    print(LINE)
    return 0


def render_json_file(path: Path, as_json: bool) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    windows = payload.get("windows", [[0, 100]])
    report = run_report(payload, [(lo, hi) for lo, hi in windows])
    if as_json:
        print(json.dumps(report_to_dict(report), ensure_ascii=False, indent=2))
        return 0 if report.status == "ok" else 0

    print(LINE)
    print(f"输入文件: {path}")
    print(LINE)
    if report.ledger is not None:
        print("\n".join(render_ledger(report.ledger)))
    if report.status == STATUS_NO_VALUE:
        print(f"\n{report.message}")
    for index, result in enumerate(report.windows, start=1):
        print("\n" + THIN)
        print("\n".join(render_window_detail(result, index)))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    args = [arg for arg in args if arg != "--json"]
    if args:
        return render_json_file(Path(args[0]), as_json)
    return run_canonical_demo()


if __name__ == "__main__":
    raise SystemExit(main())
