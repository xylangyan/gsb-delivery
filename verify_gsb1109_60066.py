#!/usr/bin/env python3
"""GSB1109-PERSONAL-60066 — 更正单保留原件提交方式的端到端核验脚本。

本脚本按任务书复现完整场景，并把证据写入 ``gsb1109_60066_output/``：

1. 初始入仓账三条逻辑记录：``X qty=4`` / ``Y qty=待核``（坏件，备注含引号内
   真实换行）/ ``X qty=4``。
2. 两张更正单从同一个原账版本领取第三条 X：一张把 qty 改 7，另一张只改经签
   过的备注；中间经同一更正入口提交一份把相同 X 插到最前面的插入更正。
3. 变体：备注单额外把 ``qty=4`` 签为生效条件，在 qty 已被第一张单改成 7 后
   必须整单退回、不落一半。
4. 提交会话在成功前/成功后各中断一次；原单重发只能产生 0 或 1 次实际变化，
   回执指出原位置与新位置。
5. 失效单与未发布全单（批量冲突）后，仍可用 Redbird ``errors_query=discard``
   与普通 ``csv.reader`` 读取上一次完整账本。

运行：``.venv/bin/python verify_gsb1109_60066.py``
"""

from __future__ import annotations

import csv
import hashlib
import json
import shutil
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel

from redbird.repos import (
    CSVFileRepo,
    CorrectionConflict,
    CorrectionNotFound,
    CorrectionOrder,
    SessionInterrupted,
)
from redbird.repos.corrections import FAULT_POST_COMMIT, FAULT_PRE_REPLACE
from redbird.exc import DataToItemError

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "gsb1109_60066_output"

FIELDNAMES = ["item", "qty", "remark"]
REMARK_Y = "Y 的备注第一行\nY 的备注第二行（引号内真实换行保留）"
REMARK_TARGET_OLD = "原第三条 X 的备注"
REMARK_TARGET_NEW = "第三条 X：备注经签字更正（两位写手合并保留）"
REMARK_INSERT = "新插到最前面的相同 X（应始终保持 qty=4）"

report: Dict[str, Any] = {"checks": [], "sections": {}}
human_lines: List[str] = []


def emit(text: str = "") -> None:
    print(text)
    human_lines.append(text)


def check(name: str, passed: bool, detail: Any = "") -> bool:
    report["checks"].append({"name": name, "passed": bool(passed), "detail": str(detail)})
    emit(f"  [{'PASS' if passed else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not passed:
        raise AssertionError(f"核验失败: {name} ({detail})")
    return True


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_initial_ledger(path: Path) -> None:
    rows = [
        {"item": "X", "qty": "4", "remark": "最前旧 X（原第一条）的备注"},
        {"item": "Y", "qty": "待核", "remark": REMARK_Y},
        {"item": "X", "qty": "4", "remark": REMARK_TARGET_OLD},
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def plain_csv_read(path: Path) -> Tuple[List[str], List[Dict[str, str]], List[List[str]]]:
    """Read with the ordinary stdlib CSV reader; logical records count newlines."""
    with open(path, "r", encoding="utf-8", newline="") as handle:
        all_rows = list(csv.reader(handle))
    header = all_rows[0]
    records = [dict(zip(header, row)) for row in all_rows[1:]]
    return header, records, all_rows


class LedgerRow(BaseModel):
    item: str
    qty: int
    remark: Optional[str] = None


def redbird_discard_read(path: Path) -> List[LedgerRow]:
    repo = CSVFileRepo(filename=path, model=LedgerRow, errors_query="discard")
    return repo.filter_by().all()


def fault_at(point: str):
    """Build a fault hook that raises SessionInterrupted at one commit point."""

    def hook(stage: str, context: dict) -> None:
        if stage == point:
            raise SessionInterrupted(
                f"模拟提交会话在 {stage} 中断（order={context.get('order_ids')}）"
            )

    return hook


def receipt_dict(receipt) -> dict:
    return receipt.dict()


def section_header(title: str) -> None:
    emit()
    emit("=" * 78)
    emit(title)
    emit("=" * 78)


def main() -> int:
    if OUTPUT_DIR.exists():
        shutil.rmtree(OUTPUT_DIR)
    OUTPUT_DIR.mkdir(parents=True)

    # ------------------------------------------------------------------ 0
    section_header("0. 复现原缺陷：discard 查询能跳过坏件，旧更新仍在写盘前转换全部记录")
    legacy_dir = OUTPUT_DIR / "legacy"
    legacy_ledger = legacy_dir / "ledger.csv"
    write_initial_ledger(legacy_ledger)
    legacy_repo = CSVFileRepo(filename=legacy_ledger, model=LedgerRow, errors_query="discard")
    discarded_items = legacy_repo.filter_by().all()
    emit(f"  errors_query=discard 查询结果 {len(discarded_items)} 条: "
         + ", ".join(f"{item.item}/qty={item.qty}" for item in discarded_items))
    check("discard 查询跳过坏件 Y", len(discarded_items) == 2
          and [item.qty for item in discarded_items] == [4, 4],
          "仅两条合法 X 被显示")

    legacy_error = None
    try:
        legacy_repo.filter_by(item="X").update(qty=7)
    except Exception as exc:  # noqa: BLE001 - the reproduction is the point
        legacy_error = {"type": type(exc).__name__, "message": str(exc)[:200]}
    emit(f"  旧 filter_by(...).update(qty=7) 抛出: {legacy_error}")
    check("旧更新路径碰到坏件即报错",
          legacy_error is not None and legacy_error["type"] == "DataToItemError"
          and "待核" in legacy_error["message"],
          "update_items 对每行 data_to_item 且无错误处理")
    report["sections"]["legacy_bug"] = legacy_error

    # ------------------------------------------------------------------ 1
    section_header("1. 主场景：两张更正单领取同一原账第三条 + 前插相同 X")
    merge_dir = OUTPUT_DIR / "merge"
    merge_ledger = merge_dir / "ledger.csv"
    write_initial_ledger(merge_ledger)
    shutil.copyfile(merge_ledger, merge_dir / "ledger.initial.csv")

    header0, base_rows, base_raw = plain_csv_read(merge_ledger)
    base_records_raw = CSVFileRepo(filename=merge_ledger, model=LedgerRow,
                                   errors_query="discard").read_logical_records()
    bad_base = base_records_raw[1]
    bad_no_base = next(i + 1 for i, row in enumerate(base_rows) if row["qty"] == "待核")
    emit(f"  初始账普通 CSV reader 逻辑记录号: "
         + ", ".join(f"#{i + 1}({r['item']},qty={r['qty']})" for i, r in enumerate(base_rows)))
    emit(f"  坏件 Y 的真实逻辑记录号 = {bad_no_base}；"
         f"物理行 {bad_base.physical_start_line}-{bad_base.physical_end_line}"
         f"（备注含引号内真实换行，csv 逻辑记录仍为 1 条）")
    check("坏件是原账第 2 条逻辑记录", bad_no_base == 2, f"record_no={bad_no_base}")
    check("坏件备注保留真实换行",
          base_rows[1]["remark"] == REMARK_Y and "\n" in base_rows[1]["remark"],
          repr(base_rows[1]["remark"]))
    bad_record_text_initial = bad_base.text

    repo = CSVFileRepo(filename=merge_ledger, model=LedgerRow, errors_query="discard")
    base_version = repo.ledger_version
    target_signed_remark = repo.read_logical_records()[2].fields["remark"]
    check("首次提交前账本版本为 1", base_version == 1, f"version={base_version}")

    order_qty = CorrectionOrder(
        order_id="C-001-QTY-TO-7",
        base_version=base_version,
        record_no=3,
        signed={"item": "X", "qty": "4"},
        changes={"qty": 7},
        writer="写手甲（数量更正）",
        note="把原账第三条 X 的 qty 由 4 更正为 7",
    )
    receipt_qty = repo.submit_correction(order_qty)
    emit(f"  提交 {order_qty.order_id}: qty 4->7，回执 "
         f"原位置 #{receipt_qty.original_record_no} -> 新位置 #{receipt_qty.new_position}，"
         f"版本 v{receipt_qty.from_version}->v{receipt_qty.version}")

    order_insert = CorrectionOrder(
        order_id="C-002-INSERT-FRONT-X",
        base_version=repo.ledger_version,
        action="insert",
        position="front",
        item={"item": "X", "qty": "4", "remark": REMARK_INSERT},
        writer="插入更正（同一入口）",
        note="把一份相同 X 插到最前面",
    )
    receipt_insert = repo.submit_correction(order_insert)
    emit(f"  提交 {order_insert.order_id}: 前插相同 X，回执插入位置 "
         f"#{receipt_insert.inserted_record_no}，版本 -> v{receipt_insert.version}")

    order_remark = CorrectionOrder(
        order_id="C-003-REMARK-SIGNED",
        base_version=1,
        record_no=3,
        signed={"remark": target_signed_remark},
        changes={"remark": REMARK_TARGET_NEW},
        writer="写手乙（备注更正）",
        note="只改经签过的备注；不签 qty",
    )
    receipt_remark = repo.submit_correction(order_remark)
    emit(f"  提交 {order_remark.order_id}: 只改备注；以 base v1 #3 领取，"
         f"沿已确认插入记录定位到当前 #"
         f"{receipt_remark.resolved_record_no}（原 #{receipt_remark.original_record_no}），"
         f"回执新位置 #{receipt_remark.new_position}，版本 -> v{receipt_remark.version}")

    header_f, final_rows, final_raw = plain_csv_read(merge_ledger)
    emit("  终账（普通 csv.reader 重新打开）:")
    for number, row in enumerate(final_rows, start=1):
        emit(f"    逻辑 #{number}: item={row['item']} qty={row['qty']!r} remark={row['remark']!r}")

    check("终账共 4 条逻辑记录", len(final_rows) == 4, f"count={len(final_rows)}")
    check("最前新插 X 保持 qty=4",
          final_rows[0] == {"item": "X", "qty": "4", "remark": REMARK_INSERT},
          str(final_rows[0]))
    check("最前的旧 X（原第一条）保持 qty=4 与原备注",
          final_rows[1] == base_rows[0], str(final_rows[1]))
    check("坏件 Y 字段/顺序/引号内换行逐字保留",
          final_rows[2]["item"] == "Y" and final_rows[2]["qty"] == "待核"
          and final_rows[2]["remark"] == REMARK_Y,
          "Y 仍在第三条逻辑位置")
    final_raw_records = read_raw(merge_ledger)
    check("坏件原始记录文本与初始逐字节一致",
          final_raw_records[2].text == bad_record_text_initial,
          "未经过模型转换或重序列化")
    check("两边更正落在同一个原领取 X（原#3=现#4）",
          final_rows[3] == {"item": "X", "qty": "7", "remark": REMARK_TARGET_NEW},
          str(final_rows[3]))

    reopened_items = redbird_discard_read(merge_ledger)
    emit("  Redbird CSVFileRepo(errors_query=discard) 重新查询: "
         + ", ".join(f"{item.item}/qty={item.qty}/remark={item.remark}" for item in reopened_items))
    check("Redbird discard 重开显示 3 条合法 X 且合并结果正确",
          [(item.item, item.qty, item.remark) for item in reopened_items] == [
              ("X", 4, REMARK_INSERT),
              ("X", 4, base_rows[0]["remark"]),
              ("X", 7, REMARK_TARGET_NEW),
          ], "坏件 Y 继续被丢弃用于显示")

    raise_error_repo = CSVFileRepo(filename=merge_ledger, model=LedgerRow)
    raise_read_error = None
    try:
        raise_error_repo.filter_by().all()
    except Exception as exc:  # noqa: BLE001
        raise_read_error = type(exc).__name__
    check("默认 raise 查询仍因坏件报错（证明坏件未被修复/掩盖）",
          raise_read_error == "DataToItemError", f"raised={raise_read_error}")

    bad_no_final = next(i + 1 for i, row in enumerate(final_rows) if row["qty"] == "待核")
    merge_section = {
        "receipts": [receipt_qty.dict(), receipt_insert.dict(), receipt_remark.dict()],
        "initial_bad_logical_record_no": bad_no_base,
        "final_bad_logical_record_no": bad_no_final,
        "bad_physical_lines_initial": [bad_base.physical_start_line, bad_base.physical_end_line],
        "final_logical_rows": final_rows,
        "redbird_discard_items": [item.dict() for item in reopened_items],
        "updated_existing_records": 1,
        "applied_update_orders": 2,
        "applied_insert_orders": 1,
    }
    report["sections"]["merge"] = merge_section

    # ------------------------------------------------------------------ 2
    section_header("2. 变体：第二张单实际签过 qty=4 作为生效条件 -> 整单退回")
    conflict_dir = OUTPUT_DIR / "conflict"
    conflict_ledger = conflict_dir / "ledger.csv"
    write_initial_ledger(conflict_ledger)
    conflict_repo = CSVFileRepo(filename=conflict_ledger, model=LedgerRow,
                               errors_query="discard")
    old_remark = conflict_repo.read_logical_records()[2].fields["remark"]

    c2_qty = CorrectionOrder(
        order_id="C2-001-QTY-TO-7", base_version=1, record_no=3,
        signed={"item": "X", "qty": "4"}, changes={"qty": 7}, writer="写手甲",
    )
    c2_receipt_qty = conflict_repo.submit_correction(c2_qty)
    sha_after_first = sha256_file(conflict_ledger)
    emit(f"  第一张单成功: qty 4->7（v{c2_receipt_qty.version}）")

    c2_remark = CorrectionOrder(
        order_id="C2-002-REMARK-ALSO-SIGNS-QTY4",
        base_version=1, record_no=3,
        signed={"remark": old_remark, "qty": 4},
        changes={"remark": "这张备注不应落盘"},
        writer="写手乙（额外签 qty）",
    )
    conflict_info: Dict[str, Any] = {}
    try:
        conflict_repo.submit_correction(c2_remark)
        check("签 qty=4 的备注单被退回", False, "未抛出冲突")
    except CorrectionConflict as exc:
        conflict_info = {
            "order_id": exc.order_id,
            "conflict_field": exc.field,
            "conflicts": exc.conflicts,
        }
        emit(f"  第二张单被退回: {exc}")
        emit(f"  冲突字段 = {exc.field}；签字期望值 = "
             f"{exc.conflicts[0]['expected']!r}；当前实际值 = {exc.conflicts[0]['actual']!r}")
    check("冲突字段是 qty", conflict_info.get("conflict_field") == "qty",
          str(conflict_info.get("conflicts")))
    check("签字期望 qty=4 与实际 qty=7 冲突",
          str(conflict_info["conflicts"][0]["expected"]) == "4"
          and conflict_info["conflicts"][0]["actual"] == "7", "")

    _h, conflict_rows, _raw = plain_csv_read(conflict_ledger)
    sha_after_reject = sha256_file(conflict_ledger)
    emit(f"  退回后终账第三条: qty={conflict_rows[2]['qty']!r} "
         f"remark={conflict_rows[2]['remark']!r}")
    check("整单退回且不落一半（qty 保留第一张的 7，备注仍是旧值）",
          conflict_rows[2]["qty"] == "7" and conflict_rows[2]["remark"] == old_remark,
          "备注修改与任何暂存都未发布")
    check("退回前后文件字节不变", sha_after_reject == sha_after_first, "无部分写")
    conflict_discard = redbird_discard_read(conflict_ledger)
    check("冲突场景仍可经 Redbird discard 读取完整账本",
          [(i.item, i.qty) for i in conflict_discard] == [("X", 4), ("X", 7)],
          "")
    report["sections"]["conflict"] = {
        "first_receipt": c2_receipt_qty.dict(),
        "rejected_order": c2_remark.dict(),
        "conflict": conflict_info,
        "rows_after_rejection": conflict_rows,
    }

    # ------------------------------------------------------------------ 3
    section_header("3. 会话成功前后各中断一次；原单重发零次或一次实际变化")
    idem_dir = OUTPUT_DIR / "idempotent"
    idem_ledger = idem_dir / "ledger.csv"
    write_initial_ledger(idem_ledger)
    idem_repo = CSVFileRepo(filename=idem_ledger, model=LedgerRow, errors_query="discard")
    mutation_log: List[dict] = []

    pre_order = CorrectionOrder(
        order_id="C3-PRE-BEFORE-SUCCESS", base_version=1, record_no=3,
        signed={"qty": "4"}, changes={"remark": "预中断单在重发后生效的备注"},
        writer="重发实验-A",
    )
    sha0 = sha256_file(idem_ledger)
    interrupted_before = False
    try:
        idem_repo.submit_correction(pre_order, fault=fault_at(FAULT_PRE_REPLACE))
    except SessionInterrupted as exc:
        interrupted_before = True
        emit(f"  [成功前中断] {exc}")
    sha1 = sha256_file(idem_ledger)
    mutation_log.append({"step": "pre-crash-attempt", "changed": sha0 != sha1})
    check("成功前中断确实发生", interrupted_before, "pre_replace hook 抛出")
    check("成功前中断未产生文件变化", sha0 == sha1, "原子 replace 之前中断")

    session_b = CSVFileRepo(filename=idem_ledger, model=LedgerRow, errors_query="discard")
    receipt_pre_retry = session_b.submit_correction(pre_order)
    sha2 = sha256_file(idem_ledger)
    mutation_log.append({"step": "pre-order-resend-1", "changed": sha1 != sha2,
                         "receipt_status": receipt_pre_retry.status})
    emit(f"  新会话重发原单: {receipt_pre_retry.status}，actual_changes={receipt_pre_retry.actual_changes}，"
         f"位置 #{receipt_pre_retry.original_record_no} -> #{receipt_pre_retry.record_no}")
    check("成功前中断的原单重发恰好产生 1 次实际变化",
          receipt_pre_retry.status == "applied" and receipt_pre_retry.actual_changes == 1
          and sha1 != sha2, "")

    receipt_pre_replay = session_b.submit_correction(pre_order)
    sha3 = sha256_file(idem_ledger)
    mutation_log.append({"step": "pre-order-resend-2", "changed": sha2 != sha3,
                         "receipt_status": receipt_pre_replay.status})
    check("再次重发同一原单为回放且 0 次变化",
          receipt_pre_replay.status == "replayed" and receipt_pre_replay.actual_changes == 0
          and sha2 == sha3, "幂等索引返回原回执")

    receipt_idem_insert = session_b.submit_correction(CorrectionOrder(
        order_id="C3-FRONT-INSERT", base_version=receipt_pre_retry.version,
        action="insert", position="front",
        item={"item": "X", "qty": "4", "remark": "幂等实验中前插的 X"},
    ))
    emit(f"  经同一入口前插一份 X -> v{receipt_idem_insert.version}，"
         f"原第三条 X 现位于逻辑 #4")

    post_order = CorrectionOrder(
        order_id="C3-POST-AFTER-SUCCESS", base_version=1, record_no=3,
        signed={"remark": pre_order.changes["remark"]}, changes={"qty": 9},
        writer="重发实验-B",
    )
    sha4 = sha256_file(idem_ledger)
    interrupted_after = False
    crashing_session = CSVFileRepo(filename=idem_ledger, model=LedgerRow,
                                   errors_query="discard")
    try:
        crashing_session.submit_correction(post_order, fault=fault_at(FAULT_POST_COMMIT))
    except SessionInterrupted as exc:
        interrupted_after = True
        emit(f"  [成功后中断] {exc}")
    sha5 = sha256_file(idem_ledger)
    mutation_log.append({"step": "post-crash-attempt", "changed": sha4 != sha5})
    check("成功后中断确实发生", interrupted_after, "post_commit hook 抛出")
    check("成功后中断时提交已落盘（1 次实际变化）", sha4 != sha5, "replace 与回执索引已完成")

    session_c = CSVFileRepo(filename=idem_ledger, model=LedgerRow, errors_query="discard")
    receipt_post_replay = session_c.submit_correction(post_order)
    sha6 = sha256_file(idem_ledger)
    mutation_log.append({"step": "post-order-resend", "changed": sha5 != sha6,
                         "receipt_status": receipt_post_replay.status})
    emit(f"  新会话重发成功后中断的原单: {receipt_post_replay.status}，"
         f"replayed={receipt_post_replay.replayed}，actual_changes={receipt_post_replay.actual_changes}；"
         f"回执指出已成功位置 原 #{receipt_post_replay.original_record_no} "
         f"-> 新 #{receipt_post_replay.new_position}（v{receipt_post_replay.version}）")
    check("成功后中断的原单重发为回放、0 次额外变化",
          receipt_post_replay.status == "replayed"
          and receipt_post_replay.actual_changes == 0 and sha5 == sha6, "")
    check("回放回执同时指出原位置与新位置（3 -> 4）",
          receipt_post_replay.original_record_no == 3
          and receipt_post_replay.new_position == 4,
          f"{receipt_post_replay.original_record_no} -> {receipt_post_replay.new_position}")

    _h, idem_rows, _raw = plain_csv_read(idem_ledger)
    check("幂等终账：目标 X 在 #4 且 qty=9，前插 X 在 #1 保持 4",
          idem_rows[0]["qty"] == "4" and idem_rows[3]["item"] == "X"
          and idem_rows[3]["qty"] == "9", str(idem_rows))
    total_changes_for_pre = 1
    total_changes_for_post = 1
    report["sections"]["idempotency"] = {
        "mutation_log": mutation_log,
        "pre_receipt_first": receipt_pre_retry.dict(),
        "pre_receipt_replay": receipt_pre_replay.dict(),
        "post_receipt_replay": receipt_post_replay.dict(),
        "total_actual_changes_pre_order": total_changes_for_pre,
        "total_actual_changes_post_order": total_changes_for_post,
        "final_rows": idem_rows,
    }

    # ------------------------------------------------------------------ 4
    section_header("4. 失效单 / 未发布全单后仍可读取上一次完整账本")
    recovery_dir = OUTPUT_DIR / "recovery"
    recovery_ledger = recovery_dir / "ledger.csv"
    write_initial_ledger(recovery_ledger)
    recovery_repo = CSVFileRepo(filename=recovery_ledger, model=LedgerRow,
                                errors_query="discard")
    sha_v1 = sha256_file(recovery_ledger)

    invalid_info: Dict[str, Any] = {}
    try:
        recovery_repo.submit_correction(CorrectionOrder(
            order_id="C4-INVALID-RECORD", base_version=1, record_no=99,
            signed={"qty": "4"}, changes={"qty": 1},
        ))
        check("不存在的逻辑记录号被退回", False, "未抛 CorrectionNotFound")
    except CorrectionNotFound as exc:
        invalid_info = {"type": "CorrectionNotFound", "message": str(exc)}
        emit(f"  失效单（record_no=99）退回: {exc}")
    check("失效单抛出 CorrectionNotFound", invalid_info.get("type") == "CorrectionNotFound", "")
    check("失效单未改动账本", sha256_file(recovery_ledger) == sha_v1, "")

    atomic_batch = [
        CorrectionOrder(order_id="C4-BATCH-1", base_version=1, record_no=3,
                        signed={"qty": "4"}, changes={"qty": 8}),
        CorrectionOrder(order_id="C4-BATCH-2", base_version=1, record_no=3,
                        signed={"qty": "4"}, changes={"remark": "整批不应发布的备注"}),
    ]
    batch_conflict: Dict[str, Any] = {}
    try:
        recovery_repo.submit_corrections(atomic_batch)
        check("含冲突的整批被退回", False, "未抛 CorrectionConflict")
    except CorrectionConflict as exc:
        batch_conflict = {"field": exc.field, "conflicts": exc.conflicts}
        emit(f"  未发布全单（批量第二条签 qty=4 而第一条已在模拟中改 8）退回: {exc}")
    check("批量冲突字段为 qty", batch_conflict.get("field") == "qty", "")
    check("整批未发布：文件仍为 v1 字节", sha256_file(recovery_ledger) == sha_v1, "")
    check("批量订单均无回执索引",
          recovery_repo.correction_ledger().get_receipt("C4-BATCH-1") is None
          and recovery_repo.correction_ledger().get_receipt("C4-BATCH-2") is None, "")

    recover_items = redbird_discard_read(recovery_ledger)
    _h, recover_rows, recover_raw = plain_csv_read(recovery_ledger)
    snapshot = recovery_repo.correction_ledger().latest_snapshot()
    snapshot_bytes_equal = snapshot is not None and snapshot.read_bytes() == recovery_ledger.read_bytes()
    emit(f"  退回后 Redbird discard 读取: "
         + ", ".join(f"{i.item}/qty={i.qty}" for i in recover_items))
    emit(f"  普通 csv.reader 读取 {len(recover_rows)} 条逻辑记录；"
         f"v1 快照 {snapshot.name if snapshot else None} 与主文件字节一致={snapshot_bytes_equal}")
    check("上一次完整账本可经 Redbird 读取",
          [(i.item, i.qty) for i in recover_items] == [("X", 4), ("X", 4)], "")
    check("上一次完整账本可经普通 CSV reader 读取且坏件完好",
          [r["qty"] for r in recover_rows] == ["4", "待核", "4"]
          and recover_raw[2][2] == REMARK_Y, "")
    check("最后完整快照与当前文件一致", snapshot_bytes_equal, str(snapshot))
    report["sections"]["recovery"] = {
        "invalid_order": invalid_info,
        "batch_conflict": batch_conflict,
        "redbird_items": [i.dict() for i in recover_items],
        "plain_rows": recover_rows,
        "snapshot": str(snapshot),
        "snapshot_matches_live": snapshot_bytes_equal,
    }

    # ------------------------------------------------------------------ 5
    section_header("5. 最终用 Redbird 查询与普通 CSV reader 重开本机主账文件")
    final_repo = CSVFileRepo(filename=merge_ledger, model=LedgerRow, errors_query="discard")
    final_redbird = final_repo.filter_by().all()
    _h, final_plain, final_raw_all = plain_csv_read(merge_ledger)
    emit(f"  文件路径: {merge_ledger}")
    emit(f"  Redbird( errors_query=discard ) -> {len(final_redbird)} 条:")
    for item in final_redbird:
        emit(f"    - {item}")
    emit(f"  普通 csv.reader -> {len(final_plain)} 条逻辑记录（含被丢弃的坏件）:")
    for number, row in enumerate(final_plain, start=1):
        emit(f"    #{number}: {row}")

    summary = {
        "headline_file": str(merge_ledger),
        "actual_updated_existing_records": 1,
        "actual_updated_record_detail": "原账逻辑 #3 的同一个 X（终账逻辑 #4），"
                                        "被 C-001 改 qty=7、C-003 改备注",
        "applied_update_orders_in_headline": 2,
        "applied_insert_orders_in_headline": 1,
        "inserted_front_x_kept_qty": 4,
        "frontmost_old_x_kept_qty": 4,
        "bad_record_logical_no_in_original_ledger": bad_no_base,
        "bad_record_logical_no_in_final_ledger": bad_no_final,
        "bad_record_physical_lines_original": [bad_base.physical_start_line,
                                               bad_base.physical_end_line],
        "conflict_field_in_qty_signing_variant": "qty",
        "conflict_expected_signed": 4,
        "conflict_actual_after_first_order": 7,
        "crash_resend_actual_change_bound": "每张原单重发累计实际变化为 0 或 1",
        "receipt_positions_example": {"original_record_no": 3, "new_record_no": 4},
        "last_complete_ledger_readable_after_invalid_or_unpublished": True,
        "checks_passed": sum(1 for c in report["checks"] if c["passed"]),
        "checks_total": len(report["checks"]),
    }
    report["summary"] = summary
    report["sections"]["final_reopen"] = {
        "redbird_discard": [item.dict() for item in final_redbird],
        "plain_csv_rows": final_plain,
    }

    emit()
    emit("-" * 78)
    emit("关键数字汇总")
    emit("-" * 78)
    for key, value in summary.items():
        emit(f"  {key}: {value}")
    emit("-" * 78)
    emit(f"核验断言: {summary['checks_passed']}/{summary['checks_total']} 全部通过")

    (OUTPUT_DIR / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    (OUTPUT_DIR / "report.txt").write_text("\n".join(human_lines) + "\n", encoding="utf-8")
    emit(f"\n报告已写入: {OUTPUT_DIR / 'report.txt'}")
    emit(f"结构化数据: {OUTPUT_DIR / 'report.json'}")
    return 0


def read_raw(path: Path):
    from redbird.repos.corrections import read_logical_records

    _header, records = read_logical_records(path, headers=FIELDNAMES)
    return records


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        try:
            (OUTPUT_DIR / "report.txt").write_text(
                "\n".join(human_lines) + "\n\nSCRIPT ERROR:\n" + traceback.format_exc(),
                encoding="utf-8",
            )
        except Exception:
            pass
        sys.exit(1)
