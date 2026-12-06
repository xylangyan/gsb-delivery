# frozen_string_literal: true

require_relative 'model'

module GsbReview
  # 把票联/回执记录与各配置实际读出的 Fact 投影进行比对，逐记录排除不可能的配置。
  module Evidence
    module_function

    # 一条已知记录是否与某配置在该 (行,列) 留下的事实相容。
    def record_matches?(record, fact)
      projected = fact.observation(record.granularity)
      observation_matches?(record.granularity, projected, record.observed)
    end

    # 按粒度比较“配置投影出的可核查内容”与“票联/回执记录的内容”。
    # 粒度固定：纸面记录永远不会被拿来比对 Ruby 类型，键探针也不会升级成完整值。
    def observation_matches?(granularity, projected, recorded)
      recorded = stringify_keys(recorded)
      case granularity
      when 'paper'
        return false unless recorded['surface'] == projected['surface']
        if projected['surface'] == 'text'
          return false unless recorded['text'].to_s == projected['text'].to_s
        end
        true
      when 'key'
        normalize_bool(recorded['key_present']) == projected['key_present']
      when 'ruby_value'
        ruby_value_matches?(projected, recorded)
      else
        raise ArgumentError, "unknown granularity: #{granularity.inspect}"
      end
    end

    # 顺序应用已知核查记录；返回每步相容集合与第一个使候选集清空的记录（冲突）。
    def filter(runs, records)
      runs_by_id = runs.each_with_object({}) { |r, acc| acc[r.config_id] = r }
      survivors = runs.map(&:config_id)
      steps = []

      records.each_with_index do |record, index|
        alive_runs = runs.select { |r| survivors.include?(r.config_id) }
        compatible = alive_runs.select { |run| record_matches?(record, run.fact_at(record.row, record.field)) }
                               .map(&:config_id)
        eliminated = survivors - compatible
        steps << FilterStep.new(record: record, compatible_ids: compatible, eliminated_ids: eliminated, index: index)
        survivors = compatible

        if survivors.empty?
          conflict = build_conflict(record, index, runs)
          return FilterResult.new(survivors: [], steps: steps, conflict: conflict)
        end
      end

      FilterResult.new(survivors: survivors, steps: steps, conflict: nil)
    end

    def build_conflict(record, index, all_runs)
      diagnostics = all_runs.map do |run|
        fact = run.fact_at(record.row, record.field)
        {
          'config_id' => run.config_id,
          'projected' => fact.observation(record.granularity),
          'fact' => fact.to_h
        }
      end
      Conflict.new(record: record, index: index, diagnostics: diagnostics)
    end

    def ruby_value_matches?(projected, recorded)
      return false unless recorded['state'].to_s == projected['state']
      if recorded.key?('ruby_class') && !recorded['ruby_class'].nil?
        return false unless recorded['ruby_class'].to_s == projected['ruby_class'].to_s
      end
      state = projected['state']
      case state
      when 'absent', 'nil'
        true
      when 'string'
        recorded['value'].to_s == projected['value'].to_s
      when 'numeric'
        compare_numeric(recorded['value'], projected['value'], recorded['ruby_class'])
      when 'ruby'
        recorded['value'] == projected['value']
      else
        false
      end
    end

    def compare_numeric(recorded_value, projected_value, ruby_class)
      return false if recorded_value.nil?
      case ruby_class&.to_s
      when 'Integer'
        Integer(recorded_value) == projected_value
      when 'Float'
        Float(recorded_value) == projected_value
      when 'BigDecimal'
        BigDecimal(recorded_value.to_s) == projected_value
      else
        recorded_value == projected_value
      end
    rescue ArgumentError, TypeError
      false
    end

    def normalize_bool(value)
      case value
      when true, 'true', 'TRUE', 1, '1' then true
      when false, 'false', 'FALSE', 0, '0' then false
      else value
      end
    end

    def stringify_keys(value)
      case value
      when Hash
        value.each_with_object({}) { |(k, v), acc| acc[k.to_s] = stringify_keys(v) }
      when Array
        value.map { |v| stringify_keys(v) }
      else
        value
      end
    end

    # 单条记录的过滤步骤。
    class FilterStep
      attr_reader :record, :compatible_ids, :eliminated_ids, :index

      def initialize(record:, compatible_ids:, eliminated_ids:, index:)
        @record = record
        @compatible_ids = compatible_ids
        @eliminated_ids = eliminated_ids
        @index = index
      end

      def to_h
        {
          'record' => record.to_h,
          'compatible_configs' => compatible_ids,
          'eliminated_configs' => eliminated_ids
        }
      end
    end

    # 第一个无法相容的已知核查记录及其逐配置投影诊断。
    class Conflict
      attr_reader :record, :index, :diagnostics

      def initialize(record:, index:, diagnostics:)
        @record = record
        @index = index
        @diagnostics = diagnostics
      end

      def message
        "第 #{index + 1} 条已知核查记录最先无法相容：#{record.description}"
      end

      def to_h
        { 'index' => index, 'record' => record.to_h, 'config_projections' => diagnostics }
      end
    end

    # 一次顺序过滤的结果。
    class FilterResult
      attr_reader :survivors, :steps, :conflict

      def initialize(survivors:, steps:, conflict:)
        @survivors = survivors
        @steps = steps
        @conflict = conflict
      end

      def ok?
        conflict.nil? && !survivors.empty?
      end
    end
  end
end
