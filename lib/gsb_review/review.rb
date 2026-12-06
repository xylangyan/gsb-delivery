# frozen_string_literal: true

require 'json'
require_relative 'model'
require_relative 'runner'
require_relative 'evidence'
require_relative 'planner'
require_relative 'double'

module GsbReview
  # 一次本机复核的完整编排：
  # 实际读取 → 票联排除 → 最低费用票单（补查前固定）→ 离线替身补查 → 最终补入清单。
  class Review
    attr_reader :case_, :path, :runs, :baseline, :plan, :application, :receipts

    def initialize(case_, path: :ruby, read_now: true)
      @case_ = case_
      @path = path
      @runs = []
      @baseline = nil
      @plan = nil
      @application = nil
      @receipts = []
      run! if read_now
    end

    # 阶段一：用全部核准配置实际读取原件，再用现存票联排除不可能配置，最后出固定票单。
    def run!
      @runs = Runner.read_case(case_, path: path)
      @baseline = Evidence.filter(@runs, case_.stubs)
      if @baseline.ok?
        @plan = Planner.plan(case_, @runs, @baseline.survivors)
      end
      self
    end

    # 阶段二：用离线补查替身回放规划票单的回执，再过滤一次，得到最终剩余配置。
    def apply_offline_double!
      raise IncompatibleRecordsError, baseline.conflict.message if baseline.conflict
      return @application if @application

      @receipts = LookupDouble.new(case_).fetch_plan(plan)
      query_records = @receipts.flat_map(&:records)
      @application = Evidence.filter(@runs, case_.stubs + query_records)
      @application
    end

    def final_survivors
      application ? application.survivors : baseline.survivors
    end

    # 每个复核单元格在当前剩余配置下的共同结论。
    def field_report(survivor_ids = final_survivors)
      survivor_runs = runs.select { |r| survivor_ids.include?(r.config_id) }
      raise Error, '没有剩余配置，无法生成补入清单' if survivor_runs.empty?

      row_count = survivor_runs.map(&:row_count).max
      case_.fields.flat_map do |field|
        (1..row_count).map do |row|
          facts_by_config = survivor_runs.map { |run| [run.config_id, run.fact_at(row, field)] }
          facts = facts_by_config.map(&:last)
          unanimous = facts.all? { |fact| fact.same_as?(facts.first) }
          FieldEntry.new(
            row: row,
            field: field,
            determined: unanimous,
            fact: unanimous ? facts.first : nil,
            facts_by_config: facts_by_config
          )
        end
      end
    end

    def baseline_field_report
      field_report(baseline.survivors)
    end

    # 供机器消费的完整 JSON 结构。
    def to_h
      conflict = baseline.conflict || application&.conflict
      {
        'case' => case_.name,
        'dir' => case_.dir,
        'csv' => case_.csv_path,
        'parser_path' => path.to_s,
        'native_extension_loaded' => NativePath.available?,
        'configs' => case_.configs.map { |c| { 'id' => c.id, 'label' => c.label } },
        'stubs' => case_.stubs.map(&:to_h),
        'baseline' => {
          'surviving_configs' => baseline.survivors,
          'conflict' => baseline.conflict&.to_h,
          'steps' => baseline.steps.map(&:to_h)
        },
        'plan' => plan&.to_h,
        'application' => application ? {
          'surviving_configs' => application.survivors,
          'conflict' => application.conflict&.to_h,
          'applied_tickets' => receipts.map { |r| r.ticket.id }
        } : nil,
        'receipts' => receipts.map(&:to_h),
        'fields' => conflict ? [] : field_report.map(&:to_h)
      }
    end

    def to_json(*args)
      JSON.pretty_generate(to_h, *args)
    end
  end

  # 一个 (行,列) 的补入结论。
  class FieldEntry
    attr_reader :row, :field, :determined, :fact, :facts_by_config

    def initialize(row:, field:, determined:, fact:, facts_by_config:)
      @row = row
      @field = field
      @determined = determined
      @fact = fact
      @facts_by_config = facts_by_config
    end

    def new_warehouse_descriptor
      return nil unless determined

      descriptor =
        case fact.state
        when :absent
          { 'mode' => 'omit_key', 'kind' => 'absent', 'instruction' => '新仓记录中不出现该键（区别于 NULL 与空字符串）' }
        when :nil
          { 'mode' => 'set_null', 'kind' => 'nil', 'ruby_class' => fact.ruby_class, 'instruction' => '新仓保留该键，值写 NULL（NilClass）' }
        when :string
          { 'mode' => 'set_text', 'kind' => 'string', 'value' => fact.value, 'ruby_class' => fact.ruby_class,
            'instruction' => "新仓按文本照原样补入 #{fact.value.inspect}（保持 String，不转数值）" }
        when :numeric
          { 'mode' => 'set_number', 'kind' => 'numeric', 'value' => fact.value, 'ruby_class' => fact.ruby_class,
            'instruction' => "新仓按数值照原样补入 #{fact.value.inspect}（#{fact.ruby_class}）" }
        when :ruby
          { 'mode' => 'set_ruby', 'kind' => 'ruby', 'value' => fact.to_h['value'], 'ruby_class' => fact.ruby_class,
            'instruction' => "新仓按当时 Ruby 值与类型补入 #{fact.ruby_class}" }
        end
      descriptor.merge('row' => row, 'field' => field)
    end

    def to_h
      if determined
        {
          'row' => row,
          'field' => field,
          'determined' => true,
          'fact' => fact.to_h,
          'new_warehouse' => new_warehouse_descriptor
        }
      else
        {
          'row' => row,
          'field' => field,
          'determined' => false,
          'divergent_facts' => facts_by_config.map do |config_id, fact|
            { 'config' => config_id, 'fact' => fact.to_h }
          end
        }
      end
    end
  end
end
