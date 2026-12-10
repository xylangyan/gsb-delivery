# 重开包 v3 · MONTHLY-A-2026-11-v3

- 标题：2026年11月各地区 SDMX 月报（第 3 版，晚交/撤回/补证前口径，已签发封存）
- 发布时间：2026-12-02T18:00:00+08:00
- 重放截止点：2026-12-02T18:00:00+08:00
- 覆盖月份：2026-11
- 重开命令：`python -m monthly_recon reopen --case scenario_62480 --version v3`

## 包内文件

- `as_issued.csv`：当时实际发布的月表（原样规范化）
- `source_issued.csv`：交接件中的原始发布 CSV（逐字节副本）
- `reconstructed_pinned.csv`：按该版截止点与归属钉选的确定性重放
- `reopen_diff_pinned.csv`：发布表 vs 钉选重放（应一致，证明可真正重开）
- `audit_corrected.csv`：按现行稽核依据纠正后的同期间表
- `audit_diff.csv`：发布表 vs 稽核纠正（串源/错月/归属差异）
- `manifest.json`：版本元数据、签认记录与 SHA-256 完整性清单

## 历史签认

- BJ / 2026-11：北京统计科 于 2026-12-02T15:00:00+08:00 按 CONV-2026-11 签认，状态 SIGNED_THEN_SUPERSEDED_BY_V4
- SH / 2026-11：上海统计科 于 2026-12-02T15:10:00+08:00 按 CONV-2026-11 签认，状态 SIGNED_THEN_RESIGNED_AFTER_LATE_OCC
- GZ / 2026-11：广州统计科 于 2026-12-02T15:20:00+08:00 按 CONV-2026-11 签认，状态 SIGNED_THEN_RESIGNED_AFTER_GROUP_LATE
- CD / 2026-11：成都统计科 于 2026-12-02T15:30:00+08:00 按 CONV-2026-11 签认，状态 SIGNED_THEN_RESIGNED_AFTER_WITHDRAWAL

> 按 2026-12-02 截止点重放：晚交组/晚交观测/撤回/补证均尚未生效
