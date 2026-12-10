"""Executable acceptance checks for the specification's worked examples."""

from __future__ import annotations

from dataclasses import dataclass

from . import scenarios as sc
from .area import inspect_point, inspect_window
from .geometry import Rect, make_point
from .route import plan_route


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


def _areas_int(report) -> dict[int, int]:
    return {groups: int(area) for groups, area in report.area_by_groups.items()}


def run_self_checks() -> list[CheckResult]:
    results: list[CheckResult] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        results.append(CheckResult(name, bool(condition), detail))

    # --- Scenario 1: area statistics before revocation ------------------
    ledger, window = sc.s1_ledger(revoked=False)
    report = inspect_window(ledger, window, scenario="s1")
    areas = _areas_int(report)
    check(
        "s1 零/一/两组面积 = 3/5/2",
        areas == sc.EXPECTED_S1_AREAS,
        f"got {areas}",
    )
    bands2 = report.merged_bands(2)
    check(
        "s1 两组带合并为 [6,8)x[0,1)",
        len(bands2) == 1 and bands2[0] == Rect(6, 0, 8, 1),
        f"got {[b.to_json() for b in bands2]}",
    )
    matching2 = report.canonical_matching_for_groups(2)
    check(
        "s1 两组带规范配对 A1-B2 + A2-B1",
        matching2 == sc.EXPECTED_TWO_GROUP_MATCHING,
        f"got {matching2}",
    )
    point9 = inspect_point(ledger, make_point(9, sc.MID_Y), window, scenario="s1-p9")
    check(
        "s1 点查 (9,1/2) 报零组（x=9 仍在窗内）",
        point9.inside_window and point9.groups == 0,
        f"inside={point9.inside_window} groups={point9.groups} "
        f"coverage={point9.coverage}",
    )
    check(
        "s1 Rtree 闭盒候选仍含右开边界外的 B1，精确裁决剔除",
        "B1" in point9.rtree_order_candidates and not point9.coverage["B1"],
        f"rtree={point9.rtree_order_candidates} coverage={point9.coverage}",
    )

    # --- Scenario 1b: local revocation [7,8) ----------------------------
    ledger_r, _ = sc.s1_ledger(revoked=True)
    report_r = inspect_window(ledger_r, window, scenario="s1-revoked")
    areas_r = _areas_int(report_r)
    check(
        "撤销 [7,8) 的 A1-B2 后面积 = 3/6/1",
        areas_r == sc.EXPECTED_S1_REVOKED_AREAS,
        f"got {areas_r}",
    )
    bands2r = report_r.merged_bands(2)
    check(
        "撤销后两组带收缩为 [6,7)",
        len(bands2r) == 1 and bands2r[0] == Rect(6, 0, 7, 1),
        f"got {[b.to_json() for b in bands2r]}",
    )
    p7 = inspect_point(ledger_r, make_point(7, sc.MID_Y), window, "s1-p7")
    check(
        "撤销区间左闭：(7,1/2) 的 A1-B2 已被撤销且只成一组",
        p7.groups == 1 and ("A1", "B2") not in p7.active_edges,
        f"groups={p7.groups} edges={p7.active_edges}",
    )
    p8 = inspect_point(ledger_r, make_point(8, sc.MID_Y), window, "s1-p8")
    check(
        "撤销区间右开且 A1 右开：(8,1/2) 只成一组",
        p8.groups == 1
        and p8.coverage["A1"] is False
        and p8.coverage["A2"] is True
        and p8.coverage["B1"] is True
        and p8.coverage["B2"] is True,
        f"groups={p8.groups} coverage={p8.coverage}",
    )
    point9r = inspect_point(ledger_r, make_point(9, sc.MID_Y), window, "s1r-p9")
    check(
        "撤销台账下 (9,1/2) 仍报零组",
        point9r.groups == 0,
        f"groups={point9r.groups} edges={point9r.active_edges}",
    )

    # --- Route without backup C: must be judged impassable ---------------
    blocked_ledger, rw, blocked_route = sc.route_ledger(with_backup_c=False)
    blocked_plan = plan_route(blocked_ledger, blocked_route, "route-blocked")
    check(
        "无 C 路线判定走不通",
        blocked_plan.status == "blocked",
        f"status={blocked_plan.status}",
    )
    check(
        "无 C 时每个路线原子都能单独配齐两组",
        blocked_plan.diagnosis is not None
        and blocked_plan.diagnosis["all_atoms_have_individual_k_matchings"] is True,
        str(blocked_plan.diagnosis),
    )
    check(
        "无 C 时从 x=7 右开边界起无可继续配对",
        blocked_plan.blocked_atom_index is not None
        and blocked_plan.atoms[blocked_plan.blocked_atom_index].position
        == make_point(7, sc.MID_Y)
        and blocked_plan.dead_suffix
        == [make_point(7, sc.MID_Y), make_point(9, sc.MID_Y)],
        f"blocked={blocked_plan.blocked_atom_index} suffix={blocked_plan.dead_suffix}",
    )

    # --- Route with C: exact three-switch chain at x=4 -------------------
    c_ledger, cw, c_route = sc.route_ledger(with_backup_c=True)
    c_plan = plan_route(c_ledger, c_route, "route-c")
    check(
        "有 C 路线判定可走通且无校验问题",
        c_plan.status == "reachable" and not c_plan.verification_problems,
        f"status={c_plan.status} problems={c_plan.verification_problems}",
    )
    expected = sc.EXPECTED_C_SWITCHES
    actual = [
        (
            switch.position,
            switch.before,
            switch.after,
            switch.replaced_out,
            switch.replaced_in,
        )
        for switch in c_plan.switches
    ]
    check(
        "x=4 连办三笔交接：A1B1→CB1→(CB1,A1B2)→交叉",
        len(c_plan.switches) == 3 and actual == expected,
        "\n".join(f"{i + 1}: {item}" for i, item in enumerate(actual)),
    )
    check(
        "路单末尾为两组交叉 A1-B2 + A2-B1",
        c_plan.final_matching == sc.EXPECTED_TWO_GROUP_MATCHING,
        f"final={c_plan.final_matching}",
    )
    check(
        "每笔交接前后整组配对在实际位置都合法",
        all(s.before_legal and s.after_legal for s in c_plan.switches),
        str([(s.seq, s.before_legal, s.after_legal) for s in c_plan.switches]),
    )

    # --- Half-open right endpoint cannot borrow C ------------------------
    p6 = inspect_point(c_ledger, make_point(6, sc.MID_Y), cw, "route-c-x6")
    p4 = inspect_point(c_ledger, make_point(4, sc.MID_Y), cw, "route-c-x4")
    check(
        "C=[4,6)：x=6 未包含右端，不能借 C 组",
        p6.coverage["C"] is False
        and ("C", "B1") not in p6.active_edges
        and p6.groups == 2,
        f"coverageC={p6.coverage['C']} edges={p6.active_edges} groups={p6.groups}",
    )
    check(
        "C=[4,6)：x=4 左闭，C-B1 可借",
        p4.coverage["C"] is True and ("C", "B1") in p4.active_edges,
        f"coverageC={p4.coverage['C']} edges={p4.active_edges}",
    )

    # --- Route window area statistics: every strip supports two groups ----
    route_report_blocked = inspect_window(
        blocked_ledger, rw, scenario="route-blocked-window"
    )
    route_report_c = inspect_window(c_ledger, cw, scenario="route-c-window")
    check(
        "路线窗（无 C）整块两组面积 = 10：各点都能单独配齐两组",
        _areas_int(route_report_blocked) == {2: 10},
        str(_areas_int(route_report_blocked)),
    )
    check(
        "加入 C 后两组面积统计保持 {2:10}，C 只提供交接桥接",
        _areas_int(route_report_c) == {2: 10},
        str(_areas_int(route_report_c)),
    )

    return results


def all_passed(results: list[CheckResult]) -> bool:
    return all(result.ok for result in results)
