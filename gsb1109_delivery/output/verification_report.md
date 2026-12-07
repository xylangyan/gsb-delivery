# 复验报告 GSB1109-PERSONAL-62269

结果：**17/17 通过**

| # | 检查 | 结果 | 证据 |
|---|------|------|------|
| 1 | 两份成品均可被 pickle 与 ak.from_json 两种现有读法复验且内容一致 | PASS | `book=4 * {furnace_id: string, X: option[var * ?int64], Y: var * int64}; fine=4 * option[var * ?{X: int64, Y: int64}]` |
| 2 | 两份成品的 Parquet 读法(ak.from_parquet/pyarrow)往返一致 | PASS | `book parquet type=4 * {furnace_id: string, X: option[var * ?int64], Y: var * int64}; fine parquet type=4 * option[var * ?{X: int64, Y: int64}]` |
| 3 | 炉册是 depth_limit=1 的炉级 RecordArray，字段为整段 X/Y 原列 | PASS | `layout=RecordArray, fields=['furnace_id', 'X', 'Y']; type=4 * {furnace_id: string, X: option[var * ?int64], Y: var * int64}` |
| 4 | 细件外层为炉槽 option[var * point-record]，点记录为 {X,Y} 且缺项在 record 外 | PASS | `type=4 * option[var * ?{X: int64, Y: int64}]` |
| 5 | 中选补录后炉册第一炉 X 首点为 7（同一份批单落位，顺序长度不变） | PASS | `book[0]={'furnace_id': 'F1', 'X': [7, 2], 'Y': [10, 20]}` |
| 6 | 细件第一炉第一个点实际为 (7,10)，为完整细件 | PASS | `fine[0][0]=(7,10)` |
| 7 | 炉册签第二炉 X 首个值仍未确认：原位保持 null | PASS | `book[1].X=[None]` |
| 8 | 炉册第二炉仍能看 Y=30 | PASS | `book[1].Y=[30]` |
| 9 | 第二炉细件保一个原位缺项：长度 1、唯一点位为 record 外 None，下标未调整 | PASS | `fine[1]=[None]` |
| 10 | 第三炉炉册保真正空列表（X=[] 且 Y=[]，区别于整路缺席） | PASS | `book[2]={'furnace_id': 'F3', 'X': [], 'Y': []}` |
| 11 | 第三炉细件保真正空列表 fine[2]==[] | PASS | `fine[2]=[]` |
| 12 | 第四炉炉册仍能看 Y=[40]，且 X 为炉级整路缺席(null 字段)而非空列表 | PASS | `book[3]={'furnace_id': 'F4', 'X': None, 'Y': [40]}` |
| 13 | 第四炉因缺 X 一路列表，细件外层保缺炉记录 fine[3]=None，未拿别炉补位 | PASS | `fine[3]=None` |
| 14 | 未删除任何缺位：4 个炉槽、各炉 X 长度/缺席形态与原炉号位置一一对应 | PASS | `book X=[[7, 2], [None], [], None]; fine lengths=[2, 1, 0, None]` |
| 15 | 审计留档的未补录炉册仍为原列：F1 X 首点待核、F2 首点待核、F3 空、F4 整路缺 | PASS | `raw book X=[[None, 2], [None], [], None]` |
| 16 | 最低总费用可行选择为费用 3 的单炉批准单（同价编号规则已在台账声明） | PASS | `selected=ORDER-COST3-SINGLE-F1-X0-7, cost=3, applied=[{'furnace_id': 'F1', 'channel': 'X', 'position': 0, 'value': 7}]` |
| 17 | 费用 1 整批单因连带补第二炉 X 首点、违反仍未确认签态与原位缺项要求而判不可行 | PASS | `cost1 conflicts=['VIOLATES_SIGNED_PENDING', 'VIOLATES_SIGNED_PENDING']; cost3 feasible=True` |

## 两种真正的 record 层级

- 炉册 `furnace_book.pkl`：`ak.type = 4 * {furnace_id: string, X: option[var * ?int64], Y: var * int64}`，外层 4 条炉级 record，`X` 为 `option[var * ?int64]`（F4 炉级缺席 + 点级待核），`Y` 为 `var * int64`。
- 细件 `quality_fine.pkl`：`ak.type = 4 * option[var * ?{X: int64, Y: int64}]`，外层 4 个炉槽为 `option[var * ?{X:int64,Y:int64}]`；F2 点位缺项由 `optiontype_outside_record=True` 提升为 record 外 None，F4 炉槽为 None，F3 为真实空列表。
