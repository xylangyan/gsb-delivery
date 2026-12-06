# frozen_string_literal: true

require 'yaml'
require_relative 'model'

module GsbReview
  # 从案件目录加载全部输入：
  #   original.csv   找回的原 CSV（文件名可在 manifest 的 csv: 中覆盖）
  #   configs.rb     有限个经过核准的 SmarterCSV 配置，返回 [{id:, label:, options:}]
  #                  （也支持 configs.yml，选项键会符号化，正则用 /.../ 字符串声明）
  #   manifest.yml   fields / stubs（现存票联核查记录）/ tickets（可补查票号目录）
  #   receipts.yml   离线补查替身的回执存档
  class CaseLoader
    MANIFEST_FILE = 'manifest.yml'
    CONFIG_RB = 'configs.rb'
    CONFIG_YML = 'configs.yml'
    RECEIPTS_FILE = 'receipts.yml'

    def self.load(dir)
      new(dir).load
    end

    def initialize(dir)
      @dir = File.expand_path(dir)
      raise CaseFormatError, "案件目录不存在: #{@dir}" unless File.directory?(@dir)
    end

    def load
      manifest = load_manifest
      csv_name = manifest['csv'] || 'original.csv'
      csv_path = File.join(@dir, csv_name)
      raise CaseFormatError, "原 CSV 不存在: #{csv_path}" unless File.file?(csv_path)

      configs = load_configs
      stubs = Array(manifest['stubs']).map { |r| build_record(r, source: 'stub') }
      tickets = Array(manifest['tickets']).map { |t| build_ticket(t) }
      receipts = load_receipts

      Case.new(
        name: manifest['name'] || File.basename(@dir),
        dir: @dir,
        csv_path: csv_path,
        fields: manifest['fields'] || infer_fields_from_configs(configs),
        configs: configs,
        stubs: stubs,
        tickets: tickets,
        receipts: receipts,
        description: manifest['description']
      )
    end

    private

    def load_manifest
      path = File.join(@dir, MANIFEST_FILE)
      raise CaseFormatError, "缺少 #{MANIFEST_FILE}: #{path}" unless File.file?(path)
      YAML.safe_load(File.read(path), aliases: true) || {}
    rescue Psych::SyntaxError => e
      raise CaseFormatError, "#{MANIFEST_FILE} YAML 解析失败: #{e.message}"
    end

    def load_configs
      rb_path = File.join(@dir, CONFIG_RB)
      yml_path = File.join(@dir, CONFIG_YML)
      raw_configs =
        if File.file?(rb_path)
          eval_config_ruby(rb_path)
        elsif File.file?(yml_path)
          YAML.safe_load(File.read(yml_path), aliases: true) || []
        else
          raise CaseFormatError, "缺少核准配置 #{CONFIG_RB}（或 #{CONFIG_YML}）"
        end

      Array(raw_configs).map do |entry|
        options = symbolize_keys(entry['options'] || entry.fetch(:options))
        options = coerce_regex_options(options)
        Config.new(id: entry['id'] || entry[:id], label: entry['label'] || entry[:label], options: options)
      end
    end

    # 核准配置是本机可信的 Ruby 文件；在当前绑定中求值，文件末尾返回配置数组。
    def eval_config_ruby(path)
      content = File.read(path)
      eval(content, binding, path)
    rescue SyntaxError => e
      raise CaseFormatError, "#{CONFIG_RB} 语法错误: #{e.message}"
    rescue StandardError => e
      raise CaseFormatError, "#{CONFIG_RB} 求值失败: #{e.class}: #{e.message}"
    end

    def load_receipts
      path = File.join(@dir, RECEIPTS_FILE)
      return {} unless File.file?(path)
      data = YAML.safe_load(File.read(path), aliases: true) || {}
      data['receipts'] || data || {}
    rescue Psych::SyntaxError => e
      raise CaseFormatError, "#{RECEIPTS_FILE} YAML 解析失败: #{e.message}"
    end

    def build_record(entry, source:)
      Record.new(
        id: entry['id'],
        source: entry['source'] || source,
        ticket: entry['ticket'],
        row: entry['row'],
        field: entry['field'],
        granularity: entry['granularity'],
        observed: entry['observed'] || {}
      )
    end

    def build_ticket(entry)
      probes = Array(entry['probes']).map do |p|
        Probe.new(row: p['row'], field: p['field'], granularity: p['granularity'])
      end
      Ticket.new(id: entry['id'], price: entry['price'], title: entry['title'], probes: probes)
    end

    def symbolize_keys(value)
      case value
      when Hash
        value.each_with_object({}) do |(k, v), acc|
          acc[k.to_sym] = symbolize_keys(v)
        end
      when Array
        value.map { |v| symbolize_keys(v) }
      else
        value
      end
    end

    # YAML 无法直接携带 Regexp：把 /pattern/ 或 /pattern/flags 形式的字符串转回正则，
    # 覆盖 nil_values_matching 这类 SmarterCSV 选项。
    def coerce_regex_options(options)
      options.transform_values do |value|
        if value.is_a?(String) && value =~ %r{\A/(.+)/([imux]*)\z}
          Regexp.new(Regexp.last_match(1), regexp_flags(Regexp.last_match(2)))
        else
          value
        end
      end
    end

    def regexp_flags(flags)
      opts = 0
      opts |= Regexp::IGNORECASE if flags&.include?('i')
      opts |= Regexp::MULTILINE if flags&.include?('m')
      opts |= Regexp::EXTENDED if flags&.include?('x')
      opts
    end

    def infer_fields_from_configs(configs)
      # 没有显式 fields 时，退化为第一个配置产出的表头键名（去掉行号等辅助键）。
      configs.first.options[:user_provided_headers]&.map(&:to_s) || []
    end
  end
end
