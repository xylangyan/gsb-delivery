# GSB1109-PERSONAL-62420 财务事实核对汇总与重开/局部性演示

## 一、受理总览

- 批准分类：`GSB1109-PERSONAL-62420-approved-classification`
- 读取事实：17；进入汇总：16；隔离：1
- 汇总坐标单元：13；精度冲突：1
- 期间流量结果行：8；期末余额结果行：3；语义分组行：11

## 二、同名异义：不同 QName 分别归位

| 显示名称 | 获批 QName | periodType | 实体 | 期间 | 单位 | 规范值 | 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 营业收入 | `fin:Revenue` | duration | E-DEMO-001 | 2025-01-01~2025-12-31 | iso4217:USD | 1,234,000 | coexisting |
| 营业收入 | `fin:Revenue` | duration | E-DEMO-002 | 2025-01-01~2025-12-31 | iso4217:USD | 200,000 | single |
| 营业收入 | `fin:Revenue` | duration | E-DEMO-001 | 2025-07-01~2025-09-30 | iso4217:USD | 100,000 | conflict |
| 营业收入 | `fin:Revenue` | duration | E-DEMO-001 | 2025-10-01~2025-12-31 | iso4217:USD | 310,000.00 | single |
| 营业收入 | `fin:RevenueAtDate` | instant | E-DEMO-001 | 2024-12-31 | iso4217:USD | 480,000 | single |
| 营业收入 | `fin:RevenueAtDate` | instant | E-DEMO-001 | 2025-12-31 | iso4217:USD | 500,000 | single |

## 三、错配上下文隔离（不参加小计）

| 原票 | 事实 id | QName | 获批 periodType | 实际上下文 | 原因 |
| --- | --- | --- | --- | --- | --- |
| `T-BAD-CTX-001` | `F-BAD-REV` | `fin:Revenue` | duration | `instant:2025-06-30` | 获批概念 fin:Revenue 的 periodType=duration（按期间计的流量），原票 T-BAD-CTX-001#F-BAD-REV 却配置了 instant 上下文（instant:2025-06-30）；瞬时上下文不能配给期间收入概念，该事实隔离且不参加小计。 |

## 四、期间流量结果（duration）

| 获批 QName | 中文名 | 实体 | 期间 | 维度单元数 | 单位 | 汇总值 | 精度区间 | 单元/来源 | 冲突单元 | 剔除冲突后 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `fin:CostOfRevenue` | 营业成本 | `E-DEMO-001` | `duration:2025-01-01/2025-12-31` | 1 | iso4217:USD | **760,000** | [759,500.0, 760,500.0] | 1/1 | 0 | 760,000 |
| `fin:CostOfRevenue` | 营业成本 | `E-DEMO-001` | `duration:2025-10-01/2025-12-31` | 1 | iso4217:USD | **190,000** | [189,500.0, 190,500.0] | 1/1 | 0 | 190,000 |
| `fin:OtherIncome` | 其他收益 | `E-DEMO-001` | `duration:2025-01-01/2025-12-31` | 1 | iso4217:USD | **0** | [-0.005, 0.005] | 1/1 | 0 | 0 |
| `fin:Revenue` | 营业收入 | `E-DEMO-001` | `duration:2025-01-01/2025-12-31` | 1 | iso4217:USD | **1,234,000** | [1,233,500.0, 1,234,500.0] | 1/3 | 0 | 1,234,000 |
| `fin:Revenue` | 营业收入 | `E-DEMO-001` | `duration:2025-07-01/2025-09-30` | 1 | iso4217:USD | **100,000** | [99,999.995, 100,000.005] | 1/2 | 1 | 0 |
| `fin:Revenue` | 营业收入 | `E-DEMO-001` | `duration:2025-10-01/2025-12-31` | 1 | iso4217:USD | **310,000.00** | [309,999.995, 310,000.005] | 1/1 | 0 | 310,000.00 |
| `fin:Revenue` | 营业收入 | `E-DEMO-002` | `duration:2025-01-01/2025-12-31` | 1 | iso4217:USD | **200,000** | [199,500.0, 200,500.0] | 1/1 | 0 | 200,000 |
| `fin:RevenuePerShare` | 每股营业收入 | `E-DEMO-001` | `duration:2025-01-01/2025-12-31` | 1 | iso4217:USD//xbrli:shares | **12.50** | [12.495, 12.505] | 1/1 | 0 | 12.50 |
## 五、期末余额结果（instant）

| 获批 QName | 中文名 | 实体 | 期间 | 维度单元数 | 单位 | 汇总值 | 精度区间 | 单元/来源 | 冲突单元 | 剔除冲突后 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `fin:RevenueAtDate` | 营业收入 | `E-DEMO-001` | `instant:2024-12-31` | 1 | iso4217:USD | **480,000** | [479,500.0, 480,500.0] | 1/1 | 0 | 480,000 |
| `fin:RevenueAtDate` | 营业收入 | `E-DEMO-001` | `instant:2025-12-31` | 1 | iso4217:USD | **500,000** | [499,999.5, 500,000.5] | 1/1 | 0 | 500,000 |
| `fin:TotalAssets` | 资产总计 | `E-DEMO-001` | `instant:2024-12-31` | 1 | iso4217:USD | **900,000** | [899,500.0, 900,500.0] | 1/1 | 0 | 900,000 |

## 六、重复交报与精度共存区间

| 坐标 | 来源数 | 各报精度 | 实际可共存区间 | 结论 |
| --- | --- | --- | --- | --- |
| `fin:Revenue` E-DEMO-001 duration:2025-01-01/2025-12-31 iso4217:USD | 3 | T-ANNUAL-001:d=-3, T-DUP-A:d=-3, T-DUP-B:d=0 | [1,234,000.5, 1,234,001.5] | coexisting |
| `fin:Revenue` E-DEMO-001 duration:2025-07-01/2025-09-30 iso4217:USD | 2 | T-Q3-A:d=2, T-Q3-B:d=-3 | 无交集 | conflict |

## 七、独立事实精度冲突（具体冲突源）

### 冲突 `fin:Revenue::duration::E-DEMO-001::duration:2025-07-01/2025-09-30::fin:SegmentAxis=fin:RetailSegmentMember::unit[http://www.xbrl.org/2003/iso4217|USD]`

- 概念：`fin:Revenue`（营业收入），periodType=duration
- 实体：`E-DEMO-001`；期间：`duration:2025-07-01/2025-09-30`；单位：`iso4217:USD`
- 原因：同一汇总坐标下的独立数值其精度区间无交集，无法在各自声明的精度内共存；具体冲突源见 sources（含原票、事实 id、报告值与精度区间）。

| 冲突源原票 | 事实 id | 报告值 | decimals | precision | 精度区间 |
| --- | --- | --- | --- | --- | --- |
| `T-Q3-A` | `F-Q3A-RETAIL` | 100,000 | 2 | — | [99,999.995, 100,000.005] |
| `T-Q3-B` | `F-Q3B-RETAIL` | 102,000 | -3 | — | [101,500.0, 102,500.0] |

## 八、空 / 明确 nil / 真零 的来源保留

- 明确 `xsi:nil=true`：1 条；空元素：1 条；真零（数值 0）：1 条。

**明确 nil 来源**
- `T-ANNUAL-001`#F-ANNUAL-NIL `fin:DiscontinuedRevenue` 实体 `E-DEMO-001` 期间 `duration:2025-01-01/2025-12-31` 单位 `iso4217:USD`

**空值来源**
- `T-ANNUAL-001`#F-ANNUAL-EMPTY `fin:UnreportedLine` 实体 `E-DEMO-001` 期间 `duration:2025-01-01/2025-12-31` 单位 `iso4217:USD`

**真零来源**
- `T-ANNUAL-001`#F-ANNUAL-ZERO `fin:OtherIncome` 实体 `E-DEMO-001` 期间 `duration:2025-01-01/2025-12-31` 单位 `iso4217:USD`

## 九、单位口径与带除数复合单位

| 单位签名 | 展示 | 带除数 | 涉及单元 | 概念 | 可加性 |
| --- | --- | --- | --- | --- | --- |
| `div[http://www.xbrl.org/2003/iso4217|USD]/[http://www.xbrl.org/2003/instance|shares]` | iso4217:USD//xbrli:shares | 是 | 1 | `fin:RevenuePerShare` | 比率/复合单位，仅同签名并列，不与分子单位金额相加 |
| `unit[http://www.xbrl.org/2003/iso4217|USD]` | iso4217:USD | 否 | 12 | `fin:CostOfRevenue`, `fin:DiscontinuedRevenue`, `fin:OtherIncome`, `fin:Revenue`, `fin:RevenueAtDate`, `fin:TotalAssets`, `fin:UnreportedLine` | 同签名可相加 |

## 十、旧账三类合加对照

- 旧账合并总额（错误口径，三类一组相加）：`2,804,000`
- 按获批 QName/periodType 重切后合计：`2,804,000`
- 说明：旧账把期间流量(duration)、某日余额(instant)与不同获批概念的三类记录当作一组直接相加；流量与余额、不同 QName/单位之间不存在可加性。下列桶按批准 QName 与 periodType 重新切分，旧的合并总额仅作为对照保留。

| 旧账类别 | 获批 QName | periodType | 笔数 | 分桶合计 |
| --- | --- | --- | --- | --- |
| 成本类-期间 | `fin:CostOfRevenue` | duration | 1 | 760,000 |
| 收入类-期间 | `fin:Revenue` | duration | 1 | 1,234,000 |
| 收入类-季度 | `fin:Revenue` | duration | 1 | 310,000 |
| 收入类-余额 | `fin:RevenueAtDate` | instant | 1 | 500,000 |

## 十一、可分别重开的台账簿

| 簿 | 标题 | 类型 | 当前版本 | 封存版本 | 封存校验 |
| --- | --- | --- | --- | --- | --- |
| `annual-2025-signed` | 已签年度旧稿（2025 年度） | annual_signed_old_draft | `rev-0002` | `rev-0001` | 通过 |
| `quarterly-2025-q4` | 2025 年第四季度补版 | quarterly_supplement | `rev-0002` | `rev-0001` | 通过 |
| `archive-balances` | 归档余额（2024 年末） | archived_balances | `rev-0002` | `rev-0001` | 通过 |

- `annual-2025-signed`：8 条记录 / 8 个单元 / 隔离 0；版本数 2；事件序列：book_created → revision_saved → product_signed → product_reopened → revision_saved
- `quarterly-2025-q4`：2 条记录 / 2 个单元 / 隔离 0；版本数 2；事件序列：book_created → revision_saved → product_signed → product_reopened → revision_saved
- `archive-balances`：2 条记录 / 2 个单元 / 隔离 0；版本数 2；事件序列：book_created → revision_saved → product_signed → product_reopened → revision_saved

## 十二、新签影响闭包

- 变更：`fin:Revenue` @ `duration:2025-01-01/2025-12-31`，实体 `E-DEMO-001`，新签 `SIGN-ANNUAL-2025`
- 实际相连实体：`E-DEMO-001`, `E-DEMO-002`
- 语义分组概念：`fin:DiscontinuedRevenue`, `fin:Revenue`
- 相关期间：`duration:2025-01-01/2025-12-31`, `duration:2025-07-01/2025-09-30`, `duration:2025-10-01/2025-12-31`, `instant:2025-06-30`, `instant:2025-12-31`
- 受影响记录：9 条；原票：`T-ANNUAL-001`, `T-BAD-CTX-001`, `T-DUP-A`, `T-DUP-B`, `T-ENTITY-E2`, `T-Q3-A`, `T-Q3-B`, `T-Q4-SUPP-001`
- 传播路径：
  - entity-link:E-DEMO-001--E-DEMO-002
  - semantic-group:SG_FLOW_REVENUE->fin:DiscontinuedRevenue
  - period-relation:duration:2025-01-01/2025-12-31~duration:2025-07-01/2025-09-30
  - period-relation:duration:2025-01-01/2025-12-31~duration:2025-10-01/2025-12-31
  - period-relation:duration:2025-01-01/2025-12-31~instant:2025-06-30
  - period-relation:duration:2025-01-01/2025-12-31~instant:2025-12-31

## 十三、封存资料十倍增长的局部性证据

| 无关封存记录数 | 索引总记录 | 本次涉及记录（触达） | 作用域查询行数 | 峰值内存 MiB |
| --- | --- | --- | --- | --- |
| 0 | 17 | 9 | 9 | 0.06 |
| 2,000 | 2,017 | 9 | 9 | 0.06 |
| 20,000 | 20,017 | 9 | 9 | 0.06 |

结论：无关封存记录由 2,000 增至 20,000（十倍）时，新签闭包触达的涉及记录恒为 9 条，作用域 SQL 行数与峰值内存均不随无关语料增长；批量建索引为一次性全量读取。

---
本报告由 `xbrl.reconcile` 生成；所有数值均可经 `cells[].observations[].ticket_id/fact_id` 回溯到原票。