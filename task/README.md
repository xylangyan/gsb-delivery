# GSB1109-PERSONAL-60129 海上补测 SEG-Y 合卷归属清单

本目录是本题的可复核交付物：用工作区内冻结的 Segpy 2.1.0（`segpy/` 源码，`.venv` 可编辑安装）
顺读 SEG-Y 合卷的物理道，按导航组站点单把物理道归属到各次航行的顺序站点，并产出
“按站点查到的原道号、原道头起点、实际样本范围”清单与 Segpy 重读对账报告。

约束的落实方式：

- 以**实际在卷中顺读的物理道次**（从零开始的零基序数）和道头数据为准；不使用 Segpy 的
  `(inline,crossline)` 坐标目录做查找——重复坐标键会让该目录返回 `None`/合并，正是本题
  “同一段多道复用同一 inline/crossline”的陷阱。
- **不合并同坐标的道**：每条物理道独立编号、独立给出 240 字节道头起点与样本字节范围。
- **不改原卷**：所有读取以 `rb` 打开；归属扫描只解包 240 字节道头（与
  `segpy.toolkit.catalog_traces` 同一跨步规则），不读样本正文；`create_reader(cache_directory=None)`
  关闭 Segpy pickle 缓存，不在原卷旁写 `.segpy/`。
- 一个物理道只能被实领一次；每条航线自己的站点匹配道号严格递增。
- 长卷重复键连续段与交接单压缩区间只表示为整数区间；求解器只对中选站输出明细，
  不为每个候选道/样本复制记录（清单只给 `candidate_trace_count`）。

## 目录

- `data/small4.segy`：题面小卷，4 道，同 inline=2024，crossline 依次 `10,11,12,11`；
  每道 8 个 int16 样本，样本值按道序确定性生成（第 `t` 道第 `j` 样本 = `(t+1)*10+j`）。
- `data/small5.segy`：同上加第 5 道 crossline=12（序数 4）。
- `data/long_repeat.segy`：300 道，inline=3001，crossline 连续段
  `0–29=100`（30）、`30–129=101`（100）、`130–229=102`（100）、`230–299=101`（70）；
  每道 16 个 int16 样本。
- `sheets/*.json`：八张站点单（接收单），字段协议见下。
- `out/*.manifest.json`：每个场景的完整归属清单（机器可读）。
- `out/*.csv`：每站一行的交接清单（含道号、道头起点、样本范围、条件与命中值）。
- `out/*.reconciliation.json`：用冻结 Segpy 普通物理道次重读选中道的对账报告
  （偏移、道头键、样本数、道头/样本字节 SHA-256、解码样本首末/求和、逐项 checks）。
- `out/SUMMARY.md`：人读汇总与全部预期核对结果。
- `out/reconciliation_index.json`：各场景对账结论索引。

夹具由 `trace_attribution/fixtures.py` 用 Segpy 的 `TraceHeaderRev1` packer 写出，
可随时用下面的命令重建（内容确定性）。

## 站点单协议（JSON）

```json
{
  "schema": "gsb-trace-attribution/receipt/v1",
  "volume": "../data/small4.segy",
  "voyages": [
    {
      "voyage_id": "jia",
      "voyage_name": "甲（补测航线一）",
      "stations": [
        {
          "station_id": "jia-s2-xl11",
          "name": "甲-站点2-领crossline11",
          "conditions": {"inline_number": 2024, "crossline_number": 11},
          "trace_ranges": [[0, 3]],
          "required": true
        }
      ]
    }
  ]
}
```

约定：

- 所有道号均为**零基物理道次**；`trace_ranges` 是**闭区间** `[lo, hi]`，
  也可写多个区间 `[[30,129],[230,299]]`（长卷压缩的可选物理道范围）；省略表示全卷。
- `conditions` 是道头键条件，AND 组合；键名取 Segpy `TraceHeaderRev1` 字段名
  （`inline_number`、`crossline_number`、`ensemble_num` 等），值为标量（相等）或
  整数列表（同键多种可收候选，any-of）；整个 `conditions` 可省略（该站只受区间约束）。
  也支持原始道头字节片键 `"bytes[188:192]"`（240 字节道头内零基半开切片，
  按大端有符号整数解释；`[188:192]` 正是标准 inline_number 字节 189–192）。
- `required` 默认 `true`（必交）；`"required": false` 或 `"allow_missing": true`
  表示允许缺交的可选站。
- 航线顺序（`voyages` 数组）与站内 `stations` 顺序就是接收单给出的签认次序。

## 求解规则（`trace_attribution/solver.py`）

1. 每站候选域 = 道头条件命中的物理道 ∩ 可收区间；候选按道号升序。
2. 全局约束：物理道跨所有航线/站点至多被领一次；同一航线按站点次序，已领道号严格递增
   （跳过的可选站不打断递增）。
3. 目标分两级：**先最大化可签可选站数量**（必交站必须全部完成；若必交无解则判
   `infeasible` 并给诊断）；在最优方案中，选择**全部已领物理道号排序后字典序最早的一套**
   （“物理道号最早的一套”）。同一最优集合存在多种站点分配时，取接收单次序、候选升序
   DFS 的第一个最优叶，保证结果确定可复现。
4. 搜索是带前向检查与集合下界剪枝的精确分支限界 DFS（站点数少、候选为整数序数；
   3000 道/千级候选压力测试求解约 0.02 s）。
5. 必交无法共同完成时，清单 `diagnostics.dead_end` 给出卡住的航线/站点、前缀分配，
   以及每个候选道的阻塞证据：`contention`（已被哪条航线哪个站实领）或
   `order`（不满足航线内严格递增，含上一道/下一道证据）；
   `independent_early_per_voyage` 给出每条航线各自最早可取的独立结果，用于对照
   “两边自己都能通过、合签冲突”。

## 清单中每个中选站给出的引用

- `trace_number`：原物理道号（零基顺读序）。
- `trace_header_offset` / `trace_header_byte_range`：原道头在原文件中的起点字节与
  240 字节区间（标准布局首道头起点 3600 = 3200 文本头 + 400 二进制头）。
- `sample_range`：`sample_index_start/end`（零基半开样本序号）、`sample_count`、
  `sample_byte_offset_start/end`（= 道头起点 + 240 起的样本字节范围）、
  `sample_byte_length`、样本格式码与每样本字节数。
- `matched_conditions`：每个条件的期望值集合与实际道头值；`candidate_trace_count`
  为该站候选数（不展开明细）。
- 清单顶层还有 `voyage_sequences`（各航线匹配序与递增校验）、
  `trace_claim_check`（唯一性/递增/必交）、`unclaimed_trace_ranges`（压缩的未领区间）、
  `diagnostics` 与可选的 `reconciliation` 摘要。

## 复现与复核命令（工作区根目录）

```bash
# 1) 生成三套夹具（确定性，可重复）
.venv/bin/python -m trace_attribution.cli fixtures --out-dir task/data

# 2) 跑全部场景：生成 manifest/CSV/对账报告/SUMMARY，并做题面预期断言
.venv/bin/python scripts/run_task_examples.py

# 3) 单个站点单：归属 + 写出 JSON/CSV + Segpy 对账
.venv/bin/python -m trace_attribution.cli attribute \
  --sheet task/sheets/sheet_joint4.json \
  --out task/out/sheet_joint4.manifest.json \
  --reconcile

# 4) 只对短卷任选几道用冻结 Segpy 普通物理道次重读对账（例如 small5 的第 1、4 道）
.venv/bin/python -m trace_attribution.cli reconcile \
  --segy task/data/small5.segy \
  --manifest task/out/sheet_restricted5.manifest.json \
  --traces 1,4 \
  --out task/out/extra_reconcile.json

# 5) 顺读道头表（不读样本）
.venv/bin/python -m trace_attribution.cli scan \
  --segy task/data/small5.segy --keys inline_number,crossline_number

# 6) 验收测试（22 项，含题面全部数值断言与 Segpy 重读对账）
.venv/bin/python -m pytest test/test_attribution.py -q
```

`attribute` 对必交失败的场景仍写出清单并以退出码 `3` 返回（CLI 批处理可用）；
对账全部检查通过返回 `0`。

## 题面场景结果（与 `out/SUMMARY.md` 一致）

| 场景 | 体积 | 甲匹配序 | 乙匹配序 | 结论 |
|---|---|---|---|---|
| `sheet_joint4` | small4（xl 10,11,12,11） | `[0,3]` | `[1,2]` | 与题面一致；各自最早独立通过（甲独取 `[0,1]`、乙独取 `[1,2]`），合签经全局协调 |
| `sheet_joint5` | small5（+xl12@4） | `[0,3]` | `[1,2]` | 乙末站候选 2/4，最早一套实签 **2**，第 4 道留空 |
| `sheet_restricted5` | 甲二站限 `[0,1]` | `[0,1]` | `[3,4]` | 第 2 道（xl12）留空，与题面“乙只能走 3、4”一致 |
| `sheet_optional5` | 乙末站可选 | `[0,3]` | `[1,2]`（可选已签第 2 道） | 可选站最大化签认且取最早 |
| `sheet_optional_blocked4` | 乙末再加可选 xl12 | `[0,3]` | `[1,2]`；额外可选缺交 | 唯一 xl12 第 2 道已被必交站实领，可选无法签，附 contention 证据 |
| `sheet_conflict_unique10` | 甲乙首站都要唯一 xl10@0 | 无解 | 卡住 `yi/yi-s1-xl10` | 候选 0 被 `jia/jia-s1-xl10` 争用；两航线单独均通过 |
| `sheet_order_conflict5` | 甲一站强制 t4=xl12，二站要 xl11 | 卡住 `jia/jia-s2-xl11-early` | — | 候选 1、3 均不大于上一道 4（order 证据） |
| `sheet_long` | long_repeat（300 道压缩区间） | `[0,30,130]`（含可选 J3） | `[31,131,230]`（含可选 Y3） | 争用段 30–129 中两船各取最早 30/31；102 段取 130/131；两个可选均签 |

所有场景的 Segpy 对账 `all_checks_passed=true`：重读偏移与清单一致、道头键命中值一致、
样本数与字节范围一致、样本字节 SHA-256 与解码样本可复核。

## 代码位置

- `trace_attribution/model.py`：数据模型与清单/收据 schema 常量。
- `trace_attribution/sheet.py`：站点单加载、校验与道头键解析。
- `trace_attribution/segy_index.py`：基于冻结 Segpy packer/toolkit 的道头顺扫索引
  （只读道头，记录道头起点与样本范围）。
- `trace_attribution/solver.py`：候选域、精确求解、目标与诊断证据。
- `trace_attribution/report.py`：manifest JSON / CSV 生成。
- `trace_attribution/reconcile.py`：Segpy `create_reader` 普通物理道次重读对账。
- `trace_attribution/cli.py`：`fixtures/scan/attribute/reconcile` 命令。
- `trace_attribution/fixtures.py`：题面夹具确定性生成。
- `test/test_attribution.py`：22 项验收测试。
- `scripts/run_task_examples.py`：一键重建夹具、求解八场景、对账并生成 SUMMARY。
