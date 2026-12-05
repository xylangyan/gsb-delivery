# encoding: utf-8
require "json"

module Gsb60098
  # 把规划结果、逐条路线归因与原库重开诊断格式化成可读报告 / 结构化 JSON。
  module Report
    module_function

    def banner(title)
      puts
      puts "=" * 78
      puts title
      puts "=" * 78
    end

    def section(title)
      puts
      puts "-" * 78
      puts title
      puts "-" * 78
    end

    def plan_label(ids)
      ids.empty? ? "{}（空表）" : "{#{ids.join("+")}}"
    end

    # 每个子集在三条路线关键路径上的实际状态，作为“分别核”的证据表。
    def subset_table(solution)
      scenario = solution.scenario
      puts "子集总数：#{solution.rows.size}（审批条不可拆分；每条组内路径一起装阻挡）"
      puts
      header = format("%-12s %4s %-22s %-22s %-18s %-16s %-10s",
                      "计划", "费用", "W:n.route.early", "W:n.levels.wet",
                      "W:e.route.early", "G:n.levels.wet", "D:n.levels.wet")
      puts header
      puts "-" * header.length
      solution.rows.each do |row|
        run = row[:run]
        w_early = state_brief(run, Routes::ROUTE_WHOLE, "north.route.early")
        w_wet = state_brief(run, Routes::ROUTE_WHOLE, "north.levels.wet")
        e_early = state_brief(run, Routes::ROUTE_WHOLE, "east.route.early")
        g_wet = state_brief(run, Routes::ROUTE_SUB_GET, "wet")
        d_wet = state_brief(run, Routes::ROUTE_DEFAULTS_THEN_GET, "wet")
        verdict = row[:feasible] ? "FEASIBLE" : "no"
        puts format("%-12s %4d %-22s %-22s %-18s %-16s %-10s #{verdict}",
                    plan_label(row[:ids]), row[:cost], w_early, w_wet, e_early, g_wet, d_wet)
      end
      puts
      best = solution.best
      puts "=> 最小总费用 #{best[:cost]}：#{plan_label(best[:ids])}"
      puts "   选中条目实际阻挡路径："
      best[:run].flags.each do |path_key, blocked|
        next unless blocked
        elements = path_key.split("\0")
        puts "     - #{ActualPath.from_elements(elements).render}"
      end
      puts "   合并效果复用缓存：命中 #{solution.cache_stats[:hits]} / " \
           "未命中 #{solution.cache_stats[:misses]}（缓存键数 #{solution.cache_stats[:entries]}）"
    end

    def state_brief(run, route, path)
      state = run.state(route, path)
      return "?" if state.nil?
      case state[:state]
      when :absent then "absent"
      when :null then "null"
      when :present then state[:value].inspect
      when :error then "ERROR"
      else state[:state].to_s
      end
    end

    def attribution_table(solution)
      puts "逐条起机路线回列（最优计划 #{plan_label(solution.best_ids)}，费用 #{solution.minimum_cost}）："
      puts
      Scenario::ROUTE_KEYS.each do |route|
        attr = solution.attribution[route]
        puts "  #{Routes::NAMES[route]} [#{route}]"
        puts "    作用域内条目(engaged)：#{attr[:engaged].empty? ? "无" : attr[:engaged].join(", ")}"
        puts "    留一法必需(necessary)：#{attr[:necessary].empty? ? "无（表内其他条目可兜底）" : attr[:necessary].join(", ")}"
      end
    end

    def reopen_east_text(trace)
      puts "  批准默认(#{trace[:defaults_name]}) east 子配置：#{trace[:default_east_unwrapped].inspect}"
      puts "  批准默认提供 east.route.early = #{trace[:default_route_early].inspect}"
      puts "  计划 #{plan_label(trace[:plan_ids])} 下 east 子对象 ignores_fallbacks=#{trace[:marked_east_ignores_fallbacks]}"
      puts "    get_config(\"east\").with_fallback(D.east).resolve -> #{trace[:reopened_marked_east].inspect}"
      puts "    重读 route.early：#{trace[:marked_route_early_state][:state]} " \
           "#{trace[:marked_route_early_state][:value].inspect}"
      puts "  对照：不装东区阻挡时同一重开 -> #{trace[:reopened_plain_east].inspect}"
      puts "    重读 route.early：#{trace[:plain_route_early_state][:state]} " \
           "#{trace[:plain_route_early_state][:value].inspect}"
    end

    def reopen_levels_text(trace)
      puts "  工位批准默认 { wet = #{trace[:default_wet]} }"
      puts "  计划 #{plan_label(trace[:plan_ids])} 下 north.levels 子对象 ignores_fallbacks=#{trace[:marked_levels_ignores_fallbacks]}"
      puts "    get_config(\"north.levels\").with_fallback({wet=2}).resolve -> #{trace[:reopened_marked_levels].inspect}"
      puts "    重读 wet：#{trace[:marked_wet_state][:state]} #{trace[:marked_wet_state][:value].inspect}"
      puts "  对照：无附表 -> #{trace[:reopened_plain_levels].inspect}"
      puts "    重读 wet：#{trace[:plain_wet_state][:state]} #{trace[:plain_wet_state][:value].inspect}"
    end

    def literal_demo(archive)
      demo_json = JSON.generate(
        "north" => { "levels" => { "dry" => 1 } },
        "north.levels" => { "literal_key" => true }
      )
      cfg = Gsb60098.parse_json(demo_json)
      puts "演示 JSON（同时含两级对象与字面点键）：#{demo_json}"
      nested = ActualPath.parse("north.levels")
      literal = ActualPath.parse('"north.levels"')
      puts "  路径串 \"north.levels\"     实际元素=#{nested.elements.inspect} -> get_config 结果 #{cfg.get_config("north.levels").root.unwrapped.inspect}"
      puts "  路径串 '\"north.levels\"'   实际元素=#{literal.elements.inspect} -> get_config 结果 #{cfg.get_config('"north.levels"').root.unwrapped.inspect}"

      table = ApprovalTable.new([
        ApprovalEntry.new("C", 1, ["north.levels"]),
        ApprovalEntry.new("L", 1, ['"north.levels"'])
      ])
      marked_nested = archive.class.new(demo_json).with_entries(table, ["C"])
      flags_nested = archive.blocking_flags(marked_nested).select { |_, blocked| blocked }
      marked_literal = archive.class.new(demo_json).with_entries(table, ["L"])
      flags_literal = archive.blocking_flags(marked_literal).select { |_, blocked| blocked }
      puts "  选 C（未加引号 north.levels）后阻挡标记落在：#{flags_nested.keys.map { |k| ActualPath.from_elements(k.split("\0")).render }.inspect}"
      puts "  选 L（引号字面键）后阻挡标记落在：#{flags_literal.keys.map { |k| ActualPath.from_elements(k.split("\0")).render }.inspect}"
      puts "  => 字面键 north.levels 与两级对象 north/levels 各按各的实际路径计算，互不误点。"
    end

    # 结构化结论，供机器校验 / result.json。
    def result_json(canonical: nil, overlap: nil, literal: nil, diagnostics: nil)
      {
        question: "GSB1109-PERSONAL-60098",
        generated_at: Time.now.utc.iso8601,
        archive_json: Gsb60098.data_path("archive.json"),
        canonical_scenarios: canonical,
        overlap_demo: overlap,
        literal_path_demo: literal,
        diagnostics: diagnostics
      }
    end

    def solution_json(solution, table = nil)
      {
        scenario: solution.scenario.id,
        title: solution.scenario.title,
        minimum_cost: solution.minimum_cost,
        best_plan: solution.best_ids,
        best_entry_costs: table ? solution.best_ids.map { |id| { id: id, cost: table[id].cost, paths: table[id].paths.map(&:source) } } : nil,
        attribution: solution.attribution.transform_values do |attr|
          { engaged: attr[:engaged], necessary: attr[:necessary] }
        end,
        feasible_plans: solution.feasible_rows.map do |row|
          { ids: row[:ids], cost: row[:cost] }
        end,
        cache_stats: solution.cache_stats
      }
    end
  end
end
