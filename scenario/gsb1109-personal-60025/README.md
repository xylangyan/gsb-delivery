# GSB1109-PERSONAL-60025 — pygbif 分面回包对账场景

本目录是任务 `GSB1109-PERSONAL-60025` 的可复现冻结场景与对账产物。工具代码在仓库根的
`facetledger/` 包，测试在 `test/test-facet-ledger.py`（14 项，全部通过）。

## 场景事实（来自任务书）

- 旧版（v1）冻结结果：`country` 为 `US:9`（旧索引 0）、`FR:4`（旧索引 1）；
  `basisOfRecord` 为 `PRESERVED:5`（索引 0）、`LIVING:3`（索引 1）。
  两个分面各分两张回条，每页一个桶：实际线参分别是
  `country.facetOffset=0/1` 与 `basisOfRecord.facetOffset=0/1`，且 `limit=0`。
- 新版（v2）`country` 顺序变化，`FR` 计数更正为 `5`；`US` 计数仍为 `9`。
- 已批准的桶位搬迁表 `approvals/country_relocation.json` 只许可**旧 US（旧索引 0）→ 新索引 1**，
  计数 9 随桶复用；旧 `FR:4` 不在搬迁单内，计数不跟随。
- `basisOfRecord` 两个桶的复用许可**独立签发**：
  `approvals/basis_preserved_reuse.json`、`approvals/basis_living_reuse.json`。
- 迟来的新页 `packets/new_country_late_index1_us.json`（结果号 `NEW-C-LATE-US-1`）
  以 `country.facetOffset=1` 声称新索引 1 是 `US:9`，经批量签认
  `signoffs/BATCH-20261205-COUNTRY-LATE.json` 授权，与搬迁单互证。
- 另有一个未授权结果号 `NEW-C-OTHER-US-999` 的新页在 `country.facetOffset=0`
  也声称 `US:9`（`packets/new_country_other_position_us_unauthorized.json`），
  形成同桶跨位冲突；页位虽被填满也不能判定 country 完整。
- 三个禁止填洞来源均已落为陷阱回包：
  - 查询筛选变化：`packets/traps/trap_changed_filter_fr5.json`（多了 `datasetKey` 约束，
    其 `FR:5` 属于另一个查询总体，拒绝）；
  - 重复重送：`packets/traps/trap_duplicate_resend_us0.json`（与 `PKT-OLD-C-0` 同内容指纹，去重）；
  - 无许可另一结果号：`packets/new_country_other_position_us_unauthorized.json`（拒绝并记冲突）。

## 对账结论（本次输出）

**真实新版分面次序**

- `country`：新索引 0 = `FR:5`（顺序变化 + 计数更正；**台账缺口**，待批准明确的真实新桶回包后重算）；
  新索引 1 = `US:9`（搬迁复用 + 迟来新页双重证据，状态 `reused-corroborated`）。
  判定：**未收齐** —— 缺口区间 `[0,0]`，且存在 `US` 跨索引 `[0,1]` 的冲突异常
  （索引 0 的 US 来自未授权结果号）。
- `basisOfRecord`：新索引 0 = `PRESERVED:5`、新索引 1 = `LIVING:3`，
  两个桶凭各自独立许可沿用旧版（状态 `reused-approved`），判定：**收齐**。

**可定位的复用**

- `country US:9`：旧回条 `packets/old_country_page0_us.json`（`PKT-OLD-C-0` /
  结果号 `RES-OLD-COUNTRY-0`，实际线参 `country.facetOffset=0`）→ 许可
  `APR-MOVE-C-US-OLD0-TO-NEW1` → 新索引 1；佐证新页
  `packets/new_country_late_index1_us.json`（`PKT-NEW-C-LATE-1` / `NEW-C-LATE-US-1`，
  线参 `country.facetOffset=1`）。
- `basisOfRecord PRESERVED:5`：`packets/old_basis_page0_preserved.json`
  （`PKT-OLD-BASIS-0`，`basisOfRecord.facetOffset=0`）→ 许可
  `APR-REUSE-BASIS-PRESERVED-01` → 新索引 0。
- `basisOfRecord LIVING:3`：`packets/old_basis_page1_living.json`
  （`PKT-OLD-BASIS-1`，`basisOfRecord.facetOffset=1`）→ 许可
  `APR-REUSE-BASIS-LIVING-01` → 新索引 1。

**缺口区间**

- `country` 新索引区间 `[0,0]`（单格）：对应更正后的真实新桶 `FR:5`；
  旧 `FR:4` 不可迁移，筛选漂移包的 `FR:5` 与未授权 US 包均不得填洞。
  长缺口在引擎中一律压缩为 `[start,end]` 区间，不逐格展开。

**增量签认与发新整表前核验**

- 批次 `BATCH-20261205-BASIS` 只核 `basisOfRecord`（跳过 `country`）：两桶复用通过。
- 批次 `BATCH-20261205-COUNTRY-LATE` 只核 `country`：US@1 互证成立，但 country 仍有 1 段缺口、1 处冲突。
- 新整表计划 `facet=["country","basisOfRecord"]&limit=0&country.facetLimit=100&basisOfRecord.facetLimit=100`
  （pygbif 实际线参为点号键）通过全部原约束检查后才允许发出；本环境用本机替身重放，不访问网络。

## 复现方式

```bash
# 完整流水线：冻结复查 + 搬迁对账 + 批次增量核 + 发前约束核验 + 本机替身参数核验
.venv/bin/python -m facetledger run-scenario scenario/gsb1109-personal-60025

# 只跑测试（含真实 pygbif search + 本地 ParamRouter 对实际发送参数的断言）
.venv/bin/python -m pytest test/test-facet-ledger.py -q

# 单独的子命令
.venv/bin/python -m facetledger recheck \
  --packets scenario/gsb1109-personal-60025/packets \
  --frozen scenario/gsb1109-personal-60025/frozen/old_frozen.json
.venv/bin/python -m facetledger verify-batch \
  --packets scenario/gsb1109-personal-60025/packets \
  --query scenario/gsb1109-personal-60025/query.json \
  --approvals scenario/gsb1109-personal-60025/approvals \
  --signoffs scenario/gsb1109-personal-60025/signoffs \
  --batch BATCH-20261205-BASIS
.venv/bin/python -m facetledger plan --query scenario/gsb1109-personal-60025/query.json
.venv/bin/python -m facetledger wire-check --packets scenario/gsb1109-personal-60025/packets
```

产物：`out/report.json`（结构化全量结果）与 `out/report.md`（中文报告）。

## 输入包格式

每个回包是一个 JSON 包装对象：`packet_id`、`result_number`、`corpus`（`old`/`new`）、
`batch_id`、`request.params`（实际发送参数，含 `country.facetOffset` 等点号键）、
`response`（原始 GBIF SearchResponse，`facets[].facets[]` 为桶列表）。
也支持裸 GBIF 响应 + 同名 `.request.json` sidecar。引擎页位只认请求参数，
不使用响应顶层 `endOfRecords` 判定分面完成。
