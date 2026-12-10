"""Generate the executable inspection products (JSON + Markdown summary)."""

from __future__ import annotations

from pathlib import Path

from . import scenarios as sc
from .area import describe_pair, inspect_point, inspect_window
from .report import dump_json
from .route import RoutePlan, plan_route


def route_artifact(plan: RoutePlan, ledger) -> dict:
    """Route plan JSON plus the allowed boundaries/intervals of every pair."""
    payload = plan.to_json()
    edges: set[tuple[str, str]] = set()
    edges.update(plan.route.initial_matching)
    if plan.final_matching is not None:
        edges.update(plan.final_matching)
    for switch in plan.switches:
        edges.update(switch.before)
        edges.update(switch.after)
    payload["pair_registry"] = {
        f"{a}|{b}": describe_pair(ledger, (a, b)).to_json() for a, b in sorted(edges)
    }
    return payload


def _fmt_point(point) -> str:
    return f"({point[0]}, {point[1]})"


def render_route_text(plan: RoutePlan, ledger) -> str:
    lines: list[str] = []
    route = plan.route
    lines.append(
        f"路线 {route.name}: "
        + " -> ".join(_fmt_point(v) for v in route.vertices)
        + f"；固定组数 K={route.required_groups}"
    )
    lines.append(
        "起点实有配对: " + ", ".join(f"{a}-{b}" for a, b in route.initial_matching)
    )
    if plan.status == "reachable":
        final_matching = plan.final_matching or ()
        lines.append(
            "结论: 可走通；终点配对 " + ", ".join(f"{a}-{b}" for a, b in final_matching)
        )
        lines.append("可执行交接（同一位置可连办多笔，每笔只换一组）:")
        for switch in plan.switches:
            lines.append(
                f"  #{switch.seq} 位置 {_fmt_point(switch.position)} "
                f"[atom={switch.atom_kind}#{switch.atom_index}]"
            )
            lines.append(
                "      旧整组: " + ", ".join(f"{a}-{b}" for a, b in switch.before)
            )
            lines.append(
                "      新整组: " + ", ".join(f"{a}-{b}" for a, b in switch.after)
            )
            lines.append(
                f"      替换组: {switch.replaced_out[0]}-{switch.replaced_out[1]} "
                f"-> {switch.replaced_in[0]}-{switch.replaced_in[1]}；"
                f"新旧整组在该位置均合法={switch.before_legal and switch.after_legal}"
            )
        if plan.verification_problems:
            lines.append("校验问题: " + "; ".join(plan.verification_problems))
    else:
        lines.append("结论: 走不通（交件应判不可执行）")
        diagnosis = plan.diagnosis or {}
        blocked = plan.blocked_atom_index
        if blocked is not None and blocked < len(plan.atoms):
            atom = plan.atoms[blocked]
            lines.append(
                f"首个无可继续实有配对的原子: #{blocked} ({atom.kind}) "
                f"位置 {_fmt_point(atom.position)}"
            )
        if plan.dead_suffix:
            lines.append(
                "从该范围起沿路线的不可继续后缀: "
                + " -> ".join(_fmt_point(p) for p in plan.dead_suffix)
            )
        lines.append(f"诊断: {diagnosis.get('message', '')}")
        lines.append("各原子合法配对 / 可达配对:")
        reachable_map = dict(plan.reachable_matchings)
        for atom in plan.atoms:
            legal = (
                " | ".join(
                    "{" + ", ".join(f"{a}-{b}" for a, b in m) + "}"
                    for m in atom.legal_matchings
                )
                or "∅"
            )
            reachable = (
                " | ".join(
                    "{" + ", ".join(f"{a}-{b}" for a, b in m) + "}"
                    for m in reachable_map.get(atom.index, ())
                )
                or "∅"
            )
            lines.append(
                f"  #{atom.index} {atom.kind:8s} @{_fmt_point(atom.position)} "
                f"legal=[{legal}] reachable=[{reachable}]"
            )
    return "\n".join(lines)


def render_area_text(title: str, report) -> str:
    window = report.window
    lines = [
        title,
        f"窗 [x0,x1) x [y0,y1) = [{window.x0},{window.x1}) x [{window.y0},{window.y1})",
        "按最多独立组数统计面积（精确分数）:",
    ]
    for groups in sorted(report.area_by_groups):
        area = report.area_by_groups[groups]
        lines.append(f"  {groups} 组: {area}  (小数 {float(area):.6f})")
    for groups in sorted(report.area_by_groups):
        bands = report.merged_bands(groups)
        if bands:
            rendered = "; ".join(f"[{b.x0},{b.x1})x[{b.y0},{b.y1})" for b in bands)
            matching = report.canonical_matching_for_groups(groups)
            match_text = (
                "；规范配对 " + ", ".join(f"{a}-{b}" for a, b in matching)
                if matching
                else ""
            )
            lines.append(f"  {groups} 组合并带: {rendered}{match_text}")
    lines.append(f"Rtree 条目: {report.catalog_stats}")
    return "\n".join(lines)


def run_demo(outdir: str | Path = "inspection_reports") -> list[Path]:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    s1, window = sc.s1_ledger(revoked=False)
    s1_report = inspect_window(s1, window, scenario="s1")
    written.append(dump_json(s1_report.to_json(), out / "s1_areas.json"))
    s1_p9 = inspect_point(s1, sc.make_point(9, sc.MID_Y), window, "s1_point_x9")
    written.append(dump_json(s1_p9.to_json(), out / "s1_point_x9.json"))

    s1r, _ = sc.s1_ledger(revoked=True)
    s1r_report = inspect_window(s1r, window, scenario="s1-revoked")
    written.append(dump_json(s1r_report.to_json(), out / "s1_revoked_areas.json"))
    s1r_p9 = inspect_point(
        s1r, sc.make_point(9, sc.MID_Y), window, "s1-revoked-point-x9"
    )
    written.append(dump_json(s1r_p9.to_json(), out / "s1_revoked_point_x9.json"))

    blocked_ledger, rw, blocked_route = sc.route_ledger(with_backup_c=False)
    blocked_plan = plan_route(blocked_ledger, blocked_route, "route-blocked")
    written.append(
        dump_json(
            route_artifact(blocked_plan, blocked_ledger), out / "route_blocked.json"
        )
    )

    c_ledger, cw, c_route = sc.route_ledger(with_backup_c=True)
    c_plan = plan_route(c_ledger, c_route, "route-c")
    written.append(
        dump_json(route_artifact(c_plan, c_ledger), out / "route_c_handover.json")
    )
    c_x6 = inspect_point(c_ledger, sc.make_point(6, sc.MID_Y), cw, "route-c-point-x6")
    written.append(dump_json(c_x6.to_json(), out / "route_c_point_x6_boundary.json"))
    c_x4 = inspect_point(c_ledger, sc.make_point(4, sc.MID_Y), cw, "route-c-point-x4")
    written.append(dump_json(c_x4.to_json(), out / "route_c_point_x4_boundary.json"))

    summary_parts = [
        "# 巡检复核产物摘要",
        "",
        "## 场景一：矩形测区面积分组",
        "",
        "### 原始许可（A1-B1/A1-B2/A2-B1）",
        "```",
        render_area_text("S1", s1_report),
        "```",
        "",
        "点查 (9, 1/2)："
        f"inside={s1_p9.inside_window}, groups={s1_p9.groups}, "
        f"rtree 原始候选={s1_p9.rtree_order_candidates}",
        "",
        "### 仅在 [7,8)x[0,1) 撤销 A1-B2",
        "```",
        render_area_text("S1-revoked", s1r_report),
        "```",
        "",
        f"撤销后台账点查 (9, 1/2)：groups={s1r_p9.groups}",
        "",
        "## 场景二：y=1/2 路线交接（x:0 -> 9）",
        "",
        "### 无备单 C：应判走不通",
        "```",
        render_route_text(blocked_plan, blocked_ledger),
        "```",
        "",
        "### 加入施工备单 C=[4,6)（C-B1 仅 [4,6)）",
        "```",
        render_route_text(c_plan, c_ledger),
        "```",
        "",
        "## 产物文件",
        "",
        *[f"- `{path.name}`" for path in written],
        "",
    ]
    summary_path = out / "summary.md"
    summary_path.write_text("\n".join(summary_parts), encoding="utf-8")
    written.append(summary_path)
    return written
