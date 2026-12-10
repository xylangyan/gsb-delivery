# 重开包 v4 · MONTHLY-A-2026-11-v4

- 标题：2026年11月各地区 SDMX 月报（第 4 版，稽核重开后现行有效依据）
- 发布时间：2026-12-11T18:00:00+08:00
- 重放截止点：2026-12-11T18:00:00+08:00
- 覆盖月份：2026-07, 2026-08, 2026-09, 2026-10, 2026-11
- 重开命令：`python -m monthly_recon reopen --case scenario_62480 --version v4`

## 包内文件

- `current_table.csv`：v4 现行有效月表（由引擎按最新依据确定性生成）
- `manifest.json`：版本元数据、签认记录与 SHA-256 完整性清单

## 历史签认

- BJ / 2026-11：北京统计科 于 2026-12-11T17:00:00+08:00 按 CONV-2026-11 签认，状态 RESIGNED_AFTER_SUPPLEMENT
- SH / 2026-11：上海统计科 于 2026-12-11T17:05:00+08:00 按 CONV-2026-11 签认，状态 RESIGNED_AFTER_LATE_OCC
- GZ / 2026-11：广州统计科 于 2026-12-11T17:10:00+08:00 按 CONV-2026-11 签认，状态 RESIGNED_AFTER_GROUP_LATE
- CD / 2026-11：成都统计科 于 2026-12-11T17:15:00+08:00 按 CONV-2026-11 签认，状态 RESIGNED_AFTER_WITHDRAWAL_AND_GROUP

> v4 由 monthly_recon 引擎按最新有效依据确定性生成；当前导出 monthly_table.csv 即 v4 全量月表
