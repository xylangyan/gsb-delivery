# -*- coding: utf-8; -*-
"""本机替身的业务合同：条件更新 + 真实 ``Cursor`` 读法。

题面合同（只依据本仓库代码，不参考远端行为）：

1. 一条普通原参数对**一个键**做条件更新：
   ``UPDATE t SET stage = :new WHERE key = :key AND stage = :old``。
   当前阶段等于参数里的旧阶段才写入新阶段，逐参数影响数 ``1``；
   条件没中影响数 ``0`` 且不改键。
2. ``Cursor.executemany`` 把整批参数作为一次 bulk 调用发出，原始
   逐参数结果保存在 ``Cursor._result["results"]`` 并原样返回
   （``src/crate/client/cursor.py:182-200``）。
3. 批汇总 ``Cursor.rowcount`` 只累加 ``rowcount > -1`` 的逐参数结果
   （``src/crate/client/cursor.py:182-189``）：保存的负数（如 ``-2``，
   表示该槽位失败并带 ``error_message``，见
   ``tests/client/test_response.py:113-125``）保留在原槽位、不进总计；
   ``0`` 是条件没中，照常计入（加 0）。
4. 点名参数槽的写前校验错误（如命名占位符缺键）在
   ``_convert_named_bulk_params`` 内抛出 ``ProgrammingError``，
   发生在 ``client.sql`` 之前，整批不发请求、不改任何键
   （``tests/client/test_cursor.py:162-178`` 断言 ``sql`` 未被调用）。

本模块用一个内存台账实现第 1 条的原子 CAS，用 :class:`StandinClient`
冒充 ``crate.client.http.Client`` 的 ``sql`` 入口，再直接实例化仓库里
真实的 :class:`crate.client.cursor.Cursor` 来执行与读数——
即“现有 Cursor 的执行和行数读法继续用”。
"""

from __future__ import annotations

import dataclasses
from typing import Any, Optional

from crate.client.cursor import Cursor
from crate.client.exceptions import ProgrammingError

#: 条件阶段更新 SQL（命名形式，走 Cursor 的 %(name)s -> $N 转换）。
CAS_SQL_NAMED = (
    "UPDATE inventory_stage SET stage = %(new_stage)s "
    "WHERE key = %(key)s AND stage = %(old_stage)s"
)

#: 转换后的位置形式：$1=key, $2=old_stage, $3=new_stage。
CAS_SQL_POSITIONAL = (
    "UPDATE inventory_stage SET stage = $3 WHERE key = $1 AND stage = $2"
)

#: 逐参数结果状态码（与 Crate bulk results 的 rowcount 约定一致）。
RC_CHANGED = 1
RC_MISSED = 0
RC_FAILED_NEGATIVE = -2

OUTCOME_CHANGED = "changed"
OUTCOME_MISSED = "missed"
OUTCOME_FAILED = "failed"
OUTCOME_REJECTED = "rejected_prewrite"


@dataclasses.dataclass(frozen=True)
class CasResult:
    """一次原子条件更新的实际经过（保留读前值，绝不倒填）。"""

    key: str
    old_expected: int
    new_stage: int
    before: int
    after: int
    rowcount: int
    changed: bool


class StageStore:
    """单键阶段台账：每个键一个当前阶段，CAS 操作原子完成。"""

    def __init__(self, initial: Optional[dict[str, int]] = None) -> None:
        self.stages: dict[str, int] = dict(initial or {})
        self.log: list[CasResult] = []

    def snapshot(self) -> dict[str, int]:
        return dict(self.stages)

    def apply_cas(self, key: str, old_expected: int, new_stage: int) -> CasResult:
        before = self.stages.get(key)
        if before == old_expected:
            self.stages[key] = new_stage
            result = CasResult(
                key=key,
                old_expected=old_expected,
                new_stage=new_stage,
                before=before,
                after=new_stage,
                rowcount=RC_CHANGED,
                changed=True,
            )
        else:
            result = CasResult(
                key=key,
                old_expected=old_expected,
                new_stage=new_stage,
                before=before,
                after=before,
                rowcount=RC_MISSED,
                changed=False,
            )
        self.log.append(result)
        return result


@dataclasses.dataclass(frozen=True)
class SqlCall:
    stmt: str
    parameters: Any
    bulk_parameters: Any


class StandinClient:
    """本机替身 Client：实现合同内的 ``sql`` 契约并记录所有调用。

    - 正常调用把 bulk 行 ``[key, old, new]`` 按原槽位顺序交给
      :class:`StageStore` 逐条原子 CAS，返回 Crate 形状的响应；
    - ``archived_results`` 给定时，原样回显档案保存的逐参数结果
      （用于 ``[-2, 0]`` 这类读数核验，负数保持实际原位）。
    """

    def __init__(
        self,
        store: Optional[StageStore] = None,
        archived_results: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.store = store or StageStore()
        self.archived_results = archived_results
        self.calls: list[SqlCall] = []

    def sql(
        self,
        stmt: str,
        parameters: Any = None,
        bulk_parameters: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(SqlCall(stmt, parameters, bulk_parameters))

        if self.archived_results is not None:
            return {
                "col_types": [],
                "cols": [],
                "duration": 1,
                "results": list(self.archived_results),
            }

        if bulk_parameters:
            results: list[dict[str, Any]] = []
            for row in bulk_parameters:
                key, old_expected, new_stage = row[0], row[1], row[2]
                outcome = self.store.apply_cas(key, old_expected, new_stage)
                results.append({"rowcount": outcome.rowcount})
            return {
                "col_types": [],
                "cols": [],
                "duration": 1,
                "results": results,
            }

        if parameters is not None:
            key, old_expected, new_stage = (
                parameters[0],
                parameters[1],
                parameters[2],
            )
            outcome = self.store.apply_cas(key, old_expected, new_stage)
            return {
                "col_types": [],
                "cols": [],
                "rows": [],
                "duration": 1,
                "rowcount": outcome.rowcount,
            }

        return {
            "col_types": [],
            "cols": [],
            "rows": [],
            "duration": 1,
            "results": [],
        }

    def close(self) -> None:
        return None


class FakeConnection:
    """最小连接替身：真实 ``Cursor`` 只需要 ``_closed`` 与 ``client``。"""

    def __init__(self, client: StandinClient) -> None:
        self.client = client
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self.client.close()


def make_cursor(client: Optional[StandinClient] = None) -> tuple[Cursor, StandinClient]:
    """构造一个绑定本机替身 Client 的真实仓库 ``Cursor``。"""
    standin = client or StandinClient()
    connection = FakeConnection(standin)
    return Cursor(connection=connection, converter=None), standin


def cursor_aggregate_rowcount(results: list[dict[str, Any]]) -> int:
    """复刻 ``Cursor.executemany`` 的汇总读法（cursor.py:182-189）。

    只累加 ``rowcount > -1`` 的槽位；没有任何可加槽位时为 ``-1``。
    """
    counted = [
        result["rowcount"]
        for result in results
        if result.get("rowcount", -1) > -1
    ]
    return sum(counted) if counted else -1


def replay_archived_batch(
    archived_results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """把档案保存的逐参数结果送进真实 ``Cursor.executemany`` 复读。

    返回 ``(原样返回的 results, Cursor.rowcount 汇总)``。
    """
    cursor, _client = make_cursor(
        StandinClient(archived_results=archived_results)
    )
    returned = cursor.executemany(CAS_SQL_POSITIONAL, ())
    return list(returned), cursor.rowcount


def run_named_batch_through_cursor(
    initial: dict[str, int],
    named_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, StageStore]:
    """用真实 ``Cursor.executemany`` 按原槽位顺序执行一整批命名参数。

    命名占位符转换、bulk 发送、逐参数结果保留与 ``rowcount`` 汇总全部
    走仓库现有代码；CAS 由 :class:`StandinClient` 的内存台账完成。
    """
    store = StageStore(initial)
    cursor, client = make_cursor(StandinClient(store=store))
    returned = cursor.executemany(CAS_SQL_NAMED, named_rows)
    return list(returned), cursor.rowcount, client.store


def run_atomic_param_through_cursor(
    cursor: Cursor,
    named_row: dict[str, Any],
) -> int:
    """用真实 ``Cursor.execute`` 执行一条原子参数，返回 ``cursor.rowcount``。"""
    cursor.execute(CAS_SQL_NAMED, dict(named_row))
    return cursor.rowcount


def demonstrate_prewrite_validation_rejection() -> dict[str, Any]:
    """演示“点名原参数槽、写前拒绝”的校验错误合同。

    第二批原参数槽缺少 SQL 命名占位符 ``new_stage`` 对应键；
    驱动在转换阶段抛 :class:`ProgrammingError`，``client.sql``
    一次都不调用，台账保持空、不改任何键。
    """
    cursor, client = make_cursor()
    bad_rows = [
        {"key": "A", "old_stage": 0, "new_stage": 2},
        {"key": "B", "old_stage": 1},  # 第二个原参数槽缺 new_stage
    ]
    try:
        cursor.executemany(CAS_SQL_NAMED, bad_rows)
    except ProgrammingError as exc:
        return {
            "raised": True,
            "message": str(exc),
            "sql_calls": len(client.calls),
            "store_snapshot": client.store.snapshot(),
            "store_log": list(client.store.log),
        }
    return {
        "raised": False,
        "message": None,
        "sql_calls": len(client.calls),
        "store_snapshot": client.store.snapshot(),
        "store_log": list(client.store.log),
    }


def classify_slot_rowcount(rowcount: int) -> str:
    """把一个逐参数 rowcount 归入三个互斥状态。"""
    if rowcount == RC_CHANGED:
        return OUTCOME_CHANGED
    if rowcount == RC_MISSED:
        return OUTCOME_MISSED
    if rowcount < 0:
        return OUTCOME_FAILED
    return "unknown"
