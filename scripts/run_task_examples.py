#!/usr/bin/env python3
"""Build the worked volumes, solve every task receipt, reconcile and summarise.

Run from the workspace root (the script also chdir's to the repository root)::

    .venv/bin/python scripts/run_task_examples.py

Outputs land in ``task/out/``:

* ``<sheet>.manifest.json`` - full reviewable attribution manifest
* ``<sheet>.csv`` - one row per station with trace/header/sample references
* ``<sheet>.reconciliation.json`` - frozen-Segpy re-read audit
* ``SUMMARY.md`` - human-readable hand-over list and narrative checks
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from trace_attribution import (  # noqa: E402
    load_receipt, reconcile_manifest, run_attribution,
    write_manifest_csv, write_manifest_json, write_reconciliation_report)
from trace_attribution.fixtures import build_all_fixtures  # noqa: E402
import segpy  # noqa: E402

DATA_DIR = ROOT / "task" / "data"
SHEET_DIR = ROOT / "task" / "sheets"
OUT_DIR = ROOT / "task" / "out"

# Explicit scenario order follows the narrative in the task statement.
SCENARIOS = [
    ("sheet_joint4.json", "small4.segy",
     {"jia": [0, 3], "yi": [1, 2]}),
    ("sheet_joint5.json", "small5.segy",
     {"jia": [0, 3], "yi": [1, 2]}),
    ("sheet_restricted5.json", "small5.segy",
     {"jia": [0, 1], "yi": [3, 4]}),
    ("sheet_optional5.json", "small5.segy",
     {"jia": [0, 3], "yi": [1, 2]}),
    ("sheet_optional_blocked4.json", "small4.segy", None),
    ("sheet_conflict_unique10.json", "small4.segy", None),
    ("sheet_order_conflict5.json", "small5.segy", None),
    ("sheet_long.json", "long_repeat.segy",
     {"jia": [0, 30, 130], "yi": [31, 131, 230]}),
]


def _station_assignment(manifest: dict, voyage_id: str) -> list:
    return [row["trace_number"] for row in manifest["stations"]
            if row["voyage_id"] == voyage_id and row["status"] == "signed"]


def _fmt_range(sample: dict | None) -> str:
    if not sample:
        return "-"
    return "[{start},{end}) samples / bytes [{bs},{be})".format(
        start=sample["sample_index_start"], end=sample["sample_index_end"],
        bs=sample["sample_byte_offset_start"], be=sample["sample_byte_offset_end"])


def _format_ranges(ranges: list[list[int]]) -> str:
    if not ranges:
        return "无"
    return ", ".join("[{},{}]".format(lo, hi) for lo, hi in ranges)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fixtures = build_all_fixtures(DATA_DIR)
    print("fixtures:", {k: str(Path(v).relative_to(ROOT)) for k, v in fixtures.items()})

    summary_lines: list[str] = []
    checks: list[tuple[str, bool, str]] = []
    reconciliation_index: dict[str, dict] = {}

    summary_lines.append("# GSB1109-PERSONAL-60129 补测归属清单（Segpy 复核）\n")
    summary_lines.append("")
    summary_lines.append("生成命令：`.venv/bin/python scripts/run_task_examples.py`")
    summary_lines.append("工具：`trace_attribution` %s + 冻结 Segpy %s；物理道号从零开始，区间均为闭区间。"
                         % (_tool_version(), segpy.__version__))
    summary_lines.append("归属规则：一个物理道只实领一次；每条航线站内匹配道号严格递增；"
                         "先最大化可签可选站，再选已领物理道号排序后字典序最早的一套。\n")

    for sheet_name, segy_name, expected in SCENARIOS:
        sheet_path = SHEET_DIR / sheet_name
        sheet_rel = "task/sheets/" + sheet_name
        segy_rel = "task/data/" + segy_name
        receipt = load_receipt(sheet_path)
        manifest = run_attribution(segy_rel, receipt, receipt_path=sheet_rel)

        stem = sheet_name[:-5]
        manifest_path = OUT_DIR / (stem + ".manifest.json")
        csv_path = OUT_DIR / (stem + ".csv")

        signed = [row for row in manifest["stations"] if row["status"] == "signed"]
        if signed:
            report = reconcile_manifest(segy_rel, manifest)
        else:
            num_traces = manifest["segy"]["num_physical_traces"]
            report = reconcile_manifest(segy_rel, manifest,
                                        traces=list(range(num_traces)))
        manifest["reconciliation"] = {
            "all_checks_passed": report["all_checks_passed"],
            "selected_trace_numbers": report["selected_trace_numbers"],
            "report_file": stem + ".reconciliation.json",
        }
        write_manifest_json(manifest, manifest_path)
        write_manifest_csv(manifest, csv_path)
        report_path = OUT_DIR / (stem + ".reconciliation.json")
        write_reconciliation_report(report, report_path)
        reconciliation_index[stem] = {
            "all_checks_passed": report["all_checks_passed"],
            "reconciled_traces": report["selected_trace_numbers"],
        }

        title = receipt.document_note if hasattr(receipt, "document_note") else ""
        summary_lines.append("\n## %s\n" % sheet_name)
        note = _sheet_note(sheet_path)
        if note:
            summary_lines.append("> %s\n" % note)
        summary_lines.append("体积：`%s`（%d 道，%s，%d 字节/样本）；状态：**%s**；"
                             "必交 %d/%d，可选 %d/%d；对账重读 %d 道，all_checks_passed=%s。\n"
                             % (segy_rel, manifest["segy"]["num_physical_traces"],
                                manifest["segy"]["sample_type"],
                                manifest["segy"]["bytes_per_sample"],
                                manifest["status"],
                                manifest["objective"]["mandatory_signed"],
                                manifest["objective"]["mandatory_total"],
                                manifest["objective"]["optional_signed"],
                                manifest["objective"]["optional_total"],
                                len(report["traces"]), report["all_checks_passed"]))

        summary_lines.append("| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |")
        summary_lines.append("|---|---|---|---|---|---|---|---|")
        for row in manifest["stations"]:
            sample = row.get("sample_range")
            header_offset = row["trace_header_offset"] if row["trace_header_offset"] is not None else "-"
            trace_number = row["trace_number"] if row["trace_number"] is not None else "-"
            summary_lines.append("| %s | %s | %s | %s | %s | %s | %s | %d |" % (
                row["voyage_id"], row["station_id"],
                "是" if row["required"] else "否", row["status"],
                trace_number, header_offset, _fmt_range(sample),
                row["candidate_trace_count"]))

        seq_lines = []
        for seq in manifest["voyage_sequences"]:
            seq_lines.append("  - %s 匹配序 %s（严格递增=%s）" % (
                seq["voyage_id"], seq["trace_numbers_in_order"],
                seq["strictly_increasing"]))
        summary_lines.append("\n航线递增校验：\n%s\n" % "\n".join(seq_lines))
        unclaimed_text = _format_ranges(manifest.get("unclaimed_trace_ranges", []))
        summary_lines.append("道唯一性：`%s`（one_physical_trace_claimed_once=%s）；未领道区间：%s。\n" % (
            manifest["trace_claim_check"]["claimed_trace_numbers_in_receipt_order"],
            manifest["trace_claim_check"]["one_physical_trace_claimed_once"],
            unclaimed_text))

        dead_end = manifest["diagnostics"]["dead_end"]
        if dead_end:
            summary_lines.append("**卡住证据**：%s / %s — %s" % (
                dead_end["stuck_voyage_id"], dead_end["stuck_station_id"],
                dead_end["summary"]))
            for cand in dead_end["candidate_evidence"]:
                if cand["blocked"]:
                    kinds = "; ".join(b["detail"] for b in cand["blockers"])
                    summary_lines.append("  - 候选第 %s 道：%s" % (cand["trace_number"], kinds))
            summary_lines.append("")

        for skipped in manifest["diagnostics"]["skipped_optional"]:
            summary_lines.append("**可选缺交**：%s / %s（候选 %d）：%s\n" % (
                skipped["voyage_id"], skipped["station_id"],
                skipped.get("candidate_count"), skipped["reason"]))

        if expected is not None:
            for voyage_id, expected_sequence in expected.items():
                got = _station_assignment(manifest, voyage_id)
                passed = got == expected_sequence
                checks.append((sheet_name + ":" + voyage_id, passed,
                               "expected=%s got=%s" % (expected_sequence, got)))
                summary_lines.append("预期核对 `%s`：期望 %s，实交 %s → **%s**\n" % (
                    voyage_id, expected_sequence, got, "PASS" if passed else "FAIL"))
        checks.append((sheet_name + ":reconcile", report["all_checks_passed"],
                       "re-read traces %s" % report["selected_trace_numbers"]))

    (OUT_DIR / "reconciliation_index.json").write_text(
        json.dumps(reconciliation_index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")

    summary_lines.append("\n## 验收核对汇总\n")
    summary_lines.append("| 检查项 | 结果 | 证据 |")
    summary_lines.append("|---|---|---|")
    all_pass = True
    for name, passed, detail in checks:
        all_pass &= passed
        summary_lines.append("| %s | %s | %s |" % (name, "PASS" if passed else "FAIL", detail))
    summary_lines.append("\n总体：**%s**\n" % ("ALL CHECKS PASSED" if all_pass else "FAILURES PRESENT"))

    (OUT_DIR / "SUMMARY.md").write_text("\n".join(summary_lines), encoding="utf-8")
    print("wrote", OUT_DIR / "SUMMARY.md")
    print("checks:", "ALL PASS" if all_pass else "FAIL")
    return 0 if all_pass else 1


def _tool_version() -> str:
    try:
        from trace_attribution import __version__ as version
        return version
    except Exception:
        return "unknown"


def _sheet_note(sheet_path: Path) -> str:
    try:
        doc = json.loads(sheet_path.read_text(encoding="utf-8"))
        return str(doc.get("note", "")).strip()
    except Exception:
        return ""


if __name__ == "__main__":
    raise SystemExit(main())
