# 南北区 GraphQL 巡检订阅 — 恢复与有界在途对账

本题在 graphql-core 基线仓库中新增了一个独立、可运行、可测试的解决方案包
`inspection_patrol/`，用真实 `graphql.subscribe` 栈承载两个区域订阅，
并用确定性脚本复现题目中的故障时间线。它不修改 `src/graphql/` 库代码。

## 运行出件

```sh
.venv/bin/python run_inspection_scenario.py
# 或
.venv/bin/python -m inspection_patrol
```

默认把完整出件写到仓库根目录 `inspection_patrol_report.json`，并在终端打印
摘要与逐条需求核验；任一核验失败时进程退出码为 1。常用参数：

- `--output PATH`：指定报告路径；
- `--no-load`：跳过 96 事件的有界负载压测。

测试：

```sh
.venv/bin/python -m pytest tests/test_inspection_patrol.py \
    tests/test_inspection_graphql_link.py -q
```

## 时间线与题面映射

脚本严格按题面编排（全部用闸门/谓词同步，不依赖真实睡眠时序）：

1. 北区订阅打开；`N0` 完成表头+明细获取、落库与确认（start/end 回执，
   在途 1→0）。
2. `N1` 的表头在运行开始前已写入 `IdempotentArchive`（“表头已落档”）；
   `N1#1` 只请求明细，首个明细调用被阻塞，长期占用一个全局在途槽。
3. 南区订阅打开；`S1`、`S2` 的结果已就绪，经剩余的一个槽依次确认，
   两次使全局在途达到 2。证据：`N1#1` 区间与 `S1#1`、`S2#1` 区间在
   回执序号上重叠。南区无需等待 N1。
4. 北区连接断开：`drop_connection("north")` 只让北区频道与 N1 的阻塞
   明细调用失败；`N1#1` 以 `interrupted` 结束并释放槽位，生成
   `cancellation` 回执，`subscription_id="north"`、
   `zone="北区"`、`reason="connection_lost"`、`affected=["N1"]`。
   南区任务不受影响。
5. 北区重开，上游重放 `N0` 与未完成的 `N1`：
   - `N0` 已在归档中确认 → 只记 `duplicate_replay` 确认结果与 `dedup`
     回执，**不开启在途区间、不再次落库**；归档中 N0 记录与
     `write_log` 里的 record 写入都恰好 1 条（修复旧代码重复落库）。
   - `N1#2` 启动：归档命中已持久化表头，`_ensure_header` 不再调用
     `fetch_header`（运行期 header 请求只有 `['N0','S1','S2']`），
     只发起第二次明细请求并取回 3 行缺项，落库后给出
     `confirmed_recovered` 确认与 end 回执。恢复“只补 N1 缺项”。
6. 此时对已确认的 `S2` 执行 `reread_confirmed("S2")`：直接从归档读取，
   记 `reread` 确认与 `reread` 回执；`S2` 明细请求始终只有 1 次，
   不因北区重开无关连接而重跑。
7. 收尾 `shutdown()` 分别取消仍在挂起的北区新一代订阅与南区订阅，
   各产生 `reason="shutdown"` 且带正确 `subscription_id` 的取消回执。

## 在途峰值的真实算法

- `AdmissionGate(limit=2)` 是两个订阅共享的全局异步闸门；只有拿到准入后
  才发 `start` 回执。排队等待的事件计入 `waiting`，不计入在途，因此
  负载再大也只会增长队列，不会增长真实在途数。
- `ReceiptLedger` 为每个处理 episode 记录 `start`/`end` 回执及其全局
  序号，形成 `in_flight_intervals`。报告中的
  `peak_in_flight.sweep_from_start_end_receipts` 用区间端点扫算真实峰值，
  并附 `sweep_timeline` 逐步活跃数；同时给出实时高水位
  `observed_high_water` 与闸门高水位，三者在本场景均为 2。
- 负载压测 `run_bounded_load_check` 启动 8 个订阅频道、共 96 个事件，
  其中一个事件永久阻塞到其余 84 个（含另一频道的 84 个事件）排空后才
  放行；结果：96/96 完成，峰值与闸门活跃高水位均为 2，排队高水位 7，
  证明不能用无限增加在途数掩盖阻塞。

## 出件结构（`inspection_patrol_report.json`）

- `receipts`：全部有序回执（`subscription_open`、`start`、`end`、
  `dedup`、`reread`、`cancellation`、`subscription_close`）。
- `in_flight_intervals` 与 `peak_in_flight`：可独立复算的在途区间与峰值。
- `confirmations`：每个事件每次处理的确认结果（`stored` /
  `confirmed_recovered` / `duplicate_replay` / `reread`）。
- `cancellation_receipts`：按订阅区分的取消回执（断连作用域 + 收尾）。
- `upstream_requests`：上游 header/details 请求序列，证明 N1 表头未重请、
  S2 未重跑、N1 明细恰有“阻塞+补项”两次。
- `archive`：表头、最终记录与只增写入日志（N0 唯一）。
- `load_check`：有界负载证据。
- `requirement_checks`：题面十条要求的程序化核验与证据字符串，全部为
  `passed: true` 时 CLI 才返回 0。

## 模块索引

- `inspection_patrol/model.py`：区域、状态、回执/确认/领域数据模型。
- `inspection_patrol/ledger.py`：回执账本、区间峰值扫算、有界准入闸门。
- `inspection_patrol/archive.py`：幂等归档（表头复用、记录唯一、直接重读）。
- `inspection_patrol/gateway.py`：脚本化双订阅 GraphQL 上游（断连/重放/
  阻塞门/请求计数）与异步频道。
- `inspection_patrol/coordinator.py`：订阅消费循环、管线、恢复与取消作用域。
- `inspection_patrol/graphql_link.py`：基于 `graphql.subscribe` 的真实
  GraphQL schema 适配（南北两个 `inspectionStream(zone: String!)`）。
- `inspection_patrol/scenario.py`：题目时间线编排、需求核验与负载压测。
- `inspection_patrol/report.py`：报告装配、JSON 出件与终端摘要。
- `tests/test_inspection_patrol.py`、`tests/test_inspection_graphql_link.py`：
  不变量与真实 GraphQL 栈集成测试。
