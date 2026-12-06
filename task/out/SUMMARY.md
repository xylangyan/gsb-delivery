# GSB1109-PERSONAL-60129 补测归属清单（Segpy 复核）


生成命令：`.venv/bin/python scripts/run_task_examples.py`
工具：`trace_attribution` 1.0.0 + 冻结 Segpy 2.1.0；物理道号从零开始，区间均为闭区间。
归属规则：一个物理道只实领一次；每条航线站内匹配道号严格递增；先最大化可签可选站，再选已领物理道号排序后字典序最早的一套。


## sheet_joint4.json

> 题面基础场景：4 道 crossline=10,11,12,11；甲先10再11，乙先11再12，均必交。联合签收期望 甲=第0、3道，乙=第1、2道。

体积：`task/data/small4.segy`（4 道，16 bit signed integer，2 字节/样本）；状态：**complete**；必交 4/4，可选 0/0；对账重读 4 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl10 | 是 | signed | 0 | 3600 | [0,8) samples / bytes [3840,3856) | 1 |
| jia | jia-s2-xl11 | 是 | signed | 3 | 4368 | [0,8) samples / bytes [4608,4624) | 2 |
| yi | yi-s1-xl11 | 是 | signed | 1 | 3856 | [0,8) samples / bytes [4096,4112) | 2 |
| yi | yi-s2-xl12 | 是 | signed | 2 | 4112 | [0,8) samples / bytes [4352,4368) | 1 |

航线递增校验：
  - jia 匹配序 [0, 3]（严格递增=True）
  - yi 匹配序 [1, 2]（严格递增=True）

道唯一性：`[0, 3, 1, 2]`（one_physical_trace_claimed_once=True）；未领道区间：无。

预期核对 `jia`：期望 [0, 3]，实交 [0, 3] → **PASS**

预期核对 `yi`：期望 [1, 2]，实交 [1, 2] → **PASS**


## sheet_joint5.json

> 第五道又是 crossline12（第4道）。乙最后一站可签第2或第4道；按接收单次序取物理道号最早一套，实际选第2道。

体积：`task/data/small5.segy`（5 道，16 bit signed integer，2 字节/样本）；状态：**complete**；必交 4/4，可选 0/0；对账重读 4 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl10 | 是 | signed | 0 | 3600 | [0,8) samples / bytes [3840,3856) | 1 |
| jia | jia-s2-xl11 | 是 | signed | 3 | 4368 | [0,8) samples / bytes [4608,4624) | 2 |
| yi | yi-s1-xl11 | 是 | signed | 1 | 3856 | [0,8) samples / bytes [4096,4112) | 2 |
| yi | yi-s2-xl12 | 是 | signed | 2 | 4112 | [0,8) samples / bytes [4352,4368) | 2 |

航线递增校验：
  - jia 匹配序 [0, 3]（严格递增=True）
  - yi 匹配序 [1, 2]（严格递增=True）

道唯一性：`[0, 3, 1, 2]`（one_physical_trace_claimed_once=True）；未领道区间：[4,4]。

预期核对 `jia`：期望 [0, 3]，实交 [0, 3] → **PASS**

预期核对 `yi`：期望 [1, 2]，实交 [1, 2] → **PASS**


## sheet_restricted5.json

> 在 fifth-trace 场景上限定甲第二站只能领到第2道以前（零基物理道号 <2，即区间[0,1]）。甲被迫取0、1；乙只能走第3（xl11）、4（xl12）道，第2道留空。

体积：`task/data/small5.segy`（5 道，16 bit signed integer，2 字节/样本）；状态：**complete**；必交 4/4，可选 0/0；对账重读 4 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl10 | 是 | signed | 0 | 3600 | [0,8) samples / bytes [3840,3856) | 1 |
| jia | jia-s2-xl11-before-trace2 | 是 | signed | 1 | 3856 | [0,8) samples / bytes [4096,4112) | 1 |
| yi | yi-s1-xl11 | 是 | signed | 3 | 4368 | [0,8) samples / bytes [4608,4624) | 2 |
| yi | yi-s2-xl12 | 是 | signed | 4 | 4624 | [0,8) samples / bytes [4864,4880) | 2 |

航线递增校验：
  - jia 匹配序 [0, 1]（严格递增=True）
  - yi 匹配序 [3, 4]（严格递增=True）

道唯一性：`[0, 1, 3, 4]`（one_physical_trace_claimed_once=True）；未领道区间：[2,2]。

预期核对 `jia`：期望 [0, 1]，实交 [0, 1] → **PASS**

预期核对 `yi`：期望 [3, 4]，实交 [3, 4] → **PASS**


## sheet_optional5.json

> 乙最后一站改为允许缺交的可选站：先尽可能多签可选站，该站仍可签（候选2、4），按最早一套实际签第2道。

体积：`task/data/small5.segy`（5 道，16 bit signed integer，2 字节/样本）；状态：**complete**；必交 3/3，可选 1/1；对账重读 4 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl10 | 是 | signed | 0 | 3600 | [0,8) samples / bytes [3840,3856) | 1 |
| jia | jia-s2-xl11 | 是 | signed | 3 | 4368 | [0,8) samples / bytes [4608,4624) | 2 |
| yi | yi-s1-xl11 | 是 | signed | 1 | 3856 | [0,8) samples / bytes [4096,4112) | 2 |
| yi | yi-s2-xl12-optional | 否 | signed | 2 | 4112 | [0,8) samples / bytes [4352,4368) | 2 |

航线递增校验：
  - jia 匹配序 [0, 3]（严格递增=True）
  - yi 匹配序 [1, 2]（严格递增=True）

道唯一性：`[0, 3, 1, 2]`（one_physical_trace_claimed_once=True）；未领道区间：[4,4]。

预期核对 `jia`：期望 [0, 3]，实交 [0, 3] → **PASS**

预期核对 `yi`：期望 [1, 2]，实交 [1, 2] → **PASS**


## sheet_optional_blocked4.json

> 可选站受阻场景：small4 中 crossline12 只有第2道，且乙必交第二站已实领第2道；乙末尾的可选 xl12 站无法再领（一个物理道只能领一次且序号须递增），按最大化可选签认仍只能缺交并给出证据。

体积：`task/data/small4.segy`（4 道，16 bit signed integer，2 字节/样本）；状态：**complete**；必交 4/4，可选 0/1；对账重读 4 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl10 | 是 | signed | 0 | 3600 | [0,8) samples / bytes [3840,3856) | 1 |
| jia | jia-s2-xl11 | 是 | signed | 3 | 4368 | [0,8) samples / bytes [4608,4624) | 2 |
| yi | yi-s1-xl11 | 是 | signed | 1 | 3856 | [0,8) samples / bytes [4096,4112) | 2 |
| yi | yi-s2-xl12 | 是 | signed | 2 | 4112 | [0,8) samples / bytes [4352,4368) | 1 |
| yi | yi-s3-xl12-extra-optional | 否 | missing_allowed | - | - | - | 1 |

航线递增校验：
  - jia 匹配序 [0, 3]（严格递增=True）
  - yi 匹配序 [1, 2]（严格递增=True）

道唯一性：`[0, 3, 1, 2]`（one_physical_trace_claimed_once=True）；未领道区间：无。

**可选缺交**：yi / yi-s3-xl12-extra-optional（候选 1）：no_feasible_signing_under_max_optional_objective


## sheet_conflict_unique10.json

> 必交争用失败：全卷唯一 crossline10 是第0道；甲、乙的第一站都要求 crossline10 且都必交。两条航线各自最早取都能通过（乙只有一站），合签时乙第一站被甲第0道争用卡住，证据为 contention。

体积：`task/data/small4.segy`（4 道，16 bit signed integer，2 字节/样本）；状态：**infeasible**；必交 0/3，可选 0/0；对账重读 4 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl10 | 是 | unresolved | - | - | - | 1 |
| jia | jia-s2-xl11 | 是 | unresolved | - | - | - | 2 |
| yi | yi-s1-xl10 | 是 | unresolved | - | - | - | 1 |

航线递增校验：
  - jia 匹配序 []（严格递增=True）
  - yi 匹配序 []（严格递增=True）

道唯一性：`[]`（one_physical_trace_claimed_once=True）；未领道区间：[0,3]。

**卡住证据**：yi / yi-s1-xl10 — joint signing cannot place mandatory station yi/yi-s1-xl10; every candidate is blocked (contention)
  - 候选第 0 道：physical trace 0 is already claimed by jia/jia-s1-xl10


## sheet_order_conflict5.json

> 次序证据失败：甲第一站 crossline12 被区间[4,4]限定为第4道；第二站 crossline11 的候选只有第1、3道，都不大于第4道，违反航线内匹配序号递增。卡住甲第二站，证据为 order。

体积：`task/data/small5.segy`（5 道，16 bit signed integer，2 字节/样本）；状态：**infeasible**；必交 0/2，可选 0/0；对账重读 5 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-s1-xl12-forced-t4 | 是 | unresolved | - | - | - | 1 |
| jia | jia-s2-xl11-too-early | 是 | unresolved | - | - | - | 2 |

航线递增校验：
  - jia 匹配序 []（严格递增=True）

道唯一性：`[]`（one_physical_trace_claimed_once=True）；未领道区间：[0,4]。

**卡住证据**：jia / jia-s2-xl11-too-early — joint signing cannot place mandatory station jia/jia-s2-xl11-too-early; every candidate is blocked (order)
  - 候选第 1 道：trace 1 is not after the voyage's previous matched trace 4
  - 候选第 3 道：trace 3 is not after the voyage's previous matched trace 4


## sheet_long.json

> 长卷重复键连续段 + 交接单压缩区间。300 道 crossline  runs：0-29=100，30-129=101，130-229=102，230-299=101。区间即压缩后的可选物理道范围；求解器只对选中站出明细。期望联合最早一套：甲 J1=0,J2=30,J3(可选)=130；乙 Y1=31,Y2=131,Y3(可选)=230。

体积：`task/data/long_repeat.segy`（300 道，16 bit signed integer，2 字节/样本）；状态：**complete**；必交 4/4，可选 2/2；对账重读 6 道，all_checks_passed=True。

| 航线 | 站点 | 必交 | 状态 | 原物理道号 | 原道头起点(文件字节) | 实际样本范围 | 候选数 |
|---|---|---|---|---|---|---|---|
| jia | jia-j1-xl100-run0 | 是 | signed | 0 | 3600 | [0,16) samples / bytes [3840,3872) | 30 |
| jia | jia-j2-xl101-run1 | 是 | signed | 30 | 11760 | [0,16) samples / bytes [12000,12032) | 100 |
| jia | jia-j3-xl102-optional | 否 | signed | 130 | 38960 | [0,16) samples / bytes [39200,39232) | 100 |
| yi | yi-y1-xl101-run1 | 是 | signed | 31 | 12032 | [0,16) samples / bytes [12272,12304) | 100 |
| yi | yi-y2-xl102-run2 | 是 | signed | 131 | 39232 | [0,16) samples / bytes [39472,39504) | 100 |
| yi | yi-y3-xl101-run3-optional | 否 | signed | 230 | 66160 | [0,16) samples / bytes [66400,66432) | 70 |

航线递增校验：
  - jia 匹配序 [0, 30, 130]（严格递增=True）
  - yi 匹配序 [31, 131, 230]（严格递增=True）

道唯一性：`[0, 30, 130, 31, 131, 230]`（one_physical_trace_claimed_once=True）；未领道区间：[1,29], [32,129], [132,229], [231,299]。

预期核对 `jia`：期望 [0, 30, 130]，实交 [0, 30, 130] → **PASS**

预期核对 `yi`：期望 [31, 131, 230]，实交 [31, 131, 230] → **PASS**


## 验收核对汇总

| 检查项 | 结果 | 证据 |
|---|---|---|
| sheet_joint4.json:jia | PASS | expected=[0, 3] got=[0, 3] |
| sheet_joint4.json:yi | PASS | expected=[1, 2] got=[1, 2] |
| sheet_joint4.json:reconcile | PASS | re-read traces [0, 1, 2, 3] |
| sheet_joint5.json:jia | PASS | expected=[0, 3] got=[0, 3] |
| sheet_joint5.json:yi | PASS | expected=[1, 2] got=[1, 2] |
| sheet_joint5.json:reconcile | PASS | re-read traces [0, 1, 2, 3] |
| sheet_restricted5.json:jia | PASS | expected=[0, 1] got=[0, 1] |
| sheet_restricted5.json:yi | PASS | expected=[3, 4] got=[3, 4] |
| sheet_restricted5.json:reconcile | PASS | re-read traces [0, 1, 3, 4] |
| sheet_optional5.json:jia | PASS | expected=[0, 3] got=[0, 3] |
| sheet_optional5.json:yi | PASS | expected=[1, 2] got=[1, 2] |
| sheet_optional5.json:reconcile | PASS | re-read traces [0, 1, 2, 3] |
| sheet_optional_blocked4.json:reconcile | PASS | re-read traces [0, 1, 2, 3] |
| sheet_conflict_unique10.json:reconcile | PASS | re-read traces [0, 1, 2, 3] |
| sheet_order_conflict5.json:reconcile | PASS | re-read traces [0, 1, 2, 3, 4] |
| sheet_long.json:jia | PASS | expected=[0, 30, 130] got=[0, 30, 130] |
| sheet_long.json:yi | PASS | expected=[31, 131, 230] got=[31, 131, 230] |
| sheet_long.json:reconcile | PASS | re-read traces [0, 30, 31, 130, 131, 230] |

总体：**ALL CHECKS PASSED**
