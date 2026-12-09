# 源路径 ↔ 接收路径回查表

| 类型 | 源树 | 源路径 | 接收路径 | phandle |
| --- | --- | --- | --- | --- |
| provider | `DTB-A` | `/soc/clock-a@3000` | `/imported/DTB-A/soc/clock-a@3000` | 17 |
| provider | `DTB-B` | `/other/clock-b@2000` | `/imported/DTB-B/other/clock-b@2000` | 18 |
| consumer | `DTB-A` | `/soc/dev-a1@1000` | `/imported/DTB-A/soc/dev-a1@1000` |  |
| consumer | `DTB-A` | `/soc/dev-a2@1100` | `/imported/DTB-A/soc/dev-a2@1100` |  |
| consumer | `DTB-A` | `/soc/dev-a3@1200` | `/imported/DTB-A/soc/dev-a3@1200` |  |
| consumer | `DTB-B` | `/other/dev-b@200` | `/imported/DTB-B/other/dev-b@200` |  |

## 引用映射

| 条目 | 工单 | 属性 | 单元位置 | 源提供者路径 | 源号→接收号 | 接收引用节点 | 授权票 | 补签 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `WO-A-000` | `WO-A` | `clocks` | 0 | `/soc/clock-a@3000` | 17→17 | `/imported/DTB-A/soc/dev-a1@1000` | TICKET-A |  |
| `WO-A-001` | `WO-A` | `clocks` | 0 | `/soc/clock-a@3000` | 17→17 | `/imported/DTB-A/soc/dev-a2@1100` | TICKET-A |  |
| `WO-A-002` | `WO-A` | `clocks` | 0 | `/soc/clock-a@3000` | 17→17 | `/imported/DTB-A/soc/dev-a3@1200` | TICKET-A |  |
| `WO-A-003` | `WO-A` | `clocks` | 2 | `/soc/clock-a@3000` | 17→17 | `/imported/DTB-A/soc/dev-a3@1200` | TICKET-A |  |
| `WO-B-000` | `WO-B` | `clocks` | 0 | `/other/clock-b@2000` | 17→18 | `/imported/DTB-B/other/dev-b@200` | TICKET-B | CS-B-1 |

