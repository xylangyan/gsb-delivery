# GSB1109-PERSONAL-43922 · XML 装箱单平表重组与原读法验收

> 场景：仓库按 XML 装箱单逐件入账。生效版本中一个箱位可含多个 `item`，中间夹着改数量/取消说明的 `note`（`item → note → item`）；旧系统只认**文档原顺序**与**祖先的量纲声明**。入仓后被拍平成平表，手中有 xmltodict 默认读出的条目和每个箱位的校验清单。目标：判断凭哪些**真实字段**能把平表重组为“原读法可验收”的箱单，并给出无法唯一重建时的歧义排法对与最小补证。

本目录是自包含的可复现核对包；**不修改 `xmltodict.py` 的任何默认处理**（普通 XML 转字典保持 `xmltodict.parse` 默认调用），顺序恢复全部放在重组层。

## 结论先行

- xmltodict 默认字典按**标签名归组**：`item` 进列表（同标签先后保留），`note` 单独成键；`note` 夹在两个 `item` 之间还是落在全部 `item` 之后，解析出的字典**完全相同**（已实测，见 `report.txt` 第 5 节）。所以只靠 xmltodict 条目无法还原交错位置。
- 能否重组到旧读者验收，取决于平表是否保存了六个真实字段域：`box_no`、**父节点内全兄弟序号 `src_pos`**、同标签序号 `tag_seq`、`node_tag`/`path`、**祖先属性快照 `ancestors`（含量纲 `unit`）**、以及业务真值 `attrs.code/qty/status` 与 `text`；再用箱位清单的期望值做验收 oracle。
- 判定算法：按 `box_no` 分箱 → 同箱行按 `src_pos` 排序、用 `ancestors` 重建 `box/group` 外壳 → 重建 XML 交旧读者 → 与清单逐行核对。B1–B4 全部 35 项端到端核对通过、16 个 pytest 用例通过。
- 若现有行与清单只有顺序无关汇总，则存在一对**完全不同但都满足证据**的排法（B5-A / B5-B），旧读者分别读出 `[8,5]=13` 与 `[10,8]=18`。现场只需补**一个**真正改变验收的信息：夹注 `note` 的锚点（`anchor_after_tag_seq`，等价于给该 note 补 `src_pos`），无需重录任何业务字段。
- 取消批 B2 的安全不变量：**先按原位置重建含取消事件的完整有序流并通过验收，再做业务裁剪**；若先删掉 `cancelled` 首项再按标签名排序重组，note 会漂移到剩余第二项，取消记录在结构上消失，清单必然失败。

## 用到的真实字段

| 字段 | 含义与来源 | 在重组/验收中的作用 | 缺失后果 |
| --- | --- | --- | --- |
| `box_no` | `box/@boxNo`，箱位/箱号 | 平表行与“每个箱位校验清单”对齐的校验域主键；拼单时的箱边界 | 行无法归箱，清单无法核对 |
| `src_pos` | 节点在**同一父元素全部元素兄弟**中的 1-based 序号（顺序遍历落表） | 唯一能固定 `item/note` 交错相对位置的字段；重组排序键 | 只能按标签归组，note 位置歧义（B5 对） |
| `tag_seq` | 同一父节点内**同标签**兄弟序号（= xmltodict 列表下标+1） | 保留两个同编号 `item` 的先后；最小补证时的锚定坐标 | 同编号行身份/先后不可区分 |
| `node_tag` | `item` / `note` / `group` / `box` 标签名 | 区分入账行与说明文本；同名子组靠祖先链区分 | 说明被当成物品或反之 |
| `path` | 根→本行的定位路径（标签+属性谓词+同标签序号） | “从保存的原位置找到实际原单项目”的人工/程序定位句 | 无法回溯具体原单节点 |
| `ancestors` | 根到父节点的元素标签与属性快照 | 恢复 `box/@unit` 等**祖先量纲声明**与同名 `group` 的箱归属 | 同名子组跨箱串单位（B3/B4 反例） |
| `attrs.code` | 包装物编号 | 识别两个同编号 item 各自身份；note 就近修饰的目标行 | 同编号合并，改错行 |
| `attrs.qty` | item 声明数量 | 原始数量与清单合计；note 改量的基线 | 验收数值无基线 |
| `attrs.status` | `status="cancelled"` 等取消标记 | 取消事件留痕；旧读者排除入账但保留行 | “看起来从未取消过”（B2 事故） |
| `text` | `note` 原文 | 改数量/取消更正说明；旧读者从明确改量动词提取新数量 | 说明语义与改量依据丢失 |
| 清单期望值 | 单位、元素计数、编号顺序、原始合计、`cancelled_codes`、逐行 `booked_qty/note_src_pos/status`、有效合计 | 重组是否“可供原读法验收”的 oracle | 无法判定重组正确性 |

评估器 `assess_table` / `assess_box`（`gsb43922/packing_rebuild.py`）逐项检查上述字段与 `src_pos` 唯一性/连续性、祖先单位一致性、行级统计，并实际跑一次重建+旧读者验收给出 `ok`。

## 旧读者语义（本包复现的“原读法”）

`read_packing_xml` 用 `xml.etree.ElementTree` 做保序遍历，规则与题述老系统一致：

1. 按文档顺序遍历 `box → group → item/note`；`src_pos` 按父节点内全部元素兄弟计数。
2. `note` **无条件锚定同一父节点内紧邻的前一个 `item`**（记录 `note_src_pos`）；note 文本命中 `改为|更正为|改成|调整为|变更为|核定为 <数字>` 时，把该 item 的入账数量改为该数字（设置 `booked_qty`）。
3. 每行单位取其祖先链上**最近的 `unit` 声明**，不做单位换算——老系统“只看祖先的量纲声明”。
4. `status="cancelled"`（或 `cancel="true/1/yes"`）的 item 保留在有序结果中，不计入有效行数与有效合计，但取消编码进入 `cancelled_codes`。
5. `verify_against_checklist` 把读数与箱位清单逐项比对，产出 mismatch 列表。

## 可复现记录与核对结果

环境工作区只有 xmltodict 快照、没有随题数据文件，因此按题述构造了 5 个明确的 XML 记录作为可复现原始单；`flat_rows.json` 由顺序遍历从这些 XML 生成（即“入仓平表 + 保存的原位置”），`xmltodict_views.json` 是默认 xmltodict 条目，`checklists.json` 是每箱位校验清单。

| 记录 | 场景 | 旧读者读出（原文件=重组件） | 清单验收 |
| --- | --- | --- | --- |
| `fixtures/B1_dup_code_note.xml` | 同编号 `P-100` 两项，note 夹中间 | L1 10→**8**（note@2 锚 L1），L2=5；合计 **13 件** | PASS |
| `fixtures/B2_cancelled_first.xml` | 首项 `P-200` 取消，note 解释尾部 `P-201=12` | P-200 cancelled 留痕，P-201=12；有效合计 **12 件**，`cancelled_codes=["P-200"]` | PASS |
| `fixtures/B3_B4_same_group_diff_unit.xml` | 两箱子组都叫 `group@name=包装物` | B3 沿旧祖先 `unit=件`：100+24=**124 件**；B4 改用 `unit=盒`：12+6=**18 盒** | PASS |
| `fixtures/B5_pair_a_item_note_item.xml` | 歧义排法 A | DUP 行 `[8,5]`，合计 **13**，note 锚第 1 项 | 顺序无关清单 PASS |
| `fixtures/B5_pair_b_item_item_note.xml` | 歧义排法 B | DUP 行 `[10,8]`，合计 **18**，note 锚第 2 项 | 同一清单 PASS |

`run_demo.py` 的 35 项检查全部 PASS，完整可读输出见 `gsb43922/report.txt`。

## 歧义对：满足现有行与校验、但读出不同验收结果

公共证据（两种排法手中完全相同）：

- xmltodict 默认字典：`B5_pair_a` 与 `B5_pair_b` **逐字典相等**；
- 按标签归组平表 3 行：`item#1 DUP q=10`、`item#2 DUP q=5`、`note#1「前项数量更正为 8。」`（`src_pos` 缺失）；
- B5 清单的顺序无关项：`unit=件`、`item=2/note=1`、编号序列 `[DUP,DUP]`、原始合计 `15`——两种排法都满足。

但旧读者按位置就近修饰：

- 排法 A `item(10) → note(改8) → item(5)`：note 锚**第一项** → 入账 `[8,5]`，合计 **13**；
- 排法 B `item(10) → item(5) → note(改8)`：note 锚**第二项** → 入账 `[10,8]`，合计 **18**。

这正是“两种完全不同的原始排法仍满足现有行与校验，却给实际读出不同结果的一对排法”。

**现场只补真正会改变验收的部分**：两个同标签 item 的相对顺序已由 `tag_seq`（xmltodict 列表序）保存，缺的只是 note 的槽位。给 note 补一个锚点整数即可唯一落位：

- `anchor_after_tag_seq=1`（note 跟在 item#1 后）→ 复现 A，验收 13；
- `anchor_after_tag_seq=2`（note 在全部 item 后）→ 复现 B，验收 18。

在完整平表里这等价于每行都有的全局 `src_pos`（A 的 note `src_pos=2`，B 的 note `src_pos=3`）。补字段时不需要改任何编号、数量、单位或说明文本。

## 两个必须守住的重组纪律

- **B2 取消批**：业务输出可以略去选定业务外信息（如只报有效项），但裁剪只能发生在“全量有序重建 + 旧读者验收通过”之后的展示视图上；验收级箱单必须保留 `status="cancelled"` 的首项事件与 note 的原相对位置。反例 `naive_name_sorted_rebuild(drop_cancelled=True)` 先删 P-200 再按标签名排序输出，得到 `<item P-201/><note>…P-200 取消…</note>`，旧读者把 note 锚到 P-201，清单报出取消记录丢失、编号/计数/合计/逐行全部不符（测试 `test_b2_naive_drop_and_name_sort_makes_note_drift_to_second_item` 锁定）。
- **B3/B4 同名子组**：重组与拼单必须以 `box_no` + 祖先链为单位解析量纲，不能按 `group` 标签名/名称建全局映射。反例 `conflate_same_named_groups` 把两个同名 `group` 合成一个箱并沿用最后见到的 `unit=盒`，B3 的 U-301/U-302 被读成“盒”，量纲验收失真；按箱位分别重建则 `件/盒` 各归各位。

## 复现方式

```bash
# 1) 由 fixtures XML 生成 flat_rows.json 与 xmltodict_views.json
.venv/bin/python gsb43922/build_artifacts.py

# 2) 跑端到端核对并写出 gsb43922/report.txt（35/35，退出码 0）
.venv/bin/python gsb43922/run_demo.py

# 3) 跑本包测试（16 passed，含 demo 全量检查的集成用例）
.venv/bin/python -m pytest gsb43922 -q

# 4) 连同上游 xmltodict 测试一起跑（150 passed）
.venv/bin/python -m pytest tests gsb43922 -q
```

## 文件地图

- `packing_rebuild.py` — 旧读者、xmltodict 默认新导入口、顺序平表、有序重组、朴素/合并反例、最小锚点实验、字段评估器与全部真实字段说明。
- `build_artifacts.py` — 生成 `fixtures/flat_rows.json`、`fixtures/xmltodict_views.json`。
- `run_demo.py` — 七节核对报告，输出 `report.txt`，任一检查失败返回非零。
- `test_packing_rebuild.py` — 16 个 pytest 用例，锁定全部结论与 artifact 一致性。
- `fixtures/*.xml` — B1、B2、B3+B4、B5-A/B 五个可复现原始记录。
- `fixtures/checklists.json` — 每箱位校验清单（B5 为两排法共用的顺序无关清单，并附两种期望读数）。
- `fixtures/flat_rows.json` — 带 `src_pos/tag_seq/path/ancestors` 的入仓平表。
- `fixtures/xmltodict_views.json` — 五个文件的默认 xmltodict 字典条目。
- `report.txt` — 最近一次 `run_demo.py` 的完整核对输出。

## 边界说明

- 未改动上游 `xmltodict.py`、`tests/` 或任何打包配置；新增内容全部位于 `gsb43922/`。
- 题面未附带实际数据文件（工作区外路径受沙箱限制不可读），夹具是对题述业务记录的确定性固化；字段模型、判定规则与歧义对构造不依赖具体数值，可直接套到真实平表与清单上。
