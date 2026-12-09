"""End-to-end demonstration of the GSB1109-PERSONAL-62384 scenario.

Runs the full ticket story against real generated DTBs and writes every
required offline artifact under the work directory:

* itemized work-order listings (md/json/csv),
* the two-ticket phandle-17 conflict report with real origins,
* single-branch transfers (each preserves 17; shared clock stays shared),
* the unlocked same-number receive collision and its countersign resolution,
* the simultaneous two-provider transfer after a local countersign,
* independent verification reports, sign/reopen/re-sign lifecycle,
* the unrelated-branch growth locality probe.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .case import CaseStore
from .fixtures import build_scenario
from .locality import growth_probe
from .model import Countersign, load_orders, load_package, now_iso, write_json
from .planner import PlanNotReady, compute_local_closure, plan_package
from .report import (
    write_conflict_report,
    write_order_listing,
    write_traceability,
)
from .transfer import materialize
from .verify import verify_product, write_verification_markdown


def _countersign_b(order_b_item_ids: list[str]) -> Countersign:
    return Countersign(
        countersign_id="CS-B-1",
        ticket_id="TICKET-B",
        scope_item_ids=list(order_b_item_ids),
        add_allowed_phandles=[18],
        signer="local-counter-signer",
        signed_at=now_iso(),
        reason=(
            "两份独立批准票同时要求 phandle 17；真实源节点 DTB-A:"
            "/soc/clock-a@3000 与 DTB-B:/other/clock-b@2000 不同，"
            "不能共用 17。本补签仅授权 BR-B 的 WO-B 条目使用批准扩展编号 18，"
            "BR-A 继续保 17。"
        ),
    )


def _countersign_a_collision(order_a_item_ids: list[str]) -> Countersign:
    return Countersign(
        countersign_id="CS-A-1",
        ticket_id="TICKET-A",
        scope_item_ids=list(order_a_item_ids),
        add_allowed_phandles=[19],
        signer="local-counter-signer",
        signed_at=now_iso(),
        reason=(
            "接收树未锁节点 /legacy/clock-old@600 已占用 phandle 17；"
            "本批准原仅允许 17，局部补签仅对 WO-A 真实牵连条目追加编号 19，"
            "不得改写既有未锁节点或授权外位置。"
        ),
    )


def _write_verification(package: Any, out_dir: Path) -> dict[str, Any]:
    report = verify_product(package, out_dir)
    write_verification_markdown(report, out_dir)
    return report


def run_demo(workdir: str | Path) -> dict[str, Any]:
    root = Path(workdir)
    root.mkdir(parents=True, exist_ok=True)
    paths = build_scenario(root, unrelated_nodes=12)
    evidence: dict[str, Any] = {"artifacts": {}}

    reports_dir = root / "reports"
    pkg_main = load_package(paths.package_main)
    main_orders = load_orders(pkg_main)
    listings = write_order_listing(main_orders, reports_dir)
    evidence["artifacts"]["order_listing"] = {
        key: str(value) for key, value in listings.items()
    }

    plan_conflict = plan_package(pkg_main)
    conflict_dir = root / "out-conflict"
    write_json(conflict_dir / "plan.json", plan_conflict)
    conflict_report = write_conflict_report(plan_conflict, conflict_dir)
    evidence["conflict_plan"] = {
        "status": plan_conflict["status"],
        "conflict_ids": [item["conflict_id"] for item in plan_conflict["conflicts"]],
        "side_identities": [
            side["provider_identity"]
            for conflict in plan_conflict["conflicts"]
            for side in conflict["sides"]
        ],
        "report": str(conflict_report),
    }
    assert plan_conflict["status"] == "conflict", plan_conflict["status"]
    assert len(plan_conflict["conflicts"]) == 1
    conflict = plan_conflict["conflicts"][0]
    assert conflict["requested_phandle"] == 17
    assert [side["provider_identity"] for side in conflict["sides"]] == [
        "DTB-A:/soc/clock-a@3000",
        "DTB-B:/other/clock-b@2000",
    ]
    assert {side["ticket"]["ticket_id"] for side in conflict["sides"]} == {
        "TICKET-A", "TICKET-B",
    }

    solo_results: dict[str, Any] = {}
    for label, package_dir, out_name, expected_number, expected_provider in [
        ("A", paths.package_solo_a, "out-solo-a", 17,
         "DTB-A:/soc/clock-a@3000"),
        ("B", paths.package_solo_b, "out-solo-b", 17,
         "DTB-B:/other/clock-b@2000"),
    ]:
        package = load_package(package_dir)
        plan = plan_package(package)
        assert plan["status"] == "ready", (label, plan["status"], plan["issues"])
        out_dir = root / out_name
        result = materialize(package, plan, out_dir)
        verification = _write_verification(package, out_dir)
        trace = write_traceability(plan, out_dir)
        solo_results[label] = {
            "assigned": [
                {"identity": item["provider_identity"],
                 "phandle": item["assigned_phandle"],
                 "items": len(item["item_ids"])}
                for item in plan["assignments"]
            ],
            "verification_ok": verification["ok"],
            "dtb": str(result["dtb_path"]),
            "traceability": str(trace),
        }
        assert verification["ok"], json.dumps(verification["checks"], ensure_ascii=False)
        assignment = plan["assignments"][0]
        assert assignment["assigned_phandle"] == expected_number
        assert assignment["provider_identity"] == expected_provider
    shared_a = solo_results["A"]["assigned"][0]
    assert shared_a["items"] == 4, shared_a
    evidence["solo_transfers"] = solo_results

    pkg_collision = load_package(paths.package_collision)
    plan_blocked = plan_package(pkg_collision)
    blocked_dir = root / "out-collision-blocked"
    write_json(blocked_dir / "plan.json", plan_blocked)
    write_conflict_report(plan_blocked, blocked_dir, stem="blocker-report")
    evidence["collision_blocked"] = {
        "status": plan_blocked["status"],
        "blocker_kinds": [item["kind"] for item in plan_blocked["blockers"]],
        "occupant": (plan_blocked["blockers"][0].get("occupant")
                     if plan_blocked["blockers"] else None),
    }
    assert plan_blocked["status"] == "blocked"
    blocker = plan_blocked["blockers"][0]
    assert blocker["kind"] == "number_occupied"
    assert blocker["occupant"]["receive_path"] == "/legacy/clock-old@600"
    assert blocker["occupant"]["phandle"] == 17
    assert blocker["occupant"]["locked"] is False
    refused = False
    try:
        materialize(pkg_collision, plan_blocked, blocked_dir / "would-be-product")
    except PlanNotReady:
        refused = True
    assert refused, "blocked plan must not materialize a product"

    collision_order = load_orders(pkg_collision)[0]
    cs_a = _countersign_a_collision([item.item_id for item in collision_order.items])
    cs_a_path = paths.package_collision / "countersigns" / f"{cs_a.countersign_id}.json"
    write_json(cs_a_path, cs_a.to_dict())
    closure_a = compute_local_closure(pkg_collision, cs_a)
    collision_out = root / "out-collision"
    write_json(collision_out / "local-closure.json", closure_a)
    pkg_collision_resolved = load_package(paths.package_collision)
    plan_collision_resolved = plan_package(pkg_collision_resolved)
    assert plan_collision_resolved["status"] == "ready", plan_collision_resolved
    collision_result = materialize(
        pkg_collision_resolved, plan_collision_resolved, collision_out
    )
    collision_verification = _write_verification(
        pkg_collision_resolved, collision_out
    )
    write_traceability(plan_collision_resolved, collision_out)
    evidence["collision_resolved"] = {
        "assigned": [
            {"identity": item["provider_identity"],
             "phandle": item["assigned_phandle"],
             "kind": item["assignment_kind"],
             "countersign": item["countersign_ids"]}
            for item in plan_collision_resolved["assignments"]
        ],
        "closure_affected_branches": closure_a["affected_valid_branch_ids"],
        "verification_ok": collision_verification["ok"],
        "dtb": str(collision_result["dtb_path"]),
    }
    assert collision_verification["ok"], json.dumps(
        collision_verification["checks"], ensure_ascii=False)
    assert plan_collision_resolved["assignments"][0]["assigned_phandle"] == 19

    main_order_b = next(order for order in main_orders if order.work_order_id == "WO-B")
    cs_b = _countersign_b([item.item_id for item in main_order_b.items])
    cs_b_path = paths.package_main / "countersigns" / f"{cs_b.countersign_id}.json"
    write_json(cs_b_path, cs_b.to_dict())
    closure_b = compute_local_closure(pkg_main, cs_b)
    main_out = root / "out-main"
    write_json(main_out / "local-closure.json", closure_b)

    pkg_main_reloaded = load_package(paths.package_main)
    plan_resolved = plan_package(pkg_main_reloaded)
    assert plan_resolved["status"] == "ready", json.dumps(
        {"status": plan_resolved["status"], "issues": plan_resolved["issues"],
         "blockers": plan_resolved["blockers"]}, ensure_ascii=False)
    main_result = materialize(pkg_main_reloaded, plan_resolved, main_out)
    main_verification = _write_verification(pkg_main_reloaded, main_out)
    trace_path = write_traceability(plan_resolved, main_out)
    write_conflict_report(plan_resolved, main_out, stem="conflict-report-resolved")
    evidence["main_simultaneous"] = {
        "status": plan_resolved["status"],
        "assignments": [
            {"identity": item["provider_identity"],
             "phandle": item["assigned_phandle"],
             "kind": item["assignment_kind"],
             "ticket_ids": item["ticket_ids"],
             "countersign_ids": item["countersign_ids"]}
            for item in plan_resolved["assignments"]
        ],
        "conflicts_recorded_resolved": [
            {"id": item["conflict_id"], "resolved": item["resolved"]}
            for item in plan_resolved["conflicts"]
        ],
        "closure_b": {
            "affected_branches": closure_b["affected_valid_branch_ids"],
            "shared_expansion": closure_b["shared_clock_expansion_item_ids"],
            "access": closure_b["access"]["child_inspections"],
        },
        "verification_ok": main_verification["ok"],
        "dtb": str(main_result["dtb_path"]),
        "manifest": str(main_result["manifest_path"]),
        "traceability": str(trace_path),
    }
    assert main_verification["ok"], json.dumps(
        main_verification["checks"], ensure_ascii=False)
    assigned_numbers = {item["provider_identity"]: item["assigned_phandle"]
                       for item in plan_resolved["assignments"]}
    assert assigned_numbers == {
        "DTB-A:/soc/clock-a@3000": 17,
        "DTB-B:/other/clock-b@2000": 18,
    }, assigned_numbers

    store = CaseStore(main_out, case_id=pkg_main_reloaded.case_id)
    product_p1 = store.register_produced(main_result["manifest_path"])
    signed_p1 = store.sign(signer="clock-approval-board")
    reopen_event = store.reopen(
        reason="已签成品重开：复核 CS-B-1 局部补签的真实牵连范围并重新出件",
        actor="reviewer",
    )
    second_result = materialize(pkg_main_reloaded, plan_resolved, main_out)
    product_p2 = store.register_produced(second_result["manifest_path"])
    signed_p2 = store.sign(signer="clock-approval-board")
    case_state = store.load()
    evidence["sign_lifecycle"] = {
        "p1": {"product_id": product_p1["product_id"], "seal": signed_p1["seal"]["digest"]},
        "reopen_seq": reopen_event["seq"],
        "p2": {"product_id": product_p2["product_id"], "seal": signed_p2["seal"]["digest"]},
        "state": case_state["state"],
        "event_types": [event["type"] for event in case_state["events"]],
        "archived_products": [
            str((main_out / "products" / product["product_id"]).relative_to(root))
            for product in case_state["products"]
        ],
    }
    assert case_state["state"] == "signed"
    assert "product_reopened" in evidence["sign_lifecycle"]["event_types"]

    locality = growth_probe(root / "locality-probe")
    write_json(root / "locality-evidence.json", locality)
    evidence["locality"] = {
        "independent": locality["access_independent_of_unrelated_growth"],
        "runs": [
            {"unrelated": run["unrelated_node_count"],
             "child_inspections": run["child_inspections"],
             "entered_paths": run["entered_path_count"],
             "touched_unrelated": run["touched_unrelated_paths"]}
            for run in locality["runs"]
        ],
    }
    assert locality["access_independent_of_unrelated_growth"]

    summary_md = _render_demo_summary(evidence)
    summary_path = root / "DEMO_SUMMARY.md"
    summary_path.write_text(summary_md, encoding="utf-8")
    evidence["summary_path"] = str(summary_path)
    write_json(root / "demo-evidence.json", evidence)
    return evidence


def _render_demo_summary(evidence: dict[str, Any]) -> str:
    lines = [
        "# GSB1109-PERSONAL-62384 保号时钟移交 · 离线演示结果",
        "",
        "## 场景矩阵",
        "",
        "| 场景 | 结果 | 关键事实 |",
        "| --- | --- | --- |",
        f"| 双票同时保 17（未补签） | `{evidence['conflict_plan']['status']}` | "
        f"冲突 {evidence['conflict_plan']['conflict_ids']}；两侧 "
        f"{evidence['conflict_plan']['side_identities']} |",
    ]
    for label, result in evidence["solo_transfers"].items():
        assignment = result["assigned"][0]
        lines.append(
            f"| 单分支 {label} 单独移交 | verification="
            f"{'PASS' if result['verification_ok'] else 'FAIL'} | "
            f"{assignment['identity']} → phandle {assignment['phandle']}；"
            f"共享引用条目数 {assignment['items']} |"
        )
    blocked = evidence["collision_blocked"]
    occupant = blocked["occupant"] or {}
    lines.append(
        f"| 接收树已有未锁同号 17 | `{blocked['status']}` | 占用节点 "
        f"`{occupant.get('receive_path')}` locked={occupant.get('locked')}；"
        "阻断出件 |"
    )
    resolved = evidence["collision_resolved"]
    lines.append(
        f"| 同号冲突 + 局部补签 CS-A-1 | verification="
        f"{'PASS' if resolved['verification_ok'] else 'FAIL'} | "
        f"批准内替代编号 → {resolved['assigned'][0]['phandle']}；"
        f"影响分支 {resolved['closure_affected_branches']} |"
    )
    main = evidence["main_simultaneous"]
    main_assign = "；".join(
        f"{item['identity'].split(':')[1]}→{item['phandle']}"
        f"({item['kind']},{item['countersign_ids'] or '原票'})"
        for item in main["assignments"]
    )
    lines.append(
        f"| 双分支同时移交 + CS-B-1 | verification="
        f"{'PASS' if main['verification_ok'] else 'FAIL'} | {main_assign} |"
    )
    lifecycle = evidence["sign_lifecycle"]
    lines.append(
        f"| 签/重开/再签 | state=`{lifecycle['state']}` | 事件 "
        f"{lifecycle['event_types']}；归档 {lifecycle['archived_products']} |"
    )
    locality = evidence["locality"]
    lines.append(
        f"| 无关树枝增长访问量 | independent="
        f"{locality['independent']} | "
        + "；".join(
            f"N={run['unrelated']}:child_inspect={run['child_inspections']},"
            f"entered={run['entered_paths']},unrelated_touched={len(run['touched_unrelated'])}"
            for run in locality["runs"]
        )
        + " |"
    )
    lines.append("")
    lines.append("## 产物索引")
    lines.append("")
    lines.append(f"- 工单逐条清单：`{evidence['artifacts']['order_listing']['markdown']}`")
    lines.append(f"- 保号冲突报告：`{evidence['conflict_plan']['report']}`")
    lines.append(f"- 主成品 DTB/manifest/核验：`{evidence['main_simultaneous']['dtb']}`、"
                 f"`{evidence['main_simultaneous']['manifest']}`、"
                 "`out-main/VERIFICATION.md`")
    lines.append("- 双向回查表：`out-main/traceability.md`")
    lines.append("- 局部补签闭包：`out-main/local-closure.json`、"
                 "`out-collision/local-closure.json`")
    lines.append("- 访问局部性证据：`locality-evidence.json`")
    lines.append("")
    return "\n".join(lines) + "\n"
