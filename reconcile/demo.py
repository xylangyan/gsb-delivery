"""Scripted end-to-end demonstration of the GSB1109-PERSONAL-62277 narrative.

Runs the exact evidence sequence from the task statement against the
range-registered long archive (alpha receipts read from the real BSON stream),
records pass/fail checks for every claimed conclusion, and writes the combined
report + structured JSON + per-destination statements under ``reports/``.
"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .archive import LongArchive
from .book import EvidenceBook
from .engine import ReconciliationResult, World, solve
from .report import render_result, render_statement_with_tickets, write_json, write_text
from .scenario import (
    ALPHA_SHIFT,
    ALPHA_EXPECTED_WORLDS,
    ARCHIVE_DIR,
    BETA_SHIFT,
    FINAL_ALPHA_ACTUAL_US,
    FINAL_ALPHA_MAPPING,
    GAMMA_MIXED_GAP,
    GAMMA_SHIFT,
    GAMMA_VALID_GAP,
    OTHER_KEY,
    REPORTS_DIR,
    T1_RECEIPT_GAP,
    T2_POINT_GAP,
    TASK_ID,
    TASK_KEY,
    E1_ATTRIBUTION,
    CONTRADICTORY_GAP,
)


def world_matches(world: World, calibration: dict[str, int],
                  assignment: dict[str, str]) -> bool:
    return (world.calibration == calibration and world.assignment == assignment)


def find_world(result: ReconciliationResult, calibration: dict[str, int],
               assignment: dict[str, str]) -> World | None:
    for world in result.worlds:
        if world_matches(world, calibration, assignment):
            return world
    return None


def expected_alpha_signatures() -> set[tuple[tuple, tuple]]:
    return {
        (tuple(sorted(w["calibration"].items())),
         tuple(sorted(w["assignment"].items())))
        for w in ALPHA_EXPECTED_WORLDS
    }


class DemoRunner:
    def __init__(self, root: Path | None = None, out_dir: Path | None = None):
        self.root = root or Path(__file__).resolve().parent.parent
        self.archive_dir = self.root / "data" / "long_archive"
        self.out_dir = out_dir or (self.root / "reports")
        self.checks: list[dict[str, Any]] = []
        self.stages: list[dict[str, Any]] = []
        self.text_parts: list[str] = []

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "passed": bool(condition), "detail": detail})
        return bool(condition)

    def section(self, title: str, body: str) -> None:
        self.text_parts.append("\n" + "#" * 80 + "\n" + title + "\n" + "#" * 80 + "\n" + body)

    def run_stage(self, stage_id: str, title: str, case, tickets: list[dict],
                  gap_pairs: list[tuple[str, str]] | None = None) -> ReconciliationResult:
        result = solve(case, tickets)
        body = render_result(result, gap_pairs=gap_pairs or [("R2", "R3")])
        self.section(f"阶段 {stage_id}：{title}", body)
        self.stages.append({
            "stage": stage_id,
            "title": title,
            "evidence": tickets,
            "result": result.to_plain(),
        })
        return result

    def run(self) -> dict[str, Any]:
        archive = LongArchive.load(self.archive_dir)
        self.check("长档可按范围登记加载", len(archive.scopes()) >= 3,
                    f"scopes={archive.scopes()}")

        # ---- Alpha: four receipts read from the real BSON archive ----------
        alpha = archive.load_bundle(TASK_KEY, ALPHA_SHIFT, from_bson_receipts=True)
        ms_values = [r.bson_ms for r in alpha.ordered_receipts]
        self.check("BSON 旧收件毫秒列为 0,1,1,2", ms_values == [0, 1, 1, 2], str(ms_values))
        self.check("BSON 读取来源已标记", all(r.source.startswith("bson:") for r in alpha.receipts))

        baseline = self.run_stage(
            "0", "无补证：恢复未定状态（原档照旧读取）", alpha, [],
            gap_pairs=[("R2", "R3")])
        sigs = {
            (tuple(sorted(w.calibration.items())), tuple(sorted(w.assignment.items())))
            for w in baseline.worlds
        }
        self.check("无补证恰有 4 份可行解释", len(baseline.worlds) == 4,
                   f"count={len(baseline.worlds)}")
        self.check("4 份解释与手算全集一致", sigs == expected_alpha_signatures())
        self.check("只改一台的两种校时组合整单无解",
                   all(set(w.calibration.values()) != {-2, 0} or
                       w.calibration["jia"] == 0 or w.calibration["yi"] == 0 or
                       (w.calibration["jia"] == -2 and w.calibration["yi"] == 2)
                       for w in baseline.worlds)
                   and all(w.calibration in ({"jia": 0, "yi": 0},
                                             {"jia": -2, "yi": 2})
                           for w in baseline.worlds))
        self.check("两条 1ms 收件 R2/R3 始终是不同行",
                   all(w.assignment["R2"] != w.assignment["R3"] for w in baseline.worlds))
        gap_options = baseline.receipt_interval_options("R2", "R3")
        self.check("无补证 R3-R2 间距可能为 -998/+998", gap_options == [-998, 998],
                   str(gap_options))

        # ---- E1 attribution -------------------------------------------------
        e1_result = self.run_stage(
            "1", "补证 E1：第二收件确是甲的 501", alpha, [E1_ATTRIBUTION])
        self.check("E1 后唯一解释", len(e1_result.worlds) == 1,
                    f"count={len(e1_result.worlds)}")
        only = e1_result.worlds[0] if e1_result.worlds else None
        self.check("E1 定出 R1=乙499 R2=甲501 R3=乙1499 R4=甲1501",
                    only is not None and only.assignment == FINAL_ALPHA_MAPPING,
                    json.dumps(only.assignment if only else None, ensure_ascii=False))
        self.check("E1 定出校时两台均 +0",
                    only is not None and only.calibration == {"jia": 0, "yi": 0})
        self.check("E1 定出实际时刻 499/501/1499/1501",
                    only is not None and only.receipt_actual_us == FINAL_ALPHA_ACTUAL_US,
                    json.dumps(only.receipt_actual_us if only else None))
        self.check("E1 下 R3-R2=998µs",
                    only is not None and only.receipt_interval_us("R2", "R3") == 998)
        self.check("E1 下甲1501-乙1499=2µs",
                    only is not None and only.point_interval_us("yi/p1499", "jia/p1501") == 2)
        self.check("E1 下写回 BSON 毫秒全部一致",
                    only is not None and all(
                        only.receipt_bson_ms[r.rid] == r.bson_ms for r in alpha.receipts))

        # ---- Withdraw E1 via the evidence book ------------------------------
        book = EvidenceBook()
        book.add(E1_ATTRIBUTION)
        self.check("证据书收录 E1", len(book) == 1)
        again = solve(alpha, book.tickets)
        self.check("证据书重核与 E1 结果一致", len(again.worlds) == 1)
        withdrawn = book.withdraw("E1")
        self.check("撤回 E1 成功", withdrawn.tid == "E1" and len(book) == 0)
        restored = solve(alpha, book.tickets)
        self.check("撤回补证恢复 4 份未定状态", len(restored.worlds) == 4,
                    f"count={len(restored.worlds)}")
        self.check("撤回后解释集合与基线完全相同",
                    {(w.signature()) for w in restored.worlds} ==
                    {w.signature() for w in baseline.worlds})

        # ---- T1 only ---------------------------------------------------------
        t1_result = self.run_stage(
            "2", "间距票 T1：第三收件-第二收件=998µs（仅 T1）", alpha,
            [T1_RECEIPT_GAP], gap_pairs=[("R2", "R3")])
        self.check("仅 T1 后剩 2 份解释", len(t1_result.worlds) == 2,
                    f"count={len(t1_result.worlds)}")
        self.check("T1 保留不校时的 W1a",
                    find_world(t1_result, {"jia": 0, "yi": 0}, FINAL_ALPHA_MAPPING) is not None)
        t1_s2 = ALPHA_EXPECTED_WORLDS[3]
        self.check("T1 保留甲-2乙+2 的 W2b",
                    find_world(t1_result, t1_s2["calibration"], t1_s2["assignment"]) is not None)
        self.check("T1 淘汰 W1b/W2a（定向为 -998）",
                    find_world(t1_result, ALPHA_EXPECTED_WORLDS[1]["calibration"],
                               ALPHA_EXPECTED_WORLDS[1]["assignment"]) is None
                    and find_world(t1_result, ALPHA_EXPECTED_WORLDS[2]["calibration"],
                                   ALPHA_EXPECTED_WORLDS[2]["assignment"]) is None)
        self.check("T1 两份解释的 R3-R2 均为 +998",
                    all(w.receipt_interval_us("R2", "R3") == 998 for w in t1_result.worlds))

        # ---- T2 only ---------------------------------------------------------
        t2_result = self.run_stage(
            "3", "间距票 T2：甲1501 比 乙1499 晚 2µs（仅 T2）", alpha,
            [T2_POINT_GAP], gap_pairs=[("R2", "R3")])
        self.check("仅 T2 后剩 2 份解释（均为两台不校时）",
                    len(t2_result.worlds) == 2
                    and all(w.calibration == {"jia": 0, "yi": 0} for w in t2_result.worlds),
                    f"count={len(t2_result.worlds)}")
        self.check("T2 后两个 1ms 收件 R2/R3 仍可互换",
                    find_world(t2_result, {"jia": 0, "yi": 0},
                               FINAL_ALPHA_MAPPING) is not None
                    and find_world(t2_result, {"jia": 0, "yi": 0},
                                    ALPHA_EXPECTED_WORLDS[1]["assignment"]) is not None)
        inv_map = t2_result.invariant_assignment()
        self.check("T2 后确定 R1=乙499、R4=甲1501，R2/R3 未定",
                    inv_map.get("R1") == "yi/p499" and inv_map.get("R4") == "jia/p1501"
                    and "R2" not in inv_map and "R3" not in inv_map,
                    json.dumps(inv_map, ensure_ascii=False))
        self.check("T2 后校时选择已确定为两台 +0",
                    t2_result.invariant_calibration() == {"jia": 0, "yi": 0})

        # ---- T1 + T2 ---------------------------------------------------------
        both_result = self.run_stage(
            "4", "两张间距票同收：T1+T2 后唯一确定", alpha,
            [T1_RECEIPT_GAP, T2_POINT_GAP], gap_pairs=[("R2", "R3")])
        self.check("T1+T2 后唯一解释", len(both_result.worlds) == 1,
                    f"count={len(both_result.worlds)}")
        final_world = both_result.worlds[0] if both_result.worlds else None
        self.check("双票定出第二收件=甲501、第三收件=乙1499",
                    final_world is not None
                    and final_world.assignment == FINAL_ALPHA_MAPPING)
        self.check("双票下指定间距 R3-R2=998、甲1501-乙1499=2",
                    final_world is not None
                    and final_world.receipt_interval_us("R2", "R3") == 998
                    and final_world.point_interval_us("yi/p1499", "jia/p1501") == 2)

        # ---- Contradiction -> whole batch no solution ------------------------
        none_result = self.run_stage(
            "5", "整批无解示例：E1 与矛盾间距票 X1 同收", alpha,
            [E1_ATTRIBUTION, CONTRADICTORY_GAP])
        self.check("矛盾证据下整批无解", len(none_result.worlds) == 0 and not none_result.feasible)
        audit = {item["tid"]: item for item in none_result.diagnostics.get("ticket_audit", [])}
        self.check("无解诊断记录 X1 满足 0/1",
                    audit.get("X1", {}).get("satisfied") == 0
                    and audit.get("X1", {}).get("evaluated") == 1,
                    json.dumps(audit, ensure_ascii=False))

        # ---- Gamma 600/700 case ---------------------------------------------
        gamma = archive.load_bundle(TASK_KEY, GAMMA_SHIFT)
        gamma_base = self.run_stage(
            "6", "单机 600/700、许可 +0/+100、两张依序 1ms 收件（无补证）", gamma, [],
            gap_pairs=[("Q1", "Q2")])
        self.check("Gamma 有 2 份解释（两种校时）", len(gamma_base.worlds) == 2,
                    f"count={len(gamma_base.worlds)}")
        self.check("Gamma 对应唯一：Q1=丁600 Q2=丁700",
                    all(w.assignment == {"Q1": "ding/p600", "Q2": "ding/p700"}
                        for w in gamma_base.worlds))
        self.check("Gamma 校时两可：+0 与 +100",
                    {w.calibration["ding"] for w in gamma_base.worlds} == {0, 100})
        self.check("Gamma 对应已确定但单个时刻未知",
                    gamma_base.invariant_assignment() ==
                    {"Q1": "ding/p600", "Q2": "ding/p700"}
                    and gamma_base.invariant_receipt_us() == {})
        self.check("Gamma 后一点始终晚 100µs（间距已确定）",
                    gamma_base.receipt_interval_options("Q1", "Q2") == [100])
        gamma_g1 = solve(gamma, [GAMMA_VALID_GAP])
        self.check("Gamma 合法同校时间距票 +100 不消除任何校时可能",
                    len(gamma_g1.worlds) == 2)
        gamma_bad = solve(gamma, [GAMMA_MIXED_GAP])
        self.check("Gamma 跨校时混算的伪差值票 200 导致整批无解",
                    len(gamma_bad.worlds) == 0)
        self.section("阶段 7：Gamma 跨校时混算防护（伪差值票 G2=200）",
                     render_result(gamma_bad, gap_pairs=[("Q1", "Q2")]))
        self.stages.append({"stage": "7", "title": "Gamma 混算伪票无解",
                            "evidence": [GAMMA_MIXED_GAP], "result": gamma_bad.to_plain()})

        # ---- Isolation across scopes ----------------------------------------
        scopes = archive.scopes()
        self.check("长档登记至少 3 个互不关连范围", len(scopes) >= 3, str(scopes))
        beta = archive.load_bundle(OTHER_KEY, BETA_SHIFT)
        beta_result = solve(beta, [])
        all_scope_results = []
        for key, shift in scopes:
            bundle = archive.load_bundle(key, shift)
            all_scope_results.append((key, shift, solve(bundle, [])))
        alpha_world_devices = {did for w in baseline.worlds for did in w.calibration}
        self.check("Alpha 解释不含未参与本班的丙设备",
                    alpha_world_devices == {"jia", "yi"}, str(alpha_world_devices))
        self.check("Beta 独立对账且含丙设备",
                    len(beta_result.worlds) >= 1
                    and all(set(w.calibration) == {"bing"} for w in beta_result.worlds))
        self.check("各范围分别枚举、未铺成跨班校时大表",
                    len(all_scope_results) == len(scopes)
                    and all(len(r.worlds) <= 4 for _, _, r in all_scope_results))
        self.section("阶段 8：长档范围登记与班次/设备隔离",
                    "登记范围:\n" + "\n".join(
                        f"  - {item['business_key']}/{item['shift_id']}: "
                        f"收件范围 {item['receipt_ranges']}、测点范围 {item['point_ranges']}、"
                        f"BSON 范围 {item['bson_ranges']}、设备 {item['devices']}"
                        for item in archive.describe())
                    + "\n\n各范围独立可行解释数: "
                    + ", ".join(f"{k}/{s}={len(r.worlds)}" for k, s, r in all_scope_results)
                    + "\n")

        # ---- Persist reports --------------------------------------------------
        self.out_dir.mkdir(parents=True, exist_ok=True)
        checks_summary = {
            "task": TASK_ID,
            "total_checks": len(self.checks),
            "passed": sum(1 for c in self.checks if c["passed"]),
            "failed": [c for c in self.checks if not c["passed"]],
            "checks": self.checks,
        }
        header = (
            "GSB1109-PERSONAL-62277 本机对账入口 · 脚本化叙事核验报告\n"
            f"检查项 {checks_summary['passed']}/{checks_summary['total_checks']} 通过\n"
            + ("全部断言通过\n" if not checks_summary["failed"] else
               "存在失败断言: " + json.dumps(checks_summary["failed"], ensure_ascii=False) + "\n")
            + "\n")
        report_text = header + "\n".join(self.text_parts) + "\n"
        report_path = write_text(self.out_dir / "gsb1109-62277-demo.txt", report_text)
        json_path = write_json(self.out_dir / "gsb1109-62277-result.json", {
            "checks": checks_summary,
            "stages": self.stages,
            "archive_scopes": archive.describe(),
        })

        statements_dir = self.out_dir / "statements"
        final_statement = render_statement_with_tickets(
            alpha, final_world, [T1_RECEIPT_GAP, T2_POINT_GAP])
        write_text(statements_dir / "alpha-final-W1-对账单.txt", final_statement)
        write_json(statements_dir / "alpha-final-W1-对账单.json",
                   final_world.to_plain(alpha))
        for index, world in enumerate(gamma_base.worlds, start=1):
            stmt = render_statement_with_tickets(gamma, world, [GAMMA_VALID_GAP])
            write_text(statements_dir / f"gamma-600-700-去向{index}-对账单.txt", stmt)
            write_json(statements_dir / f"gamma-600-700-去向{index}-对账单.json",
                       world.to_plain(gamma))

        return {
            "checks": checks_summary,
            "report_path": str(report_path),
            "json_path": str(json_path),
            "statements_dir": str(statements_dir),
            "report_text": report_text,
        }
