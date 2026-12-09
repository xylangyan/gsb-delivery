# 正式兑现计划 · GSB1109-PERSONAL-62414-number-contention

- 生成时间：2026-12-10T08:00:00Z
- 计划状态：`ready_with_conflicts`
- 最多完整预约兑现：**1/2**
- 冲突登记：1 条（number_contention×1）

## 兑现明细

| 预约 | 馆 | 书版 | 方式 | 票 | 批签 | 选定来源 | 号码 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| RES-NC-CO | LIB-NC1 | ED-NC | coissue | T-NC-CO | BG-NC-CO | SRC-NC-CO | 7-302-12345-4(ISBN10), 978-7-302-12345-3(ISBN13-978) |

## 未兑现预约

| 预约 | 书版 | 原因码 | 原因 |
| --- | --- | --- | --- |
| RES-NC-SOLO | ED-NC | `contention_maximum_plan` | 关联票 T-NC-SOLO 在实际相冲中让位于最大完整预约方案：联合计划中在冲突 CF-NUMBER-001 里让位于最大完整预约方案，票整体延后 |

## 票结果（按票原子）

| 票 | 批签 | 状态 | 兑现条目 | 说明 |
| --- | --- | --- | --- | --- |
| T-NC-CO | BG-NC-CO | `committed` | R-NC-CO-N, R-NC-CO-O | - |
| T-NC-SOLO | BG-NC-SOLO | `deferred_conflict` | - | 联合计划中在冲突 CF-NUMBER-001 里让位于最大完整预约方案，票整体延后 |

## 实际相冲登记

### CF-NUMBER-001 `number_contention` 资源 `9787302123453`

- 处置：`committed_winner_recorded`；胜出票：`T-NC-CO`；让位票：['T-NC-SOLO']；各方单独可办：True
- 事实：号类 9787302123453 同时出现在 2 张可办票 ['T-NC-CO', 'T-NC-SOLO'] 的清单中；各票单独办理均可兑现，联合兑现会争用同一合法编号身份，登记为实际相冲。
  - 方：ticket=`T-NC-CO` regs=['R-NC-CO-O', 'R-NC-CO-N'] sources=['SRC-NC-CO'] editions=['ED-NC'] numbers=['7-302-12345-4', '978-7-302-12345-3'] cabinets=['CAB-NEW', 'CAB-OLD'] solo=True
  - 方：ticket=`T-NC-SOLO` regs=['R-NC-DUP'] sources=['SRC-NC-DUP'] editions=['ED-NC'] numbers=['978-7-302-12345-3'] cabinets=['CAB-NEW'] solo=True

