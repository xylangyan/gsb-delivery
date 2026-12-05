# encoding: utf-8

module Gsb60098
  # 当一张附表会多放或少放一个值时，用原库的 with_fallback、get_config 和
  # 一个批准默认对象重新打开合并，逐条指出实际读错的路径与值。
  module Diagnostics
    module_function

    # 显式重开“东区”这一处：候选 JSON（按计划装阻挡）取出 east 子配置，
    # 与批准默认对象的 east 子配置做 with_fallback，再读 route.early。
    # 这正是题目要求的原库重开路径，不使用任何缓存结论。
    def reopen_east(archive, defaults, table, plan_ids, defaults_name = :base)
      default_config = defaults.public_send(defaults_name)
      default_east = default_config.get_config("east")
      default_early =
        if default_east.has_path?("route.early")
          default_east.get_string("route.early")
        else
          nil
        end

      marked = archive.with_entries(table, plan_ids)
      site_east = marked.get_config("east")
      reopened = site_east.with_fallback(default_east).resolve(Routes::RESOLVE_OPTS)
      early_state = Routes.path_state(reopened, "route.early")

      # 对照：同样的 JSON 但不装任何东区阻挡。
      plain_east = archive.config.get_config("east")
      reopened_plain = plain_east.with_fallback(default_east).resolve(Routes::RESOLVE_OPTS)
      plain_early_state = Routes.path_state(reopened_plain, "route.early")

      {
        plan_ids: plan_ids,
        defaults_name: defaults_name,
        default_east_unwrapped: default_east.root.unwrapped,
        default_route_early: default_early,
        marked_east_ignores_fallbacks: site_east.root.ignores_fallbacks?,
        reopened_marked_east: reopened.root.unwrapped,
        marked_route_early_state: early_state,
        reopened_plain_east: reopened_plain.root.unwrapped,
        plain_route_early_state: plain_early_state
      }
    end

    # 重开“北区 levels 工位”这一处：get_config("north.levels") + 批准默认 {wet=2}。
    def reopen_levels_workstation(archive, defaults, table, plan_ids)
      sub_default = defaults.levels_wet2
      marked = archive.with_entries(table, plan_ids)
      site_levels = marked.get_config("north.levels")
      reopened = site_levels.with_fallback(sub_default).resolve(Routes::RESOLVE_OPTS)
      wet_state = Routes.path_state(reopened, "wet")

      plain_levels = archive.config.get_config("north.levels")
      reopened_plain = plain_levels.with_fallback(sub_default).resolve(Routes::RESOLVE_OPTS)
      plain_wet_state = Routes.path_state(reopened_plain, "wet")

      {
        plan_ids: plan_ids,
        default_wet: sub_default.get_int("wet"),
        marked_levels_ignores_fallbacks: site_levels.root.ignores_fallbacks?,
        reopened_marked_levels: reopened.root.unwrapped,
        marked_wet_state: wet_state,
        reopened_plain_levels: reopened_plain.root.unwrapped,
        plain_wet_state: plain_wet_state
      }
    end

    def findings_report(solution)
      lines = []
      solution.rows.each do |row|
        next if row[:feasible]
        lines << "计划 {#{row[:ids].join(",")}} 费用 #{row[:cost]}："
        row[:findings].each do |finding|
          lines << "  - #{finding.to_line}"
        end
      end
      lines
    end
  end
end
