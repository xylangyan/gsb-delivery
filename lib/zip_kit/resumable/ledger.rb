# frozen_string_literal: true

require "fileutils"
require "json"
require "securerandom"
require "time"

module ZipKit
  module Resumable
    # The durable "job account" (作业账) for one export. It is a small JSON
    # document atomically replaced after every state transition, so a new job
    # process can reopen it and know:
    #
    # * the stable job id and the archive object path (never rewritten);
    # * the current run id / epoch used to fence late callbacks;
    # * per-source-item attempts and the append requests held for each;
    # * which entries were committed (with their actual on-object offsets and
    #   verification evidence);
    # * whether the central directory append is still held / committed;
    # * callbacks from superseded runs that arrived too late.
    #
    # The ledger never stores the archive bytes themselves - those live in the
    # append-only storage. Request intents are written *before* the storage
    # append, which is what makes a lost success response reconcilable by
    # querying the storage for the held request ids.
    class JobLedger
      SCHEMA = "zipkit-resumable-ledger/1"
      STATUS_PREPARING = "preparing"
      STATUS_COMPLETED = "completed"

      attr_reader :path, :data

      def initialize(path:, job_id:, archive_path:, run_id: nil)
        @path = path
        @run_id = run_id || "run-#{SecureRandom.hex(8)}"
        @data = fresh_data(job_id: job_id, archive_path: archive_path, run_id: @run_id)
        @mutex = Mutex.new
      end

      # Load a ledger from disk and activate a new run epoch for the reopening job.
      def self.open(path, run_id: nil)
        ledger = new(path: path, job_id: "pending", archive_path: "pending", run_id: run_id)
        ledger.load!
        ledger.activate_run!(run_id) if run_id && run_id != ledger.run_id
        ledger
      end

      def job_id
        @data["job_id"]
      end

      def archive_path
        @data["archive_path"]
      end

      def run_id
        @data["current_run_id"]
      end

      def epoch
        @data["epoch"]
      end

      def status
        @data["status"]
      end

      def completed?
        status == STATUS_COMPLETED
      end

      def load!
        return self unless @path && File.exist?(@path)
        @data = JSON.parse(File.read(@path, encoding: "UTF-8"))
        @run_id = @data["current_run_id"]
        self
      end

      # Bump the run epoch when a new job process takes over the same export.
      def activate_run!(run_id)
        @data["current_run_id"] = run_id
        @data["epoch"] = (@data["epoch"] || 1) + 1
        @data["runs"] << { "run_id" => run_id, "epoch" => @data["epoch"], "started_at" => utc_now }
        save!
      end

      def save!
        return unless @path
        @mutex.synchronize do
          FileUtils.mkdir_p(File.dirname(@path))
          tmp_path = "#{@path}.tmp-#{Process.pid}-#{SecureRandom.hex(4)}"
          File.write(tmp_path, JSON.pretty_generate(@data), encoding: "UTF-8")
          File.rename(tmp_path, @path)
        end
      end

      def item_state(key)
        @data["items"][key.to_s] ||= {
          "key" => key.to_s,
          "state" => "pending",
          "attempts" => [],
          "committed_entry" => nil,
          "orphan_ranges" => []
        }
      end

      def committed_entry(key)
        item_state(key)["committed_entry"]
      end

      def committed?(key)
        !committed_entry(key).nil?
      end

      def committed_entry_for_name(archive_name)
        @data["items"].each_value do |item|
          entry = item["committed_entry"]
          return entry if entry && entry["archive_name"] == archive_name
        end
        nil
      end

      def next_attempt_number(key)
        item_state(key)["attempts"].size + 1
      end

      def create_attempt!(key, attempt_id, status: "writing")
        attempt = {
          "attempt_id" => attempt_id,
          "run_id" => run_id,
          "epoch" => epoch,
          "started_at" => utc_now,
          "status" => status,
          "requests" => []
        }
        item_state(key)["attempts"] << attempt
        save!
        attempt
      end

      def latest_attempt(key)
        item_state(key)["attempts"].last
      end

      # Record a held append request (WAL intent) before issuing the append.
      def record_append_intent!(key, attempt_id, request)
        attempt = find_attempt(key, attempt_id)
        attempt["requests"] << request.transform_keys(&:to_s)
        save!
      end

      # Mark one request's confirmation as recorded in the account.
      def mark_request_confirmed!(key, attempt_id, request_id, offset:)
        request = find_request(key, attempt_id, request_id)
        request["ledger_status"] = "confirmed"
        request["confirmed_offset"] = offset
        save!
      end

      def mark_attempt_status!(key, attempt_id, status, **extra)
        attempt = find_attempt(key, attempt_id)
        attempt["status"] = status
        extra.each { |k, v| attempt[k.to_s] = v }
        attempt["finished_at"] = utc_now if %w[aborted_halfwrite rejected_for_rewrite complete recovered_complete].include?(status)
        save!
      end

      def mark_attempt_aborted!(key, attempt_id, reason:, message: nil, orphan_range: nil)
        return unless attempt_id
        attempt = find_attempt(key, attempt_id)
        attempt["status"] = "aborted_halfwrite"
        attempt["failure_reason"] = reason
        attempt["failure_message"] = message
        attempt["orphan_range"] = orphan_range.transform_keys(&:to_s) if orphan_range
        attempt["finished_at"] = utc_now
        save!
      end

      # Record a range of bytes that no valid directory entry may point at
      # (a half-written header/payload left by a dead attempt). Idempotent per
      # attempt id.
      def record_orphan_range!(key, range, reason:, attempt_id: nil, missing_evidence: [])
        item = item_state(key)
        already = item["orphan_ranges"].any? { |record| attempt_id && record["attempt_id"] == attempt_id }
        unless already
          item["orphan_ranges"] << {
            "attempt_id" => attempt_id,
            "start" => range[:start] || range["start"],
            "end" => range[:end] || range["end"],
            "reason" => reason,
            "missing_evidence" => missing_evidence,
            "recorded_at" => utc_now
          }
        end
        save!
      end

      # Commit a verified entry. `entry` is a plain hash with string/symbol keys;
      # `evidence` is the list of proof strings collected by the evidence gate.
      def commit_item!(key, entry:, evidence:, recovered: false)
        item = item_state(key)
        item["state"] = "committed"
        item["committed_entry"] = stringify(entry)
        item["recovery"] = {
          "recovered_from_existing_bytes" => recovered,
          "evidence" => evidence,
          "committed_at" => utc_now
        }
        attempt = item["attempts"].last
        if attempt
          attempt["status"] = recovered ? "recovered_complete" : "complete"
          attempt["finished_at"] = utc_now
        end
        save!
      end

      def directory_state
        @data["directory"] ||= { "state" => "pending" }
      end

      # Persist the plan for the single central-directory append before it is
      # issued, so a lost receipt can be reconciled by request id.
      def set_directory_plan!(request_id:, offset:, size:, sha256:)
        @data["directory"] = {
          "state" => "append_held",
          "request_id" => request_id,
          "offset" => offset,
          "size" => size,
          "sha256" => sha256,
          "planned_at" => utc_now
        }
        save!
      end

      def commit_directory!(directory)
        @data["directory"] = {
          "state" => "committed",
          "committed_at" => utc_now,
          **stringify(directory)
        }
        save!
      end

      def mark_completed!(archive_size:)
        @data["status"] = STATUS_COMPLETED
        @data["completed_at"] = utc_now
        @data["archive"] = { "size" => archive_size }
        save!
      end

      def record_stale_callback!(callback)
        @data["stale_callbacks"] << stringify(callback)
        record_event!("stale_callback_ignored", run_id: callback[:run_id] || callback["run_id"],
          archive_path: callback[:archive_path] || callback["archive_path"])
        save!
      end

      def record_event!(type, detail = {})
        @data["events"] << { "at" => utc_now, "run_id" => run_id, "type" => type, "detail" => stringify(detail) }
      end

      def events
        @data["events"]
      end

      def stale_callbacks
        @data["stale_callbacks"]
      end

      def utc_now
        Time.now.utc.strftime("%Y-%m-%dT%H:%M:%SZ")
      end

      private

      def fresh_data(job_id:, archive_path:, run_id:)
        {
          "schema" => SCHEMA,
          "job_id" => job_id,
          "archive_path" => archive_path,
          "status" => STATUS_PREPARING,
          "current_run_id" => run_id,
          "epoch" => 1,
          "runs" => [{ "run_id" => run_id, "epoch" => 1, "started_at" => utc_now_iso }],
          "items" => {},
          "directory" => { "state" => "pending" },
          "stale_callbacks" => [],
          "events" => []
        }
      end

      def utc_now_iso
        Time.now.utc.strftime("%Y-%m-%dT%H:%M:%SZ")
      end

      def find_attempt(key, attempt_id)
        attempt = item_state(key)["attempts"].find { |candidate| candidate["attempt_id"] == attempt_id }
        raise Error, "Ledger has no attempt #{attempt_id} for item #{key}" unless attempt
        attempt
      end

      def find_request(key, attempt_id, request_id)
        request = find_attempt(key, attempt_id)["requests"].find { |candidate| candidate["request_id"] == request_id }
        raise Error, "Ledger has no request #{request_id}" unless request
        request
      end

      def stringify(hash)
        hash.each_with_object({}) do |(key, value), result|
          result[key.to_s] = value.is_a?(Hash) ? stringify(value) : value
        end
      end
    end
  end
end
