# frozen_string_literal: true

require 'json'

module Creek
  module Reconciliation
    # Declarative job describing the two source archives, the dispatch register,
    # change orders and optional revision sign-off records. Paths in a JSON job
    # are resolved relative to the job file's directory.
    class Job
      attr_reader :case_id, :title, :base_dir, :jia_path, :yi_path, :register_path,
                  :change_paths, :signoff_paths, :out_path, :json_path,
                  :first_label, :revision_label, :raw

      def initialize(attributes = {})
        @raw = attributes
        @base_dir = attributes[:base_dir] || Dir.pwd
        @case_id = attributes[:case_id]
        @title = attributes[:title]
        @jia_path = resolve_path(attributes[:jia])
        @yi_path = resolve_path(attributes[:yi])
        @register_path = resolve_path(attributes[:register])
        @change_paths = Array(attributes[:changes] || attributes[:change_orders]).map { |path| resolve_path(path) }.compact
        @signoff_paths = Array(attributes[:signoffs] || attributes[:signoff_records]).map { |path| resolve_path(path) }.compact
        @out_path = resolve_path(attributes[:out] || '核对卷.xlsx')
        @json_path = resolve_path(attributes[:json] || attributes[:json_output] || '核对卷.json')
        @first_label = attributes[:first_label] || '第一次出件'
        @revision_label = attributes[:revision_label] || '修订卷'
      end

      def self.load(path)
        absolute = File.expand_path(path)
        data = JSON.parse(File.read(absolute, encoding: 'UTF-8'))
        data = symbolize_keys(data)
        data[:base_dir] = File.dirname(absolute)
        new(data)
      end

      # Discovers 甲册/乙册/发件登记/变动单/签收记录 inside a data directory
      # by Chinese/English filename keywords, falling back to the workbook's
      # date1904 flag to tell the two archives apart. Lets the receiving desk
      # run `creek-reconcile --dir /path/to/仓内数据` without a manifest.
      def self.discover(directory, overrides = {})
        dir = File.expand_path(directory)
        raise ArgumentError, "数据目录不存在: #{directory}" unless File.directory?(dir)

        overrides = normalize_overrides(overrides)
        all_files = Dir.glob(File.join(dir, '**', '*')).select { |path| File.file?(path) }
        source_files = all_files.reject do |path|
          relative = path.delete_prefix(dir).sub(/\A\//, '')
          relative.start_with?('out/') || File.basename(path) =~ /核对卷|reconciliation.?volume/i
        end

        workbooks = source_files.select { |path| %w[.xlsx .xlsm].include?(File.extname(path).downcase) }
        tables = source_files.select { |path| %w[.csv .tsv .json .xlsx .xlsm].include?(File.extname(path).downcase) }

        jia = overrides[:jia] || find_by_keyword(workbooks, /甲|jia|1900/)
        yi = overrides[:yi] || find_by_keyword(workbooks, /乙|yi|1904/)

        if jia.nil? || yi.nil?
          workbooks.each do |path|
            next if path == jia || path == yi

            system = workbook_date_system(path)
            if system == 1904 && yi.nil?
              yi = path
            elsif system == 1900 && jia.nil?
              jia = path
            end
          end
        end

        register = overrides[:register] || find_by_keyword(tables, /发件|登记|register|dispatch/)
        change_paths = overrides[:changes] || tables.select { |path| File.basename(path) =~ /变动|变更|change|amendment/ }
        signoff_paths = overrides[:signoffs] || tables.select { |path| File.basename(path) =~ /签收|回执|签认|signoff|receipt|acknowledg/ }

        new(
          base_dir: dir,
          case_id: overrides[:case_id],
          title: overrides[:title] || '库存盘点两版差异核对卷',
          jia: jia,
          yi: yi,
          register: register,
          changes: Array(change_paths).reject { |path| path.nil? || path == register },
          signoffs: Array(signoff_paths),
          out: overrides[:out] || File.join(dir, '核对卷.xlsx'),
          json: overrides[:json] || File.join(dir, '核对卷.json'),
          first_label: overrides[:first_label],
          revision_label: overrides[:revision_label]
        )
      end

      def self.find_by_keyword(paths, pattern)
        paths.find { |path| File.basename(path).match?(pattern) }
      end

      def self.normalize_overrides(overrides)
        normalized = overrides.dup
        %i[jia yi register out json].each do |key|
          value = overrides[key].to_s
          normalized[key] = value.start_with?('/') ? overrides[key] : File.expand_path(value) unless value.empty?
        end
        %i[changes signoffs].each do |key|
          values = Array(overrides[key]).reject { |value| value.nil? || value.to_s.empty? }
          next if values.empty?

          normalized[key] = values.map { |path| path.to_s.start_with?('/') ? path : File.expand_path(path) }
        end
        normalized
      end

      def self.workbook_date_system(path)
        require 'zip/filesystem'
        Zip::File.open(path) do |zip|
          xml = zip.file.open('xl/workbook.xml') { |io| io.read }
          return 1904 if xml =~ /workbookPr[^>]*date1904=["'](?:true|1)/i

          1900
        end
      rescue StandardError
        nil
      end

      def revision?
        @signoff_paths.any?
      end

      def validate!
        missing = []
        missing << '甲册' if @jia_path.nil? || !File.file?(@jia_path)
        missing << '乙册' if @yi_path.nil? || !File.file?(@yi_path)
        missing << '发件登记' if @register_path.nil? || !File.file?(@register_path)
        missing << '变动单' if @change_paths.empty? || @change_paths.none? { |path| File.file?(path) }
        unless missing.empty?
          raise ArgumentError, "核对任务缺少或找不到: #{missing.join('、')}"
        end

        @change_paths.each { |path| raise ArgumentError, "变动单不存在: #{path}" unless File.file?(path) }
        @signoff_paths.each { |path| raise ArgumentError, "签收记录不存在: #{path}" unless File.file?(path) }
        true
      end

      def to_h
        {
          case_id: @case_id,
          title: @title,
          base_dir: @base_dir,
          jia: @jia_path,
          yi: @yi_path,
          register: @register_path,
          changes: @change_paths,
          signoffs: @signoff_paths,
          out: @out_path,
          json: @json_path,
          first_label: @first_label,
          revision_label: @revision_label
        }
      end

      private

      def resolve_path(value)
        return nil if value.nil? || value.to_s.strip.empty?

        text = value.is_a?(Hash) ? value[:path] || value['path'] : value
        return nil if text.nil? || text.to_s.strip.empty?

        path = text.to_s
        absolute = File.expand_path(path, @base_dir)
        absolute
      end

      def self.symbolize_keys(object)
        case object
        when Hash
          object.each_with_object({}) { |(key, value), acc| acc[key.to_sym] = symbolize_keys(value) }
        when Array
          object.map { |value| symbolize_keys(value) }
        else
          object
        end
      end
    end
  end
end
