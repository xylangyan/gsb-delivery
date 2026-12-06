# frozen_string_literal: true

require "json"
require "digest"

module Open3
  module Preflight
    VERSION = Open3::VERSION rescue "0.3.0"

    class PreflightError < StandardError; end
    class ScenarioLoadError < PreflightError; end
    class CandidateEvaluationError < PreflightError; end

    # A reference to a receiver slot declared by the scenario. The runner
    # resolves it to the sandbox replica IO for the candidate under test.
    ReceiverBinding = Struct.new(:slot_id, keyword_init: true) do
      def describe
        "receiver:#{slot_id}"
      end
      alias_method :to_s, :describe
    end

    # Information about one concrete handle (a pre-opened receiver or a
    # trial replica handle). Everything here is observed, never inferred from
    # path names alone.
    HandleInfo = Struct.new(
      :slot_id, :label, :source, :fileno, :inspect_text, :path,
      :device, :inode, :position, :position_after, :inode_group,
      :position_group, :sharing, :notes,
      keyword_init: true
    ) do
      def to_h
        super.compact
      end
    end

    # One classification finding produced by the static graph / identity /
    # byte-oracle checks. +code+ is the stable machine-readable identity used
    # by acceptance tests and the CLI report.
    Finding = Struct.new(:code, :severity, :stage_id, :message, :evidence, keyword_init: true) do
      def to_h
        {
          code: code,
          severity: severity,
          stage: stage_id,
          message: message,
          evidence: evidence || {}
        }.compact
      end
    end

    StageStatus = Struct.new(:stage_id, :label, :pid, :exitstatus, :signaled,
                             :success, :timed_out, :detail, keyword_init: true) do
      def to_h
        {
          stage: stage_id,
          label: label,
          pid: pid,
          exitstatus: exitstatus,
          signaled: signaled,
          success: success,
          timed_out: timed_out,
          detail: detail
        }
      end
    end

    # Raw byte evidence for one captured port or receiver file.
    class ByteEvidence
      attr_reader :bytes

      def initialize(bytes = nil)
        @bytes = bytes.to_s.b
      end

      def hex
        bytes.unpack1("H*")
      end

      def inspect_bytes
        bytes.inspect
      end

      def printable?
        bytes.each_byte.all? { |b| (0x20..0x7e).include?(b) || b == 0x0a || b == 0x0d || b == 0x09 }
      end

      def length
        bytes.bytesize
      end

      def to_h
        { hex: hex, inspect: inspect_bytes, length: length }
      end
    end

    class CandidateResult
      attr_accessor :candidate, :findings, :statuses, :product, :receiver_bytes,
                   :err_captures, :fd_events, :native_spawn_error,
                   :eof_reached, :timed_out, :corrective_close, :run_error,
                   :run_dir, :trial_handles, :trial_audit

      def initialize(candidate)
        @candidate = candidate
        @findings = []
        @statuses = []
        @product = ByteEvidence.new("")
        @receiver_bytes = {}
        @err_captures = {}
        @trial_handles = []
        @fd_events = []
        @native_spawn_error = nil
        @eof_reached = true
        @timed_out = false
        @corrective_close = false
        @run_error = nil
        @run_dir = nil
        @trial_audit = nil
      end

      def pass?
        return false if run_error
        findings.none? { |f| f.severity == :reject }
      end

      def reject_codes
        findings.select { |f| f.severity == :reject }.map(&:code).uniq
      end

      def add_finding(code, severity, message, stage_id: nil, evidence: nil)
        findings << Finding.new(code: code, severity: severity, stage_id: stage_id,
                                message: message, evidence: evidence)
      end

      def to_h
        {
          id: candidate.id,
          label: candidate.label,
          cost: candidate.cost,
          changes: candidate.changes,
          pass: pass?,
          reject_codes: reject_codes,
          findings: findings.map(&:to_h),
          redirect_plan: candidate.redirect_plan_h,
          native_spawn: native_spawn_error,
          eof_reached: eof_reached,
          timed_out: timed_out,
          corrective_close: corrective_close,
          run_error: run_error,
          fd_events: fd_events,
          stage_statuses: statuses.map(&:to_h),
          product: product.to_h,
          err_captures: err_captures.transform_values(&:to_h),
          receiver_bytes: receiver_bytes.transform_values(&:to_h),
          trial_handles: trial_handles.map(&:to_h),
          run_dir: run_dir
        }
      end
    end

    class Report
      attr_accessor :scenario_name, :generated_at, :workdir, :sandbox_root,
                    :safety, :stages, :given_handles, :identity, :results,
                    :chosen, :signed, :ruby_version, :platform, :tool_version

      def initialize
        @results = []
        @given_handles = []
        @identity = {}
        @safety = {}
        @stages = []
        @chosen = nil
        @signed = false
        @generated_at = Time.now.utc.iso8601
        @ruby_version = RUBY_VERSION
        @platform = RUBY_PLATFORM
        @tool_version = VERSION
      end

      def chosen_result
        results.find { |r| r.candidate.id == chosen }
      end

      def to_h
        {
          tool: "open3-preflight",
          tool_version: tool_version,
          scenario: scenario_name,
          generated_at: generated_at,
          ruby_version: ruby_version,
          platform: platform,
          workdir: workdir,
          sandbox_root: sandbox_root,
          signed: signed,
          chosen: chosen,
          safety: safety,
          stages: stages,
          identity: identity,
          given_handles: given_handles.map(&:to_h),
          candidates: results.map(&:to_h)
        }
      end

      def to_json(*args)
        JSON.generate(to_h, *args)
      end

      def write_json(path)
        File.write(path, JSON.pretty_generate(to_h))
      end
    end

    # Small byte/hex formatting helpers shared by renderer and tests.
    module ByteFormat
      module_function

      def hex_dump(bytes, width: 16)
        data = bytes.to_s.b
        return "" if data.empty?
        lines = []
        data.each_byte.each_slice(width).with_index do |chunk, idx|
          offset = idx * width
          hex = chunk.map { |b| format("%02x", b) }.join(" ")
          ascii = chunk.map { |b| (0x20..0x7e).include?(b) ? b.chr : "." }.join
          lines << format("%08x  %-#{width * 3 - 1}s  %s", offset, hex, ascii)
        end
        lines.join("\n")
      end

      def short_hex(bytes, max: 64)
        hex = bytes.to_s.b.unpack1("H*")
        return hex if hex.length <= max * 2
        "#{hex[0, max * 2]}…(#{bytes.bytesize} bytes total)"
      end

      def sha256_file(path)
        Digest::SHA256.file(path).hexdigest
      rescue Errno::ENOENT
        nil
      end
    end
  end
end
