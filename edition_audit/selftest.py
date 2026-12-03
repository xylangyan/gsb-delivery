# -*- coding: utf-8 -*-
"""Zero-dependency narrative self-checks for the delivered ledger.

Run with ``python -m edition_audit selftest`` or via the test suite.
These assertions encode the exact 小样 timeline and the formal batch
scenario from the task statement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List

from .approve import assess_pair, assess_pair_checkpoints
from .isbn import normalize_isbn
from .ledger import Ledger
from .task import run_order_task


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


A = "9780826497529"
A10 = "0826497527"
B = "9780132350884"
C = "9780201616224"

D = "9780321888884"
E = "9780134685991"
F = "9780596517748"
M = "9787121363450"
N = "9780012345672"


def _check(name: str, predicate: bool, detail: str = "") -> CheckResult:
    return CheckResult(name=name, ok=bool(predicate), detail=detail)


def _sample_checks() -> List[CheckResult]:
    results: List[CheckResult] = []
    ledger = Ledger.load("sample")

    results.append(
        _check(
            "ISBN-10 等价写法经 isbnlib 并入 ISBN-13",
            normalize_isbn(A10) == A and normalize_isbn(B and "0132350882") == B
            and normalize_isbn("020161622X") == C,
            f"{A10} -> {normalize_isbn(A10)}",
        )
    )

    initial_ab = assess_pair(ledger, A, B, state="original")
    red_path = initial_ab.source_paths.get("red")
    red_receipts = set(red_path.receipt_ids) if red_path else set()
    results.append(
        _check(
            "初始 A-B 双来源核准（红+蓝）",
            initial_ab.approved
            and initial_ab.witness_sources == ["blue", "red"],
            f"sources={initial_ab.witness_sources}",
        )
    )
    results.append(
        _check(
            "红目录 ISBN-10 出口回执仍是红家 A-B 原凭据且不新增来源",
            red_receipts
            == {"R-RED-A-AB-001", "R-RED-A-AB-I10-002"},
            f"red receipts={sorted(red_receipts)}",
        )
    )

    initial_bc = assess_pair(ledger, B, C, state="original")
    results.append(
        _check(
            "初始 B-C 由蓝+绿双来源核准，红空回执不产生边",
            initial_bc.approved
            and initial_bc.witness_sources == ["blue", "green"],
            f"sources={initial_bc.witness_sources}",
        )
    )

    initial_ac = assess_pair(ledger, A, C, state="original")
    results.append(
        _check(
            "初始 A-C 仅蓝家有整链：不核准，但归并显示连通",
            (not initial_ac.approved)
            and initial_ac.witness_sources == ["blue"]
            and initial_ac.display_connected,
            f"sources={initial_ac.witness_sources}, display={initial_ac.display_connected}",
        )
    )

    missing = ledger.missing_slots()
    empty_ids = {r.receipt_id for r in ledger.empty_receipts()}
    results.append(
        _check(
            "缺一份回执与已交空回执分开记账",
            len(missing) == 1 and missing[0].slot_id == "E-GREEN-A-001"
            and "R-RED-B-EMPTY-003" in empty_ids,
            f"missing={[s.slot_id for s in missing]}, empty={sorted(empty_ids)}",
        )
    )

    after_red = assess_pair(ledger, A, C, state="K-RED-B-ADD-C-001")
    red_ac = after_red.source_paths.get("red")
    results.append(
        _check(
            "红勘误添 C 后 A-C 获蓝、红各一条源内路径而核准",
            after_red.approved
            and after_red.witness_sources == ["blue", "red"]
            and red_ac is not None
            and {"R-RED-A-AB-001", "R-RED-B-BC-ERR-007"} <= set(red_ac.receipt_ids),
            f"sources={after_red.witness_sources}, red chain={red_ac.receipt_ids if red_ac else None}",
        )
    )

    final_ac = assess_pair(ledger, A, C, state="current")
    results.append(
        _check(
            "撤销蓝 A-B 后 A-C 只剩红家路径：撤回核准",
            (not final_ac.approved)
            and final_ac.witness_sources == ["red"],
            f"sources={final_ac.witness_sources}, status={final_ac.status}",
        )
    )
    results.append(
        _check(
            "撤销蓝 A-B 后 A-C 仍连在显示归并结果里",
            final_ac.display_connected,
            f"display_path={[n for n in final_ac.display_path.nodes] if final_ac.display_path else None}",
        )
    )

    final_ab = assess_pair(ledger, A, B, state="current")
    final_bc = assess_pair(ledger, B, C, state="current")
    blue_bc = final_bc.source_paths.get("blue")
    results.append(
        _check(
            "撤销只影响蓝 A-B：A-B 降为红单来源，B-C 仍三来源核准且蓝 B-C 凭据保留",
            (not final_ab.approved) and final_ab.witness_sources == ["red"]
            and final_bc.approved
            and final_bc.witness_sources == ["blue", "green", "red"]
            and blue_bc is not None
            and "R-BLUE-B-BC-005" in blue_bc.receipt_ids
            and "R-BLUE-A-AB-004" not in blue_bc.receipt_ids,
            f"AB={final_ab.witness_sources}; BC={final_bc.witness_sources}",
        )
    )

    history = assess_pair_checkpoints(ledger, A, C)
    withdrawn = [h for h in history if h["change_from_previous"] == "approval_withdrawn"]
    revoke_cp = [h for h in history if h["checkpoint"] == "K-BLUE-REVOKE-AB-002"]
    results.append(
        _check(
            "检查点历史记录 A-C 在蓝撤销单处撤回及依据",
            len(withdrawn) == 1 and revoke_cp and revoke_cp[0]["approved"] is False
            and revoke_cp[0]["witness_sources"] == ["red"],
            f"history={[(h['checkpoint'], h['change_from_previous']) for h in history]}",
        )
    )

    report = run_order_task(ledger, "K-BLUE-REVOKE-AB-002")
    wac = next(d for d in report.pair_diffs if d.pair.pair_id == "W-AC")
    results.append(
        _check(
            "recheck 改单只复核牵涉关注对并给出撤回差异",
            wac.changed and wac.change_kind == "approval_withdrawn"
            and report.scope["superseded_receipt_ids"] == ["R-BLUE-A-AB-004"],
            f"W-AC kind={wac.change_kind}",
        )
    )
    return results


def _formal_checks() -> List[CheckResult]:
    results: List[CheckResult] = []
    ledger = Ledger.load("formal")
    report = run_order_task(ledger, "BATCH-AUTH-20261204-01")

    results.append(
        _check(
            "批量任务增量范围只含甲、乙来源，跳过丁目录 W-MN",
            set(report.recomputed_sources) == {"jia", "yi"}
            and report.skipped_pair_ids == ["W-MN"]
            and set(report.rechecked_pair_ids) == {"W-DE", "W-DF"}
            and "ding" in report.reused_sources,
            f"recomputed={report.recomputed_sources}, skipped={report.skipped_pair_ids}, reused={report.reused_sources}",
        )
    )

    wde = next(d for d in report.pair_diffs if d.pair.pair_id == "W-DE")
    after_jia_de = wde.after.source_paths["jia"]
    results.append(
        _check(
            "W-DE 批后仍双来源核准；甲 MARC 回执移除而 CSV 原回执保住同边",
            wde.before.approved and wde.after.approved
            and wde.change_kind == "witnesses_changed"
            and set(after_jia_de.receipt_ids) == {"R-JIA-DE-CSV-2002"}
            and "yi" in wde.after.witness_sources,
            f"kind={wde.change_kind}, jia={after_jia_de.receipt_ids}, "
            f"sources_after={wde.after.witness_sources}",
        )
    )

    wdf = next(d for d in report.pair_diffs if d.pair.pair_id == "W-DF")
    results.append(
        _check(
            "W-DF 合并替换前双来源核准，合并后真断开并撤回核准",
            wdf.before.approved
            and wdf.before.witness_sources == ["jia", "yi"]
            and (not wdf.after.approved)
            and wdf.after.witness_sources == []
            and not wdf.after.display_connected
            and wdf.change_kind == "approval_withdrawn",
            f"before={wdf.before.witness_sources}, after={wdf.after.witness_sources}, "
            f"display_after={wdf.after.display_connected}",
        )
    )

    probe_by_receipt = {p.superseded_receipt_id: p for p in report.probes if p.pair_id == "W-DF"}
    p_jia = probe_by_receipt.get("R-JIA-DF-CSV-2009")
    p_yi = probe_by_receipt.get("R-YI-DF-JSON-4010")
    results.append(
        _check(
            "两条 D-F 回执分别单撤其一都还有路",
            p_jia is not None and p_jia.route_remains and p_jia.remaining_sources == ["yi"]
            and p_yi is not None and p_yi.route_remains and p_yi.remaining_sources == ["jia"],
            f"jia-remove={p_jia.to_dict() if p_jia else None}; yi-remove={p_yi.to_dict() if p_yi else None}",
        )
    )

    wmn = next(d for d in report.pair_diffs if d.pair.pair_id == "W-MN")
    results.append(
        _check(
            "范围外 W-MN 不重算且状态不变（丁目录未被遍历）",
            not wmn.recomputed and not wmn.changed
            and wmn.before.status == "single_source",
            f"recomputed={wmn.recomputed}, status={wmn.before.status}",
        )
    )

    results.append(
        _check(
            "批量原子生效：任务不持久化任何逐笔签发状态更新",
            report.atomic and report.persisted_status_updates == [],
        )
    )

    # Immutability: running the task does not mutate the ledger's facts.
    base_before = {r.receipt_id: (r.signed, len(r.returned_isbns)) for r in ledger.base_receipts}
    run_order_task(ledger, "BATCH-AUTH-20261204-01")
    base_after = {r.receipt_id: (r.signed, len(r.returned_isbns)) for r in ledger.base_receipts}
    results.append(
        _check("任务前后底层回执事实保持不变", base_before == base_after),
    )
    return results


def run_self_checks() -> List[CheckResult]:
    return _sample_checks() + _formal_checks()


def main() -> int:
    results = run_self_checks()
    failed = [r for r in results if not r.ok]
    for check in results:
        print(f"[{'PASS' if check.ok else 'FAIL'}] {check.name} -- {check.detail}")
    print(f"\n{len(results) - len(failed)}/{len(results)} self-checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
