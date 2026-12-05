# 海扫直线测段校准板适用判定（GSB1109-PERSONAL-60076）

本目录在 `rtree` 仓库中新增了一个自包含的求解包 `sea_calib/` 与可执行入口
`scripts/run_sea_calibration.py`，实现题述的“沿一次海扫直线测段选择适用校准板”
流程，并把四个叙述阶段的精确结论写入 `output/report.md`、`output/answers.json`、
`output/checks.json`、`output/report.json`。

## 结论速览

测段 `(0,0) → (10,0)`，参数 `x` 即沿段站距（水平单位方向，站距等于 x 坐标）。

- 阶段一：三块板 100@(0,0)、200@(5,1)、300@(10,0) 全程获准。几何交点精确为
  `x=13/5=2.6`（100↔200）与 `x=37/5=7.4`（200↔300）。交点处距离严格相等，按原编号
  升序决胜：`x=2.6` 边界点由 100 持有，`x=7.4` 边界点由 200 持有；开区间归属为
  `(0,2.6)→100`、`(2.6,7.4)→200`、`(7.4,10)→300`，两端点 `x=0→100`、`x=10→300`。
- 阶段二：中板 200 仅获准闭区间 `[4,6]`（端点包含）。过渡跟随批准边界：
  `x=4` 点本身即由中板承担（其距离²=2，起点板为 16），`x=6` 闭端点仍由中板承担
  （距离²=2，终点板为 16），`x>6` 起归 300。归属：`[0,4)→100`、`{4}` 与 `(4,6]→200`、
  `(6,10]→300`。
- 阶段三：中板改编号为 `7`；新增同坐标 (5,1) 板编号 `3`，仅在单点 `x=5` 获准
  （清单写闭 `[5,5]`）。`x=5` 两板等距（距离²=1），编号决胜由 **3** 持有；
  `x=4.99`、`x=5.01` 等紧邻点仍由 **7** 持有——只在一个边界点成立的情形。
- 旧索引诱饵板 404：大包围盒 `(minx,miny,maxx,maxy)=(0,3,10,100)`（x∈[0,10]、
  y∈[3,100]），对全段的包围盒距离下界恒为 3；阶段一最近距离包络峰值为交点处 2.6
  （平方 6.76 < 9），下界在其整个获准区间严格落后，引擎**不打开** `cold/404.json`
  （冷库读取台账无 404）。夹具侧真值为 (5,97)，确实极远（该真值仅用于复核，不参与选择）。
- 阶段四（完整现行目录）：新增原编号 `707` 的板，包围盒 `(8.3,-0.6,9.7,0.6)`，
  冷库对象 `cold/707.json` 缺失（不可读）。精确证明其包围盒下界可能在
  **`(6, 9.85)`**（右端相等点 `9.85=197/20`）内超过暂定赢家 300@(10,0)，
  故该区间标记为“当前证据无法唯一决定”，报告写明未可读板编号、对象名与可能改变
  结果的范围；`x=9` 的 Rtree 点查询首先命中 707（盒包含查询点，下界 0），
  逐点结论为 `undecided`、暂定使用 300。`x=9.85` 处下界与 300 距离相等但 707 编号
  更大，按 tie-break 不可上位，逐点查询仍唯一选 300。

27 项针对题面数字的确定性核对全部通过（见 `output/checks.json`）。

## 数据布局（运行后生成）

```
scenario_data/<profile>/
  manifest.json          # 测段、板清单：本地板号、原编号、bbox、批准区间与端点开关、冷库对象名
  box_index.json         # 目录包围盒的可移植快照（纯 Python 后端使用/审计）
  cold/<orig_id>.json    # 按原编号命名的真实校准坐标（707 故意缺失）
  rtree/boards.idx       # 真实 R-tree 索引（仅当 libspatialindex 可用时生成，.idx/.dat 被 gitignore）
  rtree/boards.dat
output/
  report.md              # 中文完整报告（板清单、原子分区、逐点核验、冷库台账、不确定性）
  report.json            # 全部结构化结论
  answers.json           # 机器可读的标准答案
  checks.json            # 27 项核对的期望/实际/通过情况
```

四个 profile 对应题目的四个叙述阶段：`stage1_baseline`、`stage2_locked`、
`stage3_renumber_twin`、`final_live`。场景常量（坐标、编号、盒、审批）集中在
`sea_calib/scenario.py`。

## 运行

```bash
# 使用仓库 .venv（Python 3.12，含 pytest/numpy）
.venv/bin/python scripts/run_sea_calibration.py

# 显式选择目录后端：auto（默认；能加载 libspatialindex_c 时用真实 rtree）/
# rtree（强制真实 R-tree，缺原生库会报错）/ pure（纯 Python 等价盒目录）
.venv/bin/python scripts/run_sea_calibration.py --backend pure
```

当前沙箱未安装 `libspatialindex_c` 且无网络，因此本次产物由 `pure-box-directory`
后端生成，报告中如实记录后端名；`sea_calib/directory.py` 的 `RtreeDirectory`
直接使用仓库自身的 `rtree.index.Index`（持久化 `.idx/.dat`、`nearest` 点查询、
`intersection(objects=True)` 审计），在装有 libspatialindex 的环境中以
`--backend auto` 运行即自动切换为真实 R-tree，结论不变（有集成测试守护）。
如需安装原生库，可参考 `scripts/install_libspatialindex.sh`。

测试：

```bash
# 本沙箱中仓库自带 tests/conftest.py 会在导入期加载 libspatialindex，
# 故针对新增套件使用 --noconftest（套件本身不依赖该 conftest）：
.venv/bin/pytest tests/test_sea_calibration.py --noconftest -q
# 8 passed, 1 skipped（真实 R-tree 集成测试在有 libspatialindex 时自动执行）

# 在具备 libspatialindex 的环境中可直接：
.venv/bin/pytest tests/test_sea_calibration.py -q
```

## 算法与语义保证

- **精确而非采样**：所有决策算术用 `fractions.Fraction`。测段按站距参数化
  `P(s)=p0+s·u`（`u` 为单位方向），板的距离平方是二次多项式 `q(s)=As²+Bs+C`；
  交点由二次方程精确求根（本题均为有理根）。
- **原子分区**：临界站 = 测段端点 + 各板批准区间端点（含开闭语义）+ 已解析板两两
  距离函数交点。临界站本身作为点原子、相邻临界站之间作为开原子；开原子内候选顺序
  恒定，点原子按清单的端点包含标志决定是否获准。
- **选择规则**：每个原子在“已批准且坐标已解析”的板中取 `(距离², 原编号)` 字典序
  最小；距离²相等即欧氏距离相等，严格按原编号升序决胜，并列证据完整保留。
- **包围盒下界与冷库成本**：`lb²(s)=dist²(P(s), bbox)` 是真实距离的可证下界。
  板按原编号顺序处理；对未解析板，在其整个批准区间内逐原子（并按盒面穿越点细分
  LB 二次片）检验最佳可能键 `(lb², orig_id)` 是否仍劣于当前已解析赢家键：
  全程严格落后（含“下界相等但编号更大、平局也必输”的字典序证明）则标记
  `bb_pruned`，**不读取冷库**；只要存在下界不劣的位置（尤其是等距可能改变选号）
  就打开冷库对象（每对象至多一次，台账计数）。
- **不可读即不确定**：冷库对象缺失/损坏时不猜测坐标；对该板重跑下界挑战，把它仍
  可能改变结果的参数范围精确写入 `uncertainties` 与受影响原子（`status=undecided`），
  同时给出当前已解析暂定赢家。逐点 API `Analyzer.query_at(s)` 先发起普通 R-tree
  点最近查询取得本地号顺序，再在该点执行同一套惰性选择，并返回每个板的状态、
  索引盒与清单盒审计、冷库对象名与坐标校验，可核验“确实用了哪个原物件”。
- **目录核验**：R-tree 条目只信任本地板号与固定盒坐标；`audit()` 用
  `intersection(objects=True)` 回读索引中实际存储的 id/bbox 与清单比对
  （原生浮点容差 1e-12，纯后端精确相等）；冷库坐标打开后校验落在对应包围盒内。

## 模块

- `sea_calib/model.py`：`Segment`、`Approval`（端点开关）、`BoardRecord`（本地号/原编号/盒/审批）。
- `sea_calib/geometry.py`：Fraction 精确几何、盒距离下界、二次多项式与根、LB 分段与符号区间。
- `sea_calib/coldstore.py`：按原编号命名的冷库读取、缓存、成本台账、不可读异常。
- `sea_calib/directory.py`：`Directory` 协议、`PureBoxDirectory`、`RtreeDirectory`（真实 rtree）、后端装配与审计。
- `sea_calib/scenario.py`：四阶段场景常量、夹具写入与回读。
- `sea_calib/engine.py`：`Analyzer`（惰性精确扫描、原子结论、切换事件、逐点查询、不确定性）。
- `sea_calib/report.py`：`answers.json`/`checks.json`/`report.md`/`report.json` 生成与 27 项核对。
- `sea_calib/runner.py`：单阶段/全阶段编排。
- `tests/test_sea_calibration.py`：机制与题面数字的回归测试（含真实 R-tree 集成测试）。
