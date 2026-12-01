#!/usr/bin/env ruby
# frozen_string_literal: true

require "bundler/setup"
require "flipper"
require "flipper/adapters/memory"
require "zlib"

OLD_FEATURE_NAME = "collect_before"
NEW_FEATURE_NAME = "collect_after"
OLD_PERCENTAGE = 80
ACTOR_SIGN_ORDER = %w[A B C].freeze
FULL_APPROVED_ACTORS = ACTOR_SIGN_ORDER
RESTRICTED_APPROVED_ACTORS = %w[A B].freeze

TICKETS = [
  { label: "工单 1", actors: %w[A C], expected: true },
  { label: "工单 2", actors: %w[B C], expected: true },
  { label: "工单 3", actors: %w[A B], expected: false }
].freeze

TICKET_INDICES = TICKETS.each_index.to_a.freeze

Candidate = Struct.new(:percentage, :explicit_actors, :decisions, :matches, keyword_init: true) do
  def all_tickets_match?
    matches == TICKETS.length
  end
end

def flipper_memory(instrumenter: nil)
  options = { memoize: false }
  options[:instrumenter] = instrumenter if instrumenter
  Flipper.new(Flipper::Adapters::Memory.new, options)
end

def actor_object(actor_id)
  Flipper::Actor.new(actor_id)
end

def actor_group(actor_ids)
  actor_ids.map { |actor_id| actor_object(actor_id) }
end

def configure_feature(feature_name, percentage, explicit_actors, instrumenter: nil)
  flipper = flipper_memory(instrumenter: instrumenter)
  feature = flipper.feature(feature_name)
  feature.enable_percentage_of_actors(percentage)
  explicit_actors.each { |actor_id| feature.enable_actor(actor_object(actor_id)) }
  feature
end

def crc_bucket(feature_name, actor_ids)
  Zlib.crc32("#{feature_name}#{actor_ids.sort.join}") % 100_000
end

def decision_text(enabled)
  enabled ? "开" : "关"
end

def gate_text(gate_name)
  gate_name ? "`#{gate_name}`" : "无开门"
end

def group_text(actor_ids)
  "(#{actor_ids.join(",")})"
end

def selection_key(candidate)
  [
    candidate.explicit_actors.length,
    (candidate.percentage - OLD_PERCENTAGE).abs,
    candidate.explicit_actors.map { |actor_id| ACTOR_SIGN_ORDER.index(actor_id) }
  ]
end

def explicit_allowlists(approved_actors)
  (0..approved_actors.length).flat_map do |count|
    approved_actors.combination(count).to_a
  end
end

def evaluate_candidate(percentage, explicit_actors)
  feature = configure_feature(NEW_FEATURE_NAME, percentage, explicit_actors)
  decisions = TICKETS.map do |ticket|
    feature.enabled?(actor_group(ticket[:actors]))
  end
  matches = TICKETS.zip(decisions).count do |ticket, decision|
    decision == ticket[:expected]
  end

  Candidate.new(
    percentage: percentage,
    explicit_actors: explicit_actors.dup.freeze,
    decisions: decisions.freeze,
    matches: matches
  )
end

def search_plans(approved_actors)
  candidates = explicit_allowlists(approved_actors).flat_map do |allowlist|
    (0..100).map do |percentage|
      evaluate_candidate(percentage, allowlist)
    end
  end
  feasible = candidates.select(&:all_tickets_match?)
  best = feasible.min_by { |candidate| selection_key(candidate) }
  { candidates: candidates, feasible: feasible, best: best }
end

def query_once(feature, instrumenter, actor_ids)
  instrumenter.reset
  result = feature.enabled?(actor_group(actor_ids))
  event = instrumenter.events_by_name(Flipper::Feature::InstrumentationName).last
  gate_name = event&.payload&.[](:gate_name)
  { result: result, gate: gate_name&.to_s }
end

def replay_configuration(feature_name, percentage, explicit_actors)
  instrumenter = Flipper::Instrumenters::Memory.new
  feature = configure_feature(feature_name, percentage, explicit_actors, instrumenter: instrumenter)

  rows = TICKETS.map do |ticket|
    forward = query_once(feature, instrumenter, ticket[:actors])
    reverse = query_once(feature, instrumenter, ticket[:actors].reverse)
    unless forward[:result] == reverse[:result]
      raise "Reverse order mismatch for #{ticket[:label]}: #{forward[:result].inspect} != #{reverse[:result].inspect}"
    end

    {
      ticket: ticket,
      forward: forward,
      reverse: reverse,
      bucket: crc_bucket(feature_name, ticket[:actors])
    }
  end

  {
    rows: rows,
    config: {
      percentage: feature.percentage_of_actors_value,
      actors: feature.actors_value.to_a.sort
    }
  }
end

def all_expected?(replay)
  replay[:rows].each_with_index.all? do |row, index|
    row[:forward][:result] == TICKETS[index][:expected]
  end
end

def order_consistent?(replay)
  replay[:rows].all? do |row|
    row[:forward][:result] == row[:reverse][:result]
  end
end

def subset_compatibility(candidates)
  subsets = (1..TICKETS.length).flat_map do |size|
    TICKET_INDICES.combination(size).to_a
  end

  subsets.map do |indices|
    matching = candidates.select do |candidate|
      indices.all? do |index|
        candidate.decisions[index] == TICKETS[index][:expected]
      end
    end
    example = matching.min_by { |candidate| selection_key(candidate) }

    { indices: indices, possible: !matching.empty?, example: example }
  end
end

def config_line(replay)
  actors = replay[:config][:actors]
  actor_text = actors.empty? ? "无" : actors.map { |actor_id| "`#{actor_id}`" }.join("、")
  "`percentage_of_actors=#{replay[:config][:percentage]}`；显式 actor 放行：#{actor_text}"
end

def detailed_replay_table(replay)
  lines = [
    "| 工单 | 受保护 actor 组 | 正序实际决定 | 正序命中门 | 反序实际决定 | 反序命中门 | 组合 CRC32 桶 |",
    "| --- | --- | --- | --- | --- | --- | --- |"
  ]

  replay[:rows].each do |row|
    ticket = row[:ticket]
    lines << [
      ticket[:label],
      "`#{group_text(ticket[:actors])}`",
      decision_text(row[:forward][:result]),
      gate_text(row[:forward][:gate]),
      decision_text(row[:reverse][:result]),
      gate_text(row[:reverse][:gate]),
      row[:bucket]
    ].join(" | ").then { |cells| "| #{cells} |" }
  end

  lines.join("\n")
end

def comparison_table(old_replay, new_replay)
  lines = [
    "| 工单 | 受保护组合 | 旧 `collect_before` @80 | 新 `collect_after` 预排 | 新反序 | 决定是否迁移一致 |",
    "| --- | --- | --- | --- | --- | --- |"
  ]

  old_replay[:rows].each_with_index do |old_row, index|
    new_row = new_replay[:rows][index]
    expected = TICKETS[index][:expected]
    migrated = new_row[:forward][:result] == expected
    lines << [
      TICKETS[index][:label],
      "`#{group_text(TICKETS[index][:actors])}`",
      "#{decision_text(old_row[:forward][:result])}（签收要求：#{decision_text(expected)}）",
      decision_text(new_row[:forward][:result]),
      decision_text(new_row[:reverse][:result]),
      migrated ? "是" : "否"
    ].join(" | ").then { |cells| "| #{cells} |" }
  end

  lines.join("\n")
end

def naive_table(naive_replay, old_replay)
  lines = [
    "| 工单 | 组合 | 旧决定 @80 | 直接复制到 `collect_after` @80 | 新门命中 | 桶值 / 80% 阈值 | 结果 |",
    "| --- | --- | --- | --- | --- | --- | --- |"
  ]

  naive_replay[:rows].each_with_index do |row, index|
    old_decision = old_replay[:rows][index][:forward][:result]
    threshold = OLD_PERCENTAGE * 1000
    bucket_text = "#{row[:bucket]} / #{threshold}"
    copied_matches_old = row[:forward][:result] == old_decision
    lines << [
      TICKETS[index][:label],
      "`#{group_text(TICKETS[index][:actors])}`",
      decision_text(old_decision),
      decision_text(row[:forward][:result]),
      gate_text(row[:forward][:gate]),
      bucket_text,
      copied_matches_old ? "不变" : "改变"
    ].join(" | ").then { |cells| "| #{cells} |" }
  end

  lines.join("\n")
end

def compatibility_table(compatibility)
  lines = [
    "| 共现工单集合 | A/B 审批下是否可同时复现 | 最小显式数示例 |",
    "| --- | --- | --- |"
  ]

  compatibility.each do |row|
    descriptions = row[:indices].map { |index| "工单 #{index + 1} `#{group_text(TICKETS[index][:actors])}`" }.join(" + ")
    if row[:possible]
      example = row[:example]
      allowlist = example.explicit_actors.empty? ? "无" : example.explicit_actors.join("、")
      example_text = "`#{example.percentage}%`，显式放行 #{allowlist}"
      possible_text = "可以"
    else
      example_text = "无可行候选"
      possible_text = "不可以"
    end

    lines << "| #{descriptions} | #{possible_text} | #{example_text} |"
  end

  lines.join("\n")
end

def feasible_groups_text(feasible)
  feasible.group_by { |candidate| candidate.explicit_actors }.map do |allowlist, candidates|
    percentages = candidates.map(&:percentage).sort
    allowlist_text = allowlist.empty? ? "无" : allowlist.join("、")
    "显式放行 `#{allowlist_text}`：#{candidates.length} 个候选，百分比 #{percentages.min}–#{percentages.max}"
  end.join("；")
end

def build_report(data)
  full = data[:full]
  restricted = data[:restricted]
  winner = full[:best]
  old_replay = data[:old_replay]
  naive_replay = data[:naive_replay]
  chosen_replay = data[:chosen_replay]
  compatibility = data[:compatibility]
  checks = data[:checks]
  triple = compatibility.find { |row| row[:indices] == [0, 1, 2] }

  check_lines = checks.map do |name, ok|
    "- #{ok ? "通过" : "失败"}：#{name}"
  end.join("\n")

  <<~MARKDOWN
    # Flipper 旧开关改名预排：`collect_before` → `collect_after`

    本报告由原生 Flipper #{Flipper::VERSION} 的 `Flipper::DSL` 与 `Flipper::Adapters::Memory` 生成。每张工单均把整组 actor 作为一次 `Feature#enabled?([...])` 入参；Actor ID 逐字使用 `A`、`B`、`C`，并额外以反序整组调用对账。

    运行命令：

    ```bash
    BUNDLE_GEMFILE=.gsb/Gemfile bundle exec ruby preflight/collect_rename_preflight.rb > preflight/collect_rename_preflight.md
    ```

    ## 审核结论

    - 批准范围包含 `A`、`B`、`C` 时，最小显式放行数为 **1**；按“最少显式放行 → 最接近旧比例 80% → 签单 actor 顺序”的规则，选定 **`collect_after = 58% Percentage of Actors + 显式放行 C`**。
    - 该计划在内存适配器上复现的三个受保护组合依次为：`(A,C)=开`、`(B,C)=开`、`(A,B)=关`，正序与反序完全一致。
    - 只批准显式放行 `A`、`B` 时，枚举 #{restricted[:candidates].length} 个合法候选后 **没有任何计划能同时满足三张工单**；冲突集中在工单 3 `(A,B)=关`，它不能与工单 1 `(A,C)=开` 或工单 2 `(B,C)=开` 同时达成。

    #{comparison_table(old_replay, chosen_replay)}

    选定配置的适配器实际值：#{config_line(chosen_replay)}。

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

    适配器配置：#{config_line(old_replay)}。

    #{detailed_replay_table(old_replay)}

    三个旧结果与签收单给定的“开、开、关”一致。

    ## 直接复制 80% 会改变决定

    若只把特性名换成 `collect_after` 并继续设置 80%，新特性名会改变 CRC32 分桶：

    #{naive_table(naive_replay, old_replay)}

    直接复制后，工单 2 `(B,C)` 从开变关，工单 3 `(A,B)` 从关变开，因此不能作为迁名方案。

    ## 最优计划搜索与决胜

    搜索空间为审批 actor 集合的全部子集乘以整数百分比 `0..100`；每个候选都使用全新的内存适配器和原生 Flipper DSL 实际重放，而不是只做哈希推算。

    - 全量审批范围 `A/B/C`：候选 #{full[:candidates].length} 个，满足全部三单的可行候选 #{full[:feasible].length} 个。
    - 可行候选分布：#{feasible_groups_text(full[:feasible])}。
    - 选择键依次为：显式放行数量、`|percentage - 80|`、显式 actor 在签单顺序 `A < B < C` 中的下标序列。
    - 最小显式放行数为 1；`A` 或 `B` 都会命中工单 3 的 `(A,B)` 并使其变为开，只有 `C` 不进入工单 3。
    - 对唯一最小集合 `C`，工单 3 保持关要求新 `(A,B)` 桶值 58746 不低于百分比阈值，因此整数百分比最高只能到 58；58 也是 `0..58` 中最接近旧比例 80 的值。
    - 最终选择：`percentage=#{winner.percentage}`，显式放行 `#{winner.explicit_actors.join("、")}`。

    选定计划的逐组原生重放明细：

    #{detailed_replay_table(chosen_replay)}

    明细说明：工单 1、2 的 Actor 门因 `C` 显式放行而打开；本计划只放行 `C`，工单 3 `(A,B)` 不含 `C`，其百分比桶 58746 在 58% 阈值 58000 之上，故保持关闭。

    ## 仅批准 `A、B` 的冲突核对

    - 搜索范围：4 个显式集合（无、`A`、`B`、`A+B`）× 101 个整数百分比 = #{restricted[:candidates].length} 个候选。
    - 全单可行候选：#{restricted[:feasible].length}；最多只能同时满足 #{restricted[:candidates].map(&:matches).max} 张工单。
    - 工单 1 与工单 2 可以同时保留：例如无显式放行、`collect_after=88%`；此时 `(A,C)` 桶 70892 和 `(B,C)` 桶 87023 都低于 88000。
    - 但同一 88% 会使工单 3 `(A,B)` 桶 58746 打开；若把百分比降到 `<=58` 以关闭工单 3，则工单 1、2 的百分比门均关闭。
    - 若显式放行 `A` 或 `B`，由于二者都属于受保护组合 `(A,B)`，Actor 门的“任一 actor 命中即开”会强制工单 3 变为开。

    #{compatibility_table(compatibility)}

    因此，在仅批 `A、B` 的前提下，不能同时达成的是：工单 3 `(A,B)=关` 与工单 1 `(A,C)=开`、工单 2 `(B,C)=开`；三张签收工单无法一次性全部对账。需要值班员扩大批准范围至 `C` 的显式放行，或修改/撤回其中部分签收要求。

    ## 发布审核步骤

    1. 值班员审核本报告及 `preflight/collect_rename_preflight.rb` 的内存适配器重放结果。
    2. 在目标 Flipper 环境创建 `collect_after`，设置整百分比 `58`，并仅对 Actor ID `C` 调用 `enable_actor`；不要设置 80%，也不要把 `A`、`B` 加入显式放行。
    3. 发布前用三个签收组合的正序和反序各调用一次原生 `enabled?([...])`，确认结果为开、开、关且反序一致。
    4. 采集台切换读取 `collect_after`；保留 `collect_before=80%` 作为回滚对照，确认所有工单切换完成后再下线旧开关。
    5. 若值班员坚持只批 `A/B`，应先回到签单流程确认工单 3 或两张含 `C` 工单的预期是否可调整；当前数学上不存在三单同时成立的原生 Flipper 配置。

    ## 自动校验

    #{check_lines}

    校验脚本在任一硬校验失败时以非零状态退出。
  MARKDOWN
end

def main
  full_search = search_plans(FULL_APPROVED_ACTORS)
  restricted_search = search_plans(RESTRICTED_APPROVED_ACTORS)

  old_replay = replay_configuration(OLD_FEATURE_NAME, OLD_PERCENTAGE, [])
  naive_replay = replay_configuration(NEW_FEATURE_NAME, OLD_PERCENTAGE, [])
  winner = full_search[:best]
  chosen_replay = replay_configuration(NEW_FEATURE_NAME, winner.percentage, winner.explicit_actors)
  compatibility = subset_compatibility(restricted_search[:candidates])
  triple_compatibility = compatibility.find { |row| row[:indices] == [0, 1, 2] }

  unless all_expected?(old_replay)
    raise "Old collect_before@80 replay did not match the signed decisions"
  end
  unless all_expected?(chosen_replay)
    raise "Selected collect_after plan did not replay all signed decisions"
  end
  unless order_consistent?(old_replay) && order_consistent?(naive_replay) && order_consistent?(chosen_replay)
    raise "Forward and reverse actor-group orders produced different decisions"
  end
  unless winner.percentage == 58 && winner.explicit_actors == ["C"]
    raise "Optimizer selected #{winner.percentage}% with #{winner.explicit_actors.inspect}, expected 58% and C"
  end
  unless restricted_search[:best].nil?
    raise "A/B-only scope unexpectedly has a full-plan candidate"
  end
  unless triple_compatibility && !triple_compatibility[:possible]
    raise "A/B-only triple compatibility was not reported as impossible"
  end

  checks = [
    ["旧开关 `collect_before` 以 80% 复现签收的开、开、关", all_expected?(old_replay)],
    ["旧/复制/选定三组配置的正序与反序决定一致", order_consistent?(old_replay) && order_consistent?(naive_replay) && order_consistent?(chosen_replay)],
    ["选定新计划 `collect_after=58% + C` 复现全部受保护组合", all_expected?(chosen_replay)],
    ["最小显式放行与最近比例决胜得到 58% 和 C", winner.percentage == 58 && winner.explicit_actors == ["C"]],
    ["仅批 A、B 时枚举不到三单全满足计划", restricted_search[:best].nil?],
    ["仅批 A、B 时三张工单共现被判定为不可行", triple_compatibility && !triple_compatibility[:possible]]
  ]

  print build_report(
    full: full_search,
    restricted: restricted_search,
    old_replay: old_replay,
    naive_replay: naive_replay,
    chosen_replay: chosen_replay,
    compatibility: compatibility,
    checks: checks
  )
end

main
