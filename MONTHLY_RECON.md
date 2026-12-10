# 月报 SDMX 来源稽核与归属重开系统（GSB1109-PERSONAL-62480）

本目录在 `khaeru/sdmx` 仓库快照上新增了一个**自包含、确定性、可重开**的月报稽核引擎 `monthly_recon/`，
并附带一个完整覆盖任务叙述中全部情形的案件包 `scenario_62480/`；运行后在 `deliverables/GSB1109-PERSONAL-62480/`
产出可核对的月表、原件数、来源登记、冲突回单、多方案差别与逐版重开包。

核心原则：**每个月表格都能查回观测发生号与原件；每格只有一个真正生效的原批准来源；
同名组按 `(数据集, 组)` 隔离；归属方案穷举求解、全部共同成立的结果都保留并可分别 diff；
已发版本各自封存可重开，晚交/撤回/补证只影响应重新签的真实发生。**

## 一键运行

```bash
# 用仓库自带虚拟环境（已装 sdmx / pandas / pytest）
.venv/bin/python -m monthly_recon build --case scenario_62480 --out deliverables
.venv/bin/python -m monthly_recon check --case scenario_62480
.venv/bin/python -m monthly_recon solutions --case scenario_62480
.venv/bin/python -m monthly_recon reopen --case scenario_62480 --version v2
.venv/bin/python -m monthly_recon diff --case scenario_62480 \
    --handover HC-B-2026-08 --a HC-B-2026-08-S1 --b HC-B-2026-08-S2
.venv/bin/python -m monthly_recon sdmx-ingest --case scenario_62480

# 引擎自测（绕过仓库根 conftest 中需要上游测试数据的 sdmx.testing 插件）
.venv/bin/python -m pytest monthly_recon/tests -o addopts="" \
    -p no:rerunfailures --confcutdir=monthly_recon -q
```

最新一次构建：31 行月表、9/9 一致性自检通过、4 张冲突回单、2 对方案差别、SDMX-CSV 2.0 原生导出经仓库内 `sdmx` 库回读 29/29。

## 需求 → 实现/产物 对照

| 任务要求 | 实现位置 | 交付物 |
| --- | --- | --- |
| 月报收各地区每月 SDMX 观测，可查回观测发生号 | `monthly_recon/sdmx_io.py`、`bundle.py`、`provenance.py` | `monthly_table.csv`（`occurrence_ids`/`original_doc_ids`）、`sdmx/current_monthly.sdmx.csv`、`sdmx/current_monthly.sdmx-v2_DF-*.csv`（sdmx 库回读通过） |
| 显示值、明确登记的空值逐格可核对 | `provenance.resolve_cell`（`EXPLICIT_NULL`/`NA`/`null_reason`，空值不被默认回填） | `monthly_table.csv` 的 `displayed_text/value_kind/null_reason` |
| 每格真正生效的原批准来源 | 来源优先级：有效观测 > 同数据集获准组 > 站点默认；竞争来源留痕 | `source_register.csv`（`effective_source_*`、`approved_source_id`、`evidence_receipt_ids`、`competing_sources`） |
| 同月同读数两条来源（观测原填 vs 站点默认）串源 | `scenario_62480/issued/legacy_duplicate_rows_2026-10_SH-P.csv`；版本 diff | `versions/v2/audit_diff.csv`（值同 102.5、来源 `SITE_DEFAULT`→`OBSERVATION`）、`conflicting_receipts.csv`（RCP-10-SH-P-DEF）、`legacy_defects.csv` |
| 晚交窄组说明覆盖错月份 | 组 `valid_months` 硬门槛 + 事件作用域；`issued/legacy_interim_wrong_month.csv` | `legacy_defects.csv`（GZ-Q/CD-Q 2026-10 恢复 95.0/99.1）、v3→v4 `audit_diff.csv` |
| 同名组不能从另一套数据集搬来 | 组键 `(dataset_id, group_id)`；DF-A/DF-B 同名同 id 组读数 98.0 vs 77.7 | 冲突回单 `RCP-XD-01=CROSS_DATASET_SAME_NAME_GROUP`；检查 `dataset_B_own_same_name_group` |
| 缺原地区归属：候选地区、各区签出原件数、当时读取口径 | `handover.json`（3 个交接批、候选表、`region_doc_counts`、每批 `convention_id`） | `document_counts.csv`、`original_documents.csv`、`attribution_solutions/*.json` |
| 旧回单证明来自观测/获准组/默认，并限定月度默认说明格数 | `solver.evaluate_receipt_on_cell`、`_evaluate_limit` | `receipt_audit.csv`（16 张回单逐项）、`conflicting_receipts.csv`；RCP-A4/B3/CAP-11 上限约束 |
| 两套归属同值但只有一套符合签下来源 | HC-A：64 分配→4 满足原件数→回单后唯一 `HC-A-2026-09-S3`；旧 v1 钉选 S1 被 RCP-A2/A3 否决 | `attribution_solutions/HC-A-2026-09.json`（逐方案收据矩阵）、`solution_diffs/HC-A-*` |
| 来源与原件数凑不齐 | HC-C：计数强制双归 GZ，CD/GZ 回单冲突，0 套一致 | `attribution_solutions/HC-C-2026-07.json`、月表 `INFEASIBLE_NO_CONSISTENT_SCHEME` 冲突行、冲突回单 RCP-C1/C2 |
| 多套共同成立时分别查实际差别 | `solver.diff_schemes` + CLI `diff` | HC-B 两套方案（BJ/SH 交换 101.0）：`solution_diffs/HC-B-*__assignment_diff.csv`、`*__cell_diff.csv`、`solution_diffs.md` |
| 交能真正重开的月表 + 原件数 + 来源 + 冲突回单 | `pipeline.build_deliverables`、`versions.build_version_package/verify_package` | 根目录各 CSV/JSON/`REPORT.md`；`versions/v1..v4/`（`as_issued.csv`、钉选重放、纠正件、两类 diff、SHA-256 `manifest.json`） |
| 晚交/撤回/补证只影响应重签真实发生 | `events.jsonl`（`affected_cells`/`resign_regions`）+ 截止点重放 | v3→v4 仅 3 格值变化；`signoff_reconciliation.csv`；v4 清单 |
| 当前导出反映最新有效依据 | as-of=`2026-12-11T18:00+08:00`，v4 为 current | `monthly_table.*` 即 v4；`MANIFEST.json`（全产物哈希）、`versions/version_index.json` |
| 已发几版分别重开；历史签认/未涉及地区按各自版本对账 | 每版独立截止点、归属钉选、签认与口径 | `versions/v1..v3/REOPEN.md` + `reopen` CLI；`signoff_reconciliation.csv` |

## 案件的确定答案（引擎实算）

- **HC-A-2026-09 唯一一致归属**：H1→SH(100.0)、H2→GZ(104.0)、H3→CD(96.5)、H4→BJ(98.2)、H5→BJ(NA 空值)、H6→SH(97.8)；
  各区分配数 BJ=2/SH=2/GZ=1/CD=1，与交接单签出原件数完全相符；v1 旧钉选（BJ-P=100、GZ-P=NA）被 GZ 回单 RCP-A2 与 BJ 空值回单 RCP-A3 推翻。
- **HC-B-2026-08 两套共同成立**：S1（B1→BJ、B2→SH）与 S2（交换）；BJ-Q/SH-Q 显示值均为 101.0，值网格无差别，
  实际差别是两件原件 `DOC-HCB-01/02` 与地区的对应关系，diff 文件可逐行查询。
- **HC-C-2026-07 无解**：原件数 `{GZ:2, CD:0}` 与回单 RCP-C1（CD，50.0，C1）、RCP-C2（GZ，51.0，C2）不可同时满足，
  按冲突显式交付，不强行出数。
- **v3→v4 仅三格变化**：`SH/2026-11/Q` 100.0 默认→102.2 晚交观测；`GZ/2026-11/Q` 97.0 默认→98.0 A 套获准组；
  `CD/2026-11/Q` 99.5 撤回观测→98.0 同组接续；`BJ/2026-11/P` 101.8 仅补证重签、值与来源不变。

## 代码结构

- `monthly_recon/bundle.py`：案件包加载（JSON/JSONL/CSV）、索引、截止点生效过滤。
- `monthly_recon/provenance.py`：单元格唯一生效来源解析、口径归一化、空值语义。
- `monthly_recon/solver.py`：归属方案全枚举、原件数核对、回单/默认上限评估、方案 diff。
- `monthly_recon/table.py`：现行月表、来源登记、原件数/原件链、回单审计。
- `monthly_recon/versions.py`：版本包构建、钉选重放、发布/纠正 diff、哈希校验。
- `monthly_recon/sdmx_io.py`：SDMX-CSV 原料解析、可追溯导出、用仓库 `sdmx` 库生成并回读 SDMX-CSV 2.0。
- `monthly_recon/pipeline.py`：端到端构建、自检、中文 `REPORT.md`、`MANIFEST.json`。
- `monthly_recon/cli.py` / `__main__.py`：`build|reopen|solutions|diff|check|sdmx-ingest`。
- `monthly_recon/tests/test_engine.py`：15 个测试覆盖求解、优先级、空值、跨集隔离、事件重放、版本重开、SDMX 回读与 CLI。

## 输入包格式（可替换为真实交接包）

`build --case <dir>` 读取的目录约定：

- `case.json`：案件元数据、读取口径 `conventions`、数据集/地区/指标字典。
- `occurrences.jsonl`：每行一个观测发生（`occ_id, dataset_id, period, region(可空), series, value(可空),
  null_reason, doc_id, available_at, status, convention_id`）。
- `groups.json`：获准组（`group_id + dataset_id` 唯一、`name`、`valid_months`、`selector{regions,series}`、`rule`、批准号）。
- `default_rules.json`：站点默认台账规则。
- `handover.json`：交接批（缺归属发生号、`candidates`、`region_doc_counts`、`convention_id`、旧钉选）。
- `receipts.jsonl`：旧回单（显示值/空值、`proves` 来源证据、`default_limit` 格数约束）。
- `events.jsonl`：晚交/撤回/补证/发布事件及影响格与重签地区。
- `publications.json`：已发版本（截止点、`issued_table_file`、归属钉选、逐区签认）。
- `issued/*.csv`：各版当时发布表、重复来源行、错误中间导出等历史原件。
- `legacy_defects.json`、`raw/*.sdmx.csv`：旧缺陷登记与 SDMX 原始观测 feed。

引擎只依赖 Python 标准库完成核心求解与报告；`sdmx`/`pandas` 仅用于可选的 SDMX 原生格式互操作（已在 `.venv` 验证）。
