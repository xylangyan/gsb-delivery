# 月结分类迁移台账（Settlement）

在 Daru 之上实现的月结数据分类迁移与复核层。入口文件：

- `lib/settlement.rb`：全部领域模型与构建逻辑（仅依赖 `daru` 与 Ruby 标准库）。
- `lib/daru/settlement.rb`：`require 'daru/settlement'`  shim；`require 'daru'` 也会自动加载本库，并提供 `Daru::Settlement` 命名空间别名。
- `lib/monthly_settlement.rb`、`lib/settlement_migration.rb`：等价 `require 'settlement'` 的入口别名。
- `scripts/acceptance_east_west.rb`：东西两店验收脚本（53 项断言，零依赖测试框架）。
- `spec/settlement_migration_spec.rb`：与验收脚本同契约的 RSpec 规格。

运行验收：

```bash
ruby scripts/acceptance_east_west.rb        # 退出码 0 表示全部通过
bundle exec ruby scripts/acceptance_east_west.rb
```

## 业务契约到实现的映射

| 业务要求 | 实现位置 / 行为 |
| --- | --- |
| 用 Daru 分类索引按门店和商品建小表，每份分区独立分配短码 | `Settlement::Partition#table` 构造 `Daru::DataFrame`，行索引为 `Daru::CategoricalIndex`，标签为 `[门店, 短码]`；短码解析只使用该分区自己的 `CodeDictionary`，不存在全局码表 |
| 两个旧门店分类合成一个新类；商品号有本地含义 | `Settlement::CategoryCrosswalk` 以 `(scope=门店/旧分类命名空间, 旧路径)` 为键做批准对照，支持多对一；东店 `0→X`、西店 `0→X`；同一短码 `5` 经各自字典分别解析为常温 `S` 与冷藏 `T` |
| 两条可追溯明细进同类不同商品，且 Daru 索引/过滤仍可读 | `MigrationLedger#explicit_table` 输出带 `Daru::CategoricalIndex([新类, 商品])` 的 `Daru::DataFrame`，可用 `df.where(df[:new_category].eq('X'))`、`df.index.categories` 等原接口读取；每行保留 `source_id/source_ref/trace` |
| 日表只说旧类 0 有 9 件，不得按近期 S/T 销量比例摊开 | `kind: :daily` 的类级行只形成类级 `reported_total` 行或上级 `residual` 行；库中没有任何按比例分摊代码，账本不产生商品维度行 |
| 另有已签旧子类小计，只公布真正能推知的行 | `LedgerBuilder#build_rollup_lines` 按旧路径树形滚算：叶子已签子类直接公布（`signed_subtotal`），父级控制总额减去直接子项得到算术余量（`residual`，如 `9-4-3=2`）留在共同上级；父控制总额本身不作为加性行重复公布 |
| 普通缺码 / 旧字典未发码 / 业务真的为空三态可区分 | `CodeDictionary#resolve` 对空码返回 `:missing_code`，对有码无字典项返回 `:unissued_code`；`Partition#empty_declarations` 与行内 `empty: true` 产生 `:business_empty`（qty=0 的显式行）。`MigrationLedger#code_state_counts` 分桶 |
| 恢复老小计要指回参与那次统计的原分区，而非当前两份合计 | `Settlement::ArchiveEntry` 不可变快照保存 `participating_partition_ids` 与 `contributions`；`ArchiveRegistry#restore` 返回 `RestoredSubtotal`，值与溯源都来自归档；不读取当前分区。验收用 10 月归档 100（`P-EAST-OCT/P-WEST-OCT`，60/40）对比当前 11 月两店合计 21 |
| 新账能读出最细已确定层级，无依据余量留在共同自洽上级，可对照原账分开复核 | `MigrationLedger#resolution_report` 按新类节点给出 `finest_determined_level`（product/subcategory/category）、各粒度已定量与 `unsupported_remainder`；`MigrationLedger#reconcile` 产出 `ReconciliationReport`，含 `old_frame` 与 `new_frame` 两个独立 Daru 表，逐 `(namespace, time_key, 旧类)` 核对 `delta`，全部守恒 |
| 多表重叠小计会把余量加两次：先给矛盾分区与可核最小范围 | `LedgerBuilder#detect_conflicts` 对同 `(namespace, 时间, 旧路径)` 且覆盖分区交集非空的小计生成 `Settlement::Conflict`/`ConflictReport`；`Conflict#minimal_range` 给出 `overlapping_partition_ids`（覆盖交集）、时间、旧/新类路径与双方来源；重复事实被隔离（`quarantined_fact_ids`），账本合计不重复；`build!` 抛 `OverlapConflictError` 并携带报告 |

## 典型用法

```ruby
require 'settlement'

dict_east = Settlement::CodeDictionary.new(entries: {
  5 => { product: 'S', name: '常温商品', temperature: 'ambient' }
})
east = Settlement::Partition.new(
  id: 'P-EAST-NOV', namespace: 'east', store: '东店', period: '2026-11',
  kind: :detail, dictionary: dict_east,
  rows: [{ ref: 'E1', old_category: 0, short_code: 5, quantity: 10 }]
)
west = Settlement::Partition.new(
  id: 'P-WEST-NOV', namespace: 'west', store: '西店', period: '2026-11',
  kind: :detail,
  dictionary: Settlement::CodeDictionary.new(entries: {
    5 => { product: 'T', name: '冷藏商品', temperature: 'chilled' }
  }),
  rows: [{ ref: 'W1', old_category: 0, short_code: 5, quantity: 8 }]
)
crosswalk = Settlement::CategoryCrosswalk.new([
  { scope: 'east', old_path: [0], new_path: ['X'], approved: true },
  { scope: 'west', old_path: [0], new_path: ['X'], approved: true }
])

result = Settlement::LedgerBuilder.new(crosswalk: crosswalk).build(partitions: [east, west])
result.ledger.resolved_product_lines.map { |l| [l.new_category, l.product, l.quantity] }
# => [["X", "S", 10], ["X", "T", 8]]

result.ledger.explicit_table.where(result.ledger.explicit_table[:product].eq('T'))[:quantity].to_a
# => [8]

report = result.ledger.reconcile(east.reconciliation_accounts + west.reconciliation_accounts)
report.conserved? # => true
```

日表 + 已签子类 + 重叠归档、归档恢复等完整示例见 `scripts/acceptance_east_west.rb`。

## 设计约束

- 不做任何基于历史销量比例的商品级摊分；证据不到商品粒度时，金额停在可自洽的上级节点并带状态与依据（`basis`）。
- 所有金额行互不重叠、可加；父级控制总额只用于滚算，不会与子类行同时作为加性行入账。
- 归档是不可变记录；恢复操作不触发当前表重算。
- 冲突优先于合并：检测到重叠小计时报告矛盾与最小范围，并隔离重复来源；严格模式直接抛错。
