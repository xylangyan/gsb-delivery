# 冷档核销规划器（reconcile.py）

针对「出库单 vs ORC 冷档付款凭据」的小规模审计请求，给出：

1. **已确认的销账对应**：在所有仍可能的「最优（销单数最大）结果」中都一致的
   （出库单， 凭据行）配对；
2. **下一次读取建议**：使「直到所有能确认的配对都已确定」的最坏总费用最小的
   stripe；费用相同的读取计划按文件名、再按 stripe 编号定序；
3. **预算不足时的交代**：仍有歧义的出库单，以及两份与已查行、剩余 ORC 统计都
   一致的核销依据（见证世界）。

## 用法

```bash
python3 reconcile.py [request.json]   # 省略文件时从 stdin 读取
```

输出为 JSON。示例见 `examples/audit_sample.json`（预算充足）与
`examples/audit_low_budget.json`（预算不足）。

## 输入格式

```json
{
  "budget": 20,                      // 可选；剩余可用读取费用
  "columns": {                       // 各列的有限有效取值（列表顺序即大小顺序）及空值规则
    "site":   {"values": ["S"], "nullable": false},
    "amount": {"values": [100, 200]},
    "time":   {"values": [10, 11, 12], "nullable": true}
  },
  "orders": [                        // 待核销出库单：按站点、金额、容许时间范围配对
    {"id": "甲", "site": "S", "amount": 100, "time_min": 10, "time_max": 11}
  ],
  "files": [
    {
      "file": "cold/b.orc",
      "stripe": 0,
      "cost": 5,                     // 该 stripe 的读取费用
      "rows": 1,                     // 行数（已知）
      "stats": {                     // 可用列统计（可缺省某些列）
        "amount": {"min": 100, "max": 200},        // 下界/上界，且确由某行取到
        "time":   {"values": [10, 12], "has_null": false}  // 或容许取值集合
      },
      "known_rows": [                // 少量人工核过的行（谓词下推返回的整段候选不算）
        {"row": 0, "site": "S", "amount": 100, "time": 11}
      ],
      "read": false                  // 已读 stripe 须给出全部行，复用其行与位置
    }
  ]
}
```

`columns` 必须包含 `site`、`amount`、`time` 三列。空值列（`nullable`）中的
null 不与任何出库单配对。

## 语义要点

- **配对规则**：凭据行与出库单站点相等、金额相等、时间落在容许范围内即相邻；
  一张凭据只能销一单，可行性由二分图最大匹配判定——两单各自都能对上同一
  张凭据，不等于可以双双核销。
- **可能世界**：未读 stripe 的未知行只在列统计约束下枚举；min/max 统计要求
  确有行取到端点。某列的最小值与另一列的最大值不会被拼成「已存在的一行」，
  金额与时间的联合分布只有读取后才能看见。
- **确认规则**：一个配对被确认，当且仅当它出现在每一个仍可能世界的每一个
  最大匹配中；其余单留在 `pending_orders`，不随便择一张凭据。
- **终止条件**：当所有仍可能世界的「必然配对集合」完全一致时，继续读取不会
  再改变结论，规划终止（`terminal: true`）。
- **最优下次读取**：对所有未读 stripe 做极小化极大——候选 stripe 的
  `费用 + 各读取结果下子状态最坏费用` 取最小；并列时按（文件名, stripe 编号）
  取小者。
- **预算不足**：若该最坏总费用超过 `budget`，输出 `ambiguity`：仍有歧义的
  出库单（未确认但在某个可能世界的某个最大匹配中能被核销），以及两份与已查
  行、剩余统计都一致的完整核销依据（行值 + 一个最大匹配 + 该世界的必然配对）。

## 输出字段

- `confirmed_pairs`：已确认的 `{order, receipt:{file, stripe, row}}` 列表；
- `pending_orders`：未确认的出库单；
- `terminal` / `worst_case_remaining_cost` / `budget_sufficient`；
- `next_read`：建议读取的 `{file, stripe, cost}`，终止时为 `null`；
- `ambiguity`：仅预算不足且未终止时出现，含 `orders` 与两个 `witnesses`。

## 测试

```bash
python3 -m pytest tests/test_reconcile.py
```
