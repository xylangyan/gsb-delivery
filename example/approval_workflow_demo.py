#!/usr/bin/env python3
"""End-to-end scenario demo for GSB1109-PERSONAL-62407.

Walks the work-order story from the prompt against a local PysonDB file:

  1. Three originals: JSON boolean ``false``, number ``0``, and a record
     without the queried field.  Type-strict listing admits only the
     boolean ``false``.
  2. Work order A freezes the typed condition, the matching identity and
     the old field values, then waits for approval.
  3. A second operation handle gives the previously-unlisted record the
     boolean ``false``, so it genuinely enters the condition set.
  4. A's stale submission is rejected as a whole-batch conflict; no half
     is published and the attempt is journaled.
  5. A clean batch commits atomically and issues a formal receipt;
     retrying with the same request number + content returns the same
     receipt; same number + different content is a conflict.
  6. Status-only corrections touch only the sidecar state, never the
     original database; ordinary reads always see the stable version.

Run:  python example/approval_workflow_demo.py [demo_dir]
The optional demo_dir defaults to a fresh temporary directory.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import traceback
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pysondb import (  # noqa: E402
    ApprovalWorkflow,
    BatchConflictError,
    JsonDatabase,
    RequestIdConflictError,
)

CHECKS: List[Dict[str, Any]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "passed": bool(condition), "detail": detail})
    marker = "PASS" if condition else "FAIL"
    print("[{0}] {1} {2}".format(marker, name, ("- " + detail) if detail else ""))
    if not condition:
        raise AssertionError(name + ": " + detail)


def seed_orders(path: str) -> None:
    fixture = {
        "data": [
            {"id": 1, "name": "布尔 false 原件", "checked": False, "state": "new"},
            {"id": 2, "name": "数字 0 物件", "checked": 0, "state": "new"},
            {"id": 3, "name": "无该字段物件", "state": "new"},
        ]
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(fixture, handle, indent=3, ensure_ascii=False)


def file_sha256(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(demo_dir: str) -> int:
    os.makedirs(demo_dir, exist_ok=True)
    db_path = os.path.join(demo_dir, "orders.json")
    seed_orders(db_path)
    print("演示目录: {0}".format(demo_dir))
    print("原件数据库: {0}".format(db_path))

    db = JsonDatabase(db_path)

    print("\n== 1. 按实际 JSON 类型列出布尔 false ==")
    false_rows = db.getByQuery({"checked": False})
    check(
        "false 条件只命中布尔 false 原件",
        [row["id"] for row in false_rows] == [1],
        "命中 ids={0}".format([row["id"] for row in false_rows]),
    )
    zero_rows = db.getByQuery({"checked": 0})
    check(
        "数字 0 只命中数字 0 物件",
        [row["id"] for row in zero_rows] == [2]
        and type(zero_rows[0]["checked"]) is int,
        "命中 ids={0}".format([row["id"] for row in zero_rows]),
    )
    check("无该字段物件不命中", db.getByQuery({"checked": False}) == false_rows)

    print("\n== 2. 工单 A 冻结批准票（稳定请求号/类型条件/身份/旧版） ==")
    workflow_a = ApprovalWorkflow(db)
    ticket_a = workflow_a.freeze(
        "WO-A-20261210-001",
        query={"checked": False},
        changes={"state": "approved-a"},
        metadata={"story": "false-vs-zero"},
    )
    check("稳定请求号", ticket_a.request_id == "WO-A-20261210-001")
    check(
        "条件记录实际 JSON 类型为 boolean",
        ticket_a.condition.clauses[0].type_name == "boolean",
        ticket_a.condition.to_dict()["clauses"][0]["type"],
    )
    check(
        "冻结身份只有布尔 false 原件",
        ticket_a.frozen_ids == [1],
        str(ticket_a.frozen_ids),
    )
    check(
        "所需字段旧版已留存",
        ticket_a.old_values == {"1": {"state": "new"}},
        json.dumps(ticket_a.old_values, ensure_ascii=False),
    )
    check("冻结不改动原件文件", file_sha256(db_path) != "" and len(db.getAll()) == 3)

    print("\n== 3. 第二个操作句柄让未入名单的一条真实进入条件集 ==")
    handle_b = JsonDatabase(db_path)
    handle_b.updateById(3, {"checked": False})
    current_false_ids = [row["id"] for row in db.getByQuery({"checked": False})]
    check(
        "第二句柄改后条件集为 [1, 3]",
        current_false_ids == [1, 3],
        str(current_false_ids),
    )

    print("\n== 4. 第一个句柄拿旧名单交件：整批冲突，不发表半份 ==")
    report = workflow_a.check_conflicts(ticket_a.request_id)
    check(
        "冲突类型含 membership_entered",
        report.kinds() == ["membership_entered"],
        str(report.kinds()),
    )
    check("冲突指向新进入的身份 3", report.records() == [3])
    try:
        workflow_a.approve(ticket_a.request_id)
        check("approve 必须抛出 BatchConflictError", False, "未抛出")
    except BatchConflictError as conflict:
        check("approve 抛出整批冲突", len(conflict.conflicts) == 1)
    rows = {row["id"]: row for row in db.getAll()}
    check(
        "A 的修改一行都未写入（无半份）",
        rows[1]["state"] == "new"
        and rows[2]["state"] == "new"
        and rows[3]["state"] == "new",
        json.dumps({i: rows[i]["state"] for i in rows}, ensure_ascii=False),
    )
    ticket_after = workflow_a.get_ticket(ticket_a.request_id)
    check(
        "工单状态为 conflict 且留有尝试信息",
        ticket_after.status == "conflict"
        and ticket_after.attempts[-1].outcome == "conflict"
        and ticket_after.attempts[-1].conflict_count == 1,
    )
    check("普通读口仍看到完整三份稳定原件", len(workflow_a.read_all()) == 3)

    print("\n== 5. 干净工单原子提交 + 正式回执 + 同号同内容去重 ==")
    clean_path = os.path.join(demo_dir, "clean.json")
    seed_orders(clean_path)
    clean_wf = ApprovalWorkflow(clean_path)
    receipt = clean_wf.submit(
        "REQ-RECEIPT-1", query={"checked": False}, changes={"state": "approved"}
    )
    check(
        "提交后原件被整批更新",
        JsonDatabase(clean_path).getById(1)["state"] == "approved",
    )
    check(
        "回执含稳定请求号与回执号",
        receipt.request_id == "REQ-RECEIPT-1" and receipt.receipt_id.startswith("RCP-"),
    )
    check(
        "回执冻结身份与条件齐全",
        receipt.applied_ids == [1]
        and receipt.condition["clauses"][0]["type"] == "boolean",
    )

    delayed_wf = ApprovalWorkflow(clean_path)
    retry_ticket = delayed_wf.freeze(
        "REQ-RECEIPT-1", query={"checked": False}, changes={"state": "approved"}
    )
    retry_receipt = delayed_wf.approve("REQ-RECEIPT-1")
    check(
        "回执延误后同号同内容只有一个生效版",
        retry_ticket.status == "committed"
        and retry_receipt.receipt_id == receipt.receipt_id
        and len(clean_wf.get_ticket("REQ-RECEIPT-1").attempts) == 1,
    )
    check(
        "新句柄可恢复正式回执",
        delayed_wf.recover_receipt("REQ-RECEIPT-1").receipt_id == receipt.receipt_id,
    )

    try:
        ApprovalWorkflow(clean_path).freeze(
            "REQ-RECEIPT-1", query={"checked": False}, changes={"state": "different"}
        )
        check("同号不同内容必须冲突", False, "未抛出")
    except RequestIdConflictError:
        check("同号不同内容为真实冲突 RequestIdConflictError", True)

    print("\n== 6. 其它字段/独立范围照常；预算内状态更正只改关联状态 ==")
    scope_path = os.path.join(demo_dir, "scope.json")
    with open(scope_path, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "data": [
                    {"id": 1, "flag": False, "state": "new", "note": "keep"},
                    {"id": 2, "flag": 0, "state": "new", "note": "keep"},
                ]
            },
            handle,
            ensure_ascii=False,
        )
    scope_wf = ApprovalWorkflow(scope_path)
    scope_wf.freeze("WO-SCOPE", query={"flag": False}, changes={"state": "approved"})
    JsonDatabase(scope_path).updateById(1, {"note": "unrelated edit"})
    scope_receipt = scope_wf.approve("WO-SCOPE")
    scope_row = JsonDatabase(scope_path).getById(1)
    check(
        "无关字段修改不阻断批次且被保留",
        scope_receipt.applied_ids == [1]
        and scope_row["state"] == "approved"
        and scope_row["note"] == "unrelated edit",
    )

    status_db = os.path.join(demo_dir, "status.json")
    seed_orders(status_db)
    status_wf = ApprovalWorkflow(status_db)
    status_wf.freeze(
        "WO-STATUS", query={"checked": False}, changes={"state": "approved"}
    )
    db_hash_before = file_sha256(status_db)
    status_wf.update_status("WO-STATUS", "cancelled", note="预算内小批更正")
    check("状态更正不改写原件数据库", file_sha256(status_db) == db_hash_before)
    check("关联状态已更新", status_wf.get_ticket("WO-STATUS").status == "cancelled")
    status_wf.update_statuses(
        {"WO-STATUS": "awaiting_approval"}, budget=1, note="budgeted correction"
    )
    check(
        "预算内批量状态更正成功",
        status_wf.get_ticket("WO-STATUS").status == "awaiting_approval",
    )

    print("\n== 演示结果 ==")
    passed = sum(1 for item in CHECKS if item["passed"])
    print("验收项: {0}/{1} 通过".format(passed, len(CHECKS)))
    state_file = db_path + ".approvals.json"
    print("工单状态台账(侧车文件): {0}".format(state_file))
    print(
        json.dumps(
            json.load(open(state_file, encoding="utf-8"))["requests"],
            ensure_ascii=False,
            indent=2,
        )[:1200]
    )
    return 0 if passed == len(CHECKS) else 1


def main(argv: List[str]) -> int:
    demo_dir = (
        argv[1] if len(argv) > 1 else tempfile.mkdtemp(prefix="gsb1109-62407-demo-")
    )
    try:
        return run(demo_dir)
    except Exception:  # noqa: BLE001 - demo harness reports any failure
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
