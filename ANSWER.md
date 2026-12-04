# GSB1109-PERSONAL-60023 · 定宽快件卷布局版本恢复报告

> 工具：工作区内的 `pyfixwidth`（可编辑安装，`fixwidth.parse_lines` 为唯一解析入口）+ 本任务新增的 `rollrecover` 恢复引擎。
> 全部结论均由真实 `parse_lines(..., type_errors="ignore")` 复算，证据见 `out/recovery_result.json`、`out/verification.txt`、`out/cell_certification.csv`、`out/block_receipt.csv`；18 项端到端断言与 17 项 pytest 全部通过。

## 一、结论速览

- **最少共同换版计划（规范卷包 `fixtures/canonical/package.json`）**：共同换版次数最小值为 **1**，另有 **1** 次卷内独立换版；达到该最优目标的计划共 **2** 个（仅无签中性格 `R_AMB` 第 1 行的初始版式在 A/B 间等价，见第五节）。
  - 队列 `H-SW`（机台 `SW`、换班 `H`，卷 `RS1`+`RS2`）：在第 **3** 行匹配的 `XH␠␠` 换班 H 签处执行**一次共同 A→B**：`RS1` 于 L3 换入 B（其后全为 B 唯读行）。
  - `RS2` L4 紧接 H 的 `30394232`（`09B2`）是**只认 A** 的字段（A 读编号=9 合法；B 读编号=`B2` 为坏数字，`ignore` 后为 `None`），故 RS2 不能在 H 暗换；它凭**随后第 8 行明有的独立换版签** `SW␠␠` 于 L8 自行 A→B。
  - 队列 `H-12AB`（`R12A`+`R12B`）：机台 `12AB` 只允许 A，H 签 `XH␠␠` 两行原字节逐字节相同且签有效，但计划保持全 A，**共同换版 0 次**。
  - 机台 `XG34` 的 `RXG` 按 B 几何全卷 B，**0 次换版**。
- **每个原格在所有最少计划下的可证取值与原范围**：除 `R_AMB` L1（`31323334`=`1234`）在两个最少计划下分别得到 A 读法 `num[0:2]=12 / loc[2:4]="34"` 与 B 读法 `loc[1:2]=2 / num[2:4]=34`（不可唯一证，已给出全部取值与字节范围）外，其余所有物理行的选中版式与字段值在 2 个最少计划下完全不变，均可证（完整字段级表见 `out/cell_certification.csv`，78 行）。
- **XH 对照**：`XH␠␠`（`58482020`）与 `XHZZ`（`58485a5a`）经真实 `parse_lines(type_errors="ignore")` 的签值槽输出**都是 `None`**；但原字节分类分别为 `blank`（尾两字节 `2020` 全空格，真空）与 `bad`（尾 `5a5a`=`ZZ`，坏整数）。**只有空格签得过**；坏数字变成的 `None` 仍按坏字段处理。
- **百万重复块 `R_BIG`**：4 行模板块重复 `N=1,000,000`，符号化最小换版总数为 **`2N-1 = 1,999,999`**（N-1 个内部副本各 2 次、末副本 1 次），全程只触碰 4 行模板与指定回执 4 行（逻辑 4,000,000 行未展开）；指定回执 `[3,999,997, 4,000,000]` 映射到最后一副本（copy=999999）偏移 0..3，已用真实 `parse_lines` 验证。小 N（2/3/4）暴力展开枚举与符号公式一致（3/5/7）。
- **不可满足情形**（`fixtures/canonical/conflict_package.json`）：`RS1` 被数据逼在 H 共同 A→B，而 `RS2` H 后存在 A-only 字段且**没有**随后独立换版签 → 无可行联合计划；报告 `H_PROCEDURE_DEADLOCK`，列出共同换版限制、关联卷 `RS1/RS2` 与原字段（L2 `30374131`=`07A1`、L4 `30394232`=`09B2` 的 A/B 双读法证据）。

## 二、复现与交付物

```bash
.venv/bin/python verify_canonical.py     # 18 项断言 + 生成 out/ 全部证据（退出码 0）
.venv/bin/pytest tests/ -q               # 17 passed（含 pyfixwidth 原有用例，无回归）
.venv/bin/python recover_rolls.py demo   # 同上的 CLI 入口
.venv/bin/python recover_rolls.py solve fixtures/canonical/package.json -o out/result.json
.venv/bin/python recover_rolls.py solve fixtures/canonical/conflict_package.json   # 不可满足时退出码 2
```

新增文件：

- `rollrecover/core.py`：A/B 版式（加载 `layouts/A.layout`、`layouts/B.layout`）、`parse_cell` 走真实 `parse_lines`、原字节三分类 `blank/valid/bad`、签有效性裁决。
- `rollrecover/model.py`：包/卷/行/重复块/队列模型与 JSON 加载、原始二进制卷读取 `cells_from_binary`。
- `rollrecover/solver.py`：逐卷合法版式序列枚举（仅签位可换版）、机台准入、坏数字拦截、H 队列耦合与豁免、目标 `(共同换版数, 独立换版数)` 穷举所有最优计划、跨最少计划逐格认证、冲突综合。
- `rollrecover/compressed.py`：`BlockView` 惰性索引 + 两状态 min-plus DP（矩阵快速幂 O(log N)）+ 指定回执段惰性解析 + 小 N 暴力交叉校验。
- `layouts/A.layout`、`layouts/B.layout`：可被 `fixwidth.read_file_format` 直接加载的版式文件。
- `fixtures/canonical/package.json`、`fixtures/canonical/conflict_package.json`：题面全部硬约束的规范实例与不可满足实例（字节均为十六进制原格）。
- `verify_canonical.py`、`tests/test_rollrecover.py`：真实 `parse_lines` 验证与回归测试。
- `out/recovery_result.json`（完整结构化结果，含每个 FieldReport）、`out/verification.txt`（人读证据）、`out/cell_certification.csv`（78 行字段级认证表）、`out/block_receipt.csv`（回执段）。

## 三、版式几何与“原生 None ≠ 真空”

版式文件（tab 分隔，首行标题）：

| 版式 | 字节范围 | 字段 | pyfixwidth 类型 | 说明 |
|---|---|---|---|---|
| A（`12AB` 只用 A） | `[0:2]` | `num` 编号 | `int` | 先读两字节编号 |
| A | `[2:4]` | `loc` 货位 | `str` | 后两字节货位 |
| B（`XG34` 只用 B） | `[0]` | `_skip` | `str`（负宽度 `-1`） | 跳过一字节 |
| B | `[1:2]` | `loc` 货位 | `int`（1 字节） | 再一字节货位 |
| B | `[2:4]` | `num` 编号 | `int` | 末两字节编号 |

`parse_lines` 的关键语义被引擎原样依赖：字段先 `.strip()`，若为空串则**在转换前**置 `None`（真空白）；转换抛错且 `type_errors="ignore"` 时也置 `None` 并告警。二者输出同形，因此引擎对每个字段额外保留原始切片并调用同一套 `fixwidth.converters` 分类：

| 对照原行 | hex | 真实 `parse_lines(ignore)` 签值槽 | 尾槽原字节 | 分类 | 签裁决 |
|---|---|---|---|---|---|
| `XH␠␠` | `58482020` | `{mark:"XH", value:None}` | `2020`（两空格） | `blank` | **通过**：空数字由原空白证实 |
| `XHZZ` | `58485a5a` | `{mark:"XH", value:None}` | `5a5a`（`ZZ`） | `bad`（`int("ZZ")` 失败） | **不通过**：ignore 的 None 是坏字段，不是真空 |

几何双读例证：`30313037`（`0107`）在 A 下为 `num=1, loc="07"`；`58373038`（`X708`）在 B 下为 `loc=7, num=8`（字节 0 的 `X` 被跳过），而同一行在 A 下编号槽 `5837`=`X7` 为坏整数。

## 四、最少共同换版计划（所有最优计划的并集）

目标键为 `(共同换版事件数, 卷内独立换版数)` 字典序最小；穷举全部逐卷合法序列与跨卷组合后，最优组合共 **2** 个，差别仅在 `R_AMB` 的零换版初始选择。计划 #0（计划 #1 仅 `R_AMB` 改为 `BB`）：

| 卷 | 机台/班 | 选中版式序列（L1…Ln） | 换版事件 | 约束依据 |
|---|---|---|---|---|
| `R12A` | 12AB/H | `AAAAAA` | 无 | 机台只准 A；L3 H 签有效且与 R12B 同原行，未触发换版 |
| `R12B` | 12AB/H | `AAAAAA` | 无 | 同上；L5 编号 `2020` 为原空白空数字（已签 `raw_blank`） |
| `RXG` | XG34/H | `BBBBB` | 无 | 机台只准 B；B 几何全部合法 |
| `RS1` | SW/H | `AABBBBBB` | L3 `A→B`（`h`，队列 `H-SW` 共同事件） | L1/L2 A-only 逼 A 起；L3 `XH␠␠` 有效 H 签授权；L4–L8 为 B 唯读行 |
| `RS2` | SW/H | `AAAAAAABBB` | L8 `A→B`（`independent`） | L4 `09B2` A-only 使 H 换 B 不可行；L8 `SW␠␠` 独立签授权；L9–L10 B 唯读 |
| `R_AMB` | SW/— | 计划#0 `AA`；计划#1 `BB` | 无 | L1 `1234` 双版式均合法且无签，两个零换版计划同为最优 |

H 协同判定（`solver.solve_package`）：队列 `H-SW` 中 `RS1` 在对齐的 L3 有 H 域 `A→B`，故共同规程判定为 `switch`（计 1 次共同换版）；H 证据要求两卷 L3 原字节相等（均 `58482020`）且签裁决有效（满足“匹配每卷对应的原行”）。未在 H 换版的 `RS2` 被允许，当且仅当它拥有随后的有效独立换版签（L8 `53572020`）——与题面例外条款逐字对应。若该签缺失（见第七节冲突包），所有组合被拒绝并产出死锁报告。

## 五、每个原格在所有最少计划下可证的取值与原范围

下表为计划 #0/#1 下逐物理行的认证结论（字段范围为该字段在 **4 字节原格内**的 `[起,止)` 字节区间；完整字段级、逐计划观测见 `out/cell_certification.csv`）。除 `R_AMB` L1/L2 外，`layouts_selected` 均为单版式，且各字段值在 2 个最少计划中一致 → `provable=true`。

**`R12A`（全 A，范围均相对本行 4 字节）**

| 行 | 原 hex / ASCII | 版式 | 可证取值（字段=范围=原字节=值/分类） |
|---|---|---|---|
| L1 | `30313037` / `0107` | A | `num`[0:2] `3031`=`01`→**1**(valid)；`loc`[2:4] `3037`=`07`→**"07"**(valid) |
| L2 | `30323038` / `0208` | A | `num`[0:2] `3032`→**2**；`loc`[2:4] `3038`→**"08"** |
| L3 | `58482020` / `XH␠␠` | A（签位） | H 签有效；`num`[0:2] `5848`=`XH` 为签标坏槽（签行豁免）；`loc`[2:4] `2020`=原空白→**None(blank，真空)** |
| L4 | `20203039` / `␠␠09` | A | `num`[0:2] `2020` 全空格→**None(blank，已签证实为空数字)**；`loc`[2:4] `3039`→**"09"** |
| L5 | `30333041` / `030A` | A | `num`→**3**；`loc`[2:4] `3041`=`0A`→**"0A"** |
| L6 | `30343130` / `0410` | A | `num`→**4**；`loc`[2:4] `3130`=`10`→**"10"** |

**`R12B`（全 A）**

| 行 | 原 hex / ASCII | 版式 | 可证取值 |
|---|---|---|---|
| L1 | `31313031` / `1101` | A | `num`→**11**；`loc`→**"01"** |
| L2 | `31323032` / `1202` | A | `num`→**12**；`loc`→**"02"** |
| L3 | `58482020` / `XH␠␠` | A（签位） | 与 R12A L3 同原行；H 签有效；尾槽真空 |
| L4 | `31333033` / `1303` | A | `num`→**13**；`loc`→**"03"** |
| L5 | `20203134` / `␠␠14` | A | `num`[0:2] `2020`→**None(blank)**；`loc`[2:4] `3134`→**"14"** |
| L6 | `31353035` / `1505` | A | `num`→**15**；`loc`→**"05"** |

**`RXG`（全 B；字节 0 为跳过位）**

| 行 | 原 hex / ASCII | 版式 | 可证取值 |
|---|---|---|---|
| L1 | `20353132` / `␠512` | B | `loc`[1:2] `35`=`5`→**5**；`num`[2:4] `3132`=`12`→**12**（byte0 `20` 跳过） |
| L2 | `58373038` / `X708` | B | `loc`[1:2] `37`=`7`→**7**；`num`[2:4] `3038`=`08`→**8**（byte0 `58`=`X` 跳过） |
| L3 | `5a393939` / `Z999` | B | `loc`→**9**；`num`[2:4] `3939`=`99`→**99** |
| L4 | `20303031` / `␠001` | B | `loc`[1:2] `30`=`0`→**0**；`num`[2:4] `3031`=`01`→**1** |
| L5 | `51333234` / `Q324` | B | `loc`→**3**；`num`[2:4] `3234`=`24`→**24** |

**`RS1`（计划 `AABBBBBB`；L3 为 H 共同换版签）**

| 行 | 原 hex / ASCII | 版式 | 可证取值 |
|---|---|---|---|
| L1 | `30394232` / `09B2` | A | `num`[0:2] `3039`→**9**；`loc`[2:4] `4232`=`B2`→**"B2"**；B 下 `num`=`B2` 为坏 → A-only 锚点 |
| L2 | `30384334` / `08C4` | A | `num`→**8**；`loc`→**"C4"**（B 下编号 `C4` 坏） |
| L3 | `58482020` / `XH␠␠` | **B**（换入签位） | H 签原字节有效；B `loc`[1:2] `48`=`H` 为签标坏槽（签行豁免）；B `num`[2:4] `2020`→**None(blank)** |
| L4 | `58353132` / `X512` | B | `loc`[1:2]→**5**；`num`[2:4]→**12**（A 下编号 `X5` 坏） |
| L5 | `59363233` / `Y623` | B | `loc`→**6**；`num`→**23** |
| L6 | `5a373334` / `Z734` | B | `loc`→**7**；`num`→**34** |
| L7 | `57383435` / `W845` | B | `loc`→**8**；`num`→**45** |
| L8 | `56393536` / `V956` | B | `loc`→**9**；`num`→**56** |

**`RS2`（计划 `AAAAAAABBB`；L3 H 签保持 A，L8 独立签换 B）**

| 行 | 原 hex / ASCII | 版式 | 可证取值 |
|---|---|---|---|
| L1 | `30394232` / `09B2` | A | `num`→**9**；`loc`→**"B2"** |
| L2 | `30374131` / `07A1` | A | `num`[0:2]→**7**；`loc`[2:4] `4131`=`A1`→**"A1"**；B 下编号 `A1` 坏（H 前 A-only 字段） |
| L3 | `58482020` / `XH␠␠` | A（H 签，不换） | 与 RS1 L3 同原行；H 规程在本卷经 L8 独立签豁免延后 |
| L4 | `30394232` / `09B2` | A | `num`→**9**（有 `parsed_eq=9` 签事实）；`loc`→**"B2"**；H 后紧接 A-only 字段，B 读法编号坏 |
| L5 | `30354433` / `05D3` | A | `num`→**5**；`loc`→**"D3"** |
| L6 | `30364534` / `06E4` | A | `num`→**6**；`loc`→**"E4"** |
| L7 | `30344635` / `04F5` | A | `num`→**4**；`loc`→**"F5"** |
| L8 | `53572020` / `SW␠␠` | **B**（独立换版签） | 独立签有效（marker `SW`+尾槽 `2020` 真空）；B `loc`[1:2] `57`=`W` 签标坏槽豁免；B `num`[2:4] 空白→**None(blank)** |
| L9 | `58353132` / `X512` | B | `loc`→**5**；`num`→**12** |
| L10 | `59363233` / `Y623` | B | `loc`→**6**；`num`→**23** |

**`R_AMB`（2 个最少计划 → 不可唯一证的原格，必须交并集与范围）**

| 行 | 原 hex | 最少计划 | 版式 | 该计划下可证取值与原范围 |
|---|---|---|---|---|
| L1 | `31323334`（`1234`） | 计划 #0 | A | `num` 范围 **[0,2)** 原字节 `3132`→**12**；`loc` 范围 **[2,4)** 原字节 `3334`→**"34"** |
| L1 | 同上 | 计划 #1 | B | `loc` 范围 **[1,2)** 原字节 `32`=`2`→**2**；`num` 范围 **[2,4)** 原字节 `3334`→**34**（byte0 `31`=`1` 跳过） |
| L2 | `53572020`（`SW␠␠`） | #0 / #1 | A / B | 签在两计划均有效；A 读：编号 `SW` bad、货位 `2020` blank-None；B 读：1 字节货位 `W` bad、编号 `2020` blank-None |

因此对 `R_AMB` L1 这一原格，**所有最少计划下可证的交付是取值集合 + 原范围**：`{A: (num[0:2]=12, loc[2:4]="34"), B: (loc[1:2]=2, num[2:4]=34)}`；引擎在 JSON/CSV 中以 `layout_certified=false`、各字段 `provable` 与 `values_across_minimum_plans` 显式标注，不擅自二选一。

## 六、百万重复块的符号结论与指定回执

`R_BIG` 以压缩块交付：模板 4 行 = `30394232`（A-only）、`53572020`（独立签 `SW␠␠`）、`58353132`（B-only）、`53572020`（独立签），相同局部签值与换班许可重复 `N=1,000,000`。

- 模板约束逼出每副本内 `A→(签)B→B→(签)A` 的两换结构；副本边界因首行 `30394232` 无签且强制 A，相邻副本尾/首必须同为 A（边界换版非法）。
- 有限 N 串接的最优解：前 `N-1` 个内部副本各需 2 次换版（末行签 B→A 回到 A），**最后一个副本**无需回到 A，只需 1 次 A→B。min-plus 两状态 DP + 矩阵快速幂给出 **`2(N-1)+1 = 1,999,999`**；`N=2/3/4` 时真实展开枚举为 3/5/7，与公式一致（`tests/test_rollrecover.py` 自动交叉校验）。
- 惰性回执：请求 `[3,999,997, 4,000,000]` 时 `BlockView` 仅做下标映射 `divmod(g-1,4)`，实际触碰 4 个模板行（`line_at_calls=4`），逻辑行长 4,000,000 且 `expanded=false`。回执（最后一副本 copy=999999）经真实 `parse_lines`：

| 全局行 | copy/偏移 | 原 hex | 选中版式 | parse_lines(ignore) 结果 |
|---|---|---|---|---|
| 3,999,997 | 999999 / 块内 1 | `30394232` | A | `{num:9, loc:"B2"}` |
| 3,999,998 | 999999 / 块内 2 | `53572020` | B | `{loc:None(bad W), num:None(blank 空格)}`（签行） |
| 3,999,999 | 999999 / 块内 3 | `58353132` | B | `{loc:5, num:12}` |
| 4,000,000 | 999999 / 块内 4 | `53572020` | B（末副本尾不回 A） | `{loc:None(bad W), num:None(blank)}`（签行） |

## 七、实际无法满足时的共同限制、关联卷与原字段

`conflict_package.json` 构造题面所述死锁并由引擎判定 `feasible=false`，产出 `H_PROCEDURE_DEADLOCK`：

- **共同换版限制**：队列 `H-SW`（同机台 `SW`、同换班 `H`）必须按同一张取件规程在 H 选新版；能在 H 走共同 A→B 的 `RS1` 使规程成为 `switch`；而 `RS2` H 前后存在只认 A 的字段且**没有**随后明有的独立换版签，故不允许各卷在 H 暗选版本。
- **关联卷**：`RS1`、`RS2`。
- **原字段证据**（`out/recovery_result.json` → `conflicts[0].fields`）：
  - `RS2` L2 `30374131`（`07A1`）：A 读 `num[0:2]=7`(valid)；B 读 `num[2:4]="A1"` → `ValueError`，`ignore` 后 `None` 且分类 `bad`。
  - `RS2` L4 `30394232`（`09B2`）：A 读 `num=9`(valid，并有签事实)；B 读 `num="B2"` 坏。
  - 元证据 `{roll_id:"RS2", h_line:3, has_later_independent_sign:false}`；H 签本身两卷均为有效同原行 `58482020`（故失败点不是签缺失，而是协同约束不可满足）。
- 引擎另有 `H_SIGN_UNAVAILABLE`（H 签无效或跨卷原行不匹配）与 `ROLL_UNRESOLVABLE`（某卷在任何版式下都违反签事实/坏数字）两类冲突码，报告结构相同：限制文案 + 关联卷 + 逐字段 hex/范围/双读分类。

## 八、接入真实交付卷

引擎以 JSON 恢复包为 interchange（schema 见 `rollrecover/model.py` 模块文档串）：`machine_layouts` 给机台允许版式（`{"12AB":["A"],"XG34":["B"]}`），`cohorts` 声明同机台/换班协同队列与对齐 H 行，`rolls[].lines[]` 给每行 `hex` 与可选 `role/sign/facts`，大卷用 `rolls[].block={id,repeats,lines[]}`。若交付是裸二进制卷文件，可用 `rollrecover.model.cells_from_binary(path)` 按换行切出 4 字节原格（纯空格行保留），再组装包；签/换班许可的检测谓词集中在 `core.evaluate_sign` 与 `solver` 的队列规则，可按交付方的签码约定扩展（marker、槽范围、期望空/值）。运行：

```bash
PYTHONPATH=. .venv/bin/python recover_rolls.py solve /path/to/package.json -o out/real_result.json
```

输出 `feasible`、`objective`、全部最优 `plans`、`certified_cells`（每原格在所有最少计划下的值/范围/可证性）、`conflicts`（不可满足时的限制/卷/字段）与 `block_analyses`（符号换版数与回执段）。

## 九、验证清单

- `tests/test_rollrecover.py` 新增 **10** 项 + pyfixwidth 原有 **7** 项，合计 **17 passed**（含 XH 对照真实 `parse_lines`、几何、最优计划序列、逐格认证、冲突报告、百万块符号数/惰性/暴力对照、CLI 退出码、二进制读取）。
- `verify_canonical.py` **18/18 PASS**，并写出 `out/recovery_result.json`（约 116 KB 全量证据）、`out/verification.txt`、`out/cell_certification.csv`、`out/block_receipt.csv`。
- 所有解析均经工作区 `fixwidth.parse_lines` / `read_file_format`，未在引擎内重写固定宽切分；空白与坏数字的区分基于原字节切片与同一转换器复算。
