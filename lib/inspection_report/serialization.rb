# frozen_string_literal: true

require "json"
require "yaml"

module InspectionReport
  # 序列化辅助：先经 JSON 往返得到纯数据树，再 dump YAML，
  # 避免同一 Ruby 对象被多次引用时 Psych 生成锚点/别名，
  # 保证落盘班报是干净、可被任意 YAML 读取器重开的明细。
  module Serialization
    module_function

    def pure_data(value)
      JSON.parse(JSON.generate(value))
    rescue JSON::GeneratorError
      case value
      when Hash then value.each_with_object({}) { |(key, item), result| result[key.to_s] = pure_data(item) }
      when Array then value.map { |item| pure_data(item) }
      else value.to_s
      end
    end

    def yaml_dump(data)
      YAML.dump(pure_data(data))
    end

    def yaml_load(content)
      YAML.safe_load(content, permitted_classes: [], permitted_symbols: [], aliases: true)
    end
  end

  def self.yaml_dump(data)
    Serialization.yaml_dump(data)
  end

  def self.yaml_load(content)
    Serialization.yaml_load(content)
  end
end
