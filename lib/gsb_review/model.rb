# frozen_string_literal: true

module GsbReview
  class Error < StandardError; end
  class CaseFormatError < Error; end
  class FieldResolutionError < Error; end
  class NativeExtensionUnavailable < Error; end
  class UnknownTicketError < Error; end
  class UnscheduledProbeError < Error; end
  class MissingReceiptError < Error; end
  class IncompatibleRecordsError < Error; end

  GRANULARITIES = %w[paper key ruby_value].freeze
  FACT_STATES = %i[absent nil string numeric ruby].freeze

  # 一个原件行 × 列在某个读入配置下留下的事实。
  # 四种（外加任意 Ruby 对象的 :ruby）事实在新仓里是不同事实：
  #   absent  —— 结果哈希里根本没有这个键
  #   nil     —— 键存在，值为 nil（NilClass）
  #   string  —— 留下字符串（含原值与 String 类型）
  #   numeric —— 留下数值（含值与 Integer/Float/BigDecimal 类型）
  class Fact
    attr_reader :row, :field, :state, :value, :ruby_class

    def initialize(row:, field:, state:, value: nil, ruby_class: nil)
      unless FACT_STATES.include?(state)
        raise ArgumentError, "unknown fact state: #{state.inspect}"
      end
      @row = row
      @field = field
      @state = state
      @value = value
      @ruby_class = ruby_class
    end

    def self.absent(row, field)
      new(row: row, field: field, state: :absent)
    end

    def self.from_value(row, field, value)
      if value.nil?
        new(row: row, field: field, state: :nil, ruby_class: 'NilClass')
      elsif value.is_a?(String)
        new(row: row, field: field, state: :string, value: value, ruby_class: 'String')
      elsif value.is_a?(Numeric)
        new(row: row, field: field, state: :numeric, value: value, ruby_class: value.class.name)
      else
        new(row: row, field: field, state: :ruby, value: value, ruby_class: value.class.name)
      end
    end

    def present?
      state != :absent
    end

    # 与另一个 Fact 是否为同一条事实：状态、Ruby 类型、值都必须一致。
    def same_as?(other)
      return false unless other.is_a?(Fact)
      return false unless state == other.state && ruby_class == other.ruby_class
      case state
      when :absent, :nil
        true
      when :string
        value == other.value
      when :numeric
        value == other.value && value.class == other.value.class
      when :ruby
        value == other.value
      end
    end

    # 旧纸面投影：没有值的栏位在纸上都是空格。纸面只能看到空白或印刷文字，
    # 无法区分 absent / nil / 空字符串，也无法确认 Ruby 类型。
    def paper_observation
      case state
      when :absent, :nil
        { 'surface' => 'blank' }
      when :string
        value.empty? ? { 'surface' => 'blank' } : { 'surface' => 'text', 'text' => value }
      when :numeric
        { 'surface' => 'text', 'text' => value.to_s }
      when :ruby
        { 'surface' => 'text', 'text' => value.inspect }
      end
    end

    # 按票联/补查票固定的粒度投影出可核查内容。
    def observation(granularity)
      case granularity
      when 'paper'
        paper_observation
      when 'key'
        { 'key_present' => present? }
      when 'ruby_value'
        ruby_value_observation
      else
        raise ArgumentError, "unknown granularity: #{granularity.inspect}"
      end
    end

    def ruby_value_observation
      obs = { 'state' => state.to_s }
      obs['ruby_class'] = ruby_class if ruby_class
      unless state == :absent || state == :nil
        obs['value'] = serialize_value(value)
      end
      obs
    end

    def to_h
      {
        'row' => row,
        'field' => field,
        'state' => state.to_s,
        'ruby_class' => ruby_class,
        'value' => (state == :absent || state == :nil) ? nil : serialize_value(value)
      }.compact
    end

    def inspect
      "#<GsbReview::Fact row=#{row} field=#{field.inspect} #{to_h.inspect}>"
    end

    private

    def serialize_value(value)
      case value
      when BigDecimal
        value.to_s('F')
      when Integer, Float, String, TrueClass, FalseClass, NilClass
        value
      else
        value.inspect
      end
    end
  end

  # 一张票能核查的一个固定探针：原件行号 + 原列名 + 固定粒度。
  class Probe
    attr_reader :row, :field, :granularity

    def initialize(row:, field:, granularity:)
      unless GRANULARITIES.include?(granularity)
        raise CaseFormatError, "探针粒度必须是 #{GRANULARITIES.join('/')}，得到 #{granularity.inspect}"
      end
      @row = Integer(row)
      @field = field.to_s
      @granularity = granularity
    end

    def same_probe?(other)
      other.respond_to?(:row) && other.row == row && other.field.to_s == field && other.granularity == granularity
    end

    def to_h
      { 'row' => row, 'field' => field, 'granularity' => granularity }
    end
  end

  # 可补查票号目录中的一张票：覆盖若干固定探针，收费只算一次。
  class Ticket
    attr_reader :id, :price, :title, :probes

    def initialize(id:, price:, probes:, title: nil)
      @id = id
      @price = Integer(price)
      raise CaseFormatError, "票 #{id.inspect} 价格必须为非负整数" if @price.negative?
      @title = title.to_s
      @probes = Array(probes).map { |p| p.is_a?(Probe) ? p : Probe.new(**p.to_h.transform_keys(&:to_sym)) }
      raise CaseFormatError, "票 #{id.inspect} 至少要有一个探针" if @probes.empty?
    end

    def probe_signatures
      probes.map(&:to_h)
    end

    def to_h
      { 'id' => id, 'price' => price, 'title' => title, 'probes' => probes.map(&:to_h) }
    end
  end

  # 一条已知核查记录（现存票联，或补查替身回放的回执条目）。
  class Record
    attr_reader :id, :source, :ticket, :row, :field, :granularity, :observed

    def initialize(row:, field:, granularity:, observed:, id: nil, source: 'stub', ticket: nil)
      @id = id || "record-#{row}-#{field}-#{granularity}"
      @source = source.to_s
      @ticket = ticket
      @row = Integer(row)
      @field = field.to_s
      @granularity = granularity
      @observed = deep_stringify(observed)
    end

    def probe
      @probe ||= Probe.new(row: row, field: field, granularity: granularity)
    end

    def description
      observed_desc =
        case granularity
        when 'paper'
          observed['surface'] == 'blank' ? '旧纸面为空栏' : "旧纸面印刷文字 #{observed['text'].inspect}"
        when 'key'
          observed['key_present'] ? '键存在' : '键不存在'
        when 'ruby_value'
          "Ruby 事实 #{observed.inspect}"
        end
      "第#{row}行 #{field} [#{granularity}] #{observed_desc}"
    end

    def to_h
      {
        'id' => id,
        'source' => source,
        'ticket' => ticket,
        'row' => row,
        'field' => field,
        'granularity' => granularity,
        'observed' => observed
      }
    end

    private

    def deep_stringify(value)
      case value
      when Hash
        value.each_with_object({}) { |(k, v), acc| acc[k.to_s] = deep_stringify(v) }
      when Array
        value.map { |v| deep_stringify(v) }
      else
        value
      end
    end
  end

  # 一个经过核准的 SmarterCSV 读入配置。
  class Config
    attr_reader :id, :label, :options

    def initialize(id:, options:, label: nil)
      @id = id.to_s
      @label = label.to_s
      @options = options.dup
    end

    def to_h
      { 'id' => id, 'label' => label, 'options' => options.inspect }
    end
  end

  # 一个复核案件目录的全部输入。
  class Case
    attr_reader :name, :dir, :csv_path, :fields, :configs, :stubs, :tickets, :receipts, :description

    def initialize(name:, dir:, csv_path:, fields:, configs:, stubs: [], tickets: [], receipts: {}, description: nil)
      @name = name.to_s
      @dir = dir
      @csv_path = csv_path
      @fields = Array(fields).map(&:to_s)
      raise CaseFormatError, '案件必须声明至少一个复核列（fields）' if @fields.empty?
      @configs = Array(configs)
      raise CaseFormatError, '案件必须给出至少一个核准配置' if @configs.empty?
      @stubs = Array(stubs)
      @tickets = Array(tickets)
      @receipts = normalize_receipts(receipts)
      @description = description.to_s
    end

    def ticket(id)
      key = id.to_s
      tickets.find { |t| t.id.to_s == key }
    end

    def receipt_records(ticket_id)
      @receipts[ticket_id.to_s] || []
    end

    private

    def normalize_receipts(receipts)
      receipts.each_with_object({}) do |(ticket_id, entries), acc|
        acc[ticket_id.to_s] = Array(entries).map do |entry|
          next entry if entry.is_a?(Record)

          Record.new(
            id: entry['id'] || "receipt-#{ticket_id}-#{entry['row']}-#{entry['field']}",
            source: 'lookup-double',
            ticket: ticket_id.to_s,
            row: entry['row'],
            field: entry['field'],
            granularity: entry['granularity'],
            observed: entry['observed'] || entry.slice('state', 'value', 'ruby_class', 'key_present', 'surface', 'text')
          )
        end
      end
    end
  end
end
