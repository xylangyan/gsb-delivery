# 多套共同成立归属的实际差别

### HC-A-2026-09：HC-A-2026-09-S3 ↔ HC-A-2026-09-S1（winner_vs_legacy）

- 归属变动发生号：3；格级差别：3；显示值网格完全相同：False
- 明细：`solution_diffs/HC-A-2026-09__HC-A-2026-09-S3-vs-LEGACY_PIN.json` 及同目录 `*__assignment_diff.csv` / `*__cell_diff.csv`

| 发生号 | 原件号 | 指标 | 读数 | 方案A地区 | 方案B地区 |
| --- | --- | --- | --- | --- | --- |
| OCC-HCA-H1 | DOC-HCA-07 | P | 100.0 | SH 上海 | BJ 北京 |
| OCC-HCA-H2 | DOC-HCA-08 | P | 104.0 | GZ 广州 | SH 上海 |
| OCC-HCA-H5 | DOC-HCA-11 | P |  | BJ 北京 | GZ 广州 |

| 格 | A 值/来源 | B 值/来源 | 值变 | 来源变 |
| --- | --- | --- | --- | --- |
| 2026-09/BJ/P | NA OBSERVATION:OCC-HCA-H5 | 100.0 OBSERVATION:OCC-HCA-H1 | True | True |
| 2026-09/GZ/P | 104.0 OBSERVATION:OCC-HCA-H2 | NA OBSERVATION:OCC-HCA-H5 | True | True |
| 2026-09/SH/P | 100.0 OBSERVATION:OCC-HCA-H1 | 104.0 OBSERVATION:OCC-HCA-H2 | True | True |


### HC-B-2026-08：HC-B-2026-08-S1 ↔ HC-B-2026-08-S2（jointly_consistent）

- 归属变动发生号：2；格级差别：2；显示值网格完全相同：True
- 明细：`solution_diffs/HC-B-2026-08__HC-B-2026-08-S1-vs-HC-B-2026-08-S2.json` 及同目录 `*__assignment_diff.csv` / `*__cell_diff.csv`

| 发生号 | 原件号 | 指标 | 读数 | 方案A地区 | 方案B地区 |
| --- | --- | --- | --- | --- | --- |
| OCC-HCB-01 | DOC-HCB-01 | Q | 101.0 | BJ 北京 | SH 上海 |
| OCC-HCB-02 | DOC-HCB-02 | Q | 101.0 | SH 上海 | BJ 北京 |

| 格 | A 值/来源 | B 值/来源 | 值变 | 来源变 |
| --- | --- | --- | --- | --- |
| 2026-08/BJ/Q | 101.0 OBSERVATION:OCC-HCB-01 | 101.0 OBSERVATION:OCC-HCB-02 | False | True |
| 2026-08/SH/Q | 101.0 OBSERVATION:OCC-HCB-02 | 101.0 OBSERVATION:OCC-HCB-01 | False | True |
