# 结算服务（settlement）

基于 Ion 文本/二进制原票的财务结算补账与查询服务，运行在仓库自带的
`amazon.ion` Python 实现之上。

## 能力概览

- **原票接收与校验**：逐次以真实 Ion 文本和二进制解析，保留 Decimal 分位
  精度与负零符号；校验门店、费用类别两张已签小计与明细抵平，成对冲销必须
  净额为零；同一 `voucher_id` 指纹不同一律拒收（同号不代表同一张纸）。
- **补账规划与过账**：客户端可实际提交补单、幂等重试并重开历史期间。规划器
  在每次过账都不超审批余量的前提下，给出费用最低的实收明细顺序。
- **可区分的三种结果**：
  - `PLAN_OK`：期末可满足，且存在每次过账均被认可的顺序，方案已落账；
  - `PLAN_INFEASIBLE`：期末审批余量为负，任何选择都无法成立，附缺口明细；
  - `PLAN_UNAUTHORIZED`：期末可以满足，但受更正链先后约束，没有任何顺序能
    保证过程中每笔都被认可，附首个受阻笔与当时余量。
- **幂等与丢包**：同一 `request_id` + 载荷指纹的重试只返回既有结果，确认回包
  丢失不会重复记账；同号不同载荷返回冲突错误。
- **封版与重开**：期间可封版，封版期拒绝新过账；重开后可继续补账。
- **持久化与恢复**：长度前缀帧的只追加 WAL + 原子快照，组提交一次 fsync；
  半截尾帧自动截断，未终结事务在重启时回滚；快照后旧版本余额与新余额均可查。

## Ion 数据约定

### 原票

```ion
voucher::{
  voucher_id: "V001",
  period: "2026-11",
  received_at: 2026-12-01T10:00:00Z,
  store_subtotals: signed::{ STORE_A: 100.00, STORE_B: -0.00 },
  category_subtotals: signed::{ CATERING: 40.00, TRAVEL: 60.00 },
  lines: [
    line::{
      line_id: "V001-1",
      voucher_id: "V001",
      store: "STORE_A",
      category: "CATERING",
      approved: 30.00,            // 可选，null.decimal 表示无独立审批额
      actual: 29.90,
      fee: 1.50,
      reversal_of: null.string,   // 成对冲销时互相指向对方 line_id
      corrects: null.string       // 更正链：本笔必须晚于被更正笔过账
    }
  ]
}
```

### 补单请求

```ion
backfill_request::{
  request_id: "R1",
  period: "2026-11",
  required: [ line::{ ... } ],
  option_groups: [
    option_group::{
      group_id: "G1",
      options: [
        option::{ option_id: "O1", fee: 2.00, lines: [ line::{ ... } ] }
      ]
    }
  ]
}
```

方案组每组可跳过或选一个选项；规划器枚举全部组合，先过滤期末不成立者，再
在可行集合中取总费用最低（同费用取过账笔数更少）的方案。

## 审批余量语义

- 带 `approved` 的笔：先补充批准金额、再消耗实际费用，余量增量为
  `approved - actual`。
- `approved` 为 `null.decimal` 的笔：只按实际费用消耗，增量为 `-actual`；
  负实际费用（退款/冲销）回补余量。
- 任何一笔过账后账户余量不得为负，否则该顺序不被认可。
- `corrects` 形成的先后约束始终生效，规划器只在约束内搜索可行顺序。

## 编程接口

```python
from decimal import Decimal
from settlement import LedgerService

service = LedgerService("./ledger-data")
service.ingest_voucher(open("voucher.ion", "rb").read())  # 文本或二进制
service.set_opening_balances("2026-11", {("STORE_A", "CATERING"): Decimal("100.00")})

result = service.submit_backfill(open("request.ion", "rb").read())
result["status"]            # PLAN_OK / PLAN_INFEASIBLE / PLAN_UNAUTHORIZED
service.submit_backfill(payload)  # 同 request_id 重试，idempotent_replay=true

service.close_period("2026-11")
service.reopen_period("2026-11")

service.get_balance("STORE_A", "CATERING")
service.get_balance_at_version("STORE_A", "CATERING", version=3)
service.history()
service.create_snapshot()
```

## 命令行

```bash
python -m settlement.cli --store ./ledger-data voucher  --file ticket.ion
python -m settlement.cli --store ./ledger-data opening  --period 2026-11 --balance S1:C1:100.00
python -m settlement.cli --store ./ledger-data submit   --file request.ion [--binary]
python -m settlement.cli --store ./ledger-data retry    --file request.ion
python -m settlement.cli --store ./ledger-data close    --period 2026-11
python -m settlement.cli --store ./ledger-data reopen   --period 2026-11
python -m settlement.cli --store ./ledger-data query balance  --store S1 --category C1
python -m settlement.cli --store ./ledger-data query version  --version 3 --store S1 --category C1
python -m settlement.cli --store ./ledger-data query request  --request-id R1
python -m settlement.cli --store ./ledger-data snapshot
```

## 持久化格式

- `ledger.ion.bin`：WAL。每帧为 4 字节大端长度 + 二进制 Ion 负载；单事件帧
  负载是 struct，组提交帧负载是同组事件的 list。崩溃留下的半截帧按长度前缀
  精确截断，已完整落盘的帧不丢。
- `snapshot.ion`：单个二进制 Ion 文件，`os.replace` 原子落盘，包含截至
  `last_seq` 的余额、原票、条目与请求结果；快照后只重放其后的 WAL 帧。
- 每个事件带单调逻辑 `seq`，WAL 压实后字节偏移变化也不影响重放判定。
- 组提交只在整组 fsync 成功后对内存生效；重启时没有终结事件的请求条目会被
  反向冲回，客户端凭原请求重试即可继续。

## 性能与内存

- 过账以请求为组提交：大批明细一次序列化、一次 fsync。
- WAL 读取按 64 KiB 块流式扫描，快照与压实均不整文件驻留内存。
- 指纹使用规范结构的确定性文本哈希，避免逐笔启动 Ion writer。
- 测试场景（20 门店 × 10 费用类、2000 行大批、40 次交错 5 行更正）下，更正
  p95 完成耗时远低于重办整批的 40%，`tracemalloc` 测得新增峰值低于 128 MiB。

## 测试

```bash
.venv/bin/pytest tests/test_settlement_*.py
```

- `test_settlement_ion_fidelity` / `test_settlement_fidelity_e2e`：文本与二进制
  逐次保真、负零、两张小计、补账前后精度。
- `test_settlement_validation`：小计、冲销、更正环、同号异纸。
- `test_settlement_planner`：三种结果区分、最小费用、认可顺序。
- `test_settlement_ledger`：幂等、丢包、封版重开、快照、崩溃回滚、版本查询。
- `test_settlement_cli`：命令行端到端。
- `test_settlement_performance`：p95 比例、128 MiB 内存上限、流式 WAL。
