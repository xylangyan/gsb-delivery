# 模拟降雨交割表：360_day ↔ noleap 双历核算

本目录在 cftime 快照工作区内新增了一个独立、零三方依赖（仅标准库 `fractions`/
`dataclasses` 等；`cftime` 仅用于原生日期构造与整数坐标交叉校验）的核算包
`rain_ledger/`，实现题目规定的交割口径，并以 `tests/` 中 21 条断言和
`python -m rain_ledger.demo` 全量样例验证所有给定数值。

## 口径（与题面逐条对应）

- **报告历**：月报口径已批准以 `noleap`（cftime `noleap`/`365_day`，2 月恒 28 天）
  为准；另一套源表使用 cftime `360_day`（每月 30 天，2 月有 30 日）。
- **月标签对齐**：同年同月的月界锚点相同。源时刻距本历月首的时间为 `u`、
  本历月长 `Ls`，则映射到 noleap 的月内偏移为
  `u_target = u * L_noleap(y,m) / L_360(y,m)`。源月 `(y,m)` 的整月像恰好是
  noleap 同标签月 `(y,m)` 的区间（分数 0→月首，1→下月首）。
- **不造不存在的日期**：绝不把 `360_day` 的 `2024-02-30` 原样塞回公历/noleap。
  比例映射下 `360_day 2024-02-30 00:00` → noleap `2024-02-28 01:36`，
  该全天段终点 → noleap `2024-03-01 00:00`（合法月界）。对照演示：把同一
  cftime 数值硬按 `standard` 反转会得到错位的 `1995-02-14`（`reports/demo_walkthrough.txt`
  开头有完整对照）。
- **段内均匀折算 + 跨月切分**：每条源记录是本地历法的半开区间 `[start,end)`、
  整段雨量 `A`、实测/缺测标志、来源编号。段内按**本历实际历时**均匀（源历
  雨量率 `A/D`，`D` 为整段源历天数）。跨月段先在源历月界处切成月片，每片按
  各自月长比 `k=L_target/L_source` 仿射变换；目标轴密度为 `(A/D)/k`。
  被查询窗/优先级边界裁切时，分量按裁切对应的源历历时比例精确计算。
- **优先级合并**：所有映射片段与 noleap 查询窗求交，用全部端点切出原子格；
  每格在“两边都有已测数据”时只取名册中优先级最高站的那一份；优先站缺测
  （`measured=False` 或无覆盖）时，另一站的实际测量照常计入；两边都无实测的
  格子保留为缺口。
- **精确回报**：内部全部使用 `Fraction` 有理数日坐标与雨量，输出精确分数
  （如 `29/15`、`300/31`、`65/7`），同时给十进制浏览值；JSON 中分数以
  字符串保留精确值。
- **版本出账**：`Version` = 不可变基础源（给定原表 `StaticTable` 或长档
  `RepeatCatalog`）+ 一小串 `Correction`（`insert` 新段 / `replace` 同编号
  覆盖，例如把某条实测改判缺测）。更正只生成新版本，已签旧版对象与账目永不
  被晚补修改；两版可分别出账。
- **长档惰性**：每站方案是“原历月内同一方案”的少量模板段
  （`TemplateItem`，用距月首的天偏移表示，偏移超过月长即自然跨月），按
  `period_years` 年在 `[start_year, end_year]` 内重复；每个重复段的原编号由
  `id_prefix + id_start + k*id_stride + 模板序号` 确定性生成，携带起止年与步幅
  语义（见 `RepeatSpec.record_id_for`）。查询短窗时只用窗口年份范围做整数
  ceil/floor 除法求候选重复序号，再实例化且仅保留月标签相交的少量记录；
  **不逐年铺开年、不展开重复段、不计算两站周期的公倍数 LCM**。

## 给定小样的验证结果（查询 noleap 2024-02-14 00 → 2024-02-16 00）

| 账版 | 总量 | 覆盖历时 | 缺口 | 每站贡献 | 回查 |
|---|---|---|---|---|---|
| V1 已签原版（noleap 优先站 2/14 全天 12；360 站 2/15、2/16 各全天 30） | `42` | `29/15` 天 | `1/15` 天 | P 站 `12` / `1` 天；Q 站 `30` / `14/15` 天 | noleap 条用满 12；360 的 2/16 条映射到 `02-15 00:00→22:24`，计 30、覆盖 `14/15`；360 的 2/15 条映射到 `02-14 01:36→02-15 00`，被 P 站整条盖掉（`shadowed` 审计） |
| V2 附更正版（noleap 那条改判缺测） | `60` | `28/15` 天 | `2/15` 天（两端各 `1/15`） | P 站 `0`；Q 站 `60` / `28/15` 天 | 两份相接的 360 记录 `SRC-360-20240215-…` 与 `SRC-360-20240216-…` 各计 30、各覆盖 `14/15`，均可回查；V1 重新出账仍为 42 |

跨月短样（360 段 `2024-02-29 00 → 2024-03-02 00`，整段 30，跨 Feb/Mar 月界；
查询 noleap `2024-02-27 → 2024-03-03`）：

- 总量 `30`，覆盖 `29/10` 天，缺口 `11/10` 天；
- 按源段比例分：2 个源历日落在 2 月（分量 `20`，按 `28/30` 变换，目标片长
  `28/15`），1 个源历日落在 3 月（分量 `10`，按 `31/30` 变换，目标片长
  `31/30`）；报告的 `month_parts` 直接给出这两笔分量与映射区间；
- 裁切测试另验证反算：只查 noleap `2024-03-01→03-02` 时分量为 `300/31`
  （目标 1 天 ↔ 源 `30/31` 日 × 源率 10/日）；只查 `2024-02-27→02-28` 时
  分量 `65/7`、覆盖 `13/15`。

长档演示（`reports/demo_walkthrough.txt`）：

- P 站（noleap，名册优先）2 月 14 日模板 12，每 4 年重复，块 2000–2024，
  编号步幅 1000；Q 站（360_day）2 月 15/16 日模板各 30，每 5 年重复，
  块 2004–2024，步幅 5000。查同一短窗：原版同样得 `42 / 29/15`，实际采用
  生成编号 `LPN-N0000007000-Y2024-F14` 与 `LQQ-N0000022001-Y2024-F16`，
  被盖掉的是 `LQQ-N0000022000-Y2024-F15`；把 P 站 2024 重复段按同编号
  replace 为缺测后得 `60 / 28/15`，缺测记录正是该生成编号。
- 规模：解析计数构造 1.5 亿条潜在原记录的虚拟长档（两站周期均为 1 年、
  年范围 1–50,000,000），2 天短窗只材料化 3 条、毫秒级完成；对抗周期
  `99991` 与 `99989` 年（LCM `9,998,000,099` 年，远超 2 天窗与块范围）
  同样只取 2024 年的各一个重复段、材料化 3 条、约 1 ms 出 `42 / 29/15`。

## 代码结构

- `rain_ledger/calendars.py`：月长表（与 cftime 一致）、`Fraction` 精确坐标、
  月内比例映射、跨月切分、窗内月标签枚举、坐标↔日期、格式化。
- `rain_ledger/model.py`：`Date`、`SourceRecord`（半开区间/整段雨量/标志/编号）、
  `QueryWindow`（默认 noleap）、`Roster`（优先级序）、`StaticTable`（含同站
  不叠盖校验）、`Correction`、不可变 `Version`。
- `rain_ledger/engine.py`：候选片段构建、端点原子格扫描、名册裁决、精确累计、
  `SettlementReport`（总量/覆盖/缺口/每站 `StationAccount`/每条记录 `UsageLine`
  与 `month_parts`/被盖 `ShadowedSpan`/缺口/缺测清单/JSON 序列化）。
- `rain_ledger/repeats.py`：`TemplateItem`、`RepeatSpec`（起止年、周期、编号
  步幅、整除取候选序号、窗口惰性实例化）、`RepeatCatalog`。
- `rain_ledger/report.py`：中文文本账与 JSON 渲染。
- `rain_ledger/demo.py`：全部样例与规模基准的可执行走查（内含题目断言）。
- `tests/test_rain_ledger.py`：21 条 pytest 用例，固化上述全部精确数值与
  边界/不可变/惰性行为。
- `reports/demo_walkthrough.txt`：一次完整运行的文本账；
  `reports/settlement_accounts.json`：五个账版的机器可读精确账。

## 运行方式

```bash
# 完整样例走查（含断言与规模基准）
.venv/bin/python -m rain_ledger.demo

# 同时导出五个账版的精确 JSON
.venv/bin/python -m rain_ledger.demo --json-out reports/settlement_accounts.json

# 运行核算包测试（仓库根 pyproject 的 pytest 配置面向 cftime 自带 test/，
# 这里显式指定 tests/ 并清空其 addopts）
.venv/bin/python -m pytest tests/test_rain_ledger.py -o addopts="" -q
```

## 作为库调用的最小示例

```python
from fractions import Fraction
from rain_ledger import (
    Date, QueryWindow, Roster, SourceRecord, StaticTable, Version, settle,
)

roster = Roster(("STATION-NOLEAP-PRIORITY", "STATION-360-SECOND"))
window = QueryWindow(Date(2024, 2, 14), Date(2024, 2, 16))  # noleap 半开

table = StaticTable((
    SourceRecord("N-0214", "STATION-NOLEAP-PRIORITY", "noleap",
                 Date(2024, 2, 14), Date(2024, 2, 15), 12),
    SourceRecord("Q-0215", "STATION-360-SECOND", "360_day",
                 Date(2024, 2, 15), Date(2024, 2, 16), 30),
    SourceRecord("Q-0216", "STATION-360-SECOND", "360_day",
                 Date(2024, 2, 16), Date(2024, 2, 17), 30),
))
report = settle(window, Version("signed-v1", table), roster)
print(report.total_amount, report.coverage_days)   # 42 29/15
for line in report.usage:                         # 短窗回查
    print(line.record_id, line.amount, line.spans)
```

更正出账只需构造新 `Version`（或 `old.with_corrections([Correction(...)] , "v2")`），
旧版对象保持不变。
