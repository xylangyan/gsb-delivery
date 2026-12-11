# 旧周值班表 R0（2026-12-07..13，基线/可重读）

- 窗口（半开 UTC）：`2026-12-07T00:00:00Z` → `2026-12-14T00:00:00Z`（old week 2026-12-07..2026-12-13 (cached Sunday report)）
- 证据运行：`R0`；账本：`ledger.json`
- 身份键：`(collection, href/UID, occurrence start, RECURRENCE-ID)`，跨集合同名绝不互相填补。

## A 固定重复班集合 duty-fixed（原件不变，滚动出真实发生）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，1 个展开实例；证据 `R0/duty-fixed/W0`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-fixed/` | 12-07 08:00 → 16:00 | 值班 | `duty-fixed` | 20261207T080000Z | "5f161183ecfafc945400c80b4240e8107967776f0eae06b535d7703fa5847e04" | fixed.ics |

## B 移例外集合 duty-move（单次例外跨周移动）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，2 个展开实例；证据 `R0/duty-move/W0`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-move/` | 12-07 14:00 → 15:00 | 机动班 | `duty-move` | 20261207T090000Z | "f21769c5a62d56246a9821cf9fb4d69e885616f3cb04035684a73e5afa8ebf15" | move.ics |
| `/duty-move/` | 12-09 09:00 → 10:00 | 机动班 | `duty-move` | 20261209T090000Z | "f21769c5a62d56246a9821cf9fb4d69e885616f3cb04035684a73e5afa8ebf15" | move.ics |

## C 确认为空集合 duty-empty（W2 已查覆盖）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，1 个展开实例；证据 `R0/duty-empty/W0`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-empty/` | 12-09 09:00 → 10:00 | 历史班 | `duty-empty-old` | - | "1193341c93bb68fa1802a608b186bf41f132956184a2bfb2d530c7bef16201fa" | old.ics |

## D 超时对照集合 duty-timeout（未查明=缺口，不计零）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，1 个展开实例；证据 `R0/duty-timeout/W0`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-timeout/` | 12-12 09:00 → 10:00 | 巡检班 | `duty-check` | 20261212T090000Z | "87fb12629768ad0d457044c8f6460fe0249b94d75ca10855fe5abaf9a248b447" | check.ics |

## E 失效变更编号集合 duty-rescan（周一→周三 + 重开）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，2 个展开实例；证据 `R0/duty-rescan/W0`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-rescan/` | 12-07 10:00 → 11:00 | 值班 | `duty-rescan` | 20261207T090000Z | "3e858f4aa05f25ea721c2d59368d716d63afe85a4025194f052eaef13d3e40b2" | rescan.ics |
| `/duty-rescan/` | 12-09 09:00 → 10:00 | 值班 | `duty-rescan` | 20261209T090000Z | "3e858f4aa05f25ea721c2d59368d716d63afe85a4025194f052eaef13d3e40b2" | rescan.ics |

## 覆盖矩阵

| 集合 | 窗口 W0 判定 |
|---|---|
| `/duty-fixed/` | `CONFIRMED-SHIFTS(1)` |
| `/duty-move/` | `CONFIRMED-SHIFTS(2)` |
| `/duty-empty/` | `CONFIRMED-SHIFTS(1)` |
| `/duty-timeout/` | `CONFIRMED-SHIFTS(1)` |
| `/duty-rescan/` | `CONFIRMED-SHIFTS(2)` |

- 已证实范围：5 个集合；未查明缺口：0 个集合。
- 出表原则：只有 `CONFIRMED-SHIFTS` 行进入值班表；`CONFIRMED-EMPTY` 是有依据的零班；`UNVERIFIED` 不是零。
