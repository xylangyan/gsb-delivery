# GSB1109-PERSONAL-43889 交接复核工具

本目录是“两份 HOCON 站点根配置 × 已批准改动选优”任务的可复跑复核工具与交接证据。
所有“服务实际读出哪些来源”的结论都由仓库内原始 `ruby-hocon`（1.4.0，`../lib`）的
`ConfigFactory.parse_file` → `Config#resolve(ConfigResolveOptions.defaults)` 产出，
未修改库的 resolve 规则。

## 文件

- `resolve_probe.rb` — 真实 Config 解析探针；每个「站点 × 环境」一个全新 Ruby 进程
  （该 gem 在进程启动时一次性快照 `ENV`，多环境必须分进程注入），输出 JSON 来源表。
- `optimizer.rb` — 材料加载、操作应用（`ConfigDocument` 保格式改写赋值 / include / 建文件）、
  依赖与同组约束、全组合枚举、成本最小选优、双根×全环境来源断言、报告生成。
- `selftest/bundle/` — 完整复刻题面拓扑的最小实例（共享片段 + 云区根 + 机房根 +
  可选源变量 + 7 条审批操作 + 环境矩阵 + 需求断言），字段即真实材料包的规范 schema 参考。
- `selftest-report.md` / `selftest-result.json` / `selftest-run.log` — 自检证据
  （两个题面伪解均被真实解析证伪；最省为成本 3 的强制同组对）。
- `run-real.sh` — 对真实题目录执行 `inventory` / `solve` / `selftest` 的入口。

## 快速自检（无需题目录、无网络）

```bash
/Users/guo/.local/share/mise/installs/ruby/4.0.7/bin/ruby gsb-handoff/optimizer.rb --selftest
# 或：./gsb-handoff/run-real.sh selftest
```

约 20 秒，退出码 0；重新生成 `selftest-report.md`。

## 对真实材料包出交接单

```bash
Q=/Users/guo/Documents/GSB/1109/batches/personal-110-20261202/control/questions/GSB1109-PERSONAL-43889
RUBY=/Users/guo/.local/share/mise/installs/ruby/4.0.7/bin/ruby

# 1) 盘点真实文件、审批记录字段、站点根与环境场景（只读 JSON）
$RUBY gsb-handoff/optimizer.rb --inventory --bundle-dir "$Q"

# 2) 选优 + 真实解析复核（源名/路径按 inventory 与题面替换）
$RUBY gsb-handoff/optimizer.rb --bundle-dir "$Q" \
  --remove-source <云区待移除源> --keep-source <第三任务仍需的源> \
  --cloud-root <云区根相对路径> --idc-root <机房根相对路径> \
  --cloud-path <云区来源路径> --idc-path <机房来源路径> --task3-path <第三任务路径>
```

产物：`gsb-handoff/bundle-result.json`（全部组合与可行集）、
`gsb-handoff/generated-handoff.md`（最省改动 + 各环境实际来源表）。

若真实审批表/配置的字段名与规范 schema 不同，`--inventory` 会输出启发式分类结果；
加载器对 `id/op_id`、`cost/price`、`requires/depends_on`、`sites[].scenarios[].env`
等常见别名做了映射；HOCON 原文按 `.conf/.hocon` 与 JSON 内嵌文本自动识别。

## 判定口径

- 可行组合必须同时满足：依赖/同组约束成立；每个云区环境（含变量缺省 unset 与
  `environment.json` 的全部允许值）解析出的云区来源不含待移除源；第三任务与机房
  （按审过范围）仍持有必需源。
- 最优 = 可行组合中 `成本合计` 最小，并列取操作数少、ID 字典序。
- 注意本 ruby-hocon 对缺失 `include` 静默放行，因此一律以 resolve 后的来源值断言为准。
