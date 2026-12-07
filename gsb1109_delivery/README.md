# GSB1109-PERSONAL-62269 炉次两路测点补录交付

## 结论（最低总费用）

- 选定批单：**费用 3 的单炉批准单**（本包稳定标识 `ORDER-COST3-SINGLE-F1-X0-7`，题面要素：只给第一炉首点写 `7`）。
- 总费用：**3**（批单按整张计费；本单只有一条落点）。
- 唯一补录落点：原炉号 `F1`（第一炉，`furnace_no=1`）通道 `X`、炉内原点位 `position=0`（第 1 点，0 基下标），待核空值 `null → 7`。
- 费用 1 的整批单 `ORDER-COST1-BATCH-F1F2-X0-7` 虽更便宜且能让细件第一炉出 `(7,10)`，但它同时给**第二炉 X 首点**写 `7`，违反两仓签署的「第二炉 X 首个值仍未确认」签态，也会填平第二炉细件必须保留的原位缺项，因此判定**不可行**。
- 同价决胜规则已实现：`min((cost, order_id))`（原批准编号字典序）。

## 两种真正的 Awkward record 层级

| 成品 | 文件 | 构造 | 类型（ak 2.15.1 实测） |
|---|---|---|---|
| 值班炉册 | `output/furnace_book.pkl` / `.json` / `.parquet` | `ak.zip({"furnace_id","X","Y"}, depth_limit=1)` | `4 * {furnace_id: string, X: option[var * ?int64], Y: var * int64}` |
| 质量细件 | `output/quality_fine.pkl` / `.json` / `.parquet` | 逐炉 `ak.zip({"X","Y"}, optiontype_outside_record=True)`，外层 `ak.Array(frames)` | `4 * option[var * ?{X: int64, Y: int64}]` |
| 原始炉册审计留档 | `output/audit/furnace_book_raw_original.pkl(.json)` | 同一 `depth_limit=1` 装未补录原列 | 同炉册类型，`F1.X[0]=null` |

三层缺失语义在两份成品中都可区分且下标不被重排：

- 点级待核：列表内 `null`（如 `F2.X=[null]`）；细件经 `optiontype_outside_record=True` 提升为 record 外缺记录，`fine[1] == [None]`，长度仍为 1。
- 采到空列表：`F3.X == []`、`F3.Y == []`；细件 `fine[2] == []` 是真实空列表。
- 整路缺席：`F4.X is None`（炉册 record 字段为 null）；细件外层该炉槽 `fine[3] is None` 保缺炉记录，不用 `Y=[40]` 或别炉补位。

补录只改中选单明示的待核点；外层缺席、测点顺序、列表长度均不变（`verify.py` 的 `INDICES_AND_LENGTHS_PRESERVED` 逐项核对）。

## 题面验收陈述 → 实测

- 细件第一炉第一点实际为 `(7,10)`：`fine[0][0] = {X:7, Y:10}`（检查 `FINE_F1_P0_IS_7_10`）。
- 炉册签第二炉 X 首值仍未确认：`book[1].X == [null]`，且 `book[1].Y == [30]`。
- 第二炉细件保一个原位缺项：`fine[1] == [None]`。
- 第三炉保真正空列表：`book[2].X == []`、`fine[2] == []`。
- 第四炉炉册仍见 `Y=[40]` 与 `X` 整路缺：`book[3] = {furnace_id:"F4", X:None, Y:[40]}`；细件 `fine[3] is None`。
- 复验结果：`output/verification_report.md` / `.json`，**17/17 通过**（含 pickle、JSON、Parquet 三种读法往返与决策台账一致性）。

## 目录与复现

```
gsb1109_delivery/
  solve.py            # 数据驱动求解器：评估批单→最低费用选择→补录→两份成品→台账
  verify.py           # 用 pickle / ak.from_json / ak.from_parquet 重读成品并逐条验收
  test_solver.py      # 同价编号决胜 / 无共用补录分支 / 非法落点 / 420 炉长档冒烟
  input/
    source_sample.json   # 题面原库小样（4 炉 X/Y，含全部缺失形态）
    orders.json          # 费用1整批单与费用3单炉批准单（含决胜规则）
    signatures.json      # 两仓按源炉+原点位签署的存在/缺失/已确认状态台账
  output/
    furnace_book.pkl|.json|.parquet   # 成品一：值班炉册
    quality_fine.pkl|.json|.parquet   # 成品二：质量细件
    decision.json                     # 选单、费用、逐单冲突、全坐标清单、产物清单
    verification_report.json|.md      # 17 项复验结果与 layout 树
    audit/furnace_book_raw_original.* # 未补录原列炉册留档
```

在仓库自带虚拟环境中复现（Awkward 2.15.1 可编辑安装）：

```bash
.venv/bin/python gsb1109_delivery/solve.py
.venv/bin/python gsb1109_delivery/verify.py
.venv/bin/python gsb1109_delivery/test_solver.py
```

若环境装有 pyarrow，`solve.py` 会额外写出 `.parquet`，`verify.py` 会追加 Parquet 往返检查；无 pyarrow 时 pickle/JSON 路径完整可用。

接入封卷中的长档与真实批单时，无需改代码：

```bash
.venv/bin/python gsb1109_delivery/solve.py \
  --input-dir <含 source_sample.json/orders.json/signatures.json 的目录> \
  --output-dir <产物目录>
```

输入 JSON 的形状即本包 `input/` 三个文件的形状；把 `orders.json` 中 `order_id` 换成原批准编号即可启用「同价按原批准编号」。

## 设计说明

- 候选评估是**符号化**的：对每张批单只在其明示坐标上模拟落位并核对签态台账，不按候选重建两份数组；只有中选单落一次补录、构建一次两份成品。长档按补录单涉及的炉次做局部落点即可扩展（`test_solver.py` 的 420 炉冒烟约 0.12s）。
- 若所有批单都与签态不相容（没有共用补录），`solve.py` 写出 `output/incompatible_orders.json`，原样保留各批单与逐条冲突（`test_no_shared_supplement_reports_original_orders` 覆盖），不产出成品。
- 题面正文未给出批单的原批准编号字面值（批单原件在封卷控制目录内，本运行沙箱不可读），故包内 `order_id` 按题面要素固化为可读标识；决策台账同时保留 `prompt_label`（费用/范围/靶点原话）以便与原签单对账。
