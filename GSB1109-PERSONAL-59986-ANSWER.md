# GSB1109-PERSONAL-59986 交付答案：普查有向路段里程与维修区域归属

详细推导、逐 pass 表与核验证据见 `census_out/census_report.md`；机器可读结果见
`census_out/headline_numbers.json`、`census_out/ledger_v1.json`、`census_out/ledger_v2.json`。
代码在 `census_ledger/`，测试在 `tests/test_census_ledger.py`（11 项全过）。

## 题面指定案例的确定结果

米制图 A=(0,0)、B=(10,0)、C=(10,4)、D=(20,4)。第一对 P-01 起终同为 AB 源端 8 m
点 (8,0)，冻结 `lattice_best` 真实链为：

`AB[8→10]（2 m）→ BC B→C 全段（4 m）→ CB C→B 全段（4 m）→ BA[0→2] 回到 (8,0)（2 m）`

- P-01 有向路段总里程 **12 m**，净位移 0，绕行不抵消。
- 县段 `BC [1,3)`（B 源端距离，物理坐标 (10,1)–(10,3)，长 2 m）两次独立经过：
  - 第一次 B→C：沿 P-01 路线边界 **[3, 5) m**，进入 (10,1)、离开 (10,3)，计 **2 m**；
  - 第二次 C→B：沿 P-01 路线边界 **[7, 9) m**，进入 (10,3)、离开 (10,1)，计 **2 m**。
- 县段 P-01 归属毛里程 **4 m**；`+2` 与 `−2` 带符号和为 0 但**不得抵消**，两次各记一条 pass。

## 三个相邻原观测对（4 个原观测 OBS-0001..0004）

| 观测对 | 端点 | 有向路段分解（里程 m） | 合计 |
|---|---|---|---|
| P-01 | OBS-0001→OBS-0002，均 AB@8 | AB[8,10]=2；BC[0,4]=4；CB[0,4]=4；BA[0,2]=2 | **12** |
| P-02 | OBS-0002 AB@8 → OBS-0003 CD@5 (15,4) | AB[8,10]=2；BC[0,4]=4；CD[0,5]=5 | **11** |
| P-03 | OBS-0003 CD@5 → OBS-0004 AB@3 (3,0) | DC[5,10]=5；CB[0,4]=4；BA[0,7]=7 | **16** |

B、C 在 P-02/P-03 中均以 `obs_ne>0` 非发射状态经过并交接，未登记为新原观测编号。

## 维修区域归属（v1，按每次经过毛里程）

| 区域 | 权属 | 经过次数 | 毛里程 m |
|---|---|---|---|
| MR-BC-COUNTY（BC 县段 [1,3)） | 县公路段 | 4（P-01 正反各 1、P-02 正向、P-03 反向） | **8**（其中 P-01 两次=4） |
| MR-AB-EAST（AB [8,10)，含 8 m 点） | 丙养护工区 | 4 | 8 |
| MR-CD-SW（CD [0,3)） | 市政一段 | 2 | 6 |
| MR-AB-MID（AB [4,8)） | 乙养护工区 | 1 | 4 |
| MR-BC-SOUTH（BC [0,1) 乡段） | B乡养护站 | 4 | 4 |
| MR-BC-NORTH（BC [3,4) 市政段） | C镇市政所 | 4 | 4 |
| MR-CD-MID（CD [3,7)，含 CD@5） | 市政二段 | 2 | 4 |
| MR-AB-WEST（AB [0,4)） | 甲养护工区 | 1 | 1 |
| MR-CD-NE（CD [7,10)） | 市政三段 | 0（本链未经过） | 0 |

全部 pass 进出边界与坐标见报告第四节与 `ledger_v1.json`。共享端点（BC 桩号 1/3、
AB 桩号 4/8、CD 桩号 3/7 等）按半开 `[a,b)` 与同里程边界合并，零长度端点不重复计。

## 断链与签单

- 断链自检夹具 `P-BROKEN`（AB@8 后直接接 CD@5，缺 BC 连接）检出缺失连接边 `BC`，
  `MR-BC-SOUTH / MR-BC-COUNTY / MR-BC-NORTH` 标 `unevidenced_gap`（**无证、不归属**），
  见 `census_out/broken_chain_report.json`。
- 签单 `T-20261205-07`（approved）把 `MR-CD-MID` 区间 [3,7) 调整为 [2,8)（v2，相邻段
  桩号重对齐；路线与 v1 里程冻结）。变更带仅 CD/DC 的 [2,3)、[7,8)：
  - P-01 不经过 CD/DC → **沿用 v1**（县段 [3,5)/[7,9) 结论不变）；
  - P-02 命中 CD [2,3)、P-03 命中 DC [7,8) → **仅这两对按 v2 重算**；
  - v2 归属变化：`MR-CD-MID` 4→6 m、`MR-CD-SW` 6→4 m（P-02/P-03 各在两段间转移 1 m），
    总量仍 39 m。清单见 `census_out/recompute_manifest.json`、`census_out/ledger_v2.json`。

## 核验与复现

- 用工作区原生 `leuvenmapmatching.matcher.distance.DistanceMatcher` 对三对冻结链做
  1 m 密采样回放：原生选出的有向边顺序均为声明骨架子序列，原生投影累计长度
  P-01=12.0、P-02=11.0、P-03=16.0 m，与台账完全一致（`census_out/native_verification.json`）。
- 复现：`.venv/bin/python -m census_ledger.cli all`；
  测试：`.venv/bin/python -m pytest tests/test_census_ledger.py -q`（11 passed）。
