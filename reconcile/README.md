# 收件对照核查工具（GSB1109-PERSONAL-43866）

用本地、可重复核查的方式，把 Bunny 发件端记录（确认、返回、真实尝试号）、RabbitMQ 拓扑声明与连接回执、两仓短时间窗归档总量放在一起做约束求解，回答：哪些原工单能肯定在哪个仓收到，哪些时间窗与重试核不过，以及晚补区间账后如何保留旧审阅号增量重核

## 结论速览

- 最小样（证据不全版 `minimal-ambiguous`）：3 次尝试、3 条 ack、A=1/B=1 已验账、1 条无尝试号返回
- 引擎枚举 12 个与声明/回执/先后约束相容的拓扑世界，筛出 **2 个满足全部观测的投递过程**
- `P1 A-B-N`：甲-重试1 经双主路进 A，甲-重试2 经备用进 B，乙-重试1 不可路由并对应那条无主返回 → 甲 A/B 各一件
- `P2 A-N-B`：甲-重试1 进 A，甲-重试2 落在备用生效前缺口成为返回，乙-重试1 经备用进 B → 甲只进 A、乙进 B
- 因此当前证据下只能肯定 **甲在 A 仓收到 1 件**；B 仓那 1 件在甲（第二次重试）与乙（第一次重试）之间歧义，报告附两份完整过程
- 对照用例 `minimal-strong`（切换各步回执完整）只允许 P1，结论升级为 **甲 A、B 两仓各一件均可肯定，乙可肯定未入队**
- 缺口清单锁定窗口 `W1` 与重试 `甲-重试2`、`乙-重试1`；另有 `W-UNVERIFIED` 账未独立验证被排除；晚补的 `W2`（A=3/B=1）只有聚合账，不产生工单归属

## 目录

- `bin/reconcile`：CLI 入口，仅依赖 Ruby 标准库
- `lib/reconcile/`：加载器、拓扑世界枚举、观测约束求解、归因、Markdown 报告、审阅台账
- `input/cases/`：案件与交接包（每个交接包是一个目录，含 `manifest.json` 登记的 JSON 文件）
- `reviews/<审阅号>/`：已生成的不可变审阅产物（`review.json`、`result.json`、`reconciliation.md`）
- `state/ledger.jsonl`：追加式审阅台账，带哈希链
- `spec/reconcile_spec.rb`：RSpec 规格（16 个用例）
- `scripts/demo.sh`：在独立 `.repro/` 工作目录从头复跑全流程

## 本地重复核查

```bash
# 一键干净复跑（产物写到 reconcile/.repro，不触碰 canonical reviews）
bash reconcile/scripts/demo.sh

# 或直接用 CLI 逐步执行
ruby reconcile/bin/reconcile run \
  --case reconcile/input/cases/minimal-ambiguous/case.rev1.json \
  --review-id REV-GSB1109-43866-001

ruby reconcile/bin/reconcile recheck \
  --case reconcile/input/cases/minimal-ambiguous/case.rev2.json \
  --base-review REV-GSB1109-43866-001 \
  --review-id REV-GSB1109-43866-002

ruby reconcile/bin/reconcile run \
  --case reconcile/input/cases/minimal-strong/case.json \
  --review-id REV-STRONG-43866-001

ruby reconcile/bin/reconcile verify
ruby reconcile/bin/reconcile report --review-id REV-GSB1109-43866-001
```

运行规格（使用仓库 `.gsb/Gemfile` 已装好的 rspec）：

```bash
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec rspec reconcile/spec
```

## 输入约定

- 案件 `case.json` 列出允许读取的交接包相对路径；加载器只读各交接包 `manifest.json` 的 `files` 清单，不扫描目录外或未交接的日志
- `publisher.json`：Bunny 尝试（`attempt_id`、工单、`attempt_no`、时间、sequence、`body_sha256`、confirm）与返回（`matched_attempt_id` 为 `null` 即无法对应尝试号）
- `topology.json`：交换机/队列/路由、绑定解绑步骤（`declared_at` 广播声明、`receipt.at` 连接回执，回执为 `null` 即证据缺口）、`earlier_step`/`later_step` 先后约束
- `queue_accounts.json`：窗口级仓归档总量；`verified=true` 且窗口在案件 `publisher_coverage_windows` 内才作为归属约束；未验账排除；已验但无发件摘录的窗口只登记总量

## 求解方法

1. 以尝试时刻、回执时刻、声明时刻、窗口边界为离散网格；回执缺失步骤的生效时刻枚举到相容槽位，并用先后约束过滤，得到全局拓扑世界集合
2. 每个世界对全部尝试统一应用路由策略：任一主路有效 → 同一 A 队列计一份（双主路不重复计）；主路全断且备用有效 → B；否则未入队
3. 用已验账量、返回计数（有/无尝试号关联）、确认与正文一致性筛选可行世界；同去向签名的世界合并为一个投递过程
4. 跨过程取工单仓集合的交集为“可肯定归属”，并逐尝试标注是否固定；缺口与候选重试单独成节
5. 增量重核对比新旧交接包指纹，输出新增/变更/未变包、受影响窗口与仓；旧审阅目录与 `result.json` 不改写，新审阅通过 `based_on` 与台账哈希链引用旧号

## 扩展新交接

把新窗口账放进新的交接包目录并在新的 `case.revN.json` 的 `handoffs` 中登记，然后用 `recheck --base-review <旧审阅号>` 生成新审阅；引擎不会读取案件清单之外的任何日志
