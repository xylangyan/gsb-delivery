# GSB1109-PERSONAL-60098 解答：JSON 旧档 + 审批附表的阻挡后备规划

## 结论速览

| 验收范围 / 默认对象 | 最小总费用 | 最优审批计划 | 逐条起机路线回列 |
| --- | --- | --- | --- |
| 只核北区（`north` 相关三路线；D0 北区默认） | **1** | **A** | R1 用 A 的 `north`；R2 用 A 的 `north.levels`；R3 由 A 的 `north`+`north.levels` 覆盖；留一法 A 对三路线均必需 |
| 合看北区+东区，基线 D0（`east.route.early="E-early"` 必须进来） | **2** | **B + C** | R1 必需 **B**；R2 必需 **C**；R3 中 B（祖先 `north` 阻挡）与 C（子根 `north.levels` 自挡）任一即可，B+C 同表互为兜底；东区不被任何选中条点名，`E-early` 正常并入 |
| 合看北区+东区，东区默认收窄 D1（`east={route={}}`，不新增原值） | **1** | **A** | 用真合并重核 A 通过；A 一条的组（`north`、`north.levels`、`east`）同时服务 R1/R2/R3，留一法均必需 |

核心判断链与题目叙述完全一致：北区单看时 A 一条费用 1 最省（它把题目原站实际带阻挡的两个对象路径 `north`、`north.levels` 捆在同一不可拆组里）；合看东区且基线默认仍含 `east.route.early` 时，A 的组内 `east` 阻挡会**少放一个值**，A 被否，只能出 **B+C=2**；把东区可用默认收窄成不添加任何原没有的值后，A 对 `east` 的阻挡不再删掉任何应来值，按**真合并结果**重新核定，**A=1** 重新成为全局最优。

结构化机器可读结果见 `gsb60098/result.json`，完整实跑报告见 `gsb60098/run_output.txt`。

## 根因：null 重复写如何在原库留下“阻挡后备”

原站 HOCON（`gsb60098/data/station.hocon`）：

```hocon
north = null
north = { route = {}, levels = null, levels = { dry = 1 } }
east = { route = {} }
```

用工作区内的原 `hocon` 库解析后直接检查对象标记，得到（见 `gsb60098/run_output.txt` 第 1 节“旧档与原库导出”的 `BLOCK` 列表）：

- `north` 对象：`SimpleConfigObject#ignores_fallbacks? == true`
- `north.levels` 对象：`ignores_fallbacks? == true`
- `north.route`、`east`、`east.route`：`false`

机制链路（全部是原库既有行为，未改库）：

1. `ConfigParser#parse_object` 处理重复键时执行 `new_value.with_fallback(existing)`（`lib/hocon/impl/config_parser.rb:309`）。第二次写 `north` 的值是对象，先前的 `north = null` 是已解析的 `ConfigNull`，作为后备。
2. 已解析对象与“非对象后备”合并时走 `AbstractConfigValue#merged_stack_with_non_object`，因 `resolve_status == RESOLVED` 调用 `with_fallbacks_ignored`（`lib/hocon/impl/abstract_config_value.rb:204`），`SimpleConfigObject#with_fallbacks_ignored` 复制出 `@ignores_fallbacks = true` 的对象（`lib/hocon/impl/simple_config_object.rb:160`）。`levels = null` 后再写 `levels = { dry = 1 }` 同理。
3. 起机合并 `site.with_fallback(defaults)` 时，`SimpleConfigObject#merged_with_object` 对每个键调 `first.with_fallback(second)`；带标记对象在 `AbstractConfigValue#with_fallback` 入口因 `ignores_fallbacks?` 为真而**直接返回自身**（`lib/hocon/impl/abstract_config_value.rb:242`，标记读取见 `lib/hocon/impl/simple_config_object.rb:205`），默认对象的键不再并入。
4. 采集站用原库普通 JSON 导出（`root.render(ConfigRenderOptions.concise)`）得到 `gsb60098/data/archive.json`：

   ```json
   {"east":{"route":{}},"north":{"levels":{"dry":1},"route":{}}}
   ```

   导出只含最终值；null 历史已被消化成不可渲染的合并标记。报表端按普通 JSON 原样读键值没有问题；起机端若直接把这份 JSON 重新解析（标记全为 `false`）再接默认，就会错误并入 `north.route.early`、`north.levels.wet`。

附表的恢复方式因此是：在 JSON 树的审批点名**实际对象路径**上，用同一个原库 API `SimpleConfigObject#with_fallbacks_ignored` 重新装上阻挡位，再走原来的 `with_fallback` / `get_config` / `resolve`。附表只改合并行为，不增删改任何 JSON 字段或值——测试 `spec/unit/gsb60098/appendix_planner_spec.rb` 断言装标记前后 `root.unwrapped` 与 `archive.json` 完全相等。

## 三条登记路线的建模（同一 JSON + 同一张表同时支持）

代码在 `gsb60098/lib/gsb60098/routes.rb`：

- **R1 整树接默认** `whole_tree`：`marked_json.with_fallback(批准默认 D).resolve`。验收：`north.route.early`、`north.levels.wet` 不得出现，`north.levels.dry == 1`、`north.route == {}` 不变；合看场景另要求 `east.route.early == "E-early"`（D0）或 east 保持 `{route:{}}`（D1）。
- **R2 先 `get_config("north.levels")` 再接默认** `sub_get_then_defaults`：`marked_json.get_config("north.levels").with_fallback({wet=2}).resolve`（对应“另一个工位摘 north.levels 接 `{ wet = 2 }`，也不得进 wet”）。验收：子结果只有 `{dry:1}`，`wet` 缺失。
- **R3 先接站点默认再取子配置** `defaults_then_sub_get`：先 `marked_json.with_fallback(D).resolve`，再 `get_config("north.levels")`。验收：取出的子配置 `wet`（D 里的 `"N-wet"`）缺失、`dry == 1`。

每条路线除题目给定事实外，还与**原站 HOCON 神谕**（同路线、同批准默认、直接用带原生标记的 `native_station`）做 `unwrapped` 真合并结果比对；北区范围下 R1 只比 `north` 子树。规划器对审批表全部子集做穷举，按 `[总费用, 条目数, 条目 id 字典序]` 取最优；可行性由上述真实库运行的差异列表决定，不做静态结论排除。

## 关键子集实测状态（规范审批表 A/B/C，费用均为 1）

状态列由原库实跑读出（完整表见 `gsb60098/run_output.txt` 场景一/二/三）：

| 计划 | 费用 | R1 `north.route.early` | R1 `north.levels.wet` | R1 `east.route.early`(D0) | R2 `north.levels.wet`(`{wet=2}`) | R3 `north.levels.wet`(D0) | D0 合看 | D1 合看 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `{}` | 0 | `"N-early"` 误入 | `"N-wet"` 误入 | `"E-early"` | `2` 误入 | `"N-wet"` 误入 | 否 | 否 |
| `{A}` | 1 | absent | absent | **absent（应来）** | absent | absent | **否（少 east 值）** | **是，最优** |
| `{B}` | 1 | absent | absent | `"E-early"` | **`2` 误入** | absent | 否 | 否 |
| `{C}` | 1 | **`"N-early"` 误入** | absent | `"E-early"` | absent | absent | 否 | 否 |
| `{B+C}` | 2 | absent | absent | `"E-early"` | absent | absent | **是，最优** | 是（费用高于 A） |

这张表解释了题目的每一步推理：

- **分别核北区**：A 是唯一费用 1 且同时满足 R1 北区事实与 R2 工位的计划；B 丢 R2（父级 `north` 标记不随 `get_config("north.levels")` 进入子根），C 丢 R1（`north` 自身未挡，`north.route` 会与默认递归合并出 `early`）。
- **合看东区（D0）**：任何含 A 的计划都点名 `east`，使 `east.route.early` 缺失；单 B、单 C 各丢一条路线；`B+C` 以费用 2 全覆盖且不碰 east。
- **收窄东区默认（D1）**：D1 的 east 只有 `route = {}`，A 挡不挡 east 的合并结果都是 `{"route"=>{}}`，于是 A 重新可行且费用 1 最低——规划器对 D1 场景重新跑真合并，而不是复用“ A 被排除”的旧结论。

## 诊断：实际读错的路径与值（原库重开）

`gsb60098/lib/gsb60098/diagnostics.rb` 用 `with_fallback` + `get_config` + 批准默认对象显式重开，输出见 `gsb60098/run_output.txt` 各场景的“原库 with_fallback / get_config 重开诊断”小节：

- **A 在基线 D0 下少放一个值**（`reopen_east`）：
  - 批准默认 `D0.east = {"route"=>{"early"=>"E-early"}}`，提供 `east.route.early = "E-early"`。
  - A 计划下 `get_config("east")` 的子对象 `ignores_fallbacks=true`；`east_site.with_fallback(D0.get_config("east")).resolve` → `{"route"=>{}}`；重读 `east.route.early` = `absent`。
  - 同一重开不装 east 阻挡的对照 → `{"route"=>{"early"=>"E-early"}}`，`east.route.early = "E-early"`。
  - 即实际读错路径：`east.route.early`；实际值：缺失（应为 `"E-early"`）。
- **无附表 / 仅 B 时多放一个值**（`reopen_levels_workstation`）：
  - 工位批准默认 `{ wet = 2 }`；无附表时 `get_config("north.levels").with_fallback({wet=2}).resolve` → `{"dry"=>1,"wet"=>2}`，重读 `wet = 2`（应为缺失，`dry=1` 保留）。
  - 选 C（或 A）后 `north.levels` 子对象 `ignores_fallbacks=true`，同一重开 → `{"dry"=>1}`，`wet` absent。
  - 整树路线上的同类多放：无表时 `north.route.early` 读成 `"N-early"`、`north.levels.wet` 读成 `"N-wet"`；仅 C 时 `north.route.early="N-early"`；这些都被 `Scenario#findings` 结构化为 `unexpected_present` / `missing_expected` / `wrong_value` / `oracle_mismatch`。
- **A 在收窄 D1 下重核**：`D1.east = {"route"=>{}}`，`east.route.early` 默认值为 nil；A 阻挡重开与无阻挡重开结果均为 `{"route"=>{}}`，无差异，A 成立。

## 字面键与两级对象按实际路径计算

`gsb60098/lib/gsb60098/actual_path.rb` 直接用原库 `Hocon::Impl::PathParser`（`Hocon::Impl::Path.new_path`）解析条目路径字符串并保留元素序列：

- `"north.levels"` → 元素 `["north", "levels"]`（两级对象 `north` 下的 `levels`）。
- `'"north.levels"'`（带引号）→ 元素 `["north.levels"]`（名字含点的单条字面键）。

混合文档实测（见 `gsb60098/run_output.txt` 末节“字面键 … 实际路径核算”，并有 spec 断言）：同一 JSON 里同时有两级 `north.levels = {dry:1}` 和字面根键 `"north.levels" = {literal_key:true}` 时，选 C（未引号路径）的阻挡标记只落在 `["north","levels"]`，选引号条目 L 只落在 `["north.levels"]`，互不误点。

## 重叠审批条与复用

`gsb60098/data/approval_entries_overlap.json` 模拟当前部署的许多重叠条：规范 A/B/C 之外，还有更深阻挡点 D（`north.route`，费用 1）、与 A/B/C 同组的高价重复 A2/B2/C2（费用 2–3）、A 的超集 E（费用 4）。规划器的 `MergeCache` 以 `[场景, 阻挡路径签名, 默认对象指纹]` 为键复用已证相同的子配置/默认合并效果：

- 重叠目录 8 条 → 256 个子集，基线下只有 12 个不同阻挡签名，缓存 `hits=250 / misses=12`；最优仍为 **B+C（费用 2）**（`{C+D}` 同为费用 2，字典序 tie-break 落在 B+C；在题目给定的规范审批集 A/B/C 中答案唯一为 B+C）。
- 收窄场景下最优仍为 **A（费用 1）**，缓存累计 `hits=497 / misses=24`。
- 三种场景共用同一规划缓存时，留一法归因的重复评估也全部命中缓存。

原库的解析（HOCON/JSON 两种语法）、`resolve`、`with_fallback`、`get_config`、JSON 渲染导出与 `Path` 解析均原样使用；没有改动 `lib/` 下任何原库文件。

## 如何运行与验证

```bash
# 完整中文报告 + 写 gsb60098/result.json（仅需 ruby 与工作区 lib/）
ruby gsb60098/run.rb

# 只输出结构化 JSON 到 stdout（result.json 仍会更新）
ruby gsb60098/run.rb --json

# 新增验收测试（24 例，覆盖三个费用结论、路线归因、诊断值、字面路径、重叠复用、CLI）
BUNDLE_GEMFILE="$PWD/.gsb/Gemfile" BUNDLE_PATH="$PWD/.gems" \
  bundle exec rspec spec/unit/gsb60098/appendix_planner_spec.rb

# 全量回归：2603 examples, 0 failures, 2 pending（既有 Windows BOM 待办）
BUNDLE_GEMFILE="$PWD/.gsb/Gemfile" BUNDLE_PATH="$PWD/.gems" \
  bundle exec rspec -Ilib -Ispec
```

## 交付物

- 解决方案库：`gsb60098/lib/gsb60098/`（路径模型、审批表、JSON 旧档重建、三路线、场景验收、穷举规划+复用缓存、诊断、报告）。
- 入口：`gsb60098/run.rb`；数据：`gsb60098/data/`（原站 HOCON、三份批准默认、规范/重叠审批表、库导出的 `archive.json`）。
- 结构化结论：`gsb60098/result.json`；实跑报告：`gsb60098/run_output.txt`。
- 验收测试：`spec/unit/gsb60098/appendix_planner_spec.rb`（24 例全绿；全量套件 0 失败）。
