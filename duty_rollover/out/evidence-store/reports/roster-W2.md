# 新周值班表 R2 终版（W2；D 缺口已定点重取）

- 窗口（半开 UTC）：`2026-12-21T00:00:00Z` → `2026-12-28T00:00:00Z`（week-after-next 2026-12-21..2026-12-27 (empty set)）
- 证据运行：`R2-GAP`；账本：`ledger.json`
- 身份键：`(collection, href/UID, occurrence start, RECURRENCE-ID)`，跨集合同名绝不互相填补。

## A 固定重复班集合 duty-fixed（原件不变，滚动出真实发生）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，1 个展开实例；证据 `R2/duty-fixed/W2`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-fixed/` | 12-21 08:00 → 16:00 | 值班 | `duty-fixed` | 20261221T080000Z | "5f161183ecfafc945400c80b4240e8107967776f0eae06b535d7703fa5847e04" | fixed.ics |

## B 移例外集合 duty-move（单次例外跨周移动）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，2 个展开实例；证据 `R2/duty-move/W2`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-move/` | 12-21 09:00 → 10:00 | 机动班 | `duty-move` | 20261221T090000Z | "52d3bc7fdd2bea3a3f2670b5e8ea31ade71dfdb32ad308eb1dd7e76d46ff1625" | move.ics |
| `/duty-move/` | 12-23 09:00 → 10:00 | 机动班 | `duty-move` | 20261223T090000Z | "52d3bc7fdd2bea3a3f2670b5e8ea31ade71dfdb32ad308eb1dd7e76d46ff1625" | move.ics |

## C 确认为空集合 duty-empty（W2 已查覆盖）

- 状态：`CONFIRMED-EMPTY`（HTTP 207，服务端已对该精确窗口求值，0 个展开实例）
- 覆盖依据：证据 `R2/duty-empty/W2`，原始响应 `raw/R2__duty-empty__W2.xml`，sha256=`0211156b63a59611`。

## D 超时对照集合 duty-timeout（未查明=缺口，不计零）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，1 个展开实例；证据 `R2-GAP/duty-timeout/W2`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-timeout/` | 12-26 09:00 → 10:00 | 巡检班 | `duty-check` | 20261226T090000Z | "87fb12629768ad0d457044c8f6460fe0249b94d75ca10855fe5abaf9a248b447" | check.ics |

## E 失效变更编号集合 duty-rescan（周一→周三 + 重开）

- 状态：`CONFIRMED-SHIFTS`（HTTP 207，2 个展开实例；证据 `R2/duty-rescan/W2`）

| 集合 | 时间(UTC) | 班名 SUMMARY | UID | RECURRENCE-ID | 资源 ETag | 资源文件 |
|---|---|---|---|---|---|---|
| `/duty-rescan/` | 12-21 09:00 → 10:00 | 值班 | `duty-rescan` | 20261221T090000Z | "7c1693c24d172d5073492e73393de7122e281a9f4eeb88225856b9ec44de7ced" | rescan.ics |
| `/duty-rescan/` | 12-23 09:00 → 10:00 | 值班 | `duty-rescan` | 20261223T090000Z | "7c1693c24d172d5073492e73393de7122e281a9f4eeb88225856b9ec44de7ced" | rescan.ics |

## 覆盖矩阵

| 集合 | 窗口 W2 判定 |
|---|---|
| `/duty-fixed/` | `CONFIRMED-SHIFTS(1)` |
| `/duty-move/` | `CONFIRMED-SHIFTS(2)` |
| `/duty-empty/` | `CONFIRMED-EMPTY` |
| `/duty-timeout/` | `CONFIRMED-SHIFTS(1)` |
| `/duty-rescan/` | `CONFIRMED-SHIFTS(2)` |

- 已证实范围：5 个集合；未查明缺口：0 个集合。
- 出表原则：只有 `CONFIRMED-SHIFTS` 行进入值班表；`CONFIRMED-EMPTY` 是有依据的零班；`UNVERIFIED` 不是零。
