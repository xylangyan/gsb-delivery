# frozen_string_literal: true

require "tmpdir"
require "fileutils"

require_relative "preflight/types"
require_relative "preflight/scenario"
require_relative "preflight/identity"
require_relative "preflight/graph"
require_relative "preflight/runner"
require_relative "preflight/verifier"
require_relative "preflight/default_scenario"
require_relative "preflight/loader"
require_relative "preflight/report_renderer"
require_relative "preflight/cli"

# Open3::Preflight is the local release pre-check for a three-stage Open3
# pipeline (取料 -> 整列 -> 封包).
#
# It enumerates redirect configurations (global and per-stage Ruby spawn
# redirections, each with a change cost), executes every candidate against the
# real Process.spawn/Open3 pipe behaviour with marker bytes on every port and
# sandboxed receiver replicas, identifies receiver write topology from live
# handles (dup-shared offset vs independent same-file opens), rejects cycles
# and EOF-starvation, and selects the cheapest configuration that passes.
module Open3
  module Preflight
    module_function

    # Build (or load) the built-in narrative scenario that encodes the full
    # acceptance fixture: the 甲 err->own-out leak, the 乙 dup-collapse and
    # same-file-independent overwrite variants, the spawn-rejected cycle and
    # the retained-pipe-write-end EOF hazard, plus the cheapest passing
    # isolated configuration.
    def default_scenario(workdir: nil, formal_root: nil)
      if workdir.nil?
        workdir = File.join(Dir.tmpdir,
                            "open3-preflight-#{Process.pid}-#{Time.now.strftime("%Y%m%d-%H%M%S")}")
      end
      FileUtils.mkdir_p(workdir)
      DefaultScenario.build(workdir: workdir, formal_root: formal_root)
    end

    # Run the full search/evaluation for +scenario+ and return a {Report}.
    # Candidate evaluation never raises for an individual candidate's runtime
    # outcome; scenario definition errors raise {ScenarioLoadError}.
    def run(scenario, workdir: nil)
      scenario.validate!
      scenario.workdir ||= workdir || File.join(
        Dir.tmpdir, "open3-preflight-run-#{Process.pid}-#{Time.now.strftime("%Y%m%d-%H%M%S")}"
      )
      FileUtils.mkdir_p(scenario.workdir)

      report = Report.new
      report.scenario_name = scenario.name
      report.workdir = scenario.workdir
      report.sandbox_root = File.join(scenario.workdir, "runs")
      report.stages = scenario.stages.map do |stage|
        { "id" => stage.id, "label" => stage.label, "command" => stage.command_h }
      end

      given_audit = IdentityAudit.new
      live_slots = scenario.receivers.select { |slot| slot.io.respond_to?(:fileno) && !slot.io.closed? }
      given_audit.audit_slots(live_slots, source: :given)
      report.given_handles = given_audit.handles
      report.identity = given_audit.to_h

      formal_paths = scenario.receivers.map(&:formal_path).compact.uniq
      report.safety = {
        formal_receiver_paths: formal_paths,
        trial_root: scenario.workdir,
        formal_files_opened_for_write_by_engine: false,
        formal_handles_inspected_read_only: true,
        note: "试运行只在 workdir 沙箱内创建接收件副本与证据文件；给定正式接收件不参与试运行、" \
              "不会被预检以写模式打开或截断；营业文件与外部地址不参与"
      }

      scenario.candidates.each do |candidate|
        result = Runner.new(scenario).run(candidate)
        Verifier.new(scenario, given_audit).verify(result)
        report.results << result
      end

      passing = report.results.select(&:pass?)
      if passing.any?
        winner = passing.min_by.with_index { |result, index| [result.candidate.cost, index] }
        report.chosen = winner.candidate.id
        report.signed = true
      else
        report.chosen = nil
        report.signed = false
      end

      report
    end

    # Convenience entry point used by bin/preflight.
    def execute(argv)
      CLI.run(argv)
    end
  end
end
