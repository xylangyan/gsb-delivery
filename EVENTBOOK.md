# 事件册（GSB1109-PERSONAL-62514）

用 Uproot 把事件 TTree 的逐次领件与校准 TTree 的物理行接成一本可回查的事件册。
实现是纯增量的新模块，不改动 Uproot 原有读路径，旧的 `tree.iterate(...)` 普通迭代与报告照旧可用。

## 代码与入口

- `src/uproot/eventbook.py`：核心库。格位模型、领件登记、批准过滤、校准目录、
  分配优化器、按篮定点读取与读取记账、JSON/CSV/文本报告。
- `src/uproot/eventbook_scenarios.py`：题目两套卷的 ROOT 夹具生成器与标准流程，
  可 `python -m uproot.eventbook_scenarios --out eventbook_output` 运行。
- `event_book.py`：仓库根目录的稳定命令行入口。
  - `python event_book.py verify`：不依赖 pytest 的端到端自检，全部不变量通过时退出码 0。
  - `python event_book.py demo --out eventbook_output`：生成夹具与成品报告。
- `eventbook.py`：根级导入垫片，支持工作区根目录下 `import eventbook`。
- `tests/test_gsb1109_62514_event_book.py`：16 个离线验收测试（含篮粒度参数化与故障隔离）。

## 概念对照

| 题目概念 | 实现 |
| --- | --- |
| 领件 / 实际领件次数 | `ClaimSpec`，构建时按登记顺序得到 1 基 `ClaimReport.seq` |
| 每次领件的原条数 | `ClaimSpec.original_count` / `ClaimReport.original_count`（不可读时用声明占位跨度） |
| 全册格号 | `CellRecord.cell`：跨领件按原行顺序拼接的 0 基全局槽位号，即题面给出的 1、3、8、10 |
| 本地行号 | `CellRecord.local_row` / `Assignment.local_row`：领件内 0 基行号 |
| 筛掉的事件 / 缺树区段 / 宽度不符段 | 仍在 `RegisterResult.cells` 中占原格位， disposition 为 `filtered`、`missing_tree`、`width_mismatch` |
| 批准 | `Approval.greater_than(1)`、`Approval.between(1.5, 2.5)`（闭区间） |
| 校准原篮 / 原行 | `Assignment.basket` / `row_in_basket` / `global_row` 与 `file`、`tree`、`book` |
| 物理篮读取记账 | `BasketReadTrace`（source chunk 范围 + 每篮列抓取次数）与 `BasketFetchRecord` |
| 同一物理校准行只配一件 | 优化器 DFS 的 `used_rows` 互斥约束 |
| 优先次序 | `CompatibilityGraph.priority`，作为“篮数相同”时的字典序 tie-break |
| 最大发件数 | `CompatibilityGraph.max_issues` |
| 许可样件 | `CalibrationSourceSpec.permitted_ids`（如 R1 无许可则 R1 `permitted=False`） |
| 缺校准只影响自己 | 单行/单册读取失败只把对应格记为 `missing_calibration` 并写 `notes`，不中断全册 |

格位编号约定与题面数字严格一致：小卷拼接序列为
`A 四行(格 0–3，测值 0,2,0,3) + B 缺树三格(格 4–6) + A 四行(格 7–10)`。
批准 `value > 1` 命中格 1（值 2，本地行 1）、格 3（值 3，本地行 3）、
格 8（第二次 A 的值 2，本地行 1）、格 10（第二次 A 的值 3，本地行 3）。

## 标准场景的预期成品

`python event_book.py demo` 产出 `eventbook_output/`：

- `manifest.json`：关键结论的汇总。
- `small_register.json/.csv/.txt`：小卷正常对照，收格 `[1, 3, 8, 10]`，
  依次配 `甲(jia)、乙(yi)、丙(bing)、丁(ding)`，坐标分别为
  领件 #1 本地行 1/3 与领件 #3 本地行 1/3。
- `small_no_bing_register.*`：丙缺件对照——格 8 状态 `missing_calibration`，
  格 10 仍配 `丁`（不发生顶替/前移）。
- `small_profile_comparison.json`：`single/paired/per_row` 三种真实篮划分下，
  收格、校准 id/标签、全局原行完全相同；报告中的篮号随真实布局变化且指向包含该行的篮。
- `route_register.*`：批准 `[1.5, 2.5]` 只收格 `[1, 8]`；
  最优分配 `1→R0、8→R1`，R0/R1 在右册同一篮，一轮只读 1 个行组篮
  （三个列分支各一次），左册与诱饵篮（L9、R9、`cal_decoy.root`）零读取。
- `route_priority_register.*`：R1 无许可时一篮方案不可行，按
  `L0、L2、R0、R1` 优先次序取 `1→L0、8→L2`，实际读左册两个独立篮。
- `fixtures/`：上述全部 ROOT 夹具（用 Uproot 写入，每次 `extend` 恰好落一个 TBasket，
  因而篮布局是真实的物理篮而非模拟）。

## 篮读取保证

构建分两步：先读事件树与校准树**元数据**（`fBasketSeek/fBasketBytes/fBasketEntry`，
不读篮数据块）完成分配规划；再对每个被采用行的 `(书, 树, 篮)` 经
`TBranch.array(entry_start, entry_stop, library="np", array_cache=None)` 定点读取。
`EventBook` 对 `(分支, 篮)` 做轮内缓存，所以已用篮最多取一次；同一压缩块内的其它行
会随块读入，但只抽取被分配的行，不会被计成已配。测试用包装 `source.chunk/chunks`
的 `BasketReadTrace` 断言：请求的字节范围恰好是采用篮的范围、每范围仅一次、
诱饵篮/无关书不出现在记账中。

## 运行验证

```bash
# 完整仓库环境（含 tests/conftest.py 需要的 scikit-hep-testdata、pytest-timeout）
uv run pytest tests/test_gsb1109_62514_event_book.py -q

# 仅含 uproot/numpy/pytest 的最小环境（跳过仓库 conftest 与 pyproject 的 timeout 插件要求）
.venv/bin/python -m pytest -c pytest-eventbook.ini --noconftest \
    tests/test_gsb1109_62514_event_book.py -q

# 不依赖 pytest 的自检
.venv/bin/python event_book.py verify
```

Python API 最小示例：

```python
from uproot.eventbook import Approval, ClaimSpec, CalibrationSourceSpec, CalibrationRegistry, CalibrationSeed, CompatibilityGraph, build_event_book

result = build_event_book(
    "small-roll",
    [
        ClaimSpec("A", "events_a.root", original_count=4),
        ClaimSpec("B", "b_missing.root", original_count=3, placeholder_count=3),
        ClaimSpec("A", "events_a.root", original_count=4),
    ],
    Approval.greater_than(1),
    calibration_sources=[CalibrationSourceSpec("C", "cal_small.root")],
    registry=CalibrationRegistry([
        CalibrationSeed("jia", "C", 0),
        CalibrationSeed("yi", "C", 1),
        CalibrationSeed("bing", "C", 2),
        CalibrationSeed("ding", "C", 3),
    ]),
    graph=CompatibilityGraph(
        routing={1: ["jia"], 3: ["yi"], 8: ["bing"], 10: ["ding"]},
        priority=["jia", "yi", "bing", "ding"],
    ),
)
print(result.accepted_cells)          # [1, 3, 8, 10]
print(result.report_text())
result.write_json("register.json")
result.write_csv("register.csv")
```
