# frozen_string_literal: true

require 'fileutils'
require 'smarter_csv'
require_relative 'model'

module GsbReview
  # 实际用每个核准配置读取原 CSV，并把结果整理成“原件行号 × 原列名”的 Fact 矩阵。
  # path: :ruby 强制纯 Ruby 解析路径（acceleration: false）；
  #       :native 使用 SmarterCSV 的原生 C 扩展（acceleration: true，扩展缺失时报错或自动编译）。
  class Runner
    Result = Struct.new(:config, :rows, :facts, :path, :native_loaded, :headers, keyword_init: true) do
      def config_id
        config.id
      end

      def fact_at(row, field)
        facts[[Integer(row), field.to_s]] or
          raise KeyError, "缺少事实记录: #{config_id} 第#{row}行 #{field}"
      end

      def row_count
        rows.size
      end
    end

    attr_reader :case_, :path

    def self.read_case(case_, path: :ruby, ensure_native: false)
      NativePath.ensure_available! if path == :native && ensure_native
      new(case_, path).read
    end

    def initialize(case_, path = :ruby)
      @case_ = case_
      @path = path.to_sym
      unless %i[ruby native].include?(@path)
        raise ArgumentError, "path 必须是 :ruby 或 :native，得到 #{path.inspect}"
      end
    end

    def read
      case_.configs.map { |config| read_config(config) }
    end

    def read_config(config)
      options = config.options.dup
      options[:acceleration] = (path == :native)
      options[:verbose] ||= :quiet

      reader = SmarterCSV::Reader.new(case_.csv_path, options)
      rows = reader.process

      facts = {}
      case_.fields.each do |field|
        key = resolve_key(reader.headers, rows, field, config)
        rows.each_with_index do |row, index|
          row_no = index + 1 # 原件数据行序号：第一条数据行为 1（重复货号按此核对）
          # 必须区分“键被删除/从未出现”与“键存在且值为 nil”：row[key] 对两者都返回 nil。
          fact = if row.key?(key)
                   Fact.from_value(row_no, field, row[key])
                 else
                   Fact.absent(row_no, field)
                 end
          facts[[row_no, field]] = fact
        end
      end

      Result.new(
        config: config,
        rows: rows,
        facts: facts,
        path: path,
        native_loaded: SmarterCSV::Parser.respond_to?(:parse_csv_line_c),
        headers: reader.headers
      )
    end

    private

    # 清单里的列名是原 CSV 表头文本；把它解析到该配置实际产出的哈希键。
    # 优先用 Reader 处理后的表头键（列位置固定）：即使某列的键在每一行都被
    # remove_zero_values/remove_empty_values 删除，列本身仍在表头中，
    # 此时各单元格应判定为 absent 而不是报“找不到列”。
    def resolve_key(headers, rows, field, config)
      mapping = config.options[:key_mapping]
      if mapping.is_a?(Hash)
        mapped = mapping[field] || mapping[field.to_sym] || mapping[field.to_s]
        return mapped if mapped
      end

      header_key = Array(headers).find { |key| key_match?(key, field) }
      return header_key if header_key

      rows.each do |row|
        row.each_key do |key|
          return key if key_match?(key, field)
        end
      end

      raise FieldResolutionError,
            "配置 #{config.id} 的读取结果中找不到原列 #{field.inspect}（实际表头键: #{headers.inspect}，行键: #{rows.first&.keys.inspect}）"
    end

    def key_match?(key, field)
      return false if key.nil?

      key == field || key == field.to_sym || key.to_s == field || key.to_s.downcase == field.to_s.downcase
    end
  end

  # 原生 C 解析路径的可用性与本机编译（离线、仅用仓库自带 ext/）。
  module NativePath
    def self.available?
      SmarterCSV::Parser.respond_to?(:parse_csv_line_c)
    end

    def self.lib_dir
      File.expand_path('../smarter_csv', __dir__)
    end

    def self.bundle_path
      File.join(lib_dir, 'smarter_csv.bundle')
    end

    def self.ext_dir
      File.expand_path('../../ext/smarter_csv', __dir__)
    end

    # 确保原生扩展已加载；缺失时用仓库自带 extconf + make 编译并装入 lib/。
    def self.ensure_available!
      return true if available?

      unless File.file?(bundle_path)
        raise NativeExtensionUnavailable, "找不到原生扩展 #{bundle_path}，且无法自动编译" unless File.directory?(ext_dir)

        puts "原生解析路径不可用，正在本地编译 SmarterCSV C 扩展…" if $stdout.tty?
        run_build!
      end

      require 'smarter_csv/smarter_csv.bundle'
      return true if available?

      raise NativeExtensionUnavailable, '原生扩展已加载但未提供 parse_csv_line_c'
    end

    def self.run_build!
      ext_dir = ext_dir
      unless system('ruby extconf.rb', chdir: ext_dir)
        raise NativeExtensionUnavailable, 'extconf.rb 编译配置失败'
      end
      unless system('make -j4', chdir: ext_dir)
        raise NativeExtensionUnavailable, 'make 编译原生扩展失败'
      end
      built = File.join(ext_dir, 'smarter_csv.bundle')
      FileUtils.cp(built, bundle_path)
    end
  end
end
