# 重开包 v1 · MONTHLY-A-2026-09-v1

- 标题：2026年9月各地区 SDMX 月报（第 1 版，已签发封存）
- 发布时间：2026-10-08T12:00:00+08:00
- 重放截止点：2026-10-08T12:00:00+08:00
- 覆盖月份：2026-09
- 重开命令：`python -m monthly_recon reopen --case scenario_62480 --version v1`

## 包内文件

- `as_issued.csv`：当时实际发布的月表（原样规范化）
- `source_issued.csv`：交接件中的原始发布 CSV（逐字节副本）
- `reconstructed_pinned.csv`：按该版截止点与归属钉选的确定性重放
- `reopen_diff_pinned.csv`：发布表 vs 钉选重放（应一致，证明可真正重开）
- `audit_corrected.csv`：按现行稽核依据纠正后的同期间表
- `audit_diff.csv`：发布表 vs 稽核纠正（串源/错月/归属差异）
- `manifest.json`：版本元数据、签认记录与 SHA-256 完整性清单

## 历史签认

- BJ / 2026-09：北京统计科 于 2026-10-08T09:30:00+08:00 按 CONV-2026-09 签认，状态 SIGNED_HISTORICAL
- SH / 2026-09：上海统计科 于 2026-10-08T09:40:00+08:00 按 CONV-2026-09 签认，状态 SIGNED_HISTORICAL
- GZ / 2026-09：广州统计科 于 2026-10-08T09:50:00+08:00 按 CONV-2026-09 签认，状态 SIGNED_HISTORICAL
- CD / 2026-09：成都统计科 于 2026-10-08T10:00:00+08:00 按 CONV-2026-09 签认，状态 SIGNED_HISTORICAL

> 重开时读取 issued/v1_2026-09.csv 与本清单；新引擎按同一归属钉选重建 corrected 视图并给出逐格差异
