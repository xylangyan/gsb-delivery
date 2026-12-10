# frozen_string_literal: true

require "fileutils"
require "securerandom"
require "json"

module ShiftCheck
	# Persists run reports and the separated conclusion layers.
	#
	# Layout under the output root:
	#   runs/<run_id>.json                     full immutable run report
	#   index.json                             run history and layer pointers
	#   layers/original/...                    originally determined records
	#   layers/revision-<CORR-ID>/...         conclusions after one correction
	#   cache/proofs/<batch>-<fingerprint>.json
	#   cache/index.json
	#   cache/events.jsonl                     replay / cache-hit audit trail
	class Store
		attr_reader :root

		def initialize(root)
			@root = File.expand_path(root)
			FileUtils.mkdir_p(runs_dir)
			FileUtils.mkdir_p(layers_dir)
			FileUtils.mkdir_p(cache_dir)
			FileUtils.mkdir_p(proofs_dir)
		end

		def runs_dir = File.join(@root, "runs")
		def layers_dir = File.join(@root, "layers")
		def cache_dir = File.join(@root, "cache")
		def proofs_dir = File.join(cache_dir, "proofs")
		def index_path = File.join(@root, "index.json")
		def cache_index_path = File.join(cache_dir, "index.json")
		def events_path = File.join(cache_dir, "events.jsonl")

		def layer_dir(layer_key)
			File.join(layers_dir, layer_key)
		end

		def run_path(run_id)
			File.join(runs_dir, "#{run_id}.json")
		end

		def write_run(report)
			JsonIO.write_json(run_path(report["run_id"]), report)
		end

		def list_run_reports
			Dir.glob(File.join(runs_dir, "*.json")).sort.map { |path| JsonIO.read_json(path) }.compact
		end

		def append_run_index(report)
			index = JsonIO.read_json(index_path) || {"runs" => [], "layers" => {}}
			index["runs"] ||= []
			index["runs"].reject! { |item| item["run_id"] == report["run_id"] }
			index["runs"] << run_index_entry(report)
			index["runs"].sort_by! { |item| item["at"] }
			JsonIO.write_json(index_path, index)
			index
		end

		def update_index(report)
			index = append_run_index(report)
			index["layers"] ||= {}
			index["layers"][report["layer_key"]] = {
				"latest_run_id" => report["run_id"],
				"report" => File.join("layers", report["layer_key"], "report.json"),
				"updated_at" => report["generated_at"]
			}
			JsonIO.write_json(index_path, index)
			index
		end

		def run_index_entry(report)
			summary = report["summary"] || {}
			{
				"run_id" => report["run_id"],
				"kind" => report["kind"] || "reconcile",
				"at" => report["generated_at"],
				"layer" => report["layer"],
				"layer_key" => report["layer_key"],
				"case_id" => report["case_id"],
				"report_file" => File.join("runs", "#{report["run_id"]}.json"),
				"live_replay_rounds" => summary["live_replay_rounds"],
				"actions_executed" => summary["actions_executed"],
				"fibers_created" => summary["fibers_created"],
				"cache_hits" => summary["cache_hits"],
				"formal_rows" => summary["formal_rows"],
				"credential_decisions" => summary["credential_decisions"],
				"witnesses" => summary["witnesses"],
				"conflict_receipts" => summary["conflict_receipts"]
			}
		end

		def publish_layer(report)
			dir = layer_dir(report["layer_key"])
			FileUtils.mkdir_p(dir)
			JsonIO.write_json(File.join(dir, "report.json"), report)
			JsonIO.write_jsonl(File.join(dir, "formal_rows.jsonl"), report["formal_rows"])
			JsonIO.write_jsonl(File.join(dir, "credential_decisions.jsonl"), report["credential_decisions"])
			JsonIO.write_json(File.join(dir, "witnesses.json"), report["witnesses"])
			JsonIO.write_json(File.join(dir, "conflicts.json"), report["conflicts"])
			write_formal_csv(File.join(dir, "formal_rows.csv"), report["formal_rows"])
			File.write(File.join(dir, "summary.md"), ReportRenderer.render(report))
			if report["revision_diff"]
				JsonIO.write_json(File.join(dir, "diff_vs_original.json"), report["revision_diff"])
			end
		end

		def load_layer_report(layer_key)
			path = File.join(layer_dir(layer_key), "report.json")
			JsonIO.read_json(path)
		end

		def save_proof(batch_result)
			entry = {
				"schema" => "shift-check/batch-proof@1",
				"batch_id" => batch_result["batch_id"],
				"fingerprint" => batch_result["fingerprint"],
				"engine_version" => ShiftCheck::VERSION,
				"run_id" => batch_result["run_id"],
				"saved_at" => Time.now.utc.iso8601,
				"batch_result" => batch_result
			}
			file_name = "#{batch_result["batch_id"]}-#{batch_result["fingerprint"]}.json"
			path = File.join(proofs_dir, file_name)
			JsonIO.write_json(path, entry)
			index = JsonIO.read_json(cache_index_path) || {"proofs" => []}
			index["proofs"] ||= []
			index["proofs"].reject! do |item|
				item["batch_id"] == entry["batch_id"] && item["fingerprint"] == entry["fingerprint"]
			end
			index["proofs"] << {
				"batch_id" => entry["batch_id"],
				"fingerprint" => entry["fingerprint"],
				"file" => File.join("proofs", file_name),
				"run_id" => entry["run_id"],
				"saved_at" => entry["saved_at"],
				"rounds_total" => batch_result["rounds_total"],
				"rounds_verified" => batch_result["rounds_verified"],
				"conflicts" => batch_result["conflicts"].size
			}
			JsonIO.write_json(cache_index_path, index)
			entry
		end

		def find_proof(batch_id, fingerprint)
			index = JsonIO.read_json(cache_index_path) || {"proofs" => []}
			entry = (index["proofs"] || []).find do |item|
				item["batch_id"] == batch_id && item["fingerprint"] == fingerprint
			end
			return nil unless entry

			path = File.join(cache_dir, entry["file"])
			envelope = JsonIO.read_json(path)
			envelope&.dig("batch_result")
		end

		def cache_index
			JsonIO.read_json(cache_index_path) || {"proofs" => []}
		end

		def record_event(event)
			File.open(events_path, "a") do |file|
				file.puts(JSON.generate(event))
			end
		end

		def list_events
			JsonIO.read_jsonl(events_path)
		end

		private

		def write_formal_csv(path, rows)
			headers = %w[row_id receipt batch shift table slot_choices filled_paths completed_json evidence_run]
			File.open(path, "w") do |file|
				file.puts(headers.map { |header| csv_escape(header) }.join(","))
				rows.each do |row|
					values = [
						row["row_id"],
						row["receipt"],
						row["batch_id"],
						row["shift"],
						row["table"],
						row["choices"].map { |choice| "#{choice["slot"]}=#{choice["choice"]["key"]}" }.join("|"),
						row["filled_paths"].map { |path| Tree.dotted(path) }.join(";"),
						Canonical.dump(row["completed_values"]),
						row["evidence"]["run_id"]
					]
					file.puts(values.map { |value| csv_escape(value.to_s) }.join(","))
				end
			end
		end

		def csv_escape(value)
			if value.match?(/[",\n\r]/)
				"\"#{value.gsub("\"", "\"\"")}\""
			else
				value
			end
		end
	end

	# Renders the human-readable Chinese reconciliation report (summary.md).
	module ReportRenderer
		module_function

		def render(report)
			lines = []
			lines << "# 换班补证核对报告 · #{report["case_id"]}"
			lines << ""
			lines << "- 运行编号：`#{report["run_id"]}`（#{report["kind"] == "verify-batch" ? "单批次独立核验" : "整卷核对"}）"
			lines << "- 结论层：`#{report["layer"]}`（目录 `layers/#{report["layer_key"]}/`）"
			lines << "- 生成时间：#{report["generated_at"]}"
			lines << "- 引擎：shift-check #{ShiftCheck::VERSION} / Ruby #{report["ruby_version"]}"
			lines << "- 案卷摘要：`#{report["case_digest"]}`"
			lines << ""
			lines << "## 结论概览"
			summary = report["summary"]
			lines << ""
			lines << "| 指标 | 数值 |"
			lines << "| --- | --- |"
			lines << "| 本运行真实重放轮次 | #{summary["live_replay_rounds"]} |"
			lines << "| 实际执行动作数 | #{summary["actions_executed"]} |"
			lines << "| 创建纤程数 | #{summary["fibers_created"]} |"
			lines << "| 缓存命中无关批次 | #{(summary["cache_hits"] || []).join(", ")} |"
			lines << "| 本次 live 重放批次 | #{(summary["cache_misses"] || []).join(", ")} |"
			lines << "| 正式回单行 | #{summary["formal_rows"]} |"
			lines << "| 已确认创建凭据 | #{summary["credential_decisions"]} |"
			lines << "| 完整相容见证 | #{summary["witnesses"]} |"
			lines << "| 抵触回执 | #{(summary["conflict_receipts"] || []).join(", ")} |"
			lines << ""

			render_formal(lines, report)
			render_decisions(lines, report)
			render_witnesses(lines, report)
			render_conflicts(lines, report)
			render_diff(lines, report)
			render_traps(lines, report)
			render_batches(lines, report)
			render_replay_audit(lines, report)

			lines << "## 复跑入口"
			lines << ""
			lines << "```bash"
			lines << "bin/shift-check run --case <案卷目录> --layer #{report["layer"]}"
			lines << "bin/shift-check runs"
			lines << "bin/shift-check batches --case <案卷目录>"
			lines << "bin/shift-check show --layer #{report["layer"]}"
			lines << "```"
			lines << ""
			lines.join("\n") + "\n"
		end

		def render_formal(lines, report)
			lines << "## 正式行（仅填可由同一轮真实读值确认的项）"
			lines << ""
			if report["formal_rows"].empty?
				lines << "（本层没有可确认的正式回单行；未决项见见证或抵触。）"
				lines << ""
				return
			end

			report["formal_rows"].each do |row|
				lines << "### #{row["row_id"]} · 回执 #{row["receipt"]}（#{row["title"]}）"
				lines << ""
				lines << "- 表身份：`#{row["table"]}`；班次：`#{row["shift"]}`；动作 seq=#{row["action_seq"]}"
				lines << "- 凭据选择：" + row["choices"].map { |choice| "`#{choice["slot"]}` → `#{choice["choice"]["key"]}`（#{choice["choice"]["label"]}）" }.join("；")
				lines << "- 补齐空值路径：#{row["filled_paths"].map { |path| "`#{Tree.dotted(path)}`" }.join(", ")}"
				lines << "- 补后完整行：`#{Canonical.dump(row["completed_values"])}`"
				identity = row["identity_trace"].map { |item| "#{Tree.dotted(item["path"])}=#{item["identity"]}" }.join("；")
				lines << "- 实际读值身份轨迹：#{identity}"
				evidence = row["evidence"]
				lines << "- 验证证据：run `#{evidence["run_id"]}` 第 #{evidence["round_index"]} 轮（assignment `#{evidence["assignment_digest"]}`），同一轮执行动作 #{evidence["actions_touched"]["action_ids"].size} 个、seq #{evidence["actions_touched"]["seq_first"]}–#{evidence["actions_touched"]["seq_last"]}，`same_round_actual_reads=true`"
				lines << ""
			end
		end

		def render_decisions(lines, report)
			lines << "## 已确认的创建凭据"
			lines << ""
			if report["credential_decisions"].empty?
				lines << "（无。）"
				lines << ""
				return
			end

			report["credential_decisions"].each do |decision|
				candidate = decision["candidate"]
				lines << "- `#{decision["slot"]}`（创建 `#{decision["creation"]}`，班次 `#{decision["shift"]}`，表 `#{decision["table"]}`）唯一贯穿纤程生命周期的选择：`#{decision["choice_key"]}` —— #{candidate["label"]}"
				lines << "  - 由回执 #{decision["verified_by_receipts"].join(", ")} 在同一轮重放中验证；证据 run `#{decision["evidence"]["run_id"]}` / round #{decision["evidence"]["round_index"]}。"
			end
			lines << ""
		end

		def render_witnesses(lines, report)
			lines << "## 两份各自完整且相容的见证"
			lines << ""
			if report["witnesses"].empty?
				lines << "（本层无歧义见证。）"
				lines << ""
				return
			end

			report["witnesses"].each do |witness|
				lines << "### #{witness["witness_id"]}"
				lines << ""
				lines << "- 完整全局解释：`#{Canonical.dump(witness["complete_assignment"])}`（digest `#{witness["assignment_digest"]}`）"
				lines << "- 分歧槽位：#{witness["differing_slots"].join(", ")}；共同确认槽位：#{witness["shared_confirmed_slots"].join(", ")}"
				lines << "- 相容性：#{witness["compatibility"]}"
				witness["completed_receipts"].each do |receipt_id, completed|
					lines << "- 回执 `#{receipt_id}` 全套值：`#{Canonical.dump(completed)}`"
				end
				evidence = witness["evidence"]
				lines << "- 同一轮实读证据：run `#{evidence["run_id"]}` / round #{evidence["round_index"]}，动作范围 seq #{evidence["actions_touched"]["seq_first"]}–#{evidence["actions_touched"]["seq_last"]}（#{evidence["actions_touched"]["action_ids"].size} 个动作）。"
				lines << ""
			end
		end

		def render_conflicts(lines, report)
			lines << "## 无法解释的抵触回执与死端点"
			lines << ""
			if report["conflicts"].empty?
				lines << "（无抵触。）"
				lines << ""
				return
			end

			report["conflicts"].each do |conflict|
				lines << "### #{conflict["conflict_id"]} · 回执 #{conflict["receipt"]}（#{conflict["title"]}）"
				lines << ""
				lines << "- 班次 `#{conflict["shift"]}`，读取动作 seq=#{conflict["action_seq"]}，表 `#{conflict["table"]}`"
				lines << "- 回执已读值：`#{Canonical.dump(conflict["observed"])}`"
				conflict["contradictions"].first(12).each do |item|
					path = item["path"].is_a?(Array) ? Tree.dotted(item["path"]) : item["path"].to_s
					if item["kind"] == "value"
						lines << "- 抵触（#{item["assignment_digest"]} / round #{item["round_index"]}）路径 `#{path}`：回执=#{Canonical.dump(item["observed"])}，重放实读=#{Canonical.dump(item["replayed"])}"
					else
						lines << "- 身份抵触（#{item["assignment_digest"]} / round #{item["round_index"]}）路径 `#{path}`：回执身份=#{item["expected"]}，重放溯源=#{item["actual"]}"
					end
				end
				dead_end = conflict["dead_end"]
				lines << "- 已无合法历史的位置：seq=#{dead_end["seq"]} 动作 `#{dead_end["action_id"]}`（#{dead_end["stage"]}，班次 #{dead_end["shift"]}）—— #{dead_end["message"]}"
				lines << "- 残留历史脉络："
				dead_end["lineage"].each do |action|
					lines << "  - seq #{action["seq"]} `#{action["action_id"]}` #{action["type"]} @#{action["shift"]}#{action["detail"] ? "：#{action["detail"]}" : ""}"
				end
				lines << ""
			end
		end

		def render_diff(lines, report)
			diff = report["revision_diff"]
			return unless diff

			lines << "## 本次补证相对原始层改了的结论"
			lines << ""
			lines << "- 原始层 run：`#{diff["original_run_id"]}`；本层 run：`#{diff["revision_run_id"]}`；更正单：`#{diff["correction_id"]}`"
			diff["credential_changes"].each do |change|
				lines << "- 创建凭据 `#{change["slot"]}`：`#{change["from_choice"] || "（原始层未确认）"}` → `#{change["to_choice"]}`"
			end
			diff["formal_row_changes"].each do |change|
				lines << "- 正式行回执 `#{change["receipt"]}`：#{change["status"]}（#{change["detail"]}）"
			end
			lines << "- 因更正从见证转为正式的回执：#{(diff["resolved_witness_receipts"] || []).join(", ")}"
			lines << ""
		end

		def render_traps(lines, report)
			traps = report["trap_analysis"] || []
			return if traps.empty?

			lines << "## 纸面逐字段补值的核对"
			lines << ""
			traps.each do |trap|
				path = Tree.dotted(trap["path"])
				verdicts = trap["reproduced_by_rounds"].map do |item|
					"round#{item["round_index"]}(#{item["assignment_digest"]}#{item["verified"] ? ",已验证" : ",被否决"})"
				end.join("；")
				lines << "- 回执 `#{trap["receipt"]}` 路径 `#{path}` 草稿值 `#{Canonical.dump(trap["draft_value"])}` 引用候选 `#{trap["cited_candidate"]}`（槽位 #{trap["candidate_slot"]}）；真实重放复现于：#{verdicts.empty? ? "无" : verdicts}"
				lines << "  - #{trap["note"]}"
			end
			lines << ""
		end

		def render_batches(lines, report)
			lines << "## 批次执行与缓存"
			lines << ""
			report["batch_results"].each do |batch|
				execution = batch["execution"] == "cache" ? "缓存证据复用（未重投）" : "本运行真实重放"
				lines << "- `#{batch["batch_id"]}`（#{batch["batch_title"]}）：#{execution}；轮次 #{batch["rounds_verified"]}/#{batch["rounds_total"]} 个完整解释通过；指纹 `#{batch["fingerprint"]}`"
				if batch["execution"] == "cache"
					lines << "  - 证据来自 run `#{batch["cached_from_run_id"]}`，缓存时间 #{batch["cached_at"]}。"
				end
			end
			lines << ""
		end

		def render_replay_audit(lines, report)
			audit = report["replay_audit"] || {}
			lines << "## 重放审计"
			lines << ""
			lines << "- 本运行 live 轮次：#{audit["rounds_executed"]}；动作执行总次数：#{audit["action_executions"]}；纤程创建总数：#{audit["fibers_created"]}"
			(audit["rounds"] || []).each do |round|
				stats = round["stats"]
				lines << "- 批次 `#{round["batch_id"]}` round #{round["round_index"]} assignment `#{round["assignment_digest"]}` ok=#{round["ok"]}：动作 #{stats["actions_executed"]} 个、纤程 #{stats["fibers_created"]} 个、seq #{stats["seq_first"]}–#{stats["seq_last"]}"
			end
			lines << ""
		end
	end
end
