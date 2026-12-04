# census_ledger

GSB1109-PERSONAL-59986 道路普查台账：消费 LeuvenMapMatching 已选出的冻结
`lattice_best`（或同形本地替身）与“每条有向边上按源端距离计的半开养护段”地图档，
计算相邻原观测间的有向路段里程，以及各维修区域逐次经过的实际进出边界与归属；
支持断链无证标注与签单版本化增量重算，并用工作区内原生 LeuvenMapMatching
做累计位置与行走顺序核验。

## 模块

- `geometry.py`：米制 `(x,y)` 几何、有向边源端距离插值、半开区间裁切。
- `model.py`：`Catalog / Chain / ChainState / PairLedger / PassRecord / RegionAttribution` 等数据模型。
- `catalog.py`：地图档加载、签单应用（v1→v2）、两版目录的原子变更带 diff、观测对影响范围判定。
- `chain.py`：冻结 `lattice_best` 同形链加载；锚点坐标、发射/非发射编号、端点连续性校验；断链与缺失连接边推断。
- `ledger.py`：逐对有向路段里程、片段裁切、逐次 `PassRecord`、共享边界合并、区域/权属毛里程归属、证据状态。
- `native_check.py`：用原生 `leuvenmapmatching.matcher.distance.DistanceMatcher`
  对每对冻结链做 1 m 密采样回放，核对有向边顺序子序列与原生投影累计长度；另跑稀疏原观测对照。
- `report.py`：生成中文报告 `census_out/census_report.md`。
- `cli.py`：`python -m census_ledger.cli all [--no-native]` 端到端入口。

## 数据契约（`census_case/GSB1109-PERSONAL-59986/`）

- `map_catalog_v1.json`：节点坐标、六条有向边（AB/BA/BC/CB/CD/DC）、
  按有向边源端距离的半开养护段、维修区域与权属。
- `observations.json`：4 个原始观测 `OBS-0001..0004` 与 3 个相邻观测对 `P-01..P-03`。
- `lattice_best_census_v1.json`：普查冻结 `lattice_best` 的同形有序状态链，
  每状态含原生 `Segment` 形状字段（`edge_m.l1/p1/l2/p2/pi/ti`、`obs/obs_ne`）
  与记账区间 `edge/t_from/t_to`。
- `amendments.json`：获准签单 `T-20261205-07`（`MR-CD-MID` 区间 [3,7)→[2,8)）。
- `broken_chain_example.json`：断链自检夹具（缺失 BC 连接）。

## 运行

```bash
.venv/bin/python -m census_ledger.cli all
.venv/bin/python -m pytest tests/test_census_ledger.py -q
```

产物写入 `census_out/`：`ledger_v1.json`、`ledger_v2.json`、
`recompute_manifest.json`、`catalog_diff_v1_v2.json`、
`native_verification.json`、`broken_chain_report.json`、
`headline_numbers.json`、`census_report.md`。

核心不变量：同一物理片段的每次经过独立计一条 `PassRecord`，归属用毛里程、
不做方向抵消；半开区间下共享端点零长度、边界合并一次；断链缺失连接边上的
区域标 `unevidenced_gap`；签单后只有实际经过变更边/变更带的观测对重算。
