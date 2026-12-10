# GSB1109-PERSONAL-62446 共享缩编短本求解器

把题面的图书馆场景形式化为一个**带锁定首条与挂起/封卷语义的最小费用加权集合覆盖**问题，并用纯 Ruby 标准库实现精确求解、逐项复核与阻断签单诊断。

## 问题模型

- **原件 `records`**：仓里经审批的原记录，属于某个**登记组 `group`**，组内有**原先次序 `order`**，每条有**出件费用 `cost`**（非负，保留一次只计一次）。只有 `approved != false` 的原件能进入短本。
- **查阅台 `machines`**：不同年代的机器，各带一组**检索字段**（字段→值，合取匹配；支持精确、数值归一（`"03"` 与 `3`）、`in`、`contains`、`prefix`、`present`，也可直接给 `matches` 命中 ID 表）。
- **检索任务 `searches`**：一台机器在一个登记组上的一次检索。候选集 = 组内满足检索字段的原件，按组内次序排列；`candidate_ids.first` 即该台该组的**真实首条**。
- **保全要求（覆盖约束）**：每个“原来可查”的检索（候选非空）在短本中必须至少保留一件命中原件。候选为空的检索进 `unfindable_groups`（找不到的组，逐项列出）。
- **锁定首条 `locks`（签单）**：只对部分组存在。活跃签单 `(machine, group, record)` 强制：
  1. 该原件必须留在短本中；
  2. 为保证它仍是该台的可见首条，所有在真实候选次序中排在它前面的命中原件都不得保留（删除式缩编只删不排，故锁定首条天然不会被后位记录替换）。
- **目标**：在满足全部活跃约束的前提下，最小化 `Σ cost(r)`（同一原件覆盖多个检索只算一次）。这是加权集合覆盖，求解器用带单点传播、MRV 分支、记忆化、打包下界与贪心上界的分支限界求**精确最优**；小规模另有穷举/DP 对照测试。
- **阻断签单 `blockers`**：签单指向不存在/未审批/对不上检索字段的原件，或其首条保全与“某台唯一结果被强制保留”“另一张签单锁定的首条”冲突时，诊断为真实阻断签单并给出逐项原因。默认成品仍满足全部覆盖与其余签单；阻断签单按挂起处理并在 `blockers` 中交柜台处置。`suspended_locks` 或 CLI `--suspend` 显式挂起的签单完全不参与约束。
- **封卷批次 `sealed_volumes`**：已封卷短本中确认保留的原件作为**不可变强制集**，其签单首条与 `source` 出处原样进入新成品，求解器不会丢弃或重排无关封卷组；本批新记录只参与增量优化。输出 `batch.sealed_volumes_preserved` 逐项核对。

## 输入契约（JSON）

顶层键支持英文规范名与题面中文别名（`原件/查阅机/登记组/签单/挂起/已封卷/选项` 等），键名也接受符号形式（Ruby API）。最小示例：

```json
{
  "records": [
    { "id": "R1", "group": "G1", "order": 0, "cost": 5,
      "title": "甲书", "volume": "卷一", "year": null,
      "fields": { "title": "甲书", "volume": "卷一" },
      "source": "仓库 A / G1 / 第 1 条", "approved": true }
  ],
  "machines": [
    { "id": "M1", "fields": { "title": "甲书", "volume": "卷一" } }
  ],
  "locks": [
    { "id": "L1", "machine": "M1", "group": "G1", "record": "R1" }
  ],
  "suspended_locks": [],
  "sealed_volumes": [],
  "options": { "normalization": "smart", "node_limit": 2000000 }
}
```

- 机器可写 `fields`（对每个登记组各生成一个检索），或写 `searches: [{ id, group, fields|matches }]` 表达多检索；机器/检索也可直接给 `matches: ["R1", ...]` 覆盖字段匹配。
- 锁可带 `search` 消歧；只给 `group + record` 时按组内 canonical 次序锁定组首。
- 数值/文本归一由 `options.normalization` 控制：`smart`（默认：去空白、折叠空格、ASCII 大小写不敏感、整数字面量按数值相等）、`exact`、`compact`。

## 输出报告

`ShortBibliography.solve(input_hash)` 返回 Hash（CLI 输出同构 JSON）：

- `status`：`complete`（无阻断、无未审批唯一组）或 `blocked`。
- `edition`：`record_ids`（按登记组次序+组内次序排列的实际短本）、`records`（含出处）、`cost_items`、`total_cost`、`bibtex`（可被 bibtex-ruby 直接解析的真实 `.bib` 成品）。
- `verification`：每个检索的 `original_first/original_hits/edition_hits/edition_first/found/lock_state`，供查阅台真实首条逐项复核。
- `unfindable_groups`：原本就查不到或命中均未审批的组及原因。
- `locks`：每张签单的 `satisfied / suspended / blocked / retained_not_first / not_honored`、计算首条、前置记录与问题。
- `blockers`：阻碍共同出件的真实签单、类型、冲突明细与 `recommended_action: suspend_signoff`。
- `optimization`：算法、是否精确、探索节点数、最优费用与根下界（二者相等即证明最优）。
- `batch`：封卷组保留清单与封卷原件 ID。

## 用法

```bash
# 控制台：输入 JSON 文件，完整报告写文件，同时产出可打开的 BibTeX 短本
ruby bin/short-bibliography examples/library_instance.json \
  --out examples/short_edition.json --bibtex examples/short_edition.bib

# 也支持 solution.rb input.json output.json 的位置参数约定
ruby solution.rb examples/blocked_instance.json examples/blocked_report.json

# 挂起阻断签单后重开（不影响既有封卷短本）
ruby bin/short-bibliography examples/blocked_instance.json --suspend L_A

# 无参数时从 stdin 读 JSON，报告写 stdout；--strict 在仍有阻断签单时退出码 2
cat input.json | ruby bin/short-bibliography
```

Ruby API：

```ruby
require_relative 'lib/short_bibliography'
report = ShortBibliography.solve(JSON.parse(File.read('input.json')))
report = ShortBibliography.solve_json(File.read('input.json'), suspend: ['L_A'])
ShortBibliography.solve!(input) # status=blocked 时抛 ShortBibliography::BlockedEdition
```

## 验证

```bash
ruby test/test_short_bibliography.rb
# 或与评测环境一致：
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby test/test_short_bibliography.rb
```

`test/test_short_bibliography.rb` 共 23 个用例、1565 条断言，覆盖：

- 题面主例：两台条件互相替代、第三台唯一结果、锁定首条保住、共享原件费用只算一次，最优费用 13（根下界=最优值）；
- 阻断签单诊断 → 可打开成品 `{X1}` → `--suspend L_A` 后 `complete`；
- 挂起签单不强制、未知签单/未审批原件/查不到组的复核报告；
- 封卷批次原样保留 `U1/S1/S2` 与出处，新早期记录不能调换已确认首条；
- 中文别名与“机器直接带检索字段”的柜台原始形状、显式 `matches`、数值归一、BibTeX 转义与 CLI/stdin/根入口；
- 250 组随机小实例与穷举最优对照、12 需求/28 记录中等实例与状态压缩 DP 最优对照，全部一致；
- 40 需求/160 记录压力实例精确求解约 0.07 秒。

示例产物：`examples/library_instance.json` → `examples/short_edition.json` / `examples/short_edition.bib`；
`examples/blocked_instance.json` → `examples/blocked_report.json` / `examples/blocked_suspended_report.json`；
`examples/batch_instance.json` → `examples/batch_report.json` / `examples/batch_edition.bib`。
生成的 `.bib` 已用仓库自带的 bibtex-ruby 6.2.0 解析验证。

## 文件清单

- `lib/short_bibliography.rb`：全部领域模型、匹配引擎、精确求解器、诊断、封卷合并、BibTeX 渲染与 CLI（零第三方依赖）。
- `solution.rb`：根入口，`ruby solution.rb input.json [output.json]`。
- `bin/short-bibliography`：可执行 CLI。
- `test/test_short_bibliography.rb`：完整测试。
- `examples/`：三个题面场景输入与生成的报告/BibTeX 成品。
