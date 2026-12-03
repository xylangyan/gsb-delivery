# GSB1109 档案室归档 JSON 口径

求解器 `python -m gsb1109.solve <archive.json>` 接受如下规范 JSON；
`gsb1109/model.py` 的 `normalize_instance` 同时兼容常见中英文键名别名
（`编号/id`、`日期/date`、`公告/announcements`、`签单/checks` 等），
日期支持 `YYYY-MM-DD`、`YYYY/MM/DD`、`YYYY年M月D日`、`[Y,M,D]`。

```json
{
  "regions": [
    {
      "id": "LOCAL",
      "name": "本机原历",
      "year": 2025,
      "weekend": ["sat", "sun"],
      "holidays": [
        {"id": "A", "date": "2025-01-04", "order": 1, "name": "A"},
        {"id": "B", "date": "2025-01-05", "order": 2, "name": "B"}
      ],
      "baseline_closures": []
    }
  ],
  "announcements": [
    {"id": "D1", "order": 1, "kind": "closure",
     "regions": ["LOCAL"], "date": "2025-01-06", "name": "草案一"},
    {"id": "D3", "order": 3, "kind": "cancel_makeup",
     "regions": ["R1", "R2"], "target": "H7"}
  ],
  "checks": [
    {"id": "T1", "region": "LOCAL", "date": "2025-01-08",
     "closed": true, "holder": "A"},
    {"id": "T2", "region": "OTHER", "date": "2025-01-06", "closed": false}
  ]
}
```

## 字段语义

- `regions[].weekend`：周末工作日口径，取值 `mon..sun`（或 `0=周一..6=周日`）；
  也可给 `workdays`（工作日集合），周末取补集。默认 `["sat","sun"]`。
- `regions[].holidays[]`：原先那年的原假日。`id` 是每条原假日的独立编号；
  `order` 是补休调用顺序（升序）；`date` 是原休日期；`name` 仅作显示，
  不参与编号消并。`makeup_id` 可选，指定补休条目的独立编号。
- `regions[].baseline_closures[]`：与候选公告无关、源历中已存在的固定停办。
- `announcements[]`：编号明确的候选公告，按编号顺次排列（`order` 缺省时
  按数组顺序）。
  - `kind="closure"`：补休计算前新增一处实际停办；`date` 为停办日期，
    `regions` 为适用地区（1 或 2 个）；跨地区共用同一日期时用 `date`，
    需要分地区日期时用 `dates: {region_id: "YYYY-MM-DD"}`。
  - `kind="cancel_makeup"`：取消 `target`（指定原假日编号）的补休但保留
    原休本日；分地区对象用 `targets`。
  - 公告跨地区时整条原子采用：选中则对 `regions` 中全部地区生效。
- `checks[]`：批准表已核条件。`closed=true` 表示该日核到停办，
  `closed=false` 表示核到营业；`holder` 可选，明示该日是哪条原假日的补休
  （按原假日 `id` 或 `name` 匹配）。

## 重放规则（与 `holidays` 0.110 原逻辑一致）

每个地区用 `gsb1109/replay.py::CustomSourceCalendar`
（继承 `holidays.observed_holiday_base.ObservedHolidayBase`，
`_populate` 置空、`weekend` 取本地区口径）作为本机自定义源历：

1. 登记全部原休与基线停办日期；
2. 选中的 closure 公告在补休前登记为 `temp_closure:<公告id>`；
3. 选中的 cancel 公告把目标原假日记入 `cancelled`；
4. 按 `order` 逐条对未取消的原假日调用库自带的
   `calendar._get_next_workday(holiday.date, +1)`：从次日起逐日前移，
   跳过周末与已在历中的日期；每个补休落格后立即登记
   `makeup:<原假日id>`，因此被占工作日不会再补同一格。

输出 JSON 含 `status`（`ok`/`conflict`）、`minimum_announcement_count`、
`selected_announcements`（最少清单，等少时按编号顺次字典序最早）、
`checks`（逐条期望 vs 实际）、`regions[].entries`（原休/补休/临时停办
各自编号与日期）、`regions[].holiday_effective_dates`（逐地实际生效日期）
以及 `conflicts`（无解时的实际日期/来源相冲证据）。

## 运行

```bash
.venv/bin/python -m gsb1109.solve gsb1109/examples/canonical_solved.json \
    --out /path/to/answer.json
.venv/bin/python -m gsb1109.solve --selftest
.venv/bin/python -m pytest gsb1109/test_gsb1109.py -q -o addopts=""
```
