# encoding: utf-8
#
# Reusable pre-release comparison driver.
#
#   ruby -I<workspace>/lib tools/replay.rb            # full run
#   ruby -I<workspace>/lib tools/replay.rb --repo alpha
#
# Pipeline:
#   1. Static equivalence pass. The ~35 collector settings, includes, gates
#      and path-accumulation lines are byte-identical in old.conf/new.conf;
#      the only textual change is the order of the two optional ${?...}
#      override lines. Identical text can never produce a difference, so
#      those settings are excluded from the per-scenario grid up front.
#   2. Legal-environment grid. Variables are independent per repo. Each
#      variable may be genuinely unset (~), present as "", or take its other
#      allowed values. A non-empty *_SOURCE requires its approval gate to be
#      "true"; non-compliant combinations are dropped, never replayed.
#   3. Native replay. Each legal scenario runs tools/worker.rb in a clean
#      subprocess through the real ruby-hocon parser; unset and "" stay
#      distinct and parse failures are captured, not equated with values.
#   4. Divergence analysis with the first differing scenario and the
#      minimum-deviation set of settings that triggers a difference.

require "json"
require "yaml"
require "open3"
require "rbconfig"
require "fileutils"
require "optparse"

ROOT = File.expand_path("..", __dir__)
LIB_DIR = File.expand_path("../../lib", __dir__)
WORKER = File.join(ROOT, "tools", "worker.rb")
TMP_DIR = File.join(ROOT, "tmp")
REPORT_JSON = File.join(ROOT, "scenarios", "report.json")
REPORT_MD = File.join(ROOT, "scenarios", "report.md")

UNSET = :unset

module Replay
  class << self
    def main
      only_repo = parse_options
      contract = YAML.safe_load(File.read(File.join(ROOT, "env_contract.yml")))

      FileUtils.mkdir_p(TMP_DIR)
      FileUtils.mkdir_p(File.join(ROOT, "scenarios"))

      static = StaticCheck.new(contract).run
      report = {
        "static_equivalence" => static,
        "repos" => {},
        "summary" => { "divergent_scenarios" => 0, "replayed_scenarios" => 0 },
      }

      contract.fetch("repos").each do |repo_name, spec|
        next if only_repo && only_repo != repo_name

        runner = RepoRunner.new(repo_name, spec, contract.fetch("configs"))
        result = runner.run
        report["repos"][repo_name] = result
        report["summary"]["replayed_scenarios"] += result.fetch("replayed_scenarios")
        report["summary"]["divergent_scenarios"] += result.fetch("divergences").size
      end

      File.write(REPORT_JSON, JSON.pretty_generate(report))
      File.write(REPORT_MD, MarkdownReport.new(report).render)
      puts MarkdownReport.new(report).render
      puts "\n(wrote #{REPORT_JSON} and #{REPORT_MD})"
    end

    private

    def parse_options
      only = nil
      OptionParser.new do |opts|
        opts.on("--repo NAME", "limit the run to one repo group") { |v| only = v }
      end.parse!(ARGV)
      only
    end
  end

  # Expands the allowed-value grid for one variable group and applies the
  # approval rules from env_contract.yml.
  class ScenarioSpace
    def initialize(variables)
      @variables = variables
    end

    def legal_assignments
      names = @variables.keys
      grids = names.map { |name| expand(name) }
      all = grids.first.product(*grids.drop(1)).map { |combo| names.zip(combo).to_h }
      all.select { |assignment| compliant?(assignment) }
    end

    def raw_count
      @variables.values.map { |meta| meta.fetch("allowed").size }.reduce(1, :*)
    end

    private

    def expand(name)
      @variables.fetch(name).fetch("allowed").map { |v| v.nil? ? UNSET : v }
    end

    def compliant?(assignment)
      @variables.each do |name, meta|
        next unless meta.fetch("kind") == "source"

        value = assignment.fetch(name)
        next if value == UNSET || value == ""

        gate_name = meta.fetch("gated_by")
        return false unless assignment.fetch(gate_name) == "true"
      end
      true
    end
  end

  # One clean-subprocess invocation of the native parser.
  class NativeProcess
    def initialize(configs)
      @configs = configs
    end

    def run(assignment, variable_names, repos, probes)
      request = {
        "configs" => @configs,
        "scenario_vars" => variable_names,
        "repos" => repos,
        "probes" => probes,
      }
      request_path = File.join(TMP_DIR, "request-#{Process.pid}-#{object_id}.json")
      File.write(request_path, JSON.generate(request))

      env = { "PATH" => ENV.fetch("PATH"), "RD_ROOT" => ROOT }
      assignment.each do |name, value|
        # spawn semantics: nil removes the variable, modelling "genuinely unset"
        env[name] = value == UNSET ? nil : value
      end

      stdout, stderr, status = Open3.capture3(
        env, RbConfig.ruby, "-I", LIB_DIR, WORKER, request_path
      )
      raise "worker failed (#{status.exitstatus}): #{stderr}" unless status.success?

      JSON.parse(stdout)
    ensure
      FileUtils.rm_f(request_path)
    end
  end

  class RepoRunner
    def initialize(repo_name, spec, configs)
      @repo_name = repo_name
      @spec = spec
      @configs = configs
      @group = spec.fetch("groups").first
      @variables = @group.fetch("variables")
      @process = NativeProcess.new(configs)
    end

    def run
      scenario_space = ScenarioSpace.new(@variables)
      assignments = scenario_space.legal_assignments
      raw_count = scenario_space.raw_count
      relevant, equivalence_only = partition_variables

      # Exhaustive replay over the variables that can affect the old/new
      # comparison; equivalence-only variables are pinned to their default.
      pinned = assignments.map do |assignment|
        assignment.dup.tap { |a| equivalence_only.each { |n| a[n] = UNSET } }
      end.uniq

      outcomes = pinned.each_with_index.map do |assignment, index|
        record = replay(assignment)
        [assignment, compare(record), index]
      end

      divergences = outcomes.reject { |_, diff, _| diff.empty? }.map do |assignment, diff, index|
        {
          "scenario_index" => index,
          "assignment" => render_assignment(assignment),
          "deviation_cost" => deviation_cost(assignment),
          "first_difference" => diff,
        }
      end

      divergent_outcomes = outcomes.reject { |_, diff, _| diff.empty? }
      first_assignment = divergent_outcomes.map(&:first)
                                 .min_by { |a| [deviation_cost(a), JSON.generate(render_assignment(a))] }

      # Equivalence-only variables are still covered across every allowed
      # value, in the baseline and inside the minimum divergent environment.
      equivalence_coverage = cover_equivalence_variables(equivalence_only, first_assignment)

      probes = probe_native_files
      first = divergences.min_by { |d| [d["deviation_cost"], JSON.generate(d["assignment"])] }
      first_by_order = divergences.min_by { |d| d["scenario_index"] }
      canonical = canonical_divergence(divergences)

      {
        "variable_count" => @variables.size,
        "raw_combinations" => raw_count,
        "filtered_non_compliant" => raw_count - assignments.size,
        "legal_scenarios" => assignments.size,
        "replayed_scenarios" => pinned.size,
        "relevant_variables" => relevant,
        "equivalence_only_variables" => equivalence_only,
        "equivalence_coverage" => equivalence_coverage,
        "native_file_probes" => probes,
        "divergences" => divergences,
        "first_divergence" => first,
        "first_divergence_in_replay_order" => first_by_order,
        "canonical_both_approved_divergence" => canonical,
      }
    end

    # The case described in the change request: both approval gates open and
    # the two source overrides carry different, non-empty source names.
    def canonical_divergence(divergences)
      source_vars = @variables.select { |_, m| m.fetch("kind") == "source" }.keys
      divergences.select do |d|
        values = source_vars.map { |v| d["assignment"].fetch(v) }
        values.none? { |v| v.nil? || v == "" } && values.uniq.size == values.size
      end.min_by { |d| [d["deviation_cost"], JSON.generate(d["assignment"])] }
    end

    private

    # Source/gate variables participate in the swapped override lines; the
    # path variable appears on identical lines in both configs and therefore
    # cannot create an old/new difference by construction.
    def partition_variables
      relevant = []
      equivalence = []
      @variables.each do |name, meta|
        if meta.fetch("kind") == "source" || meta.fetch("kind") == "gate"
          relevant << name
        else
          equivalence << name
        end
      end
      [relevant, equivalence]
    end

    def replay(assignment)
      names = @variables.keys
      record = @process.run(
        assignment, names,
        { @repo_name => {} },
        {}
      )
      record.fetch("repos").fetch(@repo_name)
    end

    def compare(versioned)
      old_fp = fingerprint(versioned.fetch("old"))
      new_fp = fingerprint(versioned.fetch("new"))
      return {} if old_fp == new_fp

      diff_paths(old_fp, new_fp, "repo.#{@repo_name}")
    end

    def fingerprint(version)
      cfg = version.fetch("config")
      return { "config" => cfg } if cfg.key?("error")

      {
        "selection" => version.fetch("selection"),
        "gates" => version.fetch("gates"),
        "paths" => version.fetch("paths"),
        "source_file" => version.fetch("source_file"),
      }
    end

    def diff_paths(old_v, new_v, prefix)
      keys = (old_v.keys | new_v.keys).sort
      keys.each_with_object([]) do |key, acc|
        o = old_v[key]
        n = new_v[key]
        next if o == n

        acc << if o.is_a?(Hash) && n.is_a?(Hash)
                 diff_paths(o, n, "#{prefix}.#{key}")
               else
                 { "path" => "#{prefix}.#{key}", "old" => o, "new" => n }
               end
      end.flatten
    end

    def deviation_cost(assignment)
      assignment.count { |_, value| value != UNSET }
    end

    def render_assignment(assignment)
      assignment.transform_values { |v| v == UNSET ? nil : v }
    end

    def cover_equivalence_variables(names, divergent_base)
      names.map do |name|
        kind = @variables.fetch(name).fetch("kind")
        field = field_for_kind(kind)
        allowed = @variables.fetch(name).fetch("allowed")
        checks = allowed.map do |raw|
          value = raw.nil? ? UNSET : raw
          baseline = default_assignment.merge(name => value)
          record = replay(baseline)
          { "value" => raw, "context" => "baseline",
            "old_equals_new" => compare_scoped(record, field).empty? }
        end
        if divergent_base
          allowed.each do |raw|
            value = raw.nil? ? UNSET : raw
            record = replay(divergent_base.merge(name => value))
            checks << { "value" => raw, "context" => "minimal-divergent-env",
                        "old_equals_new" => compare_scoped(record, field).empty? }
          end
        end
        { "variable" => name, "scoped_field" => field, "checks" => checks }
      end
    end

    # Maps an equivalence-only variable kind to the fingerprint field it can
    # actually influence, so its coverage is judged on that field alone.
    def field_for_kind(kind)
      { "path" => "paths" }.fetch(kind, kind)
    end

    def compare_scoped(versioned, only_key)
      old_fp = fingerprint(versioned.fetch("old")).select { |k, _| k == only_key }
      new_fp = fingerprint(versioned.fetch("new")).select { |k, _| k == only_key }
      return [] if old_fp == new_fp

      diff_paths(old_fp, new_fp, "repo.#{@repo_name}")
    end

    def default_assignment
      @variables.keys.each_with_object({}) { |name, acc| acc[name] = UNSET }
    end

    def probe_native_files
      paths = @group.fetch("probes", []).map { |p| p.fetch("path") }
      record = @process.run(default_assignment, [], {}, { @repo_name => paths })
      record.fetch("probes").fetch(@repo_name).map do |probe|
        outcome = probe.fetch("outcome")
        probe.merge(
          "verdict" => outcome.key?("ok") ? "parsed" : "native-parse-error"
        )
      end
    end
  end

  # Text-level proof that only the override ordering changed, plus a clean-env
  # parse comparison of every key outside the swapped selection lines.
  class StaticCheck
    def initialize(contract)
      @contract = contract
    end

    def run
      old_lines = File.readlines(File.join(ROOT, @contract.fetch("configs").fetch("old")))
      new_lines = File.readlines(File.join(ROOT, @contract.fetch("configs").fetch("new")))

      override = ->(line) { line.include?("source = ${?") }
      comment = ->(line) { line.strip.start_with?("#") }
      old_overrides = old_lines.select(&override).map(&:strip).sort
      new_overrides = new_lines.select(&override).map(&:strip).sort
      stripped_old = old_lines.reject { |l| override.call(l) || comment.call(l) }
      stripped_new = new_lines.reject { |l| override.call(l) || comment.call(l) }

      text_identical = stripped_old == stripped_new
      override_sets_equal = old_overrides == new_overrides
      order_swapped = old_lines.select(&override).map(&:strip) !=
                      new_lines.select(&override).map(&:strip)

      clean_env = { "PATH" => ENV.fetch("PATH"), "RD_ROOT" => ROOT }
      parsed = {}
      %w[old new].each do |version|
        out, _err, status = Open3.capture3(
          clean_env, RbConfig.ruby, "-I", LIB_DIR, "-e",
          "require 'hocon'; require 'json'; " \
          "print JSON.generate(Hocon.load(ARGV[0]))",
          File.join(ROOT, @contract.fetch("configs").fetch(version))
        )
        raise "static parse failed for #{version}: #{_err}" unless status.success?

        parsed[version] = JSON.parse(out)
      end

      pruned = proc do |cfg|
        Marshal.load(Marshal.dump(cfg)).tap do |copy|
          %w[alpha bravo].each do |repo|
            copy.dig("repo", repo)&.delete("selection")
          end
        end
      end

      {
        "non_override_text_identical" => text_identical,
        "override_lines_same_set" => override_sets_equal,
        "override_order_swapped" => order_swapped,
        "parsed_config_identical_without_selection" => pruned.call(parsed["old"]) ==
                                                       pruned.call(parsed["new"]),
      }
    end
  end

  class MarkdownReport
    def initialize(report)
      @report = report
    end

    def render
      lines = []
      lines << "# Pre-release HOCON replay report"
      lines << ""
      static = @report.fetch("static_equivalence")
      lines << "## Static equivalence"
      static.each { |k, v| lines << "- #{k}: #{v}" }
      lines << ""

      @report.fetch("repos").each do |name, result|
        lines << "## Repo `#{name}`"
        lines << "- variables: #{result.fetch('variable_count')}, " \
                  "raw combinations: #{result.fetch('raw_combinations')}, " \
                  "filtered non-compliant: #{result.fetch('filtered_non_compliant')}, " \
                  "legal scenarios: #{result.fetch('legal_scenarios')}, " \
                  "replayed: #{result.fetch('replayed_scenarios')}"
        lines << "- divergence-relevant variables: #{result.fetch('relevant_variables').join(', ')}"
        lines << "- equivalence-only variables: #{result.fetch('equivalence_only_variables').join(', ')}"
        lines << ""
        lines << "### Native file probes (content type vs native parse)"
        result.fetch("native_file_probes").each do |probe|
          detail = probe.fetch("outcome")
          detail_text = detail.key?("ok") ? "ok=#{detail.fetch('ok').inspect}" :
                       "#{detail.dig('error', 'class')}: #{detail.dig('error', 'message')}"
          lines << "- `#{probe.fetch('path')}` [#{probe.fetch('syntax') || 'unknown'}] " \
                    "-> #{probe.fetch('verdict')} (#{detail_text})"
        end
        lines << ""
        lines << "### Equivalence-only coverage (scoped to affected field)"
        result.fetch("equivalence_coverage").each do |cov|
          cov.fetch("checks").each do |check|
            lines << "- #{cov.fetch('variable')}=#{check.fetch('value').inspect} " \
                      "[#{check.fetch('context')}, field=#{cov.fetch('scoped_field')}] " \
                      "old==new: #{check.fetch('old_equals_new')}"
          end
        end
        lines << ""
        lines << "### Divergences (#{result.fetch('divergences').size})"
        if result.fetch("divergences").empty?
          lines << "- none"
        else
          order_first = result.fetch("first_divergence_in_replay_order")
          minimum = result.fetch("first_divergence")
          canonical = result.fetch("canonical_both_approved_divergence")
          lines << "first difference in replay order (scenario ##{order_first.fetch('scenario_index')}, " \
                    "cost #{order_first.fetch('deviation_cost')}):"
          lines << "```json"
          lines << JSON.pretty_generate(order_first)
          lines << "```"
          lines << ""
          lines << "minimum-deviation trigger overall (cost #{minimum.fetch('deviation_cost')}):"
          lines << "```json"
          lines << JSON.pretty_generate(minimum)
          lines << "```"
          if canonical
            lines << ""
            lines << "minimum both-approved different-source trigger (cost #{canonical.fetch('deviation_cost')}):"
            lines << "```json"
            lines << JSON.pretty_generate(canonical)
            lines << "```"
          end
        end
        lines << ""
      end

      summary = @report.fetch("summary")
      lines << "## Summary"
      lines << "- replayed scenarios: #{summary.fetch('replayed_scenarios')}"
      lines << "- divergent scenarios: #{summary.fetch('divergent_scenarios')}"
      lines.join("\n")
    end
  end
end

Replay.main if $PROGRAM_NAME == __FILE__
