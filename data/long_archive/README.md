# 长档夹具（range-registered long archive）

- `receipts.jsonl`：各业务键/班次的旧收件行，`index.json` 用字节范围登记。
- `points.jsonl`：按设备留存的原始微秒测点单，同样按范围登记。
- `old_receipts.bson`：alpha 班四件旧收件，用本仓库 `bson` 库写成 BSON UTCdatetime（毫秒列 0/1/1/2），可直接用 `reconcile archive-run --bson-receipts` 读取。
- `index.json`：`业务键 -> 班次 -> 范围/设备/校时许可` 登记表；互不关连的范围分别对账。
