# GSB1109-PERSONAL-59928 Time64(9) Nullable 离线核签与批次统一报告

## 任务结论

- 内置不变量校验 21/21 通过：全部符合题述预期
- 小列六原值 `0, NULL, 1500, -1500, 86400000000001, 2000` 的真实 tick、空值位图、两台阅卷机实际 Python 对象格式、九位小数字符串与裁决均已核签，见 `cert_view.json` / `cert_view.md`。
- 原许可状态下实际准出与待核：钟点机准出 0、NULL、1500(字符串)、超一日(字符串)、2000，待核 -1500；时长机准出 0、NULL、-1500(字符串)、2000，待核 1500 与超一日。
- 第二块同局部行号不能借用第一块许可，见 `block2_scope.json`；长块 20006 行逐行隔离出两台结果，见 `long_block_report.json` 与 `long_block_results.json`。
- 分段批次：第一区段确认 0、2000；第二区段读到 1500 等特殊值。原许可下整批无法统一；补齐两台全部已承诺行的字符串许可后生成整批统一字符串方案，并撤回第一区段原对象出件后重签，见 `batch_plan_uniform_string.json`、`withdrawals.jsonl`、`receipts.jsonl`、`recovery_report.json`。
- 不允许撤回的分支判定本批无法统一且不混发列，见 `batch_decision_blocked.json`。

# Time64(9) Nullable 离线核签视图

- 源版本: `GSB1109-PERSONAL-59928/time64(9)/v1`
- 列类型: `Nullable(Time64(9))`，scale=9，1 tick = 1 纳秒，一日 ticks = 86400000000000
- 转换内核: 仓库驱动 `clickhouse_connect.datatypes.temporal.Time64(9)`，driver_backed=True，版本=1.13.0
- 行数 6，真空 1；钟点机确认 5 / 待核 1；时长机确认 4 / 待核 2

## 逐行核签总表

| 块 | 物理行 | 案例 | 真实 tick/null | 分类 | 钟点机实际对象 -> 裁决 | 时长机实际对象 -> 裁决 | 库字符串(9位) |
|---|---:|---|---:|---|---|---|---|
| `blk-59928-1` | 0 | zero | 0 | 日内钟点且 tick 无损 | `datetime.time(0, 0)` -> 准出:object | `datetime.timedelta(0)` -> 准出:object | `000:00:00.000000000` |
| `blk-59928-1` | 1 | true_null | NULL | 真空值 | null -> 并列放行 | null -> 并列放行 | NULL |
| `blk-59928-1` | 2 | t1500_lossy_sub_micro | 1500 | 能取钟点对象但损失亚微秒 tick | `datetime.time(0, 0, 0, 1)` -> 准出:string [LIC-59928-CLK-BLK1-R2-STRING] | `datetime.timedelta(microseconds=1)` -> 待核 | `000:00:00.000001500` |
| `blk-59928-1` | 3 | neg1500_signed_duration | -1500 | 负 tick，放不进日内钟点 | `ValueError: Ticks value -1500 is outside valid range for datetime.time object.` -> 待核 | `datetime.timedelta(days=-1, seconds=86399, microseconds=999999)` -> 准出:string [LIC-59928-DUR-BLK1-R3-STRING] | `-000:00:00.000001500` |
| `blk-59928-1` | 4 | over_one_day_plus_one_ns | 86400000000001 | 超过一日，放不进日内钟点 | `ValueError: Ticks value 86400000000001 is outside valid range for datetime.time object.` -> 准出:string [LIC-59928-CLK-BLK1-R4-STRING] | `datetime.timedelta(days=1)` -> 待核 | `024:00:00.000000001` |
| `blk-59928-1` | 5 | plain_2000_exact_micro | 2000 | 日内钟点且 tick 无损 | `datetime.time(0, 0, 0, 2)` -> 准出:object | `datetime.timedelta(microseconds=2)` -> 准出:object | `000:00:00.000002000` |

## 每行回退/待核依据

### `blk-59928-1` 物理行 0 / zero (tick=0)
- 分类: `clock_exact_within_day` - 日内钟点且 tick 无损
- 原生 int ticks 与字符串互核: `000:00:00.000000000` 解析回 0，无损=True
- 钟点机: 实际 Python 对象 `datetime.time(0, 0)` (time)，按 scale 9 写回 0，无损=True
  - 裁决 `released_object` (py_time)；该 py_time 对象按 Time64(9) 原 scale 写回为 0，与原 tick 0 完全一致，可直接准出，不借用任何字符串许可。
- 时长机: 实际 Python 对象 `datetime.timedelta(0)` (timedelta)，按 scale 9 写回 0，无损=True
  - 裁决 `released_object` (py_timedelta)；该 py_timedelta 对象按 Time64(9) 原 scale 写回为 0，与原 tick 0 完全一致，可直接准出，不借用任何字符串许可。

### `blk-59928-1` 物理行 1 / true_null (tick=NULL)
- 分类: `true_null` - 真空值
- 钟点机: Nullable 位图置位，普通读法收到 Python `None`，核签视图按真实空值独立并列，不参与 tick 无损比较。
  - 裁决 `null_passthrough` (null)；空值位图独立标记为真空，按 null 并列交付，不需要字符串许可。
- 时长机: Nullable 位图置位，普通读法收到 Python `None`，核签视图按真实空值独立并列，不参与 tick 无损比较。
  - 裁决 `null_passthrough` (null)；空值位图独立标记为真空，按 null 并列交付，不需要字符串许可。

### `blk-59928-1` 物理行 2 / t1500_lossy_sub_micro (tick=1500)
- 分类: `clock_time_read_but_ticks_lost` - 能取钟点对象但损失亚微秒 tick
- 原生 int ticks 与字符串互核: `000:00:00.000001500` 解析回 1500，无损=True
- 钟点机: 实际 Python 对象 `datetime.time(0, 0, 0, 1)` (time)，按 scale 9 写回 1000，无损=False，丢失/偏移 500 ticks
  - 裁决 `released_string` (db_string)；钟点机的 py_time 对象只到微秒，写回 1000，丢失 500 个原 tick；原行已获 LIC-59928-CLK-BLK1-R2-STRING 的 db_string 许可，字符串 000:00:00.000001500 可无损写回 1500。
- 时长机: 实际 Python 对象 `datetime.timedelta(microseconds=1)` (timedelta)，按 scale 9 写回 1000，无损=False，丢失/偏移 500 ticks
  - 裁决 `pending_verification` (-)；时长机的 py_timedelta 对象写回 1000，与原 tick 1500 相差 500；该行没有发给本机的 db_string 许可，列入待核。

### `blk-59928-1` 物理行 3 / neg1500_signed_duration (tick=-1500)
- 分类: `clock_cannot_fit_negative` - 负 tick，放不进日内钟点
- 原生 int ticks 与字符串互核: `-000:00:00.000001500` 解析回 -1500，无损=True
- 钟点机: 无法构造对象 - ValueError: Ticks value -1500 is outside valid range for datetime.time object.
  - 裁决 `pending_verification` (-)；钟点机无法给出 py_time 对象（ValueError: Ticks value -1500 is outside valid range for datetime.time object.），且该原版/原块/原行没有发给本机的 db_string 回退许可，列入待核，不得用截断对象顶替。
- 时长机: 实际 Python 对象 `datetime.timedelta(days=-1, seconds=86399, microseconds=999999)` (timedelta)，按 scale 9 写回 -1000，无损=False，丢失/偏移 -500 ticks
  - 裁决 `released_string` (db_string)；时长机的 py_timedelta 对象只到微秒，写回 -1000，丢失 -500 个原 tick；原行已获 LIC-59928-DUR-BLK1-R3-STRING 的 db_string 许可，字符串 -000:00:00.000001500 可无损写回 -1500。

### `blk-59928-1` 物理行 4 / over_one_day_plus_one_ns (tick=86400000000001)
- 分类: `clock_cannot_fit_over_one_day` - 超过一日，放不进日内钟点
- 原生 int ticks 与字符串互核: `024:00:00.000000001` 解析回 86400000000001，无损=True
- 钟点机: 无法构造对象 - ValueError: Ticks value 86400000000001 is outside valid range for datetime.time object.
  - 裁决 `released_string` (db_string)；钟点机无法构造无损 py_time 对象（ValueError: Ticks value 86400000000001 is outside valid range for datetime.time object.）；原行已获 LIC-59928-CLK-BLK1-R4-STRING 的 db_string 许可，字符串 024:00:00.000000001 按九位小数解析回 86400000000001，与原 tick 一致。
- 时长机: 实际 Python 对象 `datetime.timedelta(days=1)` (timedelta)，按 scale 9 写回 86400000000000，无损=False，丢失/偏移 1 ticks
  - 裁决 `pending_verification` (-)；时长机的 py_timedelta 对象写回 86400000000000，与原 tick 86400000000001 相差 1；该行没有发给本机的 db_string 许可，列入待核。

### `blk-59928-1` 物理行 5 / plain_2000_exact_micro (tick=2000)
- 分类: `clock_exact_within_day` - 日内钟点且 tick 无损
- 原生 int ticks 与字符串互核: `000:00:00.000002000` 解析回 2000，无损=True
- 钟点机: 实际 Python 对象 `datetime.time(0, 0, 0, 2)` (time)，按 scale 9 写回 2000，无损=True
  - 裁决 `released_object` (py_time)；该 py_time 对象按 Time64(9) 原 scale 写回为 2000，与原 tick 2000 完全一致，可直接准出，不借用任何字符串许可。
- 时长机: 实际 Python 对象 `datetime.timedelta(microseconds=2)` (timedelta)，按 scale 9 写回 2000，无损=True
  - 裁决 `released_object` (py_timedelta)；该 py_timedelta 对象按 Time64(9) 原 scale 写回为 2000，与原 tick 2000 完全一致，可直接准出，不借用任何字符串许可。


## 第二块许可隔离

- 仅持有第一块许可时审计第二块: 钟点机确认 3、待核 3；时长机确认 3、待核 3。
- 跨块借许可尝试被放行次数: 0（必须为 0）。
- 为第二块逐格补发独立许可后: 钟点机确认 5、时长机确认 4。

## 长块隔离

- 长块 `blk-59928-long` 共 20006 行，真空 1178 行；ledger sha256 `8f1f0a5e5a78ba8a...`。
- 钟点机确认 2734 / 待核 17272；时长机确认 3708 / 待核 16298。
- 一份原 ticks + 空值位图同时交两台；单个不合格对象只产生该行的待核/读取失败记录，不阻断其余行。

## 批次分段、统一与恢复

- 初始方案 `PLAN-BATCH-GSB59928-uniform-string-before-supplement` feasible=False，缺许可项 7。
- 补齐后方案 `PLAN-BATCH-GSB59928-uniform-string-after-supplement` feasible=True，签发项 12（10 个九位小数字符串 + 2 个 null 并列）。
- 撤回 `WDR-BATCH-GSB59928-0001` 覆盖原第一区段 4 条对象回执 ['RCP-00001', 'RCP-00002', 'RCP-00003', 'RCP-00004']；主回执日志共 16 条。
- 恢复核验: 区段1 检查 ok=True；最终检查 ok=True；方案对账 ok=True，活动回执 12 / 计划项 12。
- 源单向读取: 段顺序 ['batch-seg-1', 'batch-seg-2']，读取行 6 / 承诺行 6，每段恰好一次。
- 无补齐分支判定 `DEC-BATCH-GSB59928-UNUNIFIABLE-0001`: 统一可行=False，缺许可 7 项，恢复核验 ok=True，未混发列。

## 产物与复跑

- `tick_ledger.json`: 全部原块的真实 ticks 与空值位图及内容哈希。
- `licenses.json`: 小列原始三份逐格许可；`time64_signoff/` 包内协议代码负责批次补齐许可。
- `cert_view.json` / `cert_view.md`: 小列离线核签视图。
- `string_writeback_offline.json`: 五个非空原行的九位字符串经驱动解析、Native Int64 小端单元打包/解包再格式化的同 ticks 写回核验；`live` 命令另做真实 ClickHouse SQL 字面量写回。
- `block2_scope.json`: 第二块同局部行号的许可隔离与补发对照。
- `long_block_report.json` / `long_block_results.json`: 长块摘要与两台逐行结果。
- `segment_acks.json`: 每个预览区段两台接收端已确认行集合与批次接续回执。
- `batch_plan_initial.json` / `batch_plan_uniform_string.json`: 统一前受阻方案与补齐后整批可签方案。
- `receipts.jsonl` / `withdrawals.jsonl`: 哈希链回执与撤回记录；`recovery_report.json`: 断连恢复核验。
- `batch_decision_blocked.json` / `receipts_blocked_branch.jsonl`: 不允许换格式时的无法统一判定。

复跑离线核签（不需要 ClickHouse 服务，使用仓库驱动真实 Time64 转换）:

```bash
.venv/bin/python -m time64_signoff offline --output-dir signoff_output
```

有 ClickHouse 26.x（含 `enable_time_time64_type`）时执行真实建表、写入与字符串写回核验:

```bash
.venv/bin/python -m time64_signoff live --host localhost --port 8123 --database time64_signoff
```
