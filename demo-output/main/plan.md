# 正式兑现计划 · GSB1109-PERSONAL-62414-main

- 生成时间：2026-12-10T08:00:00Z
- 计划状态：`ready_with_conflicts`
- 最多完整预约兑现：**2/4**
- 冲突登记：1 条（edition_conflict×1）

## 兑现明细

| 预约 | 馆 | 书版 | 方式 | 票 | 批签 | 选定来源 | 号码 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| RES-979 | LIB-NORTH | ED-979-ONLY | single | T-979 | BG-QW | SRC-979 | 9791234567896(ISBN13-979) |
| RES-QW-CO | LIB-CENTRAL | ED-QW-STD | coissue | T-QW-CO | BG-QW | SRC-QW | 7-111-40000-3(ISBN10), 978-7-111-40000-4(ISBN13-978) |

## 未兑现预约

| 预约 | 书版 | 原因码 | 原因 |
| --- | --- | --- | --- |
| RES-JIA | ED-JIA | `ticket_blocked_not_claimable` | 关联票 T-TRAP-A 清单含不可领条目，按票整体阻断：R-TRAP-OLD: edition_conflict |
| RES-YI | ED-YI | `ticket_blocked_not_claimable` | 关联票 T-TRAP-B 清单含不可领条目，按票整体阻断：R-TRAP-NEW: edition_conflict |

## 票结果（按票原子）

| 票 | 批签 | 状态 | 兑现条目 | 说明 |
| --- | --- | --- | --- | --- |
| T-TRAP-A | BG-TRAP-A | `blocked_not_claimable` | - | 清单含不可领条目，按票整体阻断；R-TRAP-OLD: edition_conflict |
| T-TRAP-B | BG-TRAP-B | `blocked_not_claimable` | - | 清单含不可领条目，按票整体阻断；R-TRAP-NEW: edition_conflict |
| T-QW-CO | BG-QW | `committed` | R-QW-NEW, R-QW-OLD | - |
| T-979 | BG-QW | `committed` | R-979 | - |

## 实际相冲登记

### CF-EDITION-001 `edition_conflict` 资源 `9781857982183`

- 处置：`blocked_in_lists`；胜出票：`None`；让位票：[]；各方单独可办：None
- 事实：合法号类 9781857982183（ISBN-10 与其 978-13 互转等价）被 2 个稳定书版登记：['ED-JIA', 'ED-YI']；出版者字面相同（['青梧出版传媒有限公司']）不构成同一书版证据。该号类下全部条目标记书版冲突，不进入共同合法名单。
  - 方：ticket=`T-TRAP-A` regs=['R-TRAP-OLD'] sources=['SRC-A'] editions=['ED-JIA'] numbers=['1-85798-218-5'] cabinets=['CAB-OLD'] solo=None
  - 方：ticket=`T-TRAP-B` regs=['R-TRAP-NEW'] sources=['SRC-B'] editions=['ED-YI'] numbers=['978-1-85798-218-3'] cabinets=['CAB-NEW'] solo=None

