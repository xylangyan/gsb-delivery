# frozen_string_literal: true

require 'creek/reconciliation'

module Creek
  module Reconciliation
    # Command line interface:
    #   creek-reconcile JOB.json
    #   creek-reconcile reconcile --jia A.xlsx --yi B.xlsx --register r.csv \
    #       --changes c.csv [--signoff s.csv ...] --out 核对卷.xlsx [--json 核对卷.json]
    #   creek-reconcile scope JOB.json
    class CLI
      class UsageError < StandardError; end

      def self.start(argv = ARGV)
        new(argv).run
      end

      def initialize(argv)
        @argv = argv.dup
      end

      def run
        command = @argv.shift || 'run'
        case command
        when 'run', 'reconcile', 'build'
          run_command
        when 'auto', 'discover'
          run_auto
        when 'scope'
          scope_command
        when '-h', '--help', 'help'
          puts usage
          0
        when '-v', '--version'
          puts "creek-reconcile #{Creek::VERSION}"
          0
        else
          if File.file?(command)
            run_job_file(command)
          else
            warn "未知命令: #{command}"
            warn usage
            2
          end
        end
      rescue UsageError => e
        warn "参数错误: #{e.message}"
        warn usage
        2
      rescue StandardError => e
        warn "核对失败: #{e.class}: #{e.message}"
        warn e.backtrace.first(12).join("\n") if ENV['GSB_DEBUG']
        1
      end

      private

      def run_auto
        directory = @argv.shift
        raise UsageError, 'auto 需要数据目录参数' unless directory

        options = parse_flags(@argv)
        job = Job.discover(directory, cli_overrides(options))
        run_job_object(job)
      end

      def run_command
        options = parse_flags(@argv)
        if options[:job]
          volume = Creek::Reconciliation.run_job(options[:job])
        elsif options[:dir]
          job = Job.discover(options[:dir], cli_overrides(options))
          volume = Creek::Reconciliation.run(job)
        else
          job = build_job_from_flags(options)
          volume = Creek::Reconciliation.run(job)
        end
        report_volume(volume)
        0
      end

      def run_job_file(path)
        volume = Creek::Reconciliation.run_job(path)
        report_volume(volume)
        0
      end

      def run_job_object(job)
        volume = Creek::Reconciliation.run(job)
        report_volume(volume)
        0
      end

      def report_volume(volume)
        puts "核对卷已写出: #{volume.job.out_path}"
        puts "机器清单: #{volume.job.json_path}" if volume.job.json_path
        puts summary_line(volume)
      end

      def scope_command
        job_path = @argv.shift
        raise UsageError, 'scope 需要 JOB.json 路径' unless job_path

        scope = Creek::Reconciliation.scope(job_path)
        puts JSON.pretty_generate(scope)
        0
      end

      def parse_flags(args)
        options = { signoffs: [], changes: [] }
        while args.any?
          token = args.shift
          case token
          when '--job' then options[:job] = args.shift
          when '--dir' then options[:dir] = args.shift
          when '--jia' then options[:jia] = args.shift
          when '--yi' then options[:yi] = args.shift
          when '--register' then options[:register] = args.shift
          when '--changes' then options[:changes] << args.shift
          when '--signoff' then options[:signoffs] << args.shift
          when '--out' then options[:out] = args.shift
          when '--json' then options[:json] = args.shift
          when '--title' then options[:title] = args.shift
          when '--case-id' then options[:case_id] = args.shift
          when '-h', '--help'
            puts usage
            exit 0
          else
            raise UsageError, "未知参数 #{token}"
          end
        end
        options
      end

      def cli_overrides(options)
        {
          jia: options[:jia], yi: options[:yi], register: options[:register],
          changes: options[:changes].any? ? options[:changes] : nil,
          signoffs: options[:signoffs].any? ? options[:signoffs] : nil,
          out: options[:out], json: options[:json],
          title: options[:title], case_id: options[:case_id]
        }.compact
      end

      def build_job_from_flags(options)
        raise UsageError, '必须提供 --jia/--yi/--register/--changes' unless
          options[:jia] && options[:yi] && options[:register] && options[:changes].any?

        Job.new(
          base_dir: Dir.pwd,
          case_id: options[:case_id],
          title: options[:title],
          jia: options[:jia],
          yi: options[:yi],
          register: options[:register],
          changes: options[:changes],
          signoffs: options[:signoffs],
          out: options[:out] || File.join(Dir.pwd, '核对卷.xlsx'),
          json: options[:json] || File.join(Dir.pwd, '核对卷.json')
        )
      end

      def summary_line(volume)
        counts = volume.status_counts(volume.latest_round)
        parts = counts.map { |status, count| "#{Dictionary.status_label(status)}=#{count}" }
        revision = volume.revision_diff.size
        "本轮结论: #{parts.join('，')}；修订影响记录 #{revision} 条；" \
          "未确认格位 #{volume.latest_round.scope[:unconfirmed_positions].size} 个"
      end

      def usage
        <<~USAGE
          Creek 库存盘点两版差异核对卷工具

          用法:
            creek-reconcile JOB.json
            creek-reconcile auto DATA_DIR [--out 核对卷.xlsx] [--json 核对卷.json]
            creek-reconcile run --dir DATA_DIR
            creek-reconcile run --jia 甲册.xlsx --yi 乙册.xlsx --register 发件登记.csv \
                --changes 变动单.csv [--changes 变动单2.csv] \
                [--signoff 签收记录.csv ...] [--out 核对卷.xlsx] [--json 核对卷.json]
            creek-reconcile scope JOB.json

          --dir/auto 按文件名关键词（甲/乙、发件登记、变动、签收）与工作簿 date1904
          标记自动识别五类输入；显式 --jia 等参数优先。
          JOB.json 字段: jia, yi, register, changes[], signoffs[], out, json,
                          case_id, title, first_label, revision_label
          路径相对于 JOB.json 所在目录解析。输出为 Creek 可重开的 XLSX 核对卷与 JSON 侧车。
        USAGE
      end
    end
  end
end
