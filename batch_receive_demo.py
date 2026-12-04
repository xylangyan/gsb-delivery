#!/usr/bin/env python3
"""GSB1109-PERSONAL-60029 批接收（batch reception）场景驱动与实测报告。

故事（与题面逐条对应）：

- SQLite 真表 ``arrival_fact``，主键 ``arrival_id``；开始时卸货 ``unload``、
  检验 ``inspect`` 均为 NULL（预置一条到货事实行，状态/lag 亦为空）。
- 收件 JS-001 补卸货 10；JS-002 补检验 13；普通回条 N-001 从已接受缓冲读
  lag = 检验 - 卸货 = 3。
- JS-003 改卸货为 11 且不带检验字段；第一次外部审核点 AUDIT-1 用**另一个
  连接**读已提交字段，lag = 13 - 11 = 2；JS-001..JS-003 三单合并为一次
  UPDATE（W1）。
- JS-004 带显式 None 清检验；表配置 ``ignorenonemeasures=False``（关掉
  忽略）时缓冲与提交后 lag 均变空（NULL）。
- 第二个外部审核点 AUDIT-2 之前有普通回条 N-002 与完全重复单
  JS-004（同收件号重投）；AUDIT-2 只需再一次 UPDATE（W2，清 inspect/lag）。
- 对照变体：把第一张普通回条 N-001 换成外部审核点 AUDIT-0，则在该点必须
  用另一连接读到当时的 lag=3（而不是最后结果 2/空），并额外产生一次写，
  全程事实写 3 次（主线为 2 次）。
- 崩溃重开：AUDIT-1 已提交后关闭全部连接/接收器，用同一数据库文件重开，
  重投历史收件号不重复写历史事件；重开后仅 JS-004 产生一次新 UPDATE。
- 等价性：同一序列走普通逐条 ``AccumulatingSnapshotFactTable.ensure``
  （每条提交）作为基准，观测序列与最终行和批接收完全一致，而事实写次数
  为 4（JS-001..JS-004 各一次）对批接收 2 次。
- 另测：默认忽略开启时显式 None 保旧值；namemapping 按有效目的列生效；
  纯 factexpander 回调 + 直接 ensure + 命名映射保持可用。

运行：``.venv/bin/python batch_receive_demo.py``
输出即报告（可用 ``| tee BATCH_RECEIVE_REPORT.md`` 保存）。
"""

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import pygrametl  # noqa: E402
from pygrametl import ConnectionWrapper  # noqa: E402
from pygrametl.tables import AccumulatingSnapshotFactTable  # noqa: E402
from pygrametl.batchreceive import (  # noqa: E402
    BatchAccumulatingReceiver,
    SqlStatementCounter,
)

ART = ROOT / "artifacts"
ART.mkdir(exist_ok=True)

FACT = "arrival_fact"
KEY = "arrival_id"
ALL_FIELDS = ["arrival_id", "unload", "inspect", "status", "lag"]
AUDIT_FIELDS = ["unload", "inspect", "status", "lag"]
JOURNAL_TABLES = ("batch_receipt_event", "batch_audit_checkpoint")

FAILURES = []


def check(condition, message):
    tag = "PASS" if condition else "FAIL"
    print("  [%s] %s" % (tag, message))
    if not condition:
        FAILURES.append(message)


def arrival_lag(row, namemapping, updated):
    """factexpander：用卸货、检验、状态算 lag。

    状态为取消/作废，或卸货/检验任一缺失时 lag 为空；否则
    lag = 检验值 - 卸货值。回调严格按传入 namemapping 解析有效列。
    """
    def col(name):
        return row[namemapping.get(name) or name]

    unload = col("unload")
    inspect = col("inspect")
    status = col("status")
    if status in ("CANCELLED", "VOID") or unload is None or inspect is None:
        row["lag"] = None
    else:
        row["lag"] = inspect - unload


def fmt_row(row):
    if row is None:
        return "<无行>"
    return (
        "unload=%s inspect=%s status=%r lag=%s"
        % (
            row.get("unload"),
            row.get("inspect"),
            row.get("status"),
            row.get("lag"),
        )
    )


class World(object):
    """一个独立 SQLite 真表世界：writer 连接 + pygrametl 包装 + 事实表 + 批接收器。"""

    def __init__(self, tag, ignore_measures=False, fresh=True, counter=None,
                 expander=arrival_lag, seed=True):
        self.tag = tag
        self.path = ART / ("gsb60029_%s.sqlite3" % tag)
        if fresh and self.path.exists():
            self.path.unlink()
        self.counter = counter or SqlStatementCounter(FACT, JOURNAL_TABLES)
        self.writer_conn = sqlite3.connect(str(self.path))
        self.counter.attach(self.writer_conn, "writer")
        self.writer_conn.execute(
            "CREATE TABLE IF NOT EXISTS %s ("
            "arrival_id TEXT NOT NULL PRIMARY KEY, "
            "unload INTEGER, inspect INTEGER, status TEXT, lag INTEGER)"
            % FACT
        )
        if seed:
            self.writer_conn.execute(
                "INSERT INTO %s (arrival_id, unload, inspect, status, lag) "
                "VALUES (?, ?, ?, ?, ?)" % FACT,
                ("A1", None, None, None, None),
            )
        self.writer_conn.commit()
        self.setup_fact_writes = self.counter.fact_write_count
        self.wrapper = ConnectionWrapper(self.writer_conn)
        self.table = AccumulatingSnapshotFactTable(
            name=FACT,
            keyrefs=[KEY],
            otherrefs=["status"],
            measures=["unload", "inspect", "lag"],
            ignorenonerefs=True,
            ignorenonemeasures=ignore_measures,
            factexpander=expander,
            targetconnection=self.wrapper,
        )
        self.recv = BatchAccumulatingReceiver(
            self.table, dbpath=str(self.path), counter=self.counter
        )

    def raw_read(self, fields=AUDIT_FIELDS, key_value="A1"):
        conn = sqlite3.connect(str(self.path))
        try:
            cur = conn.execute(
                "SELECT %s FROM %s WHERE %s = ?"
                % (", ".join(fields), FACT, KEY),
                (key_value,),
            )
            names = [d[0] for d in cur.description]
            value = cur.fetchone()
            return dict(zip(names, value)) if value else None
        finally:
            conn.close()

    def fact_write_sql_since(self, previous_count):
        return self.counter.fact_write_records()[previous_count:]

    def close(self):
        self.wrapper.close()


class Report(object):
    def __init__(self, title):
        self.title = title
        self.rows = []
        print("\n" + "=" * 78)
        print(title)
        print("=" * 78)

    def event(self, order, receipt, kind, input_desc, observation, source,
              write_delta, cumulative):
        self.rows.append(
            (order, receipt, kind, input_desc, observation, source,
             write_delta, cumulative)
        )
        print(
            "[%s] %-12s %-10s | %s\n      观测: %s (%s) | 本事件事实写=%s 累计=%s"
            % (
                order,
                receipt,
                kind,
                input_desc,
                fmt_row(observation) if isinstance(observation, dict) else observation,
                source,
                write_delta,
                cumulative,
            )
        )


def run_timeline(world, variant_first_external=False, report=None,
                 run_label="主线"):
    """按题面顺序跑完整时间线，返回收集到的观测与写次数。"""
    recv = world.recv
    counter = world.counter
    log = []
    order = 0
    base_writes = counter.fact_write_count

    def snapshot_writes():
        return counter.fact_write_count

    def do_receive(receipt_no, row, desc):
        nonlocal order
        order += 1
        before = snapshot_writes()
        outcome = recv.receive(receipt_no, row)
        delta = counter.fact_write_count - before
        obs = outcome.observation
        entry = {
            "order": order, "receipt": receipt_no, "kind": "收件",
            "desc": desc, "obs": obs, "source": "buffer",
            "delta": delta, "cum": counter.fact_write_count - base_writes,
            "duplicate": outcome.duplicate, "applied": outcome.applied,
        }
        log.append(entry)
        if report:
            report.event(order, receipt_no, "收件" + ("(重复)" if outcome.duplicate else ""),
                         desc, obs, "已接受缓冲", delta,
                         counter.fact_write_count - base_writes)
        return outcome

    def do_normal_readback(tag, desc):
        nonlocal order
        order += 1
        before = snapshot_writes()
        obs = recv.normal_readback({"arrival_id": "A1"})
        delta = counter.fact_write_count - before
        entry = {
            "order": order, "receipt": tag, "kind": "普通回条",
            "desc": desc, "obs": obs, "source": "buffer",
            "delta": delta, "cum": counter.fact_write_count - base_writes,
        }
        log.append(entry)
        if report:
            report.event(order, tag, "普通回条", desc, obs, "缓冲值", delta,
                         counter.fact_write_count - base_writes)
        return obs

    def do_external_audit(tag, desc):
        nonlocal order
        order += 1
        before_total = counter.fact_write_count
        before_index = len(counter.fact_write_records())
        outcome = recv.external_audit(tag, AUDIT_FIELDS)
        delta = counter.fact_write_count - before_total
        sqls = world.fact_write_sql_since(before_index)
        entry = {
            "order": order, "receipt": tag, "kind": "外部审核点",
            "desc": desc, "obs": outcome.audit_row, "source": "另一连接已提交读",
            "delta": delta, "cum": counter.fact_write_count - base_writes,
            "flushes": outcome.flushes, "sqls": sqls,
        }
        log.append(entry)
        if report:
            report.event(order, tag, "外部审核", desc, outcome.audit_row,
                         "第二连接读提交态", delta,
                         counter.fact_write_count - base_writes)
            for key, updated in outcome.flushes:
                print("      最少落库计划: 主键 %s -> 一条 %s, 目的列 %s"
                      % (key, "INSERT/UPDATE", sorted(updated)))
            for role, category, table, sql in sqls:
                print("      实测 SQL[%s/%s]: %s" % (role, category, sql))
        return outcome

    # JS-001：补卸货 10（卸货/检验起始均空，事实行已预置为 NULL）
    do_receive("JS-001", {"arrival_id": "A1", "unload": 10}, "补卸货 unload=10")

    # JS-002：补检验 13
    do_receive("JS-002", {"arrival_id": "A1", "inspect": 13}, "补检验 inspect=13")

    # 第一个回条：主线为普通回条（读缓冲 lag=3）；变体换成外部审核点
    if variant_first_external:
        first_point = do_external_audit(
            "AUDIT-0", "把第一张普通回条换成外部审核点（必须读到当时 lag=3）"
        )
        first_lag = first_point.audit_row["lag"]
    else:
        first_obs = do_normal_readback(
            "N-001", "JS-002 后普通回条：缓冲合并 (unload=10, inspect=13)"
        )
        first_lag = first_obs["lag"]

    # JS-003：改卸货为 11，不带检验字段 -> 检验保旧值 13
    do_receive(
        "JS-003",
        {"arrival_id": "A1", "unload": 11},
        "改卸货 unload=11，未带 inspect（未给字段保旧值）",
    )

    # 第一次外部审核点（主线命名 AUDIT-1；变体中为第二个外部点）
    audit1 = do_external_audit(
        "AUDIT-1",
        "第一次外部审核点：第二连接读约定字段，应 lag=2；JS-001..003 一次更新",
    )
    audit1_lag = audit1.audit_row["lag"]

    # JS-004：显式 None 清检验（本世界 ignorenonemeasures 按场景配置）
    do_receive(
        "JS-004",
        {"arrival_id": "A1", "inspect": None},
        "显式 None 清检验 inspect=None（忽略配置=%s）"
        % world.table.ignorenonemeasures,
    )

    # 第二个外部审核点之前的普通回条
    n2_obs = do_normal_readback(
        "N-002", "JS-004 后普通回条：缓冲中 lag 应变空"
    )

    # 完全重复单：同收件号 JS-004 原样重投
    dup = do_receive(
        "JS-004",
        {"arrival_id": "A1", "inspect": None},
        "完全重复单：JS-004 同收件号同内容重投（应去重、无变化）",
    )
    # 标记该条为重复，便于报告断言
    log[-1]["duplicate"] = dup.duplicate

    # 第二个外部审核点
    audit2 = do_external_audit(
        "AUDIT-2",
        "第二个外部审核点：只应再一次更新（清 inspect/lag）；回条与重复单不占写",
    )
    audit2_lag = audit2.audit_row["lag"]

    return {
        "log": log,
        "first_lag": first_lag,
        "audit1_lag": audit1_lag,
        "n2_lag": n2_obs["lag"],
        "audit2_lag": audit2_lag,
        "audit1": audit1,
        "audit2": audit2,
        "receipt_fact_writes": counter.fact_write_count - base_writes,
        "seed_writes": world.setup_fact_writes,
    }


def section_main():
    report = Report("场景一（主线）：三单合并一次更新 + 清检验 + 第二审核点再一次更新")
    world = World("main", ignore_measures=False)
    print("  数据库文件: %s" % world.path)
    print("  表: %s  主键=%s  otherrefs=%s  measures=%s"
          % (FACT, world.table.keyrefs, world.table.otherrefs, world.table.measures))
    print("  忽略配置: ignorenonerefs=%s ignorenonemeasures=%s（关掉措施忽略，"
          "显式 None 可清列）"
          % (world.table.ignorenonerefs, world.table.ignorenonemeasures))
    result = run_timeline(world, variant_first_external=False, report=report,
                          run_label="main")

    print("\n  --- 断言（题面期望值）---")
    check(result["first_lag"] == 3,
          "第一张普通回条 N-001 从缓冲读到 lag=3（实测 %r）" % result["first_lag"])
    check(result["audit1_lag"] == 2,
          "第一次外部审核点经另一连接读到 lag=2（实测 %r）" % result["audit1_lag"])
    check(result["n2_lag"] is None,
          "显式 None 清检验且关掉忽略后，普通回条 lag 变空（实测 %r）" % result["n2_lag"])
    check(result["audit2_lag"] is None,
          "第二次外部审核点另一连接读到 lag 为空（实测 %r）" % result["audit2_lag"])
    check(result["audit1"].audit_row["inspect"] == 13,
          "AUDIT-1 提交态 inspect 保旧值 13（实测 %r）"
          % result["audit1"].audit_row["inspect"])
    check(result["audit2"].audit_row["inspect"] is None,
          "AUDIT-2 提交态 inspect 已被显式 None 清空（实测 %r）"
          % result["audit2"].audit_row["inspect"])
    check(len(result["audit1"].flushes) == 1
          and result["audit1"].flushes[0][1] is not None,
          "AUDIT-1 对一个事实主键给出一条合并 UPDATE 计划: %s"
          % result["audit1"].flushes)
    check(result["receipt_fact_writes"] == 2,
          "主线收件驱动事实写次数 = 2（AUDIT-1、AUDIT-2 各一条 UPDATE；实测 %d；"
          "另预置种子 INSERT %d 条计入 setup）"
          % (result["receipt_fact_writes"], result["seed_writes"]))
    audit1_entry = [e for e in result["log"] if e["receipt"] == "AUDIT-1"][0]
    audit2_entry = [e for e in result["log"] if e["receipt"] == "AUDIT-2"][0]
    audit1_sql = [s for _, c, _, s in audit1_entry["sqls"] if c == "fact_update"]
    audit2_sql = [s for _, c, _, s in audit2_entry["sqls"] if c == "fact_update"]
    check(len(audit1_sql) == 1 and audit1_sql[0].startswith("UPDATE arrival_fact"),
          "AUDIT-1 实测恰好一条事实 UPDATE: %s" % (audit1_sql[0] if audit1_sql else None))
    check(len(audit2_sql) == 1 and audit2_sql[0].startswith("UPDATE arrival_fact"),
          "AUDIT-2 实测恰好一条事实 UPDATE: %s" % (audit2_sql[0] if audit2_sql else None))
    dup_entry = [e for e in result["log"] if e["receipt"] == "JS-004" and e["kind"].startswith("收件") and e["duplicate"]]
    check(len(dup_entry) == 1 and dup_entry[0]["delta"] == 0,
          "完全重复单 JS-004 去重且本次事实写为 0")
    n1_entry = [e for e in result["log"] if e["receipt"] == "N-001"][0]
    check(n1_entry["delta"] == 0, "普通回条 N-001 不产生任何 SQL 写（delta=%s）"
          % n1_entry["delta"])

    print("\n  --- 实测 SQL 分类计数（writer 连接 trace，含 setup）---")
    for cat in sorted(world.counter.snapshot()):
        print("    %-18s %d" % (cat, world.counter.snapshot()[cat]))
    final_row = world.raw_read(ALL_FIELDS)
    print("  最终真表行（独立连接直读）: %s" % fmt_row(final_row))
    check(final_row == {"arrival_id": "A1", "unload": 11, "inspect": None,
                        "status": None, "lag": None},
          "最终表状态 == (A1, unload=11, inspect=NULL, status=NULL, lag=NULL)")
    world.close()
    return result


def section_variant():
    report = Report("场景二（对照变体）：第一张普通回条换成外部审核点 -> 多写一次且逐点真观测")
    world = World("variant_external_first", ignore_measures=False)
    result = run_timeline(world, variant_first_external=True, report=report)

    print("\n  --- 断言（题面：要额外写一次，不能只给最后正确结果）---")
    check(result["first_lag"] == 3,
          "替换后的首个外部审核点用另一连接读到当时 lag=3（实测 %r），"
          "而非最终的空值" % result["first_lag"])
    check(result["audit1_lag"] == 2, "第二个外部审核点读到 lag=2（实测 %r）"
          % result["audit1_lag"])
    check(result["audit2_lag"] is None, "第三个外部审核点读到 lag 为空（实测 %r）"
          % result["audit2_lag"])
    check(result["receipt_fact_writes"] == 3,
          "变体收件驱动事实写次数 = 3（三个审核点各一条；实测 %d），比主线多 1 次"
          % result["receipt_fact_writes"])
    first_audit = result["log"][[i for i, e in enumerate(result["log"])
                                 if e["receipt"] == "AUDIT-0"][0]]
    check(first_audit["delta"] == 1
          and any(c == "fact_update" for _, c, _, _ in first_audit["sqls"]),
          "AUDIT-0 位置确实额外发出一条事实 UPDATE（delta=%s）" % first_audit["delta"])
    world.close()
    return result


def section_ignore_on():
    report = Report("场景三（忽略开启对照）：默认 ignorenonemeasures=True 时显式 None 保旧值")
    world = World("ignore_on", ignore_measures=True)
    result = run_timeline(world, variant_first_external=False, report=report)

    print("\n  --- 断言（显式 None 走表当前忽略配置）---")
    js4 = [e for e in result["log"] if e["receipt"] == "JS-004"][0]
    check(js4["obs"]["inspect"] == 13 and js4["obs"]["lag"] == 2,
          "忽略开启时 JS-004 的显式 None 被忽略：缓冲 inspect 仍=13、lag 仍=2"
          "（实测 inspect=%r lag=%r）" % (js4["obs"]["inspect"], js4["obs"]["lag"]))
    check(result["n2_lag"] == 2, "N-002 普通回条 lag 仍为 2（实测 %r）"
          % result["n2_lag"])
    check(result["audit2_lag"] == 2 and result["audit2"].audit_row["inspect"] == 13,
          "AUDIT-2 无有效变化、未发 UPDATE：提交态 inspect=13 lag=2"
          "（实测 inspect=%r lag=%r）"
          % (result["audit2"].audit_row["inspect"], result["audit2_lag"]))
    check(result["audit2"].flushes == [],
          "AUDIT-2 最少落库计划为空（无变化不占写）: %s" % result["audit2"].flushes)
    check(result["receipt_fact_writes"] == 1,
          "本对照全程仅 AUDIT-1 一条事实 UPDATE（实测 %d）；JS-004/重复单/AUDIT-2 "
          "均 0 写" % result["receipt_fact_writes"])
    world.close()
    return result


def section_namemapping():
    Report("场景四：namemapping 按有效目的列使用（来源字段 xh/jy/aid）")
    world = World("namemap", ignore_measures=True)
    recv = world.recv
    print("  映射口径: {'arrival_id':'aid', 'unload':'xh', 'inspect':'jy'}")
    o1 = recv.receive("NM-001", {"aid": "A1", "xh": 10},
                      {"arrival_id": "aid", "unload": "xh"})
    o2 = recv.receive("NM-002", {"aid": "A1", "jy": 13},
                      {"arrival_id": "aid", "inspect": "jy"})
    n1 = recv.normal_readback({"aid": "A1"}, {"arrival_id": "aid"})
    print("  NM-001 后缓冲: %s" % fmt_row(o1.observation))
    print("  NM-002 后缓冲: %s" % fmt_row(o2.observation))
    print("  N-MAP-1 普通回条: %s" % fmt_row(n1))
    check(n1["lag"] == 3, "映射下普通回条 lag=3（实测 %r）" % n1["lag"])
    o3 = recv.receive("NM-003", {"aid": "A1", "xh": 11},
                      {"arrival_id": "aid", "unload": "xh"})
    check(o3.observation["inspect"] == 13 and o3.observation["lag"] == 2,
          "NM-003 只带来 xh=11，未带 jy -> 目的列 inspect 保 13、lag=2"
          "（实测 inspect=%r lag=%r）" % (o3.observation["inspect"], o3.observation["lag"]))
    before = world.counter.fact_write_count
    aud = recv.external_audit("AUDIT-MAP", AUDIT_FIELDS)
    delta = world.counter.fact_write_count - before
    sqls = world.fact_write_sql_since(world.setup_fact_writes)
    check(delta == 1 and len(aud.flushes) == 1,
          "映射序列三单合并为一条事实写（delta=%d，计划=%s）" % (delta, aud.flushes))
    check(aud.audit_row == {"unload": 11, "inspect": 13, "status": None, "lag": 2},
          "另一连接按约定目的列读到 %s" % fmt_row(aud.audit_row))
    update_sqls = [s for _, c, _, s in sqls if c == "fact_update"]
    check(any("unload" in s and "inspect" in s and "lag" in s and "xh" not in s
              and "jy" not in s for s in update_sqls),
          "实际 UPDATE 使用有效目的列名且不含来源名 xh/jy: %s" % update_sqls)
    world.close()
    return aud


def section_crash_reopen():
    Report("场景五：外部审核点已提交后中断 -> 重开不重复写历史事件")
    crash_counter = SqlStatementCounter(FACT, JOURNAL_TABLES)
    path = ART / "gsb60029_crash.sqlite3"
    if path.exists():
        path.unlink()

    # ---- 第一代接收器：跑到 AUDIT-1 已提交，然后“中断”（关闭连接/对象）----
    world_a = World("crash", ignore_measures=False, fresh=False,
                    counter=crash_counter)
    # World(..., fresh=False) 不会删库；但上面已手动删；seed=True 会再插种子
    ra = world_a.recv
    ra.receive("JS-001", {"arrival_id": "A1", "unload": 10})
    ra.receive("JS-002", {"arrival_id": "A1", "inspect": 13})
    n1 = ra.normal_readback({"arrival_id": "A1"})
    ra.receive("JS-003", {"arrival_id": "A1", "unload": 11})
    aud1 = ra.external_audit("AUDIT-1", AUDIT_FIELDS)
    print("  中断前: N-001 缓冲 lag=%s；AUDIT-1 第二连接读 %s"
          % (n1["lag"], fmt_row(aud1.audit_row)))
    check(n1["lag"] == 3 and aud1.audit_row["lag"] == 2,
          "中断前观测正确（3 -> 审核 2）")
    writes_phase_a = crash_counter.fact_write_count
    world_a.wrapper.close()  # 模拟进程中断：writer 连接关闭，内存接收器丢弃
    print("  >> 模拟中断：writer 连接已关闭，第一代接收器对象丢弃")

    # ---- 重开：同一文件、全新连接 + 全新接收器（仅靠 SQLite 内日志恢复）----
    world_b = World("crash", ignore_measures=False, fresh=False, seed=False,
                    counter=crash_counter)
    rb = world_b.recv
    print("  重开恢复: 已知收件号=%s" % sorted(rb._known_receipts))
    print("  重开恢复: 已提交审核点=%s" % rb.checkpoints)
    check(rb.checkpoints == ["AUDIT-1"],
          "重开从 checkpoint 表恢复出已提交审核点 AUDIT-1")
    check({"JS-001", "JS-002", "JS-003"} <= rb._known_receipts,
          "重开从 receipt 日志恢复历史收件号（去重集合）")

    snap = crash_counter.snapshot()
    # 重投历史事件（at-least-once 重放）
    d1 = rb.receive("JS-001", {"arrival_id": "A1", "unload": 10})
    d2 = rb.receive("JS-002", {"arrival_id": "A1", "inspect": 13})
    d3 = rb.receive("JS-003", {"arrival_id": "A1", "unload": 11})
    redeliver_delta = crash_counter.fact_write_delta(snap)
    check(d1.duplicate and d2.duplicate and d3.duplicate,
          "重投 JS-001/002/003 均被耐久收件号去重判定为完全重复")
    check(redeliver_delta == 0,
          "重投已提交历史事件的事实写次数 = 0（实测 delta=%d），不重复写历史"
          % redeliver_delta)

    resume = rb.external_audit("AUDIT-RESUME", AUDIT_FIELDS)
    resume_delta = crash_counter.fact_write_delta(snap)
    check(resume.flushes == [] and resume.audit_row["lag"] == 2,
          "重开后空计划审核点不写库，另一连接仍读到 AUDIT-1 的提交态 lag=2: %s"
          % fmt_row(resume.audit_row))
    check(resume_delta == 0, "AUDIT-RESUME 事实写 delta=0（实测 %d）" % resume_delta)

    # 重开后的新工作：清检验 + 普通回条 + 重复单 + 第二个审核点
    snap2 = crash_counter.snapshot()
    rb.receive("JS-004", {"arrival_id": "A1", "inspect": None})
    n2 = rb.normal_readback({"arrival_id": "A1"})
    dup = rb.receive("JS-004", {"arrival_id": "A1", "inspect": None})
    aud2 = rb.external_audit("AUDIT-2", AUDIT_FIELDS)
    reopen_delta = crash_counter.fact_write_delta(snap2)
    check(n2["lag"] is None and dup.duplicate,
          "重开后 N-002 缓冲 lag 空，JS-004 重投仍判重复")
    check(len(aud2.flushes) == 1 and aud2.audit_row["lag"] is None
          and aud2.audit_row["inspect"] is None,
          "重开后仅 JS-004 合并出一条新 UPDATE，审核读到 inspect/lag 空: %s"
          % fmt_row(aud2.audit_row))
    check(reopen_delta == 1,
          "重开后新增事实写恰好 1 次（实测 %d）" % reopen_delta)

    # 日志落库核对
    raw = sqlite3.connect(str(path))
    try:
        ev = raw.execute(
            "SELECT receipt_no, checkpoint_point FROM batch_receipt_event ORDER BY seq"
        ).fetchall()
        cps = raw.execute(
            "SELECT point_name FROM batch_audit_checkpoint ORDER BY rowid"
        ).fetchall()
        final = raw.execute(
            "SELECT unload, inspect, status, lag FROM arrival_fact WHERE arrival_id='A1'"
        ).fetchone()
    finally:
        raw.close()
    print("  事件日志(receipt_no -> checkpoint): %s" % ev)
    print("  审核点日志: %s" % [c[0] for c in cps])
    print("  最终事实行: unload=%s inspect=%s status=%r lag=%s" % final)
    check(ev == [("JS-001", "AUDIT-1"), ("JS-002", "AUDIT-1"),
                 ("JS-003", "AUDIT-1"), ("JS-004", "AUDIT-2")],
          "事件日志中历史三单标记 AUDIT-1、JS-004 标记 AUDIT-2，无重复事件行")
    check([c[0] for c in cps] == ["AUDIT-1", "AUDIT-RESUME", "AUDIT-2"],
          "审核点日志顺序完整且无重复")
    check(final == (11, None, None, None), "崩溃恢复后最终表状态正确: %s" % (final,))
    print("  崩溃世界全程 trace 事实写总数（含 setup 种子 1）: %d"
          % crash_counter.fact_write_count)
    world_b.close()
    return {"phase_a_writes": writes_phase_a}


def section_equivalence():
    Report("场景六（等价性基准）：同一序列走普通逐条 ensure vs 批接收")
    # 基准：普通逐条 ensure，每条后提交，观测用独立连接读已提交态
    ref_path = ART / "gsb60029_equiv_ref.sqlite3"
    if ref_path.exists():
        ref_path.unlink()
    ref_counter = SqlStatementCounter(FACT, JOURNAL_TABLES)
    ref_conn = sqlite3.connect(str(ref_path))
    ref_counter.attach(ref_conn, "writer-ref")
    ref_conn.execute(
        "CREATE TABLE IF NOT EXISTS %s (arrival_id TEXT NOT NULL PRIMARY KEY, "
        "unload INTEGER, inspect INTEGER, status TEXT, lag INTEGER)" % FACT
    )
    ref_seed_sql = (
        "INSERT INTO %s (arrival_id, unload, inspect, status, lag) "
        "VALUES (?, ?, ?, ?, ?)" % FACT
    )
    ref_conn.execute(ref_seed_sql, ("A1", None, None, None, None))
    ref_conn.commit()
    ref_wrapper = ConnectionWrapper(ref_conn)
    ref_table = AccumulatingSnapshotFactTable(
        name=FACT, keyrefs=[KEY], otherrefs=["status"],
        measures=["unload", "inspect", "lag"],
        ignorenonerefs=True, ignorenonemeasures=False,
        factexpander=arrival_lag, targetconnection=ref_wrapper,
    )

    def ref_read():
        c = sqlite3.connect(str(ref_path))
        try:
            cur = c.execute("SELECT unload,inspect,status,lag FROM %s WHERE arrival_id='A1'" % FACT)
            names = [d[0] for d in cur.description]
            return dict(zip(names, cur.fetchone()))
        finally:
            c.close()

    ref_obs = {}
    ref_table.ensure({"arrival_id": "A1", "unload": 10})
    ref_wrapper.commit()
    ref_table.ensure({"arrival_id": "A1", "inspect": 13})
    ref_wrapper.commit()
    ref_obs["N-001"] = ref_read()
    ref_table.ensure({"arrival_id": "A1", "unload": 11})
    ref_wrapper.commit()
    ref_obs["AUDIT-1"] = ref_read()
    ref_table.ensure({"arrival_id": "A1", "inspect": None})
    ref_wrapper.commit()
    ref_obs["N-002"] = ref_read()
    # 完全重复单：同内容再 ensure 一次
    ref_table.ensure({"arrival_id": "A1", "inspect": None})
    ref_wrapper.commit()
    ref_obs["AUDIT-2"] = ref_read()
    print("  逐条 ensure 观测: N-001=%s | AUDIT-1=%s | N-002=%s | AUDIT-2=%s"
          % tuple(fmt_row(ref_obs[k]) for k in ("N-001", "AUDIT-1", "N-002", "AUDIT-2")))
    ref_receipt_writes = ref_counter.fact_write_count - 1  # 去掉种子 INSERT
    print("  逐条 ensure 收件驱动事实写次数 = %d（trace 分类: %s）"
          % (ref_receipt_writes, ref_counter.snapshot()))

    # 批接收同序列（复用场景一结果即可，但这里独立跑一个干净世界做逐字段比对）
    batch = World("equiv_batch", ignore_measures=False)
    brows = run_timeline(batch, variant_first_external=False)
    batch_final = batch.raw_read()
    ref_final = ref_read()
    print("  批接收最终行: %s" % fmt_row(batch_final))
    print("  逐条 ensure 最终行: %s" % fmt_row(ref_final))

    check(ref_obs["N-001"]["lag"] == 3 and brows["first_lag"] == 3,
          "观测等价 @N-001: 逐条 lag=3 / 批缓冲 lag=3")
    check(ref_obs["AUDIT-1"]["lag"] == 2 and brows["audit1_lag"] == 2,
          "观测等价 @AUDIT-1: 逐条 lag=2 / 批第二连接 lag=2")
    check(ref_obs["N-002"]["lag"] is None and brows["n2_lag"] is None,
          "观测等价 @N-002: 逐条 lag=空 / 批缓冲 lag=空")
    check(batch_final == ref_final,
          "最终真表行逐字段一致: %s == %s" % (batch_final, ref_final))
    check(brows["receipt_fact_writes"] == 2 and ref_receipt_writes == 4,
          "写次数对比：批接收 %d 次 vs 普通逐条 ensure %d 次（等价结果下减少 2 次）"
          % (brows["receipt_fact_writes"], ref_receipt_writes))
    ref_wrapper.close()
    batch.close()
    return ref_receipt_writes, brows["receipt_fact_writes"]


def section_compat_direct_mapping():
    Report("场景七（兼容性）：纯扩展回调 + 直接 ensure + 命名映射 + 既有 SQLite")
    world = World("compat_direct_map", ignore_measures=True)
    # 不经过接收器，直接用既有 AccumulatingSnapshotFactTable.ensure + 映射 + 同一回调
    world.table.ensure(
        {"aid": "A1", "xh": 10, "jy": 13},
        {"arrival_id": "aid", "unload": "xh", "inspect": "jy"},
    )
    world.wrapper.commit()
    row = world.raw_read(fields=["unload", "inspect", "lag"])
    print("  直接 ensure(带 namemapping) 后独立连接读: %s" % fmt_row(row))
    check(row == {"unload": 10, "inspect": 13, "lag": 3},
          "普通逐条 ensure + 纯 factexpander 回调 + 命名映射仍可用且 lag=3: %s"
          % fmt_row(row))
    world.close()

    # 逐条 ensure 的无变化路径：清检验后再重投同一稀疏单，expander 重算后
    # 差异集为空，ensure 不得发出空 SET 的 UPDATE，也不得计一次写。
    guard_world = World("compat_noop", ignore_measures=False)
    gt = guard_world.table
    gt.ensure({"arrival_id": "A1", "unload": 10})
    guard_world.wrapper.commit()
    gt.ensure({"arrival_id": "A1", "inspect": 13})
    guard_world.wrapper.commit()
    gt.ensure({"arrival_id": "A1", "unload": 11})
    guard_world.wrapper.commit()
    gt.ensure({"arrival_id": "A1", "inspect": None})
    guard_world.wrapper.commit()
    writes_before_dup = guard_world.counter.fact_write_count
    gt.ensure({"arrival_id": "A1", "inspect": None})
    guard_world.wrapper.commit()
    dup_writes = guard_world.counter.fact_write_count - writes_before_dup
    check(dup_writes == 0,
          "普通逐条 ensure 遇到无变化重复单时 0 事实写（空差异守护，实测增量=%d）"
          % dup_writes)
    check(guard_world.raw_read() == {"unload": 11, "inspect": None,
                                     "status": None, "lag": None},
          "逐条 ensure 序列最终状态与批接收一致: %s"
          % fmt_row(guard_world.raw_read()))
    guard_world.close()


def main():
    print("GSB1109-PERSONAL-60029 批接收最少写落库验证")
    print("pygrametl %s @ %s" % (pygrametl.__version__, ROOT))
    print("Python %s ; sqlite3 %s" % (sys.version.split()[0], sqlite3.sqlite_version))
    print("产物目录: %s" % ART)

    section_main()
    section_variant()
    section_ignore_on()
    section_namemapping()
    section_crash_reopen()
    section_equivalence()
    section_compat_direct_mapping()

    print("\n" + "#" * 78)
    print("汇总：每个收件号/检查点的真观测与实测事实写次数")
    print("#" * 78)
    summary = [
        ("主线 main", [
            ("JS-001 补卸货10", "缓冲 lag=None（inspect 尚空）", 0),
            ("JS-002 补检验13", "缓冲 lag=3", 0),
            ("N-001 普通回条", "缓冲 lag=3", 0),
            ("JS-003 卸货改11", "缓冲 lag=2", 0),
            ("AUDIT-1 外部审核", "第二连接提交读 lag=2", 1),
            ("JS-004 显式None清检验(忽略关)", "缓冲 lag=None", 0),
            ("N-002 普通回条", "缓冲 lag=None", 0),
            ("JS-004 完全重复单", "去重 duplicate", 0),
            ("AUDIT-2 外部审核", "第二连接提交读 lag=None", 1),
        ], 2),
        ("变体：N-001 换外部审核", [
            ("AUDIT-0(原N-001)", "第二连接提交读 lag=3（当时真值）", 1),
            ("AUDIT-1", "第二连接提交读 lag=2", 1),
            ("AUDIT-2", "第二连接提交读 lag=None", 1),
        ], 3),
        ("忽略开启对照", [
            ("JS-004 显式None", "保旧 inspect=13 lag=2", 0),
            ("AUDIT-2", "无计划不写，读 lag=2", 0),
        ], 1),
        ("命名映射", [
            ("NM-001/002/003 + AUDIT-MAP", "映射口径下 lag 3 -> 2，一条 UPDATE", 1),
        ], 1),
        ("崩溃重开", [
            ("AUDIT-1 提交后中断", "lag=2 已持久化", 1),
            ("重投 JS-001/002/003", "耐久去重，不重复写历史", 0),
            ("AUDIT-RESUME", "空计划，读 lag=2", 0),
            ("重开后 JS-004 + AUDIT-2", "新清检验一条 UPDATE，读 lag 空", 1),
        ], 2),
        ("等价基准", [
            ("普通逐条 ensure JS-001..004", "观测 3/2/空 与批接收一致", 4),
            ("批接收同序列", "最终行逐字段一致", 2),
        ], None),
    ]
    for name, rows, total in summary:
        print("\n● %s" % name)
        for item in rows:
            print("    - %-34s 观测/结果: %-38s 事实写增量=%s"
                  % (item[0], item[1], item[2]))
        if total is not None:
            print("    => 收件驱动事实写合计: %d 次（计数口径：实际改一个事实主键的一条 INSERT/UPDATE；无变化不计）" % total)

    print("\n" + "=" * 78)
    if FAILURES:
        print("结论: %d 项断言失败:" % len(FAILURES))
        for f in FAILURES:
            print("  - %s" % f)
        sys.exit(1)
    print("结论: 全部断言通过。批接收在观测等价、字段口径一致、崩溃可恢复的前提下，")
    print("      主线事实写由逐条 ensure 的 4 次降为 2 次；首回条外置的变体为 3 次")
    print("      （恰多 1 次）；重复单/普通回条/无变化审核点均 0 写。")
    print("SQL 次数以 SQLite trace 实测分类为准，各场景明细见上。")


if __name__ == "__main__":
    main()
