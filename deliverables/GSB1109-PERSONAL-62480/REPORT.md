# 月报稽核重开报告 · GSB1109-PERSONAL-62480

- 案件：各地区月度 SDMX 观测：发生号回溯、来源稽核与地区归属重开案
- 数据截止（as-of）：2026-12-11T18:00:00+08:00（Asia/Shanghai）
- 现行有效版本：**v4**（2026-12-11T18:00:00+08:00 发布）
- 月表行数：31；一致性自检：9/9 通过
- 冲突回单：4 张；归属方案差别对：2

本报告所有数字均可由 `monthly_recon` 引擎从 `scenario_62480/` 确定性重算；每条月表格都带观测发生号、原件号、生效来源与证据回单，版本包可逐版重开。

## 1. 稽核结论（直接回答任务）

**旧版两类发布缺陷已在 v4 纠正并留痕：**

- 串源格 `DF-A/2026-10/SH/P`：两条同月同读数 102.5（观测 `OCC-A-202610-SH-P-01` 与站点默认 `DEF-A-SH-P-10`）。现行表唯一生效来源为观测原填，v2 发布行误贴的 `SITE_DEFAULT` 标签由 `audit_diff.csv` 逐格比对暴露；默认规则登记为 `not_effective_observation_present`，回单 `RCP-10-SH-P-DEF` 判为 `SOURCE_PROOF_SUPERSEDED_BY_OBSERVATION`。
- 错月窄组覆盖：晚交组 `GRP-NARROW-01@DF-A`（有效期仅 `2026-11`）曾被旧管线盖到 `2026-10` 的 GZ-Q/CD-Q（误值 98.0）。v4 恢复 `2026-10 GZ-Q=95.0`（`OCC-A-202610-GZ-Q-01`）与 `CD-Q=99.1`（`OCC-A-202610-CD-Q-01`）；该获准组只在 `2026-11`、且对应格无有效观测时生效：`GZ-Q=98.0`、`CD-Q=98.0`。
- 同名组跨数据集防护：`DF-A` 与 `DF-B` 各有同名同 id 组“窄组说明-01 / `GRP-NARROW-01`”，读数分别为 98.0 与 77.7。引擎以 `(dataset_id, group_id)` 为键，绝不跨集搬用；回单 `RCP-XD-01`（A 套 GZ-Q 却显示 B 套读数 77.7）登记为 `CROSS_DATASET_SAME_NAME_GROUP` 冲突。

**历史地区归属求解结果：**

- `HC-A-2026-09`（交接单：候选地区 + 各区签出原件数 {"BJ": 2, "SH": 2, "GZ": 1, "CD": 1}）：枚举 64 种分配，4 种满足原件数，经回单值/来源/空值证据后**唯一一致方案 `HC-A-2026-09-S3`**：

| 发生号 | 读数/空值 | 原件号 | 归属地区（唯一胜出） |
| --- | --- | --- | --- |
| OCC-HCA-H1 | 100.0 | DOC-HCA-07 | SH 上海 |
| OCC-HCA-H2 | 104.0 | DOC-HCA-08 | GZ 广州 |
| OCC-HCA-H3 | 96.5 | DOC-HCA-09 | CD 成都 |
| OCC-HCA-H4 | 98.2 | DOC-HCA-10 | BJ 北京 |
| OCC-HCA-H5 | NA（NOT_AVAILABLE） | DOC-HCA-11 | BJ 北京 |
| OCC-HCA-H6 | 97.8 | DOC-HCA-12 | SH 上海 |

- `HC-B-2026-08`：两件同为 101.0 的观测在 BJ/SH 间交换归属，原件数各 1；**2 套方案共同成立**（HC-B-2026-08-S1, HC-B-2026-08-S2），显示值网格完全相同（BJ-Q=SH-Q=101.0），实际差别仅是发生号/原件与地区的对应；差别见 `solution_diffs/HC-B-2026-08__*` 与 `solution_diffs/solution_diffs.md`，可用 `python -m monthly_recon diff --handover HC-B-2026-08 --a <id> --b <id>` 分别查询。
- `HC-C-2026-07`：交接单原件数 GZ=2/CD=0 强制两件都归 GZ，而 CD 回单 `RCP-C1` 证明 C1(50.0) 属 CD、GZ 回单 `RCP-C2` 证明 C2(51.0) 属 GZ；**来源与原件数根本凑不齐，0 套共同成立**（计数可行 1 套但证据全部失败），C1/C2 以 `INFEASIBLE_NO_CONSISTENT_SCHEME` 显式入表并列入冲突回单。

**晚交/撤回/补证的影响边界（只动应重新签的真实发生）：**

- `2026-12-05` 晚交获准组 → 仅 `2026-11 GZ-Q/CD-Q` 改由 A 套组生效，GZ/CD 重签；
- `2026-12-06` 晚交观测 `OCC-A-202611-SH-Q-02=102.2` → 仅 `SH/2026-11/Q` 由默认 100.0 改为观测 102.2，SH 重签；
- `2026-12-08` 撤回 `OCC-A-202611-CD-Q-01`（原 99.5）→ 仅 `CD/2026-11/Q` 改由组 98.0 接续，CD 重签；
- `2026-12-10` 补证 `RCP-SUP-BJP11` → 仅补强 `BJ/2026-11/P` 原件链并触发 BJ 重签，值 101.8 与来源不变；
- v1（2026-09）、v2（2026-10）、v3（2026-11 截止 12-02）已签发版本各自封存，历史签认按各自版本与读取口径对账，不被本期事件改写。

## 2. 现行月表（v4 全量，可查回发生号）

完整机器表：`monthly_table.csv` / `monthly_table.json`；SDMX-CSV 导出：`sdmx/current_monthly.sdmx.csv`。

| 月份 | 数据集 | 地区 | 指标 | 显示 | 值态 | 生效来源 | 发生号 | 归属状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-07 | DF-A |  | Q | CONFLICT | CONFLICT | CONFLICT:OCC-HCC-C1 | OCC-HCC-C1 | INFEASIBLE_NO_CONSISTENT_SCHEME |
| 2026-07 | DF-A |  | Q | CONFLICT | CONFLICT | CONFLICT:OCC-HCC-C2 | OCC-HCC-C2 | INFEASIBLE_NO_CONSISTENT_SCHEME |
| 2026-08 | DF-A | BJ 北京 | Q | 101.0 | VALUE | 观测原填:OCC-HCB-01\|OCC-HCB-02 | OCC-HCB-01\|OCC-HCB-02 | MULTIPLE_CONSISTENT_SCHEMES |
| 2026-08 | DF-A | SH 上海 | Q | 101.0 | VALUE | 观测原填:OCC-HCB-01\|OCC-HCB-02 | OCC-HCB-01\|OCC-HCB-02 | MULTIPLE_CONSISTENT_SCHEMES |
| 2026-09 | DF-A | BJ 北京 | P | NA | EXPLICIT_NULL | 观测原填:OCC-HCA-H5 | OCC-HCA-H5 | RESOLVED_UNIQUE_SCHEME |
| 2026-09 | DF-A | BJ 北京 | Q | 98.2 | VALUE | 观测原填:OCC-HCA-H4 | OCC-HCA-H4 | RESOLVED_UNIQUE_SCHEME |
| 2026-09 | DF-A | CD 成都 | P | 101.7 | VALUE | 观测原填:OCC-202609-CD-P-01 | OCC-202609-CD-P-01 | RESOLVED |
| 2026-09 | DF-A | CD 成都 | Q | 96.5 | VALUE | 观测原填:OCC-HCA-H3 | OCC-HCA-H3 | RESOLVED_UNIQUE_SCHEME |
| 2026-09 | DF-A | GZ 广州 | P | 104.0 | VALUE | 观测原填:OCC-HCA-H2 | OCC-HCA-H2 | RESOLVED_UNIQUE_SCHEME |
| 2026-09 | DF-A | GZ 广州 | Q | 99.6 | VALUE | 观测原填:OCC-202609-GZ-Q-01 | OCC-202609-GZ-Q-01 | RESOLVED |
| 2026-09 | DF-A | SH 上海 | P | 100.0 | VALUE | 观测原填:OCC-HCA-H1 | OCC-HCA-H1 | RESOLVED_UNIQUE_SCHEME |
| 2026-09 | DF-A | SH 上海 | Q | 97.8 | VALUE | 观测原填:OCC-HCA-H6 | OCC-HCA-H6 | RESOLVED_UNIQUE_SCHEME |
| 2026-10 | DF-A | BJ 北京 | P | 101.1 | VALUE | 观测原填:OCC-A-202610-BJ-P-01 | OCC-A-202610-BJ-P-01 | RESOLVED |
| 2026-10 | DF-A | BJ 北京 | Q | 99.3 | VALUE | 观测原填:OCC-A-202610-BJ-Q-01 | OCC-A-202610-BJ-Q-01 | RESOLVED |
| 2026-10 | DF-A | CD 成都 | P | 101.9 | VALUE | 观测原填:OCC-A-202610-CD-P-01 | OCC-A-202610-CD-P-01 | RESOLVED |
| 2026-10 | DF-A | CD 成都 | Q | 99.1 | VALUE | 观测原填:OCC-A-202610-CD-Q-01 | OCC-A-202610-CD-Q-01 | RESOLVED |
| 2026-10 | DF-A | GZ 广州 | P | 103.6 | VALUE | 观测原填:OCC-A-202610-GZ-P-01 | OCC-A-202610-GZ-P-01 | RESOLVED |
| 2026-10 | DF-A | GZ 广州 | Q | 95.0 | VALUE | 观测原填:OCC-A-202610-GZ-Q-01 | OCC-A-202610-GZ-Q-01 | RESOLVED |
| 2026-10 | DF-A | SH 上海 | P | 102.5 | VALUE | 观测原填:OCC-A-202610-SH-P-01 | OCC-A-202610-SH-P-01 | RESOLVED |
| 2026-10 | DF-A | SH 上海 | Q | 100.8 | VALUE | 观测原填:OCC-A-202610-SH-Q-01 | OCC-A-202610-SH-Q-01 | RESOLVED |
| 2026-11 | DF-A | BJ 北京 | P | 101.8 | VALUE | 观测原填:OCC-A-202611-BJ-P-01 | OCC-A-202611-BJ-P-01 | RESOLVED |
| 2026-11 | DF-A | BJ 北京 | Q | 99.7 | VALUE | 观测原填:OCC-A-202611-BJ-Q-01 | OCC-A-202611-BJ-Q-01 | RESOLVED |
| 2026-11 | DF-A | CD 成都 | P | 100.6 | VALUE | 站点默认:DEF-A-CD-P-11 |  | RESOLVED |
| 2026-11 | DF-A | CD 成都 | Q | 98.0 | VALUE | 获准组:DF-A:GRP-NARROW-01 |  | RESOLVED |
| 2026-11 | DF-A | GZ 广州 | P | 104.2 | VALUE | 观测原填:OCC-A-202611-GZ-P-01 | OCC-A-202611-GZ-P-01 | RESOLVED |
| 2026-11 | DF-A | GZ 广州 | Q | 98.0 | VALUE | 获准组:DF-A:GRP-NARROW-01 |  | RESOLVED |
| 2026-11 | DF-A | SH 上海 | P | 103.9 | VALUE | 观测原填:OCC-A-202611-SH-P-01 | OCC-A-202611-SH-P-01 | RESOLVED |
| 2026-11 | DF-A | SH 上海 | Q | 102.2 | VALUE | 观测原填:OCC-A-202611-SH-Q-02 | OCC-A-202611-SH-Q-02 | RESOLVED |
| 2026-11 | DF-B | BJ 北京 | P | 88.1 | VALUE | 观测原填:OCC-B-202611-BJ-P-01 | OCC-B-202611-BJ-P-01 | RESOLVED |
| 2026-11 | DF-B | GZ 广州 | P | 77.7 | VALUE | 获准组:DF-B:GRP-NARROW-01 |  | RESOLVED |
| 2026-11 | DF-B | SH 上海 | P | 89.4 | VALUE | 观测原填:OCC-B-202611-SH-P-01 | OCC-B-202611-SH-P-01 | RESOLVED |


## 3. 原件数与来源登记

各区签出原件数与各方案分配核对见 `document_counts.csv`；每件原件/发生号的归属链见 `original_documents.csv`；每格唯一生效来源、批准号、证据回单与未生效竞争来源见 `source_register.csv`。

**原件数核对（按方案基）：**

- `HC-A-2026-09`
| 方案基 | 地区 | 签出原件数 | 分配数 | 核对 |
| --- | --- | --- | --- | --- |
| HC-A-2026-09-S3 | BJ 北京 | 2 | 2 | MATCH |
| HC-A-2026-09-S3 | CD 成都 | 1 | 1 | MATCH |
| HC-A-2026-09-S3 | GZ 广州 | 1 | 1 | MATCH |
| HC-A-2026-09-S3 | SH 上海 | 2 | 2 | MATCH |
| HC-A-2026-09-S1 | BJ 北京 | 2 | 2 | MATCH |
| HC-A-2026-09-S1 | CD 成都 | 1 | 1 | MATCH |
| HC-A-2026-09-S1 | GZ 广州 | 1 | 1 | MATCH |
| HC-A-2026-09-S1 | SH 上海 | 2 | 2 | MATCH |
| HC-A-2026-09-S2 | BJ 北京 | 2 | 2 | MATCH |
| HC-A-2026-09-S2 | CD 成都 | 1 | 1 | MATCH |
| HC-A-2026-09-S2 | GZ 广州 | 1 | 1 | MATCH |
| HC-A-2026-09-S2 | SH 上海 | 2 | 2 | MATCH |
| HC-A-2026-09-S4 | BJ 北京 | 2 | 2 | MATCH |
| HC-A-2026-09-S4 | CD 成都 | 1 | 1 | MATCH |
| HC-A-2026-09-S4 | GZ 广州 | 1 | 1 | MATCH |
| HC-A-2026-09-S4 | SH 上海 | 2 | 2 | MATCH |

- `HC-B-2026-08`
| 方案基 | 地区 | 签出原件数 | 分配数 | 核对 |
| --- | --- | --- | --- | --- |
| HC-B-2026-08-S1 | BJ 北京 | 1 | 1 | MATCH |
| HC-B-2026-08-S1 | SH 上海 | 1 | 1 | MATCH |
| HC-B-2026-08-S2 | BJ 北京 | 1 | 1 | MATCH |
| HC-B-2026-08-S2 | SH 上海 | 1 | 1 | MATCH |

- `HC-C-2026-07`
| 方案基 | 地区 | 签出原件数 | 分配数 | 核对 |
| --- | --- | --- | --- | --- |
| HC-C-2026-07-S1 | CD 成都 | 0 | 0 | MATCH |
| HC-C-2026-07-S1 | GZ 广州 | 2 | 2 | MATCH |


当前 v4 中真正使用默认说明（站点默认+获准组）的 `DF-A/2026-11` 格数为 3，受回单 `RCP-CAP-11` 上限 ≤4 约束，核对通过（见 `receipt_audit.csv`）。

## 4. 回单稽核与冲突清单

全部 16 张回单的逐项核对见 `receipt_audit.csv`；其中 4 张冲突回单如下（`conflicting_receipts.csv`）：

| 回单 | 月份/地区/指标 | 回单值 | 声称来源 | 冲突类别 | 原因 |
| --- | --- | --- | --- | --- | --- |
| RCP-C1 | 2026-07/CD /Q | 50.0 | OBSERVATION:OCC-HCC-C1 | ATTRIBUTION_INFEASIBLE_OR_DUPLICATE | TARGET_CELL_MISSING |
| RCP-C2 | 2026-07/GZ /Q | 51.0 | OBSERVATION:OCC-HCC-C2 | ATTRIBUTION_INFEASIBLE_OR_DUPLICATE | TARGET_CELL_MISSING |
| RCP-10-SH-P-DEF | 2026-10/SH /P | 102.5 | SITE_DEFAULT:DEF-A-SH-P-10 | SOURCE_PROOF_SUPERSEDED_BY_OBSERVATION | source_proof_default |
| RCP-XD-01 | 2026-11/GZ /Q | 77.7 | APPROVED_GROUP:GRP-NARROW-01 | CROSS_DATASET_SAME_NAME_GROUP | displayed_value |


## 5. 已发版本分别重开

| 版本 | 发布时间 | 覆盖月份 | 生成口径 | 包完整性 |
| --- | --- | --- | --- | --- |
| v1 | 2026-10-08T12:00:00+08:00 | 2026-09 | legacy | OK |
| v2 | 2026-11-06T10:00:00+08:00 | 2026-10 | legacy | OK |
| v3 | 2026-12-02T18:00:00+08:00 | 2026-11 | legacy | OK |
| v4 | 2026-12-11T18:00:00+08:00 | 2026-07, 2026-08, 2026-09, 2026-10, 2026-11 | corrected-recon | OK |


每个版本目录 `versions/v<N>/` 含 `as_issued.csv`（当时发布）、`reconstructed_pinned.csv`（按截止点与归属钉选重放）、`audit_corrected.csv`（现行纠正）、`reopen_diff_pinned.csv`、`audit_diff.csv` 与带 SHA-256 的 `manifest.json`、`REOPEN.md`。

各地区逐版签认与事件影响范围的对账见 `signoff_reconciliation.csv`：v1/v2/v3 的历史签认钉在各自版本与读取口径上，v4 只把晚交/撤回/补证实际触及的发生格计入重签范围。

## 6. 如何重开与查询

```bash
# 重新生成全部交付物（确定性）
.venv/bin/python -m monthly_recon build --case scenario_62480 --out deliverables

# 重开任一已发版本（打印当时发布表）
.venv/bin/python -m monthly_recon reopen --case scenario_62480 --version v2

# 列出某交接批的全部共同成立归属方案
.venv/bin/python -m monthly_recon solutions --case scenario_62480 --handover HC-B-2026-08

# 分别查询两套方案的实际差别
.venv/bin/python -m monthly_recon diff --case scenario_62480 --handover HC-B-2026-08 --a HC-B-2026-08-S1 --b HC-B-2026-08-S2

# 校验 SDMX-CSV 原料与引擎自检
.venv/bin/python -m monthly_recon check --case scenario_62480
```

SDMX 原料解析：`16` 行；与台账重叠发生号 16 个；用仓库内 `sdmx` 库写出的 SDMX-CSV 2.0 原生件 `sdmx/current_monthly.sdmx-v2_DF-A.csv`、`..._DF-B.csv` 回读 29/29 条观测（roundtrip_ok=True）；带发生号/来源/批准号的可追溯导出见 `sdmx/current_monthly.sdmx.csv`。

## 7. 自检结果

| 检查项 | 结果 | 明细 |
| --- | --- | --- |
| HC-A_unique_winner_assignment | PASS | {"OCC-HCA-H1": "SH", "OCC-HCA-H2": "GZ", "OCC-HCA-H3": "CD", "OCC-HCA-H4": "BJ", "OCC-HCA-H5": "BJ", "OCC-HCA-H6": "SH"} |
| HC-B_two_schemes_value_grid_identical | PASS | consistent=2 |
| HC-C_infeasible_with_conflicting_receipts | PASS | count_feasible=1 |
| SH-P-2026-10_effective_observation | PASS | {'displayed_value': '102.5', 'effective_source_kind': 'OBSERVATION', 'effective_source_ref': 'OCC-A-202610-SH-P-01'} |
| wrong_month_group_reverted_2026-10 | PASS | GZ-Q=95.0 OBS; CD-Q=99.1 OBS |
| v4_november_event_chain | PASS | GZ-Q/CD-Q=GROUP98.0; SH-Q=lateOBS102.2; CD-P=DEFAULT100.6 |
| dataset_B_own_same_name_group | PASS | DF-B GZ-P=77.7 DF-B:GRP-NARROW-01 |
| conflicting_receipts_registered | PASS | XD=CROSS_DATASET_SAME_NAME_GROUP; SWAP=SOURCE_PROOF_SUPERSEDED_BY_OBSERVATION; C1=ATTRIBUTION_INFEASIBLE_OR_DUPLICATE |
| all_published_cells_have_approved_source | PASS | unresolved=0 |


## 8. 交付物地图

- `monthly_table.csv` / `monthly_table.json`：现行 v4 可回溯月表（值、登记空值、生效来源、发生号）
- `source_register.csv`：每格真正生效的原批准来源与证据链
- `document_counts.csv` / `original_documents.csv`：各区签出原件数核对与原件归属链
- `receipt_audit.csv` / `conflicting_receipts.csv`：全部旧回单核对与冲突回单
- `attribution_solutions/`：三个交接批的全量方案枚举与逐项证据评估
- `solution_diffs/`：多方案实际差别（归属变动 + 格级值/来源差异）
- `versions/v1..v4/`：可独立重开的版本包（含哈希清单与签认）
- `signoff_reconciliation.csv`：各地区逐版签认与晚交/撤回/补证重签范围对账
- `legacy_defects.csv`：串源、错月、跨数据集同名组三类旧缺陷与纠正依据
- `sdmx/`：SDMX-CSV 导出、原料一致性与参考库回读记录
- `MANIFEST.json`：全部产物的 SHA-256 索引与汇总
