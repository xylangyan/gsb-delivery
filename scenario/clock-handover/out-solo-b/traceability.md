# 源路径 ↔ 接收路径回查表

| 类型 | 源树 | 源路径 | 接收路径 | phandle |
| --- | --- | --- | --- | --- |
| provider | `DTB-B` | `/other/clock-b@2000` | `/imported/DTB-B/other/clock-b@2000` | 17 |
| consumer | `DTB-B` | `/other/dev-b@200` | `/imported/DTB-B/other/dev-b@200` |  |

## 引用映射

| 条目 | 工单 | 属性 | 单元位置 | 源提供者路径 | 源号→接收号 | 接收引用节点 | 授权票 | 补签 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `WO-B-000` | `WO-B` | `clocks` | 0 | `/other/clock-b@2000` | 17→17 | `/imported/DTB-B/other/dev-b@200` | TICKET-B |  |

