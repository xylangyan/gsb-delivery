# receiving_station — pypeln 收件站检验编排

GSB1109-PERSONAL-62400 的交付实现：收件站用 **pypeln** 的线程流把工单原件
送过若干道检验，按**独立工单**结清，保留每件的办件顺序与真实来源。

纯 Python（标准库 + `pypeln`，无新增依赖）。核心代码：

| 文件 | 职责 |
| --- | --- |
| `domain.py` | `WorkOrder / ItemSpec / StageSpec / Receipt / Delivery`、状态与处置枚举、稳定身份、dict/中文键兼容 |
| `history.py` | `HistoryStore`：SQLite 追加式台账（工单、回条、阶段确认、出件、事件），历史不进 Python 堆 |
| `sources.py` | `SourceCabinet`（来源/柜）：每柜**全程串行**接任务 + 并发计数；`StageTask` 路由；真实来源归属 |
| `station.py` | `ReceivingStation`：128 活跃窗口、幂等结算、撤回/晚到回条状态分离、出件、订阅总线、恢复 |
| `runner.py` | `PipelineRunner`：有限拓扑 DAG 的 `pypeln.thread.map` 流水线 + 前置门；`process_orders_ordered` 保序普通流 |
| `scenario.py` | A(三道/慢第三道)、B(两道齐)、C(另一柜) 规范剧本与 `report.json/report.md` |
| `growth.py` | 128 上限 + 10× 历史增长 / 峰值内存探针 |
| `__main__.py` / `../solve.py` | 命令行入口 |

## 题面要求 → 实现位置

| 题面事实/约束 | 行为与入口 | 测试 |
| --- | --- | --- |
| 工单列出每件全部阶段与内部先后 | `WorkOrder.create(id, [stage...])`；阶段默认按声明顺序成链，也可用 `depends_on` | `test_chinese_key_dict_inputs_and_stable_ids`、`test_explicit_precedence_and_multi_item_delivery_order` |
| A 获准三道、慢来源缺第三道 | 剧本 `A=[1,2,3]`，`CAB-A3` 门控；A 停在 `in_progress` 且 missing=`3` | `test_canonical_demo_report_and_artifacts` |
| B 两道有效回条到齐却没出件（错误现象） | B 的第二张 `APPLIED` 回执立即产生 `Delivery(OUT-B)`，不等待 A | `test_b_delivered_as_soon_as_two_receipts_arrive_while_a_waits_for_third` |
| 取消 A 连累另一柜的件 | `cancel_order("A")` 只改 A 的状态；pypeln 流水线不做全局停止；C 门释放后照常出件 | `test_cancel_scopes_to_order_and_other_cabinet_continues`、规范剧本 |
| 各来源只能顺序接一次 | 每个 `SourceCabinet` 一把串行锁覆盖整个 handler；`snapshot().max_concurrency==1` | `test_each_source_serializes_tasks_even_under_pypeln_workers` |
| 工单/回条稳定身份 | `order_id`、`receipt_id`（默认 `RC-<wo>-<item>-<stage>`）、`delivery_id=OUT-<wo>`；SQLite 主键去重 | 全部用例 |
| 按独立工单结清、保留顺序与真实来源 | 每单独立状态机；`Delivery.trace()` 按声明顺序给出 `(item,stage,receipt,source)` | `test_explicit_precedence...`、B/A/C 断言 |
| B 到齐可交；A 撤回/已确认回条/撤回后旧回条分开 | 处置枚举 `applied / duplicate_receipt / duplicate_stage / invalid / unknown_* / late_after_withdrawal / closed_order`；撤回后 A3 记为 `late_after_withdrawal`，不复活、不出件 | `test_cancel_a_separates_withdrawal_confirmed_and_late_receipt` |
| 已确认阶段不因同一工单重发再办 | 回条 id 重放→`duplicate_receipt`；同阶段新回条→`duplicate_stage`；新 runner 重发同一工单时已确认阶段在派发前跳过，柜执行次数不变 | `test_duplicate_stage...`、`test_resend_same_order_does_not_reexecute_confirmed_stages`、`test_ordinary_ordered_stream...` |
| 正式活跃窗口最多 128；撤回 A 立即占名额释放 | `ReceivingStation(max_active_orders=128)`；第 129 张抛 `ActiveWindowFull`；`cancel`/交付即从热窗口移除；晚到回条不占名额 | `test_active_window_hard_cap_128_and_withdrawal_frees_slot` |
| 来源拖延/用户断开，其它工单从真实确认办结 | runner 前置门 + 每柜独立锁；慢源门控时 B/C 先交付；`subscribe()` 断开（`unsubscribe`）或满队列丢弃都不阻塞结算线程 | `test_slow_source_stall_does_not_block_other_order`、`test_subscriber_disconnect...`、`test_bounded_slow_subscriber...` |
| 活动工单外历史增十倍、峰值内存不增长 | 历史全部落 SQLite 文件；热 `_active` 仅≤128；`run_growth_probe` 测 tracemalloc 静息堆比 | `test_history_growth_tenfold_keeps_heap_flat_and_window_bounded` |
| 普通原有流顺序含义保持 | `process_orders_ordered(..., ordered=True)` 末端 `pl.thread.ordered` 按源索引排序，20 单逆延迟仍按输入序返回 | `test_ordinary_ordered_stream_preserves_input_order`、`test_pypeln_ordered_stage...` |

## 快速使用

```python
from receiving_station import ReceivingStation, WorkOrder, Receipt, SourceCabinet, PipelineRunner

station = ReceivingStation()                 # 默认 128 活跃窗口 + 临时 SQLite 台账
station.register(WorkOrder.create("B", ["1", "2"]))
station.submit_receipt(Receipt.create("RC-B-B-1", "B", "1", "CAB-B"))
result = station.submit_receipt(Receipt.create("RC-B-B-2", "B", "2", "CAB-B"))
assert result.delivery is not None            # B 立即出件
print(result.delivery.trace())                # 顺序 + 真实来源

station.cancel_order("A")                    # A 撤回（释放名额）
station.submit_receipt(Receipt.create("RC-A-A-3", "A", "3", "CAB-SLOW"))
# -> ReceiptResult(disposition=LATE_AFTER_WITHDRAWAL, order_status=WITHDRAWN)
```

pypeln 流水线方式（检验在 pypeln worker 内执行并结算）：

```python
sources = [SourceCabinet("CAB-B", handler=lambda task: None)]
runner = PipelineRunner(station, sources, workers=8)
runner.add_orders([WorkOrder.create("B", ["1", "2"])])
runner.start()
runner.wait_delivery("B", timeout=5)
runner.wait_drained()
runner.close()
```

也可以直接喂 dict（含中文键）：`WorkOrder.coerce({"工单": "A", "阶段": [{"阶段号": "1", "来源": "柜1"}]})`。

## 运行验证

```bash
# 交付验收套件（19 项，约 1 秒）
.venv/bin/python -m pytest tests/test_receiving_station.py -q

# 规范 A/B/C 剧本（写出 report.json / report.md / station-history.db）
.venv/bin/python solve.py receiving_station_report
.venv/bin/python -m receiving_station demo --out receiving_station_report

# 128 上限 + 10x 历史增长内存探针
.venv/bin/python solve.py --growth
.venv/bin/python -m receiving_station growth --base 20 --factor 10 --out receiving_station_growth
```

最近一次实测（本机 macOS / Python 3.12.13 / pypeln 0.4.9）：

- `tests/test_receiving_station.py`：**19 passed**；
- `tests/` 全量：25 passed（含上游 `test_mixtures.py` 的 6 个 thread/sync/task 混合用例），
  5 个 `pl.process` 用例因本工作区绝对路径过长（工作区 110 字符、`TMPDIR` 83 字符）
  导致 multiprocessing Manager 的 AF_UNIX socket `path too long` 而失败——
  该失败在初始快照基线即存在，与本交付无关；本实现只使用 `pl.thread`。
- 规范剧本 `success: True`，6 个阶段任务全部 drain，无 pipeline error；
  5 个柜 `max_concurrency` 全为 1；台账 `applied=5 / late_after_withdrawal=1 / deliveries=2 / withdrawn=1`。
- 增长探针（base=8, factor=10）：第 129 张工单被拒、撤回后名额即时释放；
  80 个归档工单全部结清并移出热窗口；静息 Python 堆增长比 < 1（不随 10× 历史增长）。

## 设计说明

- **状态分离**：`orders.status`（registered/in_progress/delivered/withdrawn）是工单生命周期；
  `receipts.disposition` 记录每张回条的落点；`stage_confirmations` 是“已确认阶段”的唯一权威
  （主键 `(order_id,item_id,stage_id)`，`INSERT OR IGNORE`）。三者互不覆盖。
- **有界热状态 + 无界历史**：`ReceivingStation._active` 只保留活跃工单（≤128）；
  交付/撤回即 `pop`，全部事实在 SQLite。需要跨进程/重启恢复时传入 `history_path=`，
  重开 `HistoryStore` 后 `ReceivingStation` 会重建活跃状态与已确认阶段。
- **并发安全**：station 一把可重入锁 + history 一把 RLock + 单连接（`check_same_thread=False`）；
  回调/订阅 fan-out 在锁外且异常隔离，慢观察者不会阻塞结算。
- **顺序语义**：单件阶段按声明顺序经前置门执行；出件 trace 按声明顺序；
  跨工单的普通批量流用 `pypeln.thread.ordered` 保持输入顺序。
