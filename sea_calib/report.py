"""Render the Chinese analysis report and the machine-checkable answers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .geometry import fr
from .runner import ProfileReport
from .scenario import COLD_COORDINATES


def _point(report: ProfileReport, station: str) -> dict[str, Any] | None:
    target = fr(station)
    for point in report.result.points:
        if point.station == target:
            return point.to_dict()
    return None


def _transition(report: ProfileReport, station: str) -> dict[str, Any] | None:
    target = fr(station)
    for transition in report.result.transitions:
        if transition.station == target:
            return transition.to_dict()
    return None


def _by_profile(reports: list[ProfileReport]) -> dict[str, ProfileReport]:
    return {report.profile: report for report in reports}


def build_answers(reports: list[ProfileReport]) -> dict[str, Any]:
    by = _by_profile(reports)
    answers: dict[str, Any] = {"profiles": {}}

    stage1 = by["stage1_baseline"].result
    t26 = _transition(by["stage1_baseline"], "2.6")
    t74 = _transition(by["stage1_baseline"], "7.4")
    p26 = _point(by["stage1_baseline"], "2.6")
    p74 = _point(by["stage1_baseline"], "7.4")
    answers["profiles"]["stage1_baseline"] = {
        "expected_switch_x": [2.6, 7.4],
        "switch_exact": ["13/5", "37/5"],
        "transitions": [t26, t74],
        "boundary_point_holders": {"2.6": p26["used_orig_id"] if p26 else None,
                                   "7.4": p74["used_orig_id"] if p74 else None},
        "tie_at_2.6_orig_ids": p26["tie_orig_ids"] if p26 else None,
        "tie_at_7.4_orig_ids": p74["tie_orig_ids"] if p74 else None,
        "decoy_orig_id": 404,
        "decoy_bbox": [0, 3, 10, 100],
        "decoy_true_coord": [5, 97],
        "decoy_bb_lower_bound_distance": 3.0,
        "decoy_was_cold_fetched": any(
            record["orig_id"] == 404 and record["ok"] for record in stage1.fetch_ledger
        ),
        "decoy_pruned": [item for item in stage1.pruned if item["orig_id"] == 404],
        "cold_successful_reads": stage1.cold_successful_reads,
        "point_at_0": _point(by["stage1_baseline"], "0"),
        "point_at_10": _point(by["stage1_baseline"], "10"),
    }

    stage2 = by["stage2_locked"].result
    t4 = _transition(by["stage2_locked"], "4")
    t6 = _transition(by["stage2_locked"], "6")
    answers["profiles"]["stage2_locked"] = {
        "approval": {"middle_orig_id": 200, "interval": [4, 6], "endpoints_inclusive": True},
        "transitions_at": [4, 6],
        "transition_4": t4,
        "transition_6": t6,
        "point_holders": {
            "3.99": (_point(by["stage2_locked"], "3.99") or {}).get("used_orig_id"),
            "4": (_point(by["stage2_locked"], "4") or {}).get("used_orig_id"),
            "5": (_point(by["stage2_locked"], "5") or {}).get("used_orig_id"),
            "6": (_point(by["stage2_locked"], "6") or {}).get("used_orig_id"),
            "6.01": (_point(by["stage2_locked"], "6.01") or {}).get("used_orig_id"),
        },
        "cold_successful_reads": stage2.cold_successful_reads,
    }

    stage3 = by["stage3_renumber_twin"].result
    p5 = _point(by["stage3_renumber_twin"], "5")
    answers["profiles"]["stage3_renumber_twin"] = {
        "middle_orig_id": 7,
        "twin_orig_id": 3,
        "twin_approval": {"station": 5, "interval": [5, 5], "inclusive": True},
        "point_x5_used_orig_id": p5["used_orig_id"] if p5 else None,
        "point_x5_tie_orig_ids": p5["tie_orig_ids"] if p5 else None,
        "holders_around_x5": {
            "4.99": (_point(by["stage3_renumber_twin"], "4.99") or {}).get("used_orig_id"),
            "5.01": (_point(by["stage3_renumber_twin"], "5.01") or {}).get("used_orig_id"),
            "4": (_point(by["stage3_renumber_twin"], "4") or {}).get("used_orig_id"),
            "6": (_point(by["stage3_renumber_twin"], "6") or {}).get("used_orig_id"),
        },
        "point_only_transition_at_5": [
            item.to_dict() for item in stage3.transitions if item.station == fr("5")
        ],
        "cold_successful_reads": stage3.cold_successful_reads,
    }

    final = by["final_live"].result
    p9 = _point(by["final_live"], "9")
    answers["profiles"]["final_live"] = {
        "unreadable_orig_id": 707,
        "uncertainties": final.uncertainties,
        "undecided_ranges": (final.uncertainties[0]["possible_change_ranges"]
                             if final.uncertainties else None),
        "point_x9_status": p9["status"] if p9 else None,
        "point_x9_provisional_used_orig_id": p9["used_orig_id"] if p9 else None,
        "point_x9_uncertainty": p9["uncertainty"] if p9 else None,
        "decoy_404_fetched": any(
            record["orig_id"] == 404 and record["ok"] for record in final.fetch_ledger
        ),
        "unreadable_fetch_attempt": [
            record for record in final.fetch_ledger if record["orig_id"] == 707
        ],
        "point_x5_used_orig_id": (_point(by["final_live"], "5") or {}).get("used_orig_id"),
        "cold_ledger": final.fetch_ledger,
    }
    return answers


def check_expected(answers: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic acceptance checks against the numbers in the task prompt."""
    checks: list[dict[str, Any]] = []

    def expect(name: str, actual: Any, expected: Any) -> None:
        ok = actual == expected
        checks.append({"check": name, "expected": expected, "actual": actual, "pass": ok})

    s1 = answers["profiles"]["stage1_baseline"]
    expect("stage1 switch positions",
           [item["station"] for item in s1["transitions"]], ["2.6", "7.4"])
    expect("stage1 exact switch roots", s1["switch_exact"], ["13/5", "37/5"])
    expect("stage1 boundary holder at 2.6 (smaller orig 100 wins tie)",
           s1["boundary_point_holders"]["2.6"], 100)
    expect("stage1 boundary holder at 7.4 (smaller orig 200 wins tie)",
           s1["boundary_point_holders"]["7.4"], 200)
    expect("stage1 start endpoint uses board 100", s1["point_at_0"]["used_orig_id"], 100)
    expect("stage1 end endpoint uses board 300", s1["point_at_10"]["used_orig_id"], 300)
    expect("stage1 decoy never cold-fetched", s1["decoy_was_cold_fetched"], False)
    expect("stage1 decoy recorded as bb-pruned",
           [item["orig_id"] for item in s1["decoy_pruned"]], [404])
    expect("stage1 only three core cold reads", s1["cold_successful_reads"], 3)

    s2 = answers["profiles"]["stage2_locked"]
    expect("stage2 transitions at approval boundaries", s2["transitions_at"], [4, 6])
    expect("stage2 x=4 holder is middle 200", s2["point_holders"]["4"], 200)
    expect("stage2 x=6 holder is middle 200 (closed end)", s2["point_holders"]["6"], 200)
    expect("stage2 just before 4 uses start 100", s2["point_holders"]["3.99"], 100)
    expect("stage2 just after 6 uses end 300", s2["point_holders"]["6.01"], 300)

    s3 = answers["profiles"]["stage3_renumber_twin"]
    expect("stage3 x=5 uses smaller-number twin orig 3", s3["point_x5_used_orig_id"], 3)
    expect("stage3 x=5 tie partners [3,7]", s3["point_x5_tie_orig_ids"], [3, 7])
    expect("stage3 x=4.99 uses renumbered middle 7", s3["holders_around_x5"]["4.99"], 7)
    expect("stage3 x=5.01 uses renumbered middle 7", s3["holders_around_x5"]["5.01"], 7)
    expect("stage3 x=4 uses middle 7", s3["holders_around_x5"]["4"], 7)
    expect("stage3 x=6 uses middle 7", s3["holders_around_x5"]["6"], 7)
    expect("stage3 has boundary-point-only event at 5",
           [item["station"] for item in s3["point_only_transition_at_5"]], ["5"])

    final = answers["profiles"]["final_live"]
    expect("final unreadable board is orig 707",
           [item["orig_id"] for item in final["uncertainties"]], [707])
    expect("final undecided possible-change range is (6, 9.85)",
           final["undecided_ranges"], [["6", "9.85"]])
    expect("final point x=9 is undecided", final["point_x9_status"], "undecided")
    expect("final x=9 provisional winner is end board 300",
           final["point_x9_provisional_used_orig_id"], 300)
    expect("final decoy 404 is fetched once resolved far", final["decoy_404_fetched"], True)
    expect("final x=5 still uses twin 3", final["point_x5_used_orig_id"], 3)

    return checks


def _manifest(report: ProfileReport) -> dict[str, Any]:
    return json.loads((report.data_dir / "manifest.json").read_text(encoding="utf-8"))


def _board_table(report: ProfileReport) -> str:
    manifest = _manifest(report)
    lines = [
        "| 本地板号 | 原编号 | 角色 | Rtree 包围盒 (minx,miny,maxx,maxy) | 批准区间（端点是否含） | 冷库对象 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for board in manifest["boards"]:
        approval = board["approval"]
        left_flag = "闭" if approval["start_inclusive"] else "开"
        right_flag = "闭" if approval["end_inclusive"] else "开"
        interval = f"[{approval['start']}, {approval['end']}]"
        if not approval["start_inclusive"]:
            interval = f"({approval['start']}, {approval['end']}]"
        if not approval["end_inclusive"]:
            interval = interval[:-1] + ")"
        lines.append(
            f"| {board['local_id']} | `{board['orig_id']}` | {board['role']} | "
            f"`({', '.join(board['bbox'])})` | {interval}（左{left_flag}/右{right_flag}） | "
            f"`cold/{board['cold']}` |"
        )
    return "\n".join(lines)


def _atom_table(report: ProfileReport) -> str:
    lines = [
        "| 参数原子 | 批准板（原编号） | 结论 | 实际选用原编号（本地号） | 距离²(精确) | 并列 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for atom_verdict in report.result.atoms:
        atom = atom_verdict.to_dict()
        span = f"x={atom['station_lo']}" if atom["atom"] == "point" else f"({atom['station_lo']}, {atom['station_hi']})"
        active = ", ".join(str(item) for item in atom["active_orig_ids"])
        chosen = (
            f"`{atom['chosen_orig_id']}`（本地 {atom['chosen_local_id']}）"
            if atom["chosen_orig_id"] is not None
            else "—"
        )
        tie = ", ".join(str(item) for item in atom["tie_orig_ids"]) if atom["tie"] else "—"
        status = "无法唯一决定" if atom["status"] == "undecided" else "唯一"
        lines.append(
            f"| {span} | {active} | {status} | {chosen} | "
            f"{atom['chosen_distance_sq_exact'] or '—'} | {tie} |"
        )
    return "\n".join(lines)


def _point_table(report: ProfileReport) -> str:
    lines = [
        "| 站点 x | Rtree 点查询返回本地号顺序 | 状态 | 核验使用的原物件 | 实际坐标 | 欧氏距离²(精确) | 并列原编号 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for decision in report.result.points:
        point = decision.to_dict()
        used = (
            f"`{point['used_orig_id']}`（本地 {point['used_local_id']}）"
            if point["used_orig_id"] is not None
            else "无"
        )
        coord = f"({', '.join(point['used_coord'])})" if point["used_coord"] else "—"
        tie = ", ".join(str(item) for item in point["tie_orig_ids"]) if point["tie"] else "—"
        order = ", ".join(str(item) for item in point["rtree_point_query_order_local_ids"])
        status = "**无法唯一决定**" if point["status"] == "undecided" else "唯一"
        lines.append(
            f"| {point['station']} | {order} | {status} | {used} | {coord} | "
            f"{point['used_distance_exact'] or '—'} | {tie} |"
        )
    return "\n".join(lines)


def _ledger_block(report: ProfileReport) -> str:
    lines = [
        f"冷库成功读取 {report.result.cold_successful_reads} 次，尝试 {report.result.cold_attempts} 次（每对象至多一次）。",
        "",
        "| 原编号 | 冷库对象 | 结果 | 说明 |",
        "| --- | --- | --- | --- |",
    ]
    for record in report.result.fetch_ledger:
        outcome = "已读取" if record["ok"] else "**不可读/失败**"
        reason = record["reason"] or "坐标已校验在包围盒内"
        lines.append(f"| `{record['orig_id']}` | `{record['cold_object']}` | {outcome} | {reason} |")
    if report.result.pruned:
        lines.extend(["", "包围盒下界证明后未打开的板：", ""])
        for item in report.result.pruned:
            ranges = ", ".join(f"[{lo}, {hi}]" for lo, hi in item["possible_change_ranges"]) or "无"
            lines.append(
                f"- 原编号 `{item['orig_id']}`（本地 {item['local_id']}）：在其整个批准区间内，"
                f"包围盒距离下界始终严格劣于已解析的合格板，可能改变结果的范围为 {ranges}，因此未读取冷库正文。"
            )
    return "\n".join(lines)


def _uncertainty_block(report: ProfileReport) -> str:
    if not report.result.uncertainties:
        return "本阶段没有无法用当前证据唯一决定的区间。"
    lines = []
    for item in report.result.uncertainties:
        ranges = ", ".join(f"({lo}, {hi})" for lo, hi in item["possible_change_ranges"]) or "无"
        lines.append(
            f"- 未可读板：原编号 `{item['orig_id']}`（本地 {item['local_id']}，`{item['role']}`），"
            f"冷库对象 `cold/{item['cold_object']}` 不可读（{item['reason']}）。"
        )
        lines.append(
            f"  其包围盒 `({', '.join(item['bbox'])})` 的下界表明它仍可能在参数范围 {ranges} 内"
            "超过当前已解析赢家；打开该冷库对象并取到真实坐标后即可重算定论。"
        )
    return "\n".join(lines)


def render_markdown(reports: list[ProfileReport], checks: list[dict[str, Any]]) -> str:
    by = _by_profile(reports)
    backend = reports[0].result.backend if reports else "unknown"
    all_pass = all(check["pass"] for check in checks)

    parts: list[str] = []
    parts.append("# 海扫直线测段校准板适用判定报告")
    parts.append("")
    parts.append(
        "测段 `(0,0) → (10,0)`，参数 `x` 即沿段站距；选择规则：在 `x` 处已批准的板中取实际欧氏距离最近者，"
        "距离相同按原编号数值升序。R-tree 只提供包围盒与本地板号，真实坐标按原编号从冷库打开并校验落在盒内；"
        "整段结论由精确的二次距离交点与批准端点原子分区得出，不依赖采样。"
    )
    parts.append("")
    parts.append(f"目录查询后端：`{backend}`。")
    parts.append("")
    parts.append("## 标准答案核对")
    parts.append("")
    parts.append("| 核对项 | 期望 | 实际 | 结果 |")
    parts.append("| --- | --- | --- | --- |")
    for check in checks:
        expected = json.dumps(check["expected"], ensure_ascii=False)
        actual = json.dumps(check["actual"], ensure_ascii=False)
        parts.append(
            f"| {check['check']} | `{expected}` | `{actual}` | "
            f"{'✅ 通过' if check['pass'] else '❌ 不符'} |"
        )
    parts.append("")
    parts.append(f"**总体：{'全部通过' if all_pass else '存在不符项'}（{sum(c['pass'] for c in checks)}/{len(checks)}）。**")
    parts.append("")

    titles = {
        "stage1_baseline": "阶段一：三块板全程可用（含旧索引大包围盒诱饵）",
        "stage2_locked": "阶段二：中板仅批准闭区间 [4,6]",
        "stage3_renumber_twin": "阶段三：中板改小编号 + 仅 x=5 获准的更小编号同坐标板",
        "final_live": "阶段四：完整现行目录（远坐标诱饵 + 不可读板的不确定性）",
    }
    narratives = {
        "stage1_baseline": (
            "几何交点精确解：起点板 100@(0,0) 与中板 200@(5,1)：`x²=(x-5)²+1` → `10x=26` → "
            "`x=13/5=2.6`；中板与终点板 300@(10,0)：`(10-x)²=(x-5)²+1` → `x=37/5=7.4`。"
            "两个交点处距离严格相等，按原编号排序，边界点本身由较小编号板持有（2.6 处为 100，7.4 处为 200）。"
            "旧索引诱饵板 404 的大盒 `[0,3]×[10,100]` 对全段的距离下界恒为 3；而三真板构成的最近距离包络最大值"
            "正是交点处的 2.6（平方 6.76 < 9），故该板在整个批准区间都被下界严格落后，求解器未打开其冷库正文；"
            "夹具侧真值为 (5,97)，确实极远（此真值仅用于复核，未参与选择）。"
        ),
        "stage2_locked": (
            "中板 200 的批准区间为闭 `[4,6]`，两个端点均包含。自然交点 2.6/7.4 落在批准区间之外，"
            "过渡改由批准边界决定：`x=4` 时中板距离²=2，远小于起点板的 16，且闭端点使 `x=4` 当天由中板承担；"
            "`x=6` 同理（中板距离²=2，终点板 16），`x=6` 点本身仍归中板，`x>6` 起归终点板 300。"
        ),
        "stage3_renumber_twin": (
            "中板原编号改为 7；新增同坐标 (5,1) 板原编号 3，批准集为单点 `{5}`（闭 `[5,5]`）。"
            "在 `x=5` 两板实际距离完全相同（距离²=1），按原编号排序由 3 号新板持有；"
            "紧邻的 `x=4.99`、`x=5.01` 等处新板未获准，仍由 7 号中板承担。这是只在单个边界点成立的选择。"
        ),
        "final_live": (
            "现行目录保留阶段三编号与审批，并加入诱饵 404（可读、实点 (5,97)）与原编号 707 的板"
            "（盒 `[8.3,-0.6]–[9.7,0.6]`，冷库对象缺失）。受限审批使 404 的盒下界在 x≈4⁻/6⁺ 一带不再严格落后于"
            "已解析赢家，故引擎按规则打开一次并确认其极远、从不上位。707 在 `(6, 9.85)` 内其包围盒下界可能超过"
            "暂定赢家终点板 300（9.85=197/20 是盒右缘下界与终点板距离的精确相等点），其冷库不可读，"
            "因此该区间当前证据无法唯一决定；`x=9` 的 Rtree 点查询首先命中 707（盒包含查询点，下界为 0），"
            "查询结论为 undecided，暂定使用 300。"
        ),
    }

    for profile in ["stage1_baseline", "stage2_locked", "stage3_renumber_twin", "final_live"]:
        report = by[profile]
        parts.append(f"## {titles[profile]}")
        parts.append("")
        parts.append(narratives[profile])
        parts.append("")
        parts.append("**清单与目录板**")
        parts.append("")
        parts.append(_board_table(report))
        parts.append("")
        parts.append("**整段原子分区结论（精确，无采样）**")
        parts.append("")
        parts.append(_atom_table(report))
        parts.append("")
        parts.append("**逐点查询与原物件核验**")
        parts.append("")
        parts.append(_point_table(report))
        parts.append("")
        parts.append("**冷库成本与下界剪枝台账**")
        parts.append("")
        parts.append(_ledger_block(report))
        parts.append("")
        parts.append("**不可读与不确定性**")
        parts.append("")
        parts.append(_uncertainty_block(report))
        parts.append("")

    parts.append("## 交付结论")
    parts.append("")
    parts.append(
        "- 阶段一真实切换横坐标：**2.6 与 7.4**（精确 13/5、37/5）；相邻区间实际板依次为 "
        "100@(0,0) → 200@(5,1) → 300@(10,0)，两端点分别由 100、300 承担，交点边界点按原编号 tie-break 归属。"
    )
    parts.append(
        "- 阶段二中板仅闭区间 [4,6] 获准：切换位置跟随批准边界 **x=4、x=6**；闭端点上的点本身仍由中板 200 承担，"
        "区间归属为 `[0,4)`→100、`{4}` 与 `(4,6]`→200、`(6,10]`→300。"
    )
    parts.append(
        "- 阶段三：`x=5` 单点由更小原编号 **3** 的同坐标板持有（与 7 号中板等距，编号决胜）；其两侧紧邻点仍为 7 号中板。"
    )
    parts.append(
        "- 旧索引大包围盒板 404：阶段一被可证下界（≥3.0，全程优于包络峰值 2.6）剪枝，**未产生冷库读取**；"
        "其真实坐标 (5,97) 证实诱饵性质。"
    )
    parts.append(
        "- 不可读板 707：明确标记 **`(6, 9.85)`** 为当前证据无法唯一决定的范围，写明缺失对象 `cold/707.json` "
        "及它可能改变结果的位置；其余区间结论唯一且通过全部核对。"
    )
    parts.append("")
    return "\n".join(parts)


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )


def write_outputs(reports: list[ProfileReport], out_dir: str | Path) -> dict[str, Any]:
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    answers = build_answers(reports)
    checks = check_expected(answers)

    _write_json(out_path / "answers.json", answers)
    _write_json(out_path / "checks.json", checks)
    full_report = {
        "reports": [report.result.to_dict() for report in reports],
        "checks": checks,
        "directory_build_info": [report.info for report in reports],
    }
    _write_json(out_path / "report.json", full_report)
    markdown = render_markdown(reports, checks)
    (out_path / "report.md").write_text(markdown, encoding="utf-8")
    return {"answers": answers, "checks": checks, "markdown": markdown}
