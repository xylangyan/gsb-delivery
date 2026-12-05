# 可重开出件计划 · GSB1109-PERSONAL-60063-short · 场景 `combined`

- 原卷：`volumes/short-orig.bin`（11 字节，sha256 `75b6dfa141cbb4c7…`）
- 新卷：`out/combined/GSB1109-PERSONAL-60063-short-corrected.bin`（15 字节，sha256 `98a447d5ce0c9ae9…`）
- 分段数：3（copy 借原范围 / repack 原生新包 / align-absorb 对齐吸收）
- 检查点 journal：`out/combined/apply-journal.jsonl`；`apply` 可从 journal 断点继续拆卷出件

## 字节链（按新卷目标顺序）

| seq | 类型 | 原范围 src | 新范围 dst | 长度 | 内容/身份 | 校验 |
| ---: | --- | --- | --- | ---: | --- | --- |
| 0 | copy | [0,1) | [0,1) | 1 | 借原字节：root/T0/B | sha256:4bf5122f3445 |
| 1 | repack | 审计[1,5) | [1,9) | 8 | 原生 pack：root/T1[0]/T0[0],root/T1[0]/T0[1],root/T1[0]/T1/a hex=`6162006200000000` | sha256:fa6d39adbe13 |
| 2 | copy | [5,11) | [9,15) | 6 | 借原字节：root/T1[0]/T2/B,root/T3/n,root/T4/a,root/T5/B | sha256:1f14644c4ce9 |

## 索引合记（等步段）

- 本短卷索引逐条登记（见 `new-index.jsonl`，每条含旧偏移 `supersedes_old_offset` 与新实位）。
- 长卷等步段（数百万出现）走 `frame-runs` 模式：同一实际位移范围合记为 `step-run` 段记录（base/step/count），仅被改帧出单点记录；证据见 `case_60063/long-demo/long-demo-summary.json` 与 `test_catalog_correct.py`。
