# Creek 库存盘点两版差异核对卷（GSB1109-PERSONAL-62448）

Creek 本身是 XLSX 流式解析器；本目录在其之上新增了一条**可重开的核对卷流水线**：
读取甲册（1900 日期系统）与乙册（1904 日期系统）、发件登记、变动单与第二轮签收记录，
按「工作表永久编号 + 原单号」对行，逐项返回两份档案中**真正的工作表身份与格地址**，
给出可核实的前后类型与值，并产出一份 Creek（及 Excel）可重新打开的 XLSX 核对卷和
JSON 侧车。

## 场景与判定口径

- **日期系统换算**：甲册 `workbookPr` 无 `date1904`，Creek 以 `1899-12-30` 为纪元；
  乙册 `date1904="1"`，纪元为 `1904-01-01`。两纪元相差正好 1462 天。
  甲的日期格 `B2`：格式 `numFmtId=14`、原始序号 `1462` → `1904-01-01`；
  乙新版对应日期格（重排后在 `C2`）：格式 14、序号 `0` → `1904-01-01`。
  同一天跨系统打开判 **未改**（`date_system_identity`），不把序号差 1462 当成日期变更。
- **数量按数量核对**：甲同行箱数格 `C2` 是普通数值 `1462`（General，XML 默认数值类型，
  非日期样式），乙 `B2` 是显式普通零 `0`。该字段按数值比较，结论为**真实更正 1462 → 0**；
  `1462` 与日期序号只是数字巧合，字段按表头对齐、类型各自判定，不会互相串用。
- **四类特殊格**：
  - 两处真的没有来件值（乙 `C3` 日期、`B4` 箱数的 `<c>` 元素缺失）→ `missing_incoming`，
    保留甲册证据，进入「未确认格位」；
  - 一处显式零（乙 `B2` 箱数 `<v>0</v>`）→ 作为数值 `0` 参与更正，写出的核对卷用
    `numFmtId=1` 整数样式承载，Creek 重开得到 `Integer 0`，不会变成空白；
  - 一处空格只留非默认格式（乙 `F5` 自闭合 `<c s="5"/>`，自定义日期格式 `fmt164`）→
    `format_only`，只登记可核查的格式差异；空值不经过日期换算，**不产生虚构日期**。
- **永久编号归属**：以发件登记的「工作表永久编号」对齐 OOXML `sheetId`
  （Creek 原代码读 `sheetid` 小写属性恒为 nil，已修正为 `sheetId` 并暴露 `sheetfile`）。
  新版表可重排、改名（乙主表 `sheetId=2` 改名「接收台盘点新版」且 B/C 列互换）；
  乙重复页 `sheetId=3` 与甲表同名「库存盘点表」、重复原单号 `YD-2026-001` 且箱数报 `99`。
  同一永久编号下原单号唯一；其他永久编号下的同号**不合并**。第一轮对冲突行
  `BD-002` 列实际两处（`2!B2=0` 与 `3!C2=99`）并判 `hold_duplicate` **暂缓该行**，
  其余 7 行照常发布。
- **修订卷**：第二轮签收记录 `QS-2026-01` 明确撤销重复工作表永久编号 `3`；
  `QS-2026-02` 递交应保留原件编号 `YD-2026-001` 与保留编号 `2`；
  `QS-2026-03/04` 递交可读格 `2!B2=0`、`2!C2=0` 作为补证。修订轮中 `3` 的位置保留在
  证据账册但标记「已撤销」，`BD-002` 解除暂缓并发布更正；`BD-001` 结论仍为未改，
  仅证据归属变化。已登记但部件缺失的 `sheetId=4`（`worksheets/sheet4.xml` 不在包内）
  未被撤销，`BD-006` 在两轮都保持 `pending_inaccessible`。
- **只改受影响记录**：第一次出件快照原样保留；`Volume#mark_revision_diff!` 按记录 ID
  对比两轮，`修订影响` 表只列出 `BD-001`（证据/归属变化、结论不变）与 `BD-002`
  （暂缓→更正），其余记录状态逐字不变。
- **稀疏大卷与核对范围**：`RawSheetReader` 用 Nokogiri Reader 流式扫描**登记到的**
  工作表部件，不建 DOM、不按列补空；每个登记页统计格元素/有值格/仅格式格/行数并建立
  原单号→行号索引。源卷其他表无需可访问；`核对范围` 与 JSON `scope` 给出本轮实际扫描
  范围、可访问性与全部未确认格位（记录 ID、档案、永久编号、表名、格地址、原因）。

## 命令行

```bash
# 用任务清单（JSON；相对路径相对于清单所在目录）
bundle exec bin/creek-reconcile examples/gsb1109_inventory/job.json

# 或显式参数
bundle exec bin/creek-reconcile run \
  --jia   甲册-库存盘点-1900.xlsx \
  --yi    乙册-库存盘点-1904-新版.xlsx \
  --register 发件登记.csv \
  --changes 变动单-第一轮.csv \
  --signoff 签收记录-第二轮.csv \
  --out 核对卷.xlsx --json 核对卷.json

# 只输出本轮范围/未确认格位 JSON
bundle exec bin/creek-reconcile scope job.json
```

`job.json` 支持字段：`case_id`、`title`、`jia`、`yi`、`register`、
`changes[]`、`signoffs[]`、`out`、`json`、`first_label`、`revision_label`。
登记表/变动单/签收记录支持 CSV（RFC4180 子集、BOM、CRLF、引号转义）、TSV、JSON
（数组或含 `rows/entries/records/items` 的对象）与 XLSX（经 Creek 按表头读取）。
表头接受中文仓库名称与英文机器名，例如 `工作表永久编号/sheetId/permanent_id`、
`原单号/order_no`、`箱数/cartons`、`盘点日期/date`、`撤销工作表永久编号/revoke_permanent_id`。

## 核对卷工作簿结构

- `说明`：案件、输入档案、规则与状态图例。
- `第一次出件`：第一轮逐项接收台表，甲/乙分列永久编号、表名、格地址、XML 类型、
  数字格式、原始值、类型判定与**重开后类型正确的核对值**。
- `修订卷`：第二轮当前结论，附加 `修订标记`、`修订依据`。
- `逐项证据`：每一处证据位置一行（含轮次、部件路径、样式索引、numFmtId/formatCode、
  原始值、语义类型、显示值、原始零、可访问、已撤销、补证、备注）。
- `重复与暂缓`：重复原单号的全部实际位置与处置。
- `未确认格位`：每轮缺失来件、不可访问、暂缓冲突的格位。
- `核对范围` / `范围汇总`：登记工作表状态与扫描计数、登记唯一性校验、结论分布。
- `修订影响`：两轮之间真正变化的记录。
- `签收撤销`：签收记录及撤销/保留/补证动作。
- 同名 `核对卷.json`：完整结构化结果（两轮 findings、scope、revision_diff、summary）。

## 库 API

```ruby
require 'creek/reconciliation'

volume = Creek::Reconciliation.run_job('path/to/job.json')
volume.first_round.findings        # 第一次出件（不可变快照）
volume.latest_round.findings       # 修订卷当前记录
volume.revision_diff               # 仅受影响记录
volume.latest_round.scope          # 核对范围 + unconfirmed_positions
volume.write_xlsx('核对卷.xlsx')
volume.write_json('核对卷.json')

# 也可直接用对象编排
job = Creek::Reconciliation::Job.new(jia: '甲.xlsx', yi: '乙.xlsx',
                                    register: '登记.csv', changes: ['变动.csv'],
                                    signoffs: ['签收.csv'], out: '卷.xlsx')
Creek::Reconciliation::Reconciler.new(job).run
```

## 代码地图

- `lib/creek/book.rb`：修正 `sheetId` 读取；`base_date` 已支持 `date1904`。
- `lib/creek/sheet.rb`：暴露 `sheetfile` 部件路径。
- `lib/creek/reconciliation/`
  - `cell_ref.rb`：A1 地址与列字母换算。
  - `table.rb`：无外部依赖的 CSV/TSV/JSON/XLSX 登记表读取。
  - `dictionary.rb`：中英表头/字段别名、状态中文标签、册别识别。
  - `cell_evidence.rb`：格证据值对象与跨纪元语义键。
  - `style_catalog.rb` / `evidence_builder.rb`：样式 numFmt/格式码与类型化取值。
  - `sheet_scanner.rb`：流式单表扫描、表头映射、原单号行索引、稀疏统计。
  - `records.rb`：发件登记（含同编号唯一性校验）、变动单、签收记录。
  - `source_book.rb`：Creek 档案包装、永久编号解析、部件可访问性。
  - `finding.rb`：日期同一化、数量核对、格式-only、重复暂缓、待核判定。
  - `reconciler.rb`：归属解析、两轮编排、撤销/补证动作、范围与未确认格位。
  - `volume.rb`：卷模型、两轮快照与修订差异、JSON 输出。
  - `xlsx_writer.rb` / `volume_writer.rb`：Creek 可重开的核对卷写出。
  - `job.rb` / `cli.rb`：任务清单与命令行。
- `spec/support/gsb_scenario.rb`：按题面事实生成的完整canonical 场景
  （双系统工作簿、1462/0 日期、1462/0 箱数、两处缺值、显式零、格式空格、
  重复页 99、缺失部件 4、第二轮签收）。
- `spec/reconciliation/`：19 个端到端场景断言 + 8 个单元/往返断言。
- `examples/gsb1109_inventory/`：可运行示例与已生成的 `data/`、`out/核对卷.xlsx`、`out/核对卷.json`。

## 验证

```bash
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec rspec
# 74 examples, 0 failures（含 Creek 原有 47 例与新增 27 例）

BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby examples/gsb1109_inventory/run_demo.rb
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec bin/creek-reconcile examples/gsb1109_inventory/job.json
```

重开核对卷的关键断言（见 `spec/reconciliation/scenario_spec.rb`）：
修订卷 `BD-001` 甲/乙核对值均被 Creek 解析为 `Date(1904-01-01)`；
`BD-002` 甲核对值为 `Integer 1462`、乙核对值为 `Integer 0`（非 nil、非字符串空白）；
第一次出件 `BD-002` 结论含「暂缓」；证据账册恰有 2 行第二轮被撤销标记。
