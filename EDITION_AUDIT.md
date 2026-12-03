# 馆藏换库号 · 版次关系回执核验（`edition_audit`）

本目录在 isbnlib 快照之上新增了一个**纯本地、零第三方依赖**的核验子系统，用于"馆藏换库号时核对旧版/新版是否属于同一条版次关系"。所有判断只依据已留存的目录回执，不补查任何外部站；普通 `isbnlib.editions` 入口保持原样、继续只返回它原来的合并集合。

- 包代码：`edition_audit/`（另有同 API 的领域别名包 `edition_relation/`）
- 本地清册（数据原件）：`ledger/sample.json`（小样 A/B/C 时间线）、`ledger/formal.json`（正式目录批量更正任务）
- 生成的清册阅读版：`ledger/ROSTER.md`
- 自动化测试：`tests/test_edition_audit.py`（44 项）
- 叙事自检：`python -m edition_audit selftest`（19 项断言，覆盖题面全部关键节拍）

## 一、题面规则到实现的对应

| 题面规则 | 实现位置 |
| --- | --- |
| 只按 isbnlib 真正能验证的 ISBN-13 记书；ISBN-10 等价并入同一本 | `edition_audit/isbn.py` 的 `normalize_isbn` 直接调用 `isbnlib._core.EAN13`；`Receipt.from_dict` 在入库时把查询号与每个返回号归一到 ISBN-13 |
| 回执含来源及归属、当时所查 ISBN、实际返回序列、原发生号 | `model.Receipt`（`source_id`/`export_id`/`queried_isbn`/`returned_isbns`/`occurrence_no`）；`ledger/sample.json`、`ledger/formal.json` 逐条落账 |
| 签批表把两份不同格式出口指认为同一来源，只算一家 | `Ledger.attributions`（`export_id -> source_id` + `signoff_id`）；`Ledger.canonical_source` 以签批归属为准；图按规范来源建图 |
| 已签有效回执只为"查询书号 ↔ 实际返回的有效异书"提供无向直接关系 | `graph.build_graphs`：仅 `signed=True` 且归一成功、且返回键≠查询键（排除 ISBN-10 自等价）的边；边为无向 `edge_key` |
| 同一来源可沿多张回执连链；一家链不得借另一家边 | `graph.SourceGraph` 每来源独立建图、BFS 源内路径；`GraphSet.graphs` 分源隔离 |
| 重复号码/出口仍可查原凭据，不多算来源 | 同一无向边按来源聚合多条 `EdgeEvidence`（保留每个 `receipt_id`/`occurrence_no`/出口）；来源计数只数 `source_id` |
| 缺一份回执与已交空回执分开 | `expected_slots[].state="missing"` → `Ledger.missing_slots()`；`returned_isbns=[]` 的已交回执 → `Ledger.empty_receipts()`，清册分两节列示 |
| 核准按一对书记，至少两家独立目录各能一路核到；不生成可传递整组 | `approve.assess_pair`：`approved = 源内路径来源数 >= 2`；只对所问/所关注的一对计算，不做闭包分组 |
| isbnlib editions 常把各来源合起来显示；合显连通≠核准 | `GraphSet.union` 构建全来源并集图（镜像 `editions(merge)`），结果里 `display_merge.connected` 与 `approved` 分开报告 |
| 改单给明确被替代的回执号；只复核所问书号牵涉的旧链/新链；不把旧目录扩成每对一条账 | `model.Order.all_supersedes()`（顶层 + 批量 items）；`task.run_order_task` 的 `Ledger.order_scope` 计算牵涉来源/书号，`_pair_in_scope` 限定复核对 |
| 普通 editions 入口继续只给原来的集合 | 未修改 `isbnlib/_editions.py`；CLI `editions` 子命令原样调用 `isbnlib.editions` |
| 批量更正覆盖某来源出口授权；移除一条物理回执不等于撤掉同目录另一份原回执证明的边 | 正式清册 `BATCH-AUTH-20261204-01` 的 ITEM-1 替代 `R-JIA-DE-MARC-1001`（`jia:marc` 授权更正），同来源 CSV 原回执 `R-JIA-DE-CSV-2002` 仍证明 D-E；任务报告 W-DE 核准不变、见证回执变化 |
| 关注清单跨多份回执替换前后核哪几对改状态及来源见证 | `task.run_order_task` 产出 `before/after` 逐对 `PairDiff`（`change_kind` + 前后来源与回执证据） |
| 两条回执分别移除其一都还有路，合并替换后才真断开；不逐笔中间更新签发状态 | `task._run_single_receipt_probes` 做只读单撤 what-if；批量经 `effective_receipts(after_orders)` 一次性派生后态；`TaskReport.persisted_status_updates=[]`，核准始终派生、不落中间状态 |
| 新版本重查只触及变更实际涉及的来源和已关注书对，不每次遍历全部来源 | `task.rebuild_source_graphs` 只重建受影响来源图，其余 `SourceGraph` 复用；范围外关注对直接复用基线评估并标记 `unchanged_out_of_scope` |
| 旧签仍可查同一对原来的有效链与撤回依据 | `pair --history` / `assess_pair_checkpoints` 按 `original → 每张改单` 检查点给出状态、见证来源、回执与 `approval_granted/withdrawn` 变化；被替代回执仍在清册与历史链中可查 |

## 二、命令入口

所有命令在仓库根目录、用项目虚拟环境运行：

```bash
.venv/bin/python -m edition_audit <command> [options]
# 等价：.venv/bin/python audit.py <command> ...
```

### 1. 本地清册

```bash
.venv/bin/python -m edition_audit roster --ledger sample            # 文本清册
.venv/bin/python -m edition_audit roster --ledger formal --format markdown --out /tmp/formal.md
.venv/bin/python -m edition_audit roster --ledger sample --format json
```

`--ledger` 接受别名 `sample`/`formal`、任意 JSON 路径；也可用环境变量 `EDITION_AUDIT_LEDGER_DIR` 指定清册目录。

### 2. 按一对书查询关系与凭据（馆员主入口）

```bash
# 小样终态（两次改单之后）：A-C 应未核准，但归并显示仍连通
.venv/bin/python -m edition_audit pair 9780826497529 9780201616224 --ledger sample --history

# 用 ISBN-10 原书写法查询（A=0826497527），结果并入同一册
.venv/bin/python -m edition_audit pair 0826497527 020161622X --ledger sample

# 回到最初回执口径（任何改单之前）
.venv/bin/python -m edition_audit pair 9780826497529 9780201616224 --ledger sample --state original

# 只看红勘误之后、蓝撤销之前的检查点
.venv/bin/python -m edition_audit pair 9780826497529 9780201616224 --ledger sample \
    --state K-RED-B-ADD-C-001 --format json
```

JSON 输出包含：归一后的 ISBN-13、`status`/`approved`/`source_count`、每家见证来源的源内路径与每条边的回执号/原发生号/出口、`display_merge` 归并连通路径、全部原凭据回执号，以及 `--history` 的检查点历史。

### 3. 改单复核（明确被替代回执号，只复核牵涉对）

```bash
.venv/bin/python -m edition_audit recheck --order K-RED-B-ADD-C-001 --ledger sample
.venv/bin/python -m edition_audit recheck --order K-BLUE-REVOKE-AB-002 --ledger sample --format json
```

### 4. 正式目录关注清单 × 批量更正前后任务

```bash
.venv/bin/python -m edition_audit task --batch BATCH-AUTH-20261204-01 --ledger formal
.venv/bin/python -m edition_audit task --batch BATCH-AUTH-20261204-01 --ledger formal --format json
```

### 5. 普通 isbnlib editions 入口（未改动的原集合）

```bash
.venv/bin/python -m edition_audit editions 9780826497529 --service merge
```

该命令惰性调用上游 `isbnlib.editions`，联网/缓存行为与原版完全一致；离线无外部站时可能退化为上游自身的兜底返回，与本核验子系统的本地回执结论互不影响。

### 6. 自检与测试

```bash
.venv/bin/python -m edition_audit selftest                 # 19/19 叙事断言
.venv/bin/python -m pytest tests/test_edition_audit.py -o addopts="" -q   # 44 项测试
```

> 注：仓库 `setup.cfg` 的默认 pytest `addopts` 带 `--cov-config=setup.cfg`，而本虚拟环境只装了 pytest（无 pytest-cov），因此运行测试时加 `-o addopts=""`。

## 三、小样复验结论（原书号口径，按旧版 A 与现版 C 分别查）

书号等价关系（isbnlib 验证）：

- A = `9780826497529` = ISBN-10 `0826497527`
- B = `9780132350884` = ISBN-10 `0132350882`
- C = `9780201616224` = ISBN-10 `020161622X`

| 阶段 | A-B | B-C | A-C（旧版→现版） |
| --- | --- | --- | --- |
| 初始回执 | 核准：红（`R-RED-A-AB-001` + ISBN-10 出口 `R-RED-A-AB-I10-002`）+ 蓝（`R-BLUE-A-AB-004`） | 核准：蓝 `R-BLUE-B-BC-005` + 绿 `R-GREEN-B-BC-006`；红只有已交空回执 `R-RED-B-EMPTY-003` | **不核准**：仅蓝家链 A-B-C；归并显示连通 |
| 红勘误 `K-RED-B-ADD-C-001`（替代空回执，新回执 `R-RED-B-BC-ERR-007` 添 C） | 仍核准（红+蓝） | 核准（红+蓝+绿） | **核准**：蓝链（`R-BLUE-A-AB-004`+`R-BLUE-B-BC-005`）与红链（`R-RED-A-AB-001`+`R-RED-B-BC-ERR-007`）各一家 |
| 蓝撤销 `K-BLUE-REVOKE-AB-002`（替代 `R-BLUE-A-AB-004`，保留 `R-BLUE-B-BC-005`） | 撤回核准：仅剩红 | 仍核准：红勘误 + 蓝 B-C + 绿 | **撤回核准**：蓝链断在 A-B，仅剩红家链；但并集归并仍显示 A→B→C 连通 |

用 ISBN-10 口径 `pair 0826497527 020161622X` 与 ISBN-13 口径得到完全相同的来源与结论。

## 四、正式批量任务预期报告（`BATCH-AUTH-20261204-01`）

- 增量范围：重算来源图仅 `jia`、`yi`；复用 `ding`；复核关注对 `W-DE`、`W-DF`；`W-MN`（丁目录 M-N）范围外跳过、不遍历。
- `W-DE`（D-E）：前后均 `approved`（甲 + 乙）；甲的见证回执由 `[R-JIA-DE-MARC-1001, R-JIA-DE-CSV-2002]` 变为仅 `[R-JIA-DE-CSV-2002]`——MARC 出口授权批更移除物理回执后，同目录 CSV 另一份原回执保住同边，变化类型 `witnesses_changed`。
- `W-DF`（D-F）：前 `approved`（甲 `R-JIA-DF-CSV-2009`、乙 `R-YI-DF-JSON-4010` 两条直核回执）；单撤任一条的只读探针显示另一家仍有路（`remaining_sources=["yi"]` / `["jia"]`）；整单合并替换（两条分别被 `…-REV1` 替换为 D→K、D→L，不再返回 F）后，D-F 在任何来源图与并集图中均无路径，`approval_withdrawn`。
- 原子性：任务只产出前后对比与只读探针，不写入任何逐笔签发/核准状态；重复运行结果一致，底层回执事实不变。

## 五、作为库使用

```python
from edition_audit import Ledger, assess_pair, run_order_task

ledger = Ledger.load("sample")                 # 或 Ledger.load("/path/to/ledger.json")
result = assess_pair(ledger, "9780826497529", "9780201616224", state="current")
print(result.approved, result.witness_sources)
print(result.to_dict(ledger))                 # 完整可序列化凭据结构

report = run_order_task(ledger, "K-BLUE-REVOKE-AB-002")
print(report.to_dict(ledger))                  # 前后差异 + 范围 + 单撤探针
```

`edition_relation` 是同一实现的别名包，子模块（`edition_relation.ledger` 等）同样可用。
