# GSB1109-PERSONAL-62521 · QName 合并归档的最小授权修复

本目录是题面三册档案的**可执行合规方案与完整回查证据**。核心实现是仓库根下的通用 Python 包
[`qnamerepair/`](../qnamerepair)（不硬编码任何示例），本目录给出题面全部实例的输入、工单清单、
成品 XML、逐处改动台账、机器回执和独立验收报告。

## 结论速览

| 工单 | 结论 | 最少改动 | 最优方案（每处可核） | 回执 |
|---|---|---:|---|---|
| `book1_publish` 首册合并 | `published` | **3** | `v:codes` 增加 `xmlns=""` 与 `xmlns:p="urn:part"`；甲词 `Oak`→`p:Oak`；乙词保持裸 `Oak` 落入空默认空间 | [`out/book1_publish/receipt.json`](out/book1_publish/receipt.json) · [report](out/book1_publish/report.md) |
| `book1_locked_jia` 审批再锁甲词 | `unpublishable` | — | 两个裸 `Oak` 同项共享默认空间，甲要 `urn:part`、乙要无命名空间且两词锁定，结构不可调和；回执定位乙失真 | [`out/book1_locked_jia/receipt.json`](out/book1_locked_jia/receipt.json) |
| `book2_cc_full` 抄送外壳完整授权 | `published` | **4**（卡内共享，两份出件只计一次） | 共享卡 `e:card` 加卡级 `xmlns="urn:part"`；`e:v` 加 `xmlns=""` 与 `xmlns:g="urn:part"`；甲词→`g:Oak` | [`out/book2_cc_full/receipt.json`](out/book2_cc_full/receipt.json) |
| `book2_card_only` 只给卡级声明权限 | `unpublishable` | 最佳努力 1 | 卡级默认统一为 `urn:part` 后 `check` 正常，但乙在两个读口仍被解析成 `{urn:part}Oak`；回执列出失真代码与授权缺口 | [`out/book2_card_only/receipt.json`](out/book2_card_only/report.md) |
| `book3_order_q` 四卡首单（外壳仅 q=urn:part） | `published` | **6** | A=q、B=r、C=q（外壳强制）、D=r：4 个词改写 + 册根新增 `xmlns:q`、`xmlns:r` 两条声明 | [`out/book3_order_q/receipt.json`](out/book3_order_q/report.md) |
| `book3_order_s` 另一单（外壳仅 s=urn:part） | `published` | **7** | A=p、B=p、C=s（外壳强制）、D=r：4 个词改写 + 册根新增 `xmlns:p/r/s` 三条声明 | [`out/book3_order_s/receipt.json`](out/book3_order_s/report.md) |
| `book3_extra_no_prefix` 五卡含无批准前缀的 E | `partial` | 可修 A–D 计 **6** | A–D 按首单最优修复；E 保持裸词被锁定默认 `urn:deck` 失真；回执 `complete=false`，产物只在 `partial/` | [`out/book3_extra_no_prefix/receipt.json`](out/book3_extra_no_prefix/report.md) |
| 泛化演示 `demo-six-cards-two-shells`（6 卡 F–K、两张外壳） | `published` | **9** | F=q、G=r、H=q（两外壳共同强制 q）、I=r、J=u、K=u：6 词改 + 3 根声明；H 卡在三份输出字节相同 | [`examples/generated/demo_summary.json`](examples/generated/demo_summary.json) |

独立验收矩阵 **65/65 全部通过**：[`out/VERIFICATION_REPORT.md`](out/VERIFICATION_REPORT.md)、
[`out/verification_summary.json`](out/verification_summary.json)。

## 题面要求与交付对照

- **两个站点合到同一册、顺序与原位置给定**：每个 QName 词位在工单 JSON 的 `slots` 中带
  `index`（词序）、`locator`（原位置）、`source/source_site/source_position`（甲= `urn:part`、
  乙=无命名空间的确切来源）。见 [`jobs/book1.json`](jobs/book1.json)、[`jobs/book2.json`](jobs/book2.json)。
- **普通备注、未参加汇入的标签、扩展名保原含义**：`memo`、`check`、四张卡的 `remark`、
  `k:issued`、已发 QName 字段 `k:published` 均不被任何编辑触及；验收脚本逐元素回读其展开名与正文。
- **授权改动位置最少**：规划器枚举全部授权决策并以“原子改动处数”为代价取全局最小；
  首册 3、第二册共享卡 4、四卡两单 6/7 与题面数字完全一致，且测试用独立暴力枚举复核最优性。
- **日常读册入口分别看到两个代码的展开名和确切来源**：所有成品都用 lxml 重新解析，
  按元素 in-scope namespace map 解析 QName 文本，回执逐词给出书写形式、展开 URI/本地名、
  期望展开名、来源；来源信息随回执保存。
- **首册锁定条件**：根默认 `urn:part`、`v=urn:deck`、编码项成品仍属 `urn:deck`、
  备注标签属 `urn:part` 正文仍 `Oak` —— 成品 XML 与 60 项检查逐条验证。
- **审批同时锁住甲词则同册无法发布、早先两本仍各可查**：`book1_locked_jia` 判不可发布并给出
  结构冲突；[`inputs/book1/source_jia.xml`](inputs/book1/source_jia.xml) 与
  [`inputs/book1/source_yi.xml`](inputs/book1/source_yi.xml) 作为早先分开交付的两本，
  在回执 `reference_ports` 中回读为 `{urn:part}Oak` 与裸 `Oak`。
- **第二册固定抄送外壳、共享同一张字节相同的卡、一处改动只计一次**：卡片段只补丁一次，
  再原样拼入原册与抄送件；回执 `shared_artifacts` 给出 sha256、字节数与共用读口，
  验收断言三处卡片字节相等；册根与抄送外壳根声明逐属性保持。
- **只给卡级声明权限的工单报不可发布并能查失真代码/标签**：`book2_card_only` 的最佳努力方案
  （卡级默认 `urn:part`）把失真收敛为乙代码在 `volume`/`cc` 两个读口均为
  `{urn:part}Oak`（期望无命名空间），回执 `distortions` 与 `blocking_gaps` 可直接查询。
- **四卡前缀批准表 + 抄送外壳 q/s 异空间 + 6/7 最少改动 + C 卡字节相同 + 两个读口原展开名**：
  见上表与 [`jobs/book3_order_q.json`](jobs/book3_order_q.json)、
  [`jobs/book3_order_s.json`](jobs/book3_order_s.json)；C 的选择由外壳真实解析强制
  （q 单 → q；s 单 → s），册根声明按“不同被选前缀去重”计数，得到 6 与 7。
- **正式支持数量不同的卡、前缀批准表与抄送外壳**：[`../qnamerepair/tests/test_solver.py`](../qnamerepair/tests/test_solver.py)
  含 40 个随机实例（卡数 1–8、随机批准表、1–2 个随机绑定外壳），每个都与独立暴力
  枚举 oracle 比对最小代价与成品展开；另有 6 卡双外壳持久演示
  [`generate_demo.py`](generate_demo.py)。
- **某张卡无合法前缀时的可查部分回执不得冒充完整成品**：`book3_extra_no_prefix` 状态
  `partial`、`complete=false`，E 卡失真入回执，A–D 部分产物只写入 `partial/` 子目录；
  测试 `test_two_shells_force_common_prefix_or_partial` 覆盖多外壳共同前缀冲突。

## 改动计数与模型约定

- 一个“改动处”= 一处原子源码变异：新增/修改一个命名空间声明属性（`xmlns` 或 `xmlns:P`），
  或改写一个 QName 词元（`Oak`→`P:Oak`）。在共享卡片内部的改动对所有嵌入读口只计一次。
- 声明可见性按 XML Namespace 规则作用域计算；最终判定不依赖规划器的内部模拟，而是把候选
  计划写成真实 XML 后用 lxml 解析回读（与日常读册一致）。
- 状态机：`published`（全部词位/标签在全部读口满足且代价最小）、`partial`（部分卡可修、
  至少一张无合法前缀，产物与回执明确标注）、`unpublishable`（授权内不存在合规计划，
  附最佳努力候选与逐失真诊断）。

## 目录结构

```
gsb62521/
  inputs/
    book1/            首册待修卷 + 甲/乙早先分开交付的两本原册
    book2/            原册 cardbook + 固定抄送外壳 cc_shell（内嵌同一张卡）
    book3/            四卡卷、五卡反例卷、q 单/s 单两个固定抄送外壳
  jobs/               5 个工单 JSON（共 7 个 order，含 3 个失败/部分工单）
  run_all.py          端到端执行 + 65 项独立验收，生成 VERIFICATION_REPORT.md
  generate_demo.py    泛化 6 卡 / 双外壳演示（产物在 examples/generated/）
  run.sh              一键复现：验收矩阵 + 泛化演示 + pytest
  out/                全部成品 XML、shared card、receipt.json、report.md、diff、总验收报告
  examples/generated/ 泛化演示的输入/产物/摘要
qnamerepair/           通用求解包
  model.py            工单数据模型与 JSON 契约
  xmlsource.py        保源码跨度扫描、定位、原子补丁、lxml 展开名回读
  runtime.py          计划物化（共享卡一次补丁、多读口拼合）与独立评估
  planner.py          shared_qname 穷举最小规划 + prefix_table 精确赋值优化
  receipt.py          receipt.json / 中文 report.md / diff 台账
  engine.py / cli.py  执行编排与 `python -m qnamerepair` 命令行
  tests/test_solver.py 48 个测试（含 40 个随机 oracle 用例）
```

## 复现

```bash
# 一键（使用仓库 .venv；需要 lxml，环境中已具备）
./gsb62521/run.sh

# 或分步
.venv/bin/python gsb62521/run_all.py
.venv/bin/python gsb62521/generate_demo.py
.venv/bin/python -m pytest qnamerepair/tests/test_solver.py -o addopts="" -q

# 只跑某个工单
.venv/bin/python -m qnamerepair run gsb62521/jobs/book3_order_q.json --out /tmp/out
.venv/bin/python -m qnamerepair run-dir gsb62521/jobs --out gsb62521/out
```

> 注：仓库 `pyproject.toml` 的默认 pytest `addopts` 含 `--benchmark-skip`，而当前
> `.venv` 未安装 `pytest-benchmark`，因此直接 `pytest` 会在参数解析阶段失败（与本方案
> 无关的环境既有状态）；用 `-o addopts=""` 即可运行本包测试。

## 自定义工单契约

任意新实例只需提供一个 JSON：`documents`（XML 文件与每个文档中共享片段的定位器）、
`artifacts`（字节共享的卡片片段）、`slots`（QName 词位、期望 `expected_uri`
（`null` 表示无命名空间）、来源、是否可改、允许的改写前缀）、`labels`（锁定元素标签与正文）、
`orders[].declarations`（授权声明站点与允许前缀/默认值）或 `orders[].cards` +
`root_site`（前缀批准表族）。CLI 与 `qnamerepair.load_job` / `plan_order` / `run_order`
均可直接消费该契约，无需改动求解代码。
