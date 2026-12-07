# -*- coding: utf-8; -*-
"""题面案卷：样本一、``[-2, 0]`` 读法核验、样本二及冲突回执变体。

所有数字与次序均逐字来自任务陈述；本模块只做结构化编码与执行，
不额外假定题面之外的次序或远端行为。
"""

from __future__ import annotations

from typing import Any

from .contract import (
    CAS_SQL_NAMED,
    StageStore,
    StandinClient,
    classify_slot_rowcount,
    demonstrate_prewrite_validation_rejection,
    make_cursor,
    replay_archived_batch,
)
from .historian import BatchEvidence, Case, Param

# ---------------------------------------------------------------------------
# 样本一：固定次序；A、B 初始各可为 0 或 1（旧目录有限候选）。
# ---------------------------------------------------------------------------

SAMPLE1 = Case(
    name="样本一：固定次序，初始阶段候选 {A,B}⊆{0,1}",
    description=(
        "第一批按固定次序做 A:0→2、B:0→2，旧档只记 Cursor.rowcount 总计 1；"
        "第二批按固定次序做 A:2→3、B:1→3，总计 2，查验终态 A=3、B=3；"
        "已知只有第一批的 A 真改过。"
    ),
    initial_candidates={"A": (0, 1), "B": (0, 1)},
    batches=[
        BatchEvidence(
            bid="第一批",
            params=[
                Param("S1-B1-A", "第一批", 1, "A", 0, 2,
                      note="普通条件更新：A 当前=0 才写 2"),
                Param("S1-B1-B", "第一批", 2, "B", 0, 2,
                      note="普通条件更新：B 当前=0 才写 2"),
            ],
            recorded_total=1,
            archive_note="仅记 Cursor.rowcount=1，无逐参数结果",
        ),
        BatchEvidence(
            bid="第二批",
            params=[
                Param("S1-B2-A", "第二批", 1, "A", 2, 3),
                Param("S1-B2-B", "第二批", 2, "B", 1, 3),
            ],
            recorded_total=2,
            archive_note="仅记 Cursor.rowcount=2",
        ),
    ],
    global_order=(
        "S1-B1-A",
        "S1-B1-B",
        "S1-B2-A",
        "S1-B2-B",
    ),
    final_stages={"A": 3, "B": 3},
)

# ---------------------------------------------------------------------------
# [-2, 0] 逐参数结果批：负数保实际原位；Cursor 总计读法核验。
# ---------------------------------------------------------------------------

NEGATIVE_ZERO_ARCHIVED_RESULTS = [
    {"rowcount": -2, "error_message": "slot-1 stage validation failed"},
    {"rowcount": 0},
]


def negative_zero_check() -> dict[str, Any]:
    """用真实 Cursor 复读档案 ``[-2, 0]``，核验总计 0 与两种状态。"""
    returned, total = replay_archived_batch(NEGATIVE_ZERO_ARCHIVED_RESULTS)
    slot_states = [
        {
            "slot": index + 1,
            "rowcount": result.get("rowcount"),
            "error_message": result.get("error_message"),
            "state": classify_slot_rowcount(result.get("rowcount", -1)),
            "key_changed": result.get("rowcount") == 1,
        }
        for index, result in enumerate(returned)
    ]
    return {
        "archived": [dict(r) for r in NEGATIVE_ZERO_ARCHIVED_RESULTS],
        "returned_positions": [r.get("rowcount") for r in returned],
        "cursor_rowcount_total": total,
        "slot_states": slot_states,
    }


# ---------------------------------------------------------------------------
# 样本二：两个本地收件槽 R / S，批内次序由工单固定，跨槽无已核先后。
# ---------------------------------------------------------------------------

SAMPLE2 = Case(
    name="样本二：R/S 两收件槽，批内有序、跨槽允许原子交错",
    description=(
        "A、B 均始为 0。R 槽流水先 A:0→1 再 B:0→1，旧总计 2；"
        "S 槽先 B:1→2 再 A:1→2，旧总计 1；查验终态 A=2、B=1。"
        "没有附批间已核发生先后，故只受批内链约束。"
    ),
    initial_candidates={"A": (0,), "B": (0,)},
    batches=[
        BatchEvidence(
            bid="R",
            params=[
                Param("R-A", "R", 1, "A", 0, 1,
                      note="R 收件槽第 1 笔（工单实际先后）"),
                Param("R-B", "R", 2, "B", 0, 1,
                      note="R 收件槽第 2 笔"),
            ],
            recorded_total=2,
            archive_note="R 槽旧总计 Cursor.rowcount=2",
        ),
        BatchEvidence(
            bid="S",
            params=[
                Param("S-B", "S", 1, "B", 1, 2,
                      note="S 收件槽第 1 笔（工单实际先后）"),
                Param("S-A", "S", 2, "A", 1, 2,
                      note="S 收件槽第 2 笔"),
            ],
            recorded_total=1,
            archive_note="S 槽旧总计 Cursor.rowcount=1",
        ),
    ],
    final_stages={"A": 2, "B": 1},
)

# 冲突变体：找到一条回执，确认 S 第一笔（槽 1，B:1→2）真的改了 B。
SAMPLE2_CONFLICT = Case(
    name="样本二·冲突回执：S 槽 1 回执确认改了 B",
    description=(
        "在样本二全部证据之上，新增一条已核回执：S 批原槽 1 "
        "（B:1→2）rowcount=1，即 S 头一笔真改了 B。"
        "不得再用『让 S 的 A 没中』凑总计 1。"
    ),
    initial_candidates={"A": (0,), "B": (0,)},
    batches=SAMPLE2.batches,
    receipts={("S", 1): 1},
    final_stages={"A": 2, "B": 1},
)


def run_sample1_via_real_cursor(initial: dict[str, int]) -> dict[str, Any]:
    """样本一固定次序经真实 Cursor 分两批 executemany 跑同一台账。"""
    store = StageStore(dict(initial))
    cursor, client = make_cursor(StandinClient(store=store))

    batch1_rows = [p.named_row() for p in SAMPLE1.batches[0].params]
    results1 = cursor.executemany(CAS_SQL_NAMED, batch1_rows)
    total1 = cursor.rowcount

    batch2_rows = [p.named_row() for p in SAMPLE1.batches[1].params]
    results2 = cursor.executemany(CAS_SQL_NAMED, batch2_rows)
    total2 = cursor.rowcount

    return {
        "initial": dict(initial),
        "batch1_results": [r["rowcount"] for r in results1],
        "batch1_cursor_total": total1,
        "batch2_results": [r["rowcount"] for r in results2],
        "batch2_cursor_total": total2,
        "final": store.snapshot(),
        "store_log": [
            {
                "key": item.key,
                "before": item.before,
                "old_expected": item.old_expected,
                "after": item.after,
                "rowcount": item.rowcount,
            }
            for item in store.log
        ],
        "sql_calls": len(client.calls),
    }


def prewrite_rejection_check() -> dict[str, Any]:
    """写前点名校验错误合同的真实驱动演示。"""
    return demonstrate_prewrite_validation_rejection()


SCENARIOS = {
    "sample1": SAMPLE1,
    "sample2": SAMPLE2,
    "sample2_conflict": SAMPLE2_CONFLICT,
}
