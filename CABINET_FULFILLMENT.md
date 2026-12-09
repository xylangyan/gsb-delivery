# GSB1109-PERSONAL-62414 双柜 ISBN 登记与跨馆批签兑现系统

本目录在 `python-stdnum` 快照上新增一个自包含领域包 `cabinet_isbn/`，把题面中的
旧柜（只收 ISBN-10）/新柜（收 ISBN-13，含 978）、书版冲突、跨馆批签、按票兑现、
同号/整批许可相冲登记、撤票闭包与五万无关书目的局部性要求，实现为可运行、可测试、
可独立复验的系统。ISBN 校验与 10↔13 转换直接复用仓库的 `stdnum.isbn`。

## 一键复验

```bash
# 1) 17 项逐条验收检查（不写产物，退出码 0 即全过）
.venv/bin/python -m cabinet_isbn.cli verify

# 2) 重新生成全部演示产物到 demo-output/
.venv/bin/python -m cabinet_isbn.cli demo --out demo-output

# 3) 25 个 pytest 用例（本快照 venv 未装 pytest-cov，需覆盖 setup.cfg 的默认 addopts）
.venv/bin/python -m pytest tests/test_cabinet_isbn.py -o addopts="" -q
```

`demo-output/verification.json` 是最近一次完整运行的验收回执（17/17），
`demo-output/DEMO_SUMMARY.md` 是场景矩阵，`demo-output/demo-evidence.json` 是机器可读汇总。

## 题面条款 → 实现与证据

| 题面要求 | 实现位置 | 可核对证据 |
| --- | --- | --- |
| 旧柜只收 ISBN-10，新柜收 ISBN-13 | `cabinet_isbn/numbers.py`（世代枚举 + `CABINET_ACCEPTED_GENERATIONS` + `cabinet_accepts`） | `tests/test_cabinet_isbn.py::test_cabinet_generation_gates`；状态矩阵 `R-ST-WRONGCAB= cabinet_format_rejected` |
| 校验通过且可互转的号码对被两个来源登记到不同真实书版；出版者字面相同 | `numbers.inspect_number` 的 `canonical_key`（10/978 同类）；`lists.classify_registration` 的全局号类→书版索引 | 主场景 `R-TRAP-OLD(1-85798-218-5, SRC-A, ED-JIA, 旧柜)` 与 `R-TRAP-NEW(978-1-85798-218-3, SRC-B, ED-YI, 新柜)`，出版者字面均为“青梧出版传媒有限公司”；两者状态均为 `edition_conflict`，冲突书版 `[ED-JIA, ED-YI]` |
| 只有可证的 979 新号 | `numbers.py` 对 979 归为 `ISBN13-979`、`companion_compact=None`；`evidence.check_evidence` | 夹具 `R-979=9791234567896`（校验位由 `stdnum.ean` 计算），状态 `ready`，经 `T-979/BG-QW` 兑现 `RES-979`；A02 断言 `to_isbn10` 抛 `InvalidComponent` |
| 登记含签发源、稳定书版号、具体柜台、日期、原始号码 | `models.Registration`（五字段 + 证据） | 全部夹具与 `demo-output/main/*.json` |
| 两柜分别重开实际可领名单；格式合法/证据充分/缺证/书版冲突各有明确状态 | `lists.reopen_cabinet_list`；`models.EntryStatus` 五态（`invalid_isbn`、`cabinet_format_rejected`、`missing_evidence`、`edition_conflict`、`ready`），同时保留 `format_valid/evidence_sufficient/conflict_edition_ids` 谓词与原因 | `demo-output/main/old-cabinet-list.*`、`new-cabinet-list.*`；`demo-output/cases/status-matrix/` 七条目覆盖全部五态；A04/A09 |
| 两份并列真实名单各有版本与凭据 | `lists.CabinetList`（内容 SHA-256 内容寻址版本 + HMAC-SHA256 `ListCredential`）；`ListAuthority.verify_list` | A05/A05b（篡改即验签失败）；`demo-output/authority.json` 给出演示密钥；测试 `test_two_lists_have_distinct_versioned_credentials` |
| 批准批签有明确可联用来源与适用书版 | `models.BatchGrant.approved_sources/applicable_editions/signing_source_id`；`grants.validate_ticket` 逐项校验，越界整票拒绝 | `BG-QW` 双源双版；`cases/scope-violation`（`R-SV-INTRUDER` 来源越界 → `rejected_atomically`，A10） |
| 某些馆方允许同一书版在几个获准来源里选其一 | `models.LibraryPolicy.source_selection="any_approved"`；`planner._candidates_for` + `source_choice` 选项，按批签来源顺序确定性选一 | `cases/source-choice`：`LIB-CH` 政策下 `RES-CHOOSE` 选定 `SRC-C1/R-CH1`，`T-CH2` 为 `alternative_not_selected`，不登记冲突；A11 |
| 一份跨馆批签涵盖的全部清单按票一起兑现 | 票为原子清单：scope 任一失败→整票 `rejected_atomically`；含不可领条目→整票 `blocked_not_claimable`；求解器强制“触票即整票消费”闭包 | 主场景 `T-TRAP-A/B` 整票阻断；`T-QW-CO` 双号合发票整票 committed；`test_ticket_with_out_of_scope_source_is_rejected_atomically` |
| 一个合法编号只对应实际同一书版；只有互转且与签源身份相合的旧新号可合发 | 号类规范化 + 书版冲突阻断；`planner._build_coissue_options` 要求：同 `canonical_key`、世代为 10↔978、两登记同源、该源等于批签 `signing_source_id`、同书版 | 合法：`RES-QW-CO` 由 `R-QW-OLD+R-QW-NEW`（同 `SRC-QW`=签源）合发；非法：`cases/coissue-rule`（可互转但 `SRC-X≠SRC-Y≠SRC-BOARD`）登记 `coissue_identity_mismatch` 并拒绝；A14 |
| 旧汇总在几份跨馆批签同启时把甲版书发到乙版预约名下 | `legacy.legacy_cross_aggregate` 复现旧缺陷（按互转号+同字面出版者合并，取较晚书版名、从旧柜取 ISBN-10 发货） | `demo-output/main/legacy-comparison.md`：`RES-YI(ED-YI) ← R-TRAP-OLD(真实 ED-JIA)`；新计划绝不使用陷阱条目（A08） |
| 正式成品在共同合法名单里兑现最多完整预约 | `lists.ready_registration_ids` 共同合法池；`planner._solve_max_complete` 精确 DFS 最大基数选择（MRV + 分支界 + 确定性平局），预约数量需整单满足，不产生部分预约 | 主场景 2/4（两个陷阱预约不可兑现）；`test_shared_registration_capacity_yields_max_one_complete`；争号场景 2 需求只兑现 1；A06/A12/A13 |
| 分别可办、合发却争用同一号或整批许可时登记实际相冲 | `planner._scan_conflicts`：跨票同号类（同书版）→ `number_contention`；共用 `exclusive_whole_batch` 批签 → `batch_permission_contention`；记录当事方、号码、书版、来源、柜台与各方 `solo_feasible`，并标注最大方案胜出/让位票 | `cases/number-contention/`（`CF-NUMBER-001`：合发票 `T-NC-CO` 与单票 `T-NC-SOLO` 争 `9787302123453`，各自 solo 均 PASS）；`cases/grant-contention/`（`CF-GRANT-001` 争 `BG-WHOLE`）；各目录 `solo-evidence.json` |
| 撤票只影响真的有关书和预约 | `Planner.withdraw_ticket` 只经 `InventoryLedger.registration_ids_for_ticket` 票索引取闭包，回退该票兑现的预约、标记条目 withdrawn、票置 withdrawn；撤后重算计划 | A15：撤 `T-WD` 恰影响 3 册（`R-WD-CO-O/N,R-WD-979`）与 2 预约（`RES-WD-CO,RES-WD-979`）；`T-OTHER/RES-OTHER/R-OTHER` 原样且撤后仍兑现 |
| 五万无关书目时局部撤票不增长独立清册实际读量和内存 | `ledger` 主字典 + 柜/版/源/票/号类索引；撤票路径无全扫；`scenario.locality_probe` 用 `ReadCounters` 与 `tracemalloc` 在 N=100/1000/50000 下测量 | `cases/withdrawal-locality/locality-evidence.json`：三档 `records_inspected=3`、`unrelated_inspected=0`、`scans=0`、撤票峰值约 1.2 KiB 恒定；A16 与 `test_locality_probe_reads_are_constant_to_50k` |

## 领域模型速览

- `Registration`：`registration_id, raw_number（原始号码）, source_id（签发源）, edition_id（稳定书版号）, cabinet_id（CAB-OLD/CAB-NEW）, registered_at（日期）, publisher_literal（登记出版者字面）, evidence[]`。
- `IssuanceEvidence`：签发凭据，封印为 `SHA-256(证据ID|源|号码|日期|类型)`；校验同时核对源身份与号码身份类。
- `BatchGrant`（批准批签）：`signing_source_id`（签源身份）、`approved_sources`（可联用来源，显式）、`applicable_editions`（适用书版，显式）、`scope_libraries`（跨馆范围）、`exclusive_whole_batch`（单一整批许可）。
- `Ticket`（票）：一张票对应一份完整清单 `registration_ids` 与一个批签；`choice_group_id` 标记“同书版多来源二选一”的替代票组（组内不互报冲突）。
- `Reservation`：只按 `edition_id` 下单；`source_id` 可固定来源；`coissue=True` 要求旧新号合法合发；`quantity` 需整单满足。
- 输出：`PlanResult`（两柜版本化名单、票结果、兑现明细、未兑现原因码、冲突登记、指标）与 `WithdrawalResult`。

## 用自己的数据调用

```python
from cabinet_isbn.ledger import InventoryLedger
from cabinet_isbn.models import BatchGrant, Registration, Reservation, Ticket
from cabinet_isbn.planner import Planner
from cabinet_isbn.evidence import make_evidence
from cabinet_isbn.numbers import CABINET_OLD, CABINET_NEW

ledger = InventoryLedger()
ledger.add_registration(Registration(
    registration_id="R1", raw_number="1-85798-218-5",
    source_id="SRC-A", edition_id="ED-1", cabinet_id=CABINET_OLD,
    registered_at="2026-12-01", publisher_literal="某出版者",
    evidence=[make_evidence("E1", "SRC-A", "1-85798-218-5", "2026-11-01")],
))
grant = BatchGrant("G1", "批签", "SRC-A", ["SRC-A"], ["ED-1"], ["LIB-1"], "2026-12-01")
ticket = Ticket("T1", "G1", "LIB-1", ["R1"], "2026-12-02",
                fulfills_reservation_id="RES1")
ledger.attach_ticket("T1", ["R1"])
reservation = Reservation("RES1", "LIB-1", "ED-1", source_id="SRC-A")

plan = Planner(ledger, {"G1": grant}).plan([ticket], [reservation], case_id="my-case")
print(plan.metrics, [f.reservation_id for f in plan.fulfillments])
```

名单 JSON 可交给 `cabinet_isbn.lists.ListAuthority(secret).verify_list(data)` 独立验签；
`python -m cabinet_isbn.cli demo --out <dir>` 会把所有场景的 JSON/Markdown 报告落盘。

## 目录

- `cabinet_isbn/numbers.py`：ISBN 身份类、世代与柜台收号闸门（基于 `stdnum.isbn`）。
- `cabinet_isbn/evidence.py`：发行证据封印与核验。
- `cabinet_isbn/ledger.py`：带读量计数的索引式独立清册。
- `cabinet_isbn/lists.py`：两柜名单重开、五态分类、版本与 HMAC 凭据。
- `cabinet_isbn/grants.py`：批签结构与票范围原子校验。
- `cabinet_isbn/planner.py`：候选生成、合发规则、精确最大完整预约求解、冲突扫描、撤票。
- `cabinet_isbn/legacy.py`：旧汇总缺陷复现（仅作回归对照）。
- `cabinet_isbn/scenario.py`：全部叙事夹具、17 项验收检查、50k 局部性探针、demo 编排。
- `cabinet_isbn/reporting.py` / `cli.py` / `__main__.py`：报告渲染与命令行。
- `tests/test_cabinet_isbn.py`：25 个 pytest 用例。
- `demo-output/`：本次冻结运行的全部证据产物。
