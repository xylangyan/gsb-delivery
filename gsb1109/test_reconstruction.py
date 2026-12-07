# -*- coding: utf-8; -*-
"""GSB1109 重建合同的核验测试。

运行（在工作区根目录）::

    .venv/bin/python -m pytest gsb1109 -o addopts="" -q
"""

from __future__ import annotations

import pytest

from gsb1109.contract import (
    cursor_aggregate_rowcount,
    replay_archived_batch,
)
from gsb1109.historian import (
    candidate_orders,
    diagnose_conflict,
    enumerate_attempts,
    solve,
)
from gsb1109.reconstruct import build_report, verify_history_via_cursor
from gsb1109.scenarios import (
    SAMPLE1,
    SAMPLE2,
    SAMPLE2_CONFLICT,
    negative_zero_check,
    prewrite_rejection_check,
    run_sample1_via_real_cursor,
)

CANONICAL_S2 = ["R-A", "R-B", "S-B", "S-A"]


def test_sample1_unique_resolution():
    """样本一：唯一完整经过是 A0=0、B0=1，首批只有 A 真改。"""
    solutions = solve(SAMPLE1)
    assert len(solutions) == 1
    history = solutions[0]
    assert history.initial == {"A": 0, "B": 1}
    assert history.order == (
        "S1-B1-A",
        "S1-B1-B",
        "S1-B2-A",
        "S1-B2-B",
    )
    assert history.outcome_vector() == (1, 0, 1, 1)
    assert history.batch_totals == {"第一批": 1, "第二批": 2}
    assert history.final_stages == {"A": 3, "B": 3}

    by_pid = {step.pid: step for step in history.steps}
    assert by_pid["S1-B1-A"].changed is True
    assert (by_pid["S1-B1-A"].before, by_pid["S1-B1-A"].after) == (0, 2)
    assert by_pid["S1-B1-B"].changed is False
    assert by_pid["S1-B1-B"].before == 1
    assert (by_pid["S1-B2-A"].before, by_pid["S1-B2-A"].after) == (2, 3)
    assert (by_pid["S1-B2-B"].before, by_pid["S1-B2-B"].after) == (1, 3)

    assert verify_history_via_cursor(history)["match"] is True


def test_sample1_rejected_initial_candidates_are_exhaustive():
    """其余三种初始赋值都不能同时满足总计与终态。"""
    attempts = enumerate_attempts(SAMPLE1)
    assert len(attempts) == 4
    valid_initials = {h.initial["A"] * 10 + h.initial["B"] for h in attempts if h.valid}
    assert valid_initials == {1}  # A=0,B=1 -> 0*10+1


def test_sample1_real_cursor_executemany_readings():
    """样本一经真实 Cursor 分两批 executemany，读数与档案一致。"""
    ok = run_sample1_via_real_cursor({"A": 0, "B": 1})
    assert ok["batch1_results"] == [1, 0]
    assert ok["batch1_cursor_total"] == 1
    assert ok["batch2_results"] == [1, 1]
    assert ok["batch2_cursor_total"] == 2
    assert ok["final"] == {"A": 3, "B": 3}
    assert ok["sql_calls"] == 2

    # 反例初始（A=1,B=0）：首批总计侥幸仍是 1，但第二批全没中、终态错误。
    wrong = run_sample1_via_real_cursor({"A": 1, "B": 0})
    assert wrong["batch1_results"] == [0, 1]
    assert wrong["batch1_cursor_total"] == 1
    assert wrong["batch2_results"] == [0, 0]
    assert wrong["batch2_cursor_total"] == 0
    assert wrong["final"] == {"A": 1, "B": 2}


def test_negative_two_zero_batch_total_is_zero_and_states_distinct():
    """[-2,0] 原结果保原位；Cursor 总计 0；失败与没中是两个状态。"""
    check = negative_zero_check()
    assert check["returned_positions"] == [-2, 0]
    assert check["cursor_rowcount_total"] == 0
    states = check["slot_states"]
    assert [slot["rowcount"] for slot in states] == [-2, 0]
    assert states[0]["state"] == "failed"
    assert states[0]["key_changed"] is False
    assert states[1]["state"] == "missed"
    assert states[1]["key_changed"] is False

    returned, total = replay_archived_batch(
        [{"rowcount": -2, "error_message": "x"}, {"rowcount": 0}]
    )
    assert [r["rowcount"] for r in returned] == [-2, 0]
    assert total == 0

    # 与 cursor.py:182-189 同一读法：只累加 > -1；全负 -> -1。
    assert cursor_aggregate_rowcount([{"rowcount": -2}, {"rowcount": 0}]) == 0
    assert cursor_aggregate_rowcount([{"rowcount": -2}, {"rowcount": -2}]) == -1
    assert cursor_aggregate_rowcount([{"rowcount": 1}, {"rowcount": 0}]) == 1


def test_prewrite_validation_rejection_names_slot_and_writes_nothing():
    """点名缺键槽的校验错误在写前拒绝：异常指名、sql 零调用、台账为空。"""
    result = prewrite_rejection_check()
    assert result["raised"] is True
    assert "new_stage" in result["message"]
    assert result["sql_calls"] == 0
    assert result["store_snapshot"] == {}
    assert result["store_log"] == []


def test_sample2_has_four_valid_interleavings_one_outcome_vector():
    """样本二：6 条拓扑序中 4 套完整有效；逐笔结果唯一 (1,1,0,1)。"""
    orders = candidate_orders(SAMPLE2)
    assert len(orders) == 6

    solutions = solve(SAMPLE2)
    assert len(solutions) == 4
    expected_orders = {
        ("R-A", "S-B", "R-B", "S-A"),
        ("R-A", "S-B", "S-A", "R-B"),
        ("S-B", "R-A", "R-B", "S-A"),
        ("S-B", "R-A", "S-A", "R-B"),
    }
    assert {h.order for h in solutions} == expected_orders
    for history in solutions:
        assert history.outcome_vector() == (1, 1, 0, 1)
        assert history.initial == {"A": 0, "B": 0}
        assert history.final_stages == {"A": 2, "B": 1}
        assert history.batch_totals == {"R": 2, "S": 1}
        assert sorted(history.order) == sorted(CANONICAL_S2)
        cursor_check = verify_history_via_cursor(history)
        assert cursor_check["match"] is True
        assert cursor_check["cursor_final_stages"] == {"A": 2, "B": 1}


def test_sample2_rejected_orders_match_two_seeming_patterns():
    """两种逐笔看似可设的模式各自对应被证据否决的次序。"""
    attempts = enumerate_attempts(SAMPLE2)
    rejected = [h for h in attempts if not h.valid]
    vectors = {h.outcome_vector(): h for h in rejected}
    # S 头笔命中、后笔没中（凑 S 总计 1 的另一种逐笔分配）：
    assert (1, 1, 1, 1) in vectors
    assert any("S 批 Cursor.rowcount 记录为 1" in v for v in vectors[(1, 1, 1, 1)].violations)
    # S 两笔都没中：
    assert (1, 1, 0, 0) in vectors
    assert any("结束阶段查验不符：键 A" in v for v in vectors[(1, 1, 0, 0)].violations)


def test_sample2_conflict_receipt_is_unsat_with_order_cycle():
    """冲突回执（S 槽1 改了 B）导致无解，并报出四参数相冲次序环。"""
    assert solve(SAMPLE2_CONFLICT) == []
    diagnosis = diagnose_conflict(SAMPLE2_CONFLICT)
    assert diagnosis.valid_count == 0
    assert diagnosis.demanded_vector == (1, 1, 1, 0)
    assert diagnosis.rescue_vector_reachable is False
    assert (1, 1, 1, 0) not in diagnosis.reachable_vectors

    cycle_nodes = set(diagnosis.cycle[:-1])
    assert cycle_nodes == {"R-A", "R-B", "S-B", "S-A"}
    assert diagnosis.cycle[-1] == diagnosis.cycle[0]
    edge_set = set(diagnosis.graph_edges)
    assert {
        ("R-A", "R-B"),
        ("S-B", "S-A"),
        ("R-B", "S-B"),
        ("S-A", "R-A"),
    } <= edge_set

    assert diagnosis.receipt_satisfying_orders == [
        ("R-A", "R-B", "S-B", "S-A")
    ]
    assert any("键 A" in note for note in diagnosis.checkpoint_contradictions)


def test_report_contains_all_required_verdicts():
    report = build_report()
    for needle in [
        "完整有效经过 1 套",
        "初始阶段：{'A': 0, 'B': 1}",
        "Cursor.rowcount 汇总 = 0",
        "满足全部证据的完整经过 = 4 套",
        "穷尽求解有效经过数 = 0",
        "卡住的原次序环",
        "不得用『让 S 的 A 没中』凑总计 1",
    ]:
        assert needle in report, needle


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-o", "addopts=", "-q"]))
