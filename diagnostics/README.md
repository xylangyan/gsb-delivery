# GSB1109-PERSONAL-43903 补货批次外键冲突 · SQLite 诊断验证

一套可在本机用 **Sequel + SQLite** 直接运行的诊断验证包。它把“补货导入逐行预检通过、
整批交库才报外键错”的事故固化成可重复样本，自动回答三件事：

1. **出事源单是谁** —— 按同一外层提交规则回放全部子集，反查出最小冲突源单
   `甲(SRC-JIA) + 丙(SRC-BING)`；同事只重放这两单即可得到同一类批末外键失败。
2. **实际归并写入了哪些表** —— SQL 追踪 + 事务内候选快照 + 触发器事件表，
   给出 `source_doc / shelf / inventory_movement / stock_summary /
   summary_rewrite / summary_origin_binding / trigger_candidate_event` 的写入证据。
3. **批末哪个约束先拒绝** —— `PRAGMA foreign_key_check` + 约束注册表映射，
   点名 `fk_summary_rewrite_origin_assoc`（汇总编号链式改写违反原有外键关联）。

## 运行

环境已按 `.gsb-runtime.json` 配好 Ruby 4.0.7 与 `.gsb/Gemfile`（Sequel 来自仓库本身、
minitest）。SQLite 适配器使用离线编译进 `.gems` 的 `sqlite3 1.3.13`（已打 Ruby 4.0
兼容补丁，原生扩展位于 `.gems/ruby/4.0.0/gems/sqlite3-1.3.13/lib/sqlite3/`），
诊断内核会自动把 Sequel `lib/` 与该 sqlite3 `lib/` 加入加载路径，无需联网。

```bash
# 完整诊断：复现 + 子集反查 + 三态证据 + 保全 + 等价校验，打印中文报告
ruby diagnostics/run_diagnostic.rb
# 任务运行时下也可用：
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby diagnostics/run_diagnostic.rb

# 同事版：只重放最小冲突对 甲+丙，输出同一类失败的证据
ruby diagnostics/replay_minimal_conflict.rb

# 完整 minitest 套件（18 个用例 / 175 条断言）
ruby diagnostics/test/batch_diagnostic_spec.rb
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby diagnostics/test/batch_diagnostic_spec.rb
```

退出码：诊断 CLI 与测试套件在全部检查通过时为 `0`；同事重放脚本在**成功复现**
目标指纹时为 `0`（证据确认），指纹不符为 `1`。

运行产物全部在 `diagnostics/tmp/`（已 gitignore）：

- `tmp/run/evidence_report.json` —— 完整机器可读证据（22 项内置检查）。
- `tmp/run/reconcile_ledger.sqlite3` —— 原始对账库样本（缓存规则 + 基准账本 + 基线仓行）。
- `tmp/run/replays/*.db` —— 每次子集/场景重放的独立副本。
- `tmp/colleague/colleague_evidence.json` 与 `colleague/replays/colleague_jiabing.db`。
- `tmp/spec/evidence_report.json` 与 `tmp/spec/replays/` —— 测试套件产物。

## 样本模型（与事故叙述一一对应）

源单顺序固定在 `diagnostics/fixtures/source_orders.json` 的 `canonical_order`，
任何子集重放都只按该顺序过滤，绝不重排：

| 源单 | 角色 | 关键行为 |
| --- | --- | --- |
| 甲 `SRC-JIA` | 甲组 | 授予仓行 `SH-JIA`；J-L2 库存引用**乙提供**的 `SH-YI`（循环货架依赖）；J-L3 与丙共用汇总编号 `SUM-X`，把 SUM-X 从原关联 `SH-ORIG` 改写为 `SH-JIA` |
| 乙 `SRC-YI` | 乙组 | 授予 `SH-YI`；Y-L2 引用**甲提供**的 `SH-JIA`。甲、乙各自单写都在批末被 `fk_inventory_movement_shelf` 拒绝（分别指向 `SH-YI` / `SH-JIA`），**合写合法** |
| 丙 `SRC-BING` | 丙组 | 单写合法（自有 `SH-BING`、`SUM-BING`；对 SUM-X 的单次改写从 `SH-ORIG` 出发，符合原关联）；B-L2 在甲之后把 SUM-X 再改写为 `SH-BING`，改写前关联 `SH-JIA` 不在 `summary_origin_binding` 中 |
| 丁 `SRC-DING` | 无关组 | 只写 `SH-DING` / `SUM-DING`，与甲乙丙无任何表或键交集；加入与否不改变冲突指纹 |

库结构要点（`diagnostics/batch_diagnostic.rb` 的 `SCHEMA_SQL`）：

- `cached_import_rules`：已缓存的校验规则（`RULE-SHELF-COORD`、
  `RULE-SUMMARY-ORIGIN` 携带目标约束名、`RULE-QTY-POSITIVE`、`RULE-BASELINE-READ`）。
  逐行静态预检只读这张缓存表，因此四单的行内预检全部通过。
- `baseline_ledger`：可正常读的基准账本（SUM-X@SH-ORIG 期初 100+40，另有 BL-003）。
- `shelf`：仓行表，所有“指到仓行”的发现都落到 `shelf_code` 坐标。
- `stock_summary`：汇总表；库存表触发器 `trg_inventory_ai_summary`
  对每笔库存做 UPSERT 归并（含 `shelf_code` 改写），并写
  `trigger_candidate_event` 候选事件。
- `summary_origin_binding`：**原有外键关联登记**（基线 `(SUM-X, SH-ORIG)`；
  新汇总的首次关联由 `trg_summary_ai_origin` 只登记不改写）。
- `summary_rewrite`：`trg_summary_au_rewrite` 记录每次归并改写的
  `from_shelf_code → to_shelf_code`；其上复合外键
  `fk_summary_rewrite_origin_assoc(summary_no, from_shelf_code)
  REFERENCES summary_origin_binding(summary_no, origin_shelf_code)`
  就是甲+丙链式改写在批末被拒绝的约束。
- 所有业务外键均 `DEFERRABLE INITIALLY DEFERRED`；批次执行器在事务内再设
  `PRAGMA defer_foreign_keys=ON`，完整复刻“外层提交规则”：
  一个外层 Sequel 事务 → 每源单一个保存点（成功 RELEASE）→ `COMMIT` 交库边界统一校验。

## 关键结论（本次样本的确定性结果）

- 整批 `甲→乙→丙→丁`：所有源单的行内缓存规则预检通过、8 笔库存 SQL 全部发出、
  触发器产生 8 条候选与 4 条改写记录；`COMMIT` 时唯一（因而最先）拒绝的是
  **`fk_summary_rewrite_origin_assoc`**，违例坐标
  `summary_rewrite.summary_no="SUM-X"; from_shelf_code="SH-JIA"`，
  Sequel 包装为 `Sequel::ForeignKeyConstraintViolation`
  （底层 `SQLite3::ConstraintException: FOREIGN KEY constraint failed`）。
- 子集扫描：`{甲}`/`{乙}` 是货架循环依赖失败；`{丙}`、`{丁}`、`{甲乙}`、
  `{丙丁}`、`{甲乙丁}` 接受；`{甲,丙}` 是命中目标约束的**最小集合**
  （另带甲缺 SH-YI 的货架发现，诊断器一并列出）；`{甲乙丙}` 是与整批
  指纹完全一致（仅目标约束一条）的纯净重放集合；`{甲乙丙丁}` 与 `{甲乙丙}`
  约束指纹相同，证明丁不影响证据。
- 受理计划修正：`AcceptancePlan` 把互相提供货架的甲、乙划为一个联合受理单元
  （同一外层提交 + 逐单保存点）。计划提交后的 `inventory_movement`(5 行)、
  `stock_summary`(3 行)、`summary_rewrite`(3 行)、`summary_origin_binding`(3 行)
  与一条独立的“真正交库”参考实现逐行相同，也与手工黄金账
  （SUM-X=148@SH-JIA、SUM-JIA=42@SH-YI、SUM-YI=35@SH-JIA）完全一致。
  甲+丙的汇总改写冲突是独立的硬阻塞，诊断已将其与甲乙货架依赖分离。

## 三态区分与保全

- **SQL 没发出去**：零数量探针 `SRC-PROBE-ZEROQTY` 被缓存规则
  `RULE-QTY-POSITIVE` 在写库前拦截；SQL 追踪中 `INSERT` 计数全为 0。
- **触发器已产生候选值**：外层事务内同一连接可读到 8 笔库存、8 条候选事件、
  5 条汇总、4 条改写；这些都是未提交候选。
- **结果真正提交**：`COMMIT` 后由全新连接读到；提交前另开的读者连接只能看到
  种子状态（基准账本 3 行、缓存规则 4 条、SUM-X 仍为 SH-ORIG/140），
  看不到任何批次写入。
- **出错保全**：所有重放都在种子库的**副本**上进行；原始对账库
  `tmp/run/reconcile_ledger.sqlite3` 的逻辑校验和在全部运行前后不变；
  失败批次副本因 COMMIT 外键失败而整体回滚，其校验和与种子完全一致，
  相关读者连接全程可读基准账面。

## 用例索引（`diagnostics/test/batch_diagnostic_spec.rb`）

- `test_01` 环境/适配器；`test_02` 缓存规则与基准账本可读。
- `test_03/04` 整批提交边界失败与首个约束点名。
- `test_05/06` 最小冲突反查与同事重放同类失败。
- `test_07/08` 丙合法、丁无关且不改变指纹。
- `test_09/10` 甲/乙单写的延迟货架用例，分别指到仓行 `SH-YI`/`SH-JIA`。
- `test_11/12` 三态区分（未发出 / 候选不可见 / 提交可见）。
- `test_13` 原对账库与读者账面保全。
- `test_14/15` **正常保存点内预检**指到缺失仓行 `SH-GHOST`、候选产生后
  `ROLLBACK TO SAVEPOINT`，新读者可见 0 行；SQL 追踪含
  `SAVEPOINT autopoint_*` 与回滚语句。
- `test_16` 甲乙联合受理计划与真正交库/黄金账行级等价、保存点痕迹。
- `test_17` 22 项编排检查全绿且证据 JSON 可解析。
- `test_18` 同事脚本作为独立入口可运行并复现证据。

## 代码布局

- `diagnostics/fixtures/source_orders.json` —— 源单顺序、四组源单、探针、基线与缓存规则数据。
- `diagnostics/batch_diagnostic.rb` —— 引导、DDL/触发器、样本建库与种子、
  SQL 追踪、边界探针/约束映射、预检器与导入管线、`BatchRunner`、
  `DiagnosisSession`（子集扫描/最小反查/联合计划/交库参考）、黄金账与行比较。
- `diagnostics/evidence_collector.rb` —— 端到端证据编排与 22 项不变量检查。
- `diagnostics/run_diagnostic.rb` —— 中文报告 CLI，写 `evidence_report.json`。
- `diagnostics/replay_minimal_conflict.rb` —— 同事最小冲突重放入口。
- `diagnostics/test/batch_diagnostic_spec.rb` —— minitest 套件。
