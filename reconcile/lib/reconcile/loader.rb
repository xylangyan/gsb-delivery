require "json"
require "digest"
require "time"
require "pathname"

module Reconcile
  module TimeParse
    def self.iso8601(value)
      return nil if value.nil? || value.empty?

      Time.iso8601(value)
    end

    def self.iso8601_ms(value)
      time = iso8601(value)
      return nil unless time

      (time.to_i * 1000) + (time.usec / 1000)
    end

    def self.format_time(time)
      time&.iso8601
    end
  end

  class EvidenceConflict < StandardError; end
  class InputError < StandardError; end

  class LoadedHandoff
    attr_reader :id, :dir, :manifest, :sections, :file_sha256, :manifest_sha256

    def initialize(dir)
      @dir = Pathname.new(dir).expand_path
      manifest_path = @dir.join("manifest.json")
      raise InputError, "缺少交接清单: #{manifest_path}" unless manifest_path.file?

      @manifest_raw = File.binread(manifest_path)
      @manifest_sha256 = Digest::SHA256.hexdigest(@manifest_raw)
      @manifest = JSON.parse(@manifest_raw)
      @id = @manifest["handoff_id"] || @dir.basename.to_s
      @sections = {}
      @file_sha256 = {}

      (@manifest["files"] || []).each do |name|
        path = @dir.join(name)
        raise InputError, "交接包 #{@id} 登记文件不存在: #{name}" unless path.file?

        raw = File.binread(path)
        @file_sha256[name] = Digest::SHA256.hexdigest(raw)
        @sections[name.sub(/\.json\z/, "")] = JSON.parse(raw)
      end
    end

    def section(name)
      @sections[name]
    end
  end

  class CaseBundle
    attr_reader :path, :dir, :data, :case_sha256, :handoffs

    def initialize(case_path)
      @path = Pathname.new(case_path).expand_path
      raise InputError, "案件文件不存在: #{@path}" unless @path.file?

      @case_raw = File.binread(@path)
      @case_sha256 = Digest::SHA256.hexdigest(@case_raw)
      @data = JSON.parse(@case_raw)
      @dir = @path.dirname
      @handoffs = (@data["handoffs"] || []).map { |rel| LoadedHandoff.new(@dir.join(rel)) }
    end

    def case_id
      @data["case_id"]
    end

    def title
      @data["title"]
    end

    def windows
      @data["windows"] || []
    end

    def window_by_id
      windows.each_with_object({}) { |window, memo| memo[window["id"]] = window }
    end

    def publisher_coverage_windows
      @data["publisher_coverage_windows"] || []
    end

    def routing_policy
      @data["routing_policy"] || {}
    end

    def attempts
      handoffs.flat_map { |handoff| handoff.section("publisher")&.fetch("attempts", []) || [] }
    end

    def returns
      handoffs.flat_map { |handoff| handoff.section("publisher")&.fetch("returns", []) || [] }
    end

    def publisher_metadata
      handoffs.map { |handoff| handoff.section("publisher") }.compact.first
    end

    def topology
      topologies = handoffs.map { |handoff| handoff.section("topology") }.compact
      return nil if topologies.empty?

      merged = {
        "exchanges" => topologies.flat_map { |topology| topology["exchanges"] || [] },
        "queues" => topologies.flat_map { |topology| topology["queues"] || [] },
        "routes" => topologies.flat_map { |topology| topology["routes"] || [] },
        "steps" => topologies.flat_map { |topology| topology["steps"] || [] },
        "ordering_constraints" => topologies.flat_map { |topology| topology["ordering_constraints"] || [] }
      }
      topologies.each do |topology|
        %w[exchanges queues routes steps ordering_constraints].each do |key|
          ids = merged[key].map { |record| record["id"] || record["step_id"] || record["constraint_id"] }
          raise InputError, "拓扑记录 id 重复: #{key}=#{ids.group_by { |id| id }.select { |_, values| values.size > 1 }.keys}" if ids.uniq.size != ids.size
        end
      end
      merged
    end

    def accounts
      handoffs.flat_map { |handoff| handoff.section("queue_accounts")&.fetch("accounts", []) || [] }
    end

    def input_fingerprint
      payload = {
        "case_file" => { "path" => @path.basename.to_s, "sha256" => @case_sha256 },
        "handoffs" => handoffs.map do |handoff|
          {
            "handoff_id" => handoff.id,
            "manifest_sha256" => handoff.manifest_sha256,
            "files" => handoff.file_sha256
          }
        end
      }
      Digest::SHA256.hexdigest(canonical_json(payload))
    end

    def handoff_fingerprints
      handoffs.each_with_object({}) do |handoff, memo|
        memo[handoff.id] = {
          "manifest_sha256" => handoff.manifest_sha256,
          "files" => handoff.file_sha256
        }
      end
    end

    def canonical_inputs
      {
        "case_path" => @path.to_s,
        "case_file" => @path.basename.to_s,
        "case_sha256" => @case_sha256,
        "fingerprint" => input_fingerprint,
        "handoffs" => handoffs.map do |handoff|
          {
            "handoff_id" => handoff.id,
            "dir" => handoff.dir.to_s,
            "kind" => handoff.manifest["kind"],
            "handed_at" => handoff.manifest["handed_at"],
            "covers_windows" => handoff.manifest["covers_windows"],
            "manifest_sha256" => handoff.manifest_sha256,
            "file_sha256" => handoff.file_sha256
          }
        end
      }
    end

    def self.canonical_json(object)
      JSON.generate(sort_keys(object))
    end

    def self.sort_keys(object)
      case object
      when Hash
        object.keys.sort.each_with_object({}) { |key, memo| memo[key] = sort_keys(object[key]) }
      when Array
        object.map { |item| sort_keys(item) }
      else
        object
      end
    end

    def canonical_json(object)
      self.class.canonical_json(object)
    end
  end
end
