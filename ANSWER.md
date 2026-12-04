# 答案：GSB1109-PERSONAL-60032 馆际交换礼期调度

完整可复现报告见 `outputs/DISPATCH_REPORT.md`；机器可读产物在 `outputs/`；实现与测试在 `src/dispatch/` 与 `tests/test_exchange_dispatch.py`。
复现：`.venv/bin/python run_dispatch.py && .venv/bin/pytest tests/test_exchange_dispatch.py -q`（15 项不变量全绿，全量 158 项全绿）。

## 礼期校验（原生 pyluach `fast_day()` + 日期转换）

- **Tisha B'Av 小样（Av 九日是周六的 5778 年，pyluach 上游 `TestFasts.test_av` 同款锚点）**：
  - 名义 `HebrewDate(5778,5,9)` = `2018-07-21` 周六（ISO 6 / pyluach weekday 7），`fast_day() is None` —— 名义仍为九日。
  - 实际 `HebrewDate(5778,5,10)` = `2018-07-22` 周日，`fast_day() == '9 of Av'` —— 实际 Tisha B'Av 在十日（批准顺延口径）。
  - 范围扫描 5770–5790 另命中 5772/5775/5776/5779/5782/5789，规律一致。
- **Esther 斋日复核（按批准口径提前，不把名义当实际停办）**：闰年 5784 的 Esther 在 Adar II（月序 13）。
  - 名义 `HebrewDate(5784,13,13)` = `2024-03-23` 周六，`fast_day() is None`。
  - 提前口径 `HebrewDate(5784,13,11)` = `2024-03-21` 周四，`fast_day() == 'Taanis Esther'`（偏移 −2 天，原生证实）。
  - 方向相反：Tisha 九日逢周六**顺延**十日；Esther 十三日逢周六**提前**十一日。

## 两种日期范围查询

- **查询一 `Q1_HEBREW_NOMINAL_RANGE`**：用 `HebrewDate` 逐日遍历名义 Hebrew 区间（Av 5778 的 1–12 日、Adar II 5784 的 9–15 日、5770–5790 逢周六九日扫描），每行附 `to_greg()` 公历、星期、原生 `fast_day()`/`holiday()`，并以原生 `fast_day` 反查实际斋日。产物：`outputs/date_range_queries.json` → `Q1_hebrew_nominal`。
- **查询二 `Q2_ABSOLUTE_CLOCK_TIMEZONE_OPEN_RANGE`**：站点当地墙钟开放/停办区间经 `zoneinfo` 投影到 UTC 半开区间，求所有参与方开放并集的交集组件，再判定 40 分钟整段是否包含于单个连续组件。产物：同文件 `Q2_absolute_open`（含 A/B/C 换算与跨午夜片段 F1/F2）。

## 调度盘 A/B/C（同一 UTC 绝对时钟，均为连续 40 分钟）

| 窗口 | UTC | 耶路撒冷 `Asia/Jerusalem` | 纽约 `America/New_York` | 签单停办 |
| --- | --- | --- | --- | --- |
| A | 2018-07-22 12:00–12:40Z | 15:00–15:40 (IDT+3) | 08:00–08:40 (EDT−4) | 无 |
| B | 2018-07-22 12:40–13:20Z | 15:40–16:20 | 08:40–09:20 | `CLOSE-SIGN-60032-TISHA-5778` 重叠 40 分钟，封乙收馆 `LIB-JLM` |
| C | 2018-07-22 13:20–14:00Z | 16:20–17:00 | 09:20–10:00 | 无 |

## 当前可执行预约（最终排程）

| 订单 | 原事件号 / 名义索引 | 最终窗口 | UTC 整段 | 发馆 → 收馆（当地） | 运输员 | 改签 |
| --- | --- | --- | --- | --- | --- | --- |
| 乙 `XFER-YI` | `ORIG-EVT-60032-YI-5778AV9` / 名义 5778-Av-9 | **A** | 2018-07-22 12:00–12:40Z | 纽约馆 08:00–08:40 → 耶路撒冷馆 15:00–15:40 | `CR-01` 唯一 | B → A |
| 甲 `XFER-JIA` | `ORIG-EVT-60032-JIA-5778AV9` / 名义 5778-Av-9 | **C** | 2018-07-22 13:20–14:00Z | 耶路撒冷馆 16:20–17:00 → 纽约馆 09:20–10:00 | `CR-01` 唯一 | A → C |
| 丙 `XFER-XMID` | `WO-60032-XMID-20261210`（跨午夜新单） | `W-XMID-OK` | 2026-12-10 11:40–12:20Z | 奥克兰馆 2026-12-11 00:40–01:20 (NZDT+13) → 洛杉矶馆 2026-12-10 03:40–04:20 (PST−8) | `CR-01` 唯一 | 新单 |

三单的发馆、收馆、唯一运输员均在整段 40 分钟同时可用；全批次（跨 2018、2026 多天多馆）运输员区间两两冲突数为 0。

## 冲突证明（为什么只重排乙会卡住）

- 签单后乙@B 的收馆被实际停办区间完整覆盖 40 分钟，B 失效；材料批准乙只可转 A。
- 若只把乙 B→A 而甲维持原约 A，则唯一运输员 `CR-01` 在同一绝对区间 `[12:00,12:40)Z` 同时承担甲@A 与乙@A，重叠 40 分钟 → 局部修复无解（机器证明见 `outputs/conflict_proof.json` 的 `naive_only_yi_repair`）。
- 枚举批准候选域（甲 {A,C}、乙 {A}）只有一个可行分配：**乙=A、甲=C**。
- 最小变动下界：乙必须改（B 已封）且只能去 A → A 原属甲的承诺窗、运输员唯一 → 甲也必须让出 A，故至少改签 2 单；最优解恰为 2 单，达到下界。策略上先尝试保甲@A（其本身仍可接受），因硬冲突不可行才进入链式最小重排。

## 跨午夜 / 跨公历日 case

- 奥克兰馆本地工单 `2026-12-10 23:00 → 12-11 01:30`（连续，UTC 12-10 10:00–12:30）；洛杉矶馆两段开放 UTC `10:10–10:40` 与 `11:30–12:30`。
- 共同开放交集为两个离散片段：**F1=30 分钟**（不足 40）、**F2=60 分钟**；批准槽 `W-XMID-OK=[11:40,12:20)Z` 完整位于 F2。
- 同一时刻洛杉矶墙钟属公历 2026-12-10、奥克兰墙钟属 2026-12-11。
- 拼时诱饵 `W-XMID-STITCH-DECOY=[10:20,11:00)Z` 仅 20 分钟落在 F1、其余在空隙，引擎判两馆整段不满足并拒排——零散两段不拼时。

## 每次改签理由（审计链，详见 `outputs/rebooking_rationale.json`）

- `CHG-01 乙 B→A`：已签 Tisha 实际停办（5778 十日 = 2018-07-22，耶路撒冷 15:40–16:20）封死 B 收馆；按批准顺延口径与唯一批准候选 A 改期，A 三方整段可用；原名义索引 5778-Av-9 留痕。
- `CHG-02 甲 A→C`：乙强制并入 A 后与甲在 A 争抢唯一运输员；保甲原 A 的尝试被冲突证伪；甲的批准备选 C 经真实时间校验可用且与乙 A 不重叠；2 单改签为全局最小。
- `CHG-03 丙 新单→W-XMID-OK`：跨时区跨午夜共同开放仅 F2 可整段容纳 40 分钟，按真实 UTC 时间交付批准槽。

## 同名活动身份独立

两馆各保留同名活动 **“礼期馆际交换活动”**：`ACT-EXCH-JLM-5778 @ LIB-JLM` 与 `ACT-EXCH-NYC-5778 @ LIB-NYC`，ID 与站点身份独立，排程与查询一律按身份 ID 键控，不按活动名合并（有测试 `test_same_named_activities_are_identity_independent` 固定）。

## 代码与产物

- `src/dispatch/calendar_queries.py`：Q1 名义 Hebrew 范围查询 + 原生 fast_day 礼期校验/扫描。
- `src/dispatch/time_windows.py`：Q2 UTC 区间、时区投影、交集组件、连续 40 判定、运输员冲突。
- `src/dispatch/materials.json` + `ledger.py`：题面材料台账（原事件号、名义日、当地停办起止、时区、批准口径、A/B/C）。
- `src/dispatch/solver.py`：候选实时校验、小规模枚举、保原约→最小变动求解、冲突证明与改签理由。
- `src/dispatch/pipeline.py`、`run_dispatch.py`：端到端生成报告与四份 JSON。
- `tests/test_exchange_dispatch.py`：15 项不变量；`.venv/bin/pytest -q` 全量 158 通过。
