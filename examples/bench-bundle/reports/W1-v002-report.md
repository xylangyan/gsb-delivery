# 短窗波形成品 W1-v002

- Schema: `gsb1109-vcd-window-product/v1`
- 公共时刻区间: `[100, 340)` (左含右不含)
- 版本: `v002`  生成时间: 2026-12-09T20:37:32Z
- 校时索引哈希: `8d3e96b6b0ad8aaa`

## 来源与物理线

| 来源 | 文件 | 标签 | sha256 |
| --- | --- | --- | --- |
| `A` | `/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62417/workspace/examples/bench-bundle/waves/bench-a.vcd` | 诊断台左屏 · 车间 A 机采集 | `fb3713ce84cbbe49` |
| `B` | `/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62417/workspace/examples/bench-bundle/waves/bench-b.vcd` | 诊断台右屏 · 车间 B 机采集 | `5fa5b11be6cea461` |

### 已登记真别名（主档交接）

- `TRUE-ALIAS-CLK-01` [registered] `A:!`(main_clk) ↔ `B:!`(main_clk) → `wire:alias:TRUE-ALIAS-CLK-01`，交接票 `HANDOFF-CLK-01`

## 时钟段（校时票）

| 段 | 票 | 源 | 原 tick [起,止) | 段首公共时刻 | 每 tick 时长 |
| --- | --- | --- | --- | --- | --- |
| `A-S1` | `CT-A-1` | `A` | `0..100` | `0` | `1` |
| `A-S2` | `CT-A-1` | `A` | `100..200` | `100` | `2` |
| `A-S3` | `CT-A-3` | `A` | `200..240` | `300` | `1` |
| `B-S1` | `CT-B-1` | `B` | `0..400` | `0` | `1` |

## 窗首状态（处理完等于左端的事件之后）

### `wire:alias:TRUE-ALIAS-CLK-01` (registered_true_alias)
- 来源 `A` `!`: `known` = `1` @原tick 100 / 公共 100
- 来源 `B` `!`: `known` = `1` @原tick 100 / 公共 100

### `wire:A:"` (independent_literal)
- 来源 `A` `"`: **未定(undetermined)** — capture_channel_stopped_no_recovery_credential；最后可信值 `1`
- 来源 `B`: 无窗首证据

### `wire:A:#` (independent_literal)
- 来源 `A` `#`: `unknown` = `x` @原tick 0 / 公共 0
- 来源 `B`: 无窗首证据

### `wire:A:$` (independent_literal)
- 来源 `A` `$`: `highz` = `z` @原tick 0 / 公共 0
- 来源 `B`: 无窗首证据

### `wire:A:%` (independent_literal)
- 来源 `A` `%`: `known` = `5` @原tick 0 / 公共 0
- 来源 `B`: 无窗首证据

### `wire:B:"` (independent_literal)
- 来源 `A`: 无窗首证据
- 来源 `B` `"`: `known` = `1` @原tick 100 / 公共 100

### `wire:B:%` (independent_literal)
- 来源 `A`: 无窗首证据
- 来源 `B` `%`: `known` = `12` @原tick 0 / 公共 0

## 有效事件（15）

| # | 公共时刻 | 源 | 源时标tick | 字面 | 物理线 | 值 | 状态 | 时钟段 | 序 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | `100` | `A` | `100` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `1` | `known` | `A-S2` | 11 |
| 1 | `100` | `B` | `100` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `1` | `known` | `B-S1` | 6 |
| 2 | `100` | `B` | `100` | `"` | `wire:B:"` | `1` | `known` | `B-S1` | 7 |
| 3 | `140` | `A` | `120` | `#` | `wire:A:#` | `x` | `unknown` | `A-S2` | 12 |
| 4 | `140` | `A` | `120` | `$` | `wire:A:$` | `z` | `highz` | `A-S2` | 13 |
| 5 | `150` | `B` | `150` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `0` | `known` | `B-S1` | 8 |
| 6 | `200` | `A` | `150` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `0` | `known` | `A-S2` | 14 |
| 7 | `200` | `B` | `200` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `1` | `known` | `B-S1` | 9 |
| 8 | `200` | `B` | `200` | `"` | `wire:B:"` | `0` | `known` | `B-S1` | 10 |
| 9 | `250` | `B` | `250` | `%` | `wire:B:%` | `0011` | `known` | `B-S1` | 11 |
| 10 | `280` | `A` | `190` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `1` | `known` | `A-S2` | 15 |
| 11 | `280` | `B` | `280` | `!` | `wire:alias:TRUE-ALIAS-CLK-01` | `0` | `known` | `B-S1` | 12 |
| 12 | `280` | `B` | `280` | `"` | `wire:B:"` | `1` | `known` | `B-S1` | 13 |
| 13 | `320` | `A` | `220` | `%` | `wire:A:%` | `1111` | `known` | `A-S3` | 16 |
| 14 | `320` | `B` | `320` | `"` | `wire:B:"` | `0` | `known` | `B-S1` | 14 |

## 票外事件 · 校时待核（1）

| 源 | 原 tick | 字面 | 值 | 位置 | 文件行 | 事件 |
| --- | --- | --- | --- | --- | --- | --- |
| `A` | `240` | `%` | `0000` | `known` | 42 | `A#17` |

## 并发冲突 · 各边沿同时保留（2）

- `CF-wire_alias_TRUE-ALIAS-CLK-01-001` @公共时刻 `200` 线 `wire:alias:TRUE-ALIAS-CLK-01` [window]: `A#14`(A:!=0[known]), `B#9`(B:!=1[known]) → preserve_all_edges
- `CF-wire_alias_TRUE-ALIAS-CLK-01-002` @公共时刻 `280` 线 `wire:alias:TRUE-ALIAS-CLK-01` [window]: `A#15`(A:!=1[known]), `B#12`(B:!=0[known]) → preserve_all_edges

## 停采无恢复 · 未定位置（1）

- `wire:A:"` 来源 `A:"`: 停于原tick `60`（公共 `60`），无恢复凭据；窗口内未定区间 `[100, 340)`；最后可信值 `1`

## 统计

- `sources`: 2
- `change_events_scanned`: 31
- `calibrated_window_events`: 15
- `pending_events_scanned`: 1
- `pending_events_reported`: 1
- `head_wires`: 7
- `conflict_groups`: 2
- `undetermined_lines`: 1
- `clock_segments_in_window`: 4
- `literal_declarations`: 8
- `retained_records`: 30
