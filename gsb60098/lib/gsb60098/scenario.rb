# encoding: utf-8

module Gsb60098
  # 一条验收差异：多放（默认值漏进）、少放（该来的值被阻挡）、值错或与神谕不符。
  Finding = Struct.new(:route, :path, :kind, :actual, :expected, :message, keyword_init: true) do
    def to_line
      "[#{Routes::NAMES[route] || route}] #{path}: #{message} " \
        "(actual=#{actual.inspect}, expected=#{expected.inspect})"
    end
  end

  # 一个计划在一个场景下跑完全部三条登记路线的结果。
  class Run
    attr_reader :plan_ids, :signature, :marked, :r1, :r2, :r3, :states, :unwrapped, :flags

    def initialize(plan_ids, signature, marked, r1, r2, r3, states, unwrapped, flags)
      @plan_ids = plan_ids
      @signature = signature
      @marked = marked
      @r1 = r1
      @r2 = r2
      @r3 = r3
      @states = states
      @unwrapped = unwrapped
      @flags = flags
    end

    def state(route_key, path_expr)
      @states[route_key].find { |item| item[:path] == path_expr }
    end
  end

  # 验收场景：登记路线集合 + 每条路线“允许的已解析默认对象” + 验收事实。
  class Scenario
    attr_reader :id, :title, :scope, :defaults_name, :east_mode

    ROUTE_KEYS = [Routes::ROUTE_WHOLE, Routes::ROUTE_SUB_GET, Routes::ROUTE_DEFAULTS_THEN_GET].freeze
    SUB_PATH = "north.levels"

    def initialize(id, title, scope, defaults_name, east_mode)
      @id = id
      @title = title
      @scope = scope            # :north_only 或 :combined
      @defaults_name = defaults_name  # DefaultObjects 上的方法名：base / narrow_east
      @east_mode = east_mode    # :ignored / :merge_default / :no_added
    end

    def self.north_only
      new("north_only", "北区单独核（只验收 north 相关登记路线与默认）", :north_only, :base, :ignored)
    end

    def self.combined_base
      new("combined_base", "合看北区+东区·基线批准默认 D0（east.route.early 应进来）",
          :combined, :base, :merge_default)
    end

    def self.combined_narrow_east
      new("combined_narrow_east", "合看北区+东区·东区默认收窄 D1（不为 east 添加原没有的值）",
          :combined, :narrow_east, :no_added)
    end

    def defaults_config(defaults)
      defaults.public_send(@defaults_name)
    end

    # 各路线要读取的路径（R2/R3 的根已经是 north.levels 子配置，用相对路径）。
    def tracked_paths
      {
        Routes::ROUTE_WHOLE => [
          "north.route.early", "north.levels.wet", "north.levels.dry", "north.route",
          "east.route.early", "east.route", "east"
        ],
        Routes::ROUTE_SUB_GET => ["wet", "dry"],
        Routes::ROUTE_DEFAULTS_THEN_GET => ["wet", "dry"]
      }
    end

    # 用候选 JSON+附表配置跑三条路线（全部经原库 with_fallback/get_config/resolve）。
    def evaluate(archive, defaults, plan_ids, table)
      marked = archive.with_entries(table, plan_ids)
      default_cfg = defaults_config(defaults)

      r1 = Routes.whole_tree(marked, default_cfg)
      r2 = Routes.sub_get_then_defaults(marked, SUB_PATH, defaults.levels_wet2)
      r3 = Routes.defaults_then_sub_get(marked, default_cfg, SUB_PATH)

      states = {}
      unwrapped = {}
      [
        [Routes::ROUTE_WHOLE, r1],
        [Routes::ROUTE_SUB_GET, r2],
        [Routes::ROUTE_DEFAULTS_THEN_GET, r3]
      ].each do |key, config|
        states[key] = tracked_paths[key].map { |path| Routes.path_state(config, path) }
        unwrapped[key] = config.root.unwrapped
      end

      Run.new(plan_ids, table.marker_signature(plan_ids), marked, r1, r2, r3,
              states, unwrapped, archive.blocking_flags(marked))
    end

    # 神谕：同一场景、同一批批准默认，直接用原站 HOCON（自带 null 重复写产生的
    # 阻挡标记）跑同样三条路线。
    def oracle_run(archive, defaults)
      oracle_source = archive.native_station
      default_cfg = defaults_config(defaults)

      r1 = Routes.whole_tree(oracle_source, default_cfg)
      r2 = Routes.sub_get_then_defaults(oracle_source, SUB_PATH, defaults.levels_wet2)
      r3 = Routes.defaults_then_sub_get(oracle_source, default_cfg, SUB_PATH)

      states = {}
      unwrapped = {}
      [
        [Routes::ROUTE_WHOLE, r1],
        [Routes::ROUTE_SUB_GET, r2],
        [Routes::ROUTE_DEFAULTS_THEN_GET, r3]
      ].each do |key, config|
        states[key] = tracked_paths[key].map { |path| Routes.path_state(config, path) }
        unwrapped[key] = config.root.unwrapped
      end
      Run.new([], "oracle", oracle_source, r1, r2, r3, states, unwrapped,
              archive.blocking_flags(oracle_source))
    end

    # 依据题目给定的验收事实 + 与原库神谕的合并结果比对，列出全部差异。
    def findings(run, oracle, defaults)
      findings = []
      base = defaults.base

      # ---- 路线一：整树接默认 ----
      add_absent!(findings, run, Routes::ROUTE_WHOLE, "north.route.early",
                  base.get_string("north.route.early"),
                  "原站 north 的 null 重复写在 north 对象上留下阻挡，默认 early 不得并入")
      add_absent!(findings, run, Routes::ROUTE_WHOLE, "north.levels.wet",
                  base.get_string("north.levels.wet"),
                  "north/north.levels 的阻挡使默认 wet 不得并入")
      add_value!(findings, run, Routes::ROUTE_WHOLE, "north.levels.dry", 1,
                 "附表不得改动 JSON 既有字段或值")
      add_object_hash!(findings, run, Routes::ROUTE_WHOLE, "north.route", {},
                       "JSON 里 north.route 本来就是空对象")

      case @east_mode
      when :merge_default
        add_value!(findings, run, Routes::ROUTE_WHOLE, "east.route.early",
                   base.get_string("east.route.early"),
                   "east 从未被 null 覆盖、无阻挡，基线默认 east.route.early 必须正常并入")
      when :no_added
        add_absent!(findings, run, Routes::ROUTE_WHOLE, "east.route.early", nil,
                    "收窄后的东区默认不含 early；east 不得被添加任何原来没有的值")
        add_object_hash!(findings, run, Routes::ROUTE_WHOLE, "east.route", {},
                         "收窄默认 east.route={} 不新增值，合并后仍应为空对象")
        add_object_hash!(findings, run, Routes::ROUTE_WHOLE, "east", { "route" => {} },
                         "east 结果必须与旧档 JSON 原值一致")
      end

      # ---- 路线二：先 get_config("north.levels") 再接 { wet = 2 } ----
      add_absent!(findings, run, Routes::ROUTE_SUB_GET, "wet", 2,
                  "摘出的 north.levels 自带阻挡时，工位默认 {wet=2} 不得并入")
      add_value!(findings, run, Routes::ROUTE_SUB_GET, "dry", 1,
                 "子配置里 JSON 原有 dry=1 必须保留")

      # ---- 路线三：先整树接默认再 get_config("north.levels") ----
      add_absent!(findings, run, Routes::ROUTE_DEFAULTS_THEN_GET, "wet",
                  base.get_string("north.levels.wet"),
                  "整树默认合并阶段的 north/north.levels 阻挡必须带到取出的子配置")
      add_value!(findings, run, Routes::ROUTE_DEFAULTS_THEN_GET, "dry", 1,
                 "取出的 north.levels 保留 JSON 原有 dry=1")

      # ---- 与原库神谕的真合并结果比对（只比对本场景验收范围） ----
      compare_oracle!(findings, run, oracle)
      findings
    end

    def accepts?(run, oracle, defaults)
      findings(run, oracle, defaults).empty?
    end

    private

    def add_absent!(findings, run, route, path, expected_default, message)
      state = run.state(route, path)
      return if state.nil? || state[:state] == :absent || state[:state] == :null
      findings << Finding.new(
        route: route, path: path, kind: :unexpected_present,
        actual: state[:value], expected: :absent,
        message: "#{message}；默认对象在该路径提供 #{expected_default.inspect}"
      )
    end

    def add_value!(findings, run, route, path, expected, message)
      state = run.state(route, path)
      actual = state&.dig(:value)
      return if state && state[:state] == :present && actual == expected
      findings << Finding.new(
        route: route, path: path,
        kind: state.nil? || state[:state] != :present ? :missing_expected : :wrong_value,
        actual: actual, expected: expected, message: message
      )
    end

    def add_object_hash!(findings, run, route, path, expected_hash, message)
      state = run.state(route, path)
      actual = state&.dig(:value)
      return if state && state[:state] == :present && actual == expected_hash
      findings << Finding.new(
        route: route, path: path,
        kind: state.nil? || state[:state] != :present ? :missing_expected : :wrong_value,
        actual: actual, expected: expected_hash, message: message
      )
    end

    def compare_oracle!(findings, run, oracle)
      ROUTE_KEYS.each do |route|
        candidate = run.unwrapped[route]
        truth = oracle.unwrapped[route]
        if @scope == :north_only && route == Routes::ROUTE_WHOLE
          candidate = candidate["north"]
          truth = truth["north"]
        end
        next if candidate == truth
        findings << Finding.new(
          route: route, path: "<root>", kind: :oracle_mismatch,
          actual: candidate, expected: truth,
          message: "候选 JSON+附表的真合并结果与原站 HOCON with_fallback/get_config 神谕不一致"
        )
      end
    end
  end
end
