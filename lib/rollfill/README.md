# Rollfill — 带出处溯源的滚动填充交割台账

质量台按 Daru 的 `rolling_fillna` 语义生成交割表，但要求每次填充都可追溯：
值从哪一条原测量来、是哪张填充单写的、撤单后出处如何重算，都必须能回查。

本目录是一个纯 Ruby 标准库实现（不依赖 Daru 本体即可运行与测试），与
`Daru::Vector#rolling_fillna!` 的语义逐格对齐，并额外维护出处与历史。

## 与 Daru 对齐的填充语义

见 `lib/rollfill/engine.rb` 与 `lib/rollfill/daru_check.rb`：

- carry 初始为 `0`，与 Daru 的 `last_valid_value = 0` 一致；
- 沿单的方向遍历其原行区间，遇到已填格只更新 carry，绝不覆盖；
- 遇到缺值格写入当前 carry；carry 从未遇到任何供值时，写入造零，并把该零
  标记为 `synthetic_zero`，归属当前填充单；
- 原测量 `0` 是普通有效值，可被后续单借用，但出处是 `observation`，与造零
  的 `synthetic_zero` 可区分。

`DaruCheck.rolling_fillna` 是 Daru 单次填充的数组镜像；`Desk#verify_ticket`
把某张单执行当时可见的供值重放一遍，与单次 Daru 结果逐格核对。

## 核心模型

- `Origin`（`lib/rollfill/origin.rb`）：根证据。`observation(row)` 指向原测量
  行；`synthetic_zero(row, order_id)` 指向造零的单。
- `Cell`（`lib/rollfill/cell.rb`）：一个已填格，含值、根证据、当前写入单
  `Writer` 与实际经过的填充单链 `chain`。
- `Write`：某行一次实际写入的历史记录，组成可点击的行溯源。
- `FillOrder`：一张签准单，含方向与闭区间原行号。
- `Event` / `Ledger`（`lib/rollfill/ledger.rb`）：只追加事件流
  （approve / withdraw / reapprove / observation），撤回与重新判断都是追加，
  不修改历史；支持 JSON 存档，缺段用 `missing_from/missing_to` 区间存档。
- `Materializer`（`lib/rollfill/materializer.rb`）：全量重放的规范答案。
- `Index`（`lib/rollfill/index.rb`）：增量物化，旧卷只建一次索引。
- `Lineage` / `Diff`（`lib/rollfill/lineage.rb`）：行级溯源与两版区间对照。
- `Desk`（`lib/rollfill/desk.rb`）：单列门面，统一台账、索引、快照与对照。
- `Board`（`lib/rollfill/board.rb`）：多列协调器。一张单可在若干列各选一段原行
  区间，同一单号的签准、撤回、重新判断跨列一致；每列仍保留独立台账，并可按目录
  存档/加载。

## 撤回与重新判断

撤回一张单时，`Index` 不重摊整卷：

1. 解析事件得到当前仍有效的单（最新一次 approve/reapprove 生效，withdraw 后
   该单不参与扫描）；
2. 以变动区间为种子，沿“区间相交”做闭包，找到所有可能借到该值的单（含跨区间
   传递借值的桥接单）；
3. 只清除这些受影响单写的格与历史段；不相交旧单的格对象原样保留；
4. 受影响单按有效 seq 顺序在各自区间窗口内重扫，历史按 seq 重排。

补一个原测量同理，只重算可达窗口。随机性质测试
（`spec/rollfill/property_spec.rb`）在每一步变更后断言增量结果与全新全量重放
的格、值、出处、行历史完全一致。

## 两版对照与行溯源

`Desk#diff(row_range, from_seq:, to_seq:)` 返回区间内每个：

- `filled` / `cleared`：从缺变填或从填变回缺；
- `value_changed`：值变化；
- `provenance_changed`：值相同但出处（根证据或写入单链）变化。

`Desk#lineage(row)` 返回该行第一次原测量或造零的单（`root`）、当前写入单、
每次实际经过的填充单链（`fill_chain`）以及完整写入列表（`writes`）。

## 运行

环境离线且无 rspec/minitest，自带零依赖测试运行器：

```sh
ruby run_rollfill_tests.rb
ruby examples/quality_desk_demo.rb
```

测试覆盖题面完整情节（甲乙丙、撤甲、同值异源对照、历史版本）、边界（造零、
观测零借用、交错短单、缺段存档）、持久化往返、Daru 单次核对，以及增量索引对
全量重放的随机等价性和旧卷不相交单的对象级稳定。
