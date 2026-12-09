# GSB1109-PERSONAL-62417 演示包：双 VCD 诊断台短窗成品

本目录是 `vcd.diagnostic` 引擎的可运行场景，逐条对应题面规则。所有产物均由
`src/vcd/diagnostic.py` 生成，可用包内 `.venv` 或安装了 pyvcd 的 Python 复现。

## 场景数据

- `waves/bench-a.vcd`：诊断台左屏，来源 `A`（车间 A 机），17 个变化事件。
- `waves/bench-b.vcd`：诊断台右屏，来源 `B`（车间 B 机），14 个变化事件。
- `master-aliases.json`：主档中**唯一一条已登记真别名**
  `TRUE-ALIAS-CLK-01`（交接凭据 `HANDOFF-CLK-01`），把 `A:!` 与 `B:!`
  （都叫 `main_clk`）接成同一条物理线 `wire:alias:TRUE-ALIAS-CLK-01`。
- 两文件里的同名字面 `"`（`status_line`）和 `%`（总线）**没有**别名，
  分别是 `wire:A:"` / `wire:B:"`、`wire:A:%` / `wire:B:%`，绝不串值。
- `calibration-tickets.json`：v1 校时票。
  - `A-S1`：原 tick `[0,100)`，段首公共时刻 `0`，每 tick `1`；
  - `A-S2`：原 tick `[100,200)`，段首公共时刻 `100`，每 tick `2`
    （故 A 原 tick 150 → 公共 `100+2*(150-100)=200`，原 tick 190 → 280）；
  - `B-S1`：原 tick `[0,400)`，公共时刻与原 tick 1:1。
- `line-lifecycle.json`：`A:"` 在原 tick 60 停采，同源文件此后无恢复事件、
  无恢复签认 → 位置记为 `undetermined`（未定）。
- `requests.json`：短窗 `W1 = [100, 340)`，**包含左端、不包含右端**。
- `supplement-tickets/CT-A-3-gap.json`：补票 `CT-A-3`，新增 `A-S3`
  覆盖 A 机原 tick 空段 `[200,240)`，段首公共时刻 `300`（与 `A-S2`
  在右端 tick 200 的锚点 `100+2*100=300` 衔接），每 tick `1`。

## 已生成的历史版本（均可重开）

- `products/W1/v001/window.json` + `manifest.json`：补票前成品。
  14 个有效事件、2 个票外待核事件、2 组并发冲突、1 条未定线、3 个时钟段。
- `products/W1/v002/window.json` + `manifest.json`：应用补票后的成品。
  15 个有效事件、1 个票外待核事件、4 个时钟段。
- `products/W1/v002/diff.json`：版本差异。**仅** `A#16`（A 原 tick 220 的
  `b1111 %`）从 `pending_calibration` 变为 `calibrated`，公共时刻 `320`、
  段 `A-S3`；其余 15 条事件逐字段不变，`only_intersecting_waveforms_changed=true`。
- `reports/W1-v001-report.md`、`reports/W1-v002-report.md`：同内容的中文 Markdown 报告。
- `supplements/CT-A-3.json` 与 `bundle.json` 的 `supplements` 列表：`--register`
  登记的补票副本；`v001/` 目录在补票后原样保留，仍可重开。

## 一键复现

在仓库根目录（含 `src/` 与 `.venv/`）执行：

```bash
# 1) 用 bundle 内 requests.json 构建 v001（本演示已归档，重跑会生成新版本目录）
.venv/bin/python -m vcd.diagnostic build --bundle examples/bench-bundle

# 2) 重开任意历史成品（--json 输出原始产品；不带 --json 输出 Markdown）
.venv/bin/python -m vcd.diagnostic reopen \
  examples/bench-bundle/products/W1/v001/window.json

# 3) 渲染 Markdown 报告
.venv/bin/python -m vcd.diagnostic report \
  examples/bench-bundle/products/W1/v002/window.json --out /tmp/w1-v002.md

# 4) 追加补票并生成下一版本 + diff（--register 同时登记到 bundle）
.venv/bin/python -m vcd.diagnostic supplement \
  --bundle examples/bench-bundle \
  --ticket examples/bench-bundle/supplement-tickets/CT-A-3-gap.json \
  --window 100:340 --window-id W1 --register

# 5) 行为规格测试（21 项，含本演示包的冻结契约）
.venv/bin/python -m pytest tests/test_diagnostic.py -q
```

也可以直接用 Python API（探测脚本推荐入口）：

```python
from vcd.diagnostic import DiagnosticBench, WindowRequest, ProductArchive, diff_products

bench = DiagnosticBench.from_bundle("examples/bench-bundle")
product = bench.window(WindowRequest(100, 340, window_id="W1"))  # [100, 340)
print(product.summary())          # 事件/待核/冲突/未定/时钟段计数
print(product.to_markdown())      # 诊断台并排报告

v1 = ProductArchive("examples/bench-bundle").load("W1", "v001")
v2 = ProductArchive("examples/bench-bundle").load("W1", "v002")
print(diff_products(v1, v2))      # 只有真正相交的 A#16 改变
```

`build_window(sources, start, end, tickets=..., aliases=..., lifecycle=...)`
接受内存字节、`BytesIO`、路径或 `SourceSpec` 映射，便于探针用内联 VCD 驱动。

## 题面条款 → 可核证据

- **同名字面可能是不同物理线**：产品 `literals` 目录给出每个
  `(source, id_code)` 的 `wire_id`；`A:"` 与 `B:"`、`A:%` 与 `B:%`
  分属不同 `wire_id`，事件互不串值（见 `tests/test_diagnostic.py`
  `test_same_literal_in_two_files_are_distinct_wires_without_alias`）。
- **主档确有一条已登记真别名**：`aliases` 段仅 `TRUE-ALIAS-CLK-01`
  `status=registered`；`status=proposed` 的别名不产生连接
  （`test_proposed_alias_is_not_a_handoff`）。
- **校时票逐段五要素 + 半开端点**：`clock_segments` 报告
  `source/tick_start/tick_end/common_start/tick_duration`；原 tick 等于段右端
  只属下一段（`test_half_open_endpoint_belongs_to_next_segment`），
  演示中 A 事件 `A#11` 恰在 tick 100，归 `A-S2` 而非 `A-S1`。
- **票外事件校时待核**：v001 的 `A#16`（tick 220，空段）与 `A#17`
  （tick 240）在 `pending_events`，带 `calibration_status=pending_calibration`
  且 `common_time=null`；补票后 `A#16` 校准为 c320，`A#17` 因位于 `A-S3`
  右端且无后续段仍待核。
- **区间左含右不含；左端状态**：`request.interval=[100, 340)`；
  `head` 是处理完所有公共时刻等于 100 的已校时事件后的状态
  （`test_window_left_inclusive_right_exclusive_and_head_after_left_events`）。
- **同一时刻单条线的动作按原文件次序可核**：每条事件带 `seq`（源文件内
  变化事件序号）、`order_in_tick`、`line`；同一 tick 多次动作按序保留，
  窗首取文件次序最后的状态（`test_same_instant_actions_keep_original_file_order`）。
- **不同物理线无交接票不串值**：身份只由已登记别名连接；旧成品那种
  “从同名文件补正常值”的行为被显式禁止，并有测试锁定
  （`test_stopped_line_is_never_filled_from_same_named_other_file`）。
- **同一物理线并发来源冲突则同时保各边沿**：c200 处 `A#14=0` 与
  `B#9=1`、c280 处 `A#15=1` 与 `B#12=0` 各生成一条 conflict，
  `resolution=preserve_all_edges`，窗首 `source_positions` 两边都保留、
  不合并覆盖（`test_registered_alias_conflict_preserves_both_edges_at_left`、
  `test_window_phase_conflict_at_non_left_instant`）。
- **真实未知 / 高阻 / 无恢复凭据未定是不同位置**：`A#12` 的 `x` →
  `state_class=unknown`（`wire:A:#` 窗首），`A#13` 的 `z` → `highz`
  （`wire:A:$` 窗首），`A:"` 停采无恢复 → `undetermined`，
  最后可信值 `1` 仅保存在 `last_credible`，不冒充当前值
  （`test_unknown_highz_and_undetermined_have_distinct_positions`）；
  VCD 原生 `$dumpoff` 无配对 `$dumpon` 也会推导未定
  （`test_vcd_dumpoff_without_dumpon_marks_undetermined`）；
  停后确有恢复事件则恢复为已知状态
  （`test_confirmed_recovery_clears_undetermined_head`）。
- **可重开短窗成品，报源时标、有效事件、各时钟段**：`window.json`
  自包含 `events`（含原始 `tick`/`seq`/`line` 与校准 `common_time`/
  `segment_id`）、`clock_segments`、`head`、`pending_events`、
  `conflicts`、`undetermined`、`stats`；`WindowProduct.load` /
  `open_product` / CLI `reopen` 可重开，并有 JSON 往返测试。
- **补票只改真正相交的波形与有效起点，历史版仍能重开**：
  `diff.json` 与 `test_archive_versions_are_immutable_and_reopenable`、
  `test_supplement_only_changes_intersecting_events`、
  `test_supplement_does_not_touch_unrelated_source` 锁定；
  归档目录不可变，`ProductArchive` 按 `products/<window>/vNNN/` 版本化。
- **内存随短窗原事件、窗首记录与校时索引增长**：引擎用
  `vcd.reader.tokenize` 流式扫描，丢弃窗外已校时事件，只保留窗口事件、
  每线窗首位置与段索引；`test_memory_growth_tracks_window_not_whole_file`
  用 50,001 个事件的大 VCD 验证扫描计数与保留量（窗口 10 条）和峰值内存。
