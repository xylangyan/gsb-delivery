require "fileutils"
require "digest"
require "json"
require "pathname"

require_relative "loader"
require_relative "engine"
require_relative "report"

module Reconcile
  class ReviewStore
    attr_reader :workdir, :reviews_dir, :state_dir, :ledger_path

    def initialize(workdir)
      @workdir = Pathname.new(workdir).expand_path
      @reviews_dir = @workdir.join("reviews")
      @state_dir = @workdir.join("state")
      @ledger_path = @state_dir.join("ledger.jsonl")
      FileUtils.mkdir_p(@reviews_dir)
      FileUtils.mkdir_p(@state_dir)
    end

    def create_review(case_path:, review_id:, based_on: nil, note: nil)
      review_dir = @reviews_dir.join(review_id)
      raise InputError, "审阅号已存在，旧结果不可改写: #{review_id}" if review_dir.directory? || review_dir.file?

      bundle = CaseBundle.new(case_path)
      result = Engine.run(bundle)
      incremental = build_incremental(based_on, bundle, result) if based_on
      result["incremental"] = incremental

      created_at = Time.now.iso8601
      review_meta = {
        "schema" => "gsb-reconcile/review-v1",
        "review_id" => review_id,
        "case_id" => bundle.case_id,
        "title" => bundle.title,
        "created_at" => created_at,
        "based_on" => based_on,
        "note" => note,
        "inputs" => bundle.canonical_inputs,
        "recheck_scope" => incremental ? incremental["recheck_scope"] : nil,
        "result_digest" => nil
      }

      FileUtils.mkdir_p(review_dir)
      result_path = review_dir.join("result.json")
      review_path = review_dir.join("review.json")
      report_path = review_dir.join("reconciliation.md")

      File.write(result_path, JSON.pretty_generate(result) + "\n")
      result_digest = Digest::SHA256.hexdigest(File.binread(result_path))
      review_meta["result_digest"] = result_digest
      File.write(review_path, JSON.pretty_generate(review_meta) + "\n")
      File.write(report_path, Report.render(review_meta, result))

      append_ledger(review_meta, result_digest)

      { review: review_meta, result: result, dir: review_dir,
        review_path: review_path, result_path: result_path, report_path: report_path }
    end

    def load_review(review_id)
      path = @reviews_dir.join(review_id, "review.json")
      raise InputError, "找不到审阅号: #{review_id}（#{path}）" unless path.file?

      JSON.parse(File.binread(path))
    end

    def load_result(review_id)
      path = @reviews_dir.join(review_id, "result.json")
      raise InputError, "找不到审阅结果: #{review_id}（#{path}）" unless path.file?

      JSON.parse(File.binread(path))
    end

    def report_path_for(review_id)
      @reviews_dir.join(review_id, "reconciliation.md")
    end

    def ledger_entries
      return [] unless @ledger_path.file?

      File.readlines(@ledger_path, chomp: true).reject(&:empty?).map { |line| JSON.parse(line) }
    end

    def verify
      problems = []
      entries = ledger_entries
      prev_hash = "GENESIS"

      entries.each do |entry|
        stored_hash = entry["entry_hash"]
        unsigned = entry.reject { |key, _| key == "entry_hash" }
        expected_hash = Digest::SHA256.hexdigest(CaseBundle.canonical_json(unsigned))
        if stored_hash != expected_hash
          problems << "台账 #{entry["review_id"]} 条目哈希不匹配（台账可能被改写）"
        end
        if entry["prev_hash"] != prev_hash
          problems << "台账 #{entry["review_id"]} 哈希链断裂"
        end
        prev_hash = stored_hash

        review_dir = @reviews_dir.join(entry["review_id"])
        %w[review.json result.json reconciliation.md].each do |file_name|
          problems << "审阅产物缺失: #{entry["review_id"]}/#{file_name}" unless review_dir.join(file_name).file?
        end
        result_path = review_dir.join("result.json")
        if result_path.file?
          digest = Digest::SHA256.hexdigest(File.binread(result_path))
          problems << "结果摘要不匹配: #{entry["review_id"]}" if digest != entry["result_digest"]
        end
      end

      if entries.empty?
        problems << "台账为空，尚无审阅记录"
      end

      { ok: problems.empty?, entries: entries.size, problems: problems }
    end

    private

    def append_ledger(review_meta, result_digest)
      entries = ledger_entries
      prev_hash = entries.last&.[]("entry_hash") || "GENESIS"
      entry = {
        "seq" => entries.size + 1,
        "review_id" => review_meta["review_id"],
        "case_id" => review_meta["case_id"],
        "created_at" => review_meta["created_at"],
        "based_on" => review_meta["based_on"],
        "input_fingerprint" => review_meta["inputs"]["fingerprint"],
        "result_digest" => result_digest,
        "prev_hash" => prev_hash
      }
      entry["entry_hash"] = Digest::SHA256.hexdigest(CaseBundle.canonical_json(entry))
      File.open(@ledger_path, "a") { |file| file.write(JSON.generate(entry) + "\n") }
    end

    def build_incremental(base_review_id, new_bundle, new_result)
      base_review = load_review(base_review_id)
      base_result = load_result(base_review_id)
      base_fps = base_review["inputs"]["handoffs"].each_with_object({}) do |handoff, memo|
        memo[handoff["handoff_id"]] = {
          "manifest_sha256" => handoff["manifest_sha256"],
          "files" => handoff["file_sha256"]
        }
      end
      new_fps = new_bundle.handoff_fingerprints

      base_ids = base_fps.keys
      new_ids = new_fps.keys
      added_ids = new_ids - base_ids
      removed_ids = base_ids - new_ids
      changed_ids = new_ids.select do |id|
        next false unless base_fps[id]

        base_fps[id]["manifest_sha256"] != new_fps[id]["manifest_sha256"] ||
          base_fps[id]["files"] != new_fps[id]["files"]
      end
      unchanged_ids = new_ids - added_ids - changed_ids

      changed_or_added_ids = added_ids + changed_ids
      affected_handoffs = new_bundle.handoffs.select { |handoff| changed_or_added_ids.include?(handoff.id) }

      covered_windows = lambda do |inputs|
        inputs.flat_map { |handoff| handoff["covers_windows"] || [] }.uniq
      end
      base_windows = covered_windows.call(base_review["inputs"]["handoffs"])
      new_windows = covered_windows.call(new_bundle.canonical_inputs["handoffs"])
      windows_added = new_windows - base_windows
      windows_rechecked = affected_handoffs.flat_map { |handoff| handoff.manifest["covers_windows"] || [] }.uniq
      windows_unchanged = new_windows - windows_rechecked

      affected_accounts = new_bundle.accounts.select do |account|
        affected_handoffs.any? { |handoff| handoff.section("queue_accounts")&.fetch("accounts", [])&.include?(account) }
      end
      warehouses_affected = affected_accounts.map { |account| account["warehouse"] }.uniq.sort

      publisher_changed = changed_or_added_ids.any? do |id|
        new_fps[id]["files"].key?("publisher.json") ||
          (base_fps[id] && base_fps[id]["files"].key?("publisher.json") && base_fps[id]["files"]["publisher.json"] != new_fps[id]["files"]["publisher.json"])
      end
      topology_changed = changed_or_added_ids.any? do |id|
        new_fps[id]["files"].key?("topology.json") ||
          (base_fps[id] && base_fps[id]["files"].key?("topology.json") && base_fps[id]["files"]["topology.json"] != new_fps[id]["files"]["topology.json"])
      end

      scope = {
        "base_review_id" => base_review_id,
        "added_handoff_ids" => added_ids,
        "removed_handoff_ids" => removed_ids,
        "changed_handoff_ids" => changed_ids,
        "unchanged_handoff_ids" => unchanged_ids,
        "windows_added" => windows_added,
        "windows_rechecked" => windows_rechecked,
        "windows_unchanged_carried" => windows_unchanged,
        "warehouses_affected" => warehouses_affected,
        "publisher_changed" => publisher_changed,
        "topology_changed" => topology_changed,
        "read_scope" => "仅读取案件登记的交接包文件；未交接的整月日志不扫描"
      }

      carried_forward = build_carried_forward(base_review_id, base_result, new_result, scope)
      new_window_results = new_result["accounts"]["aggregate_only_no_publisher_coverage"].group_by { |account| account["window_id"] }.map do |window_id, accounts|
        {
          "window_id" => window_id,
          "warehouses" => accounts.map do |account|
            { "warehouse" => account["warehouse"], "queue_id" => account["queue_id"],
              "count" => account["archived_count"], "verified" => account["verified"] }
          end
        }
      end

      {
        "recheck_scope" => scope,
        "carried_forward" => carried_forward,
        "new_window_results" => new_window_results
      }
    end

    def build_carried_forward(base_review_id, base_result, new_result, scope)
      entries = []
      governing_unchanged = !scope["publisher_changed"] && !scope["topology_changed"]
      base_result["attribution"]["work_orders"].each do |base_wo|
        new_wo = new_result["attribution"]["work_orders"].find { |item| item["work_order_id"] == base_wo["work_order_id"] }
        next unless new_wo

        digest_payload = {
          "confirmed_warehouses" => new_wo["confirmed_warehouses"],
          "possible_warehouses" => new_wo["possible_warehouses"],
          "confirmed_no_delivery" => new_wo["confirmed_no_delivery"],
          "per_attempt" => new_wo["per_attempt"].map { |attempt| [attempt["attempt_id"], attempt["outcome_codes"]] }
        }
        digest = Digest::SHA256.hexdigest(CaseBundle.canonical_json(digest_payload))
        base_digest_payload = {
          "confirmed_warehouses" => base_wo["confirmed_warehouses"],
          "possible_warehouses" => base_wo["possible_warehouses"],
          "confirmed_no_delivery" => base_wo["confirmed_no_delivery"],
          "per_attempt" => base_wo["per_attempt"].map { |attempt| [attempt["attempt_id"], attempt["outcome_codes"]] }
        }
        base_digest = Digest::SHA256.hexdigest(CaseBundle.canonical_json(base_digest_payload))
        carried = digest == base_digest && governing_unchanged
        entries << {
          "subject" => "#{new_wo["work_order_label"]}工单归属结论",
          "carried_forward" => carried,
          "summary" => carried ? base_wo["verdict"] : new_wo["verdict"],
          "source_review_id" => base_review_id,
          "conclusion_digest" => digest
        }
      end

      base_process_signatures = base_result["processes"].map { |process| process["signature"] }.sort
      new_process_signatures = new_result["processes"].map { |process| process["signature"] }.sort
      process_unchanged = base_process_signatures == new_process_signatures && governing_unchanged
      entries << {
        "subject" => "W1 投递过程集合与缺口清单",
        "carried_forward" => process_unchanged,
        "summary" => "旧审阅过程签名 #{base_process_signatures.join("、")}；新审阅 #{new_process_signatures.join("、")}",
        "source_review_id" => base_review_id,
        "conclusion_digest" => Digest::SHA256.hexdigest(CaseBundle.canonical_json(base_process_signatures))
      }
      entries
    end
  end
end
