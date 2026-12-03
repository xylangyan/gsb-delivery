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
