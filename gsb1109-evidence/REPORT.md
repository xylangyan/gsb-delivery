# GSB1109-PERSONAL-60001 实测报告：两 V1 组、同名 C 与预算证据恢复

## 1. 前置说明

可访问的工作区是 `odmlib` 0.2.1 源码仓；任务目录上级不可列目录，工作区内未发现题述匿名小样或数值预算文件。因此本实验按题面约束构造了等价本机匿名小样，并用脚本实际调用 odmlib 完成转换、读回、比对和预算枚举。所有字节数、JSON token 和匹配结果均由 `scripts/run_gsb1109.py` 生成，可重复运行。

复现命令：

```bash
./.venv/bin/python gsb1109-evidence/scripts/run_gsb1109.py --budget 124
```

相关产物：

- 源样件：`gsb1109-evidence/input/anonymous_v1_c.xml`
- Dataset-JSON 成品：`gsb1109-evidence/output/v1_group_a.json`、`gsb1109-evidence/output/v1_group_b.json`
- 读回 XML：`gsb1109-evidence/output/roundtrip/IG_V1_A.roundtrip.xml`、`gsb1109-evidence/output/roundtrip/IG_V1_B.roundtrip.xml`
- 全量审计：`gsb1109-evidence/output/audit.json`
- 证据方案：`gsb1109-evidence/evidence/evidence_plan.json`
- 预算前沿：`gsb1109-evidence/evidence/budget_frontier.json`

## 2. 样件设计

样件使用 odmlib `dataset_1_0_1` 模型对应的 Dataset-XML 1.0.1 扁平结构：`ClinicalData/ItemGroupData/ItemData`。两个 ItemGroup 各有一行/两行记录，每条记录都含 `IT.VISIT="V1"`，因此两个访视的名称均为 `V1`，但组身份由 `ItemGroupOID` 稳定区分。

| 组 | ItemGroupOID | 访视 | 行 | 关键原字段 |
|---|---|---|---:|---|
| A | `IG.V1.A` | `V1` | seq 1 | `IT.C=""`（明确空文本）、`IT.A.C="A-C1"`、`IT.SPELL.C="SPELL-1"` |
| A | `IG.V1.A` | `V1` | seq 2 | 不写 `IT.C`（字段不存在）、`IT.A.C="A-C2"`、`IT.QTY="0"` |
| B | `IG.V1.B` | `V1` | seq 1 | 复用同一来源列 `IT.C="B-C1"`、`IT.QTY="0"` |
| B | `IG.V1.B` | `V1` | seq 2 | `IT.C="B-C2"`；不写 `IT.QTY` |

这里故意制造三类身份问题：

1. `IT.C` 在 A、B 两组复用，对应一条获准跨组复用的来源列定义 `D`。
2. A 组另有 `IT.A.C` 和 `IT.SPELL.C`，它们的 Dataset-JSON 输出 `name` 都是 `C`，但 `itemOID` 与共享的 `IT.C` 不同。
3. A seq1 的 `IT.C` 是 `Value=""` 明确空文本；A seq2 完全没有 `ItemData ItemOID="IT.C"`，用于比较空文本和字段缺失。

## 3. odmlib 原生 XML → Dataset-JSON 实测

原生正向链路为：

```python
loader = OL.XMLODMLoader(
    model_package="dataset_1_0_1",
    ns_uri="http://www.cdisc.org/ns/Dataset-XML/v1.0",
)
odm = loader.load_odm()
products = dataset_xml_to_dataset_json(odm)
```

转换器按 `ItemGroupOID` 分组并合并同组多行；列集合是该组所有行 `ItemOID` 的并集，缺失列补 `None`。本样件得到两个标准 Dataset-JSON 1.1 文件，键为 `A`、`B`，根级 `itemGroupOID` 分别为 `IG.V1.A`、`IG.V1.B`。

### 3.1 空文本与字段不存在

A 组同一输出列 `C`（`itemOID="IT.C"`）的实测结果：

| 原格 | XML 表示 | 原生 Dataset-JSON token | 是否相同 |
|---|---|---|---|
| A/V1/seq1/`IT.C` | `<ItemData ItemOID="IT.C" Value=""/>` | `""` | 否 |
| A/V1/seq2/`IT.C` | 无 `ItemData` | `null` | 否 |

结论：odmlib 原生转换没有把明确空文本和字段不存在压成同一表示；前者是 JSON 空字符串 `""`，后者按列并集对齐为 `null`。

### 3.2 数值零

ODM/Dataset-XML 的 `ItemData/@Value` 是字符串。未提供 Define 元数据做类型增强时，原生转换器把 `IT.QTY="0"` 输出为 JSON 字符串 `"0"`，而不是 JSON 数值 `0`：

- `IG.V1.A / V1 / seq2 / IT.QTY`：`"0"`，Python 类型为 `str`。
- `IG.V1.B / V1 / seq1 / IT.QTY`：`"0"`，Python 类型为 `str`。
- 同列未出现的行仍为 `null`，不会把零误判为缺失。

读回 XML 时，`dataset_json_to_dataset_xml` 将非 `None` 值执行 `str(value)`，因此 `"0"` 原样写回 `Value="0"`。

### 3.3 同名 C 与原 ItemOID 拼写

A 组成品 `columns` 中连续出现三个 `name="C"`：

| 列位置 | 标准字段 `itemOID` | 输出 `name` | 含义 |
|---:|---|---|---|
| 第 3 列 | `IT.C` | `C` | A/B 复用的旧来源列 |
| 第 4 列 | `IT.A.C` | `C` | 同名碰撞的另一 ItemOID |
| 第 5 列 | `IT.SPELL.C` | `C` | 保留完整原 ItemOID 拼写的变异列 |

因此，只按输出变量名 `C` 或数组位置做名值映射会混淆；按标准字段 `itemOID` 与 `(ItemGroupOID, rowIndex, itemOID)` 做身份键比对可以唯一恢复。原生 JSON 本身保留了这些 `itemOID`，脚本的 20 个逻辑格全部匹配。

## 4. Dataset-JSON → XML 读回与三方比对

原生反向链路为：

```python
ds = DatasetJSON.read_json("output/v1_group_a.json")
rt_odm = dataset_json_to_dataset_xml(ds, DSX)
rt_xml = rt_odm.to_xml_string(xml_declaration=True)
reloaded = XMLODMLoader(...).load_odm()
```

随后重新装载读回 XML，并按 `ItemGroup → V1 访视字段 → 行序 → ItemOID` 比对。

实测计数（见 `output/audit.json` 的 `counts`）：

- 源逻辑格：20。
- XML → Dataset-JSON 身份/值匹配：20/20。
- Dataset-JSON → XML → 重新装载后匹配：20/20。
- 两个 JSON 成品均只含 Dataset-JSON v1.1 声明字段，无额外键：2/2。
- 元数据重排身份检查通过：2/2。

关键读回行为：

- `IT.C=""` 经 JSON `""` 后仍生成 `<ItemData ItemOID="IT.C" Value=""/>`。
- JSON `null` 在读回转换器中被跳过，因此 A seq2 的 `IT.C`、A seq2 的 `IT.SPELL.C`、B seq2 的 `IT.QTY` 等缺失格不会伪造 `ItemData`。
- 两个组读回后仍各有 2 个 `ItemGroupData`，`ItemGroupOID` 分别保持 `IG.V1.A`、`IG.V1.B`。

仓库现有相关测试也通过：

```text
23 passed, 11 subtests passed
tests/test_dataset_json_1_1_converter.py tests/test_read_dataset.py
```

## 5. 重排 JSON 元数据与两个 V1 的隔离

脚本将每组 `columns` 逆序，同时把每一行的数组值按同一排列置换，再写出重排 JSON、转回 XML 并重新装载。A、B 两组的全部身份格仍匹配。

另外按 `[IG.V1.B, IG.V1.A]` 的顺序处理两个数据集，并以 `itemGroupOID` 为根键检查：

```text
IG.V1.A / V1 / IT.C row0 token = ""
IG.V1.A / V1 / IT.C row1 token = null
IG.V1.B / V1 / IT.C row0 token = "B-C1"
IG.V1.B / V1 / IT.C row1 token = "B-C2"
两个 IT.VISIT 的值均为 "V1"
```

结果为 `noCrossGroupPlacement=true`：两个同名 `V1` 访视没有互相占位。注意 Dataset-JSON 行数组与 `columns` 是位置对齐的；安全重排必须同时置换列元数据和每行值。若只重排 `columns` 而不动 `rows`，原生转换器会按位置错配，脚本的同步重排检查覆盖的是正确重排路径。

边界说明：odmlib 的 `dataset_1_0_1` 模型对应 Dataset-XML 扁平数据集结构；若输入改成完整 ODM 的 `SubjectData/StudyEventData/FormData/ItemGroupData` 访视层级，`dataset_1_0_1` 加载器不会保留嵌套 `ItemGroupData`，`dataset_xml_to_dataset_json` 会得到空字典。本题要求的原生 Dataset-XML 转换因此采用官方 Dataset-XML 扁平契约，把 `V1` 作为 `IT.VISIT` 字段值，并在证据坐标中同时记录组、访视、源 seq 和列槽位。

## 6. 来源附单的字节计量与证据优化

题面没有给出数值预算。为可复现地执行题面中的条件比较，本实验采用两个显式预算：

- 初始比较预算 `B0=175` 字节：该阈值恰好使三条自包含逐格凭据超过预算，而共享定义加两个坐标的紧凑方案仍可放入。
- 调低预算 `B1=124` 字节：用于执行“最多完整恢复、同恢复数取最小字节、半依赖不计恢复”的枚举。

附单一律是 UTF-8 紧凑 JSON 数组；费用按实际文件字节数计算：

```python
len(json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
```

证据只有题面允许的两类：

- 列定义 `t:"d"`：`id`、原 `ItemOID`（`o`）、输出名（`n`）、复用组范围（`g`）、类型（`dt`）。
- 原格证据 `t:"c"`：坐标 `a=[组别名, 访视, 源 Seq, 输出 C 槽位]`，以及原值 `v` 或缺失标记 `s:"a"`。

组别名 `A`、`B` 分别对应 `IG.V1.A`、`IG.V1.B`；`C0/C1/C2` 分别指 A 组原生列顺序中三个 `name="C"` 的列槽。

### 6.1 三条逐格凭据 vs 共享定义 + 两个坐标

| 方案 | 文件 | 紧凑字节 | 预算 175 下 | 依赖闭包结果 |
|---|---|---:|---|---|
| 三条自包含逐格凭据 | `evidence/naive_three_cell_credentials.json` | 177 | 超出 2 B | 自包含恢复 T01、T02、T03，共 3 个目标 |
| 一份共享定义 `D` + 坐标 `E0/E1` | `evidence/shared_def_two_coords.json` | 173 | 可放入 | 完整关闭 T01、T02；`D` 同时覆盖 B 组 T03、T04，共 4 个目标 |

因此，在该实测编码和依赖图下，共享一份可跨组复用的来源列定义加两个边缘坐标，比三条逐格凭据少 4 字节，并多恢复一个共享 C 目标（B 组 seq2）。

不过，对全部 6 个候选证据做穷举后，175 B 下的全局最优不是该固定包，而是 `[D, DA]`：

- 文件：`evidence/evidence_attachment_initial_175.json`
- 字节：140
- 完整恢复：T03、T04（共享 `IT.C` 的 B 组两格）和 T05、T06（`IT.A.C` 碰撞列两格），共 4 个目标。
- 代价是 T01/T02 的边缘空文本/缺失坐标未选，因此这两个多依赖目标只选了 `D`，按规则不计为已恢复。

这说明“共享定义”本身能以很少字节覆盖多个原格；是否必须再带两个坐标，取决于是否要求把明确空文本和字段缺失的来源坐标也纳入附单闭环。

### 6.2 调低到 124 B 后的最优方案

对 6 个候选证据的全部 `2^6` 子集枚举，排序规则为：

1. 完整依赖闭包目标数最多；
2. 附单紧凑字节最少。

124 B 下的最优方案为 `[D, E0]`：

- 成品附单：`gsb1109-evidence/evidence/evidence_attachment.json`
- 实际字节：123 B（文件字节数与计算值一致）
- 完整恢复目标：
  - `T01_A_V1_seq1_IT_C_explicit_empty`：A/V1/seq1/`IT.C` 明确空文本；
  - `T03_B_V1_seq1_IT_C_value`：B/V1/seq1/`IT.C="B-C1"`；
  - `T04_B_V1_seq2_IT_C_value`：B/V1/seq2/`IT.C="B-C2"`。
- 同恢复数的 `[D, E1]` 为 124 B，字节更多，因此按最小字节规则选择 `[D, E0]`。
- `T02_A_V1_seq2_IT_C_absent` 要求 `D + E1`；当前只选了 `D`，属于一半依赖，明确不计为已还原。

预算前沿摘要（完整表见 `evidence/budget_frontier.json`）：

| 预算 B | 最优字节 | 完整目标数 | 选择 | 半依赖目标数 |
|---:|---:|---:|---|---:|
| 80–112 | 67 | 2 | `[DA]` | 0 |
| 124–128 | 123 | 3 | `[D, E0]` | 1 |
| 144–175 | 140 | 4 | `[D, DA]` | 2 |
| 192 | 189 | 5 | `[D, DA, E0]` | 1 |
| 224–256 | 218 | 6 | `[D, DA, DQ]` | 2 |
| 288 | 267 | 7 | `[D, DA, DQ, E0]` | 1 |
| 320–384 | 317 | 8 | `[D, DA, DQ, E0, E1]` | 0 |
| 480 | 387 | 9 | 全部 6 条证据 | 0 |

## 7. 仍缺证位置

必须区分两层“恢复”：

1. **原生转换/读回口径**：20/20 个逻辑格已由标准 Dataset-JSON 的 `itemOID`、行序和 odmlib 反向 XML 完整确认；没有仍缺的转换位置。空文本与缺失的 JSON 表示不同，数值零保持为 `"0"`，三个同名 C 的 ItemOID 也都保留。
2. **124 B 预算附单依赖口径**：`evidence_attachment.json` 未闭合以下 6 个建模目标；这些位置在 `output/audit.json` 中仍有原生比对结果，但未获得所选附单的完整证据依赖：

| 未闭合目标 | 坐标 | 缺少的证据依赖 | 状态 |
|---|---|---|---|
| `T02_A_V1_seq2_IT_C_absent` | `IG.V1.A / V1 / seq2 / C0 → IT.C` | `E1` | 已选 `D`，半依赖，不计恢复 |
| `T05_A_V1_seq1_IT_A_C_collision` | `IG.V1.A / V1 / seq1 / C1 → IT.A.C` | `DA` | 未选本地碰撞列定义 |
| `T06_A_V1_seq2_IT_A_C_collision` | `IG.V1.A / V1 / seq2 / C1 → IT.A.C` | `DA` | 未选本地碰撞列定义 |
| `T07_A_V1_seq1_IT_SPELL_C_spelling` | `IG.V1.A / V1 / seq1 / C2 → IT.SPELL.C` | `DP` | 未选拼写列定义 |
| `T08_A_V1_seq2_IT_QTY_zero` | `IG.V1.A / V1 / seq2 / IT.QTY="0"` | `DQ` | 未选数值零列定义 |
| `T09_B_V1_seq1_IT_QTY_zero` | `IG.V1.B / V1 / seq1 / IT.QTY="0"` | `DQ` | 未选数值零列定义 |

若要求附单也完整关闭全部 9 个来源依赖，最小穷举方案是选择全部 6 条候选证据，紧凑附单为 387 B（预算扫描中的 480 B 档）。若预算采用题面条件比较所用的 175 B 且必须同时保留两个边缘坐标，则可直接交付 `evidence/shared_def_two_coords.json`（173 B），其未闭环位置为 T05–T09。

## 8. 最终判定

- odmlib 原生两条转换方向均实测通过：XML → Dataset-JSON、Dataset-JSON → XML → 重新装载。
- 两个 `V1` 组按 `ItemGroupOID + visit + row + ItemOID` 身份键比对，未发生互相占位；元数据同步重排后身份仍一致。
- 明确空文本与字段不存在的原生 JSON 表示不同：`""` 对 `null`。
- 数值零在无 Define 类型强转时保留为字符串 `"0"`，且不被当作缺失。
- 同名输出 `C` 由不同 `itemOID` 区分；共享列定义可跨 A/B 复用，本地碰撞列和拼写变异列需要各自定义证据。
- 预算优化已按真实紧凑 UTF-8 JSON 字节数穷举；124 B 下降预算方案为 123 B 的 `[D, E0]`，半依赖的 absent 格未计入恢复，并已列明全部仍缺证位置。
