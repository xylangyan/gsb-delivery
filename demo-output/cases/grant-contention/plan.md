# 正式兑现计划 · GSB1109-PERSONAL-62414-grant-contention

- 生成时间：2026-12-10T08:00:00Z
- 计划状态：`ready_with_conflicts`
- 最多完整预约兑现：**1/2**
- 冲突登记：1 条（batch_permission_contention×1）

## 兑现明细

| 预约 | 馆 | 书版 | 方式 | 票 | 批签 | 选定来源 | 号码 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| RES-GA | LIB-G1 | ED-GA | single | T-GA | BG-WHOLE | SRC-GA | 7-100-00001-7(ISBN10) |

## 未兑现预约

| 预约 | 书版 | 原因码 | 原因 |
| --- | --- | --- | --- |
| RES-GB | ED-GB | `contention_maximum_plan` | 关联票 T-GB 在实际相冲中让位于最大完整预约方案：联合计划中在冲突 CF-GRANT-001 里让位于最大完整预约方案，票整体延后 |

## 票结果（按票原子）

| 票 | 批签 | 状态 | 兑现条目 | 说明 |
| --- | --- | --- | --- | --- |
| T-GA | BG-WHOLE | `committed` | R-GA | - |
| T-GB | BG-WHOLE | `deferred_conflict` | - | 联合计划中在冲突 CF-GRANT-001 里让位于最大完整预约方案，票整体延后 |

## 实际相冲登记

### CF-GRANT-001 `batch_permission_contention` 资源 `BG-WHOLE`

- 处置：`committed_winner_recorded`；胜出票：`T-GA`；让位票：['T-GB']；各方单独可办：True
- 事实：批签 BG-WHOLE 是单一整批许可（exclusive_whole_batch），同时被 2 张票 ['T-GA', 'T-GB'] 启用；各票单独使用均可办，联合启用争用同一份整批许可，登记为实际相冲。
  - 方：ticket=`T-GA` regs=['R-GA'] sources=['SRC-GA'] editions=['ED-GA'] numbers=['7-100-00001-7'] cabinets=['CAB-OLD'] solo=True
  - 方：ticket=`T-GB` regs=['R-GB'] sources=['SRC-GB'] editions=['ED-GB'] numbers=['7-5000-0007-3'] cabinets=['CAB-OLD'] solo=True

