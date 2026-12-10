# 厂房巡检通行稽核报表引擎（`InspectionReport`）

本目录是在 rgeo 仓库工作区内新增的、自包含的 Ruby 报表子系统（仅依赖标准库与 `psych`/`json`），
把厂房巡检班“按测段发通行稽核报表”的业务规则落成可执行、可测试、可重开核对的实现。

入口文件：

- 库入口：`lib/inspection_report.rb`（`require "inspection_report"`，`lib/` 已在 bundle 加载路径上）
- 命令行：`bin/inspection-report`
- 测试：`test/inspection_report/*_test.rb`（40 个测试、1.6 万+ 断言，`ruby test/inspection_report/run_all.rb` 一键运行）
- 题面样例批次：`examples/inspection_report/shift-20261211/`

## 业务规则（与题面逐条对应）

- 每条原始复测（`RawPoint`）带：工位号 `station`、原测段号 `segment`、平面位置 `x/y`、
  离地高度 `height`、沿轨里程 `mileage`。旧的纯平面记录允许 `height/mileage` 缺省（`nil`，绝不读成 0）。
- 范围一律从实际原始点计算（`RangeSet`/`ValueRange`），每个维度的最小/最大值带 `min_point_id/max_point_id`，
  因而报表里的每个数字都能查回原测点。题面首末点 `(1,2,90,100)`、`(5,7,99,140)` 算出：
  X `[1,5]`、Y `[2,7]`、高度 `[90,99]`、里程 `[100,140]`；平面角点的里程角标取实际里程端点 100/140，
  不再出现“范围角点里程都是零”。
- 通行签单（`SignOffSheet`）逐段给出签认口径（`SegmentCriterion`）：
  - `plane` 平面工单：只核 `x、y`；
  - `track` 沿轨工单：核 `x、y、mileage`；
  - `full` 完整工单：再核 `height`。
  每个维度的合法区间是闭区间 `[min,max]`，边界算合格；每条维度条件有稳定条件号 `COND-<测段>-<维度>`。
- 每个原测段在一版中只有一种状态（`SegmentEvaluation#status`），判定优先级：
  1. 缺任一所需测量（或签单缺该维区间/无获准签单）→ `pending` 待核；
  2. 齐备且所有条件都在各自签定区间内 → `pass` 通过；
  3. 齐备但任一维度超范围 → `returned` 退回，明细给出超限实际值与原测点号。
- 通过数/待核数/退回数均按**原测段**去重（`ReportVersion.counts`）；同一测段在本版有多个触发条件
  （例如 X 与里程同时超限）也只占一个测段，计数明细附 `pass_segments/pending_segments/returned_segments`。
- 合签范围（`JointRange`，多段包络，如题面 `SEG-A+SEG-B` 的里程 `[100,180]`）只作对账背景，
  引擎永远不用它替代各原测段自己的签认区间；这正是人工把“第一段里程 160”误签合格的根因防线。
- 补签中的抄件（`provenance: copy` 或 `approved: false`，常见“同名同平面范围”）被识别为
  `ignored_copy` 并记录匹配依据（同名且 X/Y 合法区间相同 → `same_name_and_plane_range`），
  不参与判定、不新增测段、不改计数；只有真正获准的原件签单（`approved: true`）生效。
- 版次（`ReportVersion`）是不可变快照；`Builder#apply_supplement` 增量构建新版时，
  只重算被补签涉及的工位，未涉及工位的 `StationReport` 对象原样复用（对象同一、`to_h` 相同、文本明细相同）。
- 每版完整明细可经 `VersionStore::FileStore` 落盘并重开；`VersionDiff` 比较两版，
  列出状态迁移、逐条件 verdict/实测区间/签定区间/超限点变化、计数差与新增抄件。

## 快速体验（题面 canonical 场景，含 1000 个工位）

```bash
bundle exec ruby bin/inspection-report demo \
  --store tmp/demo/store --out tmp/demo/out
```

该场景内置题面全部要素并固定数据，结果为：

- v1 初版：1006 个原测段（6 个叙事段 + 1000 个千工位批段）——通过 1003、待核 1（`SEG-NOH` 缺高度）、
  退回 2（`SEG-OVER` 里程实测 205>180；`SEG-RANGE` 里程实测 185>180）。
- v2 补签生效：抄件 `COPY-SIGN-20261211-01`（同名“一号轨段”、平面 `X[1,5] Y[2,7]`、拟报里程 `[100,160]`）
  被忽略并匹配到 `SEG-A`；获准补签 `APR-GSB1109-62430` 补上 `SEG-NOH` 高度 92、
  用 `P-O2-FIX=175`（`supersedes: P-O2`）更正 `SEG-OVER`、把 `SEG-RANGE` 合法里程更正为 `[160,190]`。
- v2：通过 1006、待核 0、退回 0；随补签改变判定的测段恰为 `SEG-NOH、SEG-OVER、SEG-RANGE`；
  1000 个 `W-000001..W-001000` 工位及 `ST-102/ST-201` 的既签明细对象与内容在两版间完全保持。

产物：`version-<id>.{txt,yaml,json}`（全量明细）、`diff-1-2.{txt,yaml,json}`（版次核对）、
存储目录 `store/versions/<id>.yaml` 与 `store/index.yaml`（可重开）。

## 命令行

```bash
# 跑样例批次（examples/inspection_report/shift-20261211，纯 YAML 数据，6 个叙事段）
bundle exec ruby bin/inspection-report run \
  --batch examples/inspection_report/shift-20261211 \
  --store tmp/batch/store --out tmp/batch/out

# 重开某版并钻取单个测段的全部条件核对
bundle exec ruby bin/inspection-report show --store tmp/batch/store --version 2 \
  --segment SEG-NOH --format text
bundle exec ruby bin/inspection-report show --store tmp/batch/store --version 2 \
  --station ST-203 --format yaml

# 两版核对 / 版次清单 / 单包构建
bundle exec ruby bin/inspection-report diff --store tmp/batch/store --from 1 --to 2
bundle exec ruby bin/inspection-report list --store tmp/batch/store
bundle exec ruby bin/inspection-report build --packet <packet-dir-or.yaml> --id 1 --format json
```

不用 bundler 也可直接 `ruby bin/inspection-report ...`（脚本自行把 `lib/` 加入加载路径）。

## 数据包格式

一个数据包目录可含以下约定文件（均为 YAML，顶层可为数组或 `{points: [...]}` 包装）：

- `raw_points.yaml`（或 `records.yaml`）：原始复测点数组，字段见上；补签包中的更正点用 `supersedes: P-O2` 替换旧点，
  抄件原始点可标 `provenance: copy` 或 `approved: false` 而被排除。
- `signoffs.yaml`：签单数组；每张签单含 `id/kind(original|supplementary)/approved/provenance/approval_id/issued_at/entries`；
  `entries` 为逐段口径，含 `segment/name/work_order/intervals`，`intervals` 每维为 `{min:, max:}`。
- `copies.yaml`：抄件签单数组（加载时自动标记为 `provenance: copy, approved: false`）。
- `joint_ranges.yaml`（或 `merged_ranges.yaml`）：合签范围数组，仅作背景留存。

批次清单 `batch.yaml`：

```yaml
shift: 2026-12-11 早班
versions:
  - id: "1"
    title: 初版班报
    packet: intake-v1          # 相对 batch.yaml 的数据包目录
  - id: "2"
    title: 补签生效版
    packet: supplement-v2      # 基于上一版增量应用
```

## Ruby API

```ruby
require "inspection_report"

packet = InspectionReport::Packet.load_dir("examples/inspection_report/shift-20261211/intake-v1")

builder = InspectionReport::Builder.new
v1 = builder.build_initial(packet, id: "1", shift: "2026-12-11 早班")
v1.counts            # => {"total"=>6, "pass"=>3, "pending"=>1, "returned"=>2,
                     #     "pass_segments"=>["SEG-A","SEG-B","SEG-PLANE"], ...}
v1.segment_evaluation("SEG-OVER").to_h   # 完整追溯：范围、条件、实际值、来源点

supplement = InspectionReport::Packet.load_dir(".../supplement-v2")
v2 = builder.apply_supplement(v1, supplement, id: "2")
diff = InspectionReport::VersionDiff.new(v1, v2)
diff.changed_segment_ids   # => ["SEG-NOH", "SEG-OVER", "SEG-RANGE"]
InspectionReport::Render.text(v2)
InspectionReport::Render.diff_text(diff)

store = InspectionReport::VersionStore::FileStore.new("tmp/store")
store.save(v1); store.save(v2)
reopened = store.open("2")                 # 新旧两版均可重开
InspectionReport.diff(store.open("1"), reopened).to_h
```

`VersionStore::Memory` 提供内存实现；`ReportVersion#to_h/to_json` 与 `ReportVersion.from_h`
支持 YAML/JSON 往返（落盘 YAML 经纯数据归一化，不带锚点别名）。

## 测试

```bash
bundle exec ruby -e 'Dir["test/inspection_report/*_test.rb"].sort.each { |f| require File.expand_path(f) }'
# 或逐文件运行；也可运行单文件：
bundle exec ruby test/inspection_report/evaluation_rules_test.rb
```

覆盖：区间边界与零值回归、四种工单/缺项/超限状态矩阵与优先级、多条件只计一段、
里程 160 误签回归、抄件识别与忽略、补签增量与千工位原样保持、版次落盘重开与差异、
CLI 端到端（含子进程 `bin/inspection-report`）、以及用 RGeo `BoundingBox` 交叉核对平面范围。
