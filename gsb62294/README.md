# GSB1109-PERSONAL-62294 — DataFlows 复核行交付方案

本目录是针对题面工单的完整可复现交付：把工单事实编码为 `workorder.json`，用 `solve.py` 求解器做类型感知的外键闭包 + 费用最小化枚举，生成两个接收口各自的
DataFlows 数据包，并用工作区本机的 DataFlows 0.5.12 原 Flow 分开重开复核。

工作区根目录即 `datahq/dataflows` 0.5.12 源码快照（`.venv` 中为可编辑安装），
因此“本机原 Flow”就是本仓库的 `dataflows.Flow(load(...), validate(), dump_to_path(...))`。

## 一键复现

```bash
cd gsb62294
../.venv/bin/python solve.py            # 生成原包/两个成品卷/清单/分析/报告，内置断言
../.venv/bin/python verify_with_flow.py # 原 Flow 重开+schema 校验+转存+FK 审计+一致性断言
# 或：./run_all.sh
```

两个脚本仅依赖标准库（求解器）与已安装的 `dataflows`/`datapackage`/`tableschema`（复核）。

## 主交付结论（最终双口联合批次 S6，最小合法费用 11）

费用口径：授权清空按**源单元格**每处 3（同一原行跨口的同一字段决定只签一次、费一次）；
原行交付费跨口去重（同一原资源+键全批只收一次），但每个口卷内各占一个真实行名额；
必交根行无增量费用（与题面“共费 5 = D7 行费 4 + 单位 1”一致）。

| 口卷 | 根行（原次序） | 最终入包资源行 | 实际置空的原列 | 卷内闭合边 |
|---|---|---|---|---|
| 旧口 `deliverables/old_port/` | `qc_order[A]`, `qc_order[C]` | `qc_order` 2 行、`D` 仅 `D[8]`（额度 1/1）、`unit` 1 行 `U[1]` | `qc_order[A].dict_ref`: 原值 `7` → 真实 `null`（WO-NULL-A，费 3） | `A.dict_ref=NULL`；`C.dict_ref=8→D[8]`；`D[8].unit_id=1→unit[1]` |
| 改版口 `deliverables/new_port/` | `qc_order[A]`, `qc_order[B]` | `qc_order` 2 行（A、B 的 `dict_ref` 均为真实 null）；`D` 0 行（额度 ≤1） | `qc_order[A].dict_ref` 7→null（WO-NULL-A，与旧口同一决定）；`qc_order[B].dict_ref` 7→null（WO-NULL-B，费 3） | 两条边均为 real_null，无任何非空 FK |

费用台账（见 `deliverables/delivery_manifest.json` 的 `fee_ledger`）：
空值改动 3+3=6；原行 `D[8]`=4、`unit[1]`=1（仅旧口卷需要；D8/D7 下游同一单位，去重一次）；
**全批合计 11**。次优方案（A 空、B 保 D7：需再交 `D[7]`=4，U 已共享）合计 12。

B 的选择是本题关键：改版口**单独**求解时保 D7+U（5）优于 A/B 全空（6）；
但联合发件时旧口 `C→D8→U` 已经把单位 U 的 1 费用计入全批，B 保 D7 的边际成本只剩
D7 行费 4，而置空 B 为 3，故按真实全批费用 B 取置空（省 1）。最优唯一，
“同费用沿原行次序”的 tie-break 在求解器中实现但本批未触发。

跨口一致性：共同原行 A 在两个成品 CSV 中均为 `A,`（空单元格经 integer schema 重载为
`None`），DataFlows 复核逐列相等；没有把任一口的 A 偷换成另一条记录。
同名旧资源 `legacy_D`（键 `code` 为 string、值 `"7"`，不在 `qc_order.dict_ref` 的
schema FK 目标中，且查询许可 denied）不出现在任何成品中。

## 题面各分支的应答（机器可读明细见 `reports/analysis.json`，叙述见 `reports/solution_report.md`）

- **S1 基础 A、B→D7**：最优 A、B 保原值，交 `D[7]`(4)+`unit[1]`(1)，共 **5**；
  两处置空方案为 6；单工单视角清空 3<5 是局部陷阱。旧 D 字符串 `7` 不可顶替。
- **S2 单位行授权被撤**：D7 的不可清空 `unit_id` 无法合法闭包 → A、B 只能两处置空，费 **6**。
- **S3 不可清空缺行单 M（`dict_ref=9`）**：真实路径
  `qc_order[M].dict_ref(integer=9) → D.id=9(integer)【缺行，实际不存在】`；
  该场景不可交，不产出断引用副本（源包保留 M 作为诊断输入，Flow 审计唯一断边即此条）。
- **S4 D 表每台 1 行 + D8 + C**：联合最优 `D[8]+U` 闭包、A/B 各置空，费 **11**；
  先闭包选 D7+D8（费 9）再裁一条 D 凑配额必留断引用（裁 D7 悬空 A/B，裁 D8 悬空 C）。
- **S5 A 的空值许可被撤**：无合法解；两条争用同一 D 名额的真实链：
  `CHAIN-A: qc_order[A].dict_ref=7 → D[7] → D[7].unit_id=1 → unit[1]`
  `CHAIN-C: qc_order[C].dict_ref=8 → D[8] → D[8].unit_id=1 → unit[1]`。
- **S7 假设改版口 A 也锁不可清空**：无合法解，整批不能交。冲突三要素已写入
  `reports/solution_report.md` 第 7 节与 `analysis.json` 的 `diagnostics.conflicts`：
  同一源字段 `qc_order.A.dict_ref` 的两张授权（`WO-NULL-A` 清空授权 vs
  `WO-LOCK-NEW-A` 保 D7 锁定）+ 旧口强制路径 `C→D[8]→U` 占满 D 唯一额度；
  两口各自单独均可行，矛盾仅来自跨口同一决定一致性。

## 目录结构

- `workorder.json` — 结构化工单：4 个资源的 schema/类型/FK、全部原行（A/B/C/M、D7/D8、U、旧 D 字符串 7）、行费、清空授权、7 个场景的根行/额度/端口/锁定。
- `solve.py` — 标准库求解器：枚举授权单元格决定 → 类型感知 FK 闭包（BFS）→ 去重计费 → 配额/锁定/跨口一致性校验 → 最小费用 + 原行次序 tie-break；内含 14 条场景断言；生成全部产物。
- `source_package/` — 由工单生成的原 DataFlows 入仓包（`datapackage.json` + 4 个 CSV）。
- `deliverables/old_port/`、`deliverables/new_port/` — 两个成品卷（可被 `dataflows.load` 重开的标准 Data Package）。
- `deliverables/delivery_manifest.json` — 交付清单：每交付行的原资源与键/角色/费用、每个实际置空列（原值→null、授权、改动费）、费用台账、跨口一致性、配额用量。
- `verify_with_flow.py` — 用本机原 Flow 对三个包做 `load+validate`、`dump_to_path` 二次转存重开、FK 闭包审计、14 项业务断言；产出 `reports/reference_map.json`、`reports/reference_map.md`。
- `reports/solution_report.md` — 全分支中文报告（路径/链/授权冲突/方案枚举表）。
- `reports/analysis.json` — 七场景完整枚举与诊断的机器可读结果。
- `reports/reopen/` — DataFlows 转存复核产生的重开包；`reports/run_all.log` — 最近一次一键运行日志。

## 验证状态

最近一次 `./run_all.sh` 退出码 0：求解器全部场景断言通过；Flow 复核中两个成品
`load+validate` 通过、转存二次重开通过、成品包零断引用、空单元格均被 schema 转型为
`None`、跨口 A 行一致、配额与清单对账一致。
