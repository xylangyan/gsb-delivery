# 按分支取层的出刊用法（Branch-wise Layer Publication）

本仓在原有 `community.partition_at_level` 与 `community.induced_graph` 旁边，新增了一套**只读已保存 Louvain 层字典、按分支混合取层并出刊**的用法，实现位于 `community/branch_publish.py`，命令行位于 `community/branch_cli.py`。出刊过程不重新训练 Louvain。

## 解决什么

档案仓保存了设备原配对（带稳定入口号的无向边条目）、实数权重，以及当时 Louvain 得到的各层分组（dendrogram 层字典）。两个核查组各取所需：

- 高层组：整层选择（如小图上层 `L1#0`、`L1#1`），结果与 `partition_at_level` 后接 `induced_graph` 严格对拍；
- 细组组：把某一支展开到底层组（如把 `L1#0` 换成 `L0#0`、`L0#1`），其余已选支保持高层出项；
- 值班大图：只展开一支，无关已选组的成品边与已出结果继续可查，不重跑全图分组、不重读无关原边。

每次签发的表保证**每个原设备恰好落在一个实际出项**；同一路上“祖先组 + 下属组”同时点名时直接报冲突，绝不悄悄重复计入原件。

## 命名与层语义

- 层组出项用层号限定的键：`L<层>#<组号>`，例如 `L1#0`（上层 0）与 `L0#0`（底层 0）是**两个不同出项**，组号都是 0 也不能跨层当成同一项。GraphML 节点 id、设备表 `output_item`、溯源表端点都使用该键。
- 原设备出项用 `DEV:<设备号>`，例如 `DEV:A`；在能识别档案设备时也可直接写裸设备号 `A`。
- 层号沿用 python-louvain 的 dendrogram 约定：`levels.json` 的第 0 层字典把**原设备**映射到底层组（小图 `{A:0,B:0,C:1,D:2,E:3}`）；第 `i` 层（`i≥1`）字典把第 `i-1` 层组号映射到第 `i` 层组号（小图 `{0:0,1:0,2:1,3:1}`）。`(level=1, group=0)` 的成员由层字典向下展开得到 `{A,B,C}`。

## 签发契约

一次签发是一组点名规格（可重复传入 `--spec`），解析后必须满足：

1. 每项都能在已保存层字典/设备名册中找到，否则 `UnknownItemError`；
2. 任意两项的原设备成员集合不相交。若一项是另一项的同路祖先（含同键重复点名），抛 `SelectionConflict`，报告冲突双方、关系和重叠的原设备号，**不写出任何产物**；
3. 所有项的成员并集等于全部原设备，否则 `IncompleteSelection` 列出未覆盖设备。

因此合法选择本质上是层树的一个“混合切分”：一条分支取高层，另一条分支可取细组或原设备，每个原件被覆盖且仅覆盖一次。

## 小图两次发布（题面数据，已断言）

档案在 `archive/small/`：`edges.jsonl` 按原入口保存 E01–E06（A—A=2 自环、A—B=3、B—C=4、C—D=5、D—E=7、A—E=1），`levels.json` 保存两层分组。

**发布一**：选择 `L1#0` + `L0#2` + `L0#3`（目录 `out/small/release-01-mixed-upper0-bottom23/`）。设备落点：A/B/C→`L1#0`，D→`L0#2`，E→`L0#3`。

| 成品边/自环 | 权重 | 回查原入口 |
| --- | ---: | --- |
| `L1#0` 自环 | 9 | E01(A-A=2) + E02(A-B=3) + E03(B-C=4) |
| `L1#0` — `L0#2` | 5 | E04(C-D=5) |
| `L1#0` — `L0#3` | 1 | E06(A-E=1) |
| `L0#2` — `L0#3` | 7 | E05(D-E=7) |

权重合计 9+5+1+7=22，与六条原入口权重总和 22 相等；每条无向实线按原入口只贡献一次，原自环 E01 照数计入 `L1#0` 自环。

**发布二**：把 `L1#0` 就地展开为 `L0#0`、`L0#1`，与未动的 `L0#2`、`L0#3` 组成整底层选择（目录 `out/small/release-02-bottom-expand-upper0/`）。

| 成品边/自环 | 权重 | 回查原入口 |
| --- | ---: | --- |
| `L0#0` 自环 | 5 | E01(A-A=2) + E02(A-B=3) |
| `L0#0` — `L0#1`（新见连接） | 4 | E03(B-C=4) |
| `L0#1` — `L0#2` | 5 | E04(C-D=5) |
| `L0#2` — `L0#3` | 7 | E05(D-E=7) |
| `L0#0` — `L0#3` | 1 | E06(A-E=1) |

发布二由增量展开器从发布一状态生成：只经设备索引取触及 `{A,B,C}` 的 5 条原边（E01–E04、E06），`L0#2—L0#3`（E05）作为无关已选组之间的成品边缓存复用；增量结果与全量重建逐条一致（见 `out/small/expansion-report.json`）。

## 交付物与回查入口

每个发布目录含：

- `published_graph.graphml`：普通 NetworkX 可 `nx.read_graphml`、社区库可直接 `best_partition`/`modularity` 浏览的成品图；节点带 `kind/level/group/members/member_count`，边带 `weight/output_edge_id/source_edge_ids/source_count/is_self_loop`。
- `published_graph.json`：NetworkX node-link JSON，可 `nx.node_link_graph` 读回。
- `device_to_item.csv`：**原设备 → 实际出项**表（`device, output_item, item_kind, level, group, item_members`），每个原设备一行。
- `edge_provenance.csv`：**成品边/自环 → 原边**入口表，含 `output_edge_id`、端点、权重、`source_edge_ids`，以及 `source_entries_json`（每条原入口的 id/端点/权重/是否自环）。
- `original_entries.csv`：档案原入口台账。
- `release_manifest.json`：请求规格、出项成员、计数、权重守恒与溯源审计。

回查一条成品边或自环：

```bash
# 按成品边号（发布一里 L1#0 自环是 OE004）
./.venv/bin/python -m community.branch_cli trace \
  --release out/small/release-01-mixed-upper0-bottom23 \
  --edge OE004 --archive archive/small

# 按端点对（自环两端写同一个键）
./.venv/bin/python -m community.branch_cli trace \
  --release out/small/release-02-bottom-expand-upper0 \
  --pair 'L0#0,L0#0'
```

也可以直接打开 `edge_provenance.csv`，或在 Python 中用 `view.trace(output_edge_id="OE004")`。

## 整层对拍

整层选择直接复用既有两个函数做对拍：

```bash
./.venv/bin/python -m community.branch_cli crosscheck \
  --archive archive/small --levels 0,1 --report out/small/cli-crosscheck.json
```

等价 API 为 `community.crosscheck_level(archive, level)`：内部调用 `partition_at_level(dendrogram, level)` 得设备分组，再 `induced_graph(partition, archive.to_networkx_graph())`，与选择该层全部组的分支视图比较带权边（含自环）。结果（`out/small/crosscheck-report.json`）：

- 第 0 层：`0|0=5, 0|1=4, 1|2=5, 2|3=7, 0|3=1`，完全一致；
- 第 1 层：`0|0=9, 0|1=6（C-D=5 + A-E=1）, 1|1=7（D-E）`，完全一致。

## 大图值班（只展开一支）

大图档案 `archive/large/` 由 `scripts/build_large_archive.py` 用固定种子、固定 Louvain 随机态一次性建档（1024 设备、6789 条原入口含 61 条自环；保存两层：底层 11 组、顶层 4 组）。**该建档脚本是唯一调用 Louvain 的地方**；出刊与值班路径只读 `levels.json`。

值班脚本 `scripts/large_branch_duty.py`：

1. 先出整高层刊 `out/large/release-top-level/`（4 个顶层出项、10 条成品边，1024 设备全量映射）；
2. 选择下挂细组最多的一支 `L1#3`（256 设备，展开为 `L0#1、L0#5、L0#8、L0#9`）；
3. `BranchPublication.expand_one("L1#3")` 只读取触及该支设备的 **1847/6789** 条原边，其余 **4942** 条无关原边不读；无关顶层组之间的 6 条成品边（如 `L1#0—L1#1=655`，132 条来源）走缓存继续可查；
4. 增量结果与全量重建逐条一致，溯源仍使每条原边恰好出现一次，权重总和 34177 守恒；
5. 产物在 `out/large/release-expand-L1-3/`（7 出项、28 成品边、1024 行设备表），报告与回查示例在 `out/large/duty-report.json`。

## 复现与验收

```bash
# 小图两张发布 + 冲突/对拍/浏览报告（内置题面数字断言）
./.venv/bin/python scripts/publish_small.py

# 大图档案建档（可选；archive/large 已随仓提供）
./.venv/bin/python scripts/build_large_archive.py

# 大图单支值班演练
./.venv/bin/python scripts/large_branch_duty.py

# 30 项交付验收（数字、表、溯源、冲突、对拍、大图选择性读取、GraphML/社区库浏览）
./.venv/bin/python scripts/verify_delivery.py

# 单元测试（21 项新测试 + 上游 26 项）
./.venv/bin/python -m pytest test_branch_publish.py -q
./.venv/bin/python test_community.py
```

## Python API 速览

```python
from community import Archive, build_view, BranchPublication, crosscheck_level

archive = Archive.load("archive/small")

# 混合切分签发：高层一支 + 另一支的两个细组
view = build_view(archive, ["L1#0", "L0#2", "L0#3"], release_name="release-01")
view.graph                 # networkx.Graph，节点为 L1#0 / L0#2 / L0#3
view.device_rows()         # 原设备 -> 实际出项
view.edge_rows()           # 成品边 + 溯源 JSON
view.trace(output_edge_id="OE004")
view.write_release("out/my-release")

# 冲突会抛 SelectionConflict（含 reports）；覆盖不全抛 IncompleteSelection
try:
    build_view(archive, ["L1#0", "L0#0"])
except Exception as exc:
    print(exc.reports)

# 值班式增量展开一支
pub = BranchPublication(archive, ["L1#0", "L0#2", "L0#3"])
new_view, report = pub.expand_one("L1#0")   # report 记录读取了哪些原边、复用了哪些成品边

# 整层对拍
crosscheck_level(archive, 0)
```

CLI 也可用包装脚本：`bin/branch-publish publish --archive archive/small --spec L1#0 ... --out out/x`，子命令为 `publish`、`crosscheck`、`trace`、`conflict-check`、`browse`。
