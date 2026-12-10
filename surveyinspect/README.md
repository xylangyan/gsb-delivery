# surveyinspect — 巡检矩形测区复核与路线交接

在仓库自带的普通 [`rtree`](https://rtree.readthedocs.io/) 入口之上实现的巡检
档案核查程序：

- 对整块查验窗，按每个位置能组成的**最多独立复核组数**统计精确面积，
  空白区计为零组；支持清单许可只批准某个矩形范围、以及局部撤销；
- 精确点查（严格半开 `[x0,x1)×[y0,y1)`，含 `x=9`、`x=7`、`x=6` 等边界）；
- 对有方向折线路线、固定组数和起点已领用配对，规划**每次只替换一组**的
  可执行交接链，给出换单位置、新旧整组、每对配对允许的边界与区间；
- 若各点都能单独配齐但走不通，指出从哪个范围起没有可继续的实有配对；
- 坐标全部用 `fractions.Fraction` 精确处理整数/有理数；面积切分只依赖矩形
  边界（坐标压缩），处理量不随坐标数值量级或经过的整数坐标数增长；
- Rtree 只做候选检索，所有归属与合法性由精确谓词裁决。

## 运行

仓库虚拟环境已安装 pytest/numpy，并以可编辑方式指向本仓库的 `rtree/`
源码。原生库 `libspatialindex_c` 已按 rtree wheel 布局放在
`rtree/lib/`（该目录被 `.gitignore` 忽略），因此直接可用：

```bash
.venv/bin/python -m surveyinspect verify      # 题面全部断言自检（21 项）
.venv/bin/python -m surveyinspect demo        # 生成 inspection_reports/ 产物
.venv/bin/pytest surveyinspect -q             # 26 个包内测试
.venv/bin/pytest tests surveyinspect -q       # 含上游 rtree 测试与验收桥接
```

若在别的环境遇到 `Could not load libspatialindex_c library`，安装
libspatialindex（如 `brew install libspatialindex`）或设置
`SPATIALINDEX_C_LIBRARY=/path/to/libspatialindex_c.dylib|.so` 即可；
`surveyinspect/catalog.py` 也会在常见 uv 缓存/wheel 目录里自动发现该库。

常用命令：

```bash
.venv/bin/python -m surveyinspect areas --scenario s1
.venv/bin/python -m surveyinspect areas --scenario s1-revoked
.venv/bin/python -m surveyinspect point --scenario s1 --x 9 --y 1/2
.venv/bin/python -m surveyinspect route --scenario blocked
.venv/bin/python -m surveyinspect route --scenario c --json inspection_reports/route_c.json
```

`demo` 写出的产物（`inspection_reports/`）：

- `s1_areas.json` / `s1_revoked_areas.json`：每个原子格、分组面积、合并带、
  规范配对、Rtree 候选；
- `s1_point_x9.json` 等：点查的覆盖、Rtree 闭盒候选与精确裁决；
- `route_blocked.json`：阻断诊断、逐原子合法/可达配对、不可继续后缀；
- `route_c_handover.json`：三笔交接的位置、前后真实整组、替换组，以及
  `pair_registry` 中每对原单的矩形、许可区间、撤销区间和有效交集；
- `summary.md`：人读摘要。

## 题面场景的结论

场景一（窗 `[0,10)×[0,1)`；A1 `[0,8)`、A2 `[4,10)`；B1 `[2,9)`、
B2 `[6,10)`；许可 A1-B1、A1-B2、A2-B1）：

- 零/一/两组面积 = `3 / 5 / 2`；两组带为 `[6,8)×[0,1)`，规范最大匹配为
  `A1-B2 + A2-B1`；
- 仅在 `[7,8)×[0,1)` 撤销 A1-B2 后 = `3 / 6 / 1`，两组带收缩为 `[6,7)`；
- 点 `(9, 1/2)` 仍在窗内，精确点查只报零组
  （Rtree 闭盒仍会返回右边界恰为 9 的 B1，由半开谓词剔除）。

场景二（路线 `(0,1/2) → (9,1/2)`，四个基单覆盖整窗；直配
`A1-B1/A2-B2` 仅准 `[0,7)`，交叉 `A1-B2/A2-B1` 仅准 `[3,10)`；
起点直配两组）：

- 无备单 C：每个路线点都有两组匹配，但单组替换图在 `[3,7)` 重叠区里
  直配与交叉是两个不连通分量；计划判 `blocked`，首个不可达原子是
  `x=7`（直配许可的未包含右端），不可继续后缀为
  `(7,1/2) → (9,1/2)`；
- 加入施工备单 C=`[4,6)`、C-B1 仅准 `[4,6)` 后，在 `(4,1/2)` 连办三笔：
  1. `{A1-B1, A2-B2}` → `{A2-B2, C-B1}`（换 `A1-B1 → C-B1`）
  2. `{A2-B2, C-B1}` → `{A1-B2, C-B1}`（换 `A2-B2 → A1-B2`）
  3. `{A1-B2, C-B1}` → `{A1-B2, A2-B1}`（换 `C-B1 → A2-B1`）

  之后交叉整组在 `[3,10)` 全程合法，路单末尾为两组交叉；`x=6` 是 C 的
  未包含右端，点查/交接均不能借 C。

坐标单位缩放（如全部坐标 ×1000 或 ×1/10）后，面积按几何缩放因子平方
对应，合并带、点查组数、交接拓扑与位置（按比例映回）完全一致；
`tests` 中的 `test_work_does_not_grow_with_integer_coordinate_magnitude`
用 `10^8` 量级坐标验证只产生 6 个原子格且耗时为毫秒级。

## API 速览

```python
from surveyinspect import inspect_window, plan_route
from surveyinspect import scenarios as sc

ledger, window = sc.s1_ledger(revoked=True)
report = inspect_window(ledger, window)
report.area_by_groups          # {0: 3, 1: 6, 2: 1} (Fraction)
report.merged_bands(2)         # [Rect([6,7) x [0,1))]

route_ledger, route_window, route = sc.route_ledger(with_backup_c=True)
plan = plan_route(route_ledger, route)
plan.status                     # "reachable"
plan.switches                   # 3 个 Switch（位置/前后整组/替换组/合法性）
```

## 模块结构

- `geometry.py`：`Fraction` 坐标、半开 `Rect`、精确包含/交集/面积、Rtree 双精度盒；
- `model.py`：`Order`/`Permission`（许可可带批准矩形）/`Revocation`（局部撤销）
  与逐点边合法性；
- `matching.py`：确定性 Kuhn 最大匹配（复现规范配对）、枚举全部 K 组匹配、
  单组替换邻接；
- `catalog.py`：`rtree.index.Index` 三个普通条目树（原单/许可/撤销）与
  `intersection` 入口、原生库引导、候选精确裁决；
- `area.py`：边界压缩排列、原子格面积分组、合并带、`inspect_point`、配对边界台账；
- `route.py`：折线路线精确原子（临界点 + 开区间中点）、
  `(原子, 整组匹配)` 状态图 BFS、换链重建、区间重放校验、阻断范围诊断；
- `artifacts.py` / `report.py` / `cli.py` / `scenarios.py` / `selfcheck.py`：
  产物、JSON 序列化、命令行、题面场景与 21 项验收。

## 语义要点

- 半开约定贯穿始终：格子 `[xs[i], xs[i+1))` 用左下点裁决即代表整格；
  边界点由点查/路线点原子单独处理，因此右开边界不会被“擦边”借用。
- 每笔交接前后都是规模固定 K 的匹配：原单不重复使用；相邻整组恰好共享
  K-1 对（只替换一组）；同一原子内可沿替换图连办多笔。
- 两次交接之间，未替换的配对必须在途经的每个原子合法；规划器用原子分区
  和 `_verify_plan` 的逐区间重放双重保证。
- Rtree 的浮点/闭盒结果永远只是候选；正确性不依赖浮点比较或坐标量级。
