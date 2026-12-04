# 分面回包对账报告 — gsb1109-personal-60025

- 生成时间：2026-12-04T18:56:45.828986+00:00
- 查询：`Q-NHM-FACET-20261205`
- 约束指纹：`44136fa355b3`（原筛选约束 {}）

## 1. 指定冻结结果复查

冻结表 `FREEZE-OLD-V1-20261127`（corpus=old）：**全部通过**

> 收齐判定依据实际发送参数的 `<facet>.facetOffset` 页位连续覆盖；`limit=0` 回包顶层的 `endOfRecords/offset/limit` 属于记录分页，不计分面完成。

### `country` — ✅ 通过

| 冻结索引 | 桶 | 冻结计数 | 回包观测 | 定位（packet / 线参） |
| --- | --- | --- | --- | --- |
| 0 | `US` | 9 | US:9 | `PKT-OLD-C-0` / RES-OLD-COUNTRY-0 / `country.facetOffset`=0<br>`PKT-OLD-C-0-RESEND` / RES-OLD-COUNTRY-0 / `country.facetOffset`=0 |
| 1 | `FR` | 4 | FR:4 | `PKT-OLD-C-1` / RES-OLD-COUNTRY-1 / `country.facetOffset`=1 |
- 重复重送已去重：`PKT-OLD-C-0-RESEND` 与 `PKT-OLD-C-0` 同页位同内容（相同页位与相同桶内容的重复重送）
### `basisOfRecord` — ✅ 通过

| 冻结索引 | 桶 | 冻结计数 | 回包观测 | 定位（packet / 线参） |
| --- | --- | --- | --- | --- |
| 0 | `PRESERVED` | 5 | PRESERVED:5 | `PKT-OLD-BASIS-0` / RES-OLD-BASIS-0 / `basisOfRecord.facetOffset`=0 |
| 1 | `LIVING` | 3 | LIVING:3 | `PKT-OLD-BASIS-1` / RES-OLD-BASIS-1 / `basisOfRecord.facetOffset`=1 |

## 2. 真实新版分面次序与槽位状态

下表按新索引顺序给出整表次序；`台账状态` 来自回包/搬迁/签认证据，`任务书对照` 仅登记任务书载明的更正事实。

### `country` — ⛔ 未收齐

| 新索引 | 新版次序（桶:计数） | 台账状态 | 定位证据 | 任务书对照 |
| --- | --- | --- | --- | --- |
| 0 | `FR`:5 | 缺口区间 [0–0] | — | `FR`:5 / pending-evidence |
| 1 | `US`:9 | reused-corroborated | `APR-MOVE-C-US-OLD0-TO-NEW1`, `PKT-NEW-C-LATE-1` | `US`:9 / confirmed |
- 索引 0 的真实新桶 `FR`:5（计数更正）尚无获批准且约束一致的新回包 → 保留为缺口，不用旧计数或漂移/未授权回包顶替。

### `basisOfRecord` — ✅ 收齐

| 新索引 | 新版次序（桶:计数） | 台账状态 | 定位证据 | 任务书对照 |
| --- | --- | --- | --- | --- |
| 0 | `PRESERVED`:5 | reused-approved | `APR-REUSE-BASIS-PRESERVED-01` | `PRESERVED`:5 / confirmed |
| 1 | `LIVING`:3 | reused-approved | `APR-REUSE-BASIS-LIVING-01` | `LIVING`:3 / confirmed |

## 3. 可定位的复用

**`country` 新索引 1 — `US`:9（reused-corroborated）**
- 搬迁许可 `APR-MOVE-C-US-OLD0-TO-NEW1`：旧索引 0 → 新索引 1（计数跟随=True）← 旧回条 `PKT-OLD-C-0`，实际线参 `country.facetOffset=0`
- 新页 `PKT-NEW-C-LATE-1`（结果号 NEW-C-LATE-US-1，线参 country.facetOffset=1）
**`basisOfRecord` 新索引 0 — `PRESERVED`:5（reused-approved）**
- 搬迁许可 `APR-REUSE-BASIS-PRESERVED-01`：旧索引 0 → 新索引 0（计数跟随=True）← 旧回条 `PKT-OLD-BASIS-0`，实际线参 `basisOfRecord.facetOffset=0`
**`basisOfRecord` 新索引 1 — `LIVING`:3（reused-approved）**
- 搬迁许可 `APR-REUSE-BASIS-LIVING-01`：旧索引 1 → 新索引 1（计数跟随=True）← 旧回条 `PKT-OLD-BASIS-1`，实际线参 `basisOfRecord.facetOffset=1`

## 4. 缺口区间

- `country`：索引 0（单格缺口）；任务书预期 `FR`:5（任务书（用户 prompt），仅作结论层对照，不参与槽位填充，待批准真实新桶）

## 5. 冲突与拒收来源（不得填洞）

- ⚠️ `country` 桶 `US` 出现在多个位置 [0, 1]：1@grant:APR-MOVE-C-US-OLD0-TO-NEW1（授权）；1@packet:PKT-NEW-C-LATE-1（授权）；0@packet:PKT-NEW-C-OTHER-US（未授权）
- 🚫 筛选变化回包 `PKT-TRAP-CHANGED-FILTER`（结果号 TRAP-CHANGED-FILTER-1）被拒：新增筛选参数 datasetKey='11111111-1111-4111-8111-111111111111'（原约束没有）
- 🚫 无许可结果号 `NEW-C-OTHER-US-999`（PKT-NEW-C-OTHER-US）不能填洞
- ♻️ 重复重送 `PKT-OLD-C-0-RESEND` 已去重（与 `PKT-OLD-C-0` 同指纹）

## 6. 批量签认的增量核对

### 批次 `BATCH-20261205-BASIS`（2026-12-05T09:10:00+08:00）— 仅核受影响分面 ['basisOfRecord']

- 跳过未受影响分面：['country']；模式：`incremental-scoped`
- `basisOfRecord`：complete=True，缺口 0 段，冲突 0 处

### 批次 `BATCH-20261205-COUNTRY-LATE`（2026-12-05T10:42:00+08:00）— 仅核受影响分面 ['country']

- 跳过未受影响分面：['basisOfRecord']；模式：`incremental-scoped`
- `country`：complete=False，缺口 1 段，冲突 1 处

## 7. 发出新整表前的原分面约束核验

计划：`pygbif.occurrences.search({"facet": ["country", "basisOfRecord"], "limit": 0, "country_facetLimit": 100, "basisOfRecord_facetLimit": 100})`

实际线参预览（pygbif 下划线→点转换后）：

```text
facet=['country', 'basisOfRecord']
limit=0
country.facetLimit=100
basisOfRecord.facetLimit=100
```

- ✅ facet-only-limit-zero：limit=0，不取回记录，只取分面
- ✅ all-original-facets-requested：facet=['country', 'basisOfRecord']
- ✅ original-constraints-preserved：筛选约束指纹一致
- ✅ per-facet-full-page-limit：每个分面以 <facet>.facetLimit=100 整表取回，长缺口按区间处理而非逐格翻页
- ✅ starts-at-page-zero：新整表从各分面 offset=0 开始

## 8. 旧 search 本机替身参数核验

使用本地 `ParamRouter` 替换 `pygbif.gbifutils.requests.get`，让真实 `pygbif.occurrences.search` 逐包重放 8 次；页位与实际发送参数一致性：**全部通过**。

| 回包 | 结果号 | 实际分面线参 | 页位一致 |
| --- | --- | --- | --- |
| `PKT-NEW-C-LATE-1` | NEW-C-LATE-US-1 | `facet=country`, `country.facetLimit=1`, `country.facetOffset=1` | ✅ |
| `PKT-NEW-C-OTHER-US` | NEW-C-OTHER-US-999 | `facet=country`, `country.facetLimit=1`, `country.facetOffset=0` | ✅ |
| `PKT-OLD-BASIS-0` | RES-OLD-BASIS-0 | `facet=basisOfRecord`, `basisOfRecord.facetLimit=1`, `basisOfRecord.facetOffset=0` | ✅ |
| `PKT-OLD-BASIS-1` | RES-OLD-BASIS-1 | `facet=basisOfRecord`, `basisOfRecord.facetLimit=1`, `basisOfRecord.facetOffset=1` | ✅ |
| `PKT-OLD-C-0` | RES-OLD-COUNTRY-0 | `facet=country`, `country.facetLimit=1`, `country.facetOffset=0` | ✅ |
| `PKT-OLD-C-1` | RES-OLD-COUNTRY-1 | `facet=country`, `country.facetLimit=1`, `country.facetOffset=1` | ✅ |
| `PKT-TRAP-CHANGED-FILTER` | TRAP-CHANGED-FILTER-1 | `facet=country`, `country.facetLimit=1`, `country.facetOffset=0` | ✅ |
| `PKT-OLD-C-0-RESEND` | RES-OLD-COUNTRY-0 | `facet=country`, `country.facetLimit=1`, `country.facetOffset=0` | ✅ |
