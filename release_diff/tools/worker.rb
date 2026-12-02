# encoding: utf-8
#
# Native replay worker. Runs in a dedicated subprocess so that the process
# environment is an exact snapshot of one legal scenario: the ruby-hocon
# library caches ENV at require time (see Hocon::Impl::ConfigImpl), and only
# a fresh process can model "variable genuinely unset" versus "set to ''".
#
# Invocation (see tools/replay.rb):
#   env -i PATH=... RUBYLIB=<lib> RD_ROOT=<release_diff> \
#       [SCENARIO_VARS...] ruby worker.rb <request.json>
#
# The request JSON describes which repos to evaluate and the two config
# files. Every native call is wrapped and recorded as either
#   {"ok" => value}            or
#   {"error" => {"class" => ..., "message" => first line}}
# so that a parse failure is never confused with a legitimate value,
# including a bare "[]" that merely looks identical as text.

require "json"

require "hocon"

class ReplayWorker
  def initialize(request_path)
    @request = JSON.parse(File.read(request_path))
    @root = ENV.fetch("RD_ROOT")
  end

  def run
    record = {
      "repos" => {},
      "probes" => {},
      "env" => snapshot_env,
    }

    @request.fetch("repos").each do |repo_name, repo_req|
      record["repos"][repo_name] = evaluate_repo(repo_name, repo_req)
    end

    @request.fetch("probes", {}).each do |repo_name, paths|
      record["probes"][repo_name] = paths.map { |p| probe_file(p) }
    end

    $stdout.puts(JSON.generate(record))
  end

  private

  def evaluate_repo(repo_name, repo_req)
    versions = {}
    %w[old new].each do |version|
      config_path = File.join(@root, @request.fetch("configs").fetch(version))
      loaded = native { Hocon.load(config_path) }

      versions[version] =
        if loaded["error"]
          { "config" => loaded }
        else
          cfg = loaded["ok"]
          selection = cfg.dig("repo", repo_name, "selection", "source")
          gates = cfg.dig("repo", repo_name, "gates") || {}
          paths = cfg.dig("repo", repo_name, "paths") || []
          {
            "config" => { "ok" => true },
            "selection" => selection,
            "gates" => gates,
            "paths" => paths,
            "source_file" => resolve_source(repo_name, selection),
          }
        end
    end
    versions
  end

  # Mirrors the real collector: the resolved source name points at a file in
  # the repo's sources directory, which is then opened with the native parser.
  def resolve_source(repo_name, source_name)
    relative = File.join("repos", repo_name, "sources", "#{source_name}.json")
    absolute = File.join(@root, relative)
    outcome = native { Hocon.load(absolute) }
    { "path" => relative, "outcome" => outcome }
  end

  def probe_file(relative_path)
    absolute = File.join(@root, relative_path)
    ext = File.extname(relative_path)
    syntax =
      case ext
      when ".json" then "JSON"
      when ".conf" then "HOCON"
      else nil
      end
    {
      "path" => relative_path,
      "syntax" => syntax,
      # unknown extensions raise inside Hocon.load and are captured below,
      # they are never silently treated as a parsed value.
      "outcome" => native { Hocon.load(absolute) },
    }
  end

  def native
    { "ok" => yield }
  rescue Hocon::ConfigError => e
    { "error" => { "class" => e.class.name, "message" => e.message.lines.first.to_s.chomp } }
  rescue => e
    { "error" => { "class" => e.class.name, "message" => e.message.lines.first.to_s.chomp } }
  end

  def snapshot_env
    @request.fetch("scenario_vars", []).each_with_object({}) do |name, acc|
      acc[name] = ENV.key?(name) ? { "present" => true, "value" => ENV.fetch(name) } : { "present" => false }
    end
  end
end

ReplayWorker.new(ARGV.fetch(0)).run
