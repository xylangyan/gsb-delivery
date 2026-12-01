# Flipper 旧开关改名预排：`collect_before` → `collect_after`

本报告由原生 Flipper 1.5.0.rc2 的 `Flipper::DSL` 与 `Flipper::Adapters::Memory` 生成。每张工单均把整组 actor 作为一次 `Feature#enabled?([...])` 入参；Actor ID 逐字使用 `A`、`B`、`C`，并额外以反序整组调用对账。

运行命令：

```bash
BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby preflight/collect_rename_preflight.rb > preflight/collect_rename_preflight.md
```

## 审核结论

- 批准范围包含 `A`、`B`、`C` 时，最小显式放行数为 **1**；按“最少显式放行 → 最接近旧比例 80% → 签单 actor 顺序”的规则，选定 **`collect_after = 58% Percentage of Actors + 显式放行 C`**。
- 该计划在内存适配器上复现的三个受保护组合依次为：`(A,C)=开`、`(B,C)=开`、`(A,B)=关`，正序与反序完全一致。
- 只批准显式放行 `A`、`B` 时，枚举 404 个合法候选后 **没有任何计划能同时满足三张工单**；冲突集中在工单 3 `(A,B)=关`，它不能与工单 1 `(A,C)=开` 或工单 2 `(B,C)=开` 同时达成。

| 工单 | 受保护组合 | 旧 `collect_before` @80 | 新 `collect_after` 预排 | 新反序 | 决定是否迁移一致 |
| --- | --- | --- | --- | --- | --- |
| 工单 1 | `(A,C)` | 开（签收要求：开） | 开 | 开 | 是 |
| 工单 2 | `(B,C)` | 开（签收要求：开） | 开 | 开 | 是 |
| 工单 3 | `(A,B)` | 关（签收要求：关） | 关 | 关 | 是 |

选定配置的适配器实际值：`percentage_of_actors=58`；显式 actor 放行：`C`。

## 原生重放配置

```ruby
require "flipper"
require "flipper/adapters/memory"

flipper = Flipper.new(Flipper::Adapters::Memory.new, memoize: false)

collect_before = flipper.feature("collect_before")
collect_before.enable_percentage_of_actors(80)

collect_after = flipper.feature("collect_after")
collect_after.enable_percentage_of_actors(58)
collect_after.enable_actor(Flipper::Actor.new("C"))

collect_after.enabled?([Flipper::Actor.new("A"), Flipper::Actor.new("C")]) # true
collect_after.enabled?([Flipper::Actor.new("B"), Flipper::Actor.new("C")]) # true
collect_after.enabled?([Flipper::Actor.new("A"), Flipper::Actor.new("B")]) # false
```

反序调用分别传入 `[C,A]`、`[C,B]`、`[B,A]`；本版本多 actor 百分比桶使用 `feature_name + actors.map(&:value).sort.join` 的 CRC32，因此次序不改变百分比桶，Actor 门本身也是任一成员命中即开。

## 旧开关基线：`collect_before` 仅 80%

适配器配置：`percentage_of_actors=80`；显式 actor 放行：无。

| 工单 | 受保护 actor 组 | 正序实际决定 | 正序命中门 | 反序实际决定 | 反序命中门 | 组合 CRC32 桶 |
| --- | --- | --- | --- | --- | --- | --- |
| 工单 1 | `(A,C)` | 开 | `percentage_of_actors` | 开 | `percentage_of_actors` | 74262 |
| 工单 2 | `(B,C)` | 开 | `percentage_of_actors` | 开 | `percentage_of_actors` | 48181 |
| 工单 3 | `(A,B)` | 关 | 无开门 | 关 | 无开门 | 88928 |

三个旧结果与签收单给定的“开、开、关”一致。

## 直接复制 80% 会改变决定

若只把特性名换成 `collect_after` 并继续设置 80%，新特性名会改变 CRC32 分桶：

| 工单 | 组合 | 旧决定 @80 | 直接复制到 `collect_after` @80 | 新门命中 | 桶值 / 80% 阈值 | 结果 |
| --- | --- | --- | --- | --- | --- | --- |
| 工单 1 | `(A,C)` | 开 | 开 | `percentage_of_actors` | 70892 / 80000 | 不变 |
| 工单 2 | `(B,C)` | 开 | 关 | 无开门 | 87023 / 80000 | 改变 |
| 工单 3 | `(A,B)` | 关 | 开 | `percentage_of_actors` | 58746 / 80000 | 改变 |

直接复制后，工单 2 `(B,C)` 从开变关，工单 3 `(A,B)` 从关变开，因此不能作为迁名方案。

## 最优计划搜索与决胜

搜索空间为审批 actor 集合的全部子集乘以整数百分比 `0..100`；每个候选都使用全新的内存适配器和原生 Flipper DSL 实际重放，而不是只做哈希推算。

- 全量审批范围 `A/B/C`：候选 808 个，满足全部三单的可行候选 59 个。
- 可行候选分布：显式放行 `C`：59 个候选，百分比 0–58。
- 选择键依次为：显式放行数量、`|percentage - 80|`、显式 actor 在签单顺序 `A < B < C` 中的下标序列。
- 最小显式放行数为 1；`A` 或 `B` 都会命中工单 3 的 `(A,B)` 并使其变为开，只有 `C` 不进入工单 3。
- 对唯一最小集合 `C`，工单 3 保持关要求新 `(A,B)` 桶值 58746 不低于百分比阈值，因此整数百分比最高只能到 58；58 也是 `0..58` 中最接近旧比例 80 的值。
- 最终选择：`percentage=58`，显式放行 `C`。

选定计划的逐组原生重放明细：

| 工单 | 受保护 actor 组 | 正序实际决定 | 正序命中门 | 反序实际决定 | 反序命中门 | 组合 CRC32 桶 |
| --- | --- | --- | --- | --- | --- | --- |
| 工单 1 | `(A,C)` | 开 | `actor` | 开 | `actor` | 70892 |
| 工单 2 | `(B,C)` | 开 | `actor` | 开 | `actor` | 87023 |
| 工单 3 | `(A,B)` | 关 | 无开门 | 关 | 无开门 | 58746 |

明细说明：工单 1、2 的 Actor 门因 `C` 显式放行而打开；本计划只放行 `C`，工单 3 `(A,B)` 不含 `C`，其百分比桶 58746 在 58% 阈值 58000 之上，故保持关闭。

## 仅批准 `A、B` 的冲突核对

- 搜索范围：4 个显式集合（无、`A`、`B`、`A+B`）× 101 个整数百分比 = 404 个候选。
- 全单可行候选：0；最多只能同时满足 2 张工单。
- 工单 1 与工单 2 可以同时保留：例如无显式放行、`collect_after=88%`；此时 `(A,C)` 桶 70892 和 `(B,C)` 桶 87023 都低于 88000。
- 但同一 88% 会使工单 3 `(A,B)` 桶 58746 打开；若把百分比降到 `<=58` 以关闭工单 3，则工单 1、2 的百分比门均关闭。
- 若显式放行 `A` 或 `B`，由于二者都属于受保护组合 `(A,B)`，Actor 门的“任一 actor 命中即开”会强制工单 3 变为开。

| 共现工单集合 | A/B 审批下是否可同时复现 | 最小显式数示例 |
| --- | --- | --- |
| 工单 1 `(A,C)` | 可以 | `80%`，显式放行 无 |
| 工单 2 `(B,C)` | 可以 | `88%`，显式放行 无 |
| 工单 3 `(A,B)` | 可以 | `58%`，显式放行 无 |
| 工单 1 `(A,C)` + 工单 2 `(B,C)` | 可以 | `88%`，显式放行 无 |
| 工单 1 `(A,C)` + 工单 3 `(A,B)` | 不可以 | 无可行候选 |
| 工单 2 `(B,C)` + 工单 3 `(A,B)` | 不可以 | 无可行候选 |
| 工单 1 `(A,C)` + 工单 2 `(B,C)` + 工单 3 `(A,B)` | 不可以 | 无可行候选 |

因此，在仅批 `A、B` 的前提下，不能同时达成的是：工单 3 `(A,B)=关` 与工单 1 `(A,C)=开`、工单 2 `(B,C)=开`；三张签收工单无法一次性全部对账。需要值班员扩大批准范围至 `C` 的显式放行，或修改/撤回其中部分签收要求。

## 发布审核步骤

1. 值班员审核本报告及 `preflight/collect_rename_preflight.rb` 的内存适配器重放结果。
2. 在目标 Flipper 环境创建 `collect_after`，设置整百分比 `58`，并仅对 Actor ID `C` 调用 `enable_actor`；不要设置 80%，也不要把 `A`、`B` 加入显式放行。
3. 发布前用三个签收组合的正序和反序各调用一次原生 `enabled?([...])`，确认结果为开、开、关且反序一致。
4. 采集台切换读取 `collect_after`；保留 `collect_before=80%` 作为回滚对照，确认所有工单切换完成后再下线旧开关。
5. 若值班员坚持只批 `A/B`，应先回到签单流程确认工单 3 或两张含 `C` 工单的预期是否可调整；当前数学上不存在三单同时成立的原生 Flipper 配置。

## 自动校验

- 通过：旧开关 `collect_before` 以 80% 复现签收的开、开、关
- 通过：旧/复制/选定三组配置的正序与反序决定一致
- 通过：选定新计划 `collect_after=58% + C` 复现全部受保护组合
- 通过：最小显式放行与最近比例决胜得到 58% 和 C
- 通过：仅批 A、B 时枚举不到三单全满足计划
- 通过：仅批 A、B 时三张工单共现被判定为不可行

校验脚本在任一硬校验失败时以非零状态退出。
