# 本机对账入口（GSB1109-PERSONAL-62277）

把早年用本仓库 `bson` 库写入的 BSON UTCdatetime 旧收件（毫秒列）与按设备留存的
原始微秒测点单、每班获准校时许可对账，为每个旧收件号枚举所有可行的原测点对应，
并支持三类补证票的增量重核与撤回。

## 一条命令跑通题面全序列

```sh
./scripts/reconcile demo                # 等价于 .venv/bin/python -m reconcile demo
```

该命令从 `data/long_archive/` 的范围登记长档加载 `GSB1109-PERSONAL-62277/alpha-four-receipts`
班（四件旧收件直接从 `data/long_archive/old_receipts.bson` 的 BSON 0x09 列读取，
毫秒为 `0,1,1,2`），按题面顺序执行 8 个阶段、45 项断言，并写出：

- `reports/gsb1109-62277-demo.txt`：逐阶段中文对账报告（已确定 / 仍可行 / 间距 / 无解诊断）；
- `reports/gsb1109-62277-result.json`：全部阶段的结构化结果与检查明细；
- `reports/statements/`：最终唯一去向与 600/700 案例两个未定去向的完整对账单（txt + json）。

测试：

```sh
.venv/bin/python -m pytest tests/test_reconcile_engine.py tests/test_reconcile_archive_cli.py -q
.venv/bin/python -m pytest tests/ -q     # 含 bson 原有用例，共 61 项
```

## 为什么毫秒列能定死一类约束

本仓库 `bson/codec.py` 的 `encode_utc_datetime_element` 对 UTC 时刻做
`int(round(秒*1000 + 微秒/1000))`（四舍五入到最近毫秒）。因此题面小单的校正微秒
到 BSON 毫秒的映射为：

| 校正后微秒 | 写回 BSON 毫秒 |
|---:|---:|
| 499 | 0 |
| 501 | 1 |
| 1499 | 1 |
| 1501 | 2 |
| 600 / 700（+0） | 1 / 1 |
| 700 / 800（+100） | 1 / 1 |

引擎的毫秒校验直接调用同一个 `bson` 编码器（`reconcile/timebase.py` 的
`bson_utc_ms`），所以“校正后的 UTC 写回 BSON 必须与旧收件实际毫秒一致”是逐字节
同库行为，而不是另写一套取整。

## 求解规则（`reconcile/engine.py`）

一份“解释”（`World`）= 每台设备在本班选一项获准校时偏移（对该设备全部测点生效）
+ 收件↔测点的双射对应。枚举时同时满足：

1. 同一业务键、同一班次范围（bundle 由范围登记加载，跨键/跨班不混表）；
2. 每个测点恰好占用一个收件、每个收件恰好一个测点（数量相等 + 回溯放置）；
3. 校正时刻经本库编码后的毫秒 == 旧收件 BSON 毫秒；
4. 同一设备的测点按微秒单顺序，在收件序列中严格递增（设备之间可交错）；
5. 当前全部补证票在**同一份解释**内同时成立；间距票只用该解释选定的校时下的
   校正时刻计算，绝不把不同校时假设下的两个时刻混算成一张差值票。

引擎是 `(案件, 当前证据)` 的纯函数：加票、撤票都从当前证据整体重算；原始
BSON/JSONL 档案只读，证据是独立的 JSON 覆盖层（`reconcile/book.py`）。

## 三类补证票（均为普通映射 JSON）

```json
{"tid":"E1","kind":"attribution","receipt":"R2","point":"jia/p501"}
```
指定某个原测点对应哪个收件号（`point` 引用为 `设备id/测点pid`）。

```json
{"tid":"T1","kind":"receipt_interval","frm":"R2","to":"R3","delta_us":998}
```
两张旧收件的确切有向间距：`t(to) - t(frm) == delta_us`，按校正后 UTC 微秒。

```json
{"tid":"T2","kind":"point_interval","frm":"yi/p1499","to":"jia/p1501","delta_us":2}
```
两个原测点的确切有向间距，语义同上。

证据文件可为票列表或 `{"tickets":[...]}`；也可用证据簿命令增量管理：

```sh
./scripts/reconcile book init reports/book.json
./scripts/reconcile book add reports/book.json --kind attribution \
    --receipt R2 --point jia/p501 --tid E1
./scripts/reconcile book list reports/book.json
./scripts/reconcile book withdraw reports/book.json E1
```

## 常用入口

```sh
# 单个普通 JSON 案件（data/cases/*.json 即 CaseBundle 纯映射）
./scripts/reconcile run --case data/cases/small_shift.json \
    --evidence data/evidence/t1_t2.json --gap R2:R3 \
    --text-out reports/run.txt --json-out reports/run.json

# 从范围登记长档按业务键/班次对账（收件可直接读 BSON 列）
./scripts/reconcile archive-list
./scripts/reconcile archive-run --archive data/long_archive \
    --key GSB1109-PERSONAL-62277 --shift alpha-four-receipts \
    --bson-receipts --evidence data/evidence/e1_attribution.json --gap R2:R3

# 为某个仍可行去向出具完整对账单（每个可行世界一份，含顺序与证据核验）
./scripts/reconcile statement --case data/cases/single_device.json --out reports/statements
```

Python API：

```python
from reconcile import LongArchive, solve, render_result
archive = LongArchive.load("data/long_archive")
case = archive.load_bundle("GSB1109-PERSONAL-62277", "alpha-four-receipts",
                           from_bson_receipts=True)
result = solve(case, [{"kind": "attribution", "receipt": "R2",
                       "point": "jia/p501"}])
print(render_result(result, gap_pairs=[("R2", "R3")]))
```

## 题面结论核对（demo 全部断言通过）

四收件 `R1..R4` 归档毫秒 `0,1,1,2`；甲原时刻 `501,1501`（许可 `+0/-2`），
乙原时刻 `499,1499`（许可 `+0/+2`）。

| 证据状态 | 可行解释 | 结论 |
|---|---|---|
| 无补证 | 4 份：甲+0/乙+0 下两种 R2/R3 互换；甲-2/乙+2 下两种 R2/R3 互换 | 全未定；但 R1 校正时刻恒为 499µs、R4 恒为 1501µs |
| 只改一台（甲-2 乙+0 或甲+0 乙+2） | 0 份 | 毫秒类争抢一类、空出另一类（R4 无 2ms 或 R1 无 0ms） |
| E1：R2=甲501 | 1 份 | R1=乙499，R2=甲501，R3=乙1499，R4=甲1501；校时均 +0；间距 R3-R2=998、甲1501-乙1499=2 |
| 撤回 E1 | 4 份 | 恢复未定，原档不变 |
| 仅 T1：R3-R2=998 | 2 份 | 甲+0/乙+0 与甲-2/乙+2 各剩一份 |
| 仅 T2：甲1501-乙1499=2 | 2 份 | 校时确定为两台 +0；R2/R3 两个 1ms 收件仍可互换 |
| T1+T2 | 1 份 | 唯一确定 R2=甲501、R3=乙1499（及全部对应/时刻/间距） |
| E1+矛盾票（R3-R2=0） | 0 份 | 整批无解，诊断给出冲突票满足计数 |

600/700 单机案例（许可 `+0/+100`，两张依序 1ms 收件 `Q1,Q2`）：

- 对应唯一确定 `Q1=丁600, Q2=丁700`（顺序约束），但校时两可 → 实际时刻
  `(600,700)` 或 `(700,800)`，属于“对应已确定、单个时刻未知”；
- 有向间距 `Q2-Q1` 恒为 `+100µs`（同设备校时抵消）；
- 把跨校时混算才得到的 `200µs` 差值票送入，引擎判整批无解，不会混算。

隔离性：长档中 `GSB1109-PERSONAL-62277/gamma-600-700`（丁）与
`GSB1109-OTHER/beta-isolated-device`（丙）按范围独立登记、分别对账；
alpha 的解释集合只含甲/乙，未参与本班的设备不出现在任何结论中，也不会把
独立班次的校时组合铺成一张大表。

## 存档格式约定

- `data/long_archive/index.json`：`业务键 -> 班次 -> base_iso / devices(许可) /
  receipt_ranges / point_ranges / bson_ranges`，范围为 JSONL/BSON 文件内的
  `{offset, length}` 字节区间；
- `receipts.jsonl`、`points.jsonl`：普通映射行（标量 + ISO 时区日期字符串）；
- `old_receipts.bson`：`bson.dumps` 拼接的普通 BSON 文档，日期列为 BSON
  UTCdatetime（有时区的 UTC 日期，由本库解码为 tz-aware datetime）；
- 所有恢复路径只依赖普通映射/标量/日期，不注册、不还原任何自定义对象。

重新生成夹具：`.venv/bin/python scripts/build_fixtures.py`。
