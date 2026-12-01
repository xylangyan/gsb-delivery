# Fugit 本地核账入口：离线抽验表 vs. 候选 Cron 原文

月底的离线抽验表只记录**真正领取过**的采集窗。交接时从工单里翻出几条不同的 Fugit cron 原文，
却不知道启用的是哪一条。本目录提供一个**纯本地核账入口**：

- 输入：若干候选 cron 原文、一个时区固定为 `UTC` 的查询范围、若干段留档回执；
- 对每条候选**用固定起点的 Fugit 逐一重放**（`Fugit::Cron#next_time` 链，锚点确定，
  全程不调用当前时间、不连接调度机）；
- 输出：能解释全部留档的配置；被排除项各附一条可复核的“确实少发 / 多发”的实际时刻；
  仍有多条时，用额外给定的**补查窗**指出最早能区分其中两条的实际时刻与原规则；
  若全部一致，则按共同发生给出明文，规则原文各自保留；
- 对同时命中月日限制与星期限制的发生，只计一窗，并注明命中了哪一项（或两项）日期条件。

实现位于 `lib/fugit/reconcile.rb`（核账引擎与 JSON 模型）、
`lib/fugit/reconcile/renderer.rb`（中文文本报告）、
`lib/fugit/reconcile/cli.rb` 与可执行文件 `bin/fugit-reconcile`。
普通 cron 解析仍走原来的 `Fugit::Cron.parse`，未改语义。

## 运行

在仓库根目录（依赖在仓库自带的 `.gems` 中时）：

```sh
# 中文文本报告（默认）
GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="" \
  ./bin/fugit-reconcile examples/reconcile/scenarios/stage-b-complete-sep.json

# 结构化 JSON（便于复核 / 接其他工具）
GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="" \
  ./bin/fugit-reconcile examples/reconcile/scenarios/tie-dec-distinguish.json --json

# 从标准输入读 spec
cat examples/reconcile/scenarios/stage-a-partial.json |
  GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="" ./bin/fugit-reconcile - --text

# 一次跑完本目录全部小样并打印文本报告
GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="" ruby examples/reconcile/run_demo.rb

# 测试（Probatio）
TERM=xterm GEM_HOME="$PWD/.gems/ruby/4.0.0" GEM_PATH="" RUBYLIB="$PWD/lib" \
  ruby -Ilib .gems/ruby/4.0.0/gems/probatio-1.7.3/exe/proba -C test/reconcile_test.rb
```

使用 `.gsb/Gemfile` 的 bundle 环境也可以：

```sh
BUNDLE_GEMFILE="$PWD/.gsb/Gemfile" GEM_HOME="$PWD/.gems/ruby/4.0.0" \
  bundle exec ruby bin/fugit-reconcile examples/reconcile/scenarios/stage-a-partial.json --json
```

Ruby API：

```ruby
require 'fugit' # 会自动加载 Fugit::Reconcile

report = Fugit::Reconcile.reconcile(File.read('spec.json'))
report.survivors          # => [Fugit::Reconcile::Verdict, ...]
report.render_text        # 中文报告
report.to_json            # 完整结构化结果
```

## 输入规格（JSON）

```json
{
  "boundary": "half_open",
  "query": { "start": "2026-08-01T00:00:00Z", "end": "2026-12-01T00:00:00Z" },
  "candidates": [
    { "id": "month_end", "label": "月末", "source": "0 0 L * *" },
    "0 0 * * 1#L"
  ],
  "segments": [
    {
      "id": "sep-diff-complete",
      "kind": "complete",
      "start": "2026-09-01T00:00:00Z",
      "end": "2026-10-01T00:00:00Z",
      "moments": [ "2026-09-30T00:00:00Z" ]
    },
    {
      "id": "sep-diff-partial",
      "kind": "partial",
      "start": "2026-09-01T00:00:00Z",
      "end": "2026-10-01T00:00:00Z",
      "moments": [ "2026-09-30T00:00:00Z" ]
    }
  ],
  "supplement": { "start": "2026-12-01T00:00:00Z", "end": "2027-01-01T00:00:00Z" }
}
```

- `query.start/end`：UTC 查询范围；所有时刻按 UTC 绝对瞬间比较。
  不带时区后缀的字符串按 UTC 解释；带 `Z` / 偏移的先归一到 UTC。
- `candidates[].source`：工单上的 Fugit 原文，**原样保留**在报告里。
  没有内嵌时区的原文，重放时把 cron 解释时区固定为 UTC
  （等价于按 `source + " UTC"` 重放，但 `original` 文本不动）；
  原文自带时区（如 `0 0 L * * Asia/Shanghai`）则照常解析，
  其触发瞬间仍归一到 UTC 比较。无法解析的候选标记为 `invalid`，不影响其他候选核账。
- `segments[].kind`：
  - `complete`（完整回执）：该段范围内的原记录表是**全量**，
    候选在段内的重放时刻集合必须与 `moments` 完全相等；
  - `partial`（部分回执）：只证明 `moments` 里的时刻**确实领取过**，
    所以每个归档时刻都必须是候选的重放窗；候选在段内重放但未列在表中的时刻，
    **没有多发证据**，不构成矛盾。
- `supplement`（可选）：补查窗，仅在仍有 ≥2 条留存时用于区分。
  也接受 `supplement_windows` 数组给出多个补查窗。
- `boundary`：边界口径，见下节。

## 回执边界约定（与原生日期窗口一致）

默认口径为 **UTC 半开窗口 `[start, end)`**：起点计入、终点不计。

这与 Fugit 原生日期窗口 `Fugit::Cron#within(range)` 的约定一致：
它用 `take_while { |eot| eot.to_t < ned }`，终点是严格小于，
所以**恰在终点的发生不计入**。需要注意 Fugit 的 `next_time(from)`
在光标瞬间恰好等于锚点时会先 +1 秒再查找（等值跳过），
直接用 `within(start..end)` 会漏掉**恰在起点**的发生。
本入口的重放链把锚点取为 `start - 1 秒` 再逐窗推进、最后按 `[start, end)` 过滤，
因此：

- 恰在窗口**起点**的发生 → 计入（默认 `half_open`）；
- 恰在窗口**终点**的发生 → 不计入（与 `within` 的严格 `<` 一致）。

规格里可切换三种口径，报告的 `boundary_audit` 会对每个查询/段边界
列出“是否有候选恰在该边界触发”以及三种口径下是否计数：

| `boundary` | 区间 | 起点恰有发生 | 终点恰有发生 |
| --- | --- | --- | --- |
| `half_open`（默认） | `[start, end)` | 计 | 不计 |
| `inclusive_end` | `[start, end]` | 计 | 计 |
| `fugit_native` | 原样调用 `Cron#within(start...end)` | 不计（`next_time` 等值跳过） | 不计（严格 `< end`） |

自然月留档段统一写成 `[当月1日T00:00:00Z, 次月1日T00:00:00Z)`
（例如 9 月段 `2026-09-01T00:00:00Z → 2026-10-01T00:00:00Z`）。
本小样的触发都在 `00:00Z`，月末窗落在当月最后一天的零点，处于月段内部，
不存在月界歧义。边界核对的实测小样见 `scenarios/boundary-edges.json`
与 `test/reconcile_test.rb` 的 `boundary conventions` 组：

- 查询 `[2026-08-31T00:00:00Z, 2026-09-30T00:00:00Z)`：
  起点 `2026-08-31T00:00:00Z` 恰是 `0 0 L * *` 与 `0 0 * * 1#L` 的触发时刻
  （8 月月末即最后一个星期一）→ `half_open`/`inclusive_end` 计，`fugit_native` 不计；
  终点 `2026-09-30T00:00:00Z` 恰是 `0 0 L * *` 的触发时刻（9 月月末，星期三）
  → `half_open`/`fugit_native` 不计，`inclusive_end` 计。
- 另有测试覆盖：完整段把终点恰好设为触发时刻并把该时刻列入全量表时，
  默认半开口径下该候选被判 `under_sent`；切到 `inclusive_end` 后即一致。

## 小样：月末 / 最后一个星期一 / 联合写法

四个候选原文（都在 UTC `00:00` 触发）：

| id | 工单原文 | 含义 | Fugit 语义 |
| --- | --- | --- | --- |
| `month_end` | `0 0 L * *` | 每月最后一天 | DOM 的 `L`/`last` 解析为 `-1`，相对月末偏移 |
| `last_monday` | `0 0 * * 1#L` | 每月最后一个星期一 | DOW 的 `#L` 解析为哈希 `-1`（月内倒数第 1 个该星期） |
| `joint_or` | `0 0 L * 1` | 月日 + 星期联合、**不带与条件** | 两个字段都受限且无 `&`，按 `man 5 crontab` 取 **OR 并集**：月末 **或** 每个星期一 |
| `joint_and` | `0 0 L * 1&` | 月日 + 星期联合、**带与条件** | Fugit 扩展（gh-78，1.7.0+）尾部 `&` 把 OR 改成 **AND**：仅当月末恰好是星期一 |

选择的两三个月（UTC 原生重放，已用本工具与独立脚本核对）：

| 月份 | 月末时刻（`L`） | 最后一个星期一（`1#L`） | 两者关系 |
| --- | --- | --- | --- |
| 2026-08 | `2026-08-31T00:00:00Z` 星期一 | `2026-08-31T00:00:00Z` 星期一 | **重合**（同一窗，双条件命中） |
| 2026-09 | `2026-09-30T00:00:00Z` 星期三 | `2026-09-28T00:00:00Z` 星期一 | **不同日**（差 2 天） |
| 2026-11 | `2026-11-30T00:00:00Z` 星期一 | `2026-11-30T00:00:00Z` 星期一 | **重合** |
| 2026-12（补查） | `2026-12-31T00:00:00Z` 星期四 | `2026-12-28T00:00:00Z` 星期一 | **不同日** |
| 2027-05（一致补查） | `2027-05-31T00:00:00Z` 星期一 | `2027-05-31T00:00:00Z` 星期一 | **重合** |

四个候选在 `2026-08-01 → 2026-12-01` 查询范围内的原生触发对比
（完整列表见各场景报告“三、候选原生触发对比”）：

- `month_end`：`08-31`、`09-30`、`10-31`、`11-30` 共 4 窗；
- `last_monday`：`08-31`、`09-28`、`10-26`、`11-30` 共 4 窗；
- `joint_and`：只有 `08-31`、`11-30` 两个双命中窗；
- `joint_or`：每个星期一（如 9 月 `09-07/14/21/28`）加每个月末
  （`09-30`、`10-31`…），重合日只出现一次并标注 `dom+dow`。

### 场景 A：不同日月份只有一个收件时间（部分回执）

`scenarios/stage-a-partial.json`：8 月、9 月、11 月三段都是**部分回执**，
每段只留一个时刻：8 月 `08-31`（重合日）、9 月 `09-30`（**只证明月末那个收件时间**）、
11 月 `11-30`（重合日）；补查窗给 2026-12。

核账结果（`test/reconcile_test.rb` 逐条断言）：

- **留存 2 条**：`month_end`（真值方向）与 `joint_or`。
  `joint_or` 会在 9 月额外重放出 `09-07/14/21/28` 等星期一窗，
  但 9 月段是部分回执、这些时刻没有回执 → **不能作为多发证据**，
  所以这个“会多发但尚不能被排除”的配置按要求保留。
- **排除** `last_monday` 与 `joint_and`：两者在 9 月都不产生 `09-30`，
  而部分回执表明确有该领取时刻 → 各附**少发证据**
  `2026-09-30T00:00:00Z`（星期三，当月最后一天），出自段 `sep-diff-partial`。
- 补查窗（2026-12）对两条留存做区分：最早区分时刻是
  **`2026-12-07T00:00:00Z`**（12 月第一个星期一）——
  `joint_or` 在此触发、`month_end` 不触发；区分的原规则对为
  `` `0 0 L * 1` vs `0 0 L * *` ``。
  （窗内后续还有 `12-14/21/28` 三个 OR 专属周一；`12-31` 月末两者都触发。）

### 场景 B：把那个不同日月份改成完整回执

`scenarios/stage-b-complete-sep.json`：仅把 9 月段改为 `kind: "complete"`，
全量表只有 `2026-09-30T00:00:00Z` 一窗（其余两段仍是部分回执）。

核账结果：

- **唯一留存**：`month_end` → `0 0 L * *`。
- `joint_or` 被排除，方向为**多发**：完整 9 月表没有它重放的
  `2026-09-07、09-14、09-21、09-28` 四个星期一窗；
  头条证据取最早的 `2026-09-07T00:00:00Z`，
  与主题最相关的 **`2026-09-28T00:00:00Z`（当月最后一个星期一，条件标注 `dow`）**
  在 JSON `segment_checks[].over_sent` 与文本报告中逐条列出——
  这就是“用实际多出来的那一窗排掉相应候选”。
- `last_monday` 被排除（少发证据 `2026-09-30`；它重放的 `09-28` 同时是完整表外的多发窗）；
  `joint_and` 被排除（少发证据 `2026-09-30`：AND 规则在 9 月无任何发生）。
- 补查窗 2026-12 中唯一留存规则 `month_end` 预告下一窗 `2026-12-31T00:00:00Z`。

### 场景 C：重合月完整回执 + 补查窗区分三条同形规则

`scenarios/tie-dec-distinguish.json`：只给 8 月、11 月两个**完整月度回执**
（各只有重合时刻 `08-31`、`11-30`）。

- `joint_or` 立即被 8 月完整表排除（它在 8 月还有 `08-03/10/17/24` 四个星期一多发窗）；
- 留存 `month_end`、`last_monday`、`joint_and`——三者在重合月的发生完全相同；
- 补查窗 2026-12（不同日月）给出**最早区分时刻 `2026-12-28T00:00:00Z`**
  （当月最后一个星期一）：只有 `` `0 0 * * 1#L` `` 触发，
  `` `0 0 L * *` `` 与 `` `0 0 L * 1&` `` 都不触发；
  报告列出两对原规则
  （`1#L` vs `L`、`1#L` vs `L&1`）；窗内 `2026-12-31` 还能进一步区分 `month_end` 与 `joint_and`。

### 场景 D：补查窗内全部一致 → 共同发生明文

`scenarios/tie-may-agree.json`：留档同 C，但补查窗换成 2027-05
（`2027-05-31` 星期一，月末恰为最后一个星期一）。

三条留存规则在该窗的重放完全一致，共同只落在 `2027-05-31T00:00:00Z`。
报告 `supplement_windows[].plaintext` 与文本第六节按共同发生给出明文，
并把三条规则原文逐行保留：

```
补查窗 2027-05-01T00:00:00Z 至 2027-06-01T00:00:00Z（UTC，半开区间）内，
3 条留存规则的重放发生完全一致，共同落在 1 个采集窗：
  - 2027-05-31T00:00:00Z（星期一，当月最后一天，且正是当月最后一个星期一）
按共同发生给出明文：上述时刻即这些规则在补查窗内共同触发的采集窗，核账对同一时刻只计一窗。
各规则原文仍分别保留：
  - [month_end] 0 0 L * *
  - [last_monday] 0 0 * * 1#L
  - [joint_and] 0 0 L * 1&
```

### 场景 E：边界核对小样

`scenarios/boundary-edges.json`：查询与段边界刻意压在触发时刻上，
用于核对起点/终点计数，结果见上节“回执边界约定”。

## 输出怎么读

`--json` 的顶层字段：

- `surviving_configs` / `excluded_configs`：结论列表；排除项含 `evidence`
  （`direction`: `under_sent` 少发 / `over_sent` 多发、`moment`、`segment_id`、
  `fact` 日期事实、`condition` 命中条件）。
- `candidates[].status`：`survives` / `excluded` / `invalid`；
  `query_occurrences` 是查询范围内每个重放窗的 UTC 时刻、星期、月末/最后星期事实与条件标注；
  `segment_checks` 是逐段的归档/重放/命中/少发/多发/无回执未证清单。
- `boundary_audit`：每个窗口每条边界的触发候选与三种口径计数。
- `supplement_windows[]`：`agreement`、`earliest_distinction`
  （`moment`、`firing`、`not_firing`、`rule_pairs`）、`distinctions`、
  `common_occurrences`、`plaintext`。

`--text`（默认）是给交接人看的中文报告，七节：候选原文、能解释留档的配置、
排除项与证据、原生触发对比、双条件计窗约定、边界核对、补查窗裁决与结论。

## 文件

- `lib/fugit/reconcile.rb` — 核账引擎：时间归一、UTC 固定重放、段比对、证据、补查裁决、JSON 报告。
- `lib/fugit/reconcile/renderer.rb` — 中文文本渲染。
- `lib/fugit/reconcile/cli.rb`、`bin/fugit-reconcile` — 本地入口。
- `test/reconcile_test.rb` — 22 个 Probatio 测试（103 条断言），覆盖上述全部语义与边界。
- `examples/reconcile/scenarios/*.json` — 五个小样场景；`run_demo.rb` 顺序跑全部。
