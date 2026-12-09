# 收件站 pypeln 检验编排 ·  canonical A/B/C 演示报告

- schema: `gsb1109-receiving-station-canonical/v1`
- success: **True**
- active window limit: 128
- active before cancel: `['A', 'C']`
- active after cancel: `['C']`
- final active: `[]`

## 工单结清事实

| 工单 | 终态 | 已确认阶段 | 缺失 | 出件 |
| --- | --- | --- | --- | --- |
| A | `withdrawn` | 1,2 | 3 | NO |
| B | `delivered` | 1,2 | - | YES |
| C | `delivered` | 1 | - | YES |

## 关键验收

- `B_delivered_with_both_receipts_before_A_stage3`: **True**
- `A_withdrawn_state_separated_from_confirmed`: **True**
- `late_old_receipt_classified_separately`: **True**
- `C_completed_on_other_cabinet_after_A_cancel`: **True**
- `cancel_A_released_active_slot`: **True**
- `source_max_concurrency_never_above_one`: **True**

## 来源顺序接一次（max_concurrency 必须为 1）

| 来源 | 执行次数 | 最大并发 |
| --- | --- | --- |
| CAB-A1 | 1 | 1 |
| CAB-A2 | 1 | 1 |
| CAB-A3 | 1 | 1 |
| CAB-B | 2 | 1 |
| CAB-C | 1 | 1 |

## 历史台账计数

```json
{
  "orders": 3,
  "orders_active": 0,
  "orders_delivered": 2,
  "orders_withdrawn": 1,
  "receipts": 6,
  "receipts_applied": 5,
  "receipts_late_after_withdrawal": 1,
  "receipts_duplicate": 0,
  "stage_confirmations": 5,
  "deliveries": 2,
  "events": 12
}
```

完整证据：`receiving_station_report/report.json`；SQLite 台账：`receiving_station_report/station-history.db`。
