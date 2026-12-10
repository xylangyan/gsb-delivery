# 纤程当班记录换班补证 · 可复跑核对入口（`shift-check`）

本目录在 `fiber-storage` 种子仓库上新增了一套**纯 Ruby 标准库**的核对子系统，用来还原“老采集进程把单位留在纤程自己的当班记录里”这一历史过程：

- 输入是换班底稿案卷：真实动作日志（JSONL）、部分读到的回单值（JSONL）、登记配置原件（JSON）、班次/纤程谱系（JSON）、缺失创建凭据及其允许候选（JSON）、批准单点更正的更正单（JSON）、批次清单（JSON）。
- 核对时对每个**完整候选赋值**在当前本机 Ruby（开发环境为 Ruby 4.0.7）中**真实创建 Fiber 并重放动作日志**，在同一轮执行里捕获实际读值与对象身份溯源，再与回执已读值逐项比对。
- 只有被所有“重放验证通过的完整解释”共同支持的结论才写入正式层；仍有歧义时输出**两份各自完整、彼此相容的见证**；全部解释都不成立时，输出**实际抵触回执**与**最早无合法历史的动作位置（死端点）**。
- 原始结论与每次更正后的结论分层落盘、分别打开；重放次数、动作范围、批次缓存命中均可查询；已独立证好的无关批次进入内容指纹缓存，整卷复跑时不再重投。

## 快速复跑

```bash
# 1) 跑内置示范案卷（examples/handover-case，默认 --case / --out 已指向它）
ruby bin/shift-check run
# 或使用 harness 的 bundle：
bundle exec ruby bin/shift-check run

# 2) 先独立核验一个无关批次并写入证据缓存
ruby bin/shift-check verify-batch --batch B-ORPHAN

# 3) 原始层核对（默认输出到 ./out）
ruby bin/shift-check run --layer original

# 4) 应用唯一更正 CORR-1，打开补证后的新结论层
ruby bin/shift-check run --layer revision:CORR-1

# 5) 查询重放审计、批次缓存、分层报告与差异
ruby bin/shift-check runs
ruby bin/shift-check batches --case examples/handover-case
ruby bin/shift-check show --layer original --format md
ruby bin/shift-check show --layer revision:CORR-1 --format md
ruby bin/shift-check diff --to revision:CORR-1

# 6) 强制全部批次 live 重放（绕过缓存）
ruby bin/shift-check run --no-cache

# 7) 测试
bundle exec rspec
```

所有命令都接受 `--case DIR` 与 `--out DIR`。`run` 在发现抵触回执时仍正常产出报告（退出码 0）；加 `--strict` 后存在抵触回执时退出码为 3。层报告缺失时 `show`/`diff` 返回 2，案卷非法返回 2。

## 示范案卷的预期结论

`examples/handover-case/` 是一个把题目每个约束都演出来的完整案卷：

- `B-MAIN`（长卷）：同一张带原始身份的表 `tbl:BILL-8848@orig` 被 `S1 → S2 → S3` 三个班次（三条嵌套 Fiber）引用；缺项 `M1`（CRE-8848）、`M2`（CRE-8848-R）。
- 回执 `R1` 同时有空值 `unit`、`ledger.code`，且已读值呈现“顶层来自 CFG-ALPHA（`depot=甲仓`）、内层共享记录来自 CFG-BETA（`ledger.weight=1`，身份标注 `cfg:REG-BETA#...`）”。这是由动作 `seq=5 share_nested` 把 CFG-BETA 的内层 `ledger` 对象挂到继承来的 ALPHA 凭据上造成的——Ruby Fiber storage 只做顶层浅拷贝、嵌套对象按引用共享，正是 `lib/fiber/storage.rb` 所模拟的语义。
- 原始层只有 `M1=I-M1-INHERIT` 这一个全局选择能通过 R1 的同一轮实读；正式行 `ROW-R1` 补出的完整值是
  `{"unit":"吨","depot":"甲仓","seal":"SEAL-OK","ledger":{"code":"L-BETA","weight":1}}`。
  业务底稿里“顶层按继承补 `吨`、内层按 CFG-BETA 候选补 `L-BETA`”的逐字段拼法引用了同一槽位的两个互斥候选；`trap_analysis` 会指出该值在真实历史中是经 `share_nested` 在继承解释下复现的，而不是选择 `M1=CFG-BETA`（那会把 `depot` 变成 `乙仓`，与已读值抵触）。
- 回执 `R3` 只读到两配置共有的 `seal=SEAL-OK`，因此 `M2` 的两个完整解释都通过重放：
  - 见证 `W-B-MAIN-01`：`M2=I-M2-INHERIT-M1`（继承 S2 中 M1 绑定的凭据）→ R3 补 `unit=吨`、`ledger.code=L-BETA`；
  - 见证 `W-B-MAIN-02`：`M2=I-M2-CONFIG-BETA` → R3 补 `unit=千克`、`ledger.code=L-BETA`。
  两份见证包含全部回执（R0/R1/R3）的全套值与同一动作日志摘要，彼此相容。
- 更正单 `CORR-1` 只批准改变 `M2` 这一份创建凭据（选择 `I-M2-CONFIG-BETA`）。`revision:CORR-1` 层中 M2 转为唯一确认，`R3` 成为正式行（`unit=千克`），原始层的两份见证原样保留；`diff_vs_original.json` 记录 `M2: null → I-M2-CONFIG-BETA` 与 `R3 added_formal_row / resolved_witness_receipts=["R3"]`。
- `B-DELTA`（S4→S5，缺项 `M3`，回执 `R4`）：继承候选 `CRD-DELTA-REAL` 重放出 `unit=吨/depot=丁仓`，与 R4 已读的 `千克/乙仓`（身份指向 CFG-BETA，而 M3 允许候选不含 CFG-BETA）抵触；配置候选 `CFG-GHOST` 在原件库不存在，执行到 `seq=12 A-0012` 的 creation 动作时无合法历史。报告 `conflicts[0].dead_end` 精确给出该端点与 `seq 10→11→12` 的残留脉络。
- `B-ORPHAN`（O1/R9/M9，唯一候选 CFG-ORPHAN）与主案卷无共享谱系；`verify-batch` 或首次 `run` 后写入内容指纹证据，后续整卷运行命中缓存、不再重投（`runs` 与 `batches` 可查累计轮次）。

## 案卷数据契约（`shift-check/case@1`）

目录内文件均可由 `case.json` 的 `files` 映射改名；缺省使用下列约定名。所有记录使用字符串键；值树为 JSON 类型。

- `case.json`：`{schema, id, title, batch_order, naive_fills?}`。`naive_fills` 是业务侧逐字段补值尝试，仅用于 `trap_analysis`，**不参与**判定。
- `configs.json`：登记配置原件数组，每项 `{id, identity, title, values}`。`values` 是任意嵌套值树；重放中同一配置对象在一轮内被多个创建共享，嵌套 Hash 按 Ruby 对象身份共享并用于身份溯源。
- `shifts.json`：`{id, title, parent|null, batch, order}`。每个批次必须恰好有一个根班次；`parent` 必须同批，构成 Fiber 交接树。
- `gaps.json`：缺失创建凭据槽位 `{slot, creation, shift, batch, table, candidates[]}`。候选二选一或更多：
  - `{key, kind:"inherit", shift, credential?, slot?, storage_key?, label}`：重放时读取当前交接 Fiber storage 中的符号键（默认 `credential_<credential>` 或 `slot_<slot>`）；
  - `{key, kind:"config", config, label}`：直接绑定登记配置原件的 `values` 对象。
  每个槽位在一次批次核对中只取一个候选，并贯穿该批次整条 Fiber 生命周期的全部回执。
- `actions.jsonl`：按 `seq` 唯一排序的真实动作日志，每行一个动作，字段 `seq, batch, shift, action_id, type`，支持类型：
  - `seed_credential`：`{credential, config}`——以配置值浅拷贝生成凭据记录（顶层复制、嵌套共享），写入当前 Fiber 的 `credential_<id>` 键；
  - `handover`：`{from, to}`——在当前父班次 Fiber 内创建子班次 Fiber（默认继承 storage），`from` 必须等于当前班次；
  - `creation`：`{creation, table, slot}`——按本轮赋值把所选候选记录绑定到当前 Fiber 的 `slot_<slot>`；
  - `share_nested`：`{target_key, path, source_config}`——把某配置值树中 `path` 指向的嵌套对象挂到目标 Fiber 键记录上，用于如实还原旧进程的共享嵌套；
  - `read`：`{receipt}`——按回执的 `reads` 投影在当前同一轮求值并捕获实读值与身份。
- `receipts.jsonl`：`{id, batch, shift, action_seq, table, title, reads:[{path:[...], source:"slot|fiber|config", slot?|key?|config?}], observed:<部分值树，null 表示空值>, identity_at?:{dotted.path: config_identity}}`。`observed` 的非空叶子必须与同轮重放值深相等；`identity_at` 断言该路径容器对象的溯源身份；null 叶子由重放值补齐。
- `corrections.json`：更正单数组；每张更正单 `targets` 必须恰好一项（一个槽位/一份创建凭据），且 `choice.candidate_key` 必须是该槽位的允许候选。层名 `original` 或 `revision:<CORRECTION_ID>`。
- `batches.json`：`{id, title, shifts[]}`。批次是独立核对与缓存单位：批次内是自洽的 Fiber 谱系；跨批次不共享可变凭据状态（可只读引用同一配置原件）。

## 判定与重放原理

1. `ShiftCheck::Case.load` 解析并做交叉引用/约束校验（更正单单点约束、批次单根、seq/id 唯一、投影与槽位引用等），计算整卷 SHA-256 摘要与每批次、每层的内容指纹。
2. `ShiftCheck::BatchReconciler` 对一个批次枚举所有槽位候选的笛卡尔积（更正层用更正选择钉住对应槽位），每个完整赋值启动一次 `ShiftCheck::Replay`。
3. `Replay` 用真实 `Fiber` 执行动作树：根班次 `Fiber.new(storage: {})`，交接动作在父 Fiber 内 `Fiber.new`（原生/`fiber-storage` shim 均为顶层浅拷贝 + 嵌套共享）；所有 Fiber 键为符号；每轮独立 `World`，不跨轮/跨运行共享状态。
4. 每个 `read` 在该轮内求值投影，得到 `captured` 值与基于 `object_id` 侧表的配置身份溯源；`BatchReconciler` 比对 `observed` 非空叶子与 `identity_at`，并检查执行期 `unresolved`（缺配置原件、缺继承键等）。
5. 只有 `ok` 的轮次是**已验证完整解释**：
   - 某槽位在所有已验证解释中选择唯一 → 写入 `credential_decisions`；依赖该槽位且含空值的回执 → 写入 `formal_rows`（含补后完整行、补齐路径、身份轨迹、证据 run/round/动作范围）。
   - 存在多个已验证解释 → 输出 `witnesses`（示范案卷恰为两份），每份是覆盖全部槽位与全部回执的完整解释，并标注分歧槽位、共同确认槽位与同一动作日志摘要。
   - 零个已验证解释 → 输出 `conflicts`：逐回执汇总各轮值/身份抵触，并用执行期 `unresolved` 的最小 seq（否则取读取动作 seq）定位 `dead_end` 与截至该点的动作脉络。
6. `ShiftCheck::Runner` 按 `case.json.batch_order` 逐批编排：缓存有效则复用 `cache/proofs/<batch>-<fingerprint>.json` 中的批次结论（标记 `execution=cache`，不执行动作）；否则 live 重放并在无冲突时写证据；追加 `cache/events.jsonl` 审计事件；组装整卷 `report.json`。
7. `ShiftCheck::Store` 落盘：
   - `runs/<run_id>.json`：每次运行的完整不可变报告；
   - `index.json`：运行历史与层指针（`runs` 命令读取）；
   - `layers/original/` 与 `layers/revision-<ID>/`：`report.json`、`formal_rows.jsonl`、`formal_rows.csv`、`credential_decisions.jsonl`、`witnesses.json`、`conflicts.json`、`summary.md`，更正层另含 `diff_vs_original.json`；
   - `cache/`：批次证据、索引与事件流。
8. 更正差异（`ShiftCheck::LayerDiff`）只读取已发布的两层报告做视图对比；**重放判定路径从不读取 `out/` 中的旧结论**，因此先复核更正层还是先复核原始层都不会串结果（`spec/shift_check/reconciler_spec.rb` 有顺序等价性测试）。

## 作为库使用

```ruby
require "shift_check"

case_bundle = ShiftCheck::Case.load("examples/handover-case")
report = ShiftCheck::Runner.new(case_bundle, layer: "original", out_dir: "out").run
report["formal_rows"]       # 已确认正式行
report["witnesses"]        # 两份完整相容见证
report["conflicts"]         # 抵触回执与死端点
report["summary"]           # 重放轮次/动作数/纤程数/缓存命中
```

`ShiftCheck::BatchReconciler.new(case_bundle, "B-MAIN", run_id: nil).call` 可单独驱动一个批次；`ShiftCheck::Replay` 可直接用于自定义动作日志的 Fiber 重放。

## 测试

```bash
bundle exec rspec                      # 30 个 shift-check 示例 + 不包含 test/ 旧文件
bundle exec rspec spec/shift_check     # 仅新子系统
bundle exec rspec test/fiber/storage.rb # 种子 gem 原有 8 个示例
```

测试覆盖：案卷加载与校验（含双目标更正被拒）、真实 Fiber 重放的值/身份/时序/共享语义、原始层正式行与双见证、冲突死端点、缓存命中与 `--no-cache`、更正分层与复核顺序等价、CLI 子进程端到端。
