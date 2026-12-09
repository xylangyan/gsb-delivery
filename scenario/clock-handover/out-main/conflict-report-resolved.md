# 保号冲突报告

计划状态：`ready`；接收树：`/Users/guo/Documents/GSB/1109/batches/personal-116-20261210/control/questions/GSB1109-PERSONAL-62384/workspace/scenario/clock-handover/package-main/receive.dtb`。

## PC-17：phandle 17 保号冲突

两座来自不同 DTB 的真实时钟节点各自持有独立批准票，都要求在接收树保 phandle 17；同一接收树内 phandle 必须唯一，两个不同提供者不能借同一个号。

冲突显示两份真实工单与原时钟来处：

| 侧 | 批准票 | 工单 | 源 DTB | 真实时钟源节点路径 | 源 phandle | 参数单元数 | 批准要求编号 | 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| DTB-A:/soc/clock-a@3000 | `TICKET-A` (clock-approval-board) | `WO-A` | `sources/source-a.dtb` | `/soc/clock-a@3000` | 17 | 1 | 保 17，允许 [17] | 已由补签裁决 |
| DTB-B:/other/clock-b@2000 | `TICKET-B` (clock-approval-board) | `WO-B` | `sources/source-b.dtb` | `/other/clock-b@2000` | 17 | 2 | 保 17，允许 [17] | 已由补签裁决 |

### 各工单实际引用条目

- 工单 `WO-A` / 源提供者 `/soc/clock-a@3000`（sources/source-a.dtb）：

  | 条目 | 引用设备节点 | 属性 | 引用单元位置(0基) | 参数单元数 | 参数原值 |
  | --- | --- | --- | --- | --- | --- |
  | `WO-A-000` | `/soc/dev-a1@1000` | `clocks` | 0 | 1 | [3] |
  | `WO-A-001` | `/soc/dev-a2@1100` | `clocks` | 0 | 1 | [4] |
  | `WO-A-002` | `/soc/dev-a3@1200` | `clocks` | 0 | 1 | [5] |
  | `WO-A-003` | `/soc/dev-a3@1200` | `clocks` | 2 | 1 | [6] |

  批准票 `TICKET-A` 授权位置：['WO-A-000', 'WO-A-001', 'WO-A-002', 'WO-A-003']

- 工单 `WO-B` / 源提供者 `/other/clock-b@2000`（sources/source-b.dtb）：

  | 条目 | 引用设备节点 | 属性 | 引用单元位置(0基) | 参数单元数 | 参数原值 |
  | --- | --- | --- | --- | --- | --- |
  | `WO-B-000` | `/other/dev-b@200` | `clocks` | 0 | 2 | [1, 2] |

  批准票 `TICKET-B` 授权位置：['WO-B-000']

### 补签裁决结果

- `DTB-A:/soc/clock-a@3000` → 接收 phandle `17`（preserved；补签 []）
- `DTB-B:/other/clock-b@2000` → 接收 phandle `18`（approved_fallback；补签 ['CS-B-1']）

