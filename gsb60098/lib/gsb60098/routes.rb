# encoding: utf-8

module Gsb60098
  # 站点的三种登记路线。全部只调用原库的 with_fallback / get_config / resolve，
  # 合并顺序与题目描述一一对应。
  module Routes
    RESOLVE_OPTS = Hocon::ConfigResolveOptions.defaults

    ROUTE_WHOLE = :whole_tree
    ROUTE_SUB_GET = :sub_get_then_defaults
    ROUTE_DEFAULTS_THEN_GET = :defaults_then_sub_get

    NAMES = {
      ROUTE_WHOLE => "整树接默认",
      ROUTE_SUB_GET => "先 get_config 子配置再接默认",
      ROUTE_DEFAULTS_THEN_GET => "先接站点默认再取子配置"
    }.freeze

    # 路线一：整棵 JSON 树（已按附表装好阻挡标记）直接 with_fallback 批准默认。
    def self.whole_tree(source_config, defaults_config)
      source_config.with_fallback(defaults_config).resolve(RESOLVE_OPTS)
    end

    # 路线二：先 get_config 取出子配置（阻挡标记随对象本身带出），
    # 再把该子路线允许的批准默认作为后备合并。
    # sub_path_expr 用 HOCON 路径语法，例如 "north.levels"；
    # 字面键则传 '"north.levels"'。
    def self.sub_get_then_defaults(source_config, sub_path_expr, sub_defaults_config)
      sub_config = source_config.get_config(sub_path_expr)
      sub_config.with_fallback(sub_defaults_config).resolve(RESOLVE_OPTS)
    end

    # 路线三：先把整棵树与批准默认合并并 resolve，再 get_config 取子配置。
    def self.defaults_then_sub_get(source_config, defaults_config, sub_path_expr)
      whole = source_config.with_fallback(defaults_config).resolve(RESOLVE_OPTS)
      whole.get_config(sub_path_expr)
    end

    # 读取一条路径的实际状态，供验收/诊断报告使用。
    # 返回 { path:, state: :present|:absent, value:, type: }。
    def self.path_state(config, path_expr)
      path = Hocon::Impl::Path.new_path(path_expr)
      begin
        peeked = config.root.peek_path(path)
      rescue Hocon::ConfigError::ConfigError
        return { path: path_expr, elements: elements_of(path), state: :error, value: nil }
      end
      if peeked.nil?
        return { path: path_expr, elements: elements_of(path), state: :absent, value: nil, type: nil }
      end
      if peeked.value_type == Hocon::ConfigValueType::NULL
        return { path: path_expr, elements: elements_of(path), state: :null, value: nil, type: "NULL" }
      end
      {
        path: path_expr,
        elements: elements_of(path),
        state: :present,
        value: peeked.unwrapped,
        type: Hocon::ConfigValueType.value_type_name(peeked.value_type)
      }
    rescue Hocon::ConfigError::ConfigMissingError
      { path: path_expr, elements: elements_of(path), state: :absent, value: nil, type: nil }
    end

    def self.elements_of(path)
      elements = []
      cursor = path
      while cursor
        elements << cursor.first
        cursor = cursor.remainder
      end
      elements
    end
  end
end
