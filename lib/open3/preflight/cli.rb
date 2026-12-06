# frozen_string_literal: true

require "json"
require_relative "types"
require_relative "loader"
require_relative "report_renderer"
require_relative "default_scenario"
require_relative "../preflight"

module Open3
  module Preflight
    # Command line interface for `bin/preflight`.
    #
    #   bin/preflight [scenario.rb|scenario.json|scenario.yml] [options]
    #
    # With no scenario argument the built-in three-stage narrative scenario is
    # evaluated. Exit status: 0 when a cheapest passing configuration is
    # selected (signed), 1 when no candidate passes, 2 for usage/load errors.
    class CLI
      Options = Struct.new(:scenario, :json, :report_path, :workdir,
                          :timeout, :help, :keep_formal, keyword_init: true)

      def self.run(argv)
        new(argv).run
      end

      def initialize(argv)
        @argv = argv.dup
        @options = Options.new(json: false, keep_formal: true)
        parse!
      end

      def run
        return print_help if @options.help

        scenario =
          if @options.scenario
            Preflight.load_scenario(@options.scenario)
          else
            Preflight.default_scenario(workdir: @options.workdir)
          end

        if @options.timeout
          scenario.timeout = @options.timeout.to_f
          scenario.eof_timeout = [scenario.eof_timeout, @options.timeout.to_f / 4].min
        end
        scenario.workdir = @options.workdir if @options.workdir && @options.scenario.nil?

        report = Preflight.run(scenario, workdir: @options.workdir)

        if @options.json
          puts JSON.pretty_generate(report.to_h)
        else
          puts ReportRenderer.new(report).render
        end

        if @options.report_path
          report.write_json(@options.report_path)
          warn "JSON 报告已写入 #{@options.report_path}" unless @options.json
        end

        unless @options.keep_formal
          DefaultScenario.close_formal_handles!(scenario) if scenario.respond_to?(:instance_variable_get)
        end

        report.signed ? 0 : 1
      rescue ScenarioLoadError => e
        warn "预检场景加载失败: #{e.message}"
        2
      rescue StandardError => e
        warn "预检执行失败: #{e.class}: #{e.message}"
        warn e.backtrace.first(12).join("\n") if ENV["PREFLIGHT_DEBUG"]
        2
      end

      private

      def parse!
        positional = []
        until @argv.empty?
          arg = @argv.shift
          case arg
          when "-h", "--help" then @options.help = true
          when "--json" then @options.json = true
          when "--report" then @options.report_path = @argv.shift
          when "--workdir" then @options.workdir = @argv.shift
          when "--timeout" then @options.timeout = @argv.shift
          when "--close-formal" then @options.keep_formal = false
          when /\A--report=(.+)\z/ then @options.report_path = Regexp.last_match(1)
          when /\A--workdir=(.+)\z/ then @options.workdir = Regexp.last_match(1)
          when /\A--timeout=(.+)\z/ then @options.timeout = Regexp.last_match(1)
          when "--" then positional.concat(@argv); break
          else positional << arg
          end
        end
        @options.scenario = positional.first
      end

      def print_help
        puts <<~HELP
          Open3 三段流水线本机发布预检

          用法:
            bin/preflight [场景文件] [选项]

          场景文件:
            省略时运行内置叙事场景（取料/整列/封包 + 甲/乙/环/EOF 全部失效候选）。
            支持 .rb（DSL）、.json、.yml/.yaml。

          选项:
            --json                向标准输出打印机器可读 JSON 报告
            --report PATH         同时把 JSON 报告写入 PATH
            --workdir DIR         沙箱工作目录（副本接收件与证据）
            --timeout SEC         单候选运行超时（默认 8s）
            --close-formal        结束后关闭内置场景的正式接收件句柄
            -h, --help            显示本帮助

          退出码:
            0  找到费用最低且通过真实 Open3 行为的配置（签署）
            1  没有候选通过核验（不予签署）
            2  场景/用法错误
        HELP
        0
      end
    end
  end
end
