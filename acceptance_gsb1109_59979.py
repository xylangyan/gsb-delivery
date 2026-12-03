#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GSB1109-PERSONAL-59979 验货台盘点 —— 验收记录脚本。

按题给顺序重放全部硬性验收点，并记录三个阶段实际访问的采样规模：
  1. 首次登记整批（training seal 来自 JenksNaturalBreaks.fit([0,2,10,12], 2)）；
  2. 第三个原号单点更正为 2，以及同一份更正的重送（幂等）；
  3. 更正后按站级全局提交序号反查历史窗。

运行： .venv/bin/python acceptance_gsb1109_59979.py
退出码非 0 表示有验收点未通过。
"""
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from jenkspy import (  # noqa: E402
    BreakSeal,
    CountedBatch,
    InspectionDesk,
    JenksNaturalBreaks,
)

CHECKS = []


def check(name, condition, detail=""):
    CHECKS.append((name, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail else ""))
    if not condition:
        raise SystemExit(f"验收未通过: {name} {detail}")


def main():
    print("=" * 72)
    print("GSB1109-PERSONAL-59979 验货台分档盘点验收")
    print("=" * 72)

    jnb = JenksNaturalBreaks(n_classes=2)
    jnb.fit([0, 2, 10, 12])
    seal = jnb.seal()
    print(f"训练签章: breaks={list(jnb.breaks_)} inner_breaks={list(jnb.inner_breaks_)}")
    print(f"签章指纹: {seal.seal_id} {seal.signature} verify={seal.verify()}")
    check("内侧断点恰为 2", list(jnb.inner_breaks_) == [2])
    check("等于 2 入较低档", int(jnb.predict(2)) == 0 and seal.label_of(2) == 0)
    check("超训练范围有穷值照旧 predict 分派",
          seal.label_of(100) == int(jnb.predict(100)) == 1
          and seal.label_of(-5) == int(jnb.predict(-5)) == 0)

    desk = InspectionDesk()

    # ---- 阶段一：首次登记整批，记录实际采样访问规模 -----------------------
    batch = CountedBatch([0, 4, 8, 12])
    ledger = desk.register_station("YANHUO-1", batch, seal=seal)
    register_scale = batch.reads
    print(f"\n[阶段1] 首次登记整批 n={len(batch)}，计数源实际被读取次数={register_scale}")
    check("首次登记访问整批全部采样", register_scale == 4, f"reads={register_scale}")

    report1 = desk.audit("YANHUO-1", 1, 4)
    print("\n--- 验收窗一: 原号 1..4 实际值 [0, 4, 8, 12] ---")
    print(report1.format_text())
    check("两档人数 1 和 3", report1.counts == (1, 3), f"counts={report1.counts}")
    check("整窗平方差 80", report1.total_ss == 80.0, f"total={report1.total_ss}")
    check("组内合计 32", report1.within_ss == 32.0, f"within={report1.within_ss}")
    check("比例 3/5", report1.ratio == 3 / 5 and report1.ratio_fraction == (3, 5),
          f"ratio={report1.ratio} fraction={report1.ratio_fraction}")
    check("每档首个实际原号 (1,2)", report1.first_original_numbers == (1, 2),
          f"firsts={report1.first_original_numbers}")
    check("结果可回查签章/区间/被核原号",
          report1.seal.signature == seal.signature
          and report1.interval == (1, 4)
          and report1.audited_original_numbers == (1, 2, 3, 4))

    first_two_before = desk.audit("YANHUO-1", 1, 2)
    check("只查前两号 [0,4] -> 人数 (1,1), SS 8, 比例 1",
          first_two_before.counts == (1, 1)
          and first_two_before.total_ss == 8.0
          and first_two_before.ratio == 1.0)

    # ---- 阶段二：单点更正（原号 3 -> 2，修订号 1）与同份重送 ---------------
    print("\n[阶段2] 更正原号 3: 8 -> 2 (revision=1)")
    receipt = desk.correct("YANHUO-1", 3, 2, revision=1)
    print(f"  更正回执: {receipt}")
    correction_source_reads = batch.reads - register_scale
    resend = desk.correct("YANHUO-1", 3, 2, revision=1)
    print(f"  同一份重送: duplicate={resend.duplicate} seq={resend.seq} "
          f"（当前站级序号仍为 {ledger.seq}）")
    check("更正跨档 1->0", receipt.crossed_bin and (receipt.old_bin, receipt.new_bin) == (1, 0))
    check("重送同一份幂等不改结果", resend.duplicate and resend.seq == receipt.seq
          and ledger.seq == 2)
    check("单点更正不重读整批数据源", correction_source_reads == 0,
          f"source_reads_delta={correction_source_reads}")
    phase2_totals = dict(ledger.access.totals)
    phase2_seq = ledger.seq

    report2 = desk.audit("YANHUO-1", 1, 4)
    print("\n--- 验收窗二: 更正后 [0, 4, 2, 12] ---")
    print(report2.format_text())
    check("更正后两档各 2 条", report2.counts == (2, 2), f"counts={report2.counts}")
    check("整窗平方差 83", report2.total_ss == 83.0, f"total={report2.total_ss}")
    check("组内合计 34", report2.within_ss == 34.0, f"within={report2.within_ss}")
    check("比例 49/83", report2.ratio == 49 / 83 and report2.ratio_fraction == (49, 83),
          f"ratio={report2.ratio} fraction={report2.ratio_fraction}")
    check("更正后每档首个原号仍为 (1,2)", report2.first_original_numbers == (1, 2))

    first_two_after = desk.audit("YANHUO-1", 1, 2)
    check("只查前两号结果不变",
          first_two_after.to_dict()["bins"] == first_two_before.to_dict()["bins"]
          and first_two_after.total_ss == first_two_before.total_ss)

    # ---- 恒定区间 [4,4]：不给 NaN -----------------------------------------
    desk.register_station("CONST-44", CountedBatch([4, 4]), seal=seal)
    const_report = desk.audit("CONST-44", 1, 2)
    const_json = json.loads(const_report.to_json())
    print("\n--- 恒定区间 [4, 4] ---")
    print(const_report.format_text())
    check("恒定窗比例为 None 且状态为 constant_window",
          const_report.ratio is None and const_report.ratio_status == "constant_window")
    check("JSON 中比例为 null 且无 NaN 浮点",
          const_json["explained_ratio"] is None
          and not any(isinstance(v, float) and math.isnan(v) for v in [const_report.ratio]))

    # ---- 空窗：另一种无比例原因 -------------------------------------------
    empty_report = desk.audit("CONST-44", 5, 9)
    check("全窗无值状态为 empty_window 且比例为 None",
          empty_report.ratio is None and empty_report.ratio_status == "empty_window")

    # ---- 交接摘录 vs 当前结果 ---------------------------------------------
    excerpt = desk.save_handoff("YANHUO-1", 1, 4, label="交接摘录-验收点")
    desk.correct("YANHUO-1", 2, 9, revision=1)
    current_after = desk.audit("YANHUO-1", 1, 4)
    check("交接摘录冻结在 49/83", excerpt.report.ratio_fraction == (49, 83) and excerpt.verify())
    check("当前结果随新更正变化且与摘录可区分",
          current_after.seq == 3 and excerpt.saved_seq == 2
          and excerpt.report.ratio_fraction == (49, 83))
    roundtrip = type(excerpt).from_json(excerpt.to_json())
    check("交接摘录 JSON 往返且指纹有效", roundtrip.verify()
          and roundtrip.report.ratio_fraction == (49, 83))

    # ---- 阶段三：更正后历史反查（站级全局序号） ---------------------------
    hist_seq1 = desk.audit("YANHUO-1", 1, 4, as_of_seq=1)
    hist_seq2 = desk.audit("YANHUO-1", 1, 4, as_of_seq=2)
    print("\n[阶段3] 站级全局提交序号历史反查:")
    print(f"  seq=1 (登记态): counts={hist_seq1.counts} "
          f"SS=({hist_seq1.total_ss},{hist_seq1.within_ss}) ratio={hist_seq1.ratio_fraction} "
          f"tree_visits={hist_seq1.access['tree_nodes_visited']}")
    print(f"  seq=2 (更正态): counts={hist_seq2.counts} "
          f"SS=({hist_seq2.total_ss},{hist_seq2.within_ss}) ratio={hist_seq2.ratio_fraction} "
          f"tree_visits={hist_seq2.access['tree_nodes_visited']}")
    check("历史 seq=1 回查得到 3/5 验收态",
          hist_seq1.counts == (1, 3) and hist_seq1.ratio_fraction == (3, 5))
    check("历史 seq=2 回查得到 49/83 更正态",
          hist_seq2.counts == (2, 2) and hist_seq2.ratio_fraction == (49, 83))
    check("历史回查不重读计数源", batch.reads == register_scale)

    # ---- 跨档更正改变档首号 + 相邻站点隔离 + 大偏移稳定 --------------------
    desk2 = InspectionDesk()
    desk2.register_station("ST-A", [0, 10, 1, 12, 3], seal=seal)
    desk2.register_station("ST-B", [5, 0, 7, 1, 9], seal=seal)
    cross = desk2.correct("ST-A", 1, 20, revision=1)
    a_before = desk2.audit("ST-A", 1, 5, as_of_seq=1)
    a_after = desk2.audit("ST-A", 1, 5, as_of_seq=2)
    b_now = desk2.audit("ST-B", 1, 5)
    check("跨档更正造成档首编号改变 (1,2)->(3,1)",
          cross.crossed_bin and a_before.first_original_numbers == (1, 2)
          and a_after.first_original_numbers == (3, 1))
    check("相邻两站原号都从 1 起且更正互不串档",
          b_now.first_original_numbers == (2, 1) and desk2.get_station("ST-B").seq == 1)

    offset = 10**12
    offset_seal = BreakSeal.from_breaks([offset, offset + 2, offset + 12])
    desk3 = InspectionDesk()
    desk3.register_station("OFFSET", [offset + v for v in (0, 4, 2, 12)], seal=offset_seal)
    off_report = desk3.audit("OFFSET", 1, 4)
    check("大公共偏移下组内平方差不消零 (83/34, 49/83)",
          off_report.total_ss == 83.0 and off_report.within_ss == 34.0
          and off_report.ratio_fraction == (49, 83)
          and off_report.within_group_ss == (2.0, 32.0))

    # ---- 访问规模记录汇总 -------------------------------------------------
    access_record = {
        "phase_1_first_registration": {
            "station": "YANHUO-1",
            "batch_size": 4,
            "counting_source_sample_reads": register_scale,
            "ledger_register_samples": ledger.access.totals["registration_samples_read"],
        },
        "phase_2_single_point_correction_and_resend": {
            "correction_source_sample_reads_delta": correction_source_reads,
            "ledger_correction_slot_accesses": phase2_totals["correction_slot_accesses"],
            "resend_duplicates": phase2_totals["resend_duplicates"],
            "station_global_seq_after_resend": phase2_seq,
        },
        "phase_3_historical_reverse_query": {
            "counting_source_sample_reads_total": batch.reads,
            "historical_tree_nodes_visited": hist_seq2.access["tree_nodes_visited"],
            "current_tree_nodes_visited_total": ledger.access.totals["audit_tree_nodes_visited"],
            "historical_tree_nodes_visited_total": ledger.access.totals[
                "historical_audit_tree_nodes_visited"
            ],
        },
    }
    print("\n" + "=" * 72)
    print("实际访问采样规模记录:")
    print(json.dumps(access_record, ensure_ascii=False, indent=2))
    print("=" * 72)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print(f"验收完成: {passed}/{len(CHECKS)} 项通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
