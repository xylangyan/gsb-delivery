# encoding: utf-8

module Gsb60098
  # 合并效果复用缓存：不同条目子集只要落到同一组实际阻挡路径（同一签名），
  # 重建出的带标记 JSON 配置相同，三条路线的 with_fallback/get_config 结果
  # 就可直接复用，不重复用原库重开合并。
  class MergeCache
    def initialize
      @store = {}
      @hits = 0
      @misses = 0
    end

    def fetch(key)
      if @store.key?(key)
        @hits += 1
        @store[key]
      else
        @misses += 1
        value = yield
        @store[key] = value
        value
      end
    end

    attr_reader :hits, :misses

    def stats
      { hits: @hits, misses: @misses, entries: @store.size }
    end
  end

  # 一次规划的完整结果：每个子集的评估行 + 最优可行计划 + 每条路线的条目归因。
  class Solution
    attr_reader :scenario, :rows, :best, :cache_stats, :oracle, :attribution

    def initialize(scenario, rows, best, cache_stats, oracle, attribution)
      @scenario = scenario
      @rows = rows
      @best = best          # { ids:, cost:, run:, findings: }
      @cache_stats = cache_stats
      @oracle = oracle
      @attribution = attribution
    end

    def minimum_cost
      @best[:cost]
    end

    def best_ids
      @best[:ids]
    end

    def feasible_rows
      @rows.select { |row| row[:feasible] }
    end
  end

  class Planner
    def initialize(archive, table, defaults, cache = MergeCache.new)
      @archive = archive
      @table = table
      @defaults = defaults
      @cache = cache
    end

    attr_reader :cache

    # 评估一个条目子集（带复用缓存）。
    def evaluate(plan_ids, scenario)
      signature = @table.marker_signature(plan_ids)
      defaults_fp = @defaults.fingerprint(scenario.defaults_config(@defaults))
      key = [scenario.id, signature.join(","), defaults_fp].join("|")
      @cache.fetch(key) do
        scenario.evaluate(@archive, @defaults, plan_ids, @table)
      end
    end

    def solve(scenario)
      oracle = scenario.oracle_run(@archive, @defaults)

      rows = @table.subsets.map do |ids|
        run = evaluate(ids, scenario)
        findings = scenario.findings(run, oracle, @defaults)
        {
          ids: ids,
          cost: @table.cost_of(ids),
          signature: @table.marker_signature(ids),
          run: run,
          findings: findings,
          feasible: findings.empty?
        }
      end

      feasible = rows.select { |row| row[:feasible] }
      best = feasible.min_by do |row|
        [row[:cost], row[:ids].size, row[:ids].sort.join(",")]
      end
      raise "no feasible plan for #{scenario.id}" if best.nil?

      attribution = attribute_routes(scenario, oracle, best[:ids])
      Solution.new(scenario, rows, best, @cache.stats, oracle, attribution)
    end

    # 对最优计划逐条路线做归因：
    #   engaged  —— 该条目组里有实际路径落在本路线的访问/合并作用域内；
    #   necessary —— 做留一法（去掉该条目后本路线验收出现差异）则该条目必需。
    def attribute_routes(scenario, oracle, best_ids)
      attribution = {}
      Scenario::ROUTE_KEYS.each do |route|
        engaged = best_ids.select { |id| engages_route?(@table[id].paths, route) }
        necessary = []
        best_ids.each do |id|
          reduced = best_ids - [id]
          run = evaluate(reduced, scenario)
          route_findings = scenario.findings(run, oracle, @defaults)
                                   .select { |finding| finding.route == route }
          necessary << id if route_findings.any?
        end
        attribution[route] = { engaged: engaged, necessary: necessary }
      end
      attribution
    end

    # 判定一组条目路径是否落在某条路线的作用域。
    # R1 整树根起合并：所有被标记对象都在作用域。
    # R2 直接 get_config("north.levels")：只有标记在该子根或其后代才随子配置装入；
    #    父级 north 的标记留在父树，不进入摘出的子配置。
    # R3 先整树合并再取 north.levels：根到子路径链上的祖先标记（north）与
    #    子根自身/后代标记（north.levels）都参与。
    def engages_route?(paths, route)
      sub = ActualPath.parse(Scenario::SUB_PATH)
      paths.any? do |path|
        case route
        when Routes::ROUTE_WHOLE
          true
        when Routes::ROUTE_SUB_GET
          sub.prefix_of?(path) # path == north.levels 或其后代
        when Routes::ROUTE_DEFAULTS_THEN_GET
          path.prefix_of?(sub) || sub.prefix_of?(path)
        else
          false
        end
      end
    end
  end
end
