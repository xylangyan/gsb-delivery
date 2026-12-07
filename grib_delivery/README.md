# `grib_delivery` — GRIB 原场分册调度工具

把收到的 GRIB 原件按**不可拆来源组**分成满足两台下游读取约束的**最少册数**（输出为逐字节拼接原消息的 GRIB 册），并产出带「每册每坐标 → 原消息号」的清单与双站台核验报告。

## 背景规则（与 cfgrib 行为的对应）

- 实况台用 `cfgrib`（xarray engine=`cfgrib` 或 `cfgrib.open_file`）照常打开每册。cfgrib 以册内全部消息的 `time`、`step` 去重值为轴；当 `(time, step)` 不是完整笛卡尔积时，`OnDiskArray` 对缺失组合填 `NaN` —— 这些**凭空多出的空位**会被下游当成真的已报告缺测，因此每册的实际 `(time, step)` 集合必须恰好等于 `time 轴 × step 轴`。
- 若两条原消息同头 `(time, step)`，cfgrib 索引把它们归到同一行，`OnDiskArray` 只取 `message_ids[0]`，另一份被掩盖。因此**同一坐标的两份原场必须分在不同册**，两份都要交。
- 交接台用 cfgrib 生成的 `valid_time = time + step` 坐标逐场核有效时刻：每册内 `valid_time` 必须一一对应（可在不同册重复）。读到二维 `valid_time(time, step)` 时，逐格核对 `vt[i,j] == time[i] + step[j]`。
- 真原场全缺测（GRIB bitmap，`numberOfMissing == numberOfDataPoints`）照常入册；调度只看头键，不读数值，不会因 NaN 撤场。
- 只处理同一参数、同一规则网格（`md5GridSection` 一致）、同一层、正常 `time`+`step` 预报字段；否则报 `family_mismatch`。
- 组是登记单位：每组含若干完整 GRIB 消息，整组进同一册；写册时按 `offset/length` 从来源文件切片复制**原消息字节**（并校验 sha256 与 `GRIB` 魔数），不拆组、不重编码、不复制消息凑位。

## 安装/运行

环境已在仓库 `.venv` 中备好（cfgrib 0.9.15.1 可编辑安装 + 捆绑 eccodes 2.50）。无需额外安装：

```bash
# 复现题目 A/B/C/D 三情景（12h、6h、6h+全缺测C），生成册、清单、报告并自检
.venv/bin/python -m grib_delivery demo
# 等价入口：
.venv/bin/python run_gsb1109.py demo

# 通用批次：按登记 JSON 出册
.venv/bin/python -m grib_delivery run --registry path/to/groups.json --output out/

# 对已生成的 manifest 再做双站台核验
.venv/bin/python -m grib_delivery verify --manifest out/delivery_manifest.json

# 测试
.venv/bin/python -m pytest tests/test_grib_delivery.py -v
```

## 登记格式 `groups.json`

```json
{
  "batch_id": "my-batch",
  "groups": [
    {"id": "A", "source": "received.grib", "messages": [1, 2]},
    {"id": "B", "source": "received.grib", "messages": [3, 4]},
    {"id": "C", "source": "received.grib", "messages": [5]},
    {"id": "D", "source": "other.grib", "messages": [{"source": "other.grib", "number": 1}]}
  ]
}
```

`messages` 中的数字是消息在来源 GRIB 文件中的 **1-based 原消息号**（即 cfgrib/eccodes 顺序扫描序号，与 `grib_ls` 行号一致）。`source` 路径相对 registry 文件所在目录。

## 求解算法

1. `inventory.scan_source`：原生 eccodes 顺序扫描每条消息的头键，用 `cfgrib.cfmessage` 的同一换算得到 `time_s`（dataDate/dataTime，秒）、`step_s`（endStep×stepUnits，秒）、`valid_s = time_s + step_s`，并记录 `offset/length/sha256/numberOfMissing`。**不解码场值**。
2. `constraints.check_volume`：对候选组并集检查族一致性、`(time,step)` 重复、笛卡尔空位、`valid_time` 碰撞，产出带原件号的 `Violation`。
3. `planner.plan_partition`：把每个组子集的兼容性做位掩码缓存，用**精确的记忆化锚点 DFS**（每个分册必须包含编号最小的未分配组，枚举其所有兼容子集）求最少册数；等优解按确定性字典序 tie-break。N≤16 时额外评估全部子集写入 manifest 供审计。
4. 组内若自带不可消除的重复同头场或有效时刻碰撞，抛 `IndivisibleGroupConflict` 并列出两份原件号，**不出任何册**（不发半批）。
5. `writer.write_volume`：逐消息字节切片拼接成 `vol-XX_<groups>.grib`，复制后校验哈希。
6. `verify.verify_volume`：用 `cfgrib.dataset.open_file(indexpath="")` + cfgrib 索引独立复核轴积/每组合唯一/二维 valid_time 逐格对应/有效时刻唯一；再用 `xarray.open_dataset(engine="cfgrib")` 照下游方式打开并 `load` 实际选入字段，核对全缺测场读成全 NaN 但仍在册；原生 eccodes `validityDate/Time` 交叉核对；最后做全批哈希覆盖（每条原件恰好一次）。
7. `pipeline` 写出 `delivery_manifest.json`（含每册坐标→原消息号、全子集评估、核验结果）、`verification.json`、中文 `DELIVERY_REPORT.md`。

## 题目本机例的答案（已由 `demo` 实际生成并通过核验）

固定 t0=`2026-01-01T00:00:00`，s0=0h、s1=6h；原件 `received_<tag>.grib` 内 6 条消息按组顺序为：

| 原消息号 | 组 | `(time, step)` | 坐标 |
| --- | --- | --- | --- |
| #1 | A | `(t0, s0)` | t0+0 |
| #2 | A | `(t1, s0)` | t1+0 |
| #3 | B | `(t1, s0)` | t1+0（与 A 的 #2 跨组同头，必须分册） |
| #4 | B | `(t1, s1)` | t1+6h |
| #5 | C | `(t0, s1)` | t0+6h |
| #6 | D | `(t0, s0)` | t0+0（与 #1 同位置的另一份原场） |

- **t1=t0+12h → 最少 2 册**：册1 `vol-01_A.grib` = 原消息 **#1、#2**（time 轴两值、step 单值 0 保留标量，valid_time 一维沿 time）；册2 `vol-02_B-C-D.grib` = **#3(B)、#4(B)、#5(C)、#6(D)**，恰好铺满 `{t0,t1}×{0,6h}` 2×2，二维 `valid_time(time,step)` 四格依次为 #6→t0、#5→t0+6、#3→t0+12、#4→t0+18，全部互异。A+C 只有 3 格，缺 `(t1,s1)`，被拒。
- **t1=t0+6h → 最少 3 册**：`(t1,s0)`=#3 与 `(t0,s1)`=#5 的有效时刻都等于 t0+6h，B+C+D 触发 `valid_time_collision`（且 B+C、B+D 各自留笛卡尔空位）。册1 `vol-01_A.grib`=**#1、#2**；册2 `vol-02_B.grib`=**#3、#4**（time 单值 t1，step 轴 0/6h，valid_time 一维沿 step）；册3 `vol-03_C-D.grib`=**#5(C)、#6(D)**（time 单值 t0，step 轴 0/6h，#6→t0、#5→t0+6）。
- **C 为全缺测真消息**（`6h_missing_c` 情景，#5 的 `numberOfMissing=65160=numberOfDataPoints`，GRIB bitmap）：两种间距的分册结论不变，#5 仍在册3 `vol-03_C-D.grib` 中可查到原编号，cfgrib/xarray 读到该 step 格全 NaN 而消息计数与字节哈希不变。

产物目录：`delivery_output/gsb1109_abcd/`（每情景一个子目录，含原件、`groups.json`、各册 GRIB、`delivery_manifest.json`、`verification.json`、`DELIVERY_REPORT.md`；总览见 `delivery_output/gsb1109_abcd/GSB1109_总报告.md`）。

## 模块索引

- `model.py`：数据模型与 `IndivisibleGroupConflict`
- `timeutils.py`：与 cfgrib 一致的 time/step/valid 换算与格式化
- `inventory.py`：原生 eccodes 头扫描、登记解析、字节复制
- `constraints.py`：四条册内规则与违规诊断
- `planner.py`：精确最少册分区求解
- `writer.py`：字节拼册与文件名
- `verify.py`：双站台 cfgrib/xarray/原生核验与覆盖检查
- `report.py`：中文交接报告
- `example.py`：A/B/C/D 真 GRIB 夹具生成与三情景自检
- `cli.py` / `__main__.py`：命令行
