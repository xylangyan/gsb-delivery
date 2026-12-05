# GSB1109-PERSONAL-60049 批核放行核验报告

- 问题编号：`GSB1109-PERSONAL-60049`
- 运行管线：`slugify.slugify(algorithm='modern') with recorded config knobs`（python-slugify 9.2.0，Python 3.12.13）
- 所有路径与见证均由 `tools/gsb60049_batch_report.py` 调用真实 `slugify` 现代管线生成，机器可读证据见 `gsb60049_witnesses.json`。
- 普通 `slugify()` 默认入口与未启用批核的用法保持不变；批核规划是 `slugify.batch_review` 的显式可选层。

## 一、结论：可共同放行的最低许可成本方案

在 10 件档案、11 条登记配置记录中，规划器枚举了 16 个“每件选一条批准配置”的组合，按**去重后的配置许可成本**（同一配置记录被多件复用时只付一次许可）取最低可行集：

- 选定方案许可成本：**14**（按件计成本为 18）
- 任意工位交错顺序下均无占用冲突、无已签别名占用、每件都到达真稳定名：**是**（`safe=True`）
- 选定的去重配置：`cfg-alpha-settle`, `cfg-blue-wait`, `cfg-frost-stop`, `cfg-green-hold`, `cfg-gsb-color`, `cfg-harbor-direct`, `cfg-mist-distinct`, `cfg-mist-shared`

| 档案 | 实际初始短名 | 工位 | 选定原批准配置 | 真稳定名（真实重复核对） | 链上实际名称 |
|---|---|---|---|---|---|
| `A-GREEN` | `gsb-g7-green` | 工位一（WS-1） | `cfg-green-hold` | **`green`** | `gsb-g7-green` → `hold` → `green` |
| `A-BLUE` | `gsb-b2-blue` | 工位二（WS-2） | `cfg-blue-wait` | **`blue`** | `gsb-b2-blue` → `wait` → `blue` |
| `A-ALPHA` | `alpha` | 工位一（WS-1） | `cfg-alpha-settle` | **`omega`** | `alpha` → `omega` |
| `A-CORAL` | `gsb-c3-coral` | 工位一（WS-1） | `cfg-gsb-color` | **`coral`** | `gsb-c3-coral` → `coral` |
| `A-DUNE` | `gsb-d4-dune` | 工位二（WS-2） | `cfg-gsb-color` | **`dune`** | `gsb-d4-dune` → `dune` |
| `A-EMERALD` | `gsb-e5-emerald` | 工位一（WS-1） | `cfg-gsb-color` | **`emerald`** | `gsb-e5-emerald` → `emerald` |
| `A-HARBOR` | `gsb-h8-harbor` | 工位二（WS-2） | `cfg-harbor-direct` | **`harbor`** | `gsb-h8-harbor` → `harbor` |
| `A-MIST-1` | `gsb-m1-mist` | 工位一（WS-1） | `cfg-mist-distinct` | **`mist-one`** | `gsb-m1-mist` → `mist-one` |
| `A-MIST-2` | `gsb-m2-mist` | 工位二（WS-2） | `cfg-mist-shared` | **`mist`** | `gsb-m2-mist` → `mist` |
| `A-FROST` | `gsb-f6-frosting` | 工位一（WS-1） | `cfg-frost-stop` | **`frost`** | `gsb-f6-frosting` → `frost` |

关键决策：`A-BLUE` 放弃仍走旧中转 `hold` 的 `cfg-blue-hold`（成本 1，但与 `A-GREEN` 在 `hold` 相撞），改用已登记的后批批准 `cfg-blue-wait`（成本 3，中转名 `wait`）；`A-ALPHA` 放弃 alpha↔beta 循环配置，改用稳定的 `cfg-alpha-settle`；`A-HARBOR` 改用不碰已签别名 `signed-harbor` 的直达配置；`A-MIST-1` 改用 `cfg-mist-distinct`，避开与 `A-MIST-2` 共用终名 `mist`。

## 二、可用的原批准配置（接件台登记的真实参数）

配置参数即真实传入 `slugify(algorithm='modern', ...)` 的 `replacements`（有序字面量规则）、`stopwords` 与正长度上限 `max_length`；链上动作均使用 `replacement_stage='post'`（清理与停词之后执行替换，规则按登记顺序逐条生效）。

| 配置 ID | 许可成本 | 停词 | max_length | 实际字符串替换（按顺序） | 本批用途 |
|---|---|---|---|---|---|
| `cfg-green-hold` | 1 | `gsb` | 32 | `hold`→`green`；`g7-green`→`hold` | ✅ 入选放行方案 |
| `cfg-blue-hold` | 1 | `gsb` | 32 | `hold`→`blue`；`b2-blue`→`hold` | ⛔ 仅作冲突/循环见证，未入选 |
| `cfg-blue-wait` | 3 | `gsb` | 32 | `wait`→`blue`；`b2-blue`→`wait` | ✅ 入选放行方案 |
| `cfg-alpha-cycle` | 1 | （无） | 32 | `alpha`→`be7a`；`beta`→`alpha`；`be7a`→`beta` | ⛔ 仅作冲突/循环见证，未入选 |
| `cfg-alpha-settle` | 2 | （无） | 24 | `alpha`→`omega` | ✅ 入选放行方案 |
| `cfg-gsb-color` | 2 | `gsb` | 24 | `c3-coral`→`coral`；`d4-dune`→`dune`；`e5-emerald`→`emerald` | ✅ 入选放行方案 |
| `cfg-harbor-via-signed` | 1 | `gsb` | 24 | `signed-harbor`→`harbor`；`h8-harbor`→`signed-harbor` | ⛔ 仅作冲突/循环见证，未入选 |
| `cfg-harbor-direct` | 2 | `gsb` | 24 | `h8-harbor`→`harbor` | ✅ 入选放行方案 |
| `cfg-mist-shared` | 1 | `gsb` | 24 | `m1-mist`→`mist`；`m2-mist`→`mist` | ✅ 入选放行方案 |
| `cfg-mist-distinct` | 2 | `gsb` | 24 | `m1-mist`→`mist-one` | ✅ 入选放行方案 |
| `cfg-frost-stop` | 1 | `gsb`, `f6` | 5 | `frosting`→`frosting-winter` | ✅ 入选放行方案 |

已签别名（永久占用，任何链节点都不得落入）：`legacy-green`, `old-blue`, `signed-harbor`。

正长度上限不是装饰：`cfg-frost-stop` 的替换先把 `frosting` 写成 `frosting-winter`，`max_length=5` 的现代硬切在第一次真实核对时截出 `frost`（同一调用把上限置 0 会得到 `frosting-winter`）；第二次核对 `frost` 保持不变，真稳定名为 **`frost`**。

## 三、两件经过中转名 `hold` 再分别到 `green`、`blue` 的小件

以下每条边都是一次真实的 `slugify` 核对调用；同一份选定配置从初始名一直用到稳定。

### 3.1 `A-GREEN`（工位一，`cfg-green-hold`）

- 第 1 次核对：`gsb-g7-green` —slugify→ `hold`
- 第 2 次核对：`hold` —slugify→ `green`
- 第 3 次核对：`green` —slugify→ `green`

稳定判定：再次核对 `green` 仍得 `green`，真稳定名为 **`green`**。

### 3.2 `A-BLUE` 旧中转方案（工位二，`cfg-blue-hold`）

该配置的真实核对链（逐次真实 `slugify` 调用）：

- 第 1 次核对：`gsb-b2-blue` —slugify→ `hold`
- 第 2 次核对：`hold` —slugify→ `blue`
- 第 3 次核对：`blue` —slugify→ `blue`

固定点确认：再核 `blue` 仍为 `blue`，旧方案下真稳定名也是 **`blue`**；问题只在中转名 `hold` 的并发占用。

## 四、仍选旧中转 `hold` 方案的两个工位最短冲突重放

对仅含两件的工位范围注册表做带记忆 BFS（状态为各件当前链位置；到达同一位置元组的不同交错只算一个状态），最短冲突长度为 **2 步**；带记忆 BFS 只访问并合并了 7 个联合位置状态（含命中态），同一位置元组的不同工位先后不重复铺开：

| 步 | 工位 | 档案 | 配置 | 本次核对（真实输出） | 步后占用（档案→短名） | 冲突 |
|---|---|---|---|---|---|---|
| 1 | 工位一（WS-1） | `A-GREEN` | `cfg-green-hold` | `gsb-g7-green` → `hold` | A-GREEN→`hold`, A-BLUE→`gsb-b2-blue` | — |
| 2 | 工位二（WS-2） | `A-BLUE` | `cfg-blue-hold` | `gsb-b2-blue` → `hold` | A-GREEN→`hold`, A-BLUE→`hold` | ❌ 'hold' occupied by A-GREEN@node1 and A-BLUE@node1 |

冲突本质：第 1 步后工位一的 `A-GREEN` 停在中转名 `hold`（允许等在中间一步）；第 2 步工位二的 `A-BLUE` 把 `gsb-b2-blue` 也核成 `hold`，两个同时办理的件占用同一短名。该重放长度 2 已由成对链节点索引和 `depth = node_index_a + node_index_b` 的最短深度交叉验证，不存在更短的冲突次序。

## 五、后一件改用另一中转名 `wait` 后的共同放行

`A-BLUE` 改选已登记的 `cfg-blue-wait`（规则 `wait`→`blue`、`b2-blue`→`wait`，停词 `gsb`，max_length=32，成本 3）后，真实链为：`gsb-b2-blue` → `wait` → `blue`。

对两件做任意交错顺序的全状态可达性核验：`safe=True`，最短冲突深度 = None（`None` 表示链节点集两两不交）。`A-GREEN` 链占用 `gsb-g7-green/hold/green`，`A-BLUE` 新链占用 `gsb-b2-blue/wait/blue`，加上各自初始名，集合完全不相交；两件可在两个工位交错办理、任一步等待，都能各自到达 `green` 与 `blue`。

## 六、同件 `alpha → beta → alpha` 的真实合法循环

`A-ALPHA` 的原批准 `cfg-alpha-cycle` 用三条有序后置替换实现真实二循环（占位编码 `be7a` 防止同一次调用内规则串联消解）：

```text
replacements = [('alpha', 'be7a'), ('beta', 'alpha'), ('be7a', 'beta')]
stopwords = ()  max_length = 32  replacement_stage = 'post'
```

从实际初始短名 `alpha` 起重复**这一个**配置 8 次的真实输出：

`beta` → `alpha` → `beta` → `alpha` → `beta` → `alpha` → `beta` → `alpha`

即 `alpha → beta → alpha → beta …`，链检测在第 2 次调用后回到首节点，登记为 `status='cycle'`、`cycle_nodes=('alpha','beta')`：这是 python-slugify 真实可复现的合法配置循环，但该件永远到不了稳定名，不能进入放行集。

对同件的另一个单独配置 `cfg-alpha-settle`（`[('alpha','omega')]`，max_length=24）重复 6 次的真实输出：

`omega` → `omega` → `omega` → `omega` → `omega` → `omega`

一次即到 `omega` 且后续核对保持固定点；规划器为 `A-ALPHA` 选定该配置，真稳定名为 **`omega`**。

## 七、整批规划对重复配置、相同前缀与各类占用的处理

- **配置重复使用**：`cfg-gsb-color` 一条记录同时被 `A-CORAL`/`A-DUNE`/`A-EMERALD` 引用（规则内含三条 `代码-词→词` 映射），`cfg-mist-shared` 被 `A-MIST-1`/`A-MIST-2` 引用；成本按去重配置记录计，复用不重复付许可。
- **大量相同短名前缀**：9 件初始名共享 `gsb-` 前缀并由各自配置的停词 `gsb` 统一剥除；占用判定比较的是每次核对后的**完整短名**，前缀相同不构成冲突，完整名相同才构成占用。
- **已签别名**：`A-HARBOR` 的旧批准第一跳落到 `signed-harbor`（在 `signed_aliases` 中），分析器在深度 1 即判别名占用，故该配置不可选；最短别名重放为 1 步：工位二 `A-HARBOR`：`gsb-h8-harbor` → `signed-harbor`（撞已签别名）。
- **相同最终名仍算占用**：`A-MIST-1` 与 `A-MIST-2` 共用 `cfg-mist-shared` 时都稳定到同一终名 `mist`；任意交错下二者可同时停在 `mist`，判 pair 冲突（最短深度 2）。
- **没离开的初名仍算占用**：每个链的节点 0 就是实际初始名并参与两两相交；若某配置使初名成为固定点，该初名始终被此件占用，其他件链上落入同名即冲突（单元测试 `tests/test_batch_review.py` 有专门构造）。

### 7.1 未切换的“每件取最便宜原批准”方案诊断

该原始组合去重许可成本仅 8，但 `safe=False`、`chains_stable=False`，全部阻断项（按最短深度排序）：

| 阻断 | 名称 | 最短深度（核对步数） | 涉及档案/链位置 |
|---|---|---|---|
| alias | `signed-harbor` | 1 | A-HARBOR@node1 |
| pair | `hold` | 2 | A-GREEN@node1 与 A-BLUE@node1 |
| pair | `mist` | 2 | A-MIST-1@node1 与 A-MIST-2@node1 |
| cycle | `alpha-beta` | — | `A-ALPHA` 的 `cfg-alpha-cycle` 永不稳定 |

因此最低成本可行集不是“全部最便宜原批准”，而是第一节的成本 14 方案；其中蓝档改 `wait`、alpha 改稳定配置、港档改直达、雾一改分流，每一处切换都对应上面一个具体的最短实际见证。

### 7.2 不铺开工位次序的规划方式

- 可行性判定：每件×每配置的确定性链只计算一次并缓存；安全条件化为“所有链节点集合两两不交且不含已签别名”的集合判定，因为任意链位置组合都可由交错执行+中途等待到达。规划器只枚举 `∏ 选项数` 个配置组合（本批 16 个），不枚举各件之间的工位排列。
- 最短冲突见证：仅对被诊断的方案做一次联合位置状态 BFS，访问状态数即合并后的位置元组数（头条 hold 重放为 7 个状态、2 步），同一位置元组的不同先后次序只保留一个。

## 八、复现与回归

```bash
# 重新生成 JSON 证据与本报告（含关键见证自检）
.venv/bin/python tools/gsb60049_batch_report.py

# 批核规划器与本场景的回归测试（真实 slugify 调用）
.venv/bin/python -m pytest tests/test_batch_review.py -q

# 原有冻结 legacy 套件与现代管线测试保持通过
.venv/bin/python -m pytest tests/ -q
```

新增代码：`slugify/batch_review.py`（可选批核规划层，仅以 `algorithm='modern'` 调用公共入口）、`tools/gsb60049_scenario.py`（GSB1109-PERSONAL-60049 登记数据）、`tools/gsb60049_batch_report.py`（证据/报告生成与自检）、`tests/test_batch_review.py`。`slugify()` 默认仍为 `algorithm='legacy'`，未启用批核的既有调用路径不变。

