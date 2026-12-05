# 出刊索引（Publication Index）

本目录是“按分支取层”出刊用法的全部成品。所有数字由 `scripts/publish_small.py`、`scripts/large_branch_duty.py` 从 `archive/` 已保存层字典生成，并经 `scripts/verify_delivery.py` 30 项检查通过。用法与 API 见仓库根目录 `BRANCH_PUBLISH.md`。

## 小图：两张发布（题面核验样本）

### 发布一 · 混合切分 `L1#0 + L0#2 + L0#3`
目录：`out/small/release-01-mixed-upper0-bottom23/`

- 成品图：`published_graph.graphml`（NetworkX / community 库可直接浏览）、`published_graph.json`
- 原设备→实际出项：`device_to_item.csv`（A/B/C→`L1#0`，D→`L0#2`，E→`L0#3`）
- 成品边→原边回查：`edge_provenance.csv`（含 `source_edge_ids` 与 `source_entries_json`）、`original_entries.csv`
- 清单：`release_manifest.json`

核验权重：`L1#0` 自环 **9**（E01+E02+E03）；`L1#0—L0#2` **5**（E04）；`L1#0—L0#3` **1**（E06）；`L0#2—L0#3` **7**（E05）。总权重 22 守恒。

回查示例：

```bash
./.venv/bin/python -m community.branch_cli trace \
  --release out/small/release-01-mixed-upper0-bottom23 \
  --edge OE004 --archive archive/small
# OE004 = L1#0 自环 -> E01(A-A,2) E02(A-B,3) E03(B-C,4)
```

### 发布二 · 展开上层 0 为底层 0、1
目录：`out/small/release-02-bottom-expand-upper0/`

- 选择：`L0#0、L0#1、L0#2、L0#3`（即整底层，与 `partition_at_level(d,0)` + `induced_graph` 对拍一致）
- 核验权重：`L0#0` 自环 **5**（E01=2 + E02=3）；`L0#0—L0#1` 新见连接 **4**（E03 B-C）；`L0#1—L0#2`=5（E04）；`L0#2—L0#3`=7（E05）；`L0#0—L0#3`=1（E06）。
- 增量展开账目：`out/small/expansion-report.json`（仅读分支相关 5/6 条原边，复用 E05 成品边）。

### 小图报告
- `out/small/conflict-report.json`：4 个冲突用例（`L1#0+L0#0` 重叠 A,B；`L1#0+L0#1` 重叠 C；`L1#0+DEV:A`；`L0#0` 重复）与 2 个合法用例。
- `out/small/crosscheck-report.json`：整层 0、1 与原 `partition_at_level`/`induced_graph` 边权逐条一致。
- `out/small/browse-check.json`：两张 GraphML 的 NetworkX 读取、node-link 往返与 community 库 `best_partition`/`modularity` 结果。
- `out/small/publish-summary.json`：汇总。

## 大图：值班只展开一支

档案：`archive/large/`（1024 设备、6789 原边含 61 自环；保存两层：11 个底层组、4 个顶层组；建档时固定种子跑过一次 Louvain，出刊不再训练）。

- 已出高层刊：`out/large/release-top-level/`（`L1#0..L1#3` 四个出项、10 条成品边、1024 行设备表；每条原边溯源恰好一次，总权重 34177 守恒）。
- 单支展开刊：`out/large/release-expand-L1-3/`（展开 `L1#3`（256 设备）为 `L0#1、L0#5、L0#8、L0#9`；7 出项、28 成品边、1024 行设备表）。
- 值班报告：`out/large/duty-report.json`，含：
  - 展开账目：只读取触及该支的 **1847/6789** 条原边，**4942** 条无关原边未读；无关顶层组复用边 6 条（如 `L1#0—L1#1=655`，132 条来源，缓存继续可查）；
  - 核验：增量与全量重建逐条一致、溯源一次、权重守恒、`archive_grouping_rerun=false`；
  - 回查示例：复用跨边 `L1#0—L1#1` 与展开支新自环 `OE001`（权重 78，12 条原入口）。

浏览大图成品图：

```bash
./.venv/bin/python -m community.branch_cli browse \
  out/large/release-expand-L1-3/published_graph.graphml
```

## 一键复核

```bash
./.venv/bin/python scripts/verify_delivery.py     # 30 项验收
./.venv/bin/python -m pytest test_branch_publish.py -q
```
