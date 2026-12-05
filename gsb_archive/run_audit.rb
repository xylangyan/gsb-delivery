#!/usr/bin/env ruby
# frozen_string_literal: true

# Entry point for the fully offline GSB1109-PERSONAL-60099 archive replay.
#
#   ruby gsb_archive/run_audit.rb [--out DIR] [--report FILE] [--json FILE]
#
# Runs the synthetic capture archive through the repository's real
# HTTP::Redirector / HTTP::Request via in-process doubles, writes the machine
# trace JSON and the Markdown reconstruction report, and prints a short summary.
# No network host is ever contacted.

require "fileutils"
require "json"
require "optparse"

HERE = __dir__
WORKSPACE = File.expand_path("..", HERE)
DEFAULT_OUT = File.join(HERE, "out")
DEFAULT_REPORT = File.join(HERE, "RECONSTRUCTION.md")
DEFAULT_JSON = File.join(DEFAULT_OUT, "audit_trace.json")

options = { out: DEFAULT_OUT, report: DEFAULT_REPORT, json: DEFAULT_JSON }
OptionParser.new do |parser|
  parser.banner = "Usage: ruby gsb_archive/run_audit.rb [options]"
  parser.on("--out DIR", "Directory for machine-readable outputs (default: #{DEFAULT_OUT})") do |dir|
    options[:out] = File.expand_path(dir, Dir.pwd)
  end
  parser.on("--report FILE", "Markdown report path (default: #{DEFAULT_REPORT})") do |path|
    options[:report] = File.expand_path(path, Dir.pwd)
  end
  parser.on("--json FILE", "JSON trace path (default: #{DEFAULT_JSON})") do |path|
    options[:json] = File.expand_path(path, Dir.pwd)
  end
end.parse!(ARGV)

$LOAD_PATH.unshift(File.join(WORKSPACE, "lib")) unless $LOAD_PATH.include?(File.join(WORKSPACE, "lib"))
require_relative "lib/gsb_archive"

result = GSBArchive::Audit.run

FileUtils.mkdir_p(options[:out])
FileUtils.mkdir_p(File.dirname(options[:report]))
FileUtils.mkdir_p(File.dirname(options[:json]))

File.write(options[:json], JSON.pretty_generate(result.to_h))
File.write(options[:report], GSBArchive::Report.render(result))

puts "GSB1109-PERSONAL-60099 offline reconstruction complete"
puts "  report: #{options[:report]}"
puts "  trace:  #{options[:json]}"
result.verdicts.each do |verdict|
  chosen = verdict.chosen
  puts format(
    "  %<id>s %<label>s -> %<choice>s",
    id: verdict.report.id,
    label: GSBArchive::Report::VERDICT_LABELS[verdict.verdict],
    choice: chosen ? "#{chosen.initiation_id} / #{chosen.replay.terminal_capture_id} / #{chosen.replay.final_url}" : "PENDING (no direct signature)"
  )
end

strict_experiment = result.experiment_replays.find { |replay| replay.spec.id == "EXP-STRICT-ROOT-302" }
lax_experiment = result.experiment_replays.find { |replay| replay.spec.id == "EXP-LAX-ROOT-302" }
puts "  strict 302 swap: completed=#{strict_experiment.completed} " \
     "error=#{strict_experiment.error.class&.name} requests_sent=#{strict_experiment.request_calls.size}"
puts "  lax    302 swap: completed=#{lax_experiment.completed} " \
     "terminal=#{lax_experiment.terminal_capture_id} requests_sent=#{lax_experiment.request_calls.size}"
puts "  single-use guard rejected second real claim: #{!result.guard_reuse_error.nil?}"
