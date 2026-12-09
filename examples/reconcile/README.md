# GSB1109-PERSONAL-62420 示例收件

本目录是 `xbrl.reconcile` 的可复现场景夹具，逐句对应任务描述中的财务事实核对要求。

## 一键运行

在仓库根目录执行：

```shell
.venv/bin/python examples/reconcile/run_demo.py \
    --workdir workdir/gsb1109-62420-demo
```

或使用包入口：

```shell
.venv/bin/python -m xbrl.reconcile demo --workdir workdir/gsb1109-62420-demo
```

本次夹具的一份已生成报告样例保存在 `sample-report.md`（由上述命令的同一份代码产出）。

产物：

- `out/reconciliation.json` / `out/reconciliation.md`：全量结构化结果与中文核对报告。
- `out/demo-report.md`：含同名异义、隔离、流量/余额、精度共存、冲突源、状态来源、单位、旧账对照、台账重开、影响闭包与局部性证据的完整报告。
- `store/`：`annual-2025-signed`、`quarterly-2025-q4`、`archive-balances` 三本可独立重开的版本化账簿（`events.jsonl`、`revisions/rev-*/manifest.json` 带 SHA-256 封存）。
- `index/records.sqlite3`：记录索引；`impact.json`：新签影响闭包；`locality-evidence.json`：无关封存 0 / 2,000 / 20,000 条三档探针。
- `archive_unrelated/shard-*.jsonl`：十倍无关封存语料分片。
- `evidence.json`：全部关键数字与产物路径。

## 夹具与题面条款对照

| 题面事实 | 文件 | 预期行为 |
| --- | --- | --- |
| 两项事实同名（中文标签均为“营业收入”），一项按期间计、一项是某日余额，批准分类中 QName 不同 | `tickets/T-ANNUAL-001.xml` 中 `fin:Revenue`（duration）与 `fin:RevenueAtDate`（instant）；`catalog.json` | 按获批 QName + periodType 分成流量结果与余额结果，不因同名合并 |
| 错误来件把瞬时上下文配给收入概念 | `tickets/T-BAD-CTX-001.xml`（`fin:Revenue` + `instant:2025-06-30`，事实 `F-BAD-REV`） | 进入 `quarantine`，代码 `context_period_mismatch`，保留原票/事实 id/原因，不参加任何小计 |
| 旧账把三类当作一组相加 | `legacy/old_ledger.jsonl`（收入流量、收入余额、成本三类，合并 2,804,000） | `audit_legacy_ledger` 复现旧合并额并按 QName/periodType 重切分桶 |
| 复合单位带除数 | `T-ANNUAL-001.xml` 的 `usdPerShare`（`iso4217:USD / xbrli:shares`，`F-ANNUAL-EPS=12.50`） | 单位签名保留分子/除数；比率单位不与 `iso4217:USD` 金额相加 |
| 两份重复交报使用不同 decimals | `tickets/T-DUP-A.xml`（`F-DUPA-REV=1234000`, d=-3）与 `T-DUP-B.xml`（`F-DUPB-REV=1234001`, d=0），`duplicate_group=DUP-REV-2025`；年度稿 `F-ANNUAL-REV` 同坐标 | 三观测区间交集为 `[1234000.5, 1234001.5]`，状态 `coexisting`，重复坐标只计一个规范值 |
| 独立事实精度范围无交集，标出具体冲突源 | `tickets/T-Q3-A.xml`（`F-Q3A-RETAIL=100000`, d=2，区间 `[99999.995,100000.005]`）与 `T-Q3-B.xml`（`F-Q3B-RETAIL=102000`, d=-3，区间 `[101500,102500]`），带维度 `fin:SegmentAxis=fin:RetailSegmentMember` | 状态 `conflict`，`conflicts[].sources` 列出两张原票、事实 id、报告值与各自区间；该单元计入冲突标记且“剔除冲突后”为 0 |
| 空、明确 nil、真零各保来源 | `T-ANNUAL-001.xml`：`F-ANNUAL-NIL`（`xsi:nil="true"`）、`F-ANNUAL-EMPTY`（空元素）、`F-ANNUAL-ZERO=0`（d=2） | `state_sources.nil/empty/true_zero` 分别保留原票与事实 id；nil/空不产生数值小计行，真零计入 0 |
| 已签年度旧稿、季度补版、归档余额分别重开 | `T-ANNUAL-001.xml` + `T-ENTITY-E2.xml` → `annual-2025-signed`；`T-Q4-SUPP-001.xml` → `quarterly-2025-q4`；`T-ARCH-BAL-2024.xml` → `archive-balances`（2024 时点） | 三本独立建簿、签封、重开并产生新草稿修订；封存摘要校验通过，事件日志互不影响 |
| 新签只影响实际相连实体、语义分组、相关期间 | `catalog.json` 的 `entity_links`（E-DEMO-001 合并 E-DEMO-002）与 `semantic_groups`；年度 2025 包含 Q3/Q4 与 2025-12-31 时点；2024 归档无关 | 变更闭包含 E1/E2、`SG_FLOW_REVENUE` 内两个概念、5 个 2025 期间，共 9 条记录；排除 2024 归档与无关实体/概念 |
| 无关封存资料增十倍时读取与峰值内存受涉及记录所限 | 演示探针生成 0/2,000/20,000 条 `E-ARCH-*` 旧期间记录入索引与 JSONL 分片 | 三档作用域触达恒为 9 行，峰值内存持平（见 `locality-evidence.json`） |

## 只用引擎核对自己的收件

准备一个目录，内含 `inbox_manifest.json`（可选）、若干 XBRL 实例与 `catalog.json`，然后：

```shell
.venv/bin/python -m xbrl.reconcile run \
  --inbox /path/to/inbox \
  --catalog /path/to/catalog.json \
  --out /path/to/out
```

目录与字段契约见 `docs/reconcile.rst`。
