# Time64(9) Nullable 离线核签视图 (GSB1109-PERSONAL-59928)

在 `clickhouse-connect` 默认读法之外新增的离线核签层。输入是 ClickHouse Native
`Nullable(Time64(9))` 小列的一份真实 Int64 ticks 与 Nullable 空值位图；输出对每个
原行保存真实 tick 或 null、两台旧阅卷机实际拿到的 Python 格式、是否按原 scale
无损写回、以及该行是直接准出、凭原行许可回退字符串，还是只能待核。

本包不修改驱动的默认读取行为，也不依赖网络或常驻服务即可跑完整个核签与批次协议：
转换内核直接调用本仓库 `clickhouse_connect.datatypes.temporal.Time64(9)` 的真实
方法（`_ticks_to_time` / `_ticks_to_timedelta` / `_ticks_to_string` /
`_string_to_ticks` 及对应写回），与 Native 列解码时走的是同一套算术。

## 场景数值与结论

`Time64(9)` 的 1 tick = 1 纳秒；Python `datetime.time` 与
`datetime.timedelta` 都只有微秒分辨率，所以亚微秒 tick 会被截断。

| 原 tick | 空值位图 | 库字符串(9 位) | 钟点机 `datetime.time` | 钟点写回 | 时长机 `datetime.timedelta` | 时长写回 |
|---:|---|---|---|---:|---|---:|
| `0` | 0 | `000:00:00.000000000` | `time(0, 0)` 无损 | 0 | `timedelta(0)` 无损 | 0 |
| `null` | 1 | `NULL` | `None`（真空独立） | - | `None`（真空独立） | - |
| `1500` | 0 | `000:00:00.000001500` | `time(0, 0, 0, 1)` 丢 500 tick | 1000 | `timedelta(microseconds=1)` 丢 500 | 1000 |
| `-1500` | 0 | `-000:00:00.000001500` | 越界，无法构造 | - | `timedelta(days=-1, seconds=86399, microseconds=999999)` | -1000 |
| `86400000000001` | 0 | `024:00:00.000000001` | 超过一日，越界 | - | `timedelta(days=1)` 丢 1 tick | 86400000000000 |
| `2000` | 0 | `000:00:00.000002000` | `time(0, 0, 0, 2)` 无损 | 2000 | `timedelta(microseconds=2)` 无损 | 2000 |

三类问题分开归档：

- `true_null`：真实空值，空值位图独立并列，不需要字符串许可。
- `clock_cannot_fit_negative` / `clock_cannot_fit_over_one_day`：放不进日内钟点
  （负 tick 或 `tick >= 86400 * 10^9`）。
- `clock_time_read_but_ticks_lost`：能取钟点对象，但微秒截断导致写回不等于原 tick
  （`1500`）。
- `clock_exact_within_day`：`0`、`2000` 两种对象都无损，直接准出，不借用任何许可。

原许可状态（只作用于 `blk-59928-1` 的指定物理行）下的实际准出/待核：

- 钟点机：准出 `0`(对象)、`NULL`、`1500`(字符串, `LIC-59928-CLK-BLK1-R2-STRING`)、
  `86400000000001`(字符串, `LIC-59928-CLK-BLK1-R4-STRING`)、`2000`(对象)；
  `-1500` 无钟点字符串许可，待核。
- 时长机：准出 `0`(对象)、`NULL`、`-1500`(字符串,
  `LIC-59928-DUR-BLK1-R3-STRING`)、`2000`(对象)；`1500` 与超一日无时长字符串许可，待核。

## 许可作用域

每份许可的键是 `(source_version, block_id, physical_row, machine, signing_format)`，
没有通配符。第一块 `blk-59928-1` 物理行 2 的 `1500` 许可不能用于第二块
`blk-59928-2` 同一局部行号 2；测试与 `block2_scope.json` 显式证明跨块借用命中数为 0，
并演示为第二块逐格补发独立许可后才准出。批次补齐许可也是“每行每机一张”的精确记录
（`grant_kind="batch_supplement"`），不是整列通配。

## 分段批次、统一签发与恢复

`protocol.py` 实现前向只读游标 `ForwardOnlySource`（每个区段只读一次，读完即耗尽）、
哈希链回执 `ReceiptStore`（JSONL 持久化）、撤回记录 `WithdrawalLog`、统一方案规划器
和断连恢复核验器。演示剧本 `run_batch_scenario` 覆盖题述全部节拍：

1. 第一区段 `batch-seg-1` 只含 `0`、`2000`，两台均以各自无损 Python 对象确认，
   产出 4 条对象回执与区段接续回执。
2. 模拟断连：从 `receipts.jsonl` 重载回执，对照已读 tick 台账与许可核验（检查点 1 通过）。
3. 恢复后单向读第二区段 `batch-seg-2`：`1500`、`-1500`、`86400000000001`、`NULL`。
   原许可下钟点机确认 1500/超一日字符串与 null，时长机只确认负值字符串与 null。
4. 整批统一检查要求一栏一个签发类型；两种 Python 对象都无法覆盖全部特殊行，
   统一到九位小数字符串需要两台对全部 5 个非空承诺行都有精确字符串许可。
   初始方案 `feasible=false`，缺 7 张许可。
5. 执行补齐（10 个行/机键，其中 3 个原许可已存在）后方案 `feasible=true`，
   12 个签发项（10 字符串 + 2 null）。
6. 第一区段已按对象出件，格式切换必须先撤回原 4 条回执
   （`WDR-BATCH-GSB59928-0001`），再按字符串重签 4 条并关联 `replaces_receipt_id`
   与撤回号；第二区段补齐 3 条原待核回执。最终 16 条回执中 4 条被撤回，
   12 条活动回执与统一方案逐项对账一致；恢复核验复查每条回执的原块、物理行、
   tick、规则 ID 与许可作用域，并能检出篡改。
7. 另一分支 `batch_decision_blocked.json`：不补齐、不允许换格式时判定
   `BATCH_CANNOT_UNIFY_UNDER_CURRENT_LICENSES`，不混发两份互不兼容的列，
   第一区段对象出件仅作为已确认预览保留。

## 长块隔离

`fixtures.long_block_matrix()` 生成 20006 行（前 6 行是题述边界值，其后固定种子 LCG
确定性 ticks 与约 6% 空值位图）。同一份 ticks+位图台账交两台逐行核签；任何一行的
`datetime.time` 转换抛错（负/超日）都被捕获为该行的读取失败与待核，不会像驱动一次性
`query_formats={"Time64":"time"}` 列解码那样让整列读取失败。结果在
`long_block_results.json`（两台各自的 `[phys_row, tick, decision, format]` 数组），
摘要与台账哈希在 `long_block_report.json`。

## 运行

```bash
# 离线全流程：核签视图 + 第二块隔离 + 长块 + 批次协议 + 全部产物与内置校验
.venv/bin/python -m time64_signoff offline --output-dir signoff_output

# 仅跑回归测试（本仓库 pytest 配置带 -n 4，venv 无 xdist 时覆盖 addopts）
.venv/bin/python -m pytest tests/unit_tests/test_time64_signoff.py -o addopts="" -q

# 真实 ClickHouse 26.x（Time64 需要 enable_time_time64_type=1）：
#   docker compose -f docker-compose.yml up -d clickhouse
.venv/bin/python -m time64_signoff live --host localhost --port 8123 \
  --username default --password "" --database time64_signoff
```

`live` 命令建 `Nullable(Time64(9))` 表，按三个块写入与离线相同的 ticks，用驱动
`query_formats={"Time64":"int"}` 读回原生 ticks/位图并与造值逐格比对，读取服务器
`toString(val)` 与安全子集（0、2000）的 `time` 对象；然后把每份已批准的九位字符串
作为 SQL 字面量插入写回表，由服务器解析回 `Time64(9)` 并读回 ticks，断言与原 tick
相同，产物为 `live_cert_view.json`、`live_string_writeback.json`、
`live_readback.json`、`live_report.md`。

本作者环境没有运行中的 ClickHouse 且离线网络/容器 socket 被沙箱阻断，因此仓库内
`signoff_output/` 是离线命令的真实运行结果（21/21 内置校验通过，16 个 pytest 通过）；
字符串写回在离线侧由 `string_writeback_offline.json` 证明
（驱动解析 -> Native Int64 小端单元 -> 解包 -> 重格式化同 ticks），真实库写回通路
已实现并可在带 ClickHouse 的核验环境直接运行。

## 模块与产物

- `time64_signoff/core.py`：scale-9 编解码适配（驱动优先，纯 Python 同算术兜底）、
  坐标/许可/裁决数据模型、逐行核签引擎。
- `time64_signoff/fixtures.py`：题述六值矩阵、第二块、长块生成器、批次区段。
- `time64_signoff/licenses` 逻辑在 `core.LicenseLedger`：精确键许可台账。
- `time64_signoff/protocol.py`：前向源、回执链、撤回、恢复核验、统一方案与剧本。
- `time64_signoff/artifacts.py`：离线编排、Markdown 报告与全部 JSON/JSONL 产物。
- `time64_signoff/server_io.py`：真实 ClickHouse 建表/读写/字符串写回。
- `time64_signoff/cli.py` / `__main__.py`：`offline` / `live` / `all` 命令。
- `tests/unit_tests/test_time64_signoff.py`：16 个离线回归测试，锁定全部关键数值、
  许可作用域、隔离性、协议流转、回执篡改检出与端到端产物。

产物目录 `signoff_output/`：`tick_ledger.json`（全部块 ticks+位图+哈希）、
`licenses.json`、`cert_view.json`/`cert_view.md`、`string_writeback_offline.json`、
`block2_scope.json`、`long_block_report.json`/`long_block_results.json`、
`segment_acks.json`/`segment_acks.jsonl`、`batch_plan_initial.json`、
`batch_plan_uniform_string.json`、`receipts.jsonl`、`withdrawals.jsonl`、
`receipts_blocked_branch.jsonl`、`recovery_report.json`、
`batch_decision_blocked.json`、`run_summary.json`、`REPORT.md`。
