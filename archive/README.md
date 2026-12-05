# 档案目录格式（Archive）

每个档案目录保存“设备原配对 + 实数权 + 当时 Louvain 各层分组”，出刊功能只读取这里的已保存证据，不重新训练。

## 文件

- `edges.jsonl`：每行一条**原始无向边入口**，按原入口顺序排列，字段：
  - `edge_id`：稳定入口号（小图 `E01..E06`，大图 `E0001..E6789`），溯源按它回查；
  - `u`、`v`：两端原设备号（可以是字符串如 `A` 或整数如 `962`）；`u == v` 即原自环，仍按一条入口计数；
  - `weight`：实数权重（本仓夹具为整数权重）。
- `levels.json`：已保存的 Louvain dendrogram 层字典，两种写法都支持：
  - 推荐 `{"dendrogram": [[[node, com], ...], [[group, parent], ...]]}`，用 `[键, 值]` 对保存，整数组号不会被 JSON 对象键字符串化；
  - 或直接写层字典列表（JSON 对象；数字样键会自动还原为整数）。
  - 第 0 层：原设备 → 底层组号；第 `i` 层（`i≥1`）：第 `i-1` 层组号 → 第 `i` 层组号。与 `community.partition_at_level` 的输入格式完全一致。
- `meta.json`（仅大图）：建档参数、种子、规模与保存层级统计。

## 本仓档案

- `small/`：题面小图，A–E 五设备、六条原边、两层分组（底层 0..3，上层 0..1）。
- `large/`：值班大图夹具，由 `../scripts/build_large_archive.py` 固定种子生成（1024 设备、6789 条原边、61 条自环、保存 2 层：11 个底层组、4 个顶层组）。重新运行建档脚本会得到同一档案。

## 读取方式

```python
from community.branch_publish import Archive
archive = Archive.load("archive/small")
archive.edges            # List[OriginalEdge]，原入口顺序
archive.dendrogram       # List[dict]，可直接传给 partition_at_level
archive.devices          # 底层字典中的原设备名册
archive.members_of_group(1, 0)   # frozenset({'A','B','C'})
archive.touching_edge_ids({"A", "B", "C"})  # 设备->入口索引，分支增量展开用
```
