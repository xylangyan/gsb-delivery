require "optparse"

require_relative "store"

module Reconcile
  class CLI
    def initialize(argv)
      @argv = argv.dup
      @options = { workdir: Reconcile::ROOT.to_s }
    end

    def run
      command = @argv.shift
      case command
      when "run"
        parse_options!
        run_review(based_on: nil)
      when "recheck"
        parse_options!
        raise InputError, "recheck 需要 --base-review 旧审阅号" unless @options["base-review"]

        run_review(based_on: @options["base-review"])
      when "verify"
        parse_options!
        run_verify
      when "report"
        parse_options!
        print_report
      when "help", "-h", "--help", nil
        puts usage
        command.nil? ? 1 : 0
      else
        warn "未知命令: #{command}"
        puts usage
        1
      end
    rescue InputError, EvidenceConflict => error
      warn "核查失败: #{error.message}"
      2
    rescue StandardError => error
      warn "执行出错: #{error.class}: #{error.message}"
      warn error.backtrace.first(8).join("\n") if ENV["RECONCILE_DEBUG"]
      3
    end

    private

    def parse_options!
      parser = OptionParser.new do |opts|
        opts.on("--case PATH", "案件 case.json 路径") { |value| @options["case"] = value }
        opts.on("--review-id ID", "审阅号（不可与已有审阅重复）") { |value| @options["review-id"] = value }
        opts.on("--base-review ID", "recheck：所基于的旧审阅号") { |value| @options["base-review"] = value }
        opts.on("--workdir DIR", "审阅存储目录（默认 reconcile/）") { |value| @options[:workdir] = value }
        opts.on("--note TEXT", "审阅备注") { |value| @options[:note] = value }
      end
      parser.parse!(@argv)
    end

    def run_review(based_on:)
      raise InputError, "缺少 --case" unless @options["case"]
      raise InputError, "缺少 --review-id" unless @options["review-id"]

      store = ReviewStore.new(@options[:workdir])
      created = store.create_review(
        case_path: @options["case"],
        review_id: @options["review-id"],
        based_on: based_on,
        note: @options[:note]
      )

      result = created[:result]
      puts "审阅已生成: #{@options["review-id"]}"
      puts "  报告: #{created[:report_path]}"
      puts "  结果: #{created[:result_path]}"
      puts "  指纹: #{result["inputs"]["fingerprint"]}"
      puts "  结论: #{result["headline"]}"
      if result["incremental"]
        scope = result["incremental"]["recheck_scope"]
        added = scope["added_handoff_ids"].any? ? scope["added_handoff_ids"].join(",") : "无"
        windows = scope["windows_rechecked"].any? ? scope["windows_rechecked"].join(",") : "无"
        warehouses = scope["warehouses_affected"].any? ? scope["warehouses_affected"].join(",") : "无"
        puts "  增量范围: 新增交接包 #{added}；重核窗口 #{windows}；受影响仓 #{warehouses}"
      end
      0
    end

    def run_verify
      store = ReviewStore.new(@options[:workdir])
      report = store.verify
      if report[:ok]
        puts "台账校验通过：#{report[:entries]} 条审阅记录，哈希链与产物摘要完整"
        0
      else
        warn "台账校验发现问题:"
        report[:problems].each { |problem| warn "  - #{problem}" }
        1
      end
    end

    def print_report
      raise InputError, "缺少 --review-id" unless @options["review-id"]

      store = ReviewStore.new(@options[:workdir])
      path = store.report_path_for(@options["review-id"])
      raise InputError, "报告不存在: #{path}" unless path.file?

      puts File.binread(path)
      0
    end

    def usage
      <<~USAGE
        收件对照核查工具（GSB1109-PERSONAL-43866）

        用法:
          reconcile run --case CASE.json --review-id REVIEW_ID [--workdir DIR] [--note TEXT]
          reconcile recheck --case CASE.rev2.json --base-review OLD_ID --review-id NEW_ID [--workdir DIR]
          reconcile report --review-id REVIEW_ID [--workdir DIR]
          reconcile verify [--workdir DIR]

        说明:
          run      对登记的交接包执行拓扑枚举、观测约束求解并生成中文对照报告
          recheck  晚补交接包后基于旧审阅号生成新审阅；旧结果不可变，只重核受影响窗口/仓
          verify   校验 state/ledger.jsonl 哈希链与 reviews/<id>/result.json 摘要
      USAGE
    end
  end
end
