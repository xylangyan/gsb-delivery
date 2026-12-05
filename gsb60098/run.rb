#!/usr/bin/env ruby
# encoding: utf-8
#
# GSB1109-PERSONAL-60098 规划与验收入口。
# 用法：
#   ruby gsb60098/run.rb            # 完整报告（规范 A/B/C + 重叠条目复用演示）
#   ruby gsb60098/run.rb --json      # 只输出结构化 result.json 到 stdout
#
# 只依赖原 hocon 库（工作区 lib/）与标准库 json。

require_relative "lib/gsb60098"
require "json"

include Gsb60098::Report

json_only = ARGV.include?("--json")

archive = Gsb60098::JsonArchive.from_data_dir
defaults = Gsb60098::DefaultObjects.from_data_dir
table = Gsb60098::ApprovalTable.from_json_file(Gsb60098.data_path("approval_entries.json"))
overlap_table = Gsb60098::ApprovalTable.from_json_file(Gsb60098.data_path("approval_entries_overlap.json"))

# ---- 环境与档案事实 -------------------------------------------------------
unless json_only
  banner "GSB1109-PERSONAL-60098  JSON 旧档 + 审批附表阻挡后备规划"
  section "1. 旧档与原库导出"
  puts "archive.json（报表端按普通 JSON 原样读）:"
  puts File.read(Gsb60098.data_path("archive.json"))
  puts "普通 JSON 解析（报表视角）: #{archive.plain_hash.inspect}"
  puts "原库 HOCON 普通 JSON 导出与存档一致: #{archive.export_matches_archive?}"
  puts
  puts "原站 HOCON 解析后各对象的原生阻挡标记（ignores_fallbacks）:"
  archive.blocking_flags(archive.native_station).each do |path_key, blocked|
    next unless blocked
    puts "  BLOCK #{Gsb60098::ActualPath.from_elements(path_key.split("\0")).render}"
  end
end

# ---- 三个规范场景（审批表恰好 A/B/C）-------------------------------------
scenarios = [
  Gsb60098::Scenario.north_only,
  Gsb60098::Scenario.combined_base,
  Gsb60098::Scenario.combined_narrow_east
]

canonical_json = {}
solutions = {}
planner = Gsb60098::Planner.new(archive, table, defaults)

scenarios.each do |scenario|
  solution = planner.solve(scenario)
  solutions[scenario.id] = solution
  canonical_json[scenario.id] = Gsb60098::Report.solution_json(solution, table)

  next if json_only

  banner "场景：#{scenario.title}"
  Gsb60098::Report.subset_table(solution)
  Gsb60098::Report.attribution_table(solution)

  # 该场景下最有代表性的“差一条值”重开诊断
  section "原库 with_fallback / get_config 重开诊断"
  case scenario.id
  when "north_only"
    trace = Gsb60098::Diagnostics.reopen_levels_workstation(archive, defaults, table, ["B"])
    puts "  反例：北区只选 B（只挡 north）时，路线二摘出 north.levels 接 {wet=2}："
    Gsb60098::Report.reopen_levels_text(trace)
  when "combined_base"
    trace_a = Gsb60098::Diagnostics.reopen_east(archive, defaults, table, ["A"], :base)
    puts "  反例（多/少一个值）：基线 D0 下选 A，A 组同时给 east 加阻挡，" \
         "导致 east.route.early 少放："
    Gsb60098::Report.reopen_east_text(trace_a)
    trace_none = Gsb60098::Diagnostics.reopen_levels_workstation(archive, defaults, table, [])
    puts "  对照：完全不挂附表时，路线二会把工位默认 wet=2 多放进 north.levels："
    Gsb60098::Report.reopen_levels_text(trace_none)
  when "combined_narrow_east"
    trace_a = Gsb60098::Diagnostics.reopen_east(archive, defaults, table, ["A"], :narrow_east)
    puts "  收窄东区默认 D1 后，用真合并结果重新核 A（不沿用旧排除结论）："
    Gsb60098::Report.reopen_east_text(trace_a)
    puts "  结论：D1 的 east 只有 route={}，A 对 east 的阻挡不再删掉任何应来的值，" \
         "A 重新可行且费用最低。"
  end
end

# ---- 重叠审批条部署演示（复用已证相同合并效果）-----------------------------
overlap_planner = Gsb60098::Planner.new(archive, overlap_table, defaults)
overlap_solutions = {}
overlap_json = {}
unless json_only
  banner "重叠审批条部署演示（许多重叠条目；规划复用相同子配置/默认合并效果）"
end
[Gsb60098::Scenario.combined_base, Gsb60098::Scenario.combined_narrow_east].each do |scenario|
  solution = overlap_planner.solve(scenario)
  overlap_solutions[scenario.id] = solution
  overlap_json[scenario.id] = Gsb60098::Report.solution_json(solution, overlap_table)
  next if json_only
  Gsb60098::Report.section("重叠目录下场景 #{scenario.id}")
  puts "  最优计划：#{Gsb60098::Report.plan_label(solution.best_ids)}，最小费用 #{solution.minimum_cost}"
  puts "  可行计划（费用不超过最优+1）："
  solution.feasible_rows
          .select { |row| row[:cost] <= solution.minimum_cost + 1 }
          .sort_by { |row| [row[:cost], row[:ids].size, row[:ids].sort.join(",")] }
          .each do |row|
    puts "    cost=#{row[:cost]} #{Gsb60098::Report.plan_label(row[:ids])} " \
         "marks=[#{row[:signature].map { |k| Gsb60098::ActualPath.from_elements(k.split("\0")).render }.join(", ")}]"
  end
  puts "  复用缓存统计：#{solution.cache_stats.inspect}"
end

# ---- 字面键 vs 两级路径 ----------------------------------------------------
literal_info = nil
unless json_only
  banner "字面键 \"north.levels\" 与两级对象 north/levels 的实际路径核算"
  Gsb60098::Report.literal_demo(archive)
end

# ---- 结构化结果 ------------------------------------------------------------
result = {
  question: "GSB1109-PERSONAL-60098",
  canonical_approval_entries: table.entries.map(&:to_h),
  canonical_scenarios: canonical_json,
  overlap_catalog_scenarios: overlap_json,
  headline: {
    north_only_min_cost: solutions["north_only"].minimum_cost,
    north_only_best_plan: solutions["north_only"].best_ids,
    combined_base_min_cost: solutions["combined_base"].minimum_cost,
    combined_base_best_plan: solutions["combined_base"].best_ids,
    combined_narrow_east_min_cost: solutions["combined_narrow_east"].minimum_cost,
    combined_narrow_east_best_plan: solutions["combined_narrow_east"].best_ids
  }
}

File.write(Gsb60098.data_path("../result.json"), JSON.pretty_generate(result) + "\n")

if json_only
  puts JSON.pretty_generate(result)
else
  banner "最终结论"
  puts "  北区单独核：最小总费用 #{result[:headline][:north_only_min_cost]}，" \
       "计划 #{Gsb60098::Report.plan_label(result[:headline][:north_only_best_plan])}（A 一组覆盖 north+north.levels）。"
  puts "  合看东区·基线 D0：A 因组内含 east 会少放 east.route.early 而不可用；" \
       "最小总费用 #{result[:headline][:combined_base_min_cost]}，" \
       "计划 #{Gsb60098::Report.plan_label(result[:headline][:combined_base_best_plan])}（B 挡 north、C 挡 north.levels，不可拆条各自计费）。"
  puts "  东区默认收窄为不新增值 D1 后：真合并重核 A 通过；" \
       "最小总费用 #{result[:headline][:combined_narrow_east_min_cost]}，" \
       "计划 #{Gsb60098::Report.plan_label(result[:headline][:combined_narrow_east_best_plan])}（A 一条同时服务三条路线）。"
  puts
  puts "结构化结果已写入 gsb60098/result.json"
end
