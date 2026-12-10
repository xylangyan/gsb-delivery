# 接件台批次盘点与配额档位求解（GSB1109-PERSONAL-62439）

本目录在 rsolr 3.0.0 之上新增了 `RSolr::Intake` 接件台子系统，把题面的“接件台 / 票 / 条件键 / 档位 / 签单总额 / 受理回执 / 接件版本 / 对账”落成可执行、可测试的 Ruby 实现，并用一份与题面叙事完全一致的规范数据 `data/intake_batch_62439.json` 跑出两套容量下的真实传输回执与最低费用配置。

## 题面要求与实现对应

- 带空格的词、汉字、重复同名条件，且地址/正文各有字节配额：`RSolr::Intake::Codec` 直接复用 rsolr 的 `RSolr::Uri.params_to_solr`（即 `URI.encode_www_form`）编码——空格为 `+`、UTF-8 汉字按字节百分号编码、重复键按出现顺序保留；`Route` 按实际编码串计 `bytesize`，`Receiver` 对实际收到的地址/正文字节解码并逐对还原原值、重复次数与顺序（`round_trip_ok`）。
- 每个条件键的地址出现次数上限与档位费用、每批每键只签一个档位、全批费用不超过签单总额、未用满也计全档：`Tier` / `TierCatalog` / `Planner` 枚举每个键的一个档位组合（本数据 3 键 × 3 档 = 27 种），只保留“预算内且每张票都存在合法路由”的配置，取费用最小者。
- 两张票分别需要给不同键提档、两个提档一起超预算：原容量下求解结果为 `T-003` 需把 `cat` 从 `cat-base`（cap 2 / 费 10）提到 `cat-up`（cap 4 / 费 30，加价 20），`T-004` 需把 `tag` 从 `tag-base`（cap 2 / 费 8）提到 `tag-up`（cap 4 / 费 26，加价 18）；全批最低可交配置 `cat-up + tag-up + kw-base` = **68**，预算 **60**，超限 **8**，因此原容量没有预算内的共同可交批次。
- 提高正文容量后两张票可在旧预算内送达：正文配额 200 → 260 后，基础档（三键均 base，合计 **30**）即可让 6 张票全部合法路由并被接件机受理，预算余量 30。
- 最低费用配置、每张真实传输结果、原容量/扩容两套受理回执：`bin/intake-desk run` 生成 `reports/GSB1109-PERSONAL-62439/` 下的 `answer.json`、`plan_original.json`、`plan_expanded.json`、三套 `receipts_*.json` 与按票拆分的回执、`ledger.json`、`RECEIPTS.md`。
- 没有共同可交批次时可查相关原票与实际超限值：原容量回执中 `T-003`/`T-004` 为 `rejected`，违规为 `body_bytes actual=231 limit=200 excess=31`；`answer.json` 的 `original_capacity.affected_tickets` 与 `plan_original.json` 的 `single_ticket_requirements` 给出提档键、档位差值与所需边界路由。
- 同版本大量重复取件保持原受理结果且不重发已确认请求：`Ledger` 以 `(version_id, 内容指纹)` 索引回执；`Desk#fetch` / `#repeat_fetch` 命中台账即返回原回执副本（`replayed=true`，同一 `receipt_id`），不经过传输层。规范演示对 `T-002` 重复 10 次、对被拒收的 `T-003` 重复 3 次：唯一实际发送 12 次（v1/v2 各 6），重复命中 13 次，重复发送 0 次。
- 换版后已发请求仍可对账、受配额影响结果可查新状态：`v1`（原容量 200B）与 `v2`（扩容 260B）台账并存；`Ledger#reconcile(ticket_id)` 返回跨版本回执链，`T-003`/`T-004` 为 `v1 rejected -> v2 accepted`，旧受理号在换版后仍可按 `receipt_id` 查到。

## 运行方式

```bash
# 校验规范数据并打印目录/票数/计数
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby bin/intake-desk validate

# 只看某容量的求解 JSON（原容量不可交时退出码为 1，便于脚本判断）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby bin/intake-desk plan --profile original
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby bin/intake-desk plan --profile expanded

# 端到端执行并写出全部回执/报告（默认读取 data/intake_batch_62439.json，
# 默认输出 reports/GSB1109-PERSONAL-62439/）
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby bin/intake-desk run
# 也可指定任意规范与输出目录：
bundle exec ruby bin/intake-desk run --spec /path/to/batch.json --out /path/to/out
```

直接执行 `./bin/intake-desk ...`（shebang 走 `env ruby`）同样可用。测试：

```bash
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec rspec spec/intake
```

`spec/intake/` 共 21 个示例，覆盖编码往返、求解最优性与叙事数值、接件机回执、台账去重与跨版本对账、CLI 与报告落盘。

## 线协议与路由约定（intake-wire/1）

每张票是一个有序的 `[key, value]` 条件流（允许同一键交错重复）。路由在一个边界 `b` 处切分：前 `b` 个条件进入地址查询串，其余进入正文 form 串；两段都用 `application/x-www-form-urlencoded; charset=UTF-8` 编码。因此接件机把实际收到的两段字节分别 `decode_www_form` 后顺序拼接，即可无歧义还原原始有序条件流——原值、重复次数与顺序都不丢失。求解器在所有边界中选择满足档位上限与双字节配额、且两段字节最均衡的路由；无合法路由时选择违规最小的尽力路由，由接件机出具权威拒收回执与逐项超限值。

## 规范数据 JSON 结构（可替换为任意批次）

```json
{
  "batch_id": "任意批次号",
  "budget": 60,
  "profiles": {
    "original": { "address_bytes": 300, "body_bytes": 200 },
    "expanded": { "address_bytes": 300, "body_bytes": 260 }
  },
  "keys": [
    { "key": "cat", "tiers": [
      { "id": "cat-base", "cap": 2, "fee": 10 },
      { "id": "cat-up", "cap": 4, "fee": 30 }
    ] }
  ],
  "tickets": [
    { "id": "T-001", "pairs": [["cat", "图书"], ["kw", "科幻 小说"]] }
  ],
  "duplicate_demo": [ { "ticket_id": "T-002", "repeats": 10 } ]
}
```

库入口：`require 'rsolr/intake'`（或 `require_relative 'lib/rsolr/intake'`）。主要类：`RSolr::Intake::BatchSpec`、`TierCatalog`、`Planner#plan(profile_id, budget:)`、`Route`、`Receiver`、`Receipt`、`Ledger`、`Desk`、`Runner`、`Report`、`CLI`。

## 本次配置与结果速查

- 原容量（地址 300B / 正文 200B），当前签单为基础档（费用 30 ≤ 60）：6 张票真实传输结果为 4 受理、2 拒收；两张提档票的尽力路由均为边界 4、地址 147B / 正文 231B，正文超配额 31B。
- 原容量无视预算的最低全批可交配置：`cat-up(30) + tag-up(26) + kw-base(12) = 68`，6 张票在原配额下全部可受理（两张星票路由边界 5、地址/正文各 189B）；费用超签单总额 8，故不可提交。该对照回执见 `receipts_original_required_upgrade.json`。
- 扩容正文（260B，地址配额不变）后的最低可提交配置：三键基础档合计 **30**；6 张票全部 `accepted` 且 `round_trip_ok=true`。

## 产物清单（`reports/GSB1109-PERSONAL-62439/`）

- `answer.json`：最终答案——两容量的最低配置、费用、超限值、受影响原票、跨版本状态链。
- `plan_original.json` / `plan_expanded.json`：完整求解结果（全部 27 种档位组合的搜索统计、每张票的边界路由、字节数、违规项、单票提档分析）。
- `receipts_original.json`：原容量基础签单下每张票的真实受理回执（含实际线串、字节计量、解码重建）。
- `receipts_original_required_upgrade.json`：原容量 + 双提档对照（证明提档可单独/共同送达但超预算）。
- `receipts_expanded.json`：扩容后最低费用配置下的 6 张受理回执。
- `receipts_original/`、`receipts_expanded/`、`receipts_original_required_upgrade/`：按票号拆分的单张回执。
- `ledger.json`：版本台账统计、重复取件演示、跨版本对账与传输计数。
- `RECEIPTS.md`：面向人的中文回执与结论报告。

## 测试说明

- `spec/intake/` 为本次新增测试，全部通过（21 examples）。
- 仓库原有可离线运行的单元规格（`spec/api` 中除依赖 `nokogiri` 的 `xml_spec`、依赖 `activesupport` 的一条 indifferent-access 用例外，以及 `spec/lib`）保持通过；`spec/integration` 需要 Docker 中的 Solr，属仓库原有集成测试，与本次改动无关。
