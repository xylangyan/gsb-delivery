# 精度保留的入仓核对（Warehouse Reconciliation）

在 `edn_format` 之上新增的一层**实物发生汇总核对**：几批 EDN 入仓单把到货日写成
内建 `#inst`，有的只报年（`#inst "2024"`），有的报到月（`#inst "2024-01"`），
有的给足年月日（`#inst "2024-01-01"`）。旧的 `edn_format.loads` 会把缺月/缺日
补成首日（三条在示例里都读成 `2024-01-01`）。本模块**继续使用 `loads` 读取普通
EDN 结构**，但日期证据一律从原始字符串重新解析，按书写精度取整 年 / 整 月 / 单 日
的可取范围，绝不把补出来的首日当证据计数。

## 核心语义

- **三种合法日期写法**：仅接受四位公历年的 `YYYY`、`YYYY-MM`、`YYYY-MM-DD`；
  组件必须是真实日历日期（闰年规则：能被 4 整除且不能被 100 整除，或能被 400
  整除）。`2024-02-29` 合法，`2023-02-29`、`1900-02-29` 非法，非法原条进入
  `issues`，不参与计数。
- **原件即实物身份**：同一 `:source-id`（原件号）的多条收据（原条、补条、交场票）
  都是同一实物的重复见证，**全部成立、只计一件**；每条收据保留自己的 `receipt-id`、
  原始 `#inst` 串与 `file:line:column` 原文位置。同一原件各收据的日期范围取交集
  （“都要成立”）；交集为空即原件日期自相矛盾。
- **另行给出的准入域 `Admission`**：允许入仓的日历窗（可多个区间）、允许场地集合、
  允许原件号名单。某原件的可行日域 = 其全部收据精度范围的交集 ∩ 准入日历窗。
- **实盘签 `Sign`**：每张签圈一个日期窗（区间/多段）并筛一组原件（`:sources`）
  或场地（`:venues`），带一个签收总量 `quantity`（精确基数约束）。多签的窗与组
  可以相交。
- **一份见证 = 一整份全局安排**：每个原件在所有查询/签中只被赋一个具体日（落在其
  可行域内）；`Witness` 给出全部原件的安排日、所依据的原条引用，以及对每张签的
  独立重算。不存在“同一 physical item 为不同总量另用日期”。
- **出账分两本**：投影后唯一到日的原件进 `confirmed`（已确认）；仍有多个候选日的
  原件进 `pending`（待核），并给出最早/最晚两份**完整见证**，每份都能读回 EDN 原条
  并重算所有签。工单查询给 `[min, max]`；穷尽搜索时 `exact=True`，预算内未穷尽则
  返回约束传播的可靠上下界并标 `exact=False`。
- **冲突诊断**：无可行安排时，报告越界签（每组“必在窗内/可能在窗内”件数 vs 签收
  量）、空日期组，以及删除式提取的不可行核心（具体原条 + 实盘签），并用中文说明
  共同不能成立的原件日期与实盘签。

## 算法与规模

不做“每件 × 每日”的变量排表。所有日期区间端点（原件可行域、签窗口、工单日段、
准入窗）去重后切成少量**原子日段**；段内每个成员关系恒定，变量是“原件 → 原子段”
（段数通常只有几个到几十个，重复范围共享同一套边界与掩码）。求解用基数约束的
界一致性传播（`q == lo` / `q == hi` 时裁剪柔性选项）+ MRV 回溯；投影与工单极值用
逐值可满足检查 / 分支限界。大规模（原件数 > 40）时台账日段取传播可行域（可靠
超集，`projection_exact=false`），而对**指定原件**的 `item_possible_segments` 仍做
精确查询；与某张签完全同窗同组的工单直接复用该签总量（重复范围/组合筛选的常见
情形）。

## EDN 案例格式

一个 `case.edn` 是一张映射；也可以用目录下的 `receipts.edn`、`policy.edn`、
`signs.edn`、`work-orders.edn` 四个裸向量/映射文件。

```edn
{:name "jia-yi"
 :receipts
 [{:receipt-id "R-JIA-Y" :source-id "JIA" :venue "V1" :kind :original
   :date #inst "2024"}
  {:receipt-id "R-JIA-M" :source-id "JIA" :venue "V1" :kind :supplement
   :date #inst "2024-01"}
  {:receipt-id "R-YI-D"  :source-id "YI" :venue "V1" :kind :original
   :date #inst "2024-01-01"}]
 :policy
 {:windows [[#inst "2024-01-01" #inst "2024-01-02"]]
  :venues #{"V1"}
  :source-ids #{"JIA" "YI"}}
 :signs
 [{:sign-id "S-D1" :window [#inst "2024-01-01" #inst "2024-01-01"]
   :filter {:sources ["JIA" "YI"]} :quantity 1}
  {:sign-id "S-D2" :window [#inst "2024-01-02" #inst "2024-01-02"]
   :filter {:sources ["JIA" "YI"]} :quantity 1}]
 :work-orders
 [{:work-order-id "WO-JAN" :segments [#inst "2024-01"]
   :filter {:sources ["JIA" "YI"]}}]}
```

日期规格可以是单个 `#inst "YYYY[-MM[-DD]]"`（按精度取范围），或
`[起点 终点]` 二元组（起点取其精度首日、终点取其精度末日），或多个规格的列表。
键名兼容 `:source-id/:source/:doc-no/:原件号`、`:venue/:site/:场地`、
`:quantity/:qty/:count/:签收总量` 等别名。

## 命令行

```bash
# 运行内置四个叙事示例（甲/乙一致、加交场票冲突、闰年二月、相交签歧义）
.venv/bin/python warehouse_reconcile.py demo
.venv/bin/python warehouse_reconcile.py demo --json
.venv/bin/python warehouse_reconcile.py demo --scenario jia_yi_conflict

# 核对自己的案例文件或目录（冲突时退出码为 1）
.venv/bin/python warehouse_reconcile.py run examples/jia_yi_ok
.venv/bin/python warehouse_reconcile.py run path/to/case.edn --json

# 读回 EDN 原条并对每份见证独立重算所有签
.venv/bin/python warehouse_reconcile.py verify examples/ambiguous
```

## Python API

```python
import reconcile  # 根级便捷再导出；也可 from edn_format.reconcile import ...

report = reconcile.reconcile_edn_file("examples/jia_yi_ok/case.edn")
print(reconcile.render_text(report))

for item in report.items:
    print(item.source_id, item.state, item.confirmed_day, item.possible_segments)

segments = reconcile.item_possible_segments(case, "JIA")          # 指定原件的可能日段
bounds = reconcile.work_order_bounds(case, work_order)            # (min, max, exact)
checks, problems = reconcile.verify_witness(case, report.witnesses[0])
payload = reconcile.report_to_jsonable(report)                    # 全部可 JSON 化
```

也可以直接用数据类构造 `Case(Receipt(...), Sign(...), WorkOrder(...), Admission(...))`
后调用 `reconcile_case(case)`；`Receipt.precise` 由 `parse_precise_date(raw)` 得到。

## 内置示例与期望结论

- `examples/jia_yi_ok/`：甲两条（`2024`、`2024-01`）+ 乙一条（`2024-01-01`），
  准入窗 1/1–1/2，两张逐日签各 1 件。旧库三条都读成 1/1；核对得 **甲唯一落 1/2、
  乙落 1/1，1 月总量 2 件，补条不另计**。
- `examples/jia_yi_conflict/`：再加甲 `#inst "2024-01-01"` 交场票。甲、乙都被钉在
  1/1，S-D1（1/1 签 1）至少 2 件、S-D2（1/2 签 1）0 件可装；报告给出冲突解释、
  越界签与不可行核心（含 `R-JIA-TICKET`、`R-YI-D` 与实盘签）。
- `examples/leap_feb/`：`#inst "2024-02"` 取到 2/29；跨月窗 2/28–3/1；
  结果 BING→2/28、DING→2/29，二月工单 2 件、3/1 工单 0 件、跨月工单 2 件。
- `examples/ambiguous/`：三张相交窗/组签后甲仍可在 1/2 或 1/3；出 W1/W2 两份
  不同完整见证；`WO-D2`（只圈 1/2）收件数 `[0, 1]`，`WO-23` 恰为 1，`WO-ALL` 恰为 2。

## 测试

```bash
.venv/bin/python -m unittest test_reconcile -v   # 30 项：日期/闰年/加载器/四场景/规模/CLI
.venv/bin/python tests.py                         # 原 edn_format 39 项不受影响
python3 -m pytest test_reconcile.py -q            # 同样兼容 pytest
```

新增代码：`edn_format/reconcile.py`（纯标准库核心）、`edn_format/edn_source.py`
（EDN 原串与位置扫描、案例加载）、`warehouse_reconcile.py`（CLI）、根级
`reconcile.py`（便捷再导出）、`test_reconcile.py`、`examples/`。未改动
`edn_format` 原有解析与 `loads` 行为。
