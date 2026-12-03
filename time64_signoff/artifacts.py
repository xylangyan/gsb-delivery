"""Offline demo orchestration: build the scenario, audit every block, write artifacts."""

from __future__ import annotations

import json
import platform
import struct
import sys
from pathlib import Path
from typing import Any

from time64_signoff.core import (
    CATEGORY_CLOCK_EXACT,
    CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE,
    CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY,
    CATEGORY_CLOCK_TICK_LOSS,
    CATEGORY_TRUE_NULL,
    DAY_TICKS,
    DECISION_NULL_PASSTHROUGH,
    DECISION_PENDING,
    DECISION_RELEASED_OBJECT,
    DECISION_RELEASED_STRING,
    FORMAT_DB_STRING,
    FORMAT_NULL,
    MACHINE_CLOCK,
    MACHINE_DURATION,
    MACHINE_LABELS_ZH,
    TICKS_PER_SECOND,
    CertView,
    LicenseLedger,
    RowCoord,
    Time64Codec,
    audit_rows,
    ledger_sha256,
    rows_from_matrix,
)
from time64_signoff.fixtures import (
    BLOCK_LONG,
    BLOCK_MAIN,
    BLOCK_SECOND,
    MAIN_MATRIX,
    SECOND_BLOCK_MATRIX,
    SOURCE_VERSION,
    long_block_matrix,
)
from time64_signoff.protocol import run_batch_scenario, seed_main_column_licenses

EXPECTED_STRINGS: dict[int, str] = {
    0: "000:00:00.000000000",
    1500: "000:00:00.000001500",
    -1500: "-000:00:00.000001500",
    86_400_000_000_001: "024:00:00.000000001",
    2000: "000:00:00.000002000",
}

EXPECTED_MAIN_DECISIONS: dict[int, dict[str, Any]] = {
    0: {
        "tick": 0,
        "category": CATEGORY_CLOCK_EXACT,
        MACHINE_CLOCK: DECISION_RELEASED_OBJECT,
        MACHINE_DURATION: DECISION_RELEASED_OBJECT,
    },
    1: {
        "tick": None,
        "category": CATEGORY_TRUE_NULL,
        MACHINE_CLOCK: DECISION_NULL_PASSTHROUGH,
        MACHINE_DURATION: DECISION_NULL_PASSTHROUGH,
    },
    2: {
        "tick": 1500,
        "category": CATEGORY_CLOCK_TICK_LOSS,
        MACHINE_CLOCK: DECISION_RELEASED_STRING,
        MACHINE_DURATION: DECISION_PENDING,
        "clock_license": "LIC-59928-CLK-BLK1-R2-STRING",
    },
    3: {
        "tick": -1500,
        "category": CATEGORY_CLOCK_OUT_OF_DAY_NEGATIVE,
        MACHINE_CLOCK: DECISION_PENDING,
        MACHINE_DURATION: DECISION_RELEASED_STRING,
        "duration_license": "LIC-59928-DUR-BLK1-R3-STRING",
    },
    4: {
        "tick": 86_400_000_000_001,
        "category": CATEGORY_CLOCK_OUT_OF_DAY_OVER_DAY,
        MACHINE_CLOCK: DECISION_RELEASED_STRING,
        MACHINE_DURATION: DECISION_PENDING,
        "clock_license": "LIC-59928-CLK-BLK1-R4-STRING",
    },
    5: {
        "tick": 2000,
        "category": CATEGORY_CLOCK_EXACT,
        MACHINE_CLOCK: DECISION_RELEASED_OBJECT,
        MACHINE_DURATION: DECISION_RELEASED_OBJECT,
    },
}


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def render_cert_view_markdown(view: CertView) -> str:
    lines: list[str] = []
    lines.append("# Time64(9) Nullable 离线核签视图")
    lines.append("")
    lines.append(f"- 源版本: `{view.source_version}`")
    lines.append(f"- 列类型: `Nullable(Time64(9))`，scale={view.scale}，1 tick = 1 纳秒，一日 ticks = {DAY_TICKS}")
    lines.append(
        f"- 转换内核: 仓库驱动 `clickhouse_connect.datatypes.temporal.Time64(9)`，"
        f"driver_backed={view.codec_driver_backed}，版本={view.codec_driver_version}"
    )
    summary = view.summary()
    lines.append(
        f"- 行数 {summary['row_count']}，真空 {summary['null_count']}；"
        f"钟点机确认 {summary['confirmed_count_by_machine'][MACHINE_CLOCK]} / 待核 "
        f"{summary['pending_count_by_machine'][MACHINE_CLOCK]}；"
        f"时长机确认 {summary['confirmed_count_by_machine'][MACHINE_DURATION]} / 待核 "
        f"{summary['pending_count_by_machine'][MACHINE_DURATION]}"
    )
    lines.append("")
    lines.append("## 逐行核签总表")
    lines.append("")
    lines.append("| 块 | 物理行 | 案例 | 真实 tick/null | 分类 | 钟点机实际对象 -> 裁决 | 时长机实际对象 -> 裁决 | 库字符串(9位) |")
    lines.append("|---|---:|---|---:|---|---|---|---|")
    for record in view.rows:
        source_row = record.row
        true_value = "NULL" if source_row.is_null else str(source_row.tick)
        string_text = "NULL" if record.string_reading is None else f"`{record.string_reading.text}`"

        def cell(verdict: Any, object_reading: Any) -> str:
            if verdict.decision == DECISION_NULL_PASSTHROUGH:
                return "null -> 并列放行"
            actual = object_reading.value_repr or object_reading.error or "-"
            status = verdict.decision.replace("released_", "准出:").replace("pending_verification", "待核")
            rule = f" [{verdict.license_id}]" if verdict.license_id else ""
            return f"`{actual}` -> {status}{rule}"

        clock_cell = cell(record.clock, record.clock.object_reading)
        duration_cell = cell(record.duration, record.duration.object_reading)
        lines.append(
            f"| `{source_row.block_id}` | {source_row.phys_row} | {source_row.case_id} | {true_value} | "
            f"{record.category_zh} | {clock_cell} | {duration_cell} | {string_text} |"
        )
    lines.append("")
    lines.append("## 每行回退/待核依据")
    lines.append("")
    for record in view.rows:
        source_row = record.row
        lines.append(
            f"### `{source_row.block_id}` 物理行 {source_row.phys_row} / {source_row.case_id} "
            f"(tick={'NULL' if source_row.is_null else source_row.tick})"
        )
        lines.append(f"- 分类: `{record.category}` - {record.category_zh}")
        if record.string_reading is not None:
            reading = record.string_reading
            lines.append(f"- 原生 int ticks 与字符串互核: `{reading.text}` 解析回 {reading.roundtrip_ticks}，无损={reading.exact}")
        for machine in (MACHINE_CLOCK, MACHINE_DURATION):
            verdict = record.verdict_for(machine)
            obj = verdict.object_reading
            if record.row.is_null:
                lines.append(
                    f"- {MACHINE_LABELS_ZH[machine]}: Nullable 位图置位，普通读法收到 Python `None`，"
                    "核签视图按真实空值独立并列，不参与 tick 无损比较。"
                )
            elif obj.available:
                lines.append(
                    f"- {MACHINE_LABELS_ZH[machine]}: 实际 Python 对象 `{obj.value_repr}` "
                    f"({obj.type_name})，按 scale 9 写回 {obj.writeback_ticks}，无损={obj.exact}"
                    + (f"，丢失/偏移 {obj.dropped_ticks} ticks" if not obj.exact else "")
                )
            else:
                lines.append(f"- {MACHINE_LABELS_ZH[machine]}: 无法构造对象 - {obj.error}")
            lines.append(f"  - 裁决 `{verdict.decision}` ({verdict.issued_format or '-'})；{verdict.reason_zh}")
        lines.append("")
    return "\n".join(lines)


def evaluate_main_checks(view: CertView) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    records_by_row = {record.row.phys_row: record for record in view.rows}
    for phys_row, expected in EXPECTED_MAIN_DECISIONS.items():
        record = records_by_row[phys_row]
        name = f"main-row-{phys_row}-{record.row.case_id}"
        ok = True
        details: list[str] = []
        if record.row.tick != expected["tick"]:
            ok = False
            details.append(f"tick {record.row.tick} != {expected['tick']}")
        if record.category != expected["category"]:
            ok = False
            details.append(f"category {record.category} != {expected['category']}")
        for machine in (MACHINE_CLOCK, MACHINE_DURATION):
            verdict = record.verdict_for(machine)
            if verdict.decision != expected[machine]:
                ok = False
                details.append(f"{machine} decision {verdict.decision} != {expected[machine]}")
        if "clock_license" in expected:
            if record.clock.license_id != expected["clock_license"]:
                ok = False
                details.append(f"clock license {record.clock.license_id} != {expected['clock_license']}")
        if "duration_license" in expected:
            if record.duration.license_id != expected["duration_license"]:
                ok = False
                details.append(f"duration license {record.duration.license_id} != {expected['duration_license']}")
        if record.string_reading is not None and record.row.tick in EXPECTED_STRINGS:
            if record.string_reading.text != EXPECTED_STRINGS[record.row.tick]:
                ok = False
                details.append(f"string {record.string_reading.text} != {EXPECTED_STRINGS[record.row.tick]}")
            if not record.string_reading.exact:
                ok = False
                details.append("string roundtrip not exact")
        checks.append({"check": name, "ok": ok, "detail": "; ".join(details) or "matches spec"})
    return checks


def build_block2_scope_doc(codec: Time64Codec, version: str) -> dict[str, Any]:
    main_licenses = seed_main_column_licenses(version)
    second_rows = rows_from_matrix(version, BLOCK_SECOND, SECOND_BLOCK_MATRIX)
    locked_view = audit_rows(second_rows, main_licenses, codec)

    borrowing = []
    for phys_row, (case_id, tick) in enumerate(SECOND_BLOCK_MATRIX):
        coord = RowCoord(version, BLOCK_SECOND, phys_row)
        for machine in (MACHINE_CLOCK, MACHINE_DURATION):
            match = main_licenses.allows(coord, machine, FORMAT_DB_STRING)
            main_coord = RowCoord(version, BLOCK_MAIN, phys_row)
            main_grant = main_licenses.allows(main_coord, machine, FORMAT_DB_STRING)
            if tick in (1500, -1500, 86_400_000_000_001):
                borrowing.append(
                    {
                        "block2_physical_row": phys_row,
                        "case_id": case_id,
                        "tick": tick,
                        "machine": machine,
                        "block2_license_match_under_block1_ledger": match.license_id if match else None,
                        "block1_same_local_row_license": main_grant.license_id if main_grant else None,
                        "cross_block_borrow_allowed": match is not None,
                    }
                )

    repaired = LicenseLedger(main_licenses.all())
    repaired.grant(
        license_id="LIC-59928-CLK-BLK2-R2-STRING",
        version=version,
        block_id=BLOCK_SECOND,
        phys_row=2,
        machine=MACHINE_CLOCK,
        note="第二块独立签发：钟点机 1500 格",
    )
    repaired.grant(
        license_id="LIC-59928-CLK-BLK2-R4-STRING",
        version=version,
        block_id=BLOCK_SECOND,
        phys_row=4,
        machine=MACHINE_CLOCK,
        note="第二块独立签发：钟点机超一日格",
    )
    repaired.grant(
        license_id="LIC-59928-DUR-BLK2-R3-STRING",
        version=version,
        block_id=BLOCK_SECOND,
        phys_row=3,
        machine=MACHINE_DURATION,
        note="第二块独立签发：时长机负值格",
    )
    repaired_view = audit_rows(second_rows, repaired, codec)

    def compact(view: CertView) -> dict[str, Any]:
        return {
            "summary": view.summary(),
            "rows": [
                {
                    "physical_row": record.row.phys_row,
                    "case_id": record.row.case_id,
                    "tick": record.row.tick,
                    "clock_decision": record.clock.decision,
                    "clock_license": record.clock.license_id,
                    "duration_decision": record.duration.decision,
                    "duration_license": record.duration.license_id,
                }
                for record in view.rows
            ],
        }

    return {
        "rule": "License keys are exact (source_version, block_id, physical_row, machine, db_string). "
        "A grant on blk-59928-1 at local row N never matches blk-59928-2 at the same local row N.",
        "locked_with_block1_licenses": compact(locked_view),
        "cross_block_borrow_attempts": borrowing,
        "scope_violations": [item for item in borrowing if item["cross_block_borrow_allowed"]],
        "after_separate_block2_grants": compact(repaired_view),
    }


def build_long_block_doc(codec: Time64Codec, version: str) -> dict[str, Any]:
    matrix = long_block_matrix()
    rows = rows_from_matrix(version, BLOCK_LONG, matrix)
    view = audit_rows(rows, LicenseLedger(), codec)
    results: dict[str, list[list[Any]]] = {}
    for machine in (MACHINE_CLOCK, MACHINE_DURATION):
        results[machine] = [
            [
                record.row.phys_row,
                record.row.tick,
                record.verdict_for(machine).decision,
                record.verdict_for(machine).issued_format,
            ]
            for record in view.rows
        ]
    edge_records = [record.to_dict() for record in view.rows[: len(MAIN_MATRIX)]]
    doc = {
        "block_id": BLOCK_LONG,
        "source_version": version,
        "row_count": len(rows),
        "null_count": sum(1 for row in rows if row.is_null),
        "ledger_sha256": ledger_sha256(rows),
        "isolation": "each row is decoded and certified independently; a row whose datetime.time "
        "conversion raises (negative or over-day) is captured as a per-row reading failure and never "
        "aborts the block or the other machine's result set",
        "summary": view.summary(),
        "edge_records_first_six": edge_records,
        "results_file": "long_block_results.json",
    }
    return doc, results


def build_offline_writeback_doc(codec: Time64Codec, view: CertView) -> dict[str, Any]:
    """Offline equivalent of the server write-back check.

    For every non-null small-column row the canonical nine-digit string is parsed
    with the driver's Time64 string-to-ticks converter (the same path used when
    inserting a string into a Time64 column), packed as a little-endian Int64
    Native column cell, unpacked, and formatted again.  The chain must return the
    original tick and the original string.  The live command repeats the check
    with real ClickHouse SQL string literals.
    """
    items: list[dict[str, Any]] = []
    all_ok = True
    for record in view.rows:
        if record.row.is_null or record.string_reading is None:
            continue
        text = record.string_reading.text
        parsed_tick = codec.string_to_ticks(text)
        native_bytes = struct.pack("<q", parsed_tick)
        (native_tick,) = struct.unpack("<q", native_bytes)
        reformatted = codec.ticks_to_string(native_tick)
        licensed_machines = [
            machine for machine in (MACHINE_CLOCK, MACHINE_DURATION) if record.verdict_for(machine).decision == DECISION_RELEASED_STRING
        ]
        ok = parsed_tick == record.row.tick == native_tick and reformatted == text
        all_ok = all_ok and ok
        items.append(
            {
                "block_id": record.coord.block_id,
                "physical_row": record.coord.phys_row,
                "case_id": record.row.case_id,
                "submitted_string_9_decimals": text,
                "original_tick": record.row.tick,
                "driver_string_parse_ticks": parsed_tick,
                "native_int64_le_roundtrip_tick": native_tick,
                "reformatted_string": reformatted,
                "licensed_release_machines": licensed_machines,
                "same_tick_writeback": ok,
            }
        )
    return {
        "check": "canonical string -> Time64(9) parse -> Native Int64 cell -> format",
        "driver_backed": codec.driver_backed,
        "all_same_tick_writeback": all_ok,
        "items": items,
    }


def render_final_report(
    *,
    main_view: CertView,
    block2_doc: dict[str, Any],
    long_doc: dict[str, Any],
    batch_result: dict[str, Any],
    checks: list[dict[str, Any]],
    output_dir: Path,
) -> str:
    lines: list[str] = []
    lines.append("# GSB1109-PERSONAL-59928 Time64(9) Nullable 离线核签与批次统一报告")
    lines.append("")
    lines.append("## 任务结论")
    lines.append("")
    all_ok = all(check["ok"] for check in checks)
    lines.append(
        f"- 内置不变量校验 {sum(1 for check in checks if check['ok'])}/{len(checks)} 通过："
        f"{'全部符合题述预期' if all_ok else '存在失败项，见 run_summary.json'}"
    )
    lines.append(
        "- 小列六原值 `0, NULL, 1500, -1500, 86400000000001, 2000` 的真实 tick、空值位图、"
        "两台阅卷机实际 Python 对象格式、九位小数字符串与裁决均已核签，见 `cert_view.json` / `cert_view.md`。"
    )
    lines.append(
        "- 原许可状态下实际准出与待核：钟点机准出 0、NULL、1500(字符串)、超一日(字符串)、2000，"
        "待核 -1500；时长机准出 0、NULL、-1500(字符串)、2000，待核 1500 与超一日。"
    )
    lines.append(
        "- 第二块同局部行号不能借用第一块许可，见 `block2_scope.json`；长块 20006 行逐行隔离出两台结果，"
        "见 `long_block_report.json` 与 `long_block_results.json`。"
    )
    lines.append(
        "- 分段批次：第一区段确认 0、2000；第二区段读到 1500 等特殊值。原许可下整批无法统一；"
        "补齐两台全部已承诺行的字符串许可后生成整批统一字符串方案，并撤回第一区段原对象出件后重签，"
        "见 `batch_plan_uniform_string.json`、`withdrawals.jsonl`、`receipts.jsonl`、`recovery_report.json`。"
    )
    lines.append("- 不允许撤回的分支判定本批无法统一且不混发列，见 `batch_decision_blocked.json`。")
    lines.append("")
    lines.append(render_cert_view_markdown(main_view))
    lines.append("")
    lines.append("## 第二块许可隔离")
    lines.append("")
    locked_summary = block2_doc["locked_with_block1_licenses"]["summary"]
    lines.append(
        f"- 仅持有第一块许可时审计第二块: 钟点机确认 {locked_summary['confirmed_count_by_machine'][MACHINE_CLOCK]}、"
        f"待核 {locked_summary['pending_count_by_machine'][MACHINE_CLOCK]}；"
        f"时长机确认 {locked_summary['confirmed_count_by_machine'][MACHINE_DURATION]}、"
        f"待核 {locked_summary['pending_count_by_machine'][MACHINE_DURATION]}。"
    )
    violations = block2_doc["scope_violations"]
    lines.append(f"- 跨块借许可尝试被放行次数: {len(violations)}（必须为 0）。")
    repaired_summary = block2_doc["after_separate_block2_grants"]["summary"]
    lines.append(
        "- 为第二块逐格补发独立许可后: 钟点机确认 "
        f"{repaired_summary['confirmed_count_by_machine'][MACHINE_CLOCK]}、"
        f"时长机确认 {repaired_summary['confirmed_count_by_machine'][MACHINE_DURATION]}。"
    )
    lines.append("")
    lines.append("## 长块隔离")
    lines.append("")
    lines.append(
        f"- 长块 `{long_doc['block_id']}` 共 {long_doc['row_count']} 行，真空 {long_doc['null_count']} 行；"
        f"ledger sha256 `{long_doc['ledger_sha256'][:16]}...`。"
    )
    lines.append(
        f"- 钟点机确认 {long_doc['summary']['confirmed_count_by_machine'][MACHINE_CLOCK]} / "
        f"待核 {long_doc['summary']['pending_count_by_machine'][MACHINE_CLOCK]}；"
        f"时长机确认 {long_doc['summary']['confirmed_count_by_machine'][MACHINE_DURATION]} / "
        f"待核 {long_doc['summary']['pending_count_by_machine'][MACHINE_DURATION]}。"
    )
    lines.append("- 一份原 ticks + 空值位图同时交两台；单个不合格对象只产生该行的待核/读取失败记录，不阻断其余行。")
    lines.append("")
    lines.append("## 批次分段、统一与恢复")
    lines.append("")
    initial = batch_result["plan_initial"]
    uniform = batch_result["plan_uniform"]
    recovery = batch_result["recovery_report"]
    lines.append(f"- 初始方案 `{initial['plan_id']}` feasible={initial['feasible']}，缺许可项 {len(initial['missing_grants'])}。")
    lines.append(
        f"- 补齐后方案 `{uniform['plan_id']}` feasible={uniform['feasible']}，"
        f"签发项 {uniform['item_count']}（10 个九位小数字符串 + 2 个 null 并列）。"
    )
    lines.append(
        f"- 撤回 `{batch_result['withdrawal']['withdrawal_id']}` 覆盖原第一区段 4 条对象回执 "
        f"{batch_result['withdrawal']['receipt_ids']}；主回执日志共 {batch_result['main_receipt_count']} 条。"
    )
    lines.append(
        f"- 恢复核验: 区段1 检查 ok={recovery['checkpoint_after_segment_1']['ok']}；"
        f"最终检查 ok={recovery['checkpoint_after_uniform_switch']['ok']}；"
        f"方案对账 ok={recovery['plan_reconciliation']['ok']}，"
        f"活动回执 {recovery['plan_reconciliation']['active_receipt_count']} / 计划项 "
        f"{recovery['plan_reconciliation']['plan_item_count']}。"
    )
    lines.append(
        f"- 源单向读取: 段顺序 {recovery['source_forward_once']['segments_read']}，"
        f"读取行 {recovery['source_forward_once']['rows_read_total']} / 承诺行 "
        f"{recovery['source_forward_once']['committed_rows']}，每段恰好一次。"
    )
    blocked = batch_result["blocked_branch"]
    lines.append(
        f"- 无补齐分支判定 `{blocked['decision_id']}`: 统一可行={blocked['uniform_plan_feasible']}，"
        f"缺许可 {len(blocked['missing_grants'])} 项，恢复核验 ok={blocked['recovery_ok']}，未混发列。"
    )
    lines.append("")
    lines.append("## 产物与复跑")
    lines.append("")
    lines.append("- `tick_ledger.json`: 全部原块的真实 ticks 与空值位图及内容哈希。")
    lines.append("- `licenses.json`: 小列原始三份逐格许可；`time64_signoff/` 包内协议代码负责批次补齐许可。")
    lines.append("- `cert_view.json` / `cert_view.md`: 小列离线核签视图。")
    lines.append(
        "- `string_writeback_offline.json`: 五个非空原行的九位字符串经驱动解析、Native Int64 小端单元"
        "打包/解包再格式化的同 ticks 写回核验；`live` 命令另做真实 ClickHouse SQL 字面量写回。"
    )
    lines.append("- `block2_scope.json`: 第二块同局部行号的许可隔离与补发对照。")
    lines.append("- `long_block_report.json` / `long_block_results.json`: 长块摘要与两台逐行结果。")
    lines.append("- `segment_acks.json`: 每个预览区段两台接收端已确认行集合与批次接续回执。")
    lines.append("- `batch_plan_initial.json` / `batch_plan_uniform_string.json`: 统一前受阻方案与补齐后整批可签方案。")
    lines.append("- `receipts.jsonl` / `withdrawals.jsonl`: 哈希链回执与撤回记录；`recovery_report.json`: 断连恢复核验。")
    lines.append("- `batch_decision_blocked.json` / `receipts_blocked_branch.jsonl`: 不允许换格式时的无法统一判定。")
    lines.append("")
    lines.append("复跑离线核签（不需要 ClickHouse 服务，使用仓库驱动真实 Time64 转换）:")
    lines.append("")
    lines.append("```bash")
    lines.append(".venv/bin/python -m time64_signoff offline --output-dir signoff_output")
    lines.append("```")
    lines.append("")
    lines.append("有 ClickHouse 26.x（含 `enable_time_time64_type`）时执行真实建表、写入与字符串写回核验:")
    lines.append("")
    lines.append("```bash")
    lines.append(".venv/bin/python -m time64_signoff live --host localhost --port 8123 --database time64_signoff")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def run_offline_demo(output_dir: str | Path = "signoff_output") -> dict[str, Any]:
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    codec = Time64Codec()
    version = SOURCE_VERSION

    main_rows = rows_from_matrix(version, BLOCK_MAIN, MAIN_MATRIX)
    second_rows = rows_from_matrix(version, BLOCK_SECOND, SECOND_BLOCK_MATRIX)
    long_matrix = long_block_matrix()
    long_rows = rows_from_matrix(version, BLOCK_LONG, long_matrix)

    batch_block_docs = []
    from time64_signoff.fixtures import batch_segments

    for spec in batch_segments():
        batch_block_docs.append(
            {
                "block_id": spec.block_id,
                "role": "batch_preview_segment",
                "rows": [
                    {
                        "source_version": version,
                        "block_id": spec.block_id,
                        "physical_row": index,
                        "case_id": case_id,
                        "tick": tick,
                        "null_bitmap": 1 if tick is None else 0,
                    }
                    for index, (case_id, tick) in enumerate(spec.matrix)
                ],
            }
        )

    ledger_blocks = [
        {
            "block_id": BLOCK_MAIN,
            "role": "small_column_mandated_six_cells",
            "rows": [row.to_dict() for row in main_rows],
        },
        {
            "block_id": BLOCK_SECOND,
            "role": "second_block_overlapping_local_rows",
            "rows": [row.to_dict() for row in second_rows],
        },
        {
            "block_id": BLOCK_LONG,
            "role": "long_block_single_ticks_and_null_bitmap",
            "rows": [row.to_dict() for row in long_rows],
        },
        *batch_block_docs,
    ]
    all_ledger_rows = [
        row
        for block in ledger_blocks
        for row in rows_from_matrix(
            version,
            block["block_id"],
            [(item["case_id"], item["tick"]) for item in block["rows"]],
        )
    ]
    ledger_doc = {
        "task": "GSB1109-PERSONAL-59928",
        "source_version": version,
        "column_type": "Nullable(Time64(9))",
        "scale": 9,
        "ticks_per_second": TICKS_PER_SECOND,
        "day_ticks": DAY_TICKS,
        "ledger_sha256": ledger_sha256(all_ledger_rows),
        "blocks": ledger_blocks,
    }
    write_json(output / "tick_ledger.json", ledger_doc)

    main_licenses = seed_main_column_licenses(version)
    write_json(output / "licenses.json", main_licenses.to_dict())

    main_view = audit_rows(main_rows, main_licenses, codec)
    write_json(output / "cert_view.json", main_view.to_dict())
    (output / "cert_view.md").write_text(render_cert_view_markdown(main_view), encoding="utf-8")

    writeback_doc = build_offline_writeback_doc(codec, main_view)
    write_json(output / "string_writeback_offline.json", writeback_doc)

    block2_doc = build_block2_scope_doc(codec, version)
    write_json(output / "block2_scope.json", block2_doc)

    long_doc, long_results = build_long_block_doc(codec, version)
    write_json(output / "long_block_report.json", long_doc)
    write_json(output / "long_block_results.json", long_results)

    batch_result = run_batch_scenario(output, codec)

    checks = evaluate_main_checks(main_view)

    def add_check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    add_check(
        "offline-string-writeback-all-same-tick",
        writeback_doc["all_same_tick_writeback"] and len(writeback_doc["items"]) == 5,
        f"writeback items={len(writeback_doc['items'])}",
    )

    ack1, ack2 = batch_result["acks"]
    add_check(
        "batch-segment1-confirms-only-zero-and-2000",
        sorted((r["physical_row"], r["tick"]) for r in ack1["confirmed_by_machine"][MACHINE_CLOCK]) == [(0, 0), (1, 2000)]
        and sorted((r["physical_row"], r["tick"]) for r in ack1["confirmed_by_machine"][MACHINE_DURATION]) == [(0, 0), (1, 2000)],
        "segment 1 confirmed sets must be exactly rows tick 0 and 2000 for both machines",
    )
    add_check(
        "batch-segment2-clock-confirmations",
        sorted((r["physical_row"], r["issued_format"]) for r in ack2["confirmed_by_machine"][MACHINE_CLOCK])
        == [(0, FORMAT_DB_STRING), (2, FORMAT_DB_STRING), (3, FORMAT_NULL)],
        "clock confirms 1500 string, over-day string, null; -1500 pending",
    )
    add_check(
        "batch-segment2-duration-confirmations",
        sorted((r["physical_row"], r["issued_format"]) for r in ack2["confirmed_by_machine"][MACHINE_DURATION])
        == [(1, FORMAT_DB_STRING), (3, FORMAT_NULL)],
        "duration confirms -1500 string and null; 1500 and over-day pending",
    )
    add_check(
        "batch-initial-plan-blocked-with-7-missing",
        batch_result["plan_initial"]["feasible"] is False and len(batch_result["plan_initial"]["missing_grants"]) == 7,
        f"missing={len(batch_result['plan_initial']['missing_grants'])}",
    )
    add_check(
        "batch-uniform-plan-feasible-12-items",
        batch_result["plan_uniform"]["feasible"] is True and batch_result["plan_uniform"]["item_count"] == 12,
        f"items={batch_result['plan_uniform']['item_count']}",
    )
    add_check(
        "batch-withdrawal-covers-segment1-object-receipts",
        len(batch_result["withdrawal"]["receipt_ids"]) == 4,
        str(batch_result["withdrawal"]["receipt_ids"]),
    )
    add_check(
        "recovery-checkpoint1-ok",
        batch_result["recovery_report"]["checkpoint_after_segment_1"]["ok"],
    )
    add_check(
        "recovery-final-ok",
        batch_result["recovery_report"]["checkpoint_after_uniform_switch"]["ok"],
        "; ".join(batch_result["recovery_report"]["checkpoint_after_uniform_switch"]["errors"]),
    )
    reconciliation = batch_result["recovery_report"]["plan_reconciliation"]
    add_check(
        "plan-reconciliation-12-active",
        reconciliation["ok"] and reconciliation["active_receipt_count"] == 12,
        json.dumps(reconciliation.get("problems", [])),
    )
    source_once = batch_result["recovery_report"]["source_forward_once"]
    add_check(
        "source-read-forward-once",
        source_once["rows_read_total"] == 6 and source_once["each_segment_read_once"],
        json.dumps(source_once),
    )
    add_check(
        "blocked-branch-declares-un-unifiable",
        batch_result["blocked_branch"]["uniform_plan_feasible"] is False and batch_result["blocked_branch"]["recovery_ok"],
    )
    add_check(
        "block2-no-cross-block-borrow",
        len(block2_doc["scope_violations"]) == 0
        and block2_doc["locked_with_block1_licenses"]["summary"]["pending_count_by_machine"][MACHINE_CLOCK] == 3
        and block2_doc["locked_with_block1_licenses"]["summary"]["pending_count_by_machine"][MACHINE_DURATION] == 3,
        "second block special cells must stay pending under first-block grants",
    )
    add_check(
        "long-block-all-rows-processed",
        long_doc["row_count"] == len(long_results[MACHINE_CLOCK]) == len(long_results[MACHINE_DURATION]) == 20_006,
        f"rows={long_doc['row_count']}",
    )
    add_check("codec-driver-backed", codec.driver_backed, str(codec.driver_version))

    failed = [check for check in checks if not check["ok"]]
    summary = {
        "task": "GSB1109-PERSONAL-59928",
        "generated_python": sys.version.split()[0],
        "platform": platform.platform(),
        "clickhouse_connect_version": codec.driver_version,
        "codec_driver_backed": codec.driver_backed,
        "output_dir": str(output.resolve()),
        "checks_total": len(checks),
        "checks_passed": len(checks) - len(failed),
        "checks_failed": len(failed),
        "checks": checks,
        "main_view_summary": main_view.summary(),
        "long_block_summary": long_doc["summary"],
        "artifacts": sorted(path.name for path in output.iterdir() if path.is_file()),
    }
    write_json(output / "run_summary.json", summary)
    report = render_final_report(
        main_view=main_view,
        block2_doc=block2_doc,
        long_doc=long_doc,
        batch_result=batch_result,
        checks=checks,
        output_dir=output,
    )
    (output / "REPORT.md").write_text(report, encoding="utf-8")
    return summary
